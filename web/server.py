from __future__ import annotations

import base64
import csv
import io
import json
import logging
import queue
import random
import re
import socket
import threading
import time
import unicodedata
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

import openpyxl
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel

from evaluators.diagnostico_processual import (
    analisar_estagio_processual,
    analisar_mensagens_completo,
    analisar_obfs_detalhado,
    analisar_workflows_diferenciados,
    classificar_perfil_liminar_condenacao,
    gerar_diagnostico_completo,
)
from evaluators.encerramento import AvaliadorEncerramento
from evaluators.nlp_mensagens import NLP_MENSAGENS
from models.processo import (
    AndamentoItem,
    DocumentoCausaItem,
    ItemChecklist,
    ItemWorkflow,
    LancamentoFinanceiro,
    MensagemItem,
    ProcessoEntrada,
    ResultadoAvaliacaoEncerramento,
    SnapshotProcesso,
    StatusProcessoInfo,
)
from scraper.exyon_client import BloqueioPortalError, CausaNaoEncontradaError, ExyonClient
from storage.database import BmgDatabase, normalizar_civ

BASE_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = BASE_DIR / "output"
DB_PATH = BASE_DIR / "data" / "bmg_encerramento.db"
CONFIG_PATH = BASE_DIR / "config" / "regras_encerramento.json"
INDEX_HTML = Path(__file__).resolve().parent / "index.html"

KEEP_ALIVE_INTERVAL_S = 120  # Ping automático a cada 2 minutos

app = FastAPI(title="BMG Radar — Inteligência Processual e-Xyon")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class ExecutarRpaRequest(BaseModel):
    civs: list[str]
    houve_segundo_grau: bool = False
    exige_cancelamento_cartao: bool = False
    carteira: str = "ENCERRAMENTO"
    debug: bool = True


class ImportarCivsRequest(BaseModel):
    civs: list[str]
    houve_segundo_grau: bool = False
    exige_cancelamento_cartao: bool = False
    carteira: str = "ENCERRAMENTO"
    iniciar_agora: bool = True


class ImportarArquivoRequest(BaseModel):
    filename: str
    content_base64: str
    houve_segundo_grau: bool = False
    exige_cancelamento_cartao: bool = False
    carteira: str = "ENCERRAMENTO"
    iniciar_agora: bool = True


class RecoletarLoteRequest(BaseModel):
    civs: list[str]
    carteira: str | None = None
    iniciar_agora: bool = True


class ReavaliarRequest(BaseModel):
    houve_segundo_grau: bool | None = None
    exige_cancelamento_cartao: bool = False
    obf_definitiva_esperada: str | None = None


def _normalizar_txt(texto: str) -> str:
    sem_acento = "".join(
        ch for ch in unicodedata.normalize("NFKD", texto or "") if not unicodedata.combining(ch)
    )
    return " ".join(sem_acento.upper().split())


def _parse_dt_br(valor: str) -> datetime:
    valor = (valor or "").strip()
    for fmt in ("%d/%m/%Y %H:%M", "%d/%m/%Y"):
        try:
            return datetime.strptime(valor, fmt)
        except ValueError:
            continue
    return datetime.min


def _classificar_desfecho(sn: dict[str, Any], tipo_fluxo: str = "") -> str:
    """
    Infere o desfecho final (Improcedência, Extinção, Parcial Procedente, Procedente, Desatualizado).
    Regra de consistência: se nos andamentos só consta Improcedente/Extinto (ou sem decisão condenatória),
    mas houve PAGAMENTO no Financeiro (tipo_fluxo == COM_PAGAMENTO), classifica como DESATUALIZADO.
    """
    andamentos = sn.get("andamentos") or []
    decisoes = []
    for a in andamentos:
        if (a.get("tipo_registro") or "").upper() == "WORKFLOW":
            continue
        fase = _normalizar_txt(a.get("fase") or "")
        fase_sem_cump = fase.replace("CUMPRIMENTO DE SENTENCA", "")
        if "SENTENCA" in fase_sem_cump or "ACORDAO" in fase_sem_cump:
            decisoes.append((a, fase_sem_cump))

    com_pagamento = tipo_fluxo == "COM_PAGAMENTO"
    if not decisoes:
        return "DESATUALIZADO" if com_pagamento else "OUTRO"

    decisoes.sort(
        key=lambda par: (
            _parse_dt_br(par[0].get("data_andamento") or ""),
            _parse_dt_br(par[0].get("data_cadastro") or ""),
            int(par[0].get("numero")) if str(par[0].get("numero") or "").isdigit() else 0,
        )
    )

    desfecho_andamento = "OUTRO"
    for _, fase in reversed(decisoes):
        if "IMPROCEDENT" in fase:
            desfecho_andamento = "IMPROCEDENCIA"
            break
        if "EXTINC" in fase or "EXTINT" in fase or "SEM RESOLUCAO" in fase:
            desfecho_andamento = "EXTINCAO"
            break
        if ("PARCIAL" in fase and ("PROCEDENT" in fase or "PROVIDO" in fase)) or "PROCEDENTE EM PARTE" in fase:
            desfecho_andamento = "PARCIAL_PROCEDENTE"
            break
        if "PROCEDENT" in fase:
            desfecho_andamento = "PROCEDENTE"
            break

    if com_pagamento and desfecho_andamento in ("IMPROCEDENCIA", "EXTINCAO", "OUTRO"):
        return "DESATUALIZADO"

    return desfecho_andamento


def _calcular_dias_parado(sn: dict[str, Any]) -> int:
    """Calcula quantos dias se passaram desde a última movimentação (andamento ou mensagem)."""
    datas: list[datetime] = []
    for a in sn.get("andamentos") or []:
        dt = _parse_dt_br(a.get("data_andamento") or a.get("data_cadastro") or "")
        if dt != datetime.min:
            datas.append(dt)
    for m in sn.get("mensagens") or []:
        dt = _parse_dt_br(m.get("data") or "")
        if dt != datetime.min:
            datas.append(dt)
    if not datas:
        return 0
    ultima = max(datas)
    delta = (datetime.now() - ultima).days
    return max(delta, 0)


def _classificar_gargalo(av: dict[str, Any], sn: dict[str, Any]) -> str:
    """
    Classifica o responsável/gargalo atual do processo:
      - LIBERADO: Apto para encerramento ou já encerrado
      - NAO_ENCONTRADO: Migrado / não localizado na pesquisa
      - BANCO: Pendências aguardando ação do BMG (ex.: resposta/baixa do banco)
      - ESCRITORIO: Pendência operacional acionável pelo Mascarenhas
      - TRIBUNAL: Parado aguardando decisão/julgamento/IRDR no tribunal
    """
    st = av.get("status_final", "")
    if st in ("APTO_ENCERRAMENTO", "JA_ENCERRADO"):
        return "LIBERADO"
    if st == "NAO_ENCONTRADO":
        return "NAO_ENCONTRADO"

    # Checa temas de mensagens (Banco vs Escritório)
    temas = av.get("analise_mensagens") or []
    tem_acao_banco = any(t.get("impede_encerramento") and t.get("quem_deve_agir") == "Banco" for t in temas)
    tem_acao_esc_msg = any(t.get("impede_encerramento") and t.get("quem_deve_agir") == "Escritório" for t in temas)

    # Checa se há pendências no checklist que são responsabilidade direta do escritório
    etapas_bloqueio = [
        item.get("etapa", "")
        for item in (av.get("checklist") or [])
        if item.get("status") in ("BLOQUEIO", "PENDENTE")
    ]
    etapas_nao_msg = [e for e in etapas_bloqueio if not e.startswith("Mensagens")]

    # Verifica se última fase dos andamentos indica parada no tribunal (IRDR / aguardando sentença / julgamento)
    andamentos = [
        a for a in (sn.get("andamentos") or []) if (a.get("tipo_registro") or "").upper() != "WORKFLOW"
    ]
    parado_tribunal = False
    if andamentos:
        andamentos.sort(
            key=lambda a: (
                _parse_dt_br(a.get("data_andamento") or ""),
                _parse_dt_br(a.get("data_cadastro") or ""),
            )
        )
        ultima_fase = _normalizar_txt(andamentos[-1].get("fase") or "")
        termos_tribunal = (
            "AGUARDANDO PROLACAO",
            "AGUARDANDO JULGAMENTO",
            "SUSPENSO",
            "IRDR",
            "TEMA REPETITIVO",
            "CONTADORIA",
            "AGUARDANDO INICIO DA EXECUCAO",
            "CONCLUSO",
        )
        if any(t in ultima_fase for t in termos_tribunal):
            parado_tribunal = True

    if tem_acao_banco and not tem_acao_esc_msg:
        # Se só faltava print além do banco, o gargalo real é o Banco
        outras_graves = [e for e in etapas_nao_msg if e != "Documentos da Causa"]
        if not outras_graves:
            return "BANCO"

    if tem_acao_esc_msg:
        return "ESCRITORIO"

    # Se não tem decisão final ainda e está claramente parado no tribunal
    if parado_tribunal and not tem_acao_banco:
        desf = _classificar_desfecho(sn, av.get("tipo_fluxo", ""))
        if desf in ("OUTRO", "DESATUALIZADO") and "Workflow - OBF Definitiva" not in etapas_nao_msg:
            return "TRIBUNAL"

    if tem_acao_banco:
        return "BANCO"

    return "ESCRITORIO"


# Inicializa SQLite, recupera itens interrompidos e migra JSONs antigos de output/
db = BmgDatabase(DB_PATH)
db.reverter_processando_para_pendente()
db.migrar_jsons_existentes(OUTPUT_DIR, _classificar_desfecho)

def _escolher_porta_cdp_livre(inicial: int = 9333) -> int:
    for porta in range(inicial, inicial + 50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", porta))
                return porta
            except OSError:
                continue
    return inicial


CDP_PORT = _escolher_porta_cdp_livre(9333)


def _carregar_snapshot_dict(d: dict[str, Any]) -> SnapshotProcesso:
    st = d.get("status")
    return SnapshotProcesso(
        civ=d["civ"],
        coletado_em=d.get("coletado_em", ""),
        parte_contraria=d.get("parte_contraria", ""),
        parte_pro=d.get("parte_pro", ""),
        id_servico=d.get("id_servico", ""),
        cpf=d.get("cpf", ""),
        numero_processo=d.get("numero_processo", ""),
        comarca_uf=d.get("comarca_uf", ""),
        vara=d.get("vara", ""),
        valor_causa=d.get("valor_causa", ""),
        tipo_acao=d.get("tipo_acao", ""),
        status=StatusProcessoInfo(**st) if st else None,
        financeiro=[LancamentoFinanceiro(**x) for x in d.get("financeiro", [])],
        workflows=[ItemWorkflow(**x) for x in d.get("workflows", [])],
        mensagens=[MensagemItem(**x) for x in d.get("mensagens", [])],
        andamentos=[AndamentoItem(**x) for x in d.get("andamentos", [])],
        documentos_causa=[DocumentoCausaItem(**x) for x in d.get("documentos_causa", [])],
    )


def _salvar_resultado(civ: str, snap: SnapshotProcesso, avaliacao, carteira: str | None = None) -> Path:
    civ = normalizar_civ(civ)
    snap.civ = civ
    avaliacao.civ = civ
    av_dict = asdict(avaliacao)
    sn_dict = asdict(snap)
    if av_dict.get("status_final") == "NAO_ENCONTRADO":
        desf = "NAO_ENCONTRADO"
    else:
        desf = _classificar_desfecho(sn_dict, av_dict.get("tipo_fluxo", ""))
    gargalo = _classificar_gargalo(av_dict, sn_dict)
    dias_parado = _calcular_dias_parado(sn_dict)
    # 1. Persiste imediatamente no SQLite (leitura concorrente no painel via WAL)
    db.salvar_causa(av_dict, sn_dict, desf, gargalo=gargalo, dias_parado=dias_parado, carteira=carteira)
    # 2. Mantém backup JSON em output/
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    destino = OUTPUT_DIR / f"{civ.upper()}_encerramento.json"
    destino.write_text(
        json.dumps({"avaliacao": av_dict, "snapshot": sn_dict}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return destino


class ExyonSessionWorker:
    """
    Mantém uma única sessão Playwright/e-Xyon viva em uma thread dedicada,
    reaproveitando o login entre vários CIVs, processando a fila SQLite em background
    sem travar o painel, e executando keep-alive automático a cada 2 minutos.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cmd_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.login_event = threading.Event()
        self.abort_event = threading.Event()
        self._client: ExyonClient | None = None

        self.sessao_status: str = "desconectado"
        self.rpa_status: str = "idle"
        self.civ_atual: str = ""
        self.civs_fila: list[str] = []
        self.concluidos: list[str] = []
        self.erro: str = ""
        self.logs: list[str] = []
        self.ultimo_keep_alive: str = ""
        self.keep_alive_count: int = 0
        self.keep_alive_interval_s: int = KEEP_ALIVE_INTERVAL_S
        self.keep_alive_ativo: bool = True
        self._lote_inicio_ts: float = 0.0
        self._lote_processados: int = 0
        self.num_paineis: int = 1
        self.paineis_ativos: dict[str, str] = {}

        self._thread = threading.Thread(target=self._loop, name="exyon-worker", daemon=True)
        self._thread.start()

    def add_log(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        with self.lock:
            self.logs.append(f"[{ts}] {msg}")
            if len(self.logs) > 300:
                self.logs = self.logs[-300:]

    def snapshot(self) -> dict[str, Any]:
        resumo_fila = db.resumo_fila()
        total_fila = resumo_fila["total"]
        finalizados = resumo_fila["concluido"] + resumo_fila["erro"]
        restantes = resumo_fila["pendente"] + resumo_fila["processando"]
        pct = round((finalizados / total_fila) * 100) if total_fila > 0 else 0
        with self.lock:
            eta_s: int | None = None
            if self._lote_processados > 0 and self._lote_inicio_ts > 0 and restantes > 0:
                decorrido = max(time.time() - self._lote_inicio_ts, 0.1)
                media_por_item = decorrido / self._lote_processados
                eta_s = int(round(media_por_item * restantes))
            return {
                "sessao_status": self.sessao_status,
                "status": self.rpa_status,
                "civ_atual": self.civ_atual,
                "civs_fila": list(self.civs_fila),
                "concluidos": list(self.concluidos),
                "erro": self.erro,
                "logs": list(self.logs),
                "ultimo_keep_alive": self.ultimo_keep_alive,
                "keep_alive_count": self.keep_alive_count,
                "keep_alive_interval_s": KEEP_ALIVE_INTERVAL_S,
                "num_paineis": self.num_paineis,
                "paineis_ativos": dict(self.paineis_ativos),
                "progresso": {
                    "total": total_fila,
                    "finalizados": finalizados,
                    "pendentes": resumo_fila["pendente"],
                    "processando": resumo_fila["processando"],
                    "concluidos": resumo_fila["concluido"],
                    "erros": resumo_fila["erro"],
                    "percentual": pct,
                    "eta_segundos": eta_s,
                    "abortando": self.abort_event.is_set(),
                },
            }

    def solicitar_conexao(self) -> None:
        with self.lock:
            if self.sessao_status in ("aguardando_login", "conectado"):
                return
            self.erro = ""
            self.rpa_status = "aguardando_login"
        self.cmd_queue.put(("conectar", None))

    def solicitar_desconexao(self) -> None:
        self.login_event.set()
        self.cmd_queue.put(("desconectar", None))

    def solicitar_keep_alive(self) -> None:
        self.cmd_queue.put(("keep_alive", None))

    def confirmar_login(self) -> None:
        self.add_log("Login/CAPTCHA confirmado pelo usuário na interface.")
        self.login_event.set()

    def solicitar_abortar_fila(self) -> int:
        self.abort_event.set()
        removidos = db.abortar_fila()
        with self.lock:
            self.civs_fila = []
            if self.rpa_status == "aguardando_login":
                self.login_event.set()
            if self.rpa_status != "executando":
                self.rpa_status = "idle"
                self.civ_atual = ""
        self.add_log(f"Fila abortada pelo usuário ({removidos} item(ns) pendente(s) removido(s)).")
        return removidos

    def disparar_processamento_fila(self) -> None:
        self.abort_event.clear()
        with self.lock:
            if self.rpa_status == "executando":
                return  # Já está consumindo a fila do SQLite; novos itens serão pegos no mesmo loop!
            self.erro = ""
            self.rpa_status = "executando"
        self.cmd_queue.put(("processar_fila", None))

    def enfileirar_avaliacao(self, req: ExecutarRpaRequest) -> None:
        civs = [c.strip().upper() for c in req.civs if c.strip()]
        db.adicionar_fila(
            civs,
            houve_segundo_grau=req.houve_segundo_grau,
            exige_cancelamento_cartao=req.exige_cancelamento_cartao,
            carteira=req.carteira,
        )
        self.disparar_processamento_fila()

    def _garantir_conectado(self, debug_dir: Path | None = None) -> ExyonClient:
        if self._client is not None:
            if self._client.keep_alive():
                self._client.debug_dir = debug_dir
                with self.lock:
                    self.sessao_status = "conectado"
                return self._client
            self.add_log("Sessão anterior expirou. Reabrindo navegador para novo login...")
            self._fechar_cliente()

        self.login_event.clear()

        def _aguardar_login_ui() -> None:
            self.login_event.clear()
            with self.lock:
                self.sessao_status = "aguardando_login"
                self.rpa_status = "aguardando_login"
            self.add_log(
                "Navegador aberto! Faça login + CAPTCHA no e-Xyon e clique em 'Confirmar Login' na interface."
            )
            self.login_event.wait()
            with self.lock:
                if self.rpa_status == "aguardando_login":
                    self.rpa_status = "executando"

        client = ExyonClient(
            cdp_port=CDP_PORT,
            worker_label="Painel 1",
            headless=False,
            timeout_ms=60_000,
            debug_dir=debug_dir,
            aguardar_login_callback=_aguardar_login_ui,
        )
        client.iniciar()
        self._client = client
        with self.lock:
            self.sessao_status = "conectado"
            self.ultimo_keep_alive = datetime.now().strftime("%H:%M:%S")
        self.add_log("Sessão e-Xyon ATIVA! Keep-alive automático ativado a cada 2 minutos.")
        return client

    def _fechar_cliente(self) -> None:
        if self._client is not None:
            try:
                self._client.fechar()
            except Exception:
                pass
            self._client = None
        with self.lock:
            self.sessao_status = "desconectado"
            self.rpa_status = "idle"
            self.civ_atual = ""

    def _executar_keep_alive(self) -> None:
        if self._client is None:
            return
        with self.lock:
            if self.sessao_status != "conectado" or self.rpa_status == "executando":
                return
        ok = self._client.keep_alive()
        now = datetime.now().strftime("%H:%M:%S")
        with self.lock:
            if ok:
                self.ultimo_keep_alive = now
                self.keep_alive_count += 1
            else:
                self.sessao_status = "expirado"
                self.add_log("ALERTA: Sessão do e-Xyon expirou! Clique em 'Conectar' para renovar.")

    def _loop(self) -> None:
        while True:
            try:
                cmd, _payload = self.cmd_queue.get(timeout=KEEP_ALIVE_INTERVAL_S)
            except queue.Empty:
                if self.keep_alive_ativo:
                    self._executar_keep_alive()
                continue

            try:
                if cmd == "conectar":
                    self._garantir_conectado(OUTPUT_DIR / "debug")
                    with self.lock:
                        self.rpa_status = "idle"
                elif cmd == "desconectar":
                    self.add_log("Encerrando sessão do navegador e-Xyon...")
                    self._fechar_cliente()
                    self.add_log("Sessão encerrada.")
                elif cmd == "keep_alive":
                    self._executar_keep_alive()
                elif cmd == "processar_fila":
                    self._processar_fila_sqlite()
            except Exception as exc:
                self.add_log(f"ERRO: {exc}")
                with self.lock:
                    self.rpa_status = "erro"
                    self.erro = str(exc)
                    if self._client is None:
                        self.sessao_status = "desconectado"

    def _consumir_fila_worker(self, client: ExyonClient, painel_nome: str) -> None:
        """Consome itens da fila SQLite atomicamente em uma aba exclusiva do e-Xyon."""
        avaliador = AvaliadorEncerramento(CONFIG_PATH)
        while not self.abort_event.is_set():
            item = db.reservar_proximo_pendente()
            if not item:
                break

            item_id = item["id"]
            civ = item["civ"]

            with self.lock:
                self.paineis_ativos[painel_nome] = civ
                self.civ_atual = " | ".join(
                    f"{k}: {v}" for k, v in sorted(self.paineis_ativos.items()) if v
                )

            self.add_log(f"[{painel_nome}] Coletando {civ} (fila #{item_id})...")
            try:
                entrada = ProcessoEntrada(
                    civ=civ,
                    houve_segundo_grau=True if item["houve_segundo_grau"] else None,
                    exige_cancelamento_cartao=bool(item["exige_cancelamento_cartao"]),
                )
                snap = client.coletar_snapshot_sem_pagamento(civ)
                res = avaliador.avaliar(snap, entrada)
                _salvar_resultado(snap.civ, snap, res, carteira=item.get("carteira"))
                db.atualizar_status_fila(item_id, "concluido")
                with self.lock:
                    self.concluidos.append(civ)
                    self._lote_processados += 1
                    self.ultimo_keep_alive = datetime.now().strftime("%H:%M:%S")
                self.add_log(f"[{painel_nome}] {civ} salvo -> {res.status_final}")
            except CausaNaoEncontradaError as exc:
                snap_vazio = SnapshotProcesso(civ=civ)
                res_nao_enc = ResultadoAvaliacaoEncerramento(
                    civ=civ,
                    status_final="NAO_ENCONTRADO",
                    tipo_fluxo="INDEFINIDO",
                    apto=False,
                    resumo=exc.motivo,
                    checklist=[
                        ItemChecklist(
                            etapa="Pesquisa no e-Xyon",
                            status="INFO",
                            mensagem=exc.motivo,
                        )
                    ],
                    pendencias=[exc.motivo],
                )
                _salvar_resultado(civ, snap_vazio, res_nao_enc, carteira=item.get("carteira"))
                db.atualizar_status_fila(item_id, "concluido", "Não encontrado (possível migrado/encerrado)")
                with self.lock:
                    self.concluidos.append(civ)
                    self._lote_processados += 1
                self.add_log(f"[{painel_nome}] {civ} salvo como NAO_ENCONTRADO (migrado/encerrado).")
            except BloqueioPortalError as exc:
                # Reverte item para pendente e interrompe o lote imediatamente para não insistir contra o WAF/Akamai
                db.atualizar_status_fila(item_id, "pendente", exc.motivo)
                self.abort_event.set()
                with self.lock:
                    self.erro = exc.motivo
                self.add_log(f"[{painel_nome}] PARADA DE SEGURANÇA: {exc.motivo}")
                break
            except Exception as exc:
                db.atualizar_status_fila(item_id, "erro", str(exc))
                with self.lock:
                    self._lote_processados += 1
                self.add_log(f"[{painel_nome}] Erro em {civ}: {exc}")

            # Pausa calma entre um processo e outro (3.5s a 5.5s; respiro de 15s a cada 25 processos)
            if not self.abort_event.is_set():
                pausa = random.uniform(3.5, 5.5)
                if self._lote_processados > 0 and self._lote_processados % 25 == 0:
                    self.add_log(f"[{painel_nome}] Pausa de respiro (15s) após {self._lote_processados} processos...")
                    pausa = 15.0
                fim_pausa = time.time() + pausa
                while time.time() < fim_pausa and not self.abort_event.is_set():
                    time.sleep(0.3)

        with self.lock:
            self.paineis_ativos.pop(painel_nome, None)
            self.civ_atual = " | ".join(
                f"{k}: {v}" for k, v in sorted(self.paineis_ativos.items()) if v
            )

    def _rodar_painel_auxiliar(
        self, painel_idx: int, debug_dir: Path | None, url_inicial: str | None = None
    ) -> None:
        painel_nome = f"Painel {painel_idx}"
        aux_client: ExyonClient | None = None
        try:
            # Pequeno escalonamento para não abrir todas as abas no mesmo milissegundo
            time.sleep(1.0 * (painel_idx - 1))
            if self.abort_event.is_set():
                return
            aux_client = ExyonClient(
                cdp_url=f"http://127.0.0.1:{CDP_PORT}",
                abrir_nova_aba=True,
                url_inicial=url_inicial,
                worker_label=painel_nome,
                headless=False,
                timeout_ms=60_000,
                debug_dir=debug_dir,
            )
            aux_client.iniciar()
            self.add_log(f"[{painel_nome}] Aba paralela conectada e pronta!")
            self._consumir_fila_worker(aux_client, painel_nome)
        except Exception as exc:
            self.add_log(f"[{painel_nome}] Encerrado/indisponível ({exc}). Painel 1 segue normalmente.")
        finally:
            with self.lock:
                self.paineis_ativos.pop(painel_nome, None)
            if aux_client is not None:
                try:
                    aux_client.fechar()
                except Exception:
                    pass

    def _processar_fila_sqlite(self) -> None:
        pendentes = db.obter_pendentes()
        if not pendentes:
            with self.lock:
                self.rpa_status = "idle"
            return

        debug_dir = OUTPUT_DIR / "debug"
        client = self._garantir_conectado(debug_dir=debug_dir)

        with self.lock:
            self.rpa_status = "executando"
            self.concluidos = []
            self.paineis_ativos = {}
            self._lote_inicio_ts = time.time()
            self._lote_processados = 0
            qtd_paineis = max(1, min(5, int(self.num_paineis)))

        # Decide quantos painéis abrir de acordo com o tamanho da fila
        qtd_efetiva = min(qtd_paineis, max(1, len(pendentes)))
        url_autenticada = ""
        try:
            if "juridico.bancobmg.com.br" in (client.page.url or ""):
                url_autenticada = client.page.url
        except Exception:
            pass

        threads_aux: list[threading.Thread] = []
        if qtd_efetiva > 1:
            self.add_log(f"Iniciando coleta paralela com {qtd_efetiva} painéis simultâneos no e-Xyon...")
            for idx in range(2, qtd_efetiva + 1):
                t = threading.Thread(
                    target=self._rodar_painel_auxiliar,
                    args=(idx, debug_dir, url_autenticada or None),
                    name=f"exyon-painel-{idx}",
                    daemon=True,
                )
                t.start()
                threads_aux.append(t)

        # Painel 1 consome a fila em paralelo com os painéis auxiliares
        self._consumir_fila_worker(client, "Painel 1")

        # Aguarda os painéis auxiliares concluírem o CIV em andamento e fecharem suas abas
        for t in threads_aux:
            t.join(timeout=90.0)

        with self.lock:
            self.rpa_status = "idle" if self.abort_event.is_set() else "concluido"
            self.civ_atual = ""
            self.civs_fila = []
            self.paineis_ativos = {}
            self.abort_event.clear()


worker = ExyonSessionWorker()


class _UILogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            worker.add_log(self.format(record))
        except Exception:
            pass


_ui_handler = _UILogHandler()
_ui_handler.setFormatter(logging.Formatter("%(message)s"))
logging.getLogger("scraper.exyon_client").addHandler(_ui_handler)
logging.getLogger("scraper.exyon_client").setLevel(logging.INFO)


def _extrair_civs_de_arquivo(filename: str, raw_bytes: bytes) -> list[str]:
    nome = filename.lower()
    encontrados: list[str] = []
    if nome.endswith(".xlsx") or nome.endswith(".xlsm"):
        wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True, read_only=True)
        for ws in wb.worksheets:
            for row in ws.iter_rows(values_only=True):
                for cell in row:
                    if cell is None:
                        continue
                    for m in re.findall(r"CIV\d{4,}", str(cell).upper()):
                        encontrados.append(m)
    else:
        texto = raw_bytes.decode("utf-8", errors="ignore").upper()
        encontrados.extend(re.findall(r"CIV\d{4,}", texto))

    # Deduplica preservando ordem
    vistos: set[str] = set()
    unicos = []
    for c in encontrados:
        if c not in vistos:
            vistos.add(c)
            unicos.append(c)
    return unicos


@app.get("/", response_class=HTMLResponse)
def home() -> HTMLResponse:
    return HTMLResponse(INDEX_HTML.read_text(encoding="utf-8"))


@app.get("/assets/{filename}")
def obter_asset(filename: str) -> FileResponse:
    arq = (Path(__file__).resolve().parent / "assets" / filename).resolve()
    pasta_assets = (Path(__file__).resolve().parent / "assets").resolve()
    if pasta_assets not in arq.parents or not arq.exists():
        raise HTTPException(status_code=404, detail="Asset não encontrado.")
    return FileResponse(arq)


def _parse_brl(valor: str) -> float:
    s = re.sub(r"[^\d,]", "", valor or "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return 0.0


_CACHE_METRICAS: dict[str, Any] = {"sig": None, "data": None}


def _enriquecer_causas_com_metricas() -> dict[str, Any]:
    causas = db.listar_causas()
    cfg_mtime = CONFIG_PATH.stat().st_mtime if CONFIG_PATH.exists() else 0.0
    max_att = max(((c.get("atualizado_em") or "") for c in causas), default="")
    sig = (len(causas), max_att, cfg_mtime)
    if _CACHE_METRICAS["sig"] == sig and _CACHE_METRICAS["data"] is not None:
        return _CACHE_METRICAS["data"]
    regras = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    totais = {
        "total": len(causas),
        "apto": 0,
        "impedido": 0,
        "com_pagamento": 0,
        "sem_pagamento": 0,
        "ja_encerrado": 0,
        "nao_encontrado": 0,
        "quase_aptos": 0,
        "parados_30d": 0,
        "valor_condenacoes": 0.0,
        "valor_bloqueio_sem_doc": 0.0,
        "qtd_bloqueio_sem_doc": 0,
    }
    desfechos = {
        "IMPROCEDENCIA": 0,
        "EXTINCAO": 0,
        "PARCIAL_PROCEDENTE": 0,
        "PROCEDENTE": 0,
        "DESATUALIZADO": 0,
        "NAO_ENCONTRADO": 0,
        "OUTRO": 0,
    }
    gargalos = {
        "ESCRITORIO": 0,
        "BANCO": 0,
        "TRIBUNAL": 0,
        "LIBERADO": 0,
        "NAO_ENCONTRADO": 0,
    }
    obf_global = {
        "com_obf_wkf": 0,
        "com_obf_provisoria": 0,
        "com_obf_definitiva": 0,
        "so_provisoria_sem_def": 0,
        "obf_em_aberto": 0,
        "com_obf_msg": 0,
    }
    alertas_criticos = {
        "condenacao_sem_nenhuma_obf": 0,
        "condenacao_so_provisoria": 0,
        "condenacao_obf_so_mensagem": 0,
        "pgto_recusado_banco": 0,
        "pgto_em_esclarecimento": 0,
        "suspeita_obito_msg": 0,
    }
    motivos_contagem: dict[str, int] = {}
    estagios_contagem: dict[str, dict[str, Any]] = {}
    carteiras_contagem: dict[str, int] = {
        "ENCERRAMENTO": 0,
        "BLOQUEIO": 0,
        "OBF": 0,
        "PAGAMENTO": 0,
    }
    falhas_financeiro: dict[str, Any] = {
        "total_aplicado": 0.0,
        "valor_revertido": 0.0,
        "valor_nao_revertido": 0.0,
        "valor_pendente": 0.0,
        "valor_mantido": 0.0,
        "qtd_total": 0,
        "qtd_financeiras": 0,
        "qtd_revertidas": 0,
        "qtd_pendentes": 0,
        "qtd_mantidas": 0,
        "qtd_procedimento": 0,
        "qtd_proc_revertidas": 0,
        "qtd_proc_pendentes": 0,
        "qtd_proc_mantidas": 0,
    }

    for c in causas:
        st = c["status_final"]
        if st == "APTO_ENCERRAMENTO":
            totais["apto"] += 1
        elif st == "IMPEDIDO_ENCERRAMENTO":
            totais["impedido"] += 1
        elif st == "JA_ENCERRADO":
            totais["ja_encerrado"] += 1
        elif st == "NAO_ENCONTRADO":
            totais["nao_encontrado"] += 1

        if c["tipo_fluxo"] == "COM_PAGAMENTO":
            totais["com_pagamento"] += 1
        elif c["tipo_fluxo"] == "SEM_PAGAMENTO":
            totais["sem_pagamento"] += 1

        desf = c["desfecho"] or "OUTRO"
        desfechos[desf] = desfechos.get(desf, 0) + 1

        det = db.obter_causa(c["civ"])
        g = c.get("gargalo") or ""
        if not g and det:
            g = _classificar_gargalo(det["avaliacao"], det["snapshot"])
            c["gargalo"] = g
            c["dias_parado"] = _calcular_dias_parado(det["snapshot"])
        if g:
            gargalos[g] = gargalos.get(g, 0) + 1
        if (c.get("dias_parado") or 0) > 30:
            totais["parados_30d"] += 1

        c["quase_apto"] = False
        c["valor_condenacao"] = 0.0
        c["pendencias_texto"] = ""
        c["etapas_impeditivas"] = []
        c["estagio_codigo"] = "INDEFINIDO"
        c["estagio_rotulo"] = "—"
        c["estagio_categoria"] = "INDEFINIDO"
        c["estagio_ultima_data"] = ""
        c["obf_total"] = 0
        c["obf_provisorias"] = 0
        c["obf_definitivas"] = 0
        c["obf_abertas"] = 0
        c["obf_msg_qtd"] = 0
        c["obf_situacao"] = "SEM_OBF"
        c["wkf_diferenciados_qtd"] = 0
        c["wkf_abertos_qtd"] = 0
        c["wkf_tags"] = []
        c["msg_total"] = 0
        c["msg_nao_lidas"] = 0
        c["msg_ultimo_lado"] = "Nenhum"
        c["perfil_obf_codigo"] = "NAO_CONDENACAO"
        c["perfil_obf_rotulo"] = "Sem condenação"
        c["condenacao_sem_obf"] = False
        c["pgto_recusado_banco"] = False
        c["pgto_recusado_motivo"] = ""
        c["pgto_status_msg"] = "SEM_OCORRENCIA"
        c["nlp_intencoes"] = []
        c["valor_bloqueio_total"] = 0.0
        c["valor_bloqueio_sem_doc"] = 0.0
        c["qtd_bloqueio_total"] = 0
        c["qtd_bloqueio_sem_doc"] = 0
        c["tem_msg_bloqueio"] = False
        c["tem_msg_aba_fin"] = False
        c["tem_msg_risco_pgto"] = False
        c["quem_agir_fin"] = "Nenhum"
        c["obf_devolvida_msg"] = False
        c["obf_max_atraso"] = 0
        c["bloq_culpado_relatorio"] = ""
        c["bloq_motivo_ia"] = ""
        c["falha_status"] = "SEM_FALHA"
        c["falha_rotulo"] = "Sem falha"
        c["falha_tipo"] = ""
        c["falha_classificacao"] = "SEM_FALHA"
        c["tem_falha_financeira"] = False
        c["tem_falha_procedimento"] = False
        c["falha_pos_bloqueio"] = False
        c["falha_valor_texto"] = ""
        c["falha_valor_num"] = 0.0
        c["falha_motivo_ia"] = ""
        c["falha_quem_age"] = "Nenhum"

        for cart in (c.get("carteiras") or ["ENCERRAMENTO"]):
            carteiras_contagem[cart] = carteiras_contagem.get(cart, 0) + 1

        if det:
            av = det["avaliacao"]
            sn = det["snapshot"]
            pends_etapas = [
                item.get("etapa", "Outros")
                for item in av.get("checklist", [])
                if item.get("status") in ("BLOQUEIO", "PENDENTE")
            ]
            c["etapas_impeditivas"] = pends_etapas
            c["pendencias_texto"] = " | ".join(av.get("pendencias") or [])
            c["numero_processo"] = sn.get("numero_processo", "")
            c["cpf"] = sn.get("cpf", "")
            c["comarca_uf"] = sn.get("comarca_uf", "")

            est = analisar_estagio_processual(sn)
            c["estagio_codigo"] = est["codigo"]
            c["estagio_rotulo"] = est["rotulo"]
            c["estagio_categoria"] = est["categoria"]
            c["estagio_ultima_data"] = est["ultima_data"]

            obf = analisar_obfs_detalhado(sn, regras)
            c["obf_total"] = obf["total_obfs"]
            c["obf_provisorias"] = obf["total_provisorias"]
            c["obf_definitivas"] = obf["total_definitivas"]
            c["obf_abertas"] = obf["total_abertas"]
            c["obf_msg_qtd"] = obf["qtd_msg_obf"]
            c["obf_situacao"] = obf["situacao"]

            perfil_obf = classificar_perfil_liminar_condenacao(av, obf, desfecho=desf)
            c["perfil_obf_codigo"] = perfil_obf["codigo"]
            c["perfil_obf_rotulo"] = perfil_obf["rotulo"]
            c["condenacao_sem_obf"] = bool(perfil_obf["risco_critico"])

            wkf = analisar_workflows_diferenciados(sn, regras)
            c["wkf_diferenciados_qtd"] = wkf["qtd_diferenciados"]
            c["wkf_abertos_qtd"] = wkf["qtd_abertos"]
            c["wkf_tags"] = list(dict.fromkeys(d["categoria"] for d in wkf["diferenciados"]))[:3]

            msgs_res = analisar_mensagens_completo(sn, regras)
            c["msg_total"] = msgs_res["total"]
            c["msg_nao_lidas"] = msgs_res["nao_lidas_escritorio"]
            c["msg_ultimo_lado"] = msgs_res["quem_falou_por_ultimo"]

            nlp_res = NLP_MENSAGENS.analisar_processo(
                sn.get("mensagens") or [],
                regras.get("escritorio_nome", "MASCARENHAS BARBOSA ADVOGADOS"),
            )
            c["pgto_recusado_banco"] = bool(nlp_res["pgto_recusado_ativo"])
            c["pgto_recusado_motivo"] = (nlp_res["ultima_recusa"] or {}).get("motivo_recusa", "")
            c["pgto_status_msg"] = nlp_res["status_pagamento_msg"]
            c["nlp_intencoes"] = [i["rotulo"] for i in nlp_res["intencoes_resumo"][:3]]
            c["obf_devolvida_msg"] = any(
                a.get("intencao") == "OBF_DEVOLVIDA_ERRO" for a in (nlp_res.get("alertas_obf_corpo") or [])
            )

            cbf = nlp_res.get("ciclo_bloqueio_falha") or {}
            c["bloq_culpado_relatorio"] = cbf.get("culpado_relatorio", "")
            c["bloq_motivo_ia"] = cbf.get("motivo_bloqueio", "")
            c["falha_status"] = cbf.get("status_falha", "SEM_FALHA")
            c["falha_rotulo"] = cbf.get("rotulo_falha", "Sem falha")
            c["falha_tipo"] = ", ".join(cbf.get("tipos_falha") or [])
            c["falha_classificacao"] = cbf.get("classificacao_falha", "SEM_FALHA")
            c["tem_falha_financeira"] = bool(cbf.get("tem_falha_financeira"))
            c["tem_falha_procedimento"] = bool(cbf.get("tem_falha_procedimento"))
            c["falha_pos_bloqueio"] = bool(cbf.get("falha_pos_bloqueio"))
            c["falha_valor_texto"] = cbf.get("valor_falha_texto", "")
            c["falha_valor_num"] = float(cbf.get("valor_falha_num") or 0.0)
            c["_falha_pct_cond"] = float(cbf.get("percentual_condenacao") or 0.0)
            c["falha_motivo_ia"] = cbf.get("motivo_falha", "")
            c["falha_quem_age"] = cbf.get("quem_age_falha", "Nenhum")
            if c["falha_quem_age"] == "Escritório":
                c["quem_agir_fin"] = "Escritório"
            elif c["falha_quem_age"] == "Banco" and c["quem_agir_fin"] == "Nenhum":
                c["quem_agir_fin"] = "Banco"

            # Métricas de mensagens financeiras / bloqueio
            temas_msg = av.get("analise_mensagens") or []
            for t in temas_msg:
                if not t.get("impede_encerramento"):
                    continue
                tnome = t.get("tema") or ""
                if tnome == "Bloqueio efetivado":
                    c["tem_msg_bloqueio"] = True
                elif tnome == "Aba financeira":
                    c["tem_msg_aba_fin"] = True
                elif tnome == "Risco bloqueio + Pagamento":
                    c["tem_msg_risco_pgto"] = True
                if tnome in ("Bloqueio efetivado", "Aba financeira", "Risco bloqueio + Pagamento"):
                    if t.get("quem_deve_agir") == "Escritório":
                        c["quem_agir_fin"] = "Escritório"
                    elif c["quem_agir_fin"] == "Nenhum" and t.get("quem_deve_agir") == "Banco":
                        c["quem_agir_fin"] = "Banco"
            if c["pgto_recusado_banco"] and c["quem_agir_fin"] == "Nenhum":
                c["quem_agir_fin"] = "Escritório"

            # Maior atraso em workflows de OBF
            max_atraso = 0
            for w in sn.get("workflows") or []:
                da = str(w.get("dias_atraso") or "").strip()
                if da.isdigit():
                    max_atraso = max(max_atraso, int(da))
            c["obf_max_atraso"] = max_atraso

            if st == "IMPEDIDO_ENCERRAMENTO":
                for etapa in pends_etapas:
                    motivos_contagem[etapa] = motivos_contagem.get(etapa, 0) + 1
                if pends_etapas == ["Documentos da Causa"]:
                    c["quase_apto"] = True
                    totais["quase_aptos"] += 1

                if perfil_obf["codigo"] == "CONDENACAO_SEM_NENHUMA_OBF":
                    alertas_criticos["condenacao_sem_nenhuma_obf"] += 1
                elif perfil_obf["codigo"] == "CONDENACAO_SO_PROVISORIA":
                    alertas_criticos["condenacao_so_provisoria"] += 1
                elif perfil_obf["codigo"] == "CONDENACAO_OBF_SO_MENSAGEM":
                    alertas_criticos["condenacao_obf_so_mensagem"] += 1

                if nlp_res["pgto_recusado_ativo"]:
                    alertas_criticos["pgto_recusado_banco"] += 1
                elif nlp_res["status_pagamento_msg"] == "EM_ESCLARECIMENTO":
                    alertas_criticos["pgto_em_esclarecimento"] += 1
                if nlp_res["tem_suspeita_obito_msg"]:
                    alertas_criticos["suspeita_obito_msg"] += 1

                # Contagem de estágios e OBFs nos processos impedidos/ativos
                ecod = est["codigo"]
                rotulos_grupo_estagio = {
                    "SUSPENSO_IRDR": "Suspenso (IRDR / Tema 1414)",
                    "AGUARDANDO_ACORDAO": "Aguardando Acórdão",
                    "CUMPRIMENTO_SENTENCA": "Cumprimento de Sentença",
                    "ACORDAO_NAO_PROVIDO": "Acórdão Não Provido",
                    "ACORDAO_PARCIAL": "Acórdão Parcialmente Provido",
                    "ACORDAO_PROVIDO": "Acórdão Provido",
                    "ACORDAO_NAO_CONHECIDO": "Acórdão Não Conhecido",
                    "ACORDAO_REFORMA": "Acórdão Reformou/Anulou",
                }
                if ecod not in estagios_contagem:
                    estagios_contagem[ecod] = {
                        "codigo": ecod,
                        "rotulo": rotulos_grupo_estagio.get(ecod, est["rotulo"]),
                        "qtd": 0,
                    }
                estagios_contagem[ecod]["qtd"] += 1

                if obf["total_obfs"] > 0:
                    obf_global["com_obf_wkf"] += 1
                if obf["total_provisorias"] > 0:
                    obf_global["com_obf_provisoria"] += 1
                if obf["total_definitivas"] > 0:
                    obf_global["com_obf_definitiva"] += 1
                if obf["situacao"] == "SO_PROVISORIA":
                    obf_global["so_provisoria_sem_def"] += 1
                if obf["total_abertas"] > 0:
                    obf_global["obf_em_aberto"] += 1
                if obf["qtd_msg_obf"] > 0:
                    obf_global["com_obf_msg"] += 1

            for fin in sn.get("financeiro", []):
                if (fin.get("estorno") or "").upper() == "SIM":
                    continue
                tipo = (fin.get("tipo_lancto") or "").upper()
                forma = (fin.get("forma_pagamento") or "").upper()
                val = _parse_brl(fin.get("valor") or "")
                if "CONDENA" in tipo:
                    c["valor_condenacao"] += val
                    totais["valor_condenacoes"] += val
                if "TRANSFERENCIA PERDA" in tipo and "BLOQUEIO" in forma:
                    c["qtd_bloqueio_total"] += 1
                    c["valor_bloqueio_total"] += val
                    if (fin.get("qtd_docs") or 0) <= 0:
                        c["qtd_bloqueio_sem_doc"] += 1
                        c["valor_bloqueio_sem_doc"] += val
                        totais["valor_bloqueio_sem_doc"] += val
                        totais["qtd_bloqueio_sem_doc"] += 1
            c["valor_bloqueio_total"] = round(c["valor_bloqueio_total"], 2)
            c["valor_bloqueio_sem_doc"] = round(c["valor_bloqueio_sem_doc"], 2)
            if c["qtd_bloqueio_sem_doc"] > 0 and c["quem_agir_fin"] == "Nenhum":
                c["quem_agir_fin"] = "Escritório"

            # Valor monetário aplica-se SOMENTE a Falha Financeira/Econômica (valor fixo na msg ou % da condenação)
            pct_cond = c.pop("_falha_pct_cond", 0.0)
            if c["tem_falha_financeira"]:
                if c["falha_valor_num"] <= 0 and pct_cond > 0 and c["valor_condenacao"] > 0:
                    c["falha_valor_num"] = round(c["valor_condenacao"] * (pct_cond / 100.0), 2)
                else:
                    c["falha_valor_num"] = round(c["falha_valor_num"], 2)
            else:
                c["falha_valor_num"] = 0.0

            if c["falha_status"] != "SEM_FALHA":
                falhas_financeiro["qtd_total"] += 1
                if c["tem_falha_financeira"]:
                    vf = c["falha_valor_num"]
                    falhas_financeiro["qtd_financeiras"] += 1
                    falhas_financeiro["total_aplicado"] += vf
                    if c["falha_status"] == "REVERTIDA_AFASTADA":
                        falhas_financeiro["qtd_revertidas"] += 1
                        falhas_financeiro["valor_revertido"] += vf
                    elif c["falha_status"] == "MANTIDA_PELO_BANCO":
                        falhas_financeiro["qtd_mantidas"] += 1
                        falhas_financeiro["valor_mantido"] += vf
                        falhas_financeiro["valor_nao_revertido"] += vf
                    else:
                        falhas_financeiro["qtd_pendentes"] += 1
                        falhas_financeiro["valor_pendente"] += vf
                        falhas_financeiro["valor_nao_revertido"] += vf
                if c["tem_falha_procedimento"]:
                    falhas_financeiro["qtd_procedimento"] += 1
                    if c["falha_status"] == "REVERTIDA_AFASTADA":
                        falhas_financeiro["qtd_proc_revertidas"] += 1
                    elif c["falha_status"] == "MANTIDA_PELO_BANCO":
                        falhas_financeiro["qtd_proc_mantidas"] += 1
                    else:
                        falhas_financeiro["qtd_proc_pendentes"] += 1

    totais["valor_condenacoes"] = round(totais["valor_condenacoes"], 2)
    totais["valor_bloqueio_sem_doc"] = round(totais["valor_bloqueio_sem_doc"], 2)
    for k in ("total_aplicado", "valor_revertido", "valor_nao_revertido", "valor_pendente", "valor_mantido"):
        falhas_financeiro[k] = round(falhas_financeiro[k], 2)

    top_motivos = [
        {"etapa": k, "qtd": v}
        for k, v in sorted(motivos_contagem.items(), key=lambda x: x[1], reverse=True)
    ]
    top_estagios = sorted(estagios_contagem.values(), key=lambda x: x["qtd"], reverse=True)

    resultado = {
        "totais": totais,
        "desfechos": desfechos,
        "gargalos": gargalos,
        "top_motivos": top_motivos,
        "top_estagios": top_estagios,
        "obf_global": obf_global,
        "alertas_criticos": alertas_criticos,
        "carteiras_contagem": carteiras_contagem,
        "falhas_financeiro": falhas_financeiro,
        "causas": causas,
    }
    _CACHE_METRICAS["sig"] = sig
    _CACHE_METRICAS["data"] = resultado
    return resultado


@app.get("/api/causas")
def listar_causas() -> dict[str, Any]:
    return _enriquecer_causas_com_metricas()


@app.get("/api/causas/exportar")
def exportar_causas_csv(
    desfecho: str | None = None,
    gargalo: str | None = None,
    fluxo: str | None = None,
    status: str | None = None,
    impedimento: str | None = None,
    estagio: str | None = None,
    alerta: str | None = None,
    carteira: str | None = None,
    quase_apto: bool = False,
    q: str | None = None,
) -> Response:
    """Exporta a seleção atual do gestor em CSV (UTF-8 BOM, separador ';') pronto para o Excel."""
    dados = _enriquecer_causas_com_metricas()
    causas = dados["causas"]

    filtradas = []
    q_up = (q or "").strip().upper()
    for c in causas:
        if desfecho and c.get("desfecho") != desfecho:
            continue
        if gargalo and c.get("gargalo") != gargalo:
            continue
        if fluxo and c.get("tipo_fluxo") != fluxo:
            continue
        if status and c.get("status_final") != status:
            continue
        if impedimento and impedimento not in (c.get("etapas_impeditivas") or []):
            continue
        if estagio and c.get("estagio_codigo") != estagio:
            continue
        if carteira and carteira.upper() not in (c.get("carteiras") or []):
            continue
        if alerta == "COND_SEM_OBF" and not (c.get("status_final") == "IMPEDIDO_ENCERRAMENTO" and c.get("condenacao_sem_obf")):
            continue
        if alerta == "COND_SO_PROV" and c.get("perfil_obf_codigo") != "CONDENACAO_SO_PROVISORIA":
            continue
        if alerta == "PGTO_RECUSADO" and not c.get("pgto_recusado_banco"):
            continue
        if alerta == "PGTO_ESCL" and c.get("pgto_status_msg") != "EM_ESCLARECIMENTO":
            continue
        if quase_apto and not c.get("quase_apto"):
            continue
        if q_up and q_up not in c["civ"].upper() and q_up not in (c.get("parte_contraria") or "").upper():
            continue
        filtradas.append(c)

    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")
    writer.writerow(
        [
            "CIV",
            "Nº Processo (CNJ)",
            "CPF",
            "Comarca / UF",
            "Parte Contrária",
            "Desfecho",
            "Estágio Processual",
            "Último Andamento",
            "Gargalo",
            "Dias Parado",
            "Fluxo",
            "Status Final",
            "Perfil OBF Condenação",
            "OBF Total (WKF)",
            "OBF Provisória",
            "OBF Definitiva",
            "OBF Mensagens",
            "Pgto Recusado Banco (IA)",
            "Motivo Recusa Pgto (IA)",
            "Culpado Bloqueio (Relatório IA)",
            "Tipo Falha (Ranking vs Financeira)",
            "Status Falha (IA)",
            "Falha Pós-Bloqueio",
            "Valor Falha Financeira (R$)",
            "Valor / Motivo Falha (IA)",
            "Intenções Mensagens (IA)",
            "WKFs Diferenciados",
            "Msgs (Total / Não Lidas)",
            "Quase Apto (Só Print)",
            "Valor Condenação (R$)",
            "Qtd Pendências",
            "Pendências",
            "Coletado em",
        ]
    )
    for c in filtradas:
        writer.writerow(
            [
                c["civ"],
                c.get("numero_processo", ""),
                c.get("cpf", ""),
                c.get("comarca_uf", ""),
                c.get("parte_contraria", ""),
                c.get("desfecho", ""),
                c.get("estagio_rotulo", ""),
                c.get("estagio_ultima_data", ""),
                c.get("gargalo", ""),
                c.get("dias_parado", 0),
                c.get("tipo_fluxo", ""),
                c.get("status_final", ""),
                c.get("perfil_obf_rotulo", ""),
                c.get("obf_total", 0),
                c.get("obf_provisorias", 0),
                c.get("obf_definitivas", 0),
                c.get("obf_msg_qtd", 0),
                "SIM" if c.get("pgto_recusado_banco") else "NÃO",
                c.get("pgto_recusado_motivo", ""),
                c.get("bloq_culpado_relatorio", ""),
                c.get("falha_tipo", ""),
                c.get("falha_rotulo", ""),
                "SIM" if c.get("falha_pos_bloqueio") else "NÃO",
                f"{c.get('falha_valor_num', 0.0):.2f}".replace(".", ","),
                " - ".join(x for x in [c.get("falha_valor_texto", ""), c.get("falha_motivo_ia", "")] if x),
                ", ".join(c.get("nlp_intencoes") or []),
                ", ".join(c.get("wkf_tags") or []),
                f"{c.get('msg_total', 0)} / {c.get('msg_nao_lidas', 0)}",
                "SIM" if c.get("quase_apto") else "NÃO",
                f"{c.get('valor_condenacao', 0.0):.2f}".replace(".", ","),
                c.get("qtd_pendencias", 0),
                c.get("pendencias_texto", ""),
                c.get("coletado_em", ""),
            ]
        )

    csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
    nome = f"bmg_encerramento_{datetime.now().strftime('%Y%m%d_%H%M')}.csv"
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{nome}"'},
    )


@app.post("/api/causas/reavaliar-todas")
def reavaliar_todas_causas() -> dict[str, Any]:
    avaliador = AvaliadorEncerramento(CONFIG_PATH)
    causas = db.listar_causas()
    reavaliadas = 0
    for c in causas:
        if c["status_final"] == "NAO_ENCONTRADO":
            continue
        data = db.obter_causa(c["civ"])
        if not data:
            continue
        snap = _carregar_snapshot_dict(data["snapshot"])
        nova_av = avaliador.avaliar(snap, ProcessoEntrada(civ=snap.civ))
        _salvar_resultado(snap.civ, snap, nova_av)
        reavaliadas += 1
    return {"ok": True, "reavaliadas": reavaliadas}


@app.get("/api/causas/{civ}")
def obter_causa(civ: str) -> dict[str, Any]:
    data = db.obter_causa(civ)
    if not data:
        raise HTTPException(status_code=404, detail=f"Causa {civ} não encontrada no SQLite.")
    regras = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    desf = _classificar_desfecho(data["snapshot"], data["avaliacao"].get("tipo_fluxo", ""))
    data["diagnostico"] = gerar_diagnostico_completo(data["snapshot"], data["avaliacao"], regras, desfecho=desf)
    return data


@app.post("/api/causas/{civ}/reavaliar")
def reavaliar_causa(civ: str, req: ReavaliarRequest) -> dict[str, Any]:
    data = db.obter_causa(civ)
    if not data:
        raise HTTPException(status_code=404, detail=f"Causa {civ} não encontrada no SQLite.")

    snap = _carregar_snapshot_dict(data["snapshot"])
    entrada = ProcessoEntrada(
        civ=snap.civ,
        houve_segundo_grau=req.houve_segundo_grau,
        exige_cancelamento_cartao=req.exige_cancelamento_cartao,
        obf_definitiva_esperada=req.obf_definitiva_esperada,  # type: ignore[arg-type]
    )
    avaliador = AvaliadorEncerramento(CONFIG_PATH)
    nova_avaliacao = avaliador.avaliar(snap, entrada)
    _salvar_resultado(snap.civ, snap, nova_avaliacao)
    av_dict = asdict(nova_avaliacao)
    sn_dict = asdict(snap)
    regras = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    desf = _classificar_desfecho(sn_dict, av_dict.get("tipo_fluxo", ""))
    return {
        "avaliacao": av_dict,
        "snapshot": sn_dict,
        "diagnostico": gerar_diagnostico_completo(sn_dict, av_dict, regras, desfecho=desf),
    }


@app.get("/api/regras")
def obter_regras() -> dict[str, Any]:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


@app.put("/api/regras")
def salvar_regras(regras: dict[str, Any]) -> dict[str, Any]:
    CONFIG_PATH.write_text(json.dumps(regras, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True}


# =========================================================================
# IMPORTADOR & FILA SQLITE
# =========================================================================
@app.get("/api/importador/fila")
def listar_fila_importacao() -> dict[str, Any]:
    itens = db.listar_fila()
    resumo = db.resumo_fila()
    snap = worker.snapshot()
    return {
        "resumo": resumo,
        "progresso": snap.get("progresso", {}),
        "civ_atual": snap.get("civ_atual", ""),
        "rpa_status": snap.get("status", "idle"),
        "itens": itens,
        "db_path": str(DB_PATH),
    }


@app.post("/api/importador/adicionar")
def adicionar_importacao(req: ImportarCivsRequest) -> dict[str, Any]:
    civs = [normalizar_civ(c) for c in req.civs if normalizar_civ(c)]
    if not civs:
        raise HTTPException(status_code=400, detail="Informe ao menos um código CIV.")
    adicionados = db.adicionar_fila(
        civs,
        houve_segundo_grau=req.houve_segundo_grau,
        exige_cancelamento_cartao=req.exige_cancelamento_cartao,
        carteira=req.carteira,
    )
    if req.iniciar_agora and (adicionados or db.obter_pendentes()):
        worker.disparar_processamento_fila()
    return {"ok": True, "adicionados": len(adicionados), "carteira": req.carteira, "itens": adicionados}


@app.post("/api/importador/upload")
def importar_arquivo(req: ImportarArquivoRequest) -> dict[str, Any]:
    try:
        raw = base64.b64decode(req.content_base64)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Arquivo inválido: {exc}")

    civs = _extrair_civs_de_arquivo(req.filename, raw)
    if not civs:
        raise HTTPException(status_code=400, detail="Nenhum código CIV (ex: CIV1234567) encontrado no arquivo.")

    adicionados = db.adicionar_fila(
        civs,
        houve_segundo_grau=req.houve_segundo_grau,
        exige_cancelamento_cartao=req.exige_cancelamento_cartao,
        carteira=req.carteira,
    )
    if req.iniciar_agora and (adicionados or db.obter_pendentes()):
        worker.disparar_processamento_fila()
    return {"ok": True, "encontrados": len(civs), "adicionados": len(adicionados), "carteira": req.carteira}


def _listar_civs_incompletos() -> dict[str, Any]:
    """Identifica causas ativas/impedidas com workflows cortados em 20, zerados ou mensagens sem corpo."""
    causas = db.listar_causas()
    wkf_20: list[str] = []
    wkf_0: list[str] = []
    msg_sem_corpo: list[str] = []
    unicos: list[str] = []
    vistos: set[str] = set()

    for c in causas:
        if c["status_final"] in ("JA_ENCERRADO", "NAO_ENCONTRADO"):
            continue
        det = db.obter_causa(c["civ"])
        if not det:
            continue
        sn = det["snapshot"]
        ws = sn.get("workflows") or []
        msgs = sn.get("mensagens") or []
        precisa = False
        if len(ws) == 20:
            wkf_20.append(c["civ"])
            precisa = True
        elif len(ws) == 0:
            wkf_0.append(c["civ"])
            precisa = True
        if msgs and any(not (m.get("corpo") or "").strip() for m in msgs):
            msg_sem_corpo.append(c["civ"])
            precisa = True
        if precisa and c["civ"] not in vistos:
            vistos.add(c["civ"])
            unicos.append(c["civ"])

    return {
        "wkf_truncados_20": len(wkf_20),
        "wkf_zerados": len(wkf_0),
        "msgs_sem_corpo": len(msg_sem_corpo),
        "total_unicos": len(unicos),
        "civs": unicos,
    }


@app.get("/api/importador/incompletos-resumo")
def resumo_incompletos() -> dict[str, Any]:
    info = _listar_civs_incompletos()
    return {
        "wkf_truncados_20": info["wkf_truncados_20"],
        "wkf_zerados": info["wkf_zerados"],
        "msgs_sem_corpo": info["msgs_sem_corpo"],
        "total_unicos": info["total_unicos"],
    }


@app.post("/api/importador/recoletar-incompletos")
def recoletar_incompletos(iniciar_agora: bool = True) -> dict[str, Any]:
    info = _listar_civs_incompletos()
    civs = info["civs"]
    if not civs:
        return {"ok": True, "adicionados": 0, "mensagem": "Todos os processos já estão completos!"}
    adicionados = db.adicionar_fila(civs)
    if iniciar_agora and (adicionados or db.obter_pendentes()):
        worker.disparar_processamento_fila()
    return {
        "ok": True,
        "total_incompletos": len(civs),
        "adicionados": len(adicionados),
    }


@app.post("/api/importador/recoletar-lote")
def recoletar_lote(req: RecoletarLoteRequest) -> dict[str, Any]:
    """Enfileira uma lista específica de CIVs (ex.: seleção filtrada de qualquer painel) para recoleta."""
    civs = [normalizar_civ(c) for c in req.civs if normalizar_civ(c)]
    if not civs:
        raise HTTPException(status_code=400, detail="Nenhum CIV na seleção atual para recoletar.")
    cart = (req.carteira or "ENCERRAMENTO").strip().upper() or "ENCERRAMENTO"
    adicionados = db.adicionar_fila(civs, carteira=cart)
    if req.iniciar_agora and (adicionados or db.obter_pendentes()):
        worker.disparar_processamento_fila()
    return {
        "ok": True,
        "total": len(civs),
        "adicionados": len(adicionados),
    }


@app.post("/api/importador/recoletar-nao-encontrados")
def recoletar_nao_encontrados(iniciar_agora: bool = True) -> dict[str, Any]:
    """Reenfileira todos os processos marcados como NAO_ENCONTRADO para nova tentativa no e-Xyon."""
    causas = db.listar_causas()
    civs = [c["civ"] for c in causas if c["status_final"] == "NAO_ENCONTRADO"]
    if not civs:
        return {"ok": True, "total": 0, "adicionados": 0}
    adicionados = db.adicionar_fila(civs)
    if iniciar_agora and (adicionados or db.obter_pendentes()):
        worker.disparar_processamento_fila()
    return {
        "ok": True,
        "total": len(civs),
        "adicionados": len(adicionados),
    }


@app.post("/api/importador/recoletar-todos")
def recoletar_todos(
    incluir_encerrados: bool = False,
    iniciar_agora: bool = True,
) -> dict[str, Any]:
    """Enfileira toda a base, excluindo apenas os processos já encerrados (JA_ENCERRADO), para recoleta completa."""
    causas = db.listar_causas()
    civs = [
        c["civ"]
        for c in causas
        if incluir_encerrados or c["status_final"] != "JA_ENCERRADO"
    ]
    encerrados_ignorados = len(causas) - len(civs)
    if not civs:
        return {"ok": True, "total": 0, "adicionados": 0, "ignorados_encerrados": encerrados_ignorados}
    adicionados = db.adicionar_fila(civs)
    if iniciar_agora and (adicionados or db.obter_pendentes()):
        worker.disparar_processamento_fila()
    return {
        "ok": True,
        "total": len(civs),
        "adicionados": len(adicionados),
        "ignorados_encerrados": encerrados_ignorados,
    }


@app.post("/api/importador/processar")
def processar_fila_pendente() -> dict[str, Any]:
    pendentes = db.obter_pendentes()
    if not pendentes:
        return {"ok": True, "mensagem": "Não há itens pendentes na fila."}
    worker.disparar_processamento_fila()
    return {"ok": True, "pendentes": len(pendentes)}


@app.post("/api/importador/reenviar-erros")
def reenviar_erros() -> dict[str, Any]:
    qtd = db.reenviar_erros_fila()
    if qtd > 0:
        worker.disparar_processamento_fila()
    return {"ok": True, "reenviados": qtd}


@app.post("/api/importador/abortar")
def abortar_fila() -> dict[str, Any]:
    removidos = worker.solicitar_abortar_fila()
    return {"ok": True, "removidos": removidos}


@app.delete("/api/importador/limpar")
def limpar_fila() -> dict[str, Any]:
    removidos = db.limpar_concluidos_fila()
    return {"ok": True, "removidos": removidos}


# =========================================================================
# SESSÃO & RPA
# =========================================================================
@app.get("/api/rpa/status")
def status_rpa() -> dict[str, Any]:
    return worker.snapshot()


@app.post("/api/sessao/conectar")
def conectar_sessao() -> dict[str, Any]:
    worker.solicitar_conexao()
    return {"ok": True}


@app.post("/api/sessao/desconectar")
def desconectar_sessao() -> dict[str, Any]:
    worker.solicitar_desconexao()
    return {"ok": True}


@app.post("/api/sessao/keep-alive")
def disparar_keep_alive() -> dict[str, Any]:
    worker.solicitar_keep_alive()
    return {"ok": True}


@app.post("/api/rpa/confirmar-login")
def confirmar_login() -> dict[str, Any]:
    worker.confirmar_login()
    return {"ok": True}


@app.post("/api/rpa/paineis")
def configurar_paineis(payload: dict[str, Any]) -> dict[str, Any]:
    qtd = int(payload.get("num_paineis", 5))
    qtd = max(1, min(5, qtd))
    with worker.lock:
        worker.num_paineis = qtd
    worker.add_log(f"Modo paralelo configurado para {qtd} painel(is) simultâneo(s).")
    return {"ok": True, "num_paineis": qtd}


@app.post("/api/rpa/executar")
def executar_rpa(req: ExecutarRpaRequest) -> dict[str, Any]:
    civs = [normalizar_civ(c) for c in req.civs if normalizar_civ(c)]
    if not civs:
        raise HTTPException(status_code=400, detail="Informe ao menos um CIV.")
    worker.enfileirar_avaliacao(req)
    return {"ok": True, "civs": civs}


def run_server(host: str = "127.0.0.1", port: int = 8080) -> None:
    uvicorn.run(app, host=host, port=port, log_level="warning", access_log=False)


if __name__ == "__main__":
    run_server()
