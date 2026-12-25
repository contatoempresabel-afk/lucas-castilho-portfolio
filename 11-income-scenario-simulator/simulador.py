#!/usr/bin/env python3
"""Simulador defensivo de cenários — somente simulação, nenhuma ordem real.

Regras duras:
- sem rede, sem corretora, sem chave, sem assinatura, sem envio de ordem;
- dinheiro em Decimal (centavos), nunca float para valores monetários;
- ordem obrigatória: dívida cara -> reserva -> renda fixa -> risco pequeno;
- kill switch e limites de perda por operação/dia/total apenas simulados.
"""
from __future__ import annotations

import csv
import json
from dataclasses import asdict, dataclass
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

CENT = Decimal("0.01")
ZERO = Decimal("0")


def D(value: str | int) -> Decimal:
    return Decimal(str(value))


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def monthly_rate(annual: Decimal) -> Decimal:
    # Decimal ln/exp disponíveis no Python 3.11+
    return ((Decimal(1) + annual).ln() / Decimal(12)).exp() - Decimal(1)


@dataclass(frozen=True)
class Scenario:
    code: str
    name: str
    income: Decimal
    essential_expenses: Decimal
    other_expenses: Decimal
    debt_balance: Decimal
    debt_monthly_rate: Decimal
    reserve: Decimal
    investable_capital: Decimal
    losable_capital: Decimal
    monthly_saving_capacity: Decimal
    hours_week: Decimal
    programming: str
    goal_monthly: Decimal


SCENARIOS = [
    Scenario("A", "Endividado, sem reserva", D(3000), D(2400), D(400), D(8000), D("0.12"), D(0), D(0), D(0), D(200), D(5), "básico", D(1000)),
    Scenario("B", "Apertado, sem dívida cara", D(5000), D(3200), D(800), D(0), D(0), D(3000), D(0), D(0), D(1000), D(5), "básico", D(1000)),
    Scenario("C", "Base organizada, capital pequeno", D(8000), D(4000), D(1000), D(0), D(0), D(24000), D(10000), D(2000), D(3000), D(10), "intermediário", D(2000)),
    Scenario("D", "Capital médio", D(12000), D(5000), D(1000), D(0), D(0), D(30000), D(50000), D(10000), D(6000), D(10), "intermediário", D(3000)),
    Scenario("E", "Capital para renda relevante", D(20000), D(8000), D(2000), D(0), D(0), D(60000), D(600000), D(60000), D(10000), D(5), "básico", D(6000)),
    Scenario("F", "Sem capital, muito tempo/programação", D(6000), D(3500), D(500), D(0), D(0), D(10500), D(0), D(500), D(2000), D(20), "avançado", D(2000)),
]

# Premissas declaradas em 25/12/2026. Retornos de mercado são cenários, não promessa.
SELIC_ANNUAL = D("0.1375")
IPCA_ANNUAL = D("0.052")
FX_BRL_USD = D("5.65")


def selic_net_annual(months: int) -> Decimal:
    """Selic bruta menos IR regressivo aproximado; ignora custódia/spread."""
    if months <= 6:
        tax = D("0.225")
    elif months <= 12:
        tax = D("0.20")
    elif months <= 24:
        tax = D("0.175")
    else:
        tax = D("0.15")
    return SELIC_ANNUAL * (Decimal(1) - tax)


def debt_payoff(balance: Decimal, monthly_rate_: Decimal, payment: Decimal) -> dict:
    """Amortização simples. Se pagamento <= juros, nunca quita."""
    if balance <= 0:
        return {"months": 0, "interest_paid": "0.00", "total_paid": "0.00", "never": False}
    if payment <= balance * monthly_rate_:
        return {"months": None, "interest_paid": None, "total_paid": None, "never": True}
    bal = balance
    months = 0
    interest_total = ZERO
    paid_total = ZERO
    while bal > 0 and months < 1200:
        interest = bal * monthly_rate_
        principal = min(bal, payment - interest)
        bal -= principal
        interest_total += interest
        paid_total += interest + principal
        months += 1
    return {
        "months": months,
        "interest_paid": str(money(interest_total)),
        "total_paid": str(money(paid_total)),
        "never": False,
    }


def required_capital(monthly_goal: Decimal, net_annual_yield: Decimal) -> Decimal:
    if net_annual_yield <= 0:
        return Decimal("Infinity")
    return money(monthly_goal * Decimal(12) / net_annual_yield)


def simulate(s: Scenario, months: int = 180) -> dict:
    """Motor defensivo mensal.

    Alocação do aporte:
    1) se dívida >1%/mês, 100% para dívida;
    2) até reserva de 6 meses de despesas essenciais, 100% reserva (Selic);
    3) depois: 70% renda fixa Selic/CDI, 20% carteira de renda diversificada
       (cenário médio de 9% a.a. total, não só dividendo), 10% experimento
       automático limitado ao capital perdível (cenário médio 0% a.a.).
    Estresse separado aplica -25% instantâneo à carteira de renda e -100%
    ao experimento, sem tocar reserva/renda fixa.
    """
    debt = s.debt_balance
    reserve = s.reserve
    ready_for_risk = debt == 0 and reserve >= 6 * s.essential_expenses
    experiment_cap = s.losable_capital / 2  # metade do orçamento de perda; a outra metade cobre estresse da carteira de renda
    experiment = min(s.investable_capital * D("0.10"), experiment_cap) if ready_for_risk else ZERO
    income_portfolio = s.investable_capital * D("0.20") if ready_for_risk else ZERO
    fixed = s.investable_capital - income_portfolio - experiment
    reserve_target = 6 * s.essential_expenses
    surplus = s.income - s.essential_expenses - s.other_expenses
    contribution = min(s.monthly_saving_capacity, max(ZERO, surplus))

    r_reserve = monthly_rate(selic_net_annual(6))
    r_fixed = monthly_rate(selic_net_annual(36))
    r_income = monthly_rate(D("0.09"))  # cenário médio total, antes de imposto de venda
    r_experiment = monthly_rate(D("0"))

    snapshots = {}
    debt_free_month = 0 if debt == 0 else None
    reserve_full_month = 0 if reserve >= reserve_target else None
    insolvent_month = None
    stress_12m = ZERO

    for month in range(1, months + 1):
        # juros da dívida antes do pagamento
        if debt > 0:
            debt += debt * s.debt_monthly_rate
        reserve *= (Decimal(1) + r_reserve)
        fixed *= (Decimal(1) + r_fixed)
        income_portfolio *= (Decimal(1) + r_income)
        experiment *= (Decimal(1) + r_experiment)

        cash = contribution
        if debt > 0:
            pay = min(debt, cash)
            debt -= pay
            cash -= pay
            if debt == 0 and debt_free_month is None:
                debt_free_month = month
        if cash > 0 and reserve < reserve_target:
            add = min(reserve_target - reserve, cash)
            reserve += add
            cash -= add
            if reserve >= reserve_target and reserve_full_month is None:
                reserve_full_month = month
        if cash > 0:
            exp_room = max(ZERO, experiment_cap - experiment)
            exp_add = min(cash * D("0.10"), exp_room)
            rest = cash - exp_add
            # Orçamento de estresse: perda de 25% da carteira de renda + 100%
            # do experimento não deve passar do capital perdível declarado.
            stress_room = max(ZERO, (s.losable_capital - (experiment + exp_add)) * 4 - income_portfolio)
            income_add = min(rest * D("0.2222222222"), stress_room)
            fixed += rest - income_add
            income_portfolio += income_add
            experiment += exp_add

        if month == 12:
            stress_12m = income_portfolio * D("0.25") + experiment
        if debt > 0 and contribution <= debt * s.debt_monthly_rate and debt > s.income * 3:
            insolvent_month = month
            total = reserve + fixed + income_portfolio + experiment - debt
            snapshots[str(month)] = {
                "status": "insolvente_no_cenario_sem_renegociacao_ou_aumento_de_renda",
                "debt": str(money(debt)),
                "reserve": str(money(reserve)),
                "fixed_income": str(money(fixed)),
                "income_portfolio": str(money(income_portfolio)),
                "experiment": str(money(experiment)),
                "net_worth_simulated": str(money(total)),
            }
            for future in (1, 3, 6, 12, 60, 180):
                if future > month and str(future) not in snapshots:
                    snapshots[str(future)] = {"status": "nao_projetado_apos_insolvencia", "net_worth_simulated": None}
            break
        if month in (1, 3, 6, 12, 60, 180):
            total = reserve + fixed + income_portfolio + experiment - debt
            snapshots[str(month)] = {
                "debt": str(money(debt)),
                "reserve": str(money(reserve)),
                "fixed_income": str(money(fixed)),
                "income_portfolio": str(money(income_portfolio)),
                "experiment": str(money(experiment)),
                "net_worth_simulated": str(money(total)),
            }

    stress_loss = income_portfolio * D("0.25") + experiment
    return {
        "scenario": s.code,
        "name": s.name,
        "monthly_surplus_before_debt_payment": str(money(surplus)),
        "contribution_used": str(money(contribution)),
        "reserve_target_6m_essential": str(money(reserve_target)),
        "reserve_months_essential_now": str(money(s.reserve / s.essential_expenses)) if s.essential_expenses else None,
        "debt_free_month": debt_free_month,
        "insolvent_month": insolvent_month,
        "reserve_full_month": reserve_full_month,
        "snapshots": snapshots,
        "stress_loss_at_12m_income_portfolio_minus25pct_plus_experiment_zero": str(money(stress_12m)),
        "stress_loss_at_end_income_portfolio_minus25pct_plus_experiment_zero": str(money(stress_loss)),
        "goal_monthly": str(money(s.goal_monthly)),
        "capital_needed_goal_at_selic_net_long": str(required_capital(s.goal_monthly, selic_net_annual(36))),
        "capital_needed_goal_at_9pct_net_yield": str(required_capital(s.goal_monthly, D("0.09"))),
        "capital_needed_goal_at_12pct_net_yield": str(required_capital(s.goal_monthly, D("0.12"))),
    }


OPPORTUNITIES = [
    # nome, capital mínimo, retorno anual ruim/médio/bom (cenário), perda máxima, automação, manutenção h/mês, evidência, quem paga
    ("Quitar dívida cara", "R$ 1", "economia = juros da dívida", "sem perda de mercado; risco é ficar sem liquidez", "100% após débito programado", "0,2", "forte (matemática)", "você deixa de pagar juros ao credor"),
    ("Tesouro Selic / CDB liquidez diária", "R$ 30+", "-0% / 10,7-11,7% líq. / 11,7% líq. a.a. nas premissas", "perda real se inflação>líquido; CDB acima do FGC pode perder", "95%", "0,2", "forte", "Tesouro/banco paga juros"),
    ("LCI/LCA isenta dentro do FGC", "R$ 1.000+", "8% / 10-12% / 13% a.a. isento (depende da taxa)", "liquidez travada; acima de R$250 mil/conglomerado sem FGC", "90%", "0,5", "forte se taxa conferida", "banco paga juros"),
    ("FIIs diversificados", "R$ 100+", "-20% / 8-12% total / 18% a.a.; dividendo não garantido", "-30% ou mais; corte de dividendo; vacância/inadimplência", "85% com reinvestimento", "1", "média", "inquilinos/devedores pagam aluguel/juros"),
    ("Ações/ETF de dividendos BR", "R$ 100+", "-30% / 7-11% total / 20% a.a.", "-40% ou mais; corte de dividendo", "85%", "1", "média", "lucro das empresas"),
    ("ETF amplo BR/exterior", "R$ 100+", "-35% / 8-11% total / 22% a.a. em BRL", "-50% em crise/câmbio", "90% com aporte programado", "0,5", "forte para longo prazo, fraca para renda mensal", "lucro/valorização das empresas"),
    ("Venda coberta de opções", "R$ 5.000+", "-25% / 8-14% / 18% a.a. com teto de alta", "queda do ativo menos prêmio; exercício; liquidez", "60%", "4-8", "fraca/média", "comprador da opção paga prêmio"),
    ("Robô futuros/opções B3", "R$ 2.000+ (margem maior)", "-100% / -20 a 10% / 40% a.a.", "perda pode passar do capital em futuros; falha de robô", "80% se bem feito", "8-20", "fraca sem backtest fora da amostra", "outros traders"),
    ("Cripto compra periódica (DCA)", "R$ 50+", "-70% / 0-15% / 80% a.a.", "-80% ou mais; custódia/corretora", "95%", "0,5", "fraca para renda; é exposição, não renda", "comprador futuro; sem fluxo de caixa"),
    ("Grid trading cripto", "R$ 1.000+", "-60% / -10 a 10% / 30% a.a.", "tendência forte acumula ativo caindo; taxas/slippage", "85%", "4", "fraca", "oscilação e outros traders"),
    ("Arbitragem BRL entre corretoras", "R$ 10.000+", "medido: líquido ~0 ou negativo sem livro stale", "estoque preso, saque bloqueado, spread some", "80%", "8", "forte contra, nos testes Vortex", "distorção entre livros"),
    ("Funding/cash-and-carry 1x", "R$ 50.000 cenário", "-2% / 1,7% / 3,5% a.a. sobre capital total", "contraparte, funding negativo, margem/liquidação se alavancar", "80%", "2", "média; perde da Selic no regime medido", "traders alavancados pagam funding"),
    ("Staking nativo", "R$ 500+", "-60% / 2-6% em token / 10% em token", "preço do token, slashing, lock, validador/corretora", "90%", "1", "média para taxa, fraca para retorno em BRL", "emissão/taxas da rede"),
    ("Empréstimo cripto / yield de corretora", "R$ 500+", "-100% / 3-8% / 12% a.a.", "quebra/bloqueio da plataforma; sem FGC", "95%", "0,5", "fraca", "tomadores/plataforma; risco de crédito oculto"),
    ("LP stablecoin", "US$ 5-10 mil+", "-50% / 1,4-3,5% / 4,9% a.a. em USD", "depeg, smart contract, incentivo some", "85%", "2", "média; perde da Selic", "traders pagam taxas; emissões subsidiam"),
    ("Portfólio Apify Actors PPE", "R$ 0 + tempo", "R$0-80 / R$80-800 / R$800-3.000 mês (cenário)", "tempo perdido; fonte quebra; mediana baixa", "85%", "4-12", "média", "usuários pagantes da loja"),
    ("Micro-ferramenta web orgânica", "R$ 40-170", "R$0-100 / R$100-1.000 / R$1.000-4.000 mês", "nunca ranquear; IA corta clique", "95% após ranquear", "2-8", "fraca/média", "anunciantes/assinantes via busca"),
    ("API RapidAPI + Workers", "R$ 0-170", "R$0-50 / R$50-500 / R$500-2.000 mês", "zero demanda; taxa 25%; suporte", "90%", "2-6", "fraca", "desenvolvedores assinantes"),
    ("Cashback de gastos já existentes", "R$ 0", "0,5-2% do gasto que já existiria", "gastar mais para ganhar cashback; anuidade", "100%", "0,2", "forte como desconto, não renda", "banco/lojista devolve parte da margem"),
    ("Milhas/pontos de gastos já existentes", "R$ 0", "valor variável; breakage e desvalorização", "expirar, regra mudar, venda violar regulamento", "70%", "1-3", "média como desconto em viagem", "programa/banco subsidia fidelidade"),
    ("GPU já ociosa / banda", "R$ 0 se já tiver", "GPU -R$50-150 a R$300-600/mês; banda R$0-90/mês", "energia, desgaste, IP de terceiros, saque mínimo", "80-95%", "1-4", "média/fraca", "locatários de GPU/proxy"),
    ("P2P lending/crowdfunding regulado", "R$ 1.000+", "-30% / 8-14% / 20% a.a. antes de inadimplência", "inadimplência, iliquidez, plataforma", "70%", "2", "fraca/média", "tomadores/empresas pagam juros"),
    ("Mercados de previsão", "não executar no Brasil", "excluído", "ilegalidade/bloqueio para residente no enquadramento citado", "—", "—", "forte contra no Brasil", "outros apostadores"),
    ("Bug bounty com scanner", "R$ 0 + tempo", "R$0 vs episódico", "duplicata=0; autonomia plena proibida; tempo", "30%", "20+", "média como trabalho, fraca como máquina", "empresa paga por falha válida"),
]


def main() -> None:
    out = Path(__file__).resolve().parent
    results = [simulate(s) for s in SCENARIOS]
    payload = {
        "date": "2026-12-25",
        "assumptions": {
            "selic_annual": str(SELIC_ANNUAL),
            "ipca_annual_scenario": str(IPCA_ANNUAL),
            "fx_brl_usd": str(FX_BRL_USD),
            "selic_net_annual_up_to_6m": str(selic_net_annual(6)),
            "selic_net_annual_over_24m": str(selic_net_annual(36)),
            "note": "Cenários hipotéticos; retorno de mercado não é promessa. Sem ordens reais.",
        },
        "scenarios_input": [
            {k: (str(v) if isinstance(v, Decimal) else v) for k, v in asdict(s).items()} for s in SCENARIOS
        ],
        "scenarios_result": results,
        "debt_examples": {
            "A_payment_200": debt_payoff(D(8000), D("0.12"), D(200)),
            "A_payment_1000": debt_payoff(D(8000), D("0.12"), D(1000)),
            "A_payment_2000": debt_payoff(D(8000), D("0.12"), D(2000)),
        },
        "capital_for_6000_month": {
            "selic_net_long": str(required_capital(D(6000), selic_net_annual(36))),
            "yield_9pct": str(required_capital(D(6000), D("0.09"))),
            "yield_12pct": str(required_capital(D(6000), D("0.12"))),
            "yield_135pct_fii_dividend_only": str(required_capital(D(6000), D("0.135"))),
        },
    }
    (out / "resultados.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    with (out / "oportunidades.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["oportunidade", "capital_minimo", "retorno_cenario", "perda_maxima_risco", "automacao", "manutencao_h_mes", "evidencia", "quem_paga"])
        writer.writerows(OPPORTUNITIES)
    print(json.dumps(payload, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
