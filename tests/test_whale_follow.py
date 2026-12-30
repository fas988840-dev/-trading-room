"""متابعة المحافظ المكتشفة من صفقات كبيرة: عرض فقط. بيانات مصطنعة وبلا شبكة."""
import contextlib
import csv
import io
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import live_feed
import trading_room as tr
import whale_feed as wf
import dashboard as db

W1 = "A" * 40
W2 = "B" * 40
JUP = "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN"


def tx_for(wallet, sol, tokens, fee=5000):
    def rows(i):
        return [{"owner": wallet, "mint": m, "uiTokenAmount": {"amount": str(int(v[i] * 10**6)), "decimals": 6}}
                for m, v in tokens.items() if v[i]]
    pre = 10**12
    return {"transaction": {"message": {"accountKeys": [{"pubkey": wallet, "signer": True}]}},
            "meta": {"err": None, "fee": fee, "preBalances": [pre],
                     "postBalances": [pre + round(sol * 1e9) - fee],
                     "preTokenBalances": rows(0), "postTokenBalances": rows(1)}}


class FollowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name in ("WHALES_FILE", "STATE_FILE", "EVENT_LOG"):
            p = patch.object(wf, name, os.path.join(tmp.name, name))
            p.start()
            self.addCleanup(p.stop)
        for target in ("check_holders",):
            p = patch.object(wf, target)
            p.start()
            self.addCleanup(p.stop)
        self.notifier = MagicMock()

    def log(self, wallet, action, signature, when="2026-12-24T06:00:00+00:00"):
        live_feed.append_csv(wf.EVENT_LOG, wf.EVENT_FIELDS, {
            "time": when, "wallet": wallet, "label": wallet, "action": action, "mint": JUP,
            "amount": 100, "value": 5000, "currency": "USD", "signature": signature})

    def rows(self):
        if not os.path.exists(wf.EVENT_LOG):
            return []
        with open(wf.EVENT_LOG, newline="", encoding="utf-8") as fh:
            return list(csv.DictReader(fh))

    def scan(self, responses):
        self.calls = []

        def fake(method, params):
            self.calls.append((method, params))
            r = responses.get((method, params[0]))
            if r is None:
                r = responses.get(method)
            return r(params) if callable(r) else r
        with patch.object(tr, "_rpc", side_effect=fake), contextlib.redirect_stdout(io.StringIO()) as buf:
            wf.scan_once(self.notifier)
        return buf.getvalue()

    def test_logged_large_trades_become_followed_from_their_signature(self):
        self.log(W1, "buy", "SIG1")
        self.log(W2, "sell", "SIG2")
        self.log("C" * 40, "transfer_in", "SIG3")
        self.scan({"getSignaturesForAddress": [], "getTransaction": None})
        state = wf.load_state()
        self.assertEqual(set(state["followed"]), {W1, W2})
        self.assertEqual(state["wallets"][W1], "SIG1")
        wallet_calls = [c for c in self.calls if c[0] == "getSignaturesForAddress" and c[1][0] in (W1, W2)]
        self.assertEqual(len(wallet_calls), 2)
        self.assertTrue(all("until" in c[1][1] for c in wallet_calls))

    def test_later_trade_of_followed_wallet_is_recorded_once(self):
        self.log(W1, "buy", "SIG1")
        sell = tx_for(W1, 30, {JUP: (100, 0)})
        out = self.scan({
            ("getSignaturesForAddress", W1): [{"signature": "SIG9", "err": None, "blockTime": 1798000000}],
            ("getTransaction", "SIG9"): sell,
            "getSignaturesForAddress": [],
        })
        rows = self.rows()
        self.assertEqual([r["signature"] for r in rows], ["SIG1", "SIG9"])
        self.assertEqual(rows[1]["action"], "sell")
        self.assertEqual(rows[1]["wallet"], W1)
        self.assertEqual(wf.load_state()["wallets"][W1], "SIG9")
        self.assertIn("متابعة 1 محفظة", out)
        # الفحص التالي: لا جديد، ولا تكرار
        self.scan({"getSignaturesForAddress": [], "getTransaction": None})
        self.assertEqual(len(self.rows()), 2)

    def test_cursor_starts_from_latest_logged_trade(self):
        self.log(W1, "buy", "OLD")
        self.log(W1, "sell", "LATEST")
        self.scan({"getSignaturesForAddress": [], "getTransaction": None})
        state = wf.load_state()
        self.assertEqual(state["wallets"][W1], "LATEST")
        self.assertEqual(state["followed"][W1]["signature"], "OLD")
        state["wallets"][W1] = "NEWER"          # مؤشر محفوظ لا يُعاد إلى الوراء
        state["followed"].clear()
        wf.seed_followed(state)
        self.assertEqual(state["wallets"][W1], "NEWER")

    def test_one_transaction_can_hold_trades_of_two_wallets(self):
        self.log(W1, "buy", "SIG1")
        with contextlib.redirect_stdout(io.StringIO()):
            for _ in range(2):
                wf.report_event({"action": "sell", "mint": JUP, "amount": 1, "value": 2000, "currency": "USD"},
                                W2, W2, "SIG1", 1, {JUP: "JUP"}, print)
        self.assertEqual([r["wallet"] for r in self.rows()], [W1, W2])

    def test_same_signature_is_not_logged_twice(self):
        self.log(W1, "buy", "SIG1")
        with contextlib.redirect_stdout(io.StringIO()):
            wf.report_event({"action": "buy", "mint": JUP, "amount": 1, "value": 2000, "currency": "USD"},
                            W1, W1, "SIG1", 1, {JUP: "JUP"}, print)
        self.assertEqual(len(self.rows()), 1)

    def test_discovery_records_new_wallet_and_follows_it_next(self):
        buy = tx_for(W2, -40, {JUP: (0, 500)})
        with patch.object(wf, "check_token", wraps=wf.check_token):
            self.scan({
                ("getSignaturesForAddress", JUP): [{"signature": "NEW1", "err": None, "blockTime": 1798000000}],
                ("getTransaction", "NEW1"): buy,
                "getSignaturesForAddress": [],
            })
        self.assertIn(W2, wf.load_state()["followed"])
        self.assertEqual(wf.load_state()["wallets"][W2], "NEW1")

    def test_invalid_address_is_not_followed(self):
        state = wf.load_state()
        wf.follow_wallet(state, "<script>", "S", "")
        wf.follow_wallet(state, "", "S", "")
        self.assertEqual(state["followed"], {})

    def test_follow_list_is_capped_and_dropped_wallets_stay_out(self):
        state = wf.load_state()
        wallets = [f"{i:02d}".replace("0", "Z") + "D" * 38 for i in range(wf.MAX_FOLLOWED + 3)]
        for i, w in enumerate(wallets):
            wf.follow_wallet(state, w, "S", f"2026-12-24T{i:02d}:00:00+00:00")
        self.assertEqual(len(state["followed"]), wf.MAX_FOLLOWED)
        self.assertNotIn(wallets[0], state["followed"])
        wf.follow_wallet(state, wallets[0], "S", "2026-12-25T00:00:00+00:00")
        self.assertNotIn(wallets[0], state["followed"])

    def test_dashboard_shows_followed_wallets_and_later_trades(self):
        self.log(W1, "buy", "SIG1")
        self.log(W1, "sell", "SIG9", "2026-12-24T07:00:00+00:00")
        state = wf.load_state()
        state["followed"][W1] = {"since": "2026-12-24T06:00:00+00:00", "signature": "SIG1"}
        with open(wf.STATE_FILE, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        with patch.object(db.whale_feed, "STATE_FILE", wf.STATE_FILE), \
             patch.object(db.whale_feed, "EVENT_LOG", wf.EVENT_LOG):
            page = db.build()
        self.assertIn("متابعة محافظ الحيتان", page)
        self.assertIn("https://solscan.io/account/" + W1, page)
        section = page.split("صفقات لاحقة للمحافظ المتابَعة")[1]
        self.assertIn("بيع", section)
        self.assertNotIn("لا صفقات لاحقة", section)

    def test_dashboard_escapes_followed_state(self):
        with open(wf.STATE_FILE, "w", encoding="utf-8") as fh:
            json.dump({"followed": {W2: {"since": "<script>x</script>", "signature": ""}}}, fh)
        with patch.object(db.whale_feed, "STATE_FILE", wf.STATE_FILE):
            page = db.build()
        self.assertNotIn("<script>x", page)

if __name__ == "__main__":
    unittest.main()
