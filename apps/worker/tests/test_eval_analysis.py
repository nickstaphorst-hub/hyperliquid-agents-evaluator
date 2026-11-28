"""Unit tests for the agents-evaluator pure core (stdlib-only).

Run from apps/worker/tests:  python3 -m unittest test_eval_analysis.py
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "src"),
)

from worker.workflows import eval_analysis  # noqa: E402


def _trade(action, coin, side, pnl, fee=0.1, at="2026-11-27T12:00:00+00:00", **extra):
    row = {
        "coin": coin,
        "side": side,
        "action": action,
        "price": 100.0,
        "size": 1.0,
        "notional": 100.0,
        "leverage": 2,
        "margin": 50.0,
        "pnl": pnl,
        "fee": fee,
        "at": at,
        "reason": "test",
    }
    row.update(extra)
    return row


def _account(trades, balance=1000.0, realized=0.0, fees=0.0, cycles=10, shadow=None, positions=None):
    return {
        "balance": balance,
        "realized_pnl": realized,
        "fees_paid": fees,
        "trades": trades,
        "cycles": cycles,
        "positions": positions or {},
        "halted": False,
        "shadow_b": shadow or {"journal": []},
    }


def _entry(name, account, role="", cycle_seconds=14400, equity=None, last_cycle=1):
    return {
        "name": name,
        "role": role,
        "execution_id": "exec-" + name,
        "meta": {"cycle_seconds": cycle_seconds},
        "account": account,
        "last_cycle": {"cycle": last_cycle, "equity": equity if equity is not None else account.get("balance", 0.0)},
    }


def _state(entries, updated_at="2026-11-28T08:00:00Z"):
    return {"updated_at": updated_at, "agents": entries}


class ParseStateTests(unittest.TestCase):
    def test_valid_state(self):
        state = eval_analysis.parse_state(
            _state([_entry("v1", _account([]))])
        )
        self.assertEqual(state["updated_at"], "2026-11-28T08:00:00Z")
        self.assertEqual(state["agents"][0]["name"], "v1")

    def test_rejects_non_object(self):
        with self.assertRaises(ValueError):
            eval_analysis.parse_state(["geen", "object"])

    def test_rejects_empty_agents(self):
        with self.assertRaises(ValueError):
            eval_analysis.parse_state({"agents": []})

    def test_rejects_missing_account_field(self):
        account = _account([])
        del account["balance"]
        with self.assertRaises(ValueError):
            eval_analysis.parse_state(_state([_entry("v1", account)]))

    def test_rejects_missing_name(self):
        entry = _entry("v1", _account([]))
        del entry["name"]
        with self.assertRaises(ValueError):
            eval_analysis.parse_state(_state([entry]))

    def test_missing_trades_list_rejected(self):
        account = _account([])
        account["trades"] = "geen-lijst"
        with self.assertRaises(ValueError):
            eval_analysis.parse_state(_state([_entry("v1", account)]))


class AgentMetricsTests(unittest.TestCase):
    def test_basic_metrics(self):
        trades = [
            _trade("open", "BTC", "long", None),
            _trade("close", "BTC", "long", 4.0),
            _trade("open", "ETH", "short", None),
            _trade("stop", "ETH", "short", -2.0),
            _trade("open", "SOL", "long", None),
            _trade("target", "SOL", "long", 6.0),
        ]
        m = eval_analysis.agent_metrics(
            _entry("v1", _account(trades, balance=1008.0, realized=8.0, fees=0.6, cycles=24),
                   cycle_seconds=3600)
        )
        self.assertEqual(m["closed_trades"], 3)
        self.assertEqual(m["wins"], 2)
        self.assertEqual(m["losses"], 1)
        self.assertAlmostEqual(m["win_rate"], 66.7)
        self.assertAlmostEqual(m["netto_na_fees"], 7.4)
        self.assertAlmostEqual(m["avg_win"], 5.0)
        self.assertAlmostEqual(m["avg_loss"], -2.0)
        self.assertAlmostEqual(m["profit_factor"], 5.0)
        self.assertEqual(m["opens"], 3)
        self.assertEqual(m["exit_reasons"], {"close": 1, "stop": 1, "target": 1})
        self.assertAlmostEqual(m["per_side"]["long"]["pnl"], 10.0)
        self.assertAlmostEqual(m["per_coin"]["ETH"]["pnl"], -2.0)
        self.assertAlmostEqual(m["equity"], 1008.0)

    def test_no_trades(self):
        m = eval_analysis.agent_metrics(_entry("v2", _account([])))
        self.assertEqual(m["closed_trades"], 0)
        self.assertIsNone(m["win_rate"])
        self.assertIsNone(m["avg_win"])
        self.assertAlmostEqual(m["netto_na_fees"], 0.0)
        self.assertEqual(m["shadow_comparisons"], 0)

    def test_shadow_journal_comparisons(self):
        shadow = {
            "journal": [
                {"delta_r": 0.4, "real_r": 0.25},
                {"delta_r": -0.2, "real_r": -1.0},
                {"delta_r": None, "real_r": 0.5},  # nog geen volledige vergelijking
            ]
        }
        m = eval_analysis.agent_metrics(
            _entry("v1", _account([], shadow=shadow))
        )
        self.assertEqual(m["shadow_entries"], 3)
        self.assertEqual(m["shadow_comparisons"], 2)
        self.assertAlmostEqual(m["shadow_avg_delta_r"], 0.1)
        self.assertAlmostEqual(m["shadow_avg_real_r"], -0.375)

    def test_ladder_closes(self):
        trades = [
            _trade("open", "BTC", "long", None),
            _trade("ladder-stop", "BTC", "long", 1.5),
            _trade("open", "ETH", "short", None),
            _trade("close", "ETH", "short", -1.0),
        ]
        m = eval_analysis.agent_metrics(_entry("v2", _account(trades)))
        self.assertEqual(m["ladder_closes"], 1)

    def test_carry_pairing(self):
        trades = [
            _trade("open", "AVAX", "long", None, carry=True),
            _trade("close", "AVAX", "long", 0.32, reason="funding genormaliseerd"),
            _trade("open", "BTC", "long", None),
            _trade("close", "BTC", "long", -1.0),  # gewone trade, geen carry
        ]
        m = eval_analysis.agent_metrics(_entry("v4", _account(trades)))
        self.assertEqual(m["funding_closed"], 1)
        self.assertAlmostEqual(m["funding_income"], 0.32)
        self.assertAlmostEqual(m["funding_fees"], 0.2)  # open + close fee van de carry

    def test_carry_open_without_close_counts_nothing(self):
        trades = [
            _trade("open", "AVAX", "long", None, carry=True),  # nog open
        ]
        m = eval_analysis.agent_metrics(_entry("v4", _account(trades)))
        self.assertEqual(m["funding_closed"], 0)
        self.assertAlmostEqual(m["funding_income"], 0.0)

    def test_entries_per_week(self):
        # 24 cycli x 3600s = 1 dag; 2 opens -> 14 per week
        trades = [_trade("open", "BTC", "long", None) for _ in range(2)]
        m = eval_analysis.agent_metrics(
            _entry("v1", _account(trades, cycles=24), cycle_seconds=3600)
        )
        self.assertAlmostEqual(m["entries_per_week"], 14.0)

    def test_halted_flag(self):
        account = _account([])
        account["halted"] = True
        m = eval_analysis.agent_metrics(_entry("v3", account))
        self.assertTrue(m["halted"])


class EvaluateTests(unittest.TestCase):
    def test_ranking(self):
        winnaar = _entry("v1", _account([], balance=1010.0, realized=12.0, fees=2.0))
        verliezer = _entry("v2", _account([], balance=990.0, realized=-8.0, fees=2.0))
        evaluation = eval_analysis.evaluate(_state([verliezer, winnaar]))
        self.assertEqual(evaluation["ranked"][0]["name"], "v1")
        self.assertEqual(evaluation["ranked"][1]["name"], "v2")
        self.assertAlmostEqual(evaluation["ranked"][0]["netto_na_fees"], 10.0)


class HistoryTests(unittest.TestCase):
    def test_push_and_cap(self):
        state = eval_analysis.new_state("t0")
        for i in range(15):
            eval_analysis.push_history_point(state, f"t{i}", {"v1": 1000 + i}, max_points=10)
        self.assertEqual(len(state["history"]), 10)
        self.assertEqual(state["history"][0]["at"], "t5")
        self.assertAlmostEqual(state["history"][-1]["equities"]["v1"], 1014.0)

    def test_same_timestamp_replaces(self):
        state = eval_analysis.new_state("t0")
        eval_analysis.push_history_point(state, "t1", {"v1": 1000.0})
        eval_analysis.push_history_point(state, "t1", {"v1": 1001.0})
        self.assertEqual(len(state["history"]), 1)
        self.assertAlmostEqual(state["history"][0]["equities"]["v1"], 1001.0)


class SeedTests(unittest.TestCase):
    def test_roundtrip(self):
        state = eval_analysis.new_state("t0")
        state["cycles"] = 7
        eval_analysis.push_history_point(state, "t1", {"v1": 1000.0, "v2": 999.0})
        seeded = eval_analysis.state_from_seed(eval_analysis.seed_from_state(state), "t9")
        self.assertEqual(seeded["cycles"], 7)
        self.assertEqual(len(seeded["history"]), 1)
        self.assertAlmostEqual(seeded["history"][0]["equities"]["v2"], 999.0)

    def test_rejects_bad_version(self):
        with self.assertRaises(ValueError):
            eval_analysis.state_from_seed({"version": 99}, "t")

    def test_rejects_bad_history(self):
        with self.assertRaises(ValueError):
            eval_analysis.state_from_seed({"version": 1, "history": "geen-lijst"}, "t")

    def test_rejects_history_without_equities(self):
        with self.assertRaises(ValueError):
            eval_analysis.state_from_seed({"version": 1, "history": [{"at": "t"}]}, "t")


class ReportTests(unittest.TestCase):
    def _evaluation(self):
        trades = [
            _trade("open", "BTC", "long", None),
            _trade("close", "BTC", "long", 4.0),
            _trade("open", "ETH", "short", None),
            _trade("stop", "ETH", "short", -2.0),
        ]
        v1 = _entry("v1-uurlijks", _account(trades, balance=1001.0, realized=2.0, fees=0.4, cycles=24),
                    role="uurlijkse baseline", cycle_seconds=3600)
        v2 = _entry("v2-15min", _account([], balance=1000.0), role="ladder-experiment", cycle_seconds=900)
        return eval_analysis.evaluate(_state([v1, v2]))

    def test_report_sections(self):
        report = eval_analysis.render_eval_report(
            "2026-11-28T09:00:00+00:00", self._evaluation(), [], cycle=3
        )
        self.assertIn("Hyperliquid Agents Evaluator", report)
        self.assertIn("## Portfolio", report)
        self.assertIn("## Per agent", report)
        self.assertIn("## Ranking (netto na fees)", report)
        self.assertIn("## Advies", report)
        self.assertIn("v1-uurlijks", report)
        self.assertIn("Rijpingsfase", report)
        self.assertIn("te weinig meetpunten", report)

    def test_report_trend_with_history(self):
        history = [
            {"at": "d1", "equities": {"v1-uurlijks": 1000.0}},
            {"at": "d2", "equities": {"v1-uurlijks": 1002.5}},
        ]
        report = eval_analysis.render_eval_report(
            "t", self._evaluation(), history, cycle=2
        )
        self.assertIn("over 2 meetpunten", report)
        self.assertIn("+0,25%", report)

    def test_report_funding_and_ladder_lines(self):
        trades = [
            _trade("open", "AVAX", "long", None, carry=True),
            _trade("close", "AVAX", "long", 0.5, reason="funding genormaliseerd"),
            _trade("open", "BTC", "long", None),
            _trade("ladder-trailing-stop", "BTC", "long", 2.0),
        ]
        v4 = _entry("v4-funding", _account(trades, realized=2.5))
        report = eval_analysis.render_eval_report(
            "t", eval_analysis.evaluate(_state([v4])), [], cycle=1
        )
        self.assertIn("Funding-harvest", report)
        self.assertIn("Live ladder-exits", report)


class ScheduleTests(unittest.TestCase):
    def test_daily_slots(self):
        # 10:30 -> volgende dag 00:05 = 13u35m = 48900s
        self.assertAlmostEqual(
            eval_analysis.next_cycle_delay_seconds("2026-11-15T10:30:00+00:00", 5, 86_400),
            48_900.0,
        )
        # 00:04 -> 00:05 dezelfde dag (60s, net niet onder de 60s-grens)
        self.assertAlmostEqual(
            eval_analysis.next_cycle_delay_seconds("2026-11-15T00:04:00+00:00", 5, 86_400),
            60.0,
        )
        # 23:59:30 -> 00:05 volgende dag = 330s
        self.assertAlmostEqual(
            eval_analysis.next_cycle_delay_seconds("2026-11-15T23:59:30+00:00", 5, 86_400),
            330.0,
        )
        # kapotte input valt terug op cycle_seconds
        self.assertAlmostEqual(
            eval_analysis.next_cycle_delay_seconds("geen-tijd", 5, 86_400), 86_400.0
        )

    def test_four_hour_slots_unchanged(self):
        # regressie: de trading-agents gebruiken 4-uurlijkse slots
        self.assertAlmostEqual(
            eval_analysis.next_cycle_delay_seconds("2026-11-15T10:30:00+00:00", 5, 14_400),
            5_700.0,
        )


if __name__ == "__main__":
    unittest.main()
