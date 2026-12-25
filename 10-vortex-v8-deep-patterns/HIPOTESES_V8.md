# PROJECT VORTEX v8.0 — PADRÕES PROFUNDOS
## HIPÓTESES DECLARADAS ANTES DE RODAR O COFRE

**Registrado em:** 2026-12-25T12:28Z, antes do download dos dados horários/derivativos
desta versão (apenas sondagem HEAD de existência das fontes foi feita: klines 1h spot,
premiumIndexKlines 1h, mark/index 1h, metrics diário e fundingRate mensal responderam
HTTP 200 no Binance Vision; aggTrades mensal existe mas tem ~567 MB/mês só para BTC —
**não será usado**, declarado; o fluxo agressor virá da coluna taker-buy dos klines).
**Modo:** somente leitura, zero dinheiro real, zero chave privada, sem código de
ordem/assinatura/saque. Baseline: H1 momentum diário 30d do v7.0.
**Ativos:** BTC/USDT, ETH/USDT, SOL/USDT.

## Desenho de validação (congelado aqui)

- **Descoberta:** ≤ 2022-12-31. (O diário até 2022 já foi visto no v7; o horário,
  premium/basis, funding intradiário e posicionamento são dados novos nesta versão.)
- **Walk-forward:** folds expansivos com teste em 2023 e em 2024. Para o ML,
  treino termina 7 dias antes do teste (purge do horizonte de rótulo de 24h +
  embargo de 7 dias); padronização de features só com estatísticas do treino.
- **Cofre final:** 2025-01-01 a 2026-11-30, aberto UMA vez, sem ajuste posterior.
  Qualquer ajuste depois de ver o cofre invalida a hipótese e será declarado.
- **Tentativas:** toda variante de grade × ativo conta. O total será reportado e
  usado na correção de Sharpe (deflated/expected-max sob nulo).
- **Permutação:** para cada regra central, deslocamento circular aleatório da série
  de posições no cofre (≥30 dias, 500 repetições, seed fixa) gera a distribuição
  nula do líquido; reporta-se o p-valor.
- **Sinal sem lookahead:** posição da hora t+1 decidida só com dados até o fechamento
  da hora t; retorno capturado close[t] → close[t+1]. Features do ML idem.
- **Posição:** long/flat em spot, sem alavancagem, sem short (funding não é pago nem
  recebido; premium/funding entram só como sinal). PnL aditivo em **bps inteiros**
  sobre notional fixo; bruto − custos = líquido fecha em inteiros.
- **Custos:** 15 bps por mudança de posição (10 taxa + 5 slippage declarado) e
  sensibilidade a 30 bps. Intradiário gira mais: turnover e líquido/trade serão
  reportados para mostrar a fricção. Imposto não incluído (declarado).
- **Carteira de sinais:** média das posições das regras centrais das famílias A–G
  (por ativo), incluindo **apenas famílias com líquido walk-forward (2023+2024)
  positivo** — regra de composição declarada aqui, decidida antes do cofre.
  Comparada ao baseline H1 do v7 no mesmo cofre.
- **Kill criteria (para um eventual shadow):** encerrar se, em 90 dias ao vivo sem
  dinheiro, o líquido ficar abaixo de −15% aditivo ou o drawdown superar 1,5× o
  drawdown do cofre; reavaliar se o líquido/trade ficar abaixo do custo por 60 trades.

## Famílias de sinal (mecanismo + regra central + grade)

### A — Fluxo agressor (microestrutura via taker-buy)
**Mecanismo:** quem paga é o fluxo desinformado/urgente; desequilíbrio persistente de
compras agressoras (taker-buy ≫ taker-sell) indica absorção de oferta e pode
continuar por horas — ou reverter se for exaustão. As duas direções entram na grade
e contam como tentativas.
**Regra:** I = (2·takerBuyBase − volume)/volume por hora, suavizado por SMA de S
horas; long pelas próximas H horas se I_sma > limiar (continuação) ou I_sma <
−limiar (reversão). **Central:** S=4, limiar=0,05, H=4, continuação.
**Grade:** S∈{1,4,12}, limiar∈{0; 0,05; 0,10}, H∈{1,4,12}, direção∈{cont, rev}.

### B — Basis/premium extremo (perpétuo descontado = shorts lotados)
**Mecanismo:** quem paga são os shorts alavancados do perpétuo; premium
(mark−index)/index muito negativo = perpétuo barato vs spot, posicionamento
lotado que tende a normalizar comprando.
**Regra:** long por H horas se premium horário < −X bps. **Central:** X=5, H=24.
**Grade:** X∈{2,5,10} bps, H∈{4,24,72}.

### C — Lead-lag BTC → ETH/SOL
**Mecanismo:** quem paga é quem reage tarde nas altcoins; choques de fluxo entram
primeiro no BTC (mais líquido) e vazam para ETH/SOL com atraso de horas.
**Regra (só ETH/SOL):** long por H horas se retorno do BTC nas últimas L horas >
limiar. **Central:** L=4, limiar=0, H=4. **Grade:** L∈{1,4,12}, H∈{1,4,12},
limiar∈{0, 50 bps}.

### D — Cascata de liquidação (queda rápida + volume anormal → reversão)
**Mecanismo:** quem paga é a liquidação forçada; queda horária extrema com volume
anormal é venda mecânica, não informação, e tende a devolver parte nas horas
seguintes.
**Regra:** long por H horas se retorno horário < −k·σ24h e volume > m·mediana24h.
**Central:** k=3, m=2, H=24. **Grade:** k∈{2,5; 3; 4}, m∈{1,5; 2; 3}, H∈{4,24,72}.

### E — Multi-timeframe (tendência diária filtra entrada horária)
**Mecanismo:** quem paga é quem vende o pullback contra a tendência maior; em
tendência diária de alta (momentum 30d > 0), correções horárias são compradas.
**Regra:** se momentum diário 30d > 0 e retorno de 24h < −x%, long por H horas.
**Central:** x=2%, H=72. **Grade:** x∈{1,2,3}%, H∈{24,72,168}.

### F — ML ridge walk-forward (combinação linear de features)
**Mecanismo:** nenhum isolado — testa se a combinação de fluxo, basis, funding,
volatilidade e momentum em vários horizontes carrega sinal linear fora da amostra,
ou se é só overfitting com mais colunas. Ridge fechado (numpy), λ=10 fixo declarado
(sem busca de hiperparâmetro), decisão 1×/dia (00 UTC), posição long/flat por 24h se
retorno previsto > 15 bps (custo de ida e volta aproximado). Features (só até t):
retornos 1/4/24/168h, fluxo SMA4/24, premium e SMA24 do premium, último funding,
vol realizada 24h/168h, z de volume 24h, retorno BTC 4h, e — se os metrics
responderem — variação de OI 24h e long/short ratio. Purge 24h + embargo 7 dias.

### G — Posicionamento (open interest / long-short ratio dos metrics)
**Mecanismo:** quem paga é a multidão alavancada; long/short ratio global em
extremo baixo (multidão short) precede normalização compradora.
**Regra:** long por H horas se L/S ratio < percentil P da janela móvel de 90 dias.
**Central:** P=10, H=72. **Grade:** P∈{5,10,20}, H∈{24,72,168}.
Se os arquivos diários de metrics não cobrirem descoberta+walk-forward+cofre, a
família é declarada não testada/parcial — sem proxy inventado.

### H — Overlay de vol targeting sobre o baseline H1 (sizing, não sinal novo)
Posição do H1 (momentum diário 30d) escalada por min(1, vol_alvo/vol_realizada30d),
vol_alvo = 40% a.a. Comparar líquido, drawdown e Sharpe vs H1 puro no walk-forward
e no cofre. Não conta como família de sinal da carteira.

## Critério de sobrevivência (declarado antes)
Uma família **sobrevive** se a regra central tiver líquido > 0 no cofre após custos,
p-valor de permutação < 0,05, maioria da vizinhança positiva no cofre (platô) e
líquido walk-forward não desastroso (> −20% aditivo somando 2023+2024). Sobreviver
não é promessa de lucro: próximo passo seria shadow ao vivo sem dinheiro, com os
kill criteria acima.
