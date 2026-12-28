from __future__ import annotations

import unicodedata
from datetime import datetime
from typing import Any

from models.processo import AnaliseTemaMensagem, MensagemItem


def _norm(texto: str) -> str:
    sem_acento = "".join(
        ch for ch in unicodedata.normalize("NFKD", texto or "") if not unicodedata.combining(ch)
    )
    return " ".join(sem_acento.upper().split())


def _contem_algum(texto: str, termos: list[str]) -> bool:
    t = _norm(texto)
    return any(_norm(termo) in t for termo in termos)


def _parse_dt(valor: str) -> datetime:
    valor = (valor or "").strip()
    for fmt in ("%d/%m/%Y %H:%M", "%d/%m/%Y"):
        try:
            return datetime.strptime(valor, fmt)
        except ValueError:
            continue
    return datetime.min


class AnalisadorMensagens:
    """
    Inteligência de classificação de mensagens baseada nos 6 temas da planilha
    Gestao_Encerramento_Mascarenhas_x_Banco:
      1. Não lidas
      2. Aba financeira
      3. Bloqueio efetivado
      4. Risco bloqueio + Pagamento
      5. Gestão de apólice
      6. Falha financeira
    """

    def __init__(self, regras: dict[str, Any]) -> None:
        self.regras = regras
        self.escritorio = _norm(regras.get("escritorio_nome", "MASCARENHAS BARBOSA ADVOGADOS"))
        self.cfg_temas = regras.get("mensagens_temas", {})

    def _eh_escritorio(self, campo: str) -> bool:
        return self.escritorio in _norm(campo)

    def _envolve_escritorio(self, m: MensagemItem) -> bool:
        return self._eh_escritorio(m.de) or self._eh_escritorio(m.para)

    def _eh_do_banco(self, m: MensagemItem) -> bool:
        return (not self._eh_escritorio(m.de)) and self._eh_escritorio(m.para)

    def _evidencia(self, m: MensagemItem) -> dict[str, Any]:
        return {
            "data": m.data,
            "assunto": m.assunto,
            "de": m.de,
            "para": m.para,
            "aberta": m.aberta,
            "trecho": (m.corpo or "")[:240],
        }

    def analisar(self, mensagens: list[MensagemItem]) -> list[AnaliseTemaMensagem]:
        """Analisa todas as mensagens da causa em ordem cronológica e devolve os temas detectados."""
        relevantes = [m for m in mensagens if self._envolve_escritorio(m)]
        relevantes.sort(key=lambda m: _parse_dt(m.data))

        resultados: list[AnaliseTemaMensagem] = []

        # 1. Não lidas (mensagens abertas/vermelhas enviadas ao escritório)
        res_nao_lidas = self._analisar_nao_lidas(relevantes)
        if res_nao_lidas:
            resultados.append(res_nao_lidas)

        # 2. Aba financeira
        res_aba_fin, dt_aba_regularizada = self._analisar_aba_financeira(relevantes)
        if res_aba_fin:
            resultados.append(res_aba_fin)

        # 3. Bloqueio efetivado (considera regularização da aba financeira posterior)
        res_bloq = self._analisar_bloqueio_efetivado(relevantes, dt_aba_regularizada)
        if res_bloq:
            resultados.append(res_bloq)

        # 4. Risco bloqueio + Pagamento
        res_risco = self._analisar_risco_pagamento(relevantes)
        if res_risco:
            resultados.append(res_risco)

        # 5. Gestão de apólice
        res_apolice = self._analisar_gestao_apolice(relevantes)
        if res_apolice:
            resultados.append(res_apolice)

        # 6. Falha financeira
        res_falha = self._analisar_falha_financeira(relevantes)
        if res_falha:
            resultados.append(res_falha)

        return resultados

    def _analisar_nao_lidas(self, msgs: list[MensagemItem]) -> AnaliseTemaMensagem | None:
        abertas_para_nos = [m for m in msgs if m.aberta and self._eh_escritorio(m.para)]
        if not abertas_para_nos:
            return None

        palavras_ciencia = self.cfg_temas.get("apenas_ciencia_palavras", [])
        exigem_acao = []
        apenas_ciencia = []
        for m in abertas_para_nos:
            texto = f"{m.assunto} {m.corpo}"
            if palavras_ciencia and _contem_algum(texto, palavras_ciencia):
                apenas_ciencia.append(m)
            else:
                exigem_acao.append(m)

        ultima = abertas_para_nos[-1]
        if exigem_acao:
            tipo = "Exige resposta/ação"
            resumo = f"{len(exigem_acao)} mensagem(ns) não lida(s) exigindo ação/resposta do escritório."
            if apenas_ciencia:
                resumo += f" (+ {len(apenas_ciencia)} apenas ciência)."
        else:
            tipo = "Apenas ciência (compras/saques/pagamento espontâneo)"
            resumo = f"{len(apenas_ciencia)} mensagem(ns) não lida(s) informativa(s) (apenas ciência — precisam ser lidas)."

        return AnaliseTemaMensagem(
            tema="Não lidas",
            tipo_situacao=tipo,
            status="Mensagem não lida",
            impede_encerramento=True,
            quem_deve_agir="Escritório",
            ultima_data=ultima.data,
            resumo=resumo,
            qtd_mensagens=len(abertas_para_nos),
            evidencias=[self._evidencia(m) for m in abertas_para_nos[-5:]],
        )

    def _analisar_aba_financeira(self, msgs: list[MensagemItem]) -> tuple[AnaliseTemaMensagem | None, datetime | None]:
        cfg = self.cfg_temas.get("aba_financeira", {})
        assuntos = cfg.get("assuntos", [])
        termos_ok = cfg.get("termos_resolvido", [])

        grupo = [m for m in msgs if _contem_algum(m.assunto, assuntos)]
        if not grupo:
            return None, None

        # Verifica se o banco confirmou regularização após a última solicitação
        dt_regularizada: datetime | None = None
        ultima = grupo[-1]
        for m in grupo:
            if self._eh_do_banco(m) and _contem_algum(f"{m.assunto} {m.corpo}", termos_ok):
                dt_regularizada = _parse_dt(m.data)

        if dt_regularizada and dt_regularizada >= _parse_dt(ultima.data):
            return None, dt_regularizada

        ultima_banco = self._eh_do_banco(ultima)
        status = (
            "Pendente – aguarda escritório"
            if ultima_banco
            else "Em andamento – escritório respondeu, aguarda banco"
        )
        quem = "Escritório" if ultima_banco else "Banco"
        return (
            AnaliseTemaMensagem(
                tema="Aba financeira",
                tipo_situacao="Aba financeira pendente",
                status=status,
                impede_encerramento=True,
                quem_deve_agir=quem,
                ultima_data=ultima.data,
                resumo=f"Última interação em {ultima.data} ({ultima.assunto}) — {status}.",
                qtd_mensagens=len(grupo),
                evidencias=[self._evidencia(m) for m in grupo[-3:]],
            ),
            dt_regularizada,
        )

    def _analisar_bloqueio_efetivado(
        self, msgs: list[MensagemItem], dt_aba_regularizada: datetime | None
    ) -> AnaliseTemaMensagem | None:
        cfg = self.cfg_temas.get("bloqueio_efetivado", {})
        assuntos = cfg.get("assuntos", [])
        ignorar = cfg.get("ignorar_assuntos", [])
        termos_ok = cfg.get("termos_resolvido", [])

        grupo = [
            m
            for m in msgs
            if _contem_algum(m.assunto, assuntos) and not _contem_algum(m.assunto, ignorar)
        ]
        if not grupo:
            return None

        ultima = grupo[-1]
        dt_ultima = _parse_dt(ultima.data)

        # Resolvido se a aba financeira foi regularizada depois do bloqueio ou desbloqueio integral confirmado
        if dt_aba_regularizada and dt_aba_regularizada >= dt_ultima:
            return None
        if self._eh_do_banco(ultima) and _contem_algum(f"{ultima.assunto} {ultima.corpo}", termos_ok):
            return None

        eh_transferencia = any("TRANSFERENCIA" in _norm(m.assunto) for m in grupo)
        tipo = (
            "Bloqueio efetivado – valor transferido"
            if eh_transferencia
            else "Bloqueio efetivado – bloqueio ativo"
        )
        ultima_banco = self._eh_do_banco(ultima)
        status = (
            "Pendente – aguarda escritório"
            if ultima_banco
            else "Em andamento – escritório respondeu, aguarda banco"
        )
        quem = "Escritório" if ultima_banco else "Banco"

        return AnaliseTemaMensagem(
            tema="Bloqueio efetivado",
            tipo_situacao=tipo,
            status=status,
            impede_encerramento=True,
            quem_deve_agir=quem,
            ultima_data=ultima.data,
            resumo=f"{tipo} ({len(grupo)} msg(s)) — última em {ultima.data}: {status}.",
            qtd_mensagens=len(grupo),
            evidencias=[self._evidencia(m) for m in grupo[-3:]],
        )

    def _analisar_risco_pagamento(self, msgs: list[MensagemItem]) -> AnaliseTemaMensagem | None:
        cfg = self.cfg_temas.get("risco_bloqueio_pagamento", {})
        assuntos = cfg.get("assuntos", [])
        termos_ok = cfg.get("termos_resolvido", [])

        grupo = [m for m in msgs if _contem_algum(m.assunto, assuntos)]
        if not grupo:
            return None

        # Regra da planilha: pedido de pagamento enviado pelo escritório SEM nenhuma mensagem do banco não entra
        msgs_banco = [m for m in grupo if self._eh_do_banco(m)]
        if not msgs_banco:
            return None

        ultima = grupo[-1]
        if self._eh_do_banco(ultima) and _contem_algum(f"{ultima.assunto} {ultima.corpo}", termos_ok):
            return None

        texto_tudo = " ".join(f"{m.assunto} {m.corpo}" for m in grupo)
        if "GLOSA" in _norm(texto_tudo):
            tipo = "Pagamento glosado (risco de bloqueio)"
        elif "RISCO DE BLOQUEIO" in _norm(texto_tudo):
            tipo = "Risco de bloqueio"
        else:
            tipo = "Pagamento em esclarecimento (risco de bloqueio)"

        ultima_banco = self._eh_do_banco(ultima)
        status = (
            "Pendente – aguarda escritório"
            if ultima_banco
            else "Em andamento – escritório respondeu, aguarda banco"
        )
        quem = "Escritório" if ultima_banco else "Banco"

        return AnaliseTemaMensagem(
            tema="Risco bloqueio + Pagamento",
            tipo_situacao=tipo,
            status=status,
            impede_encerramento=True,
            quem_deve_agir=quem,
            ultima_data=ultima.data,
            resumo=f"{tipo} — última em {ultima.data} ({ultima.assunto}).",
            qtd_mensagens=len(grupo),
            evidencias=[self._evidencia(m) for m in grupo[-3:]],
        )

    def _analisar_gestao_apolice(self, msgs: list[MensagemItem]) -> AnaliseTemaMensagem | None:
        cfg = self.cfg_temas.get("gestao_apolice", {})
        assuntos = cfg.get("assuntos", [])
        termos_baixada = cfg.get("termos_baixada", [])
        termos_apta = cfg.get("termos_apta_baixa", [])

        grupo = [m for m in msgs if _contem_algum(m.assunto, assuntos)]
        if not grupo:
            return None

        ultima = grupo[-1]
        # Se o banco confirmou baixa / providência interna realizada -> Baixada (não impede)
        for m in reversed(grupo):
            if self._eh_do_banco(m) and _contem_algum(f"{m.assunto} {m.corpo}", termos_baixada):
                return AnaliseTemaMensagem(
                    tema="Gestão de apólice",
                    tipo_situacao="Gestão de apólice – Baixada",
                    status="Baixada",
                    impede_encerramento=False,
                    quem_deve_agir="Nenhum",
                    ultima_data=m.data,
                    resumo=f"Apólice baixada pelo banco em {m.data} (não impede encerramento).",
                    qtd_mensagens=len(grupo),
                    evidencias=[self._evidencia(m)],
                )

        if self._eh_do_banco(ultima):
            return AnaliseTemaMensagem(
                tema="Gestão de apólice",
                tipo_situacao="Gestão de apólice – Status questionado",
                status="Status questionado – aguarda resposta do escritório",
                impede_encerramento=True,
                quem_deve_agir="Escritório",
                ultima_data=ultima.data,
                resumo=f"Banco questionou status da apólice em {ultima.data} — aguarda resposta do escritório.",
                qtd_mensagens=len(grupo),
                evidencias=[self._evidencia(m) for m in grupo[-3:]],
            )

        if _contem_algum(f"{ultima.assunto} {ultima.corpo}", termos_apta):
            return AnaliseTemaMensagem(
                tema="Gestão de apólice",
                tipo_situacao="Gestão de apólice – Apta para baixa",
                status="Apta para baixa – aguarda baixa pelo banco",
                impede_encerramento=True,
                quem_deve_agir="Banco",
                ultima_data=ultima.data,
                resumo=f"Escritório informou apólice apta para baixa em {ultima.data} — aguarda baixa pelo banco.",
                qtd_mensagens=len(grupo),
                evidencias=[self._evidencia(m) for m in grupo[-3:]],
            )

        return AnaliseTemaMensagem(
            tema="Gestão de apólice",
            tipo_situacao="Gestão de apólice – Em tratamento (processo em andamento)",
            status="Em tratamento (processo em andamento)",
            impede_encerramento=True,
            quem_deve_agir="Escritório",
            ultima_data=ultima.data,
            resumo=f"Apólice em tratamento (última atualização em {ultima.data}).",
            qtd_mensagens=len(grupo),
            evidencias=[self._evidencia(m) for m in grupo[-3:]],
        )

    def _analisar_falha_financeira(self, msgs: list[MensagemItem]) -> AnaliseTemaMensagem | None:
        cfg = self.cfg_temas.get("falha_financeira", {})
        assuntos = cfg.get("assuntos", [])
        termos_encerram = cfg.get("termos_afastada_ou_mantida", [])

        grupo = [m for m in msgs if _contem_algum(m.assunto, assuntos)]
        if not grupo:
            return None

        tem_fin = any(
            any(k in _norm(m.assunto) for k in ("ECONOMICA", "FINANCEIRA", "RESSARCIMENTO"))
            for m in grupo
        )
        tem_proc = any(
            any(k in _norm(m.assunto) for k in ("PROCEDIMENTO", "RANKING"))
            for m in grupo
        )
        if tem_fin and tem_proc:
            tipo_sit = "Falha de Procedimento (Ranking) + Falha Financeira"
            tema_lbl = "Falha (Proced. + Financeira)"
        elif tem_fin:
            tipo_sit = "Falha Financeira / Econômica (R$)"
            tema_lbl = "Falha financeira"
        else:
            tipo_sit = "Falha de Procedimento (Ranking)"
            tema_lbl = "Falha de procedimento (Ranking)"

        ultima = grupo[-1]
        texto_ult = f"{ultima.assunto} {ultima.corpo}"
        eh_reversao_curta = "REVER" in _norm(ultima.assunto) and _contem_algum(
            ultima.corpo, ["AFASTADA", "REVERTIDA", "DEFERID", "MANTIDA", "INDEFERID", "RETIRADA"]
        )
        if self._eh_do_banco(ultima) and (_contem_algum(texto_ult, termos_encerram) or eh_reversao_curta):
            eh_mantida = "MANTID" in _norm(ultima.corpo) or "INDEFERID" in _norm(ultima.corpo)
            return AnaliseTemaMensagem(
                tema=tema_lbl,
                tipo_situacao=tipo_sit,
                status="Falha mantida pelo banco" if eh_mantida else "Falha afastada pelo banco",
                impede_encerramento=False,
                quem_deve_agir="Nenhum",
                ultima_data=ultima.data,
                resumo=f"{tipo_sit} finalizada pelo banco em {ultima.data} (não impede encerramento).",
                qtd_mensagens=len(grupo),
                evidencias=[self._evidencia(ultima)],
            )

        houve_contestacao = any(self._eh_escritorio(m.de) for m in grupo)
        if houve_contestacao and not self._eh_do_banco(ultima):
            return AnaliseTemaMensagem(
                tema=tema_lbl,
                tipo_situacao=tipo_sit,
                status="Contestada – aguarda análise do banco",
                impede_encerramento=True,
                quem_deve_agir="Banco",
                ultima_data=ultima.data,
                resumo=f"{tipo_sit} contestada pelo escritório em {ultima.data} — aguarda análise do banco.",
                qtd_mensagens=len(grupo),
                evidencias=[self._evidencia(m) for m in grupo[-3:]],
            )

        return AnaliseTemaMensagem(
            tema=tema_lbl,
            tipo_situacao=tipo_sit,
            status="Falha aplicada – sem contestação do escritório",
            impede_encerramento=True,
            quem_deve_agir="Escritório",
            ultima_data=ultima.data,
            resumo=f"{tipo_sit} aplicada em {ultima.data} ({ultima.assunto}) sem contestação.",
            qtd_mensagens=len(grupo),
            evidencias=[self._evidencia(m) for m in grupo[-3:]],
        )
