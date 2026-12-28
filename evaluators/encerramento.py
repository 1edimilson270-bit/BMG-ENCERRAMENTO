from __future__ import annotations

import json
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any

from evaluators.mensagens_inteligencia import AnalisadorMensagens
from models.processo import (
    AnaliseTemaMensagem,
    AndamentoItem,
    ItemChecklist,
    ItemWorkflow,
    LancamentoFinanceiro,
    ProcessoEntrada,
    ResultadoAvaliacaoEncerramento,
    SnapshotProcesso,
)


def normalizar(texto: str) -> str:
    """Remove acentos, normaliza espaços e converte para maiúsculas."""
    sem_acento = "".join(
        ch for ch in unicodedata.normalize("NFKD", texto or "") if not unicodedata.combining(ch)
    )
    return " ".join(sem_acento.upper().split())


def _contem_algum(texto: str, termos: list[str]) -> bool:
    t = normalizar(texto)
    return any(normalizar(termo) in t for termo in termos)


def _parse_data_br(valor: str) -> datetime:
    valor = (valor or "").strip()
    for fmt in ("%d/%m/%Y %H:%M", "%d/%m/%Y"):
        try:
            return datetime.strptime(valor, fmt)
        except ValueError:
            continue
    return datetime.min


class AvaliadorEncerramento:
    """
    Motor de regras completo da frente de Encerramento:
      - Fluxo 1: Processo SEM pagamento (extinto / improcedente)
      - Fluxo 2: Processo COM pagamento (condenação / bloqueio em conta)
    """

    def __init__(self, config_path: Path | None = None) -> None:
        if config_path is None:
            config_path = Path(__file__).resolve().parent.parent / "config" / "regras_encerramento.json"
        self.regras: dict[str, Any] = json.loads(config_path.read_text(encoding="utf-8"))
        self.analisador_mensagens = AnalisadorMensagens(self.regras)

    def avaliar(
        self,
        snap: SnapshotProcesso,
        entrada: ProcessoEntrada | None = None,
    ) -> ResultadoAvaliacaoEncerramento:
        entrada = entrada or ProcessoEntrada(civ=snap.civ)
        checklist: list[ItemChecklist] = []
        pendencias: list[str] = []

        # 1. Status da Causa (pré-filtro: não encerrar processo já encerrado)
        item_status = self._avaliar_status(snap)
        checklist.append(item_status)
        if item_status.status == "BLOQUEIO":
            return ResultadoAvaliacaoEncerramento(
                civ=snap.civ,
                status_final="JA_ENCERRADO",
                tipo_fluxo="INDEFINIDO",
                apto=False,
                resumo=item_status.mensagem,
                checklist=checklist,
                pendencias=[item_status.mensagem],
            )

        # 2. Financeiro (classifica Fluxo 1 vs. Fluxo 2 e valida Bloqueio em Conta)
        itens_fin, tem_pagamento = self._avaliar_financeiro(snap)
        checklist.extend(itens_fin)
        tipo_fluxo = "COM_PAGAMENTO" if tem_pagamento else "SEM_PAGAMENTO"

        # Verifica também pelos Andamentos se houve condenação (Procedente / Parcial Procedente),
        # pois mesmo sem liminar prévia (ou antes do pagamento), condenação EXIGE OBF definitiva!
        houve_condenacao_andamento = self._houve_condenacao_nos_andamentos(snap)
        exige_obf_definitiva = tem_pagamento or houve_condenacao_andamento

        # 3. Workflows (status concluído + OBF conforme o fluxo / condenação)
        item_wkf_status, item_wkf_obf = self._avaliar_workflows(
            snap, entrada, exige_obf_condenacao=exige_obf_definitiva
        )
        checklist.extend([item_wkf_status, item_wkf_obf])

        # 4. Mensagens (Inteligência dos 6 temas da planilha + não lidas)
        itens_msg, analise_mensagens = self._avaliar_mensagens(snap)
        checklist.extend(itens_msg)

        # 5. Andamentos (cronologia de sentenças e acórdãos com Docs >= 1)
        item_anda = self._avaliar_andamentos(snap, entrada, com_pagamento=tem_pagamento)
        checklist.append(item_anda)

        # 6. Documentos da Causa (incluindo ANDAMENTO DO PROCESSO - PRINT)
        item_docs = self._avaliar_documentos_causa(snap)
        checklist.append(item_docs)

        for item in checklist:
            if item.status in ("BLOQUEIO", "PENDENTE"):
                pendencias.append(f"[{item.etapa}] {item.mensagem}")

        apto = len(pendencias) == 0
        status_final = "APTO_ENCERRAMENTO" if apto else "IMPEDIDO_ENCERRAMENTO"
        rotulo_fluxo = "com pagamento" if tem_pagamento else "sem pagamento"
        resumo = (
            f"Processo {rotulo_fluxo} aprovado em todas as verificações de encerramento no e-Xyon."
            if apto
            else f"Processo {rotulo_fluxo} impedido para encerramento ({len(pendencias)} pendência(s) encontrada(s))."
        )

        return ResultadoAvaliacaoEncerramento(
            civ=snap.civ,
            status_final=status_final,
            tipo_fluxo=tipo_fluxo,
            apto=apto,
            resumo=resumo,
            checklist=checklist,
            pendencias=pendencias,
            analise_mensagens=analise_mensagens,
        )

    def _avaliar_status(self, snap: SnapshotProcesso) -> ItemChecklist:
        if snap.status is None:
            return ItemChecklist(
                etapa="Status",
                status="PENDENTE",
                mensagem="Não foi possível confirmar o status da causa na aba Status.",
            )
        if not snap.status.ativo:
            return ItemChecklist(
                etapa="Status",
                status="BLOQUEIO",
                mensagem=f"Processo já está encerrado/inativo no e-Xyon (situação: {snap.status.situacao_bruta}).",
                evidencias=[{"situacao": snap.status.situacao_bruta}],
            )
        return ItemChecklist(
            etapa="Status",
            status="OK",
            mensagem=f"Processo ativo no e-Xyon ({snap.status.situacao_bruta}).",
        )

    def _avaliar_financeiro(self, snap: SnapshotProcesso) -> tuple[list[ItemChecklist], bool]:
        cfg = self.regras["financeiro"]
        tipos_condenacao = cfg["tipos_pagamento_condenacao"]
        tipos_transf_perda = cfg.get("tipos_transferencia_perda", ["TRANSFERENCIA PERDA"])
        formas_bloqueio = cfg.get("formas_bloqueio_conta", ["BLOQUEIO EM CONTA"])
        ignorar_estornados = cfg.get("ignorar_estornados", True)

        pagamentos_condenacao: list[LancamentoFinanceiro] = []
        bloqueios_em_conta: list[LancamentoFinanceiro] = []
        bloqueios_sem_doc: list[LancamentoFinanceiro] = []

        for l in snap.financeiro:
            if ignorar_estornados and normalizar(l.estorno) == "SIM":
                continue
            if _contem_algum(l.tipo_lancto, tipos_condenacao):
                pagamentos_condenacao.append(l)

            eh_transf_perda = _contem_algum(l.tipo_lancto, tipos_transf_perda)
            eh_bloqueio_conta = _contem_algum(l.forma_pagamento, formas_bloqueio)
            if eh_transf_perda and eh_bloqueio_conta:
                bloqueios_em_conta.append(l)
                if l.qtd_docs <= 0:
                    bloqueios_sem_doc.append(l)

        tem_pagamento = bool(pagamentos_condenacao or bloqueios_em_conta)
        itens: list[ItemChecklist] = []

        if pagamentos_condenacao:
            itens.append(
                ItemChecklist(
                    etapa="Financeiro - Pagamentos",
                    status="INFO",
                    mensagem=(
                        f"Identificado(s) {len(pagamentos_condenacao)} lançamento(s) de PAGAMENTO DE CONDENAÇÃO "
                        f"({len(snap.financeiro)} lançamento(s) analisado(s)) — aplicado Fluxo 2 (Com Pagamento)."
                    ),
                    evidencias=[
                        {
                            "cod_lancto": p.cod_lancto,
                            "tipo_lancto": p.tipo_lancto,
                            "valor": p.valor,
                            "data_pagamento": p.data_pagamento,
                            "status": p.status,
                            "qtd_docs": p.qtd_docs,
                        }
                        for p in pagamentos_condenacao
                    ],
                )
            )
        elif bloqueios_em_conta:
            itens.append(
                ItemChecklist(
                    etapa="Financeiro - Pagamentos",
                    status="INFO",
                    mensagem=(
                        f"Identificado(s) {len(bloqueios_em_conta)} lançamento(s) de TRANSFERÊNCIA PERDA / BLOQUEIO EM CONTA "
                        f"— aplicado Fluxo 2 (Com Pagamento)."
                    ),
                )
            )
        else:
            itens.append(
                ItemChecklist(
                    etapa="Financeiro - Pagamentos",
                    status="OK",
                    mensagem=(
                        f"Nenhum pagamento de condenação ou bloqueio em conta encontrado "
                        f"({len(snap.financeiro)} lançamento(s) analisado(s)) — aplicado Fluxo 1 (Sem Pagamento)."
                    ),
                )
            )

        # Regra específica de Bloqueio em Conta (TRANSFERENCIA PERDA + BLOQUEIO EM CONTA exige Docs >= 1)
        if bloqueios_sem_doc:
            itens.append(
                ItemChecklist(
                    etapa="Financeiro - Bloqueio em Conta",
                    status="BLOQUEIO",
                    mensagem=(
                        f"Existem {len(bloqueios_sem_doc)} lançamento(s) de TRANSFERÊNCIA PERDA / BLOQUEIO EM CONTA "
                        f"SEM documento anexado (Docs = 0)."
                    ),
                    evidencias=[
                        {
                            "cod_lancto": b.cod_lancto,
                            "tipo_lancto": b.tipo_lancto,
                            "forma_pagamento": b.forma_pagamento,
                            "valor": b.valor,
                            "data_pagamento": b.data_pagamento,
                            "qtd_docs": b.qtd_docs,
                        }
                        for b in bloqueios_sem_doc
                    ],
                )
            )
        elif bloqueios_em_conta:
            itens.append(
                ItemChecklist(
                    etapa="Financeiro - Bloqueio em Conta",
                    status="OK",
                    mensagem=(
                        f"Todos os {len(bloqueios_em_conta)} lançamento(s) de TRANSFERÊNCIA PERDA / BLOQUEIO EM CONTA "
                        f"possuem documento anexado (Docs >= 1)."
                    ),
                )
            )

        return itens, tem_pagamento

    def _houve_condenacao_nos_andamentos(self, snap: SnapshotProcesso) -> bool:
        """
        Retorna True se a última decisão válida nos andamentos for PROCEDENTE ou PARCIAL PROCEDENTE
        (ou acórdão provido/parcialmente provido ao autor), indicando condenação do BMG.
        """
        cfg = self.regras["andamentos"]
        fases_sentenca = cfg["fases_sentenca"]
        fases_acordao = cfg["fases_acordao"]

        decisoes: list[tuple[AndamentoItem, str]] = []
        for a in snap.andamentos:
            if a.tipo_registro == "WORKFLOW":
                continue
            fase_norm = normalizar(a.fase).replace("CUMPRIMENTO DE SENTENCA", "")
            if _contem_algum(fase_norm, fases_acordao) or _contem_algum(fase_norm, fases_sentenca):
                decisoes.append((a, fase_norm))

        if not decisoes:
            return False

        decisoes.sort(
            key=lambda par: (
                _parse_data_br(par[0].data_andamento),
                _parse_data_br(par[0].data_cadastro),
                int(par[0].numero) if par[0].numero.isdigit() else 0,
            )
        )

        for _, fase in reversed(decisoes):
            if "IMPROCEDENT" in fase or "EXTINC" in fase or "EXTINT" in fase or "SEM RESOLUCAO" in fase:
                return False
            if "PROCEDENT" in fase or ("PARCIAL" in fase and "PROVIDO" in fase):
                return True
        return False

    def _avaliar_workflows(
        self,
        snap: SnapshotProcesso,
        entrada: ProcessoEntrada,
        exige_obf_condenacao: bool,
    ) -> tuple[ItemChecklist, ItemChecklist]:
        cfg = self.regras["workflow"]
        status_ok = [normalizar(s) for s in cfg["status_concluido"]]

        # 3A. Todos os workflows precisam estar concluídos
        abertos = [w for w in snap.workflows if normalizar(w.status) not in status_ok]
        if abertos:
            item_status = ItemChecklist(
                etapa="Workflow - Status Geral",
                status="BLOQUEIO",
                mensagem=f"Existem {len(abertos)} tarefa(s) de workflow NÃO concluída(s).",
                evidencias=[
                    {
                        "id": w.workflow_id,
                        "workflow": w.workflow,
                        "fluxo": w.fluxo,
                        "tarefa": w.tarefa,
                        "status": w.status,
                    }
                    for w in abertos
                ],
            )
        else:
            item_status = ItemChecklist(
                etapa="Workflow - Status Geral",
                status="OK",
                mensagem=f"Todos os {len(snap.workflows)} registro(s) de workflow estão Concluídos.",
            )

        # 3B. Análise específica de OBF
        obf_ids = cfg["obf_identificadores_gerais"]
        prov_kw = cfg["obf_provisoria_palavras_chave"]
        def_map: dict[str, list[str]] = cfg["obf_definitiva"]

        def _texto_wkf(w: ItemWorkflow) -> str:
            return f"{w.workflow} {w.fluxo} {w.tarefa}"

        workflows_obf = [w for w in snap.workflows if _contem_algum(_texto_wkf(w), obf_ids)]
        obfs_provisorias = [w for w in workflows_obf if _contem_algum(_texto_wkf(w), prov_kw)]

        # Busca OBF definitiva concluída em TODOS os workflows (mesmo que o título não contenha a sigla "OBF")
        obfs_definitivas_concluidas: dict[str, list[ItemWorkflow]] = {
            categoria: [
                w
                for w in snap.workflows
                if _contem_algum(_texto_wkf(w), kws) and normalizar(w.status) in status_ok
            ]
            for categoria, kws in def_map.items()
        }

        # --- CASOS DE CONDENAÇÃO (com pagamento OU sentença/acórdão procedente/parcial):
        #     OBF definitiva OBRIGATÓRIA mesmo sem nenhuma liminar prévia! ---
        if exige_obf_condenacao:
            permitidas = cfg.get(
                "obf_definitiva_com_pagamento",
                ["liquidacao", "implantacao", "cancelamento_cartao"],
            )
            encontradas = [
                (cat, obfs_definitivas_concluidas[cat])
                for cat in permitidas
                if obfs_definitivas_concluidas.get(cat)
            ]
            if encontradas:
                cats_str = ", ".join(cat for cat, _ in encontradas)
                item_obf = ItemChecklist(
                    etapa="Workflow - OBF Definitiva",
                    status="OK",
                    mensagem=f"OBF definitiva obrigatória localizada e concluída ({cats_str}).",
                    evidencias=[
                        {"categoria": cat, "id": w.workflow_id, "workflow": w.workflow, "fluxo": w.fluxo}
                        for cat, ws in encontradas
                        for w in ws[:2]
                    ],
                )
            else:
                item_obf = ItemChecklist(
                    etapa="Workflow - OBF Definitiva",
                    status="BLOQUEIO",
                    mensagem=(
                        "Caso de condenação (mesmo sem liminar prévia) EXIGE OBF definitiva concluída "
                        "(Implantação, Liquidação ou Cancelamento do Plástico/Cartão) — risco de cobrança ativa na conta do autor."
                    ),
                )
            return item_status, item_obf

        # --- FLUXO 1 (SEM PAGAMENTO) ---
        if entrada.exige_cancelamento_cartao:
            if obfs_definitivas_concluidas.get("cancelamento_cartao"):
                item_obf = ItemChecklist(
                    etapa="Workflow - OBF",
                    status="OK",
                    mensagem="OBF de cancelamento de cartão localizada e concluída.",
                )
            else:
                item_obf = ItemChecklist(
                    etapa="Workflow - OBF",
                    status="BLOQUEIO",
                    mensagem="Processo sinalizado com ordem de cancelamento de cartão, mas não há workflow de cancelamento concluído.",
                )
            return item_status, item_obf

        if not workflows_obf:
            item_obf = ItemChecklist(
                etapa="Workflow - OBF",
                status="OK",
                mensagem="Nenhum workflow de OBF localizado na causa.",
            )
            return item_status, item_obf

        if obfs_provisorias:
            esperada = entrada.obf_definitiva_esperada or "revogacao"
            if obfs_definitivas_concluidas.get(esperada):
                item_obf = ItemChecklist(
                    etapa="Workflow - OBF",
                    status="OK",
                    mensagem=f"OBF provisória (suspensão/recálculo) devidamente fechada por OBF definitiva de '{esperada}' concluída.",
                )
            else:
                item_obf = ItemChecklist(
                    etapa="Workflow - OBF",
                    status="BLOQUEIO",
                    mensagem=(
                        f"Identificada(s) {len(obfs_provisorias)} OBF(s) provisória(s) (suspensão/recálculo), "
                        f"mas NÃO foi encontrado workflow concluído de OBF definitiva ({esperada})."
                    ),
                    evidencias=[
                        {"id": w.workflow_id, "workflow": w.workflow, "fluxo": w.fluxo, "status": w.status}
                        for w in obfs_provisorias
                    ],
                )
        else:
            item_obf = ItemChecklist(
                etapa="Workflow - OBF",
                status="OK",
                mensagem=f"{len(workflows_obf)} registro(s) de OBF encontrado(s), sem pendência de revogação.",
            )

        return item_status, item_obf

    def _avaliar_mensagens(
        self, snap: SnapshotProcesso
    ) -> tuple[list[ItemChecklist], list[AnaliseTemaMensagem]]:
        temas = self.analisador_mensagens.analisar(snap.mensagens)
        impeditivos = [t for t in temas if t.impede_encerramento]
        informativos = [t for t in temas if not t.impede_encerramento]

        itens: list[ItemChecklist] = []
        if not impeditivos:
            escritorio = normalizar(self.regras["escritorio_nome"])
            abertas_outros = [
                m for m in snap.mensagens if m.aberta and escritorio not in normalizar(m.para)
            ]
            extra = (
                f" ({len(abertas_outros)} mensagem(ns) aberta(s) de outro escritório ignorada(s))."
                if abertas_outros
                else ""
            )
            info_extra = (
                f" Temas acompanhados sem impedimento: {', '.join(t.tema for t in informativos)}."
                if informativos
                else ""
            )
            itens.append(
                ItemChecklist(
                    etapa="Mensagens",
                    status="OK",
                    mensagem=f"Nenhum impedimento encontrado nos 6 temas de mensagens.{extra}{info_extra}",
                )
            )
        else:
            for t in impeditivos:
                itens.append(
                    ItemChecklist(
                        etapa=f"Mensagens - {t.tema}",
                        status="BLOQUEIO",
                        mensagem=f"[{t.quem_deve_agir}] {t.tipo_situacao} — {t.status} ({t.qtd_mensagens} msg).",
                        evidencias=t.evidencias,
                    )
                )
            for t in informativos:
                itens.append(
                    ItemChecklist(
                        etapa=f"Mensagens - {t.tema}",
                        status="INFO",
                        mensagem=t.resumo,
                        evidencias=t.evidencias,
                    )
                )

        return itens, temas

    def _avaliar_andamentos(
        self, snap: SnapshotProcesso, entrada: ProcessoEntrada, com_pagamento: bool = False
    ) -> ItemChecklist:
        cfg = self.regras["andamentos"]
        fases_sentenca = cfg["fases_sentenca"]
        fases_acordao = cfg["fases_acordao"]

        def _classificar_decisao(a: AndamentoItem) -> str | None:
            if a.tipo_registro == "WORKFLOW":
                return None
            fase_norm = normalizar(a.fase)
            if _contem_algum(fase_norm, fases_acordao):
                return "ACORDAO"
            # Evita falso positivo em fases de execução como "CUMPRIMENTO DE SENTENCA: AGUARDANDO..."
            fase_sem_cumprimento = fase_norm.replace("CUMPRIMENTO DE SENTENCA", "")
            if _contem_algum(fase_sem_cumprimento, fases_sentenca):
                return "SENTENCA"
            return None

        decisoes: list[tuple[str, AndamentoItem]] = []
        for a in snap.andamentos:
            tipo = _classificar_decisao(a)
            if tipo:
                decisoes.append((tipo, a))

        decisoes.sort(
            key=lambda par: (
                _parse_data_br(par[1].data_andamento),
                _parse_data_br(par[1].data_cadastro),
                int(par[1].numero) if par[1].numero.isdigit() else 0,
            )
        )

        sentencas = [a for tipo, a in decisoes if tipo == "SENTENCA"]
        acordaos = [a for tipo, a in decisoes if tipo == "ACORDAO"]

        if not sentencas:
            return ItemChecklist(
                etapa="Andamentos - Decisões",
                status="BLOQUEIO",
                mensagem="Nenhum andamento de SENTENÇA encontrado em todas as páginas de andamentos.",
            )

        problemas: list[str] = []
        evidencias: list[dict[str, Any]] = []

        ultima_sentenca = sentencas[-1]
        sentencas_com_doc = [s for s in sentencas if s.qtd_docs > 0]
        if not sentencas_com_doc:
            problemas.append("Andamento de sentença encontrado, mas SEM documento anexado (Docs = 0).")
        elif ultima_sentenca.qtd_docs == 0:
            mesma_fase_com_doc = any(
                normalizar(s.fase) == normalizar(ultima_sentenca.fase) and s.qtd_docs > 0
                for s in sentencas
            )
            if not mesma_fase_com_doc:
                problemas.append(
                    f"Última sentença ({ultima_sentenca.data_andamento} - {ultima_sentenca.fase}) está SEM documento anexado (Docs = 0)."
                )

        houve_2grau = entrada.houve_segundo_grau if entrada.houve_segundo_grau is not None else len(acordaos) > 0
        if houve_2grau:
            if not acordaos:
                problemas.append("Processo com 2º grau, mas nenhum andamento de ACÓRDÃO foi encontrado.")
            else:
                acordaos_com_doc = [ac for ac in acordaos if ac.qtd_docs > 0]
                ultimo_acordao = acordaos[-1]
                if not acordaos_com_doc:
                    problemas.append("Andamento de acórdão encontrado, mas SEM documento anexado (Docs = 0).")
                elif ultimo_acordao.qtd_docs == 0:
                    mesma_fase_com_doc = any(
                        normalizar(ac.fase) == normalizar(ultimo_acordao.fase) and ac.qtd_docs > 0
                        for ac in acordaos
                    )
                    if not mesma_fase_com_doc:
                        problemas.append(
                            f"Último acórdão ({ultimo_acordao.data_andamento} - {ultimo_acordao.fase}) está SEM documento anexado (Docs = 0)."
                        )

        for tipo, d in decisoes:
            evidencias.append(
                {
                    "tipo": tipo,
                    "numero": d.numero,
                    "data": d.data_andamento,
                    "fase": d.fase,
                    "qtd_docs": d.qtd_docs,
                    "pagina": d.pagina,
                }
            )

        # Checagem de inconsistência: processo com pagamento mas última decisão nos andamentos é Improcedente/Extinto
        ultima_tipo, ultima_dec = decisoes[-1]
        fase_ultima_norm = normalizar(ultima_dec.fase)
        if com_pagamento and (
            "IMPROCEDENT" in fase_ultima_norm
            or "EXTINC" in fase_ultima_norm
            or "EXTINT" in fase_ultima_norm
            or "SEM RESOLUCAO" in fase_ultima_norm
        ):
            problemas.append(
                f"PROCESSO DESATUALIZADO: houve pagamento/condenação no Financeiro, mas a última decisão nos andamentos é '{ultima_dec.fase}' ({ultima_dec.data_andamento})."
            )

        if problemas:
            return ItemChecklist(
                etapa="Andamentos - Decisões",
                status="BLOQUEIO",
                mensagem=" ".join(problemas),
                evidencias=evidencias,
            )

        return ItemChecklist(
            etapa="Andamentos - Decisões",
            status="OK",
            mensagem=(
                f"Cadeia decisória válida ({len(sentencas)} sentença(s), {len(acordaos)} acórdão(s)). "
                f"Última decisão: {ultima_tipo} em {ultima_dec.data_andamento} ({ultima_dec.fase})."
            ),
            evidencias=evidencias,
        )

    def _avaliar_documentos_causa(self, snap: SnapshotProcesso) -> ItemChecklist:
        obrigatorios = self.regras["documentos_causa"]["obrigatorios_encerramento"]
        faltando: list[str] = []

        for doc_obrig in obrigatorios:
            encontrado = any(
                normalizar(doc_obrig) in normalizar(f"{d.tipo} {d.nome} {d.observacao}")
                for d in snap.documentos_causa
            )
            if not encontrado:
                faltando.append(doc_obrig)

        if faltando:
            return ItemChecklist(
                etapa="Documentos da Causa",
                status="PENDENTE",
                mensagem=f"Documento(s) obrigatório(s) ausente(s) na causa: {', '.join(faltando)}.",
                evidencias=[{"faltando": faltando, "total_docs_causa": len(snap.documentos_causa)}],
            )

        return ItemChecklist(
            etapa="Documentos da Causa",
            status="OK",
            mensagem=f"Todos os documentos obrigatórios estão anexados ({len(snap.documentos_causa)} documento(s) na causa).",
        )
