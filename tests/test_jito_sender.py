import base64
import unittest
from unittest.mock import patch

import jito_sender as js


TX = base64.b64encode(b"x" * 200).decode()


class JitoSenderTests(unittest.TestCase):
    def test_request_uses_base64_and_bundle_only(self):
        req = js.build_request(TX)
        self.assertTrue(req.url.endswith("?bundleOnly=true"))
        self.assertEqual(req.payload["method"], "sendTransaction")
        self.assertEqual(req.payload["params"], [TX, {"encoding": "base64"}])

    def test_tip_never_below_minimum(self):
        self.assertEqual(js.build_request(TX, tip_lamports=5).tip_lamports, js.MIN_TIP_LAMPORTS)

    def test_invalid_or_oversized_tx_rejected(self):
        with self.assertRaises(ValueError):
            js.build_request("not base64!!")
        with self.assertRaises(ValueError):
            js.build_request(base64.b64encode(b"x" * 2000).decode())

    def test_send_is_blocked_by_default_and_dry_run_has_no_network(self):
        req = js.build_request(TX)
        with patch("urllib.request.urlopen") as urlopen:
            with self.assertRaises(RuntimeError):
                js.send(req)
            self.assertTrue(js.dry_run(req)["dry_run"])
            urlopen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
