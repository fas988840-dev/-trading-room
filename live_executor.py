"""التنفيذ الحقيقي: Jupiter (مسار الصفقة) + توقيع محلي + إرسال عبر Jito.

مقفل افتراضياً. لا يعمل إلا إذا تحققت كل الشروط معاً:
  1) cfg.paper_mode = False
  2) متغير البيئة TRADING_ROOM_LIVE = I_ACCEPT_REAL_LOSSES
  3) متغير البيئة SOLANA_SECRET_KEY (مفتاح Phantom السري base58) على جهازك فقط
  4) لا يوجد ملف STOP.txt
وحدود صارمة: سقف حجم الصفقة، احتياطي رسوم لا يُلمس، بيع/شراء spot فقط (بلا رافعة).

تحذير: هذا الملف لم يُجرَّب على الشبكة الحقيقية من بيئة التطوير. جرّبه أولاً بمبلغ صغير جداً.
"""

import base64
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Optional

import jito_sender
import solana_signer

WSOL_MINT = "So11111111111111111111111111111111111111112"
JUPITER_BASE = os.environ.get("JUPITER_BASE_URL", "https://lite-api.jup.ag/swap/v1")
SOLANA_RPC_URL = os.environ.get("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")
LIVE_ENV_VALUE = "I_ACCEPT_REAL_LOSSES"
LAMPORTS_PER_SOL = jito_sender.LAMPORTS_PER_SOL


class LiveTradingBlocked(RuntimeError):
    """يُرفع عند عدم تحقق شروط التنفيذ الحقيقي."""


@dataclass
class FillResult:
    signature: str
    in_amount: int       # وحدات الإدخال الصغرى (lamports عند الشراء)
    out_amount: int      # الحد الأدنى المضمون للإخراج (otherAmountThreshold)


def _http(url: str, payload: Optional[dict] = None, timeout: int = 15) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json", "User-Agent": "trading-room/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


class LiveSwapper:
    def __init__(self, cfg, secret_b58: Optional[str] = None):
        self.cfg = cfg
        secret = secret_b58 or os.environ.get("SOLANA_SECRET_KEY", "")
        if not secret:
            raise LiveTradingBlocked("SOLANA_SECRET_KEY غير مضبوط.")
        self._seed, self.address = solana_signer.load_keypair(secret)

    # ---------- بوابات الأمان ----------
    def assert_allowed(self, stop_active: bool, size_sol: float = 0.0) -> None:
        if self.cfg.paper_mode:
            raise LiveTradingBlocked("paper_mode مفعّل.")
        if os.environ.get("TRADING_ROOM_LIVE") != LIVE_ENV_VALUE:
            raise LiveTradingBlocked(f"اضبط TRADING_ROOM_LIVE={LIVE_ENV_VALUE} لتفعيل الحي.")
        if stop_active:
            raise LiveTradingBlocked("ملف STOP.txt موجود.")
        if size_sol > self.cfg.live_max_trade_sol + 1e-12:
            raise LiveTradingBlocked(
                f"الحجم {size_sol} SOL يتجاوز السقف الحي {self.cfg.live_max_trade_sol} SOL.")

    # ---------- Jupiter ----------
    def _quote(self, in_mint: str, out_mint: str, amount: int) -> dict:
        qs = urllib.parse.urlencode({
            "inputMint": in_mint, "outputMint": out_mint, "amount": amount,
            "slippageBps": self.cfg.live_slippage_bps, "restrictIntermediateTokens": "true",
        })
        quote = _http(f"{JUPITER_BASE}/quote?{qs}")
        if "outAmount" not in quote:
            raise RuntimeError(f"لا يوجد مسار تداول: {str(quote)[:200]}")
        return quote

    def _swap_tx(self, quote: dict) -> str:
        tip = jito_sender.clamp_tip(self.cfg.jito_tip_lamports)
        body = {
            "quoteResponse": quote,
            "userPublicKey": self.address,
            "dynamicComputeUnitLimit": True,
            # Jupiter يضيف تحويل إكرامية Jito داخل المعاملة نفسها
            "prioritizationFeeLamports": {"jitoTipLamports": tip},
        }
        res = _http(f"{JUPITER_BASE}/swap", body)
        tx = res.get("swapTransaction")
        if not tx:
            raise RuntimeError(f"فشل بناء المعاملة: {str(res)[:200]}")
        return tx

    # ---------- التنفيذ ----------
    def _execute(self, in_mint: str, out_mint: str, amount: int) -> FillResult:
        quote = self._quote(in_mint, out_mint, amount)
        unsigned = self._swap_tx(quote)
        signed = solana_signer.sign_transaction_b64(unsigned, self._seed, self.address)
        req = jito_sender.build_request(signed, self.cfg.jito_tip_lamports)
        res = jito_sender.send(req, live=True)
        if not res or "result" not in res:
            raise RuntimeError(f"رفض Jito المعاملة: {str(res)[:200]}")
        signature = res["result"]
        self._confirm(signature)
        return FillResult(signature, int(quote["inAmount"]),
                          int(quote.get("otherAmountThreshold", quote["outAmount"])))

    def _confirm(self, signature: str, timeout_s: int = 45) -> None:
        """ينتظر التأكيد؛ يرفع خطأ عند الفشل أو انتهاء المهلة (لا نفترض نجاح الصفقة)."""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            time.sleep(2)
            res = _http(SOLANA_RPC_URL, {
                "jsonrpc": "2.0", "id": 1, "method": "getSignatureStatuses",
                "params": [[signature], {"searchTransactionHistory": True}]})
            status = ((res.get("result") or {}).get("value") or [None])[0]
            if status:
                if status.get("err"):
                    raise RuntimeError(f"فشلت المعاملة على الشبكة: {status['err']}")
                if status.get("confirmationStatus") in ("confirmed", "finalized"):
                    return
        raise RuntimeError(f"انتهت مهلة التأكيد للتوقيع {signature}؛ تحقق يدوياً قبل أي إجراء.")

    def buy(self, mint: str, size_sol: float, stop_active: bool) -> FillResult:
        self.assert_allowed(stop_active, size_sol)
        return self._execute(WSOL_MINT, mint, int(size_sol * LAMPORTS_PER_SOL))

    def sell(self, mint: str, token_amount: int, stop_active: bool = False) -> FillResult:
        # البيع مسموح حتى مع STOP.txt (الخروج لا يزيد المخاطرة)، لكن يبقى paper/env gates
        self.assert_allowed(False, 0.0)
        return self._execute(mint, WSOL_MINT, int(token_amount))
