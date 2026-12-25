"""Testes do ATLAS RAIL CORE (somente biblioteca padrão).

Executar a partir da raiz do projeto:
    python3 -m unittest discover -s tests -v
"""

import itertools
import json
import multiprocessing
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from atlas_rail import (  # noqa: E402
    AtlasRailCore,
    diff_states,
    exact_optimize,
    greedy_optimize,
    intervals_overlap,
    run_scenario_t001,
)
from atlas_rail.core import candidate_blocks, normalize_wagons  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def make_core(wagons=((4, 4),), stations=("A", "B", "C", "D", "E", "F"),
              fares=(1000, 1500, 2000, 1200, 1800), db=":memory:"):
    core = AtlasRailCore(db)
    core.create_train("TR1", "Train 1")
    core.create_trip("T1", list(stations), list(fares),
                     [list(w) for w in wagons], train_id="TR1")
    return core


class IntervalAndAllocationTests(unittest.TestCase):
    def test_interval_overlap_semi_open(self):
        self.assertFalse(intervals_overlap(0, 2, 2, 5))   # A-C vs C-F
        self.assertTrue(intervals_overlap(1, 4, 0, 2))    # B-E vs A-C
        self.assertTrue(intervals_overlap(0, 5, 2, 3))
        self.assertFalse(intervals_overlap(3, 5, 0, 3))

    def test_adjacent_segments_reuse_same_seats(self):
        core = make_core()
        r1 = core.reserve("c1", 0, "H1", "T1", "A", "C", 4)
        r2 = core.reserve("c2", 0, "H2", "T1", "C", "F", 4)
        self.assertEqual(r1["seats"], [1, 2, 3, 4])
        self.assertEqual(r2["seats"], [1, 2, 3, 4])  # mesmo assento, sem conflito
        r3 = core.reserve("c3", 0, "H3", "T1", "B", "D", 1)
        self.assertEqual(r3["seats"], [5])  # B-D sobrepõe os dois: fileira 2

    def test_group_contiguous_same_row_never_split(self):
        core = make_core(wagons=((3, 3),))
        core.reserve("c1", 0, "H1", "T1", "A", "F", 2)   # assentos 1,2
        core.reserve("c2", 0, "H2", "T1", "A", "F", 2)   # assentos 4,5
        # Restam 3 e 6, não contíguos na mesma fileira: grupo de 2 espera.
        r = core.reserve("c3", 0, "H3", "T1", "A", "F", 2)
        self.assertEqual(r["outcome"], "WAITING")
        self.assertEqual(r["seats"], [])

    def test_first_fit_order_wagon_row_seat(self):
        core = make_core(wagons=((2, 2), (4,)))
        r1 = core.reserve("c1", 0, "H1", "T1", "A", "F", 2)
        self.assertEqual((r1["wagon"], r1["row"], r1["seats"]), (1, 1, [1, 2]))
        r2 = core.reserve("c2", 0, "H2", "T1", "A", "F", 3)
        # Não cabe nas fileiras do vagão 1: vai ao vagão 2, assentos 1-3
        # (numeração reinicia por vagão).
        self.assertEqual((r2["wagon"], r2["row"], r2["seats"]), (2, 1, [1, 2, 3]))

    def test_multiple_trips_do_not_interfere(self):
        core = make_core()
        core.create_trip("T2", ["A", "B", "C"], [100, 100], [[2]],
                         train_id="TR1", departure="2027-01-01T08:00")
        core.reserve("c1", 0, "H1", "T1", "A", "F", 4)
        r = core.reserve("c2", 0, "H2", "T2", "A", "C", 2)
        self.assertEqual(r["outcome"], "HELD")
        self.assertEqual(r["seats"], [1, 2])


class TemporalAndWaitlistTests(unittest.TestCase):
    def test_hold_expires_exactly_at_plus_five(self):
        core = make_core()
        core.reserve("c1", 10, "H1", "T1", "A", "F", 1)  # expira em 15
        ok = core.reserve("c2", 14, "H2", "T1", "A", "F", 1)
        self.assertEqual(ok["outcome"], "HELD")
        result = core.confirm("c3", 15, "H1")  # já expirada no minuto 15
        self.assertEqual(result["status"], "REJECTED")
        self.assertEqual(result["expirations"], ["H1"])
        self.assertEqual(core.get_reservation("H1")["status"], "EXPIRED")
        self.assertEqual(core.financial_summary()["charges_cents"], 0)

    def test_simultaneous_expirations_all_released_before_promotion(self):
        core = make_core(wagons=((2, 2),))
        core.reserve("c1", 0, "H1", "T1", "A", "F", 2)   # fileira 1
        core.reserve("c2", 0, "H2", "T1", "A", "F", 2)   # fileira 2
        core.reserve("c3", 1, "W1", "T1", "A", "F", 2)   # espera
        result = core.advance("c4", 5)
        self.assertEqual(sorted(result["expirations"]), ["H1", "H2"])
        self.assertEqual([p["reservation_id"] for p in result["promotions"]],
                         ["W1"])
        promoted = core.get_reservation("W1")
        self.assertEqual(promoted["status"], "HELD")
        self.assertEqual(promoted["seats"], [1, 2])  # first-fit após liberar tudo
        self.assertEqual(promoted["expires_at_minute"], 10)  # 5 min da promoção

    def test_waitlist_earlier_nonfitting_does_not_block_later(self):
        core = make_core(wagons=((4,),))
        core.reserve("c1", 0, "H1", "T1", "A", "D", 3)       # 1,2,3
        big = core.reserve("c2", 0, "W1", "T1", "A", "D", 2)  # só resta o 4
        self.assertEqual(big["outcome"], "WAITING")
        small = core.reserve("c3", 0, "H2", "T1", "A", "D", 1)
        self.assertEqual(small["outcome"], "HELD")  # fura a fila legitimamente
        self.assertEqual(small["seats"], [4])
        core.confirm("c4", 1, "H1")
        result = core.cancel("c5", 2, "H1")
        self.assertEqual([p["reservation_id"] for p in result["promotions"]],
                         ["W1"])
        self.assertEqual(core.get_reservation("W1")["seats"], [1, 2])

    def test_promotion_scans_in_arrival_order_and_skips(self):
        core = make_core(wagons=((4,),))
        core.reserve("c1", 0, "H1", "T1", "A", "F", 4)
        core.reserve("c2", 0, "W1", "T1", "A", "F", 3)
        core.reserve("c3", 0, "W2", "T1", "A", "F", 2)
        core.reserve("c4", 0, "W3", "T1", "A", "F", 2)
        result = core.cancel("c5", 1, "H1")
        # W1 (3) promove primeiro; sobra 1 assento, W2/W3 continuam esperando.
        self.assertEqual([p["reservation_id"] for p in result["promotions"]],
                         ["W1"])
        self.assertEqual(core.snapshot()["waitlist"], ["W2", "W3"])

    def test_clock_regression_rejected_and_same_minute_order(self):
        core = make_core()
        core.reserve("c1", 5, "H1", "T1", "A", "F", 4)
        rejected = core.reserve("c2", 4, "H2", "T1", "A", "F", 1)
        self.assertEqual(rejected["reason"], "CLOCK_REGRESSION")
        self.assertEqual(core.clock_minute, 5)
        self.assertIsNone(core.get_reservation("H2"))
        same = core.reserve("c3", 5, "H3", "T1", "A", "F", 4)
        self.assertEqual(same["seats"], [5, 6, 7, 8])


class ValidationAndFinanceTests(unittest.TestCase):
    def test_group_larger_than_largest_row_rejected_not_waiting(self):
        core = make_core(wagons=((4, 2),))
        result = core.reserve("c1", 0, "H1", "T1", "A", "F", 5)
        self.assertEqual(result["status"], "REJECTED")
        self.assertEqual(result["reason"], "GROUP_LARGER_THAN_LARGEST_ROW")
        self.assertIsNone(core.get_reservation("H1"))
        self.assertEqual(core.snapshot()["waitlist"], [])

    def test_invalid_requests_rejected(self):
        core = make_core()
        cases = [
            (core.reserve("c1", 0, "H1", "T1", "F", "A", 1), "INVALID_ROUTE"),
            (core.reserve("c2", 0, "H2", "T1", "A", "Z", 1), "UNKNOWN_STATION"),
            (core.reserve("c3", 0, "H3", "NOPE", "A", "F", 1), "UNKNOWN_TRIP"),
            (core.reserve("c4", 0, "H4", "T1", "A", "F", 0),
             "INVALID_PASSENGER_COUNT"),
            (core.confirm("c5", 0, "GHOST"), "UNKNOWN_RESERVATION"),
        ]
        for result, reason in cases:
            self.assertEqual(result["status"], "REJECTED")
            self.assertEqual(result["reason"], reason)

    def test_pricing_sum_of_segments_integer_cents(self):
        core = make_core()
        result = core.reserve("c1", 0, "H1", "T1", "B", "E", 3)
        self.assertEqual(result["price_per_passenger_cents"], 1500 + 2000 + 1200)
        self.assertEqual(result["total_price_cents"], 4700 * 3)
        # HELD não gera receita.
        self.assertEqual(core.financial_summary()["net_revenue_cents"], 0)
        self.assertEqual(core.financial_summary()["held_value_cents"], 14100)

    def test_refund_floor_and_fee_reconciliation(self):
        core = make_core(stations=("A", "B"), fares=(999,), wagons=((2,),))
        core.reserve("c1", 0, "H1", "T1", "A", "B", 1)
        core.confirm("c2", 1, "H1")
        result = core.cancel("c3", 2, "H1")
        self.assertEqual(result["refund_cents"], 799)  # floor(999*80/100)
        fin = core.financial_summary()
        self.assertEqual(fin["charges_cents"], 999)
        self.assertEqual(fin["refunds_cents"], 799)
        self.assertEqual(fin["cancellation_fees_cents"], 200)
        self.assertEqual(fin["net_revenue_cents"], 200)
        self.assertTrue(fin["reconciles"])

    def test_cancel_waiting_and_held_move_no_money(self):
        core = make_core(wagons=((1,),))
        core.reserve("c1", 0, "H1", "T1", "A", "F", 1)
        core.reserve("c2", 0, "W1", "T1", "A", "F", 1)
        core.cancel("c3", 1, "W1")
        core.cancel("c4", 1, "H1")
        fin = core.financial_summary()
        self.assertEqual((fin["charges_cents"], fin["refunds_cents"]), (0, 0))
        self.assertEqual(core.get_reservation("W1")["status"], "CANCELLED")

    def test_double_confirm_and_cancel_new_commands_no_double_money(self):
        core = make_core()
        core.reserve("c1", 0, "H1", "T1", "A", "F", 1)
        core.confirm("c2", 1, "H1")
        again = core.confirm("c3", 2, "H1")
        self.assertEqual(again["status"], "REJECTED")
        core.cancel("c4", 3, "H1")
        again = core.cancel("c5", 4, "H1")
        self.assertEqual(again["status"], "REJECTED")
        payments = core.snapshot()["payments"]
        self.assertEqual([p["kind"] for p in payments], ["CHARGE", "REFUND"])


class IdempotencyTests(unittest.TestCase):
    def test_exact_resend_returns_original_without_effect(self):
        core = make_core()
        core.reserve("c1", 0, "H1", "T1", "A", "F", 2)
        command = {"command_id": "c2", "minute": 1, "type": "CONFIRM",
                   "reservation_id": "H1"}
        original = core.process_command(dict(command))
        core.advance("c3", 30)  # relógio avança muito além do comando
        for _ in range(10):
            resent = core.process_command(dict(command))
            self.assertEqual(resent, original)  # idêntico, sem novo efeito
        self.assertEqual(core.financial_summary()["charges_cents"],
                         original["charge_cents"])
        self.assertEqual(len(core.snapshot()["payments"]), 1)

    def test_command_id_reuse_different_content_conflict(self):
        core = make_core()
        core.reserve("c1", 0, "H1", "T1", "A", "F", 1)
        core.reserve("c2", 0, "H2", "T1", "A", "F", 1)
        core.confirm("c3", 1, "H1")
        conflict = core.confirm("c3", 1, "H2")  # mesmo id, outro conteúdo
        self.assertEqual(conflict["outcome"], "CONFLICT")
        self.assertEqual(conflict["reason"], "COMMAND_ID_CONFLICT")
        self.assertEqual(core.get_reservation("H2")["status"], "HELD")
        self.assertEqual(len(core.snapshot()["payments"]), 1)

    def test_reservation_id_never_reusable(self):
        core = make_core()
        core.reserve("c1", 0, "H1", "T1", "A", "F", 1)
        core.advance("c2", 5)  # H1 expira
        result = core.reserve("c3", 6, "H1", "T1", "A", "F", 1)
        self.assertEqual(result["reason"], "RESERVATION_ID_REUSED")
        self.assertEqual(core.get_reservation("H1")["status"], "EXPIRED")

    def test_persistence_and_idempotency_after_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "atlas.db")
            core = make_core(db=db)
            core.reserve("c1", 0, "H1", "T1", "A", "F", 1)
            original = core.confirm("c2", 1, "H1")
            core.close()
            reopened = AtlasRailCore(db)
            try:
                self.assertEqual(reopened.clock_minute, 1)
                self.assertEqual(reopened.get_reservation("H1")["status"],
                                 "CONFIRMED")
                resent = reopened.confirm("c2", 1, "H1")
                self.assertEqual(resent, original)
                self.assertEqual(len(reopened.snapshot()["payments"]), 1)
            finally:
                reopened.close()


class EventRebuildTests(unittest.TestCase):
    def test_rebuild_from_events_only_matches_and_continues(self):
        with tempfile.TemporaryDirectory() as tmp:
            core = make_core(db=str(Path(tmp) / "orig.db"))
            core.reserve("c1", 0, "H1", "T1", "A", "D", 4)
            core.reserve("c2", 0, "H2", "T1", "B", "F", 4)
            core.reserve("c3", 1, "W1", "T1", "A", "F", 2)
            core.confirm("c4", 2, "H1")
            core.cancel("c5", 3, "H1")     # promove W1, gera reembolso
            core.advance("c6", 20)         # expira o restante
            events = core.export_events()
            original_state = core.canonical_state()
            types = [e["type"] for e in events]
            for expected in ("RESERVATION_REQUESTED", "RESERVATION_WAITING",
                             "RESERVATION_PROMOTED", "RESERVATION_CONFIRMED",
                             "RESERVATION_CANCELLED", "RESERVATION_EXPIRED",
                             "CHARGE", "REFUND", "COMMAND_RECORDED"):
                self.assertIn(expected, types)
            core.close()

            rebuilt = AtlasRailCore.rebuild_from_events(
                events, str(Path(tmp) / "rebuilt.db"))
            try:
                differences = diff_states(original_state,
                                          rebuilt.canonical_state())
                self.assertEqual(differences, [])
                # Idempotência sobrevive à reconstrução.
                resent = rebuilt.cancel("c5", 3, "H1")
                self.assertEqual(resent["outcome"], "CANCELLED")
                self.assertEqual(
                    len([p for p in rebuilt.snapshot()["payments"]
                         if p["kind"] == "REFUND"]), 1)
                # E o banco reconstruído continua operando.
                result = rebuilt.reserve("c7", 21, "H9", "T1", "A", "F", 1)
                self.assertEqual(result["outcome"], "HELD")
            finally:
                rebuilt.close()


class ScenarioT001Tests(unittest.TestCase):
    def test_mandatory_scenario_exact_outcomes(self):
        with tempfile.TemporaryDirectory() as tmp:
            outcome = run_scenario_t001(
                str(Path(tmp) / "t001.db"),
                str(Path(tmp) / "scenario.jsonl"),
                events_json=str(Path(tmp) / "events.json"),
                rebuild_db_path=str(Path(tmp) / "rebuilt.db"),
                rebuild_report_json=str(Path(tmp) / "report.json"))
            steps = {s["label"]: s for s in outcome["steps"]}
            self.assertEqual(len(outcome["steps"]), 23)

            self.assertEqual(steps["C01"]["result"]["seats"], [1, 2, 3, 4])
            self.assertEqual(steps["C02"]["result"]["seats"], [1, 2, 3, 4])
            self.assertEqual(steps["C03"]["result"]["seats"], [5, 6, 7])
            self.assertEqual(steps["C04"]["result"]["outcome"], "WAITING")
            self.assertEqual(steps["C05"]["result"]["seats"], [8])
            self.assertEqual(steps["C09"]["expirations"], ["H1"])
            self.assertEqual(steps["C09"]["result"]["status"], "REJECTED")
            self.assertEqual(
                [p["reservation_id"] for p in steps["C10"]["promotions"]],
                ["H4"])
            self.assertEqual(steps["C11"]["result"]["seats"], [1, 2])
            self.assertEqual(steps["C13"]["result"]["outcome"], "WAITING")
            self.assertEqual(
                [p["reservation_id"] for p in steps["C14"]["promotions"]],
                ["H7"])
            self.assertEqual(steps["C15"]["result"]["seats"], [3, 4])
            self.assertEqual(steps["C16"]["expirations"], ["H6"])
            self.assertEqual(steps["C17"]["expirations"], ["H7"])
            self.assertEqual(steps["C18"]["expirations"], ["H8"])

            # Reemissões exatas: resultado original, efeito real zero.
            for label in ("RESEND_C12_EXACT", "RESEND_C10_EXACT"):
                self.assertEqual(steps[label]["persisted_changes"], [])
                self.assertEqual(steps[label]["charge_cents_this_command"], 0)
                self.assertEqual(steps[label]["refund_cents_this_command"], 0)
            self.assertEqual(
                steps["RESEND_C12_EXACT"]["result"],
                steps["C12"]["result"])
            self.assertEqual(
                steps["REUSE_C12_DIFFERENT_CONTENT"]["result"]["reason"],
                "COMMAND_ID_CONFLICT")
            self.assertEqual(
                steps["RECREATE_H1_NEW_COMMAND_ID"]["result"]["reason"],
                "RESERVATION_ID_REUSED")
            self.assertEqual(
                steps["CONFIRM_H7_AT_MINUTE_17"]["result"]["status"],
                "REJECTED")

            fin = outcome["final_snapshot"]["financial"]
            self.assertEqual(fin["charges_cents"], 43600)
            self.assertEqual(fin["refunds_cents"], 20880)
            self.assertEqual(fin["net_revenue_cents"], 22720)
            self.assertEqual(fin["cancellation_fees_cents"], 5220)
            self.assertEqual(fin["active_confirmed_value_cents"], 17500)
            self.assertTrue(fin["reconciles"])
            self.assertTrue(outcome["rebuild_report"]["identical"])
            self.assertEqual(outcome["rebuild_report"]["difference_count"], 0)

            lines = Path(tmp, "scenario.jsonl").read_text(
                encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 23)
            for line in lines:
                record = json.loads(line)
                for key in ("command", "result", "clock_minute",
                            "reservations", "occupancy_by_segment",
                            "waitlist", "expirations", "promotions",
                            "charge_cents_this_command",
                            "refund_cents_this_command",
                            "financial_cumulative", "persisted_changes"):
                    self.assertIn(key, record)
                self.assertEqual(len(record["occupancy_by_segment"]), 5)


def _brute_force_best_revenue(stations, wagons, requests):
    """Ótimo por enumeração de subconjuntos (oráculo independente)."""
    wagons_norm = normalize_wagons(wagons)
    best = 0
    for size in range(len(requests) + 1):
        for subset in itertools.combinations(requests, size):
            # Viabilidade por backtracking simples sobre blocos.
            placed = []

            def search(index):
                if index == len(subset):
                    return True
                request = subset[index]
                oi = stations.index(request["origin"])
                di = stations.index(request["destination"])
                for block in candidate_blocks(wagons_norm,
                                              request["passengers"]):
                    conflict = any(
                        b["wagon"] == block["wagon"]
                        and intervals_overlap(oi, di, o_i, d_i)
                        and set(block["seats"]) & set(b["seats"])
                        for (o_i, d_i, b) in placed)
                    if not conflict:
                        placed.append((oi, di, block))
                        if search(index + 1):
                            return True
                        placed.pop()
                return False

            if search(0):
                best = max(best, sum(r["revenue_cents"] for r in subset))
    return best


class OptimizerTests(unittest.TestCase):
    def test_exact_matches_brute_force_on_random_small_cases(self):
        rng = random.Random(20261224)
        stations = ["A", "B", "C", "D", "E"]
        for case in range(12):
            requests = []
            for index in range(9):
                oi = rng.randrange(0, 4)
                di = rng.randrange(oi + 1, 5)
                requests.append({
                    "reservation_id": f"R{index}",
                    "origin": stations[oi], "destination": stations[di],
                    "passengers": rng.randint(1, 3),
                    "revenue_cents": rng.randint(100, 5000),
                })
            exact = exact_optimize(stations, [[3, 3]], requests)
            self.assertTrue(exact["proven_optimal"])
            self.assertEqual(
                exact["total_revenue_cents"],
                _brute_force_best_revenue(stations, [[3, 3]], requests),
                f"caso {case}")
            greedy = greedy_optimize(stations, [[3, 3]], requests)
            self.assertLessEqual(greedy["total_revenue_cents"],
                                 exact["total_revenue_cents"])

    def test_exact_prefers_two_adjacent_over_one_long(self):
        requests = [
            {"reservation_id": "LONG", "origin": "A", "destination": "C",
             "passengers": 2, "revenue_cents": 900},
            {"reservation_id": "FIRST", "origin": "A", "destination": "B",
             "passengers": 2, "revenue_cents": 600},
            {"reservation_id": "SECOND", "origin": "B", "destination": "C",
             "passengers": 2, "revenue_cents": 600},
        ]
        exact = exact_optimize(["A", "B", "C"], [[2]], requests)
        self.assertEqual(exact["selected_ids"], ["FIRST", "SECOND"])
        self.assertEqual(exact["total_revenue_cents"], 1200)


def _concurrent_reserve_worker(db_path, index, queue):
    core = AtlasRailCore(db_path)
    try:
        result = core.reserve(f"cmd-{index}", 0, f"R{index}", "T1",
                              "A", "F", 1)
        queue.put((index, result["outcome"], tuple(result.get("seats") or ())))
    finally:
        core.close()


def _concurrent_confirm_worker(db_path, index, reservation_id, queue):
    core = AtlasRailCore(db_path)
    try:
        result = core.confirm(f"confirm-{index}", 1, reservation_id)
        queue.put((reservation_id, result["status"],
                   result.get("charge_cents", 0)))
    finally:
        core.close()


class ConcurrencyTests(unittest.TestCase):
    def test_processes_never_oversell_or_double_charge(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "concurrent.db")
            core = make_core(db=db)  # capacidade 8 em A-F
            core.close()
            ctx = multiprocessing.get_context("fork")
            queue = ctx.Queue()
            processes = [ctx.Process(target=_concurrent_reserve_worker,
                                     args=(db, i, queue))
                         for i in range(16)]
            for process in processes:
                process.start()
            results = [queue.get(timeout=60) for _ in processes]
            for process in processes:
                process.join(timeout=60)
                self.assertEqual(process.exitcode, 0)
            held = [r for r in results if r[1] == "HELD"]
            waiting = [r for r in results if r[1] == "WAITING"]
            self.assertEqual(len(held), 8)
            self.assertEqual(len(waiting), 8)
            self.assertEqual(len({r[2] for r in held}), 8)  # assentos únicos

            queue2 = ctx.Queue()
            confirmers = [
                ctx.Process(target=_concurrent_confirm_worker,
                            args=(db, i, f"R{index}", queue2))
                for i, (index, _, _) in enumerate(held)]
            for process in confirmers:
                process.start()
            confirmations = [queue2.get(timeout=60) for _ in confirmers]
            for process in confirmers:
                process.join(timeout=60)
                self.assertEqual(process.exitcode, 0)
            self.assertTrue(all(c[1] == "ACCEPTED" for c in confirmations))
            core = AtlasRailCore(db)
            try:
                payments = core.snapshot()["payments"]
                self.assertEqual(len(payments), 8)  # nenhuma cobrança dupla
                self.assertEqual(core.financial_summary()["charges_cents"],
                                 8 * 7500)
            finally:
                core.close()


class CliAndSingleFileTests(unittest.TestCase):
    def test_cli_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "cli.db")

            def run(*args):
                completed = subprocess.run(
                    [sys.executable, "-m", "atlas_rail", *args],
                    cwd=PROJECT_ROOT, capture_output=True, text=True,
                    timeout=60)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                return json.loads(completed.stdout)

            run("init", "--db", db)
            run("create-train", "--db", db, "--train-id", "TR1")
            run("create-trip", "--db", db, "--trip-id", "T1",
                "--train-id", "TR1", "--stations", "A,B,C",
                "--fares-cents", "100,200", "--wagons", "2,2")
            result = run("command", "--db", db, "--json", json.dumps({
                "command_id": "c1", "minute": 0, "type": "RESERVE",
                "reservation_id": "H1", "trip_id": "T1", "origin": "A",
                "destination": "C", "passengers": 2}))
            self.assertEqual(result["outcome"], "HELD")
            snapshot = run("snapshot", "--db", db)
            self.assertEqual(snapshot["reservations"][0]["seats"], [1, 2])

    def test_single_file_copy_runs_alone(self):
        """A versão de arquivo único, copiada sozinha, executa o cenário."""
        with tempfile.TemporaryDirectory() as tmp:
            single = Path(tmp) / "atlas_rail_core.py"
            shutil.copyfile(PROJECT_ROOT / "atlas_rail" / "core.py", single)
            completed = subprocess.run(
                [sys.executable, str(single), "scenario-t001",
                 "--db", str(Path(tmp) / "s.db"),
                 "--output", str(Path(tmp) / "s.jsonl"),
                 "--events-output", str(Path(tmp) / "e.json"),
                 "--rebuild-db", str(Path(tmp) / "r.db"),
                 "--rebuild-report", str(Path(tmp) / "report.json")],
                capture_output=True, text=True, timeout=120)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            summary = json.loads(completed.stdout)
            self.assertEqual(summary["steps_executed"], 23)
            self.assertTrue(summary["rebuild_report"]["identical"])


if __name__ == "__main__":
    unittest.main()
