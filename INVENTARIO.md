# Inventário do portfólio — o que foi encontrado, incluído e excluído

Levantamento feito em 2026-12-25 sobre `~/workspace`. Nada foi publicado na internet;
esta pasta é só a preparação local para um futuro GitHub.

## Projetos incluídos (11 subpastas)

| Pasta no portfólio | Origem | Código copiado |
|---|---|---|
| 01-atlas-rail-core | `project_atlas/` | atlas_rail_core.py (~1.883 linhas), test_atlas.py |
| 02-vortex-v1-amm-shadow | `project_vortex/` | vortex_core.py, test_vortex.py |
| 03-vortex-v2-reality-audit | `project_vortex_v2/` | fetch_real_data.py, funding_backtest.py, latency_auction_audit.py, test_vortex_v2.py |
| 04-vortex-v3-vps-shadow-runner | `project_vortex_v3/` | shadow_vps_runner.py, report_vps.py, config.example.json, test_shadow_runner.py |
| 05-vortex-v4-base-flash | `project_vortex_v4/` | base_flash_shadow.py, report_base_flash.py, FlashArbSimulator.sol, test_base_flash.py |
| 06-vortex-v5-longtail | `project_vortex_v5/` | longtail_scanner.py, test_longtail.py |
| 07-vortex-v6-brazil-exchanges | `project_vortex_v6_br/` | br_arb_scanner.py, br_10k_scanner.py, test_br_arb.py |
| 08-vortex-v7-p2p-premium | `project_vortex_v7_p2p/` | p2p_premium_scanner.py, analyze_db.py, test_p2p.py |
| 09-vortex-v7-pattern-lab | `project_vortex_v7_pattern_lab/` | pattern_lab.py, HIPOTESES.md, test_pattern_lab.py |
| 10-vortex-v8-deep-patterns | `project_vortex_v8_deep_patterns/` | deep_patterns.py, HIPOTESES_V8.md, test_deep_patterns.py |
| 11-income-scenario-simulator | `cenarios_renda_automatica/` | simulador.py, test_simulador.py |

Cada subpasta tem README.md em inglês (o que foi construído, tecnologias, método e
resultado honesto relatado nos relatórios originais). Os relatórios completos em
português continuam nas pastas de origem e não foram copiados para não duplicar
documentos longos; podem ser adicionados depois se ela quiser.

## Verificação de segredos/dados pessoais

- Varredura por padrões de api_key/secret/password/private_key com valor literal nos
  arquivos .py copiados: **nada encontrado**.
- Nenhum arquivo copiado contém o e-mail das candidaturas nem o telefone dela.
- `config.example.json` é o arquivo de exemplo (sem credenciais reais).

## Excluído e por quê

- **Bancos de dados e outputs** (`output/*.db`, JSONs de resultado, logs): volumosos,
  regeneráveis rodando o código; DBs do v6 somam vários MB.
- **Dados brutos de mercado** (`data/` do v7 pattern lab e do v8, ~90 MB no v8):
  arquivos públicos da Binance Vision, baixáveis de novo pelos scripts.
- **`__pycache__/`**: bytecode gerado.
- **Zips de entrega** (`project_vortex*.zip`, `atlas_rail_core.zip` etc. na raiz):
  duplicam o conteúdo das pastas.
- **`project_vortex_v4_deploy/`**: cópia parcial de deploy do v4, redundante.
- **`PROJECT_VORTEX_V4_DOCUMENTO_UNICO.md`**: documento único de entrega do v4,
  redundante com a pasta do projeto.
- **Currículo e materiais de candidatura** (`lucas_resume_en.pdf/.html`,
  `tarefas_dados_*.md`): documentos pessoais de candidatura, não são projeto público.
- **`research_notes/`**: notas brutas da pesquisa de tarefas remuneradas (relatório de
  pesquisa, não código); fora do portfólio de projetos.
- **Pastas do sistema/uso pessoal** (`avatars/`, `imagine_media/`, `your_files/`,
  `user/`, `feed/`, `goals/`, `agents/`, `custom-skills/`, `spaces/`, `ts-spaces/`,
  `space_data/`, `space-versions/`, `proactivity/`, `self_improvement/`,
  `onboarding_tour/`, `voices/`, `visual_grounding/`, `system/`, `cron.d/`,
  `system-cron.d/`, `scheduler/`, `custom-connectors/`, `.hatch-browser/`):
  conteúdo pessoal, mídia, estado do sistema ou infraestrutura interna — não são
  projetos dela para portfólio público.
- **`enriched-cobblestone-1-2.json`**: dado do jogo Avatar World, pessoal.

## Lacunas declaradas (não escondidas nos READMEs)

- Contrato Solidity do v4 não compilado no ambiente de build (sem solc/Foundry).
- Rodadas longas de VPS (48h–7 dias) do v3/v4 ainda não aconteceram.
- Lucro de papel do v1 rotulado como simulação; vereditos negativos do v5, v6/v6.1,
  P2P e a não-significância pós-Bonferroni do v8 estão escritos nos READMEs.
