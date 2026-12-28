from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from datetime import datetime
from typing import Any

_STOPWORDS = {
    "DE", "DA", "DO", "DAS", "DOS", "EM", "NO", "NA", "NOS", "NAS", "A", "O", "AS", "OS",
    "E", "OU", "QUE", "PARA", "POR", "COM", "SEM", "UM", "UMA", "SE", "AO", "AOS", "PELO",
    "PELA", "PREZADOS", "PREZADO", "BOM", "DIA", "BOA", "TARDE", "NOITE", "ATT", "ATTE",
    "ATENCIOSAMENTE", "CORDIALMENTE", "OBRIGADO", "OBRIGADA", "GENTILEZA", "FAVOR", "VAO",
    "COMO", "DESDE", "JA", "AGRADECO", "ATENCAO", "COLABORACAO", "FICO", "AGUARDO",
}

# Protótipos treinados a partir do corpus real de mensagens do e-Xyon (BMG x Mascarenhas)
# usados para vetorização TF-IDF + similaridade do cosseno (classificação semântica do corpo).
_PROTOTIPOS_NLP: dict[str, list[str]] = {
    "PAGAMENTO_RECUSADO_GLOSADO": [
        "pagamento glosado nao localizamos kit compilado obrigatorio",
        "glosamos o lancamento data retroativa incluido ano incorreto",
        "pagamento glosado vinculem tela tj publicacao intimacao pagar",
        "glosado tem compensacao ruhmas nao abater ja foi pago",
        "por ora pagamento glosado anexem relatorio solicitacao obrigatorio",
        "suspendemos autorizacao pagamentos voluntarios abaixo 2k glosado aguardem intimacao",
        "glosa automatica favor lancar novamente atualizar valor",
        "pagamento glosado ja existe liquidacao mesmo favorecido um centavo final valor",
        "considerando controverso devem deliberar antes garantias glosado por ora",
        "pagamento honorarios foi glosado nao iremos pagar recusado reprovado indeferido",
    ],
    "PAGAMENTO_ESCLARECIMENTO": [
        "diante valor remanescente deliberaram garantias aguardar retorno",
        "nao consta pedido pagamento aberto inserir valor aba financeiro",
        "vinculem acordao agravo so consta kit decisao anexem novo relatorio",
        "pedido esclarecimentos aprovacao pagamento conferir calculo planilha autor",
    ],
    "PAGAMENTO_APROVADO": [
        "pagamento aprovado liberado para pagamento aprovacao confirmada",
        "pagamento efetuado realizado comprovante pagamento guia paga quitacao",
    ],
    "OBF_REVOGACAO_IMPLANTACAO": [
        "saldo devedor reajustado abri tarefa revogar liminar voltar cobrar folha",
        "saldo devedor apurado recalculo escritorio nao solicitou implantacao solicitamos implantacao",
        "apurado saldo credor escritorio pode solicitar liquidacao exclusao margem",
        "obf definitiva cumprida cancelamento cartao plastico contrato liquidado",
    ],
    "OBF_DEVOLVIDA_ERRO": [
        "verificar devolucao area tarefa devolvida cobranca interna bloqueio negativacao nao efetivado",
        "sobrenome divergente exyon posicao clientes correcao cadastro inconsistencia",
        "multa descumprimento obf dificuldade cumprimento tarefas devolvidas liquidacao exclusao margem",
    ],
    "ENCERRAMENTO_COBRANCA": [
        "verifiquem possibilidade encerramento demanda instalar workflow esclarecer pendencias obstam encerramento",
        "solicitacao reabertura causa nao enviem encerramento pastas pendentes",
    ],
    "APOLICE_SEGURO": [
        "seguro apolice garantia apto encerramento baixa apolice providencia interna realizada",
        "status emissao apolice endosso solicitamos baixa",
    ],
    "BLOQUEIO_TRANSFERENCIA": [
        "retorno bloqueio transferencia perda desbloqueio integral aba financeira regularizada sisbajud",
        "risco bloqueio execucao deposito judicial credito inserido",
    ],
    "FALHA_FINANCEIRA": [
        "falha procedimento falha economica ressarcimento rever falha afastada mantida indeferido",
    ],
    "SUSPEITA_OBITO_CADASTRO": [
        "situacao cadastral pendente regularizacao confirmar nao houve obito parte titulo eleitor cpf",
    ],
    "ACORDO_TRATATIVA": [
        "acordo celula interna proposta acordo formalizado sem exito parcela",
    ],
    "INFORMATIVO_CIENCIA": [
        "nao necessario responder mensagem ciencia compras saques video formalizacao migracao patrocinio",
    ],
}

# Regras semânticas de alto peso para detecção exata no corpo (independente do assunto!)
_TERMOS_RECUSA_PGTO = (
    "GLOSAD",
    "GLOSAMOS",
    "GLOSA AUTOMATICA",
    "PAGAMENTO GLOS",
    "FOI GLOSAD",
    "RECUSAD",
    "REPROVAD",
    "NAO APROVAD",
    "NAO AUTORIZ",
    "INDEFERID",
    "NAO IREMOS PAGAR",
    "SUSPENDEMOS A AUTORIZACAO",
    "DESAPROVAD",
)

# Extração automática do motivo da recusa/glosa diretamente do corpo da mensagem
_MOTIVOS_RECUSA_REGRAS: list[tuple[str, tuple[str, ...]]] = [
    ("Falta de Kit Compilado / Relatório", ("KIT COMPILADO", "RELATORIO", "DOCUMENTOS VINCULADOS", "DOCUMENTACAO")),
    ("Falta Tela do TJ / Publicação da Intimação", ("TELA DO TJ", "PUBLICACAO DA INTIMACAO", "INTIMACAO PARA PAGAR")),
    ("Compensação / Abatimento / Ruhmas", ("COMPENSAC", "ABATER", "JA FOI PAGO", "RUHMAS")),
    ("Deliberação Prévia com Garantias", ("DELIBERAR", "GARANTIAS", "CONTROVERSO")),
    ("Data Retroativa / Ano Incorreto", ("DATA RETROATIVA", "INCLUIDO COMO", "RETROATIV")),
    ("Atualizar Valor / Cálculo Divergente", ("ATUALIZAR VALOR", "CALCULO", "DIVERGEN")),
    ("Liquidação Duplicada (Ajuste 1 Centavo)", ("UM CENTAVO", "MESMO FAVORECIDO", "JA EXISTE UMA LIQUIDACAO")),
    ("Suspensão de Pagamento Voluntário (< 2k)", ("VOLUNTARIOS ABAIXO", "ABAIXO DE 2K", "AGUARDEM INTIMACAO")),
    ("Glosa Automática (Relançar)", ("GLOSA AUTOMATICA", "LANCAR NOVAMENTE")),
    ("Honorários Periciais / Inviabilidade", ("HONORARIOS", "PERICIA")),
    ("Suspeita de Óbito / CPF Irregular", ("OBITO", "SITUACAO CADASTRAL", "TITULO DE ELEITOR")),
    ("Orientação da Gestão / Não Pagar", ("NAO IREMOS PAGAR", "ORIENTACAO TEMPORARIA")),
]


# Regras para detectar o ciclo Bloqueio -> Falha (Financeira/Procedimento) -> Contestação -> Decisão Banco
_ASSUNTOS_BLOQUEIO_INICIO = (
    "RETORNO BLOQUEIO",
    "RETORNO TRANSFERENCIA",
    "REVER BLOQUEIO",
    "DESBLOQUEIO",
    "BLOQUEIO JUDICIAL",
    "BLOQUEIO EFETIVADO",
    "EXECUCAO - RISCO DE BLOQUEIO",
)
_ASSUNTOS_FALHA = (
    "FALHA DE PROCEDIMENTO",
    "FALHA ECONOMICA",
    "FALHA FINANCEIRA",
    "REVER FALHA",
    "RESSARCIMENTO - FALHA",
    "FALHA RANKING",
)
_TERMOS_FALHA_AFASTADA = (
    "FALHA AFASTADA",
    "FALHA RETIRADA",
    "FALHA CANCELADA",
    "FALHA REVERTIDA",
    "RETIRAMOS A FALHA",
    "AFASTAMOS A FALHA",
    "EXCLUIDA A FALHA",
    "ESTORNO DA FALHA",
    "AFASTADA",
    "REVERTIDA",
    "DEFERIDO",
    "DEFERIDA",
    "ACATAMOS",
    "ACOLHEMOS",
)
_TERMOS_FALHA_MANTIDA = (
    "FALHA MANTIDA",
    "MANTEMOS A FALHA",
    "MANTIDA",
    "INDEFERIDO",
    "INDEFERIDA",
    "NAO ACATAMOS",
    "PERMANECE A FALHA",
    "RATIFICAMOS A FALHA",
    "NAO SERA POSSIVEL AFASTAR",
)
_TERMOS_CONTESTACAO_FALHA = (
    "REVER FALHA",
    "REVISAR ESSA FALHA",
    "REVISAR A FALHA",
    "SOLICITAMOS A REVISAO",
    "AFASTAMENTO DA FALHA",
    "RETIRADA DA FALHA",
    "RECONSIDERAR",
    "CONTESTA",
    "NAO HOUVE FALHA",
    "PEDIMOS A REVISAO",
)
_MOTIVOS_FALHA_REGRAS: list[tuple[str, tuple[str, ...]]] = [
    ("Pagamento fora do prazo / SLA (< 7 dias)", ("FORA DO SLA", "FORA DO PRAZO", "INFERIOR A 7 DIAS")),
    ("Ausência de pagamento / Bloqueio", ("AUSENCIA DE PAGAMENTO", "BLOQUEIO", "SEM PAGAMENTO")),
    ("Não interposição de recurso / Dispensa", ("NAO INTERPOSICAO", "RECURSO OBRIGATORIO", "DISPENSA DE RECURSO", "APELACAO")),
    ("Instalação de Ruhmas indevida (< 5 mil)", ("RUHMAS", "ABAIXO DE 5 MIL")),
    ("Encerramento negado / Ausência de tela TJ", ("ENCERRAMENTO NEGADO", "TELA DO TJ", "TRANSITO EM JULGADO")),
    ("Restituição de bônus / Reforma recursal", ("RESTITUICAO DE BONUS", "REFORMA DO JULGADO")),
    ("Controverso / Contadoria sem manifestação", ("CONTADORIA", "PRECLUIDO", "CONTROVERSO")),
    ("OBF devolvida / Descumprimento de OBF", ("OBF", "EXCLUSAO DE MARGEM", "LIQUIDACAO")),
]

_CULPADO_RE = re.compile(
    r"\(\s*X\s*\)\s*(JUIZ|BANCO|ESCRIT[ÓO]RIO|ASSESSORIA\s+ANTERIOR)",
    re.IGNORECASE,
)
_MOTIVO_BLOQ_RE = re.compile(
    r"MOTIVO\s+CONCISO\s+DO\s+BLOQUEIO\s*:\s*([^\n\r]+)",
    re.IGNORECASE,
)
_VALOR_RE = re.compile(r"R\$\s*[\d\.\,]+|\b\d{1,3}%\s+DO\s+VALOR\s+DA\s+CONDENA[ÇC][ÃA]O|\b\d{1,3}%\s+DA\s+CONDENA[ÇC][ÃA]O", re.IGNORECASE)
_PCT_COND_RE = re.compile(r"\b(\d{1,3})%\s+(?:DO\s+VALOR\s+)?DA\s+CONDENA[ÇC][ÃA]O", re.IGNORECASE)


def _parse_valor_brl(texto: str) -> float:
    m = re.search(r"R\$\s*([\d\.]+,\d{2}|\d[\d\.]*)", texto or "", re.IGNORECASE)
    if not m:
        return 0.0
    s = m.group(1).replace(".", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return 0.0


def _norm(texto: str) -> str:
    sem_acento = "".join(
        ch for ch in unicodedata.normalize("NFKD", texto or "") if not unicodedata.combining(ch)
    )
    return " ".join(sem_acento.upper().split())


def _parse_dt(valor: str) -> datetime:
    valor = (valor or "").strip()
    for fmt in ("%d/%m/%Y %H:%M", "%d/%m/%Y"):
        try:
            return datetime.strptime(valor, fmt)
        except ValueError:
            continue
    return datetime.min


def _tokenizar(texto: str) -> list[str]:
    norm = _norm(texto)
    palavras = [p for p in re.findall(r"[A-Z0-9]{2,}", norm) if p not in _STOPWORDS]
    # Unigramas + bigramas para capturar expressões como "PAGAMENTO GLOSADO", "REVOGAR LIMINAR"
    tokens = list(palavras)
    for i in range(len(palavras) - 1):
        tokens.append(f"{palavras[i]}_{palavras[i + 1]}")
    return tokens


class ClassificadorNLPMensagens:
    """
    Inteligência computacional leve (TF-IDF + Similaridade do Cosseno + Extração Semântica)
    treinada sobre o vocabulário real do e-Xyon (BMG) para classificar não apenas o assunto,
    mas principalmente o CORPO das mensagens.
    """

    def __init__(self) -> None:
        # Constrói IDF e vetores normalizados de cada classe a partir dos protótipos
        docs_por_classe: dict[str, list[str]] = {
            cls: _tokenizar(" ".join(exemplos)) for cls, exemplos in _PROTOTIPOS_NLP.items()
        }
        n_docs = len(docs_por_classe)
        df: Counter[str] = Counter()
        for toks in docs_por_classe.values():
            for t in set(toks):
                df[t] += 1

        self.idf: dict[str, float] = {
            t: math.log((n_docs + 1) / (freq + 1)) + 1.0 for t, freq in df.items()
        }
        self.centroides: dict[str, dict[str, float]] = {}
        for cls, toks in docs_por_classe.items():
            self.centroides[cls] = self._vetor_tfidf(toks)

    def _vetor_tfidf(self, tokens: list[str]) -> dict[str, float]:
        if not tokens:
            return {}
        tf = Counter(tokens)
        total = float(len(tokens))
        vec: dict[str, float] = {}
        norma_sq = 0.0
        for tok, cnt in tf.items():
            idf = self.idf.get(tok)
            if idf is None:
                continue
            w = (cnt / total) * idf
            vec[tok] = w
            norma_sq += w * w
        if norma_sq <= 0:
            return {}
        norma = math.sqrt(norma_sq)
        return {k: v / norma for k, v in vec.items()}

    def _cosseno(self, v1: dict[str, float], v2: dict[str, float]) -> float:
        if not v1 or not v2:
            return 0.0
        menor, maior = (v1, v2) if len(v1) <= len(v2) else (v2, v1)
        return sum(val * maior.get(k, 0.0) for k, val in menor.items())

    def extrair_motivo_recusa(self, texto: str) -> str:
        tn = _norm(texto)
        motivos = [nome for nome, termos in _MOTIVOS_RECUSA_REGRAS if any(t in tn for t in termos)]
        if motivos:
            return " + ".join(motivos[:2])
        return "Glosa / Recusa pelo Banco (ver texto da mensagem)"

    def classificar_mensagem(self, msg: dict[str, Any], escritorio_norm: str = "MASCARENHAS BARBOSA ADVOGADOS") -> dict[str, Any]:
        assunto = (msg.get("assunto") or "").strip()
        corpo = (msg.get("corpo") or "").strip()
        de = (msg.get("de") or "").strip()
        para = (msg.get("para") or "").strip()

        eh_escritorio = escritorio_norm in _norm(de)
        eh_banco = (not eh_escritorio) and (escritorio_norm in _norm(para) or _norm(de) in ("PAGAMENTO", "GARANTIAS/TRANSFERENCIAS", "OBRIGACAO DE FAZER", "ENCERRAMENTO"))

        # Dá peso maior ao corpo (2x) quando presente, combinando com assunto
        texto_combinado = f"{assunto} {corpo} {corpo}".strip()
        tokens = _tokenizar(texto_combinado)
        vec = self._vetor_tfidf(tokens)

        scores: dict[str, float] = {}
        for cls, centroide in self.centroides.items():
            scores[cls] = self._cosseno(vec, centroide)

        cn = _norm(corpo)
        an = _norm(assunto)

        # Reforço semântico determinístico sobre o CORPO real da mensagem
        eh_recusa_explicita = bool(cn and any(t in cn for t in _TERMOS_RECUSA_PGTO))
        if eh_recusa_explicita:
            scores["PAGAMENTO_RECUSADO_GLOSADO"] = max(scores.get("PAGAMENTO_RECUSADO_GLOSADO", 0.0) + 0.55, 0.85)
        if cn and any(t in cn for t in ("PAGAMENTO APROVADO", "APROVACAO CONFIRMADA", "LIBERADO PARA PAGAMENTO", "PAGAMENTO REALIZADO", "PAGAMENTO EFETUADO")):
            scores["PAGAMENTO_APROVADO"] = max(scores.get("PAGAMENTO_APROVADO", 0.0) + 0.50, 0.80)
        if cn and any(t in cn for t in ("OBITO", "TITULO DE ELEITOR", "SITUACAO CADASTRAL")):
            scores["SUSPEITA_OBITO_CADASTRO"] = max(scores.get("SUSPEITA_OBITO_CADASTRO", 0.0) + 0.45, 0.75)
        if cn and any(t in cn for t in ("REVOGAR A LIMINAR", "VOLTAR A COBRAR", "SOLICITAMOS A IMPLANTACAO", "SOLICITAR A LIQUIDACAO")):
            scores["OBF_REVOGACAO_IMPLANTACAO"] = max(scores.get("OBF_REVOGACAO_IMPLANTACAO", 0.0) + 0.40, 0.75)
        if cn and any(t in cn for t in ("TAREFA DEVOLVIDA", "DEVOLUCAO DA AREA", "NAO FOI EFETIVADO")):
            scores["OBF_DEVOLVIDA_ERRO"] = max(scores.get("OBF_DEVOLVIDA_ERRO", 0.0) + 0.40, 0.75)

        melhor_cls = "OUTRO"
        melhor_score = 0.0
        if scores:
            melhor_cls, melhor_score = max(scores.items(), key=lambda x: x[1])
            if melhor_score < 0.08:
                melhor_cls = "OUTRO"

        motivo_recusa = ""
        if melhor_cls == "PAGAMENTO_RECUSADO_GLOSADO" or eh_recusa_explicita:
            motivo_recusa = self.extrair_motivo_recusa(f"{assunto} {corpo}")

        return {
            "data": msg.get("data") or "",
            "assunto": assunto,
            "de": de,
            "para": para,
            "lado": "Escritório" if eh_escritorio else "Banco",
            "eh_banco": eh_banco,
            "tem_corpo": bool(corpo),
            "intencao": melhor_cls,
            "confianca": round(min(melhor_score, 1.0) * 100),
            "eh_recusa_pagamento": eh_recusa_explicita and (not eh_escritorio),
            "motivo_recusa": motivo_recusa,
            "trecho": corpo[:260] if corpo else "",
        }

    def analisar_processo(
        self,
        mensagens: list[dict[str, Any]],
        escritorio_nome: str = "MASCARENHAS BARBOSA ADVOGADOS",
    ) -> dict[str, Any]:
        """
        Analisa TODAS as mensagens de um processo (assunto + corpo) em ordem cronológica
        e produz um diagnóstico de NLP consolidado, com destaque especial para:
          - Solicitação de pagamento recusada/glosada pelo Banco (e motivo extraído)
          - Pedidos de esclarecimento/documento do Banco
          - Instruções/devoluções de OBF no texto das mensagens
          - Suspeita de óbito / irregularidade cadastral
        """
        esc_norm = _norm(escritorio_nome)
        ordenadas = sorted(mensagens or [], key=lambda m: _parse_dt(m.get("data") or ""))

        classificadas = [self.classificar_mensagem(m, esc_norm) for m in ordenadas]
        com_corpo = sum(1 for c in classificadas if c["tem_corpo"])

        recusas_banco = [c for c in classificadas if c["eh_recusa_pagamento"]]
        aprovacoes_banco = [
            c for c in classificadas if c["intencao"] == "PAGAMENTO_APROVADO" and c["lado"] == "Banco"
        ]
        esclarecimentos_pgto = [
            c for c in classificadas if c["intencao"] == "PAGAMENTO_ESCLARECIMENTO" and c["lado"] == "Banco"
        ]
        alertas_obf_corpo = [
            c for c in classificadas if c["intencao"] in ("OBF_REVOGACAO_IMPLANTACAO", "OBF_DEVOLVIDA_ERRO") and c["lado"] == "Banco"
        ]
        alertas_obito = [c for c in classificadas if c["intencao"] == "SUSPEITA_OBITO_CADASTRO"]

        # Verifica se houve aprovação DEPOIS da última recusa
        pgto_recusado_ativo = False
        ultima_recusa = recusas_banco[-1] if recusas_banco else None
        if ultima_recusa:
            dt_rec = _parse_dt(ultima_recusa["data"])
            aprov_posterior = any(_parse_dt(a["data"]) > dt_rec for a in aprovacoes_banco)
            pgto_recusado_ativo = not aprov_posterior

        if pgto_recusado_ativo:
            status_pgto_msg = "RECUSADO_PELO_BANCO"
        elif recusas_banco:
            status_pgto_msg = "RECUSADO_MAS_APROVADO_DEPOIS"
        elif esclarecimentos_pgto:
            status_pgto_msg = "EM_ESCLARECIMENTO"
        elif aprovacoes_banco:
            status_pgto_msg = "APROVADO"
        else:
            status_pgto_msg = "SEM_OCORRENCIA"

        # Distribuição de intenções relevantes detectadas pela IA
        contagem_intencoes = Counter(
            c["intencao"] for c in classificadas if c["intencao"] not in ("OUTRO", "INFORMATIVO_CIENCIA")
        )
        rotulos_intencao = {
            "PAGAMENTO_RECUSADO_GLOSADO": "Pagamento Recusado/Glosado",
            "PAGAMENTO_ESCLARECIMENTO": "Esclarecimento de Pagamento",
            "PAGAMENTO_APROVADO": "Pagamento Aprovado",
            "OBF_REVOGACAO_IMPLANTACAO": "OBF (Revogação/Implantação/Liquidação)",
            "OBF_DEVOLVIDA_ERRO": "OBF Devolvida / Inconsistência",
            "ENCERRAMENTO_COBRANCA": "Cobrança / Impedimento de Encerramento",
            "APOLICE_SEGURO": "Gestão de Apólice",
            "BLOQUEIO_TRANSFERENCIA": "Bloqueio / Transferência",
            "FALHA_FINANCEIRA": "Falha Financeira / Procedimento",
            "SUSPEITA_OBITO_CADASTRO": "Suspeita de Óbito / CPF",
            "ACORDO_TRATATIVA": "Tratativa de Acordo",
        }
        intencoes_resumo = [
            {
                "codigo": cod,
                "rotulo": rotulos_intencao.get(cod, cod),
                "qtd": qtd,
            }
            for cod, qtd in contagem_intencoes.most_common(8)
        ]

        ciclo_bf = self.analisar_ciclo_bloqueio_falha(ordenadas, escritorio_nome)

        return {
            "total_analisadas": len(classificadas),
            "com_corpo": com_corpo,
            "status_pagamento_msg": status_pgto_msg,
            "pgto_recusado_ativo": pgto_recusado_ativo,
            "qtd_recusas_banco": len(recusas_banco),
            "ultima_recusa": ultima_recusa,
            "recusas_banco": list(reversed(recusas_banco))[:5],
            "qtd_esclarecimentos_pgto": len(esclarecimentos_pgto),
            "alertas_obf_corpo": list(reversed(alertas_obf_corpo))[:5],
            "tem_suspeita_obito_msg": bool(alertas_obito),
            "intencoes_resumo": intencoes_resumo,
            "ciclo_bloqueio_falha": ciclo_bf,
            "mensagens_classificadas": list(reversed(classificadas))[:20],
        }

    def analisar_ciclo_bloqueio_falha(
        self,
        mensagens_ordenadas: list[dict[str, Any]],
        escritorio_nome: str = "MASCARENHAS BARBOSA ADVOGADOS",
    ) -> dict[str, Any]:
        """
        Analisa cronologicamente o ciclo completo:
          1. Início/Relatório do Bloqueio (extrai motivo conciso + culpado marcado com X no relatório)
          2. Aplicação de Falha (Financeira/Econômica ou Procedimento) — pós-bloqueio OU em qualquer fase!
          3. Questionamento / Pedido de Reversão feito pelo Escritório
          4. Decisão final do Banco (Revertida/Afastada vs. Mantida vs. Aguardando Banco)
        """
        esc_norm = _norm(escritorio_nome)

        def _eh_esc(campo: str) -> bool:
            return esc_norm in _norm(campo)

        def _envolve_esc(m: dict[str, Any]) -> bool:
            return _eh_esc(m.get("de") or "") or _eh_esc(m.get("para") or "")

        # Filtra apenas mensagens envolvendo o escritório (evita misturar falhas de assessorias antigas)
        relevantes = [m for m in mensagens_ordenadas if _envolve_esc(m)]

        # --- 1. Bloqueio (início, relatório, culpado e motivo) ---
        msgs_bloq: list[dict[str, Any]] = []
        culpado_relatorio = ""
        motivo_bloqueio = ""
        for m in relevantes:
            an = _norm(m.get("assunto") or "")
            cn = _norm(m.get("corpo") or "")
            if any(t in an for t in _ASSUNTOS_BLOQUEIO_INICIO) and "CARTAO" not in an and "OBF" not in an:
                msgs_bloq.append(m)
                corpo_raw = m.get("corpo") or ""
                mc = _CULPADO_RE.search(corpo_raw)
                if mc:
                    culpado_relatorio = _norm(mc.group(1))
                mm = _MOTIVO_BLOQ_RE.search(corpo_raw)
                if mm and not motivo_bloqueio:
                    motivo_bloqueio = mm.group(1).strip()[:200]
            elif "RELATORIO BLOQUEIO" in cn:
                msgs_bloq.append(m)
                corpo_raw = m.get("corpo") or ""
                mc = _CULPADO_RE.search(corpo_raw)
                if mc:
                    culpado_relatorio = _norm(mc.group(1))
                mm = _MOTIVO_BLOQ_RE.search(corpo_raw)
                if mm and not motivo_bloqueio:
                    motivo_bloqueio = mm.group(1).strip()[:200]

        dt_primeiro_bloq = _parse_dt(msgs_bloq[0].get("data") or "") if msgs_bloq else None

        # --- 2. Falha Financeira/Econômica (R$) vs. Falha de Procedimento (Ranking) ---
        msgs_falha: list[dict[str, Any]] = []
        tipos_falha: list[str] = []
        tem_falha_financeira = False
        tem_falha_procedimento = False
        valor_falha_texto = ""
        percentual_condenacao = 0.0
        motivo_falha = ""
        falha_pos_bloqueio = False

        for m in relevantes:
            ass = m.get("assunto") or ""
            corpo = m.get("corpo") or ""
            an = _norm(ass)
            cn = _norm(corpo)
            eh_msg_falha = (
                any(t in an for t in _ASSUNTOS_FALHA)
                or ("FALHA" in an and ("PROCEDIMENTO" in an or "ECONOMICA" in an or "FINANCEIRA" in an or "REVER" in an))
                or ("FALHA MANTIDA" in cn or "FALHA AFASTADA" in cn or "REVER FALHA" in cn)
            )
            if not eh_msg_falha:
                continue
            msgs_falha.append(m)

            eh_fin_esta = any(k in an for k in ("ECONOMICA", "FINANCEIRA", "RESSARCIMENTO"))
            eh_proc_esta = any(k in an for k in ("PROCEDIMENTO", "RANKING"))

            if eh_fin_esta:
                tem_falha_financeira = True
                if "Falha Financeira (R$)" not in tipos_falha:
                    tipos_falha.append("Falha Financeira (R$)")
            if eh_proc_esta:
                tem_falha_procedimento = True
                if "Falha de Procedimento (Ranking)" not in tipos_falha:
                    tipos_falha.append("Falha de Procedimento (Ranking)")

            # Valor em R$ ou % da condenação só é extraído de mensagens de Falha Financeira/Econômica!
            if eh_fin_esta and not valor_falha_texto:
                mv = _VALOR_RE.search(corpo)
                if mv:
                    valor_falha_texto = mv.group(0).strip()
                mp = _PCT_COND_RE.search(corpo)
                if mp:
                    try:
                        percentual_condenacao = min(float(mp.group(1)), 100.0)
                    except ValueError:
                        pass

            if not motivo_falha and not _eh_esc(m.get("de") or ""):
                for nome_mot, termos in _MOTIVOS_FALHA_REGRAS:
                    if any(t in cn for t in termos):
                        motivo_falha = nome_mot
                        break

            dt_f = _parse_dt(m.get("data") or "")
            if (dt_primeiro_bloq and dt_f >= dt_primeiro_bloq) or ("BLOQUEIO" in cn):
                falha_pos_bloqueio = True

        if msgs_falha and not tipos_falha:
            tem_falha_procedimento = True
            tipos_falha.append("Falha de Procedimento (Ranking)")

        if tem_falha_financeira and tem_falha_procedimento:
            classificacao_falha = "PROCEDIMENTO_E_FINANCEIRA"
        elif tem_falha_financeira:
            classificacao_falha = "FINANCEIRA"
        elif tem_falha_procedimento:
            classificacao_falha = "PROCEDIMENTO"
        else:
            classificacao_falha = "SEM_FALHA"

        # --- 3. Classificação do Estado da Falha (linha do tempo) ---
        status_falha = "SEM_FALHA"
        rotulo_falha = "Sem falha"
        quem_age_falha = "Nenhum"
        linha_tempo: list[dict[str, Any]] = []

        if msgs_bloq:
            m0 = msgs_bloq[0]
            linha_tempo.append(
                {
                    "etapa": "1. Início do Bloqueio",
                    "data": m0.get("data") or "",
                    "lado": "Escritório" if _eh_esc(m0.get("de") or "") else "Banco",
                    "assunto": m0.get("assunto") or "",
                    "trecho": (m0.get("corpo") or "").strip()[:200],
                }
            )

        if msgs_falha:
            houve_contestacao = False
            decisao_banco = ""  # "REVERTIDA" | "MANTIDA" | ""

            for m in msgs_falha:
                eh_esc = _eh_esc(m.get("de") or "")
                an = _norm(m.get("assunto") or "")
                cn = _norm(m.get("corpo") or "")
                lado = "Escritório" if eh_esc else "Banco"

                if eh_esc:
                    if "REVER" in an or any(t in cn for t in _TERMOS_CONTESTACAO_FALHA) or True:
                        houve_contestacao = True
                        decisao_banco = ""  # Nova contestação reabre decisão
                        etapa_lbl = "3. Contestação do Escritório (Pedido de Reversão)"
                else:
                    # Mensagem do Banco: verifica se é decisão de reversão/manutenção ou aplicação inicial
                    eh_reversao = any(t in cn for t in _TERMOS_FALHA_AFASTADA) and not any(
                        t in cn for t in _TERMOS_FALHA_MANTIDA
                    )
                    eh_mantida = any(t in cn for t in _TERMOS_FALHA_MANTIDA)
                    if eh_reversao and (houve_contestacao or "REVER" in an or "AFASTADA" in cn):
                        decisao_banco = "REVERTIDA"
                        etapa_lbl = "4. Decisão do Banco: Falha Revertida / Afastada"
                    elif eh_mantida:
                        decisao_banco = "MANTIDA"
                        etapa_lbl = "4. Decisão do Banco: Falha Mantida"
                    else:
                        etapa_lbl = "2. Falha Aplicada pelo Banco"

                linha_tempo.append(
                    {
                        "etapa": etapa_lbl,
                        "data": m.get("data") or "",
                        "lado": lado,
                        "assunto": m.get("assunto") or "",
                        "trecho": (m.get("corpo") or "").strip()[:220],
                    }
                )

            if decisao_banco == "REVERTIDA":
                status_falha = "REVERTIDA_AFASTADA"
                rotulo_falha = "Falha Revertida/Afastada pelo Banco"
                quem_age_falha = "Nenhum"
            elif decisao_banco == "MANTIDA":
                status_falha = "MANTIDA_PELO_BANCO"
                rotulo_falha = "Falha Mantida pelo Banco"
                quem_age_falha = "Nenhum"
            elif houve_contestacao:
                status_falha = "CONTESTADA_AGUARDANDO_BANCO"
                rotulo_falha = "Contestada — Aguarda Decisão do Banco"
                quem_age_falha = "Banco"
            else:
                status_falha = "APLICADA_SEM_CONTESTACAO"
                rotulo_falha = "Falha Aplicada — Sem Contestação"
                quem_age_falha = "Escritório"

        valor_falha_num = _parse_valor_brl(valor_falha_texto) if tem_falha_financeira else 0.0
        eh_100_pct = percentual_condenacao > 0 or (tem_falha_financeira and "100%" in _norm(valor_falha_texto))
        if eh_100_pct and percentual_condenacao <= 0:
            percentual_condenacao = 100.0

        return {
            "tem_bloqueio_msg": bool(msgs_bloq),
            "qtd_msgs_bloqueio": len(msgs_bloq),
            "data_inicio_bloqueio": msgs_bloq[0].get("data") or "" if msgs_bloq else "",
            "culpado_relatorio": culpado_relatorio,
            "motivo_bloqueio": motivo_bloqueio,
            "tem_falha": bool(msgs_falha),
            "tem_falha_financeira": tem_falha_financeira,
            "tem_falha_procedimento": tem_falha_procedimento,
            "classificacao_falha": classificacao_falha,
            "qtd_msgs_falha": len(msgs_falha),
            "tipos_falha": tipos_falha,
            "falha_pos_bloqueio": falha_pos_bloqueio,
            "valor_falha_texto": valor_falha_texto,
            "valor_falha_num": round(valor_falha_num, 2),
            "percentual_condenacao": percentual_condenacao,
            "eh_100_pct_condenacao": eh_100_pct,
            "motivo_falha": motivo_falha,
            "status_falha": status_falha,
            "rotulo_falha": rotulo_falha,
            "quem_age_falha": quem_age_falha,
            "linha_tempo": linha_tempo[-8:],
        }


# Instância singleton reutilizável (pré-computa IDF e centróides uma única vez)
NLP_MENSAGENS = ClassificadorNLPMensagens()
