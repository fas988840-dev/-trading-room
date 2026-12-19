import math
import unittest
from dataclasses import replace

import trading_room as tr


def opp(category, **kw):
    base = tr.Opportunity(symbol="X", category=category, price=1.0,
                          liquidity_usd=100000.0, volume_5m_usd=1000.0,
                          mint_revoked=True, freeze_revoked=True,
                          whale_events=[], news=[], price_history=[1.0] * 10)
    return replace(base, **kw)


UNSAFE_CASES = {
    "mint_not_revoked": {"mint_revoked": False},
    "freeze_not_revoked": {"freeze_revoked": False},
    "low_liquidity": {"liquidity_usd": 1000.0},
    "wash_volume": {"volume_5m_usd": 1_000_000.0},
    "risky_extension": {"risky_extensions": ["permanentDelegate"]},
    "concentrated_holders": {"top10_pct": 80.0},
    "high_slippage": {"sell_slippage_pct": 25.0},
    "nan_price": {"price": math.nan},
    "zero_price": {"price": 0.0},
    "negative_liquidity": {"liquidity_usd": -5.0},
}


class UniformSecurityTests(unittest.TestCase):
    def setUp(self):
        self.cfg = tr.TradingConfig()
        self.cfg.paper_mode = True

    def test_same_problems_for_main_and_meme(self):
        for name, kw in UNSAFE_CASES.items():
            with self.subTest(name):
                main = tr.security_problems(opp("main", **kw), self.cfg)
                meme = tr.security_problems(opp("meme", **kw), self.cfg)
                self.assertTrue(main, f"{name}: main لم يُرفض")
                self.assertEqual(main, meme)

    def test_safe_asset_passes_in_both_categories(self):
        for cat in ("main", "meme"):
            self.assertEqual(tr.security_problems(opp(cat), self.cfg), [])

    def test_unsafe_main_is_vetoed_by_orchestrator(self):
        room = tr.ChiefOrchestrator(self.cfg, tr.Notifier())
        for name, kw in UNSAFE_CASES.items():
            with self.subTest(name):
                decision = room.evaluate(opp("main", symbol="M_" + name, **kw))
                self.assertEqual(decision.action, "IGNORE")
                self.assertEqual(decision.size_sol, 0.0)
        self.assertEqual(room.portfolio.positions, {})

    def test_meme_scanner_zeroes_unsafe_main(self):
        agent = tr.MemeScanner(self.cfg)
        rep = agent.analyze(opp("main", mint_revoked=False), {})
        self.assertEqual(rep.score, 0)

    def test_category_still_controls_leverage_cap(self):
        """التصنيف يحدد سقف الرافعة فعلياً: الميم 1.0x، والرئيسي حتى 2.0x."""
        agent = tr.LeverageController(self.cfg)
        cases = {
            ("meme", 3.0): self.cfg.max_leverage_meme,
            ("main", 3.0): self.cfg.max_leverage_main,
            ("main", 1.5): 1.5,
            ("meme", 1.0): 1.0,
        }
        for (cat, requested), expected in cases.items():
            with self.subTest(category=cat, requested=requested):
                ctx = {}
                rep = agent.analyze(opp(cat, requested_leverage=requested), ctx)
                self.assertEqual(ctx["leverage"], expected)
                self.assertEqual(rep.data["allowed_leverage"], expected)
        self.assertLess(self.cfg.max_leverage_meme, self.cfg.max_leverage_main)

    def test_category_still_controls_allocation_cap(self):
        """التصنيف يحدد نسبة التخصيص: الميم 12% والرئيسي 20% من المتاح."""
        agent = tr.PortfolioAllocator(self.cfg)
        portfolio = tr.Portfolio(self.cfg)
        available = portfolio.available_sol()
        for cat, pct in (("meme", self.cfg.max_meme_alloc), ("main", self.cfg.max_main_alloc)):
            with self.subTest(category=cat):
                ctx = {"portfolio": portfolio, "leverage": 1.0}
                agent.analyze(opp(cat), ctx)
                self.assertAlmostEqual(ctx["size_sol"], round(available * pct, 6), places=6)


if __name__ == "__main__":
    unittest.main()
