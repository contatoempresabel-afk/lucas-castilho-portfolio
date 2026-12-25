# PROJECT VORTEX v7.0 — LABORATÓRIO DE PADRÕES
## HIPÓTESES DECLARADAS ANTES DE OLHAR OS DADOS

**Registrado em:** 2026-12-25T12:20Z (antes de qualquer download de dados desta versão)
**Modo:** somente leitura, zero dinheiro real, zero chave privada, sem código de ordem/assinatura/saque.
**Ativos:** BTC/USDT, ETH/USDT, SOL/USDT, candles diários spot de fonte pública sem chave.
**Cofre:** descoberta = candles com data ≤ 2022-12-31; validação (cofre) = 2023-01-01 em diante.
O cofre é aberto UMA vez, depois das regras congeladas neste arquivo. Nenhum parâmetro
será ajustado depois de ver o cofre; se isso acontecer, a hipótese está invalidada e
isso será declarado no relatório.

## Convenções fixas (valem para todas as hipóteses)

- **Sinal sem lookahead:** a posição do dia t+1 é decidida só com dados até o fechamento
  do dia t. O retorno capturado é close[t] → close[t+1].
- **Posição:** long/flat, sem alavancagem, sem short (operável em spot).
- **Unidade:** bps inteiros (1 bp = 0,01%). Retorno diário em bps =
  round((close[t+1]/close[t] − 1) × 10.000), calculado com Decimal a partir dos preços
  em string. PnL aditivo sobre notional fixo (sem juros compostos) — convenção declarada;
  bruto − custos = líquido fecha exatamente em inteiros.
- **Custos:** 15 bps por mudança de posição (10 bps taxa spot + 5 bps slippage
  conservador declarado), cobrados na entrada e na saída. Imposto não incluído (declarado).
- **Benchmarks:** buy & hold do mesmo ativo/período e "sempre fora" (0 bps).
- **Veredito por hipótese:** baseado no parâmetro CENTRAL declarado abaixo e no platô da
  vizinhança — nunca no melhor parâmetro do cofre. O melhor da descoberta é reportado
  junto com o número total de tentativas.
- **Tentativas:** todas as variantes da grade × ativos contam como tentativas e serão
  contadas e reportadas.

---

## H1 — Momentum (tendência persiste)
**Mecanismo:** quem paga é quem vende cedo demais / entra atrasado; fluxos de adoção e
liquidações forçadas fazem tendências de semanas persistirem mais que o acaso.
**Regra:** long no dia t+1 se o retorno acumulado dos últimos N dias (close[t]/close[t−N] − 1) > 0; senão flat.
**Parâmetro central:** N = 30. **Grade (vizinhança):** N ∈ {7, 14, 30, 60}.

## H2 — Reversão após queda forte (pânico exagerado)
**Mecanismo:** quem paga é quem vende em pânico/liquidação forçada num dia de queda
extrema; o preço tende a recuperar parte do exagero nos dias seguintes.
**Regra:** se o retorno do dia t < −X%, fica long pelos próximos H dias (t+1 … t+H);
novo gatilho durante a posição reinicia a contagem de H.
**Parâmetro central:** X = 5%, H = 3. **Grade:** X ∈ {3, 5, 7, 10}%, H ∈ {1, 3, 5}.

## H3 — Sazonalidade por dia da semana
**Mecanismo (fraco, declarado):** fluxos institucionais concentrados em dias úteis
poderiam criar drift desigual entre dias; a literatura é cética — esta hipótese entra
quase como controle de padrão provavelmente falso.
**Regra:** long apenas no dia da semana w (posição decidida no fechamento do dia
anterior), flat nos demais.
**Parâmetro central:** nenhum — os 7 dias são reportados; qualquer "melhor dia" é
best-of-7 e será tratado como tal. **Grade:** w ∈ {seg, ter, qua, qui, sex, sáb, dom}.

## H4 — Regime de volatilidade baixa (drift em calmaria)
**Mecanismo:** quem paga é quem exige prêmio de risco em estresse; em volatilidade
realizada baixa, o drift positivo histórico do ativo aparece com menos ruído, e sair
em vol alta evita os piores drawdowns (volatilidade agrupa — clustering).
**Regra:** long no dia t+1 se a volatilidade realizada de V dias (desvio-padrão dos
retornos diários) estiver abaixo da mediana da mesma volatilidade nos últimos L dias.
**Parâmetro central:** V = 14, L = 180. **Grade:** V ∈ {7, 14, 30}, L ∈ {90, 180, 365}.

## H5 — Funding extremo negativo (shorts lotados pagam)
**Mecanismo:** quem paga são os shorts alavancados: funding muito negativo significa
que shorts pagam longs no perpétuo, sinal de posicionamento lotado que tende a
desfazer (short squeeze / normalização).
**Regra:** se o funding médio das últimas 24h (3 ciclos de 8h) < limiar F, fica long
spot pelos próximos H dias.
**Parâmetro central:** F = −0,01% por 8h, H = 3. **Grade:** F ∈ {0, −0,005, −0,01, −0,03}%,
H ∈ {1, 3, 7}. Ativos: os que tiverem histórico público de funding cobrindo descoberta
e cofre; se a fonte falhar, a hipótese é declarada não testada — sem substituir por
proxy inventado.

## H6 — Rompimento de máxima (breakout)
**Mecanismo:** quem paga é quem estava short/vendido contra a máxima anterior e é
forçado a recomprar, mais o fluxo de quem só compra "confirmação" de máxima histórica
de curto prazo.
**Regra:** se close[t] > máxima dos closes dos N dias anteriores (sem incluir t),
fica long pelos próximos H dias; novo rompimento reinicia a contagem.
**Parâmetro central:** N = 30, H = 10. **Grade:** N ∈ {20, 30, 55}, H ∈ {5, 10, 20}.

---

## Experimento de controle (calibração de falso positivo)
Série sintética de ruído puro (retorno esperado zero, seed fixa), 20.000 regras
aleatórias testadas num período de "descoberta" sintético e reaplicadas sem ajuste num
período sintético seguinte. Objetivo: medir quantos "padrões lucrativos" o acaso
fabrica sozinho, para calibrar a leitura dos resultados reais.

## Critério de sobrevivência (declarado antes)
Uma hipótese **sobrevive** se, no cofre, o parâmetro central tiver líquido > 0 após
custos, a maioria da vizinhança também for positiva (platô) e o resultado não depender
de um único ano. Sobreviver aqui NÃO é promessa de lucro futuro: o próximo passo seria
shadow ao vivo, sem dinheiro real.
