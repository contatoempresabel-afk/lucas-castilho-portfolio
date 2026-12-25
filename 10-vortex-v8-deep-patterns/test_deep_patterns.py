import os, sys, unittest
import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import deep_patterns as dp

H = 3600000
T0 = 1609459200000  # 2021-01-01T00:00Z


def make_ts(n):
    return np.array([T0 + i * H for i in range(n)], dtype=np.int64)


class TestPnL(unittest.TestCase):
    def test_reconciliacao_bruto_custos_liquido(self):
        ts = make_ts(48)
        close = 100 * np.cumprod(1 + np.random.default_rng(1).normal(0, 0.01, 48))
        r = dp.ret_bps(close)
        pos = (np.arange(48) % 5 < 2).astype(float)
        res = dp.evaluate(pos, r, ts, "2021-01-01", "2021-01-02")
        self.assertEqual(res["gross_bps"] - res["cost_bps"], res["net_bps"])
        self.assertEqual(sum(res["daily"].values()), res["net_bps"])

    def test_custo_por_mudanca(self):
        ts = make_ts(4)
        r = np.zeros(4, dtype=np.int64)
        pos = np.array([1.0, 1.0, 0.0, 1.0])
        res = dp.evaluate(pos, r, ts, "2021-01-01", "2021-01-01")
        self.assertEqual(res["cost_bps"], 45)  # entra, sai, entra
        self.assertEqual(res["net_bps"], -45)


class TestAntiLookahead(unittest.TestCase):
    def test_sinal_nao_usa_futuro(self):
        # gatilho em t so pode gerar posicao de t em diante (decisao em t captura
        # retorno t->t+1); posicao antes do gatilho deve ser zero
        trig = np.zeros(10, dtype=bool); trig[5] = True
        pos = dp.hold_positions(trig, 3)
        self.assertTrue((pos[:5] == 0).all())
        self.assertEqual(pos[5:8].tolist(), [1.0, 1.0, 1.0])
        self.assertEqual(pos[8], 0.0)

    def test_retorno_capturado_eh_seguinte(self):
        close = np.array([100.0, 110.0, 99.0])
        r = dp.ret_bps(close)
        self.assertEqual(r[0], 1000)   # +10% de t0->t1
        self.assertEqual(r[1], -1000)  # -10% de t1->t2

    def test_ml_embargo(self):
        # treino do fold termina >=8 dias antes do teste (purge 24h + embargo 7d)
        import inspect
        src = inspect.getsource(dp.ml_positions)
        self.assertIn("timedelta(days=8)", src)
        self.assertIn("dates <= embargo_end", src)


class TestPermutacao(unittest.TestCase):
    def test_posicao_constante_p_alto(self):
        ts = make_ts(24 * 200)
        r = np.random.default_rng(2).normal(0, 50, len(ts)).astype(np.int64)
        pos = np.ones(len(ts))
        # deslocar posicao constante nao muda nada -> p ~ 1
        p, obs = dp.permutation_pvalue(pos, r, ts, "2021-01-01", "2021-12-31", reps=50)
        self.assertGreater(p, 0.9)

    def test_sinal_perfeito_p_baixo(self):
        ts = make_ts(24 * 200)
        rng = np.random.default_rng(3)
        r = rng.normal(0, 50, len(ts)).astype(np.int64)
        pos = (r > 0).astype(float)  # oraculo: so entra quando o retorno seguinte e positivo
        p, obs = dp.permutation_pvalue(pos, r, ts, "2021-01-01", "2021-12-31", reps=100)
        self.assertLess(p, 0.05)


class TestPeriodos(unittest.TestCase):
    def test_cofre_nao_sobrepoe_descoberta_wf(self):
        self.assertLess(dp.PERIODS["descoberta"][1], dp.PERIODS["wf2023"][0])
        self.assertLess(dp.PERIODS["wf2024"][1], dp.PERIODS["cofre"][0])


if __name__ == "__main__":
    unittest.main()
