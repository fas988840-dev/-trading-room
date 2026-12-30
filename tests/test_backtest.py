"""الاختبار التاريخي: مطابقة قواعد الغرفة، ومنع النظر إلى المستقبل، والحساب."""
import contextlib
import io
import os
import random
import re
import tempfile
import unittest
from unittest.mock import patch

import backtest as bt
import trading_room as tr

T0 = 1_700_000_400 // 3600 * 3600


def candles(closes, start=T0):
    return bt.Candles([start + i * bt.STEP for i in range(len(closes))], [closes[0]] + closes[:-1], list(closes))


def walk(seed, n=4000, vol=0.01):
    rng, price, out = random.Random(seed), 100.0, []
    for _ in range(n):
        price *= 1 + rng.gauss(0, vol)
        out.append(price)
    return candles(out)


class RuleTests(unittest.TestCase):
    def setUp(self):
        self.cfg = tr.TradingConfig()
        self.cfg.trend_rule = False   # هذا الاختبار يطابق خروج الوقف المتحرك القديم

    def test_exits_match_the_execution_engine(self):
        """المرجع هو ExecutionEngine نفسه، حتى لا ينفصل الاختبار عن قواعد الغرفة."""
        reasons = set()
        for seed in range(25):
            c = walk(seed)
            engine = tr.ExecutionEngine(self.cfg, tr.Portfolio(self.cfg), tr.Notifier())
            opp = tr.Opportunity("X", "main", c.open[0], 1e6, 1e3, True, True, [], [], [1.0] * 10)
            with contextlib.redirect_stdout(io.StringIO()), \
                 patch.object(tr, "emergency_stop_active", return_value=False):
                engine.open_position(opp, 0.02, 1.0)
                expected = (len(c.close) - 1, "نهاية الفترة")
                for i, price in enumerate(c.close):
                    closed = engine.on_price("X", price)
                    if closed:
                        expected = (i, closed.reason)
                        break
            self.assertEqual(bt.find_exit(c, 0, self.cfg), expected)
            reasons.add(expected[1])
        self.assertTrue({"وقف متحرك", "وقف خسارة أولي"} <= reasons)

    def test_trend_matches_live_rule_and_engine(self):
        """المرجع: live_feed.trend_state وExecutionEngine، حتى يختبر الاختبار التاريخي ما تتداول به الغرفة."""
        import live_feed
        cfg = tr.TradingConfig()
        cfg.trend_window_hours = window = 5
        reasons = set()
        for seed in range(12):
            c = walk(seed)
            trend = bt.hourly_trend(c, window)
            hours = {}
            for t, close in zip(c.time, c.close):
                hours[t // 3600] = close
            for i in sorted(trend)[:15]:
                now = c.time[i]
                rows = [[h * 3600000, 0, 0, 0, str(p), 0, h * 3600000 + 3599999] for h, p in sorted(hours.items())
                        if h <= now // 3600]
                live_feed._TREND_CACHE.clear()
                with patch.object(tr, "_http_json", return_value=rows):
                    state = live_feed.trend_state("SOL", now=now, window=window)
                self.assertEqual(trend[i], state == "above")
            live_feed._TREND_CACHE.clear()
            start = next((i for i in sorted(trend) if trend[i]), None)
            if start is None:
                continue
            engine = tr.ExecutionEngine(cfg, tr.Portfolio(cfg), tr.Notifier())
            opp = tr.Opportunity("X", "main", c.open[start], 1e6, 1e3, True, True, [], [], [1.0] * 10)
            expected = (len(c.close) - 1, "نهاية الفترة")
            with contextlib.redirect_stdout(io.StringIO()), patch.object(tr, "emergency_stop_active", return_value=False):
                engine.open_position(opp, 0.02, 1.0)
                for i in range(start, len(c.close)):
                    closed = engine.on_price("X", c.close[i])
                    if closed or trend.get(i) is False:
                        expected = (i, closed.reason if closed else "خروج اتجاه")
                        break
            self.assertEqual(bt.find_trend_exit(c, start, cfg, trend), expected)
            reasons.add(expected[1])
        self.assertIn("خروج اتجاه", reasons)

    def test_scores_do_not_use_future_prices(self):
        c = walk(1, 600)
        full = bt.hourly_scores(c, self.cfg)
        cut = 400
        changed = bt.Candles(c.time, c.open[:cut] + [1.0] * 200, c.close[:cut] + [1.0] * 200)
        partial = bt.hourly_scores(changed, self.cfg)
        self.assertTrue(full)
        for i, score in full.items():
            if i <= cut:
                self.assertEqual(partial[i], score)

    def test_scores_match_analyst_on_hour_closes(self):
        c = walk(2, 12 * 14)
        i, score = next(iter(bt.hourly_scores(c, self.cfg).items()))
        history = [c.close[k] for k in range(11, 12 * 11, 12)]
        self.assertEqual(i, 12 * 11)
        opp = tr.Opportunity("X", "main", 1.0, 0, 0, True, True, [], [], history)
        self.assertEqual(score, tr.TechnicalAnalyst(self.cfg).analyze(opp, {}).score)

    def test_missing_hours_give_no_signal(self):
        c = walk(3, 12 * 40)
        keep = [i for i in range(len(c.time)) if not 12 * 20 <= i < 12 * 22]
        gap = bt.Candles(*([x[i] for i in keep] for x in (c.time, c.open, c.close)))
        hours = {gap.time[i] // 3600 - T0 // 3600 for i in bt.hourly_scores(gap, self.cfg)}
        self.assertIn(19, hours)
        self.assertFalse(hours & set(range(20, 33)))
        self.assertIn(33, hours)


class AccountingTests(unittest.TestCase):
    def setUp(self):
        self.cfg = tr.TradingConfig()
        self.cfg.trend_rule = False   # هذا الاختبار يطابق خروج الوقف المتحرك القديم

    def test_net_return_after_costs_and_no_overlap(self):
        c = walk(4)
        trades = bt.run(c, lambda i: True, list(range(len(c.time))), self.cfg, 1.0, {})
        self.assertGreater(len(trades), 2)
        for a, b in zip(trades, trades[1:]):
            self.assertGreater(b.entry_i, a.exit_i)
        t = trades[0]
        self.assertAlmostEqual(t.net, t.exit * 0.99 / (t.entry * 1.01) - 1)

    def test_drawdown_and_compound(self):
        c = candles([100.0, 200.0, 50.0, 150.0])
        self.assertAlmostEqual(bt.max_drawdown(c, [bt.hold(c, 0.0)]), -0.75)
        self.assertAlmostEqual(bt.compound([1.0, -0.5]), 0.0)

    def test_returns_in_sol(self):
        c, sol = candles([10.0, 20.0]), candles([100.0, 400.0])
        self.assertAlmostEqual(bt.in_sol(c, sol, [bt.hold(c, 0.0)])[0], -0.5)


class DataTests(unittest.TestCase):
    def test_download_pages_and_caches(self):
        now = T0 + 86400
        calls = []

        def fake(url):
            calls.append(url)
            start = int(re.search(r"startTime=(\d+)", url).group(1)) // 1000
            return [[t * 1000, "1", "9", "0", "2"] for t in range(start, min(start + 100 * bt.STEP, now), bt.STEP)]
        with tempfile.TemporaryDirectory() as tmp, patch.object(bt, "CACHE_DIR", os.path.join(tmp, "d")), \
             patch.object(tr, "_http_json", side_effect=fake):
            first = bt.download("SOL", 1, now)
            self.assertEqual(len(calls), 3)
            self.assertEqual(bt.download("SOL", 1, now), first)
            self.assertEqual(len(calls), 3)
        self.assertEqual((len(first.time), first.time[0], first.open[0], first.close[0]), (288, T0, 1.0, 2.0))
        self.assertTrue(all(u.startswith(bt.KLINES_URL + "?") for u in calls))

    def test_failed_download_is_not_cached(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(bt, "CACHE_DIR", os.path.join(tmp, "d")), \
             patch.object(tr, "_http_json", return_value=None):
            with self.assertRaises(RuntimeError):
                bt.download("SOL", 1, T0)
            self.assertFalse(os.path.exists(os.path.join(tmp, "d")))


if __name__ == "__main__":
    unittest.main()
