# BMG Radar — Inteligência Processual & RPA para o e-Xyon

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-Backend-009688?logo=fastapi&logoColor=white)
![Playwright](https://img.shields.io/badge/Playwright-RPA%20e--Xyon-2EAD33?logo=playwright&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-WAL%20Database-003B57?logo=sqlite&logoColor=white)
![NLP](https://img.shields.io/badge/IA%20%2F%20NLP-An%C3%A1lise%20de%20Mensagens-F37021)

O **BMG Radar** é uma plataforma de **automação (RPA) e inteligência processual** desenvolvida em **Python + Playwright + FastAPI + SQLite**, criada para auditar, classificar e gerenciar processos do **Banco BMG no portal e-Xyon** em larga escala.

A ferramenta substitui a conferência manual aba por aba por um **Raio-X 360º automatizado**, reunindo em um único banco de dados e em painéis dedicados as frentes de **Encerramento**, **Obrigações de Fazer (OBF)**, **Pagamentos**, **Bloqueios Judiciais** e **Gestão de Falhas (Financeiras e de Ranking)**.

---

## Como essa automação ajuda a equipe na prática

A auditoria manual de um processo no e-Xyon exige abrir diversas abas (*Status, Financeiro paginado, Workflows com rolagem virtual, Mensagens completas, Andamentos e Documentos da Causa*), cruzar prazos e interpretar trocas de mensagens entre o escritório e o Banco. Em carteiras com centenas de processos, esse trabalho manual gera gargalos, atrasos no encerramento e risco financeiro direto.

| Desafio na Rotina Manual | Como o BMG Radar Resolve |
| :--- | :--- |
| **Minutos gastos por processo** abrindo 6+ abas e lendo dezenas de workflows e mensagens | **Coleta automatizada em lote** com salvamento em SQLite e diagnóstico instantâneo em tela |
| **Processos travados por detalhes simples** (ex.: falta apenas anexar um print para encerrar) | Identificação automática de **Quase Aptos (Só Print)** para destravar encerramentos rápidos |
| **Condenações pagas sem OBF cumprida** passando despercebidas (risco de astreintes e novos bloqueios) | Alerta crítico de **Condenação sem Nenhuma OBF** e mapa completo de **OBF Provisória → Definitiva** |
| **Pagamentos recusados/glosados pelo Banco** escondidos no meio das mensagens | **Inteligência Computacional (NLP)** lê o texto completo das mensagens e extrai o motivo exato da recusa |
| **Falhas Financeiras (R$) e de Procedimento (Ranking)** sem controle de contestação ou reversão | Rastreamento do ciclo completo: **Bloqueio → Falha (R$ ou Ranking) → Contestação → Reversão/Manutenção** |
| **Falta de visibilidade gerencial** sobre onde o processo está parado | Classificação automática de **Gargalo (Escritório, Banco ou Tribunal)** + tempo parado (`>30d`) + exportação para Excel |

### Ganhos diretos para o escritório
- **Redução drástica do tempo operacional**: a equipe deixa de gastar horas conferindo abas repetitivas e passa a atuar diretamente nos impedimentos reais.
- **Proteção financeira e de indicadores (Ranking)**: identifica imediatamente falhas financeiras aplicadas (em R$ ou % da condenação) e falhas de procedimento sem contestação, permitindo agir dentro do prazo para buscar reversão.
- **Priorização inteligente**: separa o que depende do **Escritório**, o que aguarda resposta do **Banco** e o que está parado no **Tribunal** (ex.: *Aguardando Sentença*, *Aguardando Acórdão*, *Suspenso Tema 1414 STJ*).
- **Base única para múltiplas frentes**: todas as carteiras (*Encerramento*, *OBF*, *Pagamento*, *Bloqueio*) compartilham o mesmo banco de dados, evitando retrabalho entre equipes.

---

## Principais Funcionalidades

### 1. Painel Unificado Multi-Frentes
- **Encerramento**: visão consolidada por desfecho (*Improcedente, Extinto, Parcial Procedente, Procedente, Desatualizado*), distribuição por gargalo, principais impedimentos, estágios processuais e caixinhas interativas de atalho rápido.
- **Gestão de OBFs**: mapeia todas as OBFs do processo — desde a **OBF Provisória / Suspensão** até a **OBF Definitiva** e menções em mensagens — destacando condenações sem nenhuma OBF ou apenas com provisória.
- **Pagamento & Bloqueio**: controla condenações pagas, bloqueios sem comprovante/documento, pagamentos recusados/glosados, pedidos de esclarecimento e a faixa de impacto financeiro das falhas (**Falhas Financeiras em R$ — Revertidas vs. Não Revertidas** separadas de **Falhas de Procedimento / Ranking**).
- **Encerrados & Não Encontrados**: histórico de processos já encerrados no portal e fila dedicada para recoleta de casos não encontrados/migrados.

### 2. Raio-X 360º por Processo
Ao clicar em qualquer CIV, o painel exibe um dossiê completo com:
- **Estágio Processual Atual** e cadeia decisória (*Em Conhecimento, Aguardando Sentença, Sentença, Aguardando Acórdão, Acórdão Provido/Parcial/Não Provido, Cumprimento de Sentença, Suspenso IRDR/Tema 1414*).
- **Mapa de OBFs** (quantidade, status, fluxo provisório vs. definitivo e ocorrências em mensagens).
- **Workflows Diferenciados** (*Acordo, Laudo/Fraude SBK, Autor Contumaz, Óbito, Cálculos, IRDR*).
- **Checklist de Impedimentos** indicando o motivo exato e a ação recomendada.
- **Abas completas** de Financeiro (com abertura de dano moral, material, multa, astreinte e honorários), Workflows (com SLA e atraso), Mensagens (agrupadas por assunto/conversa com corpo integral), Andamentos e Documentos da Causa.

### 3. Inteligência Computacional (NLP) em Mensagens
Em vez de olhar apenas o assunto da mensagem, o motor de NLP (`TF-IDF + similaridade de cosseno + regras semânticas`) analisa o **corpo completo das mensagens** para detectar automaticamente:
- Recusas e glosas de pagamento pelo Banco (extraindo o motivo da recusa).
- Pedidos de esclarecimento ou pendências documentais.
- Ciclo completo de **Bloqueio → Falha**: extrai o culpado apontado no relatório de bloqueio (*Juiz, Banco, Escritório ou Assessoria Anterior*), distingue **Falha Financeira (R$)** de **Falha de Procedimento (Ranking)** e acompanha se houve contestação e se o Banco reverteu ou manteve a falha.

### 4. Filtros Combináveis, Importador em Lote & Modo Portátil
- **Filtros combináveis (`⚙ Filtros`)** com tags removíveis para cruzar múltiplos critérios simultaneamente.
- **Importador com fila persistente (SQLite)**: aceita lista de CIVs ou planilhas `.xlsx`/`.csv`, tagueando a carteira de origem (*Encerramento, Bloqueio, OBF, Pagamento*), com pausa segura, controle de ritmo anti-bloqueio e recoleta direcionada da seleção atual.
- **Exportação para Excel (CSV UTF-8)** respeitando exatamente os filtros aplicados.
- **Versão Portátil (HTML único offline)**: permite compartilhar o painel completo com toda a base e o Raio-X 360º em um único arquivo `.html` que abre direto no navegador sem precisar de servidor.

---

## Arquitetura e Hierarquia em Camadas

O projeto foi desenhado em **6 camadas desacopladas** para facilitar manutenção, evolução de regras de negócio e reavaliação offline da base sem precisar acessar o e-Xyon novamente:

```mermaid
flowchart TD
    A["1. Coleta RPA (scraper/exyon_client.py)<br/>Playwright somente-leitura no e-Xyon"] --> B["2. Modelos de Dados (models/processo.py)<br/>SnapshotProcesso + Parecer + Itens"]
    B --> C["3. Persistência (storage/database.py)<br/>SQLite WAL (causas + fila_importacao)"]
    C --> D["4. Motor de Regras & IA (evaluators/ + config/)<br/>Regras JSON + Diagnóstico 360º + NLP Mensagens"]
    D --> E["5. API & Orquestração (web/server.py)<br/>FastAPI + Cache Inteligente + Fila RPA"]
    E --> F["6. Painel Web (web/index.html)<br/>Dashboard Multi-Frentes (Claro/Escuro)"]
```

### Como cada camada funciona na hierarquia
1. **Camada de Configuração (`config/regras_encerramento.json`)**
   - Centraliza todas as regras de negócio editáveis (nomes de workflows de OBF, fases de decisão, palavras-chave de mensagens, documentos obrigatórios). Alterou uma regra? O sistema reavalia toda a base **offline** em segundos, sem recoletar nada no portal.
2. **Camada de Modelos (`models/processo.py`)**
   - Define os contratos tipados (`SnapshotProcesso`, `StatusProcessoInfo`, `LancamentoFinanceiro`, `ItemWorkflow`, `MensagemItem`, `AndamentoItem`, `DocumentoCausaItem`, `AvaliacaoEncerramento`), garantindo consistência entre coleta, banco e avaliadores.
3. **Camada de Coleta RPA (`scraper/exyon_client.py`)**
   - Atua em modo **estritamente somente-leitura** no e-Xyon, preservando a sessão autenticada em `.session_profile/`.
   - Coleta todas as abas (incluindo paginação completa de Financeiro/Andamentos, recarga de grid completo de Workflows sem truncar em 20 linhas e extração do corpo integral das Mensagens via `data-dsmsg`), com ritmo cadenciado e proteção automática contra bloqueios de taxa (HTTP 403/429).
4. **Camada de Persistência (`storage/database.py`)**
   - Armazena todos os snapshots, avaliações, tags de carteira (`ENCERRAMENTO`, `BLOQUEIO`, `OBF`, `PAGAMENTO`), datas de atualização e a fila do importador em **SQLite (modo WAL)** com normalização automática de CIVs.
5. **Camada de Inteligência & Avaliação (`evaluators/`)**
   - `encerramento.py`: aplica o motor de regras (Fluxo Sem Pagamento e Fluxo Com Pagamento) e gera o checklist de impedimentos.
   - `diagnostico_processual.py`: constrói o Raio-X 360º (estágio processual, cadeia decisória, mapa completo de OBFs e workflows diferenciados).
   - `mensagens_inteligencia.py`: agrupa conversas por tema e identifica pendências de ação do Escritório vs. Banco.
   - `nlp_mensagens.py`: classificador NLP (TF-IDF + regras semânticas) para glosas/recusas de pagamento e ciclo completo de Bloqueio → Falha Financeira vs. Ranking.
6. **Camada de Apresentação & API (`web/server.py` + `web/index.html`)**
   - Backend FastAPI com cache em memória invalidado automaticamente a cada atualização, endpoints de consulta/exportação/reavaliação e interface SPA responsiva com tema claro/escuro.

---

## Estrutura do Projeto

```text
BMG - ENCERRAMENTO/
├── config/
│   └── regras_encerramento.json      # Catálogo configurável de regras de negócio
├── data/
│   └── bmg_encerramento.db           # Banco SQLite WAL (base unificada + fila)
├── evaluators/
│   ├── encerramento.py               # Motor principal de regras de encerramento
│   ├── diagnostico_processual.py     # Raio-X 360º (estágio, OBFs, workflows)
│   ├── mensagens_inteligencia.py     # Análise estruturada por assunto/conversa
│   └── nlp_mensagens.py              # IA/NLP para glosas, bloqueios e falhas
├── models/
│   └── processo.py                   # Modelos tipados do Snapshot e Avaliação
├── scraper/
│   └── exyon_client.py               # Coletor RPA Playwright somente-leitura
├── storage/
│   └── database.py                   # Camada de persistência SQLite + migrações
├── web/
│   ├── server.py                     # API FastAPI, fila RPA e cache de métricas
│   ├── index.html                    # Painel BMG Radar (multi-frentes)
│   └── assets/                       # Identidade visual (logo e favicon)
├── main.py                           # Execução via linha de comando (CLI / --demo)
├── requirements.txt                  # Dependências do projeto
└── README.md                         # Documentação do projeto
```

---

## Como Executar

### 1. Instalar dependências
```powershell
pip install -r requirements.txt
pip install fastapi uvicorn openpyxl
playwright install chromium
```

### 2. Iniciar o Painel Web (BMG Radar)
```powershell
python -m web.server
```
Depois, abra no navegador: **http://127.0.0.1:8080**

1. Clique em **Conectar** no topo direito para abrir o navegador do e-Xyon e realizar o login/CAPTCHA uma única vez (a sessão fica salva em `.session_profile/`).
2. Avalie CIVs avulsos pela barra rápida ou importe uma planilha/lista na aba **Importador** escolhendo a carteira desejada.
3. Acompanhe o progresso em tempo real e explore os painéis de **Encerramento**, **OBF** e **Pagamento & Bloqueio**.

### 3. Modo CLI / Demonstração Offline
```powershell
# Demonstração offline do motor de regras
python main.py --demo

# Avaliar uma causa específica via terminal
python main.py --civ CIV1454403
```

---

## Segurança e Boas Práticas
- **Somente leitura no e-Xyon**: o robô não altera dados, não protocola nem modifica cadastros no portal — atua exclusivamente na coleta para auditoria.
- **Autenticação humana**: login e CAPTCHA são realizados manualmente pelo usuário; a automação nunca tenta burlar mecanismos de segurança.
- **Ritmo seguro de coleta**: delays cadenciados entre requisições e pausa automática em caso de limite de taxa, protegendo o acesso do escritório.
- **Dados sensíveis fora do repositório**: banco de dados, sessão do navegador e arquivos temporários permanecem locais e ignorados pelo `.gitignore`.
