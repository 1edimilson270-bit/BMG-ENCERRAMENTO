from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal


@dataclass
class ProcessoEntrada:
    """Parâmetros de entrada de um processo na fila de avaliação."""

    civ: str
    houve_segundo_grau: bool | None = None  # None = inferido automaticamente pelos andamentos
    exige_cancelamento_cartao: bool = False  # Informado antes da automação quando aplicável
    obf_definitiva_esperada: Literal["revogacao", "implantacao", "liquidacao", "cancelamento_cartao"] | None = None
    metadados: dict[str, Any] = field(default_factory=dict)


@dataclass
class LancamentoFinanceiro:
    cod_lancto: str
    tipo_lancto: str
    estorno: str = ""
    data_pagamento: str = ""
    valor: str = ""
    status: str = ""
    justificativa: str = ""
    qtd_docs: int = 0
    pagina: int = 1
    natureza_lancto: str = ""
    forma_pagamento: str = ""
    valor_dano_material: str = ""
    valor_dano_moral: str = ""
    valor_multa: str = ""
    valor_astreinte: str = ""
    valor_honorarios: str = ""
    valor_credito_compensado: str = ""
    saldo_atualizado: str = ""
    procedimento: str = ""
    fonte_pagadora: str = ""


@dataclass
class ItemWorkflow:
    row_index: int
    workflow_id: str
    workflow: str
    fluxo: str
    seq: str
    tarefa: str
    status: str
    inicio_prev: str = ""
    termino_prev: str = ""
    termino_real: str = ""
    grupo: str = ""
    inicio_real: str = ""
    dias_sla: str = ""
    dias_atraso: str = ""
    status_integracao: str = ""


@dataclass
class MensagemItem:
    data: str
    assunto: str
    de: str
    para: str
    aberta: bool  # True quando exibida em vermelho/negrito no e-Xyon
    qtd_docs: int = 0
    corpo: str = ""


@dataclass
class AndamentoItem:
    numero: str
    data_andamento: str
    data_prazo: str
    data_cadastro: str
    fase: str
    resumo: str
    tipo_registro: str = ""  # "ANDAMENTO" ou "WORKFLOW"
    responsavel: str = ""
    qtd_docs: int = 0
    pagina: int = 1


@dataclass
class DocumentoCausaItem:
    nome: str
    tipo: str = ""
    data: str = ""
    observacao: str = ""
    origem: str = ""
    arquivo: str = ""
    responsavel: str = ""


@dataclass
class StatusProcessoInfo:
    situacao_bruta: str
    ativo: bool
    detalhes: dict[str, str] = field(default_factory=dict)


@dataclass
class SnapshotProcesso:
    """Snapshot completo coletado do e-Xyon para uma causa (reutilizável por todas as frentes)."""

    civ: str
    coletado_em: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    parte_contraria: str = ""
    parte_pro: str = ""
    id_servico: str = ""
    cpf: str = ""
    numero_processo: str = ""
    comarca_uf: str = ""
    vara: str = ""
    valor_causa: str = ""
    tipo_acao: str = ""
    status: StatusProcessoInfo | None = None
    financeiro: list[LancamentoFinanceiro] = field(default_factory=list)
    workflows: list[ItemWorkflow] = field(default_factory=list)
    mensagens: list[MensagemItem] = field(default_factory=list)
    andamentos: list[AndamentoItem] = field(default_factory=list)
    documentos_causa: list[DocumentoCausaItem] = field(default_factory=list)


@dataclass
class AnaliseTemaMensagem:
    """Classificação estruturada de um dos 6 temas de mensagens da planilha de gestão."""

    tema: str
    tipo_situacao: str
    status: str
    impede_encerramento: bool
    quem_deve_agir: str  # "Escritório" | "Banco" | "Nenhum"
    ultima_data: str = ""
    resumo: str = ""
    qtd_mensagens: int = 0
    evidencias: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ItemChecklist:
    etapa: str
    status: Literal["OK", "PENDENTE", "BLOQUEIO", "INFO", "NAO_APLICAVEL"]
    mensagem: str
    evidencias: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ResultadoAvaliacaoEncerramento:
    civ: str
    status_final: Literal[
        "APTO_ENCERRAMENTO",
        "IMPEDIDO_ENCERRAMENTO",
        "JA_ENCERRADO",
        "FLUXO_COM_PAGAMENTO",
        "NAO_ENCONTRADO",
    ]
    tipo_fluxo: Literal["SEM_PAGAMENTO", "COM_PAGAMENTO", "INDEFINIDO"]
    apto: bool
    resumo: str
    checklist: list[ItemChecklist] = field(default_factory=list)
    pendencias: list[str] = field(default_factory=list)
    analise_mensagens: list[AnaliseTemaMensagem] = field(default_factory=list)
    avaliado_em: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
