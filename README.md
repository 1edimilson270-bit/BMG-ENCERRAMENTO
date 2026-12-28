# RPA BMG — Avaliação de Processos no e-Xyon

Automação em **Python + Playwright** estruturada por camadas para avaliar processos no **Gestor Jurídico BMG (e-Xyon)**, iniciando pela frente de **Encerramento (Fluxo 1 — Processo sem Pagamento)**.

## Estrutura

- `config/regras_encerramento.json` — Catálogo configurável de nomes de workflows de OBF, fases de decisão, tipos financeiros e documentos obrigatórios.
- `models/processo.py` — Modelos de dados do Snapshot completo do processo e do parecer da avaliação.
- `scraper/exyon_client.py` — Coletor Playwright somente-leitura (Status, Financeiro paginado, Workflow, Mensagens, Andamentos paginados e popup de Documentos da Causa).
- `evaluators/encerramento.py` — Motor de regras de Encerramento (Fluxo 1: Sem Pagamento).
- `main.py` — Runner CLI (suporta execução real no e-Xyon e modo `--demo` offline).

## Como testar

### 1. Demonstração offline do motor de regras
```powershell
python main.py --demo
```

### 2. Executar em uma ou mais causas reais no e-Xyon
```powershell
python main.py --civ CIV1454403 --debug
```
O navegador abrirá no portal do e-Xyon para você preencher login + CAPTCHA uma única vez; após pressionar `ENTER`, o robô percorre todas as abas automaticamente e gera o parecer no console e em `output/<CIV>_encerramento.json`.
