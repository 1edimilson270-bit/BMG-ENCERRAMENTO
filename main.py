from __future__ import annotations

import argparse
import json
import logging
from dataclasses import asdict
from pathlib import Path

from evaluators.encerramento import AvaliadorEncerramento
from models.processo import (
    AndamentoItem,
    DocumentoCausaItem,
    ItemWorkflow,
    LancamentoFinanceiro,
    MensagemItem,
    ProcessoEntrada,
    ResultadoAvaliacaoEncerramento,
    SnapshotProcesso,
    StatusProcessoInfo,
)
from scraper.exyon_client import ExyonClient


def imprimir_relatorio(res: ResultadoAvaliacaoEncerramento) -> None:
    print("\n" + "=" * 72)
    print(f"CAUSA: {res.civ} | FLUXO: {res.tipo_fluxo} | STATUS: {res.status_final}")
    print(f"RESUMO: {res.resumo}")
    print("-" * 72)
    for item in res.checklist:
        print(f"  [{item.status:<12}] {item.etapa}: {item.mensagem}")
        if item.evidencias and item.status in ("BLOQUEIO", "PENDENTE"):
            for ev in item.evidencias[:5]:
                print(f"                 -> {ev}")
    if res.pendencias:
        print("-" * 72)
        print("PENDÊNCIAS:")
        for p in res.pendencias:
            print(f"  - {p}")
    print("=" * 72)


def salvar_json(pasta_saida: Path, civ: str, snap: SnapshotProcesso, res: ResultadoAvaliacaoEncerramento) -> Path:
    pasta_saida.mkdir(parents=True, exist_ok=True)
    destino = pasta_saida / f"{civ}_encerramento.json"
    payload = {
        "avaliacao": asdict(res),
        "snapshot": asdict(snap),
    }
    destino.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return destino


def executar_demo() -> None:
    """Demonstra o motor de avaliação de Encerramento (Fluxo 1 - Sem Pagamento) com 2 cenários."""
    avaliador = AvaliadorEncerramento()

    # Cenário 1: Apto (2 sentenças: 1ª procedente -> acórdão devolveu -> 2ª improcedente; OBF suspensão revogada; msg aberta só de outro escritório)
    snap_apto = SnapshotProcesso(
        civ="CIV9990001",
        parte_contraria="EXEMPLO AUTOR APTO",
        parte_pro="BANCO BMG S.A.",
        status=StatusProcessoInfo(situacao_bruta="ATIVO", ativo=True),
        financeiro=[
            LancamentoFinanceiro(
                cod_lancto="3892259",
                tipo_lancto="HONORÁRIOS INICIAIS",
                estorno="NÃO",
                valor="387,00",
                status="Finalizado",
            )
        ],
        workflows=[
            ItemWorkflow(1, "61343549", "OBF SUSPENSÃO - BMG EM CONTA", "Curso Principal", "1.1", "SUSPENDER", "Concluído"),
            ItemWorkflow(2, "61766834", "GESTORES - Liminar/Obrigação de fazer", "REVOGAR SUSPENSÃO BMG EM CONTA", "1.1", "REVOGAÇÃO", "Concluído"),
        ],
        mensagens=[
            MensagemItem(
                data="21/11/2025 09:26",
                assunto="AUTOR CONTUMAZ",
                de="DIAS COSTA - GIOVANNA",
                para="JESSICA APARECIDA RESCIGNO DE FRANCA",
                aberta=True,  # Outro escritório -> NÃO bloqueia
            ),
            MensagemItem(
                data="14/08/2026 11:30",
                assunto="OBF - DEFINITIVA - BMG EM CONTA - SEM MULTA",
                de="MASCARENHAS BARBOSA ADVOGADOS",
                para="OBRIGACAO DE FAZER",
                aberta=False,
            ),
        ],
        andamentos=[
            AndamentoItem("100001", "10/01/2025", "", "10/01/2025 10:00", "SENTENÇA PROCEDENTE", "ANDAMENTO", "ANDAMENTO", qtd_docs=1, pagina=4),
            AndamentoItem("100002", "15/06/2025", "", "15/06/2025 14:00", "ACÓRDÃO - RETORNO AO 1º GRAU", "ANDAMENTO", "ANDAMENTO", qtd_docs=1, pagina=3),
            AndamentoItem("100003", "20/10/2025", "", "20/10/2025 16:00", "SENTENÇA IMPROCEDENTE", "ANDAMENTO", "ANDAMENTO", qtd_docs=1, pagina=1),
        ],
        documentos_causa=[
            DocumentoCausaItem(nome="SENTENÇA IMPROCEDENTE.pdf", tipo="SENTENÇA"),
            DocumentoCausaItem(nome="ANDAMENTO DO PROCESSO - PRINT.pdf", tipo="ANDAMENTO DO PROCESSO - PRINT"),
        ],
    )

    # Cenário 2: Impedido (OBF suspensão sem revogação + msg aberta para Mascarenhas + falta PRINT + sentença sem doc)
    snap_impedido = SnapshotProcesso(
        civ="CIV9990002",
        parte_contraria="EXEMPLO AUTOR IMPEDIDO",
        parte_pro="BANCO BMG S.A.",
        status=StatusProcessoInfo(situacao_bruta="ATIVO", ativo=True),
        financeiro=[],
        workflows=[
            ItemWorkflow(1, "61343549", "OBF SUSPENSÃO - BMG EM CONTA", "Curso Principal", "1.1", "SUSPENDER", "Concluído"),
            ItemWorkflow(2, "60405988", "SANEAMENTO", "Curso Principal", "2.1", "CONFERIR", "Vencido"),
        ],
        mensagens=[
            MensagemItem(
                data="10/12/2026 11:00",
                assunto="OBF PENDENTE DE COMPROVAÇÃO",
                de="OBRIGACAO DE FAZER",
                para="MASCARENHAS BARBOSA ADVOGADOS",
                aberta=True,  # Nosso escritório -> BLOQUEIA
            ),
        ],
        andamentos=[
            AndamentoItem("59101969", "06/05/2026", "", "06/05/2026 15:14", "PROCESSO EM FASE DE CONHECIMENTO: SENTENCA IMPROCEDENTE", "ANDAMENTO", "ANDAMENTO", qtd_docs=0, pagina=4),
        ],
        documentos_causa=[],
    )

    print("\n>>> DEMO 1: PROCESSO SEM PAGAMENTO APTO PARA ENCERRAMENTO")
    imprimir_relatorio(avaliador.avaliar(snap_apto))

    print("\n>>> DEMO 2: PROCESSO SEM PAGAMENTO COM PENDÊNCIAS (IMPEDIDO)")
    imprimir_relatorio(avaliador.avaliar(snap_impedido))


def main() -> None:
    parser = argparse.ArgumentParser(description="RPA BMG - Avaliação de Encerramento no e-Xyon")
    parser.add_argument("--civ", nargs="+", help="Um ou mais códigos CIV (ex: CIV1454403 CIV1380062)")
    parser.add_argument("--cdp-url", default=None, help="Conectar em um Chrome já aberto (ex: http://localhost:9222)")
    parser.add_argument("--segundo-grau", action="store_true", help="Forçar exigência de acórdão (2º grau)")
    parser.add_argument("--cancelamento-cartao", action="store_true", help="Indicar que há ordem de cancelamento de cartão")
    parser.add_argument("--saida", default="output", help="Pasta para salvar o JSON de saída (padrão: output)")
    parser.add_argument("--debug", action="store_true", help="Salvar HTML bruto de cada aba em output/debug/")
    parser.add_argument("--demo", action="store_true", help="Executar demonstração offline do motor de regras")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

    if args.demo:
        executar_demo()
        return

    if not args.civ:
        parser.error("Informe --civ CIV... ou use --demo para testar o motor de regras offline.")

    avaliador = AvaliadorEncerramento()
    pasta_saida = Path(args.saida)
    debug_dir = pasta_saida / "debug" if args.debug else None

    with ExyonClient(cdp_url=args.cdp_url, headless=False, debug_dir=debug_dir) as client:
        for civ in args.civ:
            entrada = ProcessoEntrada(
                civ=civ,
                houve_segundo_grau=True if args.segundo_grau else None,
                exige_cancelamento_cartao=args.cancelamento_cartao,
            )
            snap = client.coletar_snapshot_sem_pagamento(civ)
            resultado = avaliador.avaliar(snap, entrada)
            imprimir_relatorio(resultado)
            arquivo = salvar_json(pasta_saida, snap.civ, snap, resultado)
            print(f"Relatório JSON salvo em: {arquivo}")


if __name__ == "__main__":
    main()
