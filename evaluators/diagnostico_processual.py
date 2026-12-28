from __future__ import annotations

import unicodedata
from collections import defaultdict
from datetime import datetime
from typing import Any

from evaluators.nlp_mensagens import NLP_MENSAGENS


def _norm(texto: str) -> str:
    sem_acento = "".join(
        ch for ch in unicodedata.normalize("NFKD", texto or "") if not unicodedata.combining(ch)
    )
    return " ".join(sem_acento.upper().split())


def _contem_algum(texto: str, termos: list[str] | tuple[str, ...]) -> bool:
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


# Andamentos administrativos/tags que não representam o estágio processual judicial
_ANDAMENTOS_NAO_PROCESSUAIS = (
    "ADVOGADO EM MONITORAMENTO",
    "SUBSIDIOS CORBAN",
    "NEGATIVA DE ENCERRAMENTO",
    "BLOQUEIO - FALHA",
    "FALHA DESCUMPRIR",
    "JUDICIALIZACAO PREDATORIA",
    "ACORDO INSS - TERMO",
    "PLANILHA",
    "SOLICITACAO DE REABERTURA",
)

# Alertas relevantes que podem aparecer nos andamentos
_ALERTAS_ANDAMENTO_REGRAS: list[tuple[str, tuple[str, ...], str]] = [
    ("Causa Reaberta", ("CAUSA REABERTA",), "warn"),
    ("Negativa de Encerramento", ("NEGATIVA DE ENCERRAMENTO",), "err"),
    ("Falha / Bloqueio Registrado", ("BLOQUEIO - FALHA", "FALHA DESCUMPRIR", "FALHA RANKING"), "err"),
    ("Advogado em Monitoramento", ("ADVOGADO EM MONITORAMENTO",), "info"),
    ("Judicialização Predatória", ("JUDICIALIZACAO PREDATORIA",), "warn"),
    ("Englobado em IRDR / Tema Repetitivo", ("IRDR", "TEMA 1414", "1414", "TEMA REPETITIVO"), "info"),
    ("Acordo INSS / Termo", ("ACORDO INSS",), "info"),
]

# Workflows considerados rotineiros/padrão (não são destacados como "diferenciados")
_WKFS_PADRAO = (
    "SANEAMENTO INICIAL",
    "PATROCINIO - ORIGEM PRE CONTENCIOSO",
    "PATROCINIO",
    "CADASTRO DO MAGISTRADO",
    "CHECK LIST DE COMPOSICAO DA DEFESA",
    "PROVIDENCIAR INICIAL/DOCUMENTOS",
    "PRE CONTENCIOSO - PROVIDENCIAR INICIAL/DOCUMENTOS",
    "SUBSIDIOS SIMPLES",
    "SUBSIDIOS COMPLEXOS",
    "SUBSIDIOS BMG EM CONTA",
    "SUBSIDIOS FRAUDE",
    "ESC - CORRECAO DE CADASTRO",
    "ESC - COMPLEMENTO/CORRECAO DE SUBSIDIOS",
)

# Categorias de workflows diferenciados ("algo diferente" no processo)
_CATEGORIAS_WKF_DIFERENCIADO: list[tuple[str, tuple[str, ...], str]] = [
    ("OBF / Liminar", ("OBF", "LIMINAR", "OBRIGACAO DE FAZER"), "warn"),
    ("Acordo", ("ACORDO",), "info"),
    ("Laudo / Fraude Documental", ("LAUDO", "FRAUDE DOCUMENTAL", "SBK"), "warn"),
    ("Autor Contumaz / Advogado Agressor", ("AUTOR CONTUMAZ", "ADVOGADO AGRESSOR", "ADVOGADO REINCIDENTE"), "warn"),
    ("Litispendência / Coisa Julgada", ("LITISPENDENCIA", "COISA JULGADA"), "info"),
    ("Acompanhamento de Pagamento / Cálculo", ("ACOMPANHAR PAGAMENTO", "CALCULO RUHMAS", "DANO MATERIAL"), "info"),
    ("IRDR / Sobrestamento", ("IRDR", "TEMA"), "info"),
    ("Análise / Suspeita de Óbito", ("OBITO",), "err"),
    ("Jurídico Ativo / Fonemas / Speech", ("FONEMAS", "SPEECH ANALYTICS", "JURIDICO ATIVO"), "info"),
    ("Demanda Migrada", ("DEMANDA MIGRADA",), "info"),
    ("Encerramento (WKF)", ("ENCERRAMENTO",), "ok"),
    ("Intimação / Audiência", ("INTIMACAO/AUDIENCIA",), "info"),
]

# Tópicos extras nas mensagens (além dos 6 temas oficiais da planilha)
_TOPICOS_EXTRAS_MSG: list[tuple[str, tuple[str, ...]]] = [
    ("OBF (Mensagens)", ("OBF", "OBRIGACAO DE FAZER", "MULTA POR DESCUMPRIMENTO")),
    ("Acordo", ("ACORDO",)),
    ("Reabertura de Causa", ("REABERTURA DE CAUSA",)),
    ("Recurso / Dispensa", ("DISPENSA/INTERPOSICAO RECURSO", "DISPENSA AUTORIZADA", "INTERPOSICAO RECURSO")),
    ("Perícia / Laudo SBK", ("SBK", "PERICIA", "LAUDO")),
    ("Atualização de Andamento", ("ATUALIZAR ANDAMENTO",)),
    ("Pedido de Pagamento / Condenação", ("PEDIDO DE PAGAMENTO", "CONDENACAO INTIMACAO")),
    ("Autor Contumaz / Fraude", ("AUTOR CONTUMAZ", "FRAUDE")),
    ("Compras / Saques / Vídeo", ("COMPRAS", "SAQUES", "VIDEO DE FORMALIZACAO")),
]


def analisar_estagio_processual(snapshot: dict[str, Any]) -> dict[str, Any]:
    """
    Analisa a linha do tempo de andamentos (ignorando registros WORKFLOW) para identificar
    em que pé o processo está: Conhecimento, Aguardando Sentença, Sentença Prolatada,
    Aguardando Acórdão, Acórdão (Provido/Parcial/Não Provido/Não Conhecido),
    Cumprimento de Sentença, Suspenso (IRDR/Tema), Aguardando Trânsito, etc.
    """
    andamentos = [
        a
        for a in (snapshot.get("andamentos") or [])
        if (a.get("tipo_registro") or "").upper() != "WORKFLOW"
    ]
    if not andamentos:
        return {
            "codigo": "SEM_ANDAMENTOS",
            "rotulo": "Sem andamentos coletados",
            "categoria": "INDEFINIDO",
            "detalhe": "Nenhum andamento processual localizado no e-Xyon.",
            "ultima_data": "",
            "ultima_fase": "",
            "ultimo_resumo": "",
            "total_andamentos": 0,
            "cadeia_decisoria": [],
            "alertas_andamento": [],
        }

    andamentos.sort(
        key=lambda a: (
            _parse_dt(a.get("data_andamento") or ""),
            _parse_dt(a.get("data_cadastro") or ""),
            int(a.get("numero")) if str(a.get("numero") or "").isdigit() else 0,
        )
    )

    # Coleta alertas especiais em todo o histórico
    alertas_vistos: set[str] = set()
    alertas: list[dict[str, str]] = []
    for a in reversed(andamentos):
        fase_n = _norm(a.get("fase") or "")
        for nome_alerta, termos, sev in _ALERTAS_ANDAMENTO_REGRAS:
            if nome_alerta not in alertas_vistos and _contem_algum(fase_n, termos):
                alertas_vistos.add(nome_alerta)
                alertas.append(
                    {
                        "titulo": nome_alerta,
                        "severidade": sev,
                        "data": a.get("data_andamento") or "",
                        "fase": a.get("fase") or "",
                    }
                )

    # Cadeia decisória (Sentenças + Acórdãos em ordem cronológica)
    cadeia: list[dict[str, Any]] = []
    for a in andamentos:
        fase_n = _norm(a.get("fase") or "")
        fase_sem_cump = fase_n.replace("CUMPRIMENTO DE SENTENCA", "")
        tipo = None
        if "ACORDAO" in fase_n:
            tipo = "ACÓRDÃO"
        elif "SENTENCA" in fase_sem_cump:
            tipo = "SENTENÇA"
        if tipo:
            cadeia.append(
                {
                    "tipo": tipo,
                    "data": a.get("data_andamento") or "",
                    "fase": a.get("fase") or "",
                    "qtd_docs": a.get("qtd_docs") or 0,
                    "numero": a.get("numero") or "",
                }
            )

    # Escolhe o último andamento efetivamente processual (pulando tags administrativas)
    ultimo_proc = andamentos[-1]
    for a in reversed(andamentos):
        fn = _norm(a.get("fase") or "")
        if not any(tag in fn for tag in _ANDAMENTOS_NAO_PROCESSUAIS):
            ultimo_proc = a
            break

    fase_raw = ultimo_proc.get("fase") or ""
    fn = _norm(fase_raw)
    data_ult = ultimo_proc.get("data_andamento") or ""
    resumo_ult = (ultimo_proc.get("resumo") or "").strip()

    codigo = "EM_ANDAMENTO"
    rotulo = "Em Andamento"
    categoria = "CONHECIMENTO"
    detalhe = fase_raw

    # 1. Suspenso / Sobrestado (IRDR / Tema 1414 / Repetitivo)
    if _contem_algum(fn, ("SUSPENSO", "SUSPENSAO", "IRDR", "TEMA 1414", "1414", "TEMA REPETITIVO", "SOBRESTADO")):
        codigo = "SUSPENSO_IRDR"
        if "1414" in fn:
            rotulo = "Suspenso (Tema 1414 STJ)"
        elif "IRDR" in fn:
            rotulo = "Suspenso (IRDR)"
        else:
            rotulo = "Suspenso / Sobrestado"
        categoria = "SUSPENSO"

    # 2. Fase de Encerramento / Trânsito em Julgado
    elif "FASE DE ENCERRAMENTO" in fn or "TRANSITO EM JULGADO" in fn or "APTIDAO PARA ENCERRAR" in fn:
        codigo = "AGUARDANDO_TRANSITO"
        rotulo = "Aguardando Trânsito / Encerramento"
        categoria = "ENCERRAMENTO"

    # 3. Cumprimento de Sentença / Execução
    elif "CUMPRIMENTO DE SENTENCA" in fn or "EXECUCAO" in fn:
        codigo = "CUMPRIMENTO_SENTENCA"
        categoria = "EXECUCAO"
        if "IMPUGNACAO" in fn or "EMBARGOS" in fn:
            rotulo = "Cumprimento de Sentença (Impugnação/Embargos)"
        elif "AGUARDANDO INICIO" in fn:
            rotulo = "Cumprimento de Sentença (Aguard. Início)"
        elif "PAGAMENTO VOLUNTARIO" in fn:
            rotulo = "Cumprimento de Sentença (Pgto Voluntário)"
        elif "SALDO DEVEDOR" in fn:
            rotulo = "Cumprimento de Sentença (Aguard. Pgto Saldo)"
        else:
            rotulo = "Em Cumprimento de Sentença"

    # 4. Fase Recursal: Aguardando Acórdão / Julgamento de Recurso
    elif "AGUARDANDO JULGAMENTO" in fn and (
        "APELACAO" in fn or "RECURSO" in fn or "AGRAVO" in fn or "FASE RECURSAL" in fn
    ):
        codigo = "AGUARDANDO_ACORDAO"
        categoria = "RECURSAL"
        if "AUTOR" in fn:
            rotulo = "Aguardando Acórdão (Recurso Autor)"
        elif "BMG" in fn:
            rotulo = "Aguardando Acórdão (Recurso BMG)"
        else:
            rotulo = "Aguardando Acórdão"

    # 5. Fase Recursal: Acórdão Prolatado (classificação fina!)
    elif "ACORDAO" in fn:
        categoria = "RECURSAL"
        parte = "Autor" if "AUTOR" in fn else ("BMG" if "BMG" in fn else "")
        suf_parte = f" ({parte})" if parte else ""
        if "REFORMOU/ANULOU" in fn or "CAUSA REABERTA" in fn:
            codigo = "ACORDAO_REFORMA"
            rotulo = "Acórdão Reformou/Anulou Sentença"
        elif "PARCIALMENTE PROVIDO" in fn or "PARCIAL PROVIDO" in fn:
            codigo = "ACORDAO_PARCIAL"
            rotulo = f"Acórdão Parcialmente Provido{suf_parte}"
        elif "NAO PROVIDO" in fn or "IMPROVIDO" in fn:
            codigo = "ACORDAO_NAO_PROVIDO"
            rotulo = f"Acórdão Não Provido{suf_parte}"
        elif "NAO CONHECIDO" in fn:
            codigo = "ACORDAO_NAO_CONHECIDO"
            rotulo = f"Acórdão Não Conhecido{suf_parte}"
        elif "PROVIDO" in fn:
            codigo = "ACORDAO_PROVIDO"
            rotulo = f"Acórdão Provido{suf_parte}"
        else:
            codigo = "ACORDAO_PROLATADO"
            rotulo = f"Acórdão Prolatado{suf_parte}"

    # 6. Fase de Conhecimento: Aguardando Sentença
    elif "AGUARDANDO PROLACAO" in fn or "CONCLUSO PARA SENTENCA" in fn or "AGUARDANDO SENTENCA" in fn:
        codigo = "AGUARDANDO_SENTENCA"
        rotulo = "Aguardando Sentença"
        categoria = "CONHECIMENTO"

    # 7. Sentença Prolatada (1º grau)
    elif "SENTENCA" in fn.replace("CUMPRIMENTO DE SENTENCA", ""):
        categoria = "SENTENCA"
        if "IMPROCEDENT" in fn:
            codigo = "SENTENCA_IMPROCEDENTE"
            rotulo = "Sentença Improcedente"
        elif "EXTINC" in fn or "EXTINT" in fn or "SEM RESOLUCAO" in fn:
            codigo = "SENTENCA_EXTINCAO"
            rotulo = "Sentença Extinção s/ Mérito"
        elif "PARCIAL" in fn and "PROCEDENT" in fn:
            codigo = "SENTENCA_PARCIAL"
            rotulo = "Sentença Parcial Procedente"
        elif "PROCEDENT" in fn:
            codigo = "SENTENCA_PROCEDENTE"
            rotulo = "Sentença Procedente"
        else:
            codigo = "SENTENCA_PROLATADA"
            rotulo = "Sentença Prolatada"

    # 8. Fase de Conhecimento (instrução, contestação, provas, audiência)
    elif "FASE DE CONHECIMENTO" in fn or _contem_algum(
        fn, ("CONTESTACAO", "ESPECIFICACAO DE PROVAS", "AUDIENCIA", "INSTRUCAO", "PERICIA", "REPLICA", "CITACAO")
    ):
        codigo = "EM_CONHECIMENTO"
        rotulo = "Em Conhecimento (Instrução)"
        categoria = "CONHECIMENTO"

    elif "FASE RECURSAL" in fn:
        codigo = "FASE_RECURSAL"
        rotulo = "Em Fase Recursal"
        categoria = "RECURSAL"

    return {
        "codigo": codigo,
        "rotulo": rotulo,
        "categoria": categoria,
        "detalhe": detalhe,
        "ultima_data": data_ult,
        "ultima_fase": fase_raw,
        "ultimo_resumo": resumo_ult[:300],
        "total_andamentos": len(andamentos),
        "cadeia_decisoria": cadeia,
        "alertas_andamento": alertas,
    }


def analisar_obfs_detalhado(snapshot: dict[str, Any], regras: dict[str, Any]) -> dict[str, Any]:
    """
    Faz o levantamento completo de TODAS as OBFs do processo:
      - Workflows de OBF agrupados por workflow_id (Provisória/Suspensão/Recálculo vs Definitiva)
      - Mensagens de OBF (Definitiva, Provisória, Esclarecimentos, Dificuldade, Multa)
    """
    cfg = regras.get("workflow", {})
    status_ok = [_norm(s) for s in cfg.get("status_concluido", ["CONCLUIDO"])]
    obf_ids = cfg.get("obf_identificadores_gerais", ["OBF", "OBRIGACAO DE FAZER", "LIMINAR"])
    prov_kw = cfg.get("obf_provisoria_palavras_chave", ["SUSPENSAO", "RECALCULO", "BLOQUEIO"])
    def_map: dict[str, list[str]] = cfg.get("obf_definitiva", {})

    # 1. Agrupa workflows por workflow_id
    grupos_wkf: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for idx, w in enumerate(snapshot.get("workflows") or []):
        wid = str(w.get("workflow_id") or "").strip() or f"ROW_{idx}"
        grupos_wkf[wid].append(w)

    obfs_workflow: list[dict[str, Any]] = []
    for wid, rows in grupos_wkf.items():
        texto_grupo = " ".join(
            f"{r.get('workflow', '')} {r.get('fluxo', '')} {r.get('tarefa', '')}" for r in rows
        )
        tn = _norm(texto_grupo)

        # Ignora saneamento inicial que apenas diz "NAO HA PEDIDO LIMINAR" ou "LIMINAR INDEFERIDA"
        wf_principal = rows[0].get("workflow") or ""
        if "SANEAMENTO INICIAL" in _norm(wf_principal):
            continue

        eh_obf = _contem_algum(tn, obf_ids)
        cats_def = [cat for cat, kws in def_map.items() if _contem_algum(tn, kws)]
        eh_cumprimento_def = "CUMPRIMENTO DEFINITIVO" in tn or "SIM - OBF CUMPRIDA" in tn or "EXCLUIR MARGEM - DEFINITIVO" in tn
        eh_prov = _contem_algum(tn, prov_kw) or "CUMPRIMENTO PROVISORIO" in tn

        if not (eh_obf or cats_def or eh_cumprimento_def):
            continue

        if cats_def or eh_cumprimento_def:
            tipo_obf = "DEFINITIVA"
            subtipo = ", ".join(cats_def) if cats_def else "cumprimento_definitivo"
        elif eh_prov:
            tipo_obf = "PROVISORIA"
            if "RECALCULO" in tn:
                subtipo = "recalculo"
            elif "SUSPENSAO" in tn or "SUSPENDER" in tn:
                subtipo = "suspensao_descontos"
            else:
                subtipo = "provisoria_liminar"
        else:
            tipo_obf = "OUTRA_OBF"
            subtipo = "liminar_obf"

        concluidas = all(_norm(r.get("status") or "") in status_ok for r in rows)
        fluxos_unicos = list(dict.fromkeys((r.get("fluxo") or "").strip() for r in rows if (r.get("fluxo") or "").strip()))
        tarefas_unicas = list(dict.fromkeys((r.get("tarefa") or "").strip() for r in rows if (r.get("tarefa") or "").strip()))
        datas_termino = [r.get("termino_real") or "" for r in rows if (r.get("termino_real") or "").strip()]

        obfs_workflow.append(
            {
                "workflow_id": wid,
                "workflow": wf_principal,
                "tipo": tipo_obf,
                "subtipo": subtipo,
                "concluida": concluidas,
                "status_resumo": "Concluída" if concluidas else "Em Aberto",
                "qtd_tarefas": len(rows),
                "fluxos": fluxos_unicos[:3],
                "tarefas": tarefas_unicas[:4],
                "ultima_data": datas_termino[-1] if datas_termino else "",
            }
        )

    # 2. OBFs mencionadas em Mensagens
    obfs_mensagem: list[dict[str, Any]] = []
    for m in snapshot.get("mensagens") or []:
        assunto = m.get("assunto") or ""
        an = _norm(assunto)
        if not ("OBF" in an or "OBRIGACAO DE FAZER" in an or "MULTA POR DESCUMPRIMENTO" in an):
            continue
        if "DEFINITIVA" in an:
            cat_msg = "DEFINITIVA"
        elif "PROVISORIA" in an:
            cat_msg = "PROVISORIA"
        elif "DIFICULDADE" in an or "MULTA" in an or "DEVOLUCAO" in an:
            cat_msg = "ALERTA_OBF"
        else:
            cat_msg = "ESCLARECIMENTO"
        obfs_mensagem.append(
            {
                "data": m.get("data") or "",
                "assunto": assunto,
                "categoria": cat_msg,
                "de": m.get("de") or "",
                "para": m.get("para") or "",
                "aberta": bool(m.get("aberta")),
                "trecho": (m.get("corpo") or "")[:180],
            }
        )

    obfs_mensagem.sort(key=lambda x: _parse_dt(x["data"]), reverse=True)

    qtd_prov = sum(1 for o in obfs_workflow if o["tipo"] == "PROVISORIA")
    qtd_def = sum(1 for o in obfs_workflow if o["tipo"] == "DEFINITIVA")
    qtd_outras = sum(1 for o in obfs_workflow if o["tipo"] == "OUTRA_OBF")
    qtd_abertas = sum(1 for o in obfs_workflow if not o["concluida"])
    qtd_msg_def = sum(1 for m in obfs_mensagem if m["categoria"] == "DEFINITIVA")
    qtd_msg_prov = sum(1 for m in obfs_mensagem if m["categoria"] == "PROVISORIA")
    qtd_msg_alerta = sum(1 for m in obfs_mensagem if m["categoria"] == "ALERTA_OBF")

    total_obfs = len(obfs_workflow)

    if total_obfs == 0 and not obfs_mensagem:
        situacao = "SEM_OBF"
        situacao_texto = "Nenhuma OBF localizada nos workflows ou mensagens."
    elif qtd_abertas > 0:
        situacao = "OBF_EM_ABERTO"
        situacao_texto = f"{qtd_abertas} OBF(s) ainda em aberto nos workflows."
    elif qtd_def > 0:
        situacao = "OBF_DEFINITIVA_OK"
        situacao_texto = f"{qtd_def} OBF(s) definitiva(s) concluída(s) no workflow" + (
            f" (além de {qtd_prov} provisória(s))." if qtd_prov else "."
        )
    elif qtd_msg_def > 0:
        situacao = "OBF_DEFINITIVA_SO_MENSAGEM"
        situacao_texto = (
            f"Nenhuma OBF definitiva no Workflow, mas há {qtd_msg_def} mensagem(ns) de OBF DEFINITIVA "
            f"(verificar se foi cumprida fora do fluxo padrão)."
        )
    elif qtd_prov > 0:
        situacao = "SO_PROVISORIA"
        situacao_texto = f"{qtd_prov} OBF(s) provisória(s) (suspensão/recálculo), SEM OBF definitiva no workflow."
    else:
        situacao = "OBF_REGISTRADA"
        situacao_texto = f"{total_obfs} workflow(s) de OBF e {len(obfs_mensagem)} mensagem(ns) relacionada(s)."

    return {
        "total_obfs": total_obfs,
        "total_provisorias": qtd_prov,
        "total_definitivas": qtd_def,
        "total_outras": qtd_outras,
        "total_abertas": qtd_abertas,
        "qtd_msg_obf": len(obfs_mensagem),
        "qtd_msg_definitiva": qtd_msg_def,
        "qtd_msg_provisoria": qtd_msg_prov,
        "qtd_msg_alerta": qtd_msg_alerta,
        "situacao": situacao,
        "situacao_texto": situacao_texto,
        "obfs_workflow": obfs_workflow,
        "obfs_mensagem": obfs_mensagem[:12],
    }


def analisar_workflows_diferenciados(snapshot: dict[str, Any], regras: dict[str, Any]) -> dict[str, Any]:
    """
    Analisa todos os workflows do processo destacando:
      - Workflows abertos/vencidos
      - Workflows diferenciados ("algo diferente" além de saneamento/subsídios padrão),
        como Acordo, Laudo/Fraude SBK, Autor Contumaz, Advogado Agressor, Litispendência,
        Óbito, IRDR, Cálculo acima de 5k, Dano Material, Demanda Migrada, etc.
      - Desfecho de liminar registrado no Saneamento Inicial (ex: LIMINAR INDEFERIDA, NÃO HÁ PEDIDO LIMINAR)
    """
    cfg = regras.get("workflow", {})
    status_ok = [_norm(s) for s in cfg.get("status_concluido", ["CONCLUIDO"])]
    wkfs = snapshot.get("workflows") or []

    abertos: list[dict[str, Any]] = []
    grupos: dict[str, list[dict[str, Any]]] = defaultdict(list)
    liminar_saneamento = ""

    for idx, w in enumerate(wkfs):
        wid = str(w.get("workflow_id") or "").strip() or f"ROW_{idx}"
        grupos[wid].append(w)
        if _norm(w.get("status") or "") not in status_ok:
            abertos.append(
                {
                    "workflow_id": wid,
                    "workflow": w.get("workflow") or "",
                    "fluxo": w.get("fluxo") or "",
                    "tarefa": w.get("tarefa") or "",
                    "status": w.get("status") or "",
                }
            )
        wf_n = _norm(w.get("workflow") or "")
        fl_n = _norm(w.get("fluxo") or "")
        if "SANEAMENTO INICIAL" in wf_n and any(
            k in fl_n for k in ("LIMINAR", "TUTELA", "OBITO")
        ):
            liminar_saneamento = (w.get("fluxo") or "").strip()

    diferenciados: list[dict[str, Any]] = []
    for wid, rows in grupos.items():
        wf_nome = rows[0].get("workflow") or ""
        wf_n = _norm(wf_nome)
        fluxos = [
            (r.get("fluxo") or "").strip()
            for r in rows
            if (r.get("fluxo") or "").strip() and _norm(r.get("fluxo") or "") != "CURSO PRINCIPAL"
        ]
        fluxos_unicos = list(dict.fromkeys(fluxos))
        texto_all = f"{wf_nome} {' '.join(fluxos_unicos)}"

        # Classifica se é diferenciado
        cat_match = None
        sev_match = "info"
        for cat, termos, sev in _CATEGORIAS_WKF_DIFERENCIADO:
            if _contem_algum(texto_all, termos):
                # Saneamento Inicial já expõe o status da liminar em 'liminar_saneamento' (exceto suspeita de óbito)
                if "SANEAMENTO INICIAL" in wf_n and cat == "OBF / Liminar":
                    continue
                # Evita marcar "SUBSIDIOS FRAUDE - CARTAO" sem laudo como diferenciado
                if cat == "Laudo / Fraude Documental" and "SUBSIDIOS FRAUDE" in wf_n and "LAUDO" not in wf_n:
                    continue
                cat_match = cat
                sev_match = sev
                break

        eh_padrao = any(p in wf_n for p in _WKFS_PADRAO)
        if not cat_match and eh_padrao:
            continue
        if not cat_match:
            cat_match = "Outro Fluxo Especial"

        concluido = all(_norm(r.get("status") or "") in status_ok for r in rows)
        diferenciados.append(
            {
                "workflow_id": wid,
                "categoria": cat_match,
                "severidade": "err" if not concluido else sev_match,
                "workflow": wf_nome,
                "fluxos_relevantes": fluxos_unicos[:3],
                "concluido": concluido,
                "qtd_tarefas": len(rows),
            }
        )

    # Ordena: abertos primeiro, depois categorias mais críticas
    diferenciados.sort(key=lambda d: (d["concluido"], d["categoria"]))

    if not diferenciados and not abertos:
        resumo = f"Apenas workflows de rotina ({len(grupos)} fluxo(s) padrão, todos concluídos)."
    else:
        cats = list(dict.fromkeys(d["categoria"] for d in diferenciados))
        resumo = f"{len(diferenciados)} workflow(s) diferenciado(s): {', '.join(cats[:5])}."
        if abertos:
            resumo += f" Atenção: {len(abertos)} tarefa(s) em aberto!"

    return {
        "total_registros": len(wkfs),
        "total_unicos": len(grupos),
        "qtd_abertos": len(abertos),
        "qtd_diferenciados": len(diferenciados),
        "liminar_saneamento": liminar_saneamento,
        "abertos": abertos[:10],
        "diferenciados": diferenciados[:20],
        "resumo": resumo,
    }


def analisar_mensagens_completo(snapshot: dict[str, Any], regras: dict[str, Any]) -> dict[str, Any]:
    """
    Entende TODAS as mensagens do processo (além dos 6 temas impeditivos):
      - Quem falou por último (Banco vs Escritório) e quando
      - Contagem de não lidas
      - Tópicos extras detectados (OBF, Acordo, Reabertura, Recurso, Perícia/SBK, etc.)
      - Agrupamento em fios de conversa (threads por assunto) para leitura rápida
    """
    escritorio = _norm(regras.get("escritorio_nome", "MASCARENHAS BARBOSA ADVOGADOS"))
    msgs = list(snapshot.get("mensagens") or [])
    if not msgs:
        return {
            "total": 0,
            "relevantes": 0,
            "nao_lidas_escritorio": 0,
            "quem_falou_por_ultimo": "Nenhum",
            "ultima_interacao": None,
            "topicos_extras": [],
            "threads": [],
            "narrativa": "Nenhuma mensagem trocada na causa.",
        }

    def _eh_esc(campo: str) -> bool:
        return escritorio in _norm(campo)

    msgs.sort(key=lambda m: _parse_dt(m.get("data") or ""))
    relevantes = [m for m in msgs if _eh_esc(m.get("de") or "") or _eh_esc(m.get("para") or "")]
    nao_lidas = [m for m in relevantes if m.get("aberta") and _eh_esc(m.get("para") or "")]

    base = relevantes if relevantes else msgs
    ultima = base[-1]
    eh_ultima_esc = _eh_esc(ultima.get("de") or "")
    quem_ult = "Escritório" if eh_ultima_esc else "Banco"

    ultima_interacao = {
        "data": ultima.get("data") or "",
        "assunto": ultima.get("assunto") or "",
        "de": ultima.get("de") or "",
        "para": ultima.get("para") or "",
        "lado": quem_ult,
        "aberta": bool(ultima.get("aberta")),
        "trecho": (ultima.get("corpo") or "").strip()[:260],
    }

    # Agrupa por assunto normalizado (threads)
    threads_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for m in base:
        chave = _norm(m.get("assunto") or "SEM ASSUNTO")
        threads_map[chave].append(m)

    threads: list[dict[str, Any]] = []
    for _, grupo in threads_map.items():
        ult = grupo[-1]
        lado_ult = "Escritório" if _eh_esc(ult.get("de") or "") else "Banco"
        threads.append(
            {
                "assunto": ult.get("assunto") or "Sem assunto",
                "qtd": len(grupo),
                "ultima_data": ult.get("data") or "",
                "ultimo_lado": lado_ult,
                "tem_nao_lida": any(x.get("aberta") and _eh_esc(x.get("para") or "") for x in grupo),
                "trecho": (ult.get("corpo") or "").strip()[:220],
            }
        )
    threads.sort(key=lambda t: _parse_dt(t["ultima_data"]), reverse=True)

    # Tópicos extras detectados
    topicos_extras: list[dict[str, Any]] = []
    for nome_topico, termos in _TOPICOS_EXTRAS_MSG:
        hits = [m for m in base if _contem_algum(m.get("assunto") or "", termos)]
        if hits:
            u = hits[-1]
            topicos_extras.append(
                {
                    "topico": nome_topico,
                    "qtd": len(hits),
                    "ultima_data": u.get("data") or "",
                    "ultimo_lado": "Escritório" if _eh_esc(u.get("de") or "") else "Banco",
                    "ultimo_assunto": u.get("assunto") or "",
                }
            )

    narrativa = (
        f"{len(msgs)} mensagem(ns) no total ({len(threads)} assunto(s)). "
        f"Última interação em {ultima_interacao['data']} por {quem_ult}: \"{ultima_interacao['assunto']}\"."
    )
    if nao_lidas:
        narrativa += f" Há {len(nao_lidas)} mensagem(ns) NÃO LIDA(S) direcionada(s) ao escritório."

    return {
        "total": len(msgs),
        "relevantes": len(relevantes),
        "nao_lidas_escritorio": len(nao_lidas),
        "quem_falou_por_ultimo": quem_ult,
        "ultima_interacao": ultima_interacao,
        "topicos_extras": topicos_extras,
        "threads": threads[:15],
        "narrativa": narrativa,
    }


def _acao_recomendada_impeditivo(etapa: str, msg: str) -> tuple[str, str]:
    """Retorna (responsavel, acao_recomendada) para cada etapa impeditiva."""
    en = _norm(etapa)
    mn = _norm(msg)
    if "DOCUMENTOS DA CAUSA" in en:
        return "Escritório", "Anexar 'ANDAMENTO DO PROCESSO - PRINT' atualizado na aba Documentos da Causa."
    if "WORKFLOW - OBF DEFINITIVA" in en:
        return (
            "Escritório",
            "Abrir e concluir workflow de OBF definitiva (Implantação, Liquidação ou Cancelamento de Cartão/Plástico) para evitar cobrança indevida.",
        )
    if "WORKFLOW - OBF" in en:
        return "Escritório", "Concluir a OBF definitiva correspondente (Revogação ou Cancelamento) para fechar a OBF provisória."
    if "WORKFLOW - STATUS GERAL" in en:
        return "Escritório", "Concluir ou regularizar as tarefas de workflow que ainda estão em aberto/vencidas."
    if "ANDAMENTOS - DECISOES" in en:
        if "DESATUALIZADO" in mn:
            return "Escritório", "Atualizar os andamentos no e-Xyon cadastrando a decisão condenatória/acórdão que gerou o pagamento."
        if "SEM DOCUMENTO" in mn or "DOCS = 0" in mn:
            return "Escritório", "Anexar o PDF da sentença/acórdão no andamento correspondente (Docs >= 1)."
        return "Tribunal / Escritório", "Verificar se já houve sentença/acórdão no tribunal e cadastrar o andamento com documento."
    if "FINANCEIRO - BLOQUEIO EM CONTA" in en:
        return "Escritório", "Anexar o comprovante/documento de transferência no lançamento de Transferência Perda / Bloqueio em Conta."
    if "MENSAGENS" in en:
        if "[BANCO]" in mn:
            return "Banco", "Cobrar retorno/baixa do BMG na mensagem em andamento."
        return "Escritório", "Responder ou dar ciência/trativa à mensagem pendente no e-Xyon."
    return "Escritório", "Auditar pendência e regularizar no e-Xyon antes do encerramento."


def classificar_perfil_liminar_condenacao(
    avaliacao: dict[str, Any],
    obf: dict[str, Any],
    desfecho: str = "",
) -> dict[str, Any]:
    """
    Separa os casos de CONDENAÇÃO (com pagamento ou sentença/acórdão procedente/parcial)
    conforme a presença ou ausência total de liminar/OBF:
      - CONDENACAO_SEM_NENHUMA_OBF (CRÍTICO): sem OBF provisória, sem OBF definitiva, sem OBF em msg
      - CONDENACAO_SO_PROVISORIA: teve suspensão/liminar provisória, mas falta OBF definitiva
      - CONDENACAO_OBF_SO_MENSAGEM: sem WKF de OBF, mas há tratativa de OBF nas mensagens
      - CONDENACAO_OBF_DEFINITIVA_OK: possui OBF definitiva concluída no workflow
      - NAO_CONDENACAO: demais casos
    """
    tipo_fluxo = (avaliacao.get("tipo_fluxo") or "").upper()
    etapas_bloq = [
        item.get("etapa", "")
        for item in (avaliacao.get("checklist") or [])
        if item.get("status") in ("BLOQUEIO", "PENDENTE")
    ]
    eh_condenacao = (
        tipo_fluxo == "COM_PAGAMENTO"
        or desfecho in ("PROCEDENTE", "PARCIAL_PROCEDENTE")
        or "Workflow - OBF Definitiva" in etapas_bloq
    )

    if not eh_condenacao:
        return {
            "eh_condenacao": False,
            "codigo": "NAO_CONDENACAO",
            "rotulo": "Sem condenação",
            "risco_critico": False,
            "explicacao": "Processo sem condenação identificada.",
        }

    tot_wkf = obf.get("total_obfs", 0)
    tot_prov = obf.get("total_provisorias", 0)
    tot_def = obf.get("total_definitivas", 0)
    tot_abertas = obf.get("total_abertas", 0)
    qtd_msg_obf = obf.get("qtd_msg_obf", 0)

    if tot_def > 0 and tot_abertas == 0:
        return {
            "eh_condenacao": True,
            "codigo": "CONDENACAO_OBF_DEFINITIVA_OK",
            "rotulo": "Condenação c/ OBF Definitiva OK",
            "risco_critico": False,
            "explicacao": f"Condenação coberta por {tot_def} OBF(s) definitiva(s) concluída(s) no workflow.",
        }
    if tot_wkf == 0:
        extra_msg = (
            f" (há {qtd_msg_obf} mensagem(ns) citando OBF, mas NENHUM workflow de OBF foi localizado)."
            if qtd_msg_obf > 0
            else " (nem suspensão provisória, nem OBF definitiva)."
        )
        return {
            "eh_condenacao": True,
            "codigo": "CONDENACAO_SEM_NENHUMA_OBF",
            "rotulo": "Condenação SEM Nenhuma Liminar/OBF",
            "risco_critico": True,
            "explicacao": (
                f"ALERTA CRÍTICO: Processo de condenação sem NENHUM workflow de OBF/liminar{extra_msg} "
                "— alto risco de cobrança/desconto seguir ativo."
            ),
        }
    if tot_prov > 0 and tot_def == 0:
        return {
            "eh_condenacao": True,
            "codigo": "CONDENACAO_SO_PROVISORIA",
            "rotulo": "Condenação só c/ OBF Provisória",
            "risco_critico": False,
            "explicacao": f"Houve {tot_prov} OBF(s) provisória(s)/suspensão, mas falta concluir a OBF definitiva.",
        }
    return {
        "eh_condenacao": True,
        "codigo": "CONDENACAO_OBF_PENDENTE",
        "rotulo": "Condenação c/ OBF Pendente",
        "risco_critico": False,
        "explicacao": "Há registro de OBF no workflow, porém ainda pendente/sem definitiva concluída.",
    }


def gerar_diagnostico_completo(
    snapshot: dict[str, Any],
    avaliacao: dict[str, Any],
    regras: dict[str, Any],
    desfecho: str = "",
) -> dict[str, Any]:
    """
    Gera o Raio-X completo caso a caso combinando:
      1. Estágio processual atual (em que pé o processo está)
      2. Mapa completo de OBFs (provisórias/suspensão até definitivas + mensagens de OBF)
      3. Perfil crítico de Liminar/OBF em casos de Condenação
      4. Análise de Workflows diferenciados e abertos
      5. Síntese + Inteligência NLP (assunto + corpo) de todas as mensagens (recusa de pagamento!)
      6. Estudo detalhado dos impeditivos com ação recomendada
      7. Narrativa executiva consolidada
    """
    estagio = analisar_estagio_processual(snapshot)
    obf = analisar_obfs_detalhado(snapshot, regras)
    perfil_obf_cond = classificar_perfil_liminar_condenacao(avaliacao, obf, desfecho=desfecho)
    obf["perfil_condenacao"] = perfil_obf_cond
    wkf = analisar_workflows_diferenciados(snapshot, regras)
    msgs = analisar_mensagens_completo(snapshot, regras)
    nlp_msgs = NLP_MENSAGENS.analisar_processo(
        snapshot.get("mensagens") or [],
        regras.get("escritorio_nome", "MASCARENHAS BARBOSA ADVOGADOS"),
    )

    estudo_impeditivos: list[dict[str, Any]] = []
    for item in avaliacao.get("checklist") or []:
        if item.get("status") in ("BLOQUEIO", "PENDENTE"):
            resp, acao = _acao_recomendada_impeditivo(item.get("etapa", ""), item.get("mensagem", ""))
            estudo_impeditivos.append(
                {
                    "etapa": item.get("etapa", ""),
                    "status": item.get("status", ""),
                    "responsavel": resp,
                    "mensagem": item.get("mensagem", ""),
                    "acao_recomendada": acao,
                    "evidencias": item.get("evidencias") or [],
                }
            )

    # Narrativa executiva (destaca alertas críticos no início!)
    partes_narr: list[str] = []
    if perfil_obf_cond["risco_critico"]:
        partes_narr.append("🚨 CONDENAÇÃO SEM NENHUMA LIMINAR/OBF (risco de cobrança ativa).")
    if nlp_msgs["pgto_recusado_ativo"] and nlp_msgs["ultima_recusa"]:
        ur = nlp_msgs["ultima_recusa"]
        partes_narr.append(
            f"❌ PAGAMENTO RECUSADO/GLOSADO PELO BANCO em {ur['data']} ({ur['motivo_recusa']})."
        )

    if estagio["ultima_data"]:
        partes_narr.append(
            f"Processo em estágio '{estagio['rotulo']}' (último andamento em {estagio['ultima_data']})."
        )
    else:
        partes_narr.append(f"Estágio processual: {estagio['rotulo']}.")

    partes_narr.append(
        f"OBFs: {obf['total_obfs']} no workflow ({obf['total_provisorias']} provisória(s), "
        f"{obf['total_definitivas']} definitiva(s))"
        + (f" e {obf['qtd_msg_obf']} menção(ões) em mensagens." if obf["qtd_msg_obf"] else ".")
    )

    if wkf["qtd_diferenciados"] > 0 or wkf["qtd_abertos"] > 0:
        partes_narr.append(wkf["resumo"])

    if msgs["total"] > 0 and msgs["ultima_interacao"]:
        ui = msgs["ultima_interacao"]
        partes_narr.append(
            f"Mensagens ({msgs['total']}): última em {ui['data']} por {ui['lado']} ({ui['assunto']})."
        )

    return {
        "estagio_processual": estagio,
        "resumo_obf": obf,
        "perfil_liminar_condenacao": perfil_obf_cond,
        "analise_workflows": wkf,
        "sintese_mensagens": msgs,
        "nlp_mensagens": nlp_msgs,
        "estudo_impeditivos": estudo_impeditivos,
        "narrativa_executiva": " ".join(partes_narr),
    }
