"""التنفيذ الحقيقي: Jupiter (مسار الصفقة) + توقيع محلي + إرسال عبر Jito.

مقفل افتراضياً. لا يعمل إلا إذا تحققت كل الشروط معاً:
  1) cfg.paper_mode = False
  2) متغير البيئة TRADING_ROOM_LIVE = I_ACCEPT_REAL_LOSSES
  3) المفتاح السري لمحفظتك (SOLANA_SECRET_KEY أو إدخال مخفي)
  4) لا يوجد ملف STOP.txt عند الشراء
وحدود صارمة: سقف حجم الصفقة، احتياطي رسوم لا يُلمس، شراء/بيع spot فقط (بلا رافعة).

الأرقام الفعلية (الكمية المستلمة، SOL المدفوع/المستلم) تُقرأ من رصيد المحفظة على الشبكة،
لا من عروض الأسعار. تحذير: لم يُجرَّب هذا الملف على الشبكة الحقيقية من بيئة التطوير.
"""

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Optional, Tuple

import jito_sender
import live_guard
import solana_signer

WSOL_MINT = "So11111111111111111111111111111111111111112"
# api.jup.ag يعمل بدون مفتاح (حد منخفض)، ومع JUPITER_API_KEY (مجاني من portal.jup.ag) حد أعلى.
JUPITER_BASE = os.environ.get("JUPITER_BASE_URL", "https://api.jup.ag/swap/v1")
SOLANA_RPC_URL = os.environ.get("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")
# معاملة Solana تنتهي صلاحيتها بعد 150 كتلة (60-90 ثانية تقريباً)؛ بعد هذه المدة لا يمكن أن تُنفَّذ متأخرة.
TX_EXPIRY_S = 180
LIVE_ENV_VALUE = "I_ACCEPT_REAL_LOSSES"
LAMPORTS_PER_SOL = jito_sender.LAMPORTS_PER_SOL
STOP_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "STOP.txt")
# بيع أُرسل ولم يُعرف مصيره بعد، محفوظاً على القرص حتى لا تنساه إعادة التشغيل فترسل بيعاً ثانياً.
PENDING_SELLS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "live_pending_sells.json")
# شراء أُرسل ولم يُحفظ مركزه بعد، محفوظاً على القرص حتى لا تنساه إعادة التشغيل فتشتري مرة ثانية أو تترك العملة بلا وقف.
PENDING_BUYS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "live_pending_buys.json")


class LiveTradingBlocked(RuntimeError):
    """يُرفع عند عدم تحقق شروط التنفيذ الحقيقي."""


class PendingSellsCorrupt(RuntimeError):
    """ملف البيوع المعلّقة موجود لكن لا يمكن قراءته."""


class PendingBuysCorrupt(RuntimeError):
    """ملف الشراء المعلّق موجود لكن لا يمكن قراءته."""


@dataclass
class FillResult:
    signature: str
    in_amount: int          # وحدات الإدخال الصغرى المطلوبة
    out_amount: int         # الكمية الفعلية المستلمة من العملة (شراء) من رصيد المحفظة
    sol_delta: int = 0      # شراء: SOL المدفوع فعلياً بالـ lamports (شاملاً الرسوم)؛ بيع: SOL المستلم صافياً


def _http(url: str, payload: Optional[dict] = None, timeout: int = 15, headers: Optional[dict] = None) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    hdrs = {"Content-Type": "application/json", "User-Agent": "trading-room/1.0"}
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def _jup_headers() -> dict:
    key = os.environ.get("JUPITER_API_KEY")
    return {"x-api-key": key} if key else {}


def _rpc(method: str, params: list) -> dict:
    res = _http(SOLANA_RPC_URL, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    if res.get("error"):
        raise RuntimeError(f"RPC {method}: {res['error']}")
    return res.get("result")


class LiveSwapper:
    def __init__(self, cfg, secret_b58: Optional[str] = None):
        self.cfg = cfg
        secret = secret_b58 or os.environ.get("SOLANA_SECRET_KEY", "")
        if not secret:
            raise LiveTradingBlocked("SOLANA_SECRET_KEY غير مضبوط.")
        self._seed, self.address = solana_signer.load_keypair(secret)
        self._sent_at = None            # وقت آخر محاولة إرسال؛ None = لم نصل إلى الإرسال
        self._pending_sells = self._load_pending_sells()   # {mint: بيانات بيع أُرسل ولم يُعرف مصيره بعد}
        self._pending_buys = self._load_pending_buys()     # {mint: بيانات شراء أُرسل ولم يُحفظ مركزه بعد}
        self._buy_meta = None                              # رمز وسعر الدخول اللذان يمررهما محرك التنفيذ قبل الشراء

    def _load_pending_sells(self) -> dict:
        try:
            with open(PENDING_SELLS_FILE, encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise PendingSellsCorrupt("live_pending_sells.json غير قابل للقراءة؛ راجع المحفظة يدوياً.") from exc
        if not isinstance(data, dict) or not all(
                isinstance(v, dict) and {"balance", "sol_before", "amount", "signature", "sent_at"} <= set(v)
                for v in data.values()):
            raise PendingSellsCorrupt("live_pending_sells.json بصيغة غير متوقعة؛ راجع المحفظة يدوياً.")
        return data

    def _save_pending_sells(self) -> None:
        if not self._pending_sells:
            try:
                os.remove(PENDING_SELLS_FILE)
            except FileNotFoundError:
                pass
            return
        tmp = PENDING_SELLS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self._pending_sells, fh)
        os.replace(tmp, PENDING_SELLS_FILE)

    def _load_pending_buys(self) -> dict:
        try:
            with open(PENDING_BUYS_FILE, encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise PendingBuysCorrupt("live_pending_buys.json غير قابل للقراءة؛ راجع المحفظة يدوياً.") from exc
        needed = {"balance", "sol_before", "size_sol", "signature", "sent_at"}
        if not isinstance(data, dict) or not all(isinstance(v, dict) and needed <= set(v) for v in data.values()):
            raise PendingBuysCorrupt("live_pending_buys.json بصيغة غير متوقعة؛ راجع المحفظة يدوياً.")
        return data

    def _save_pending_buys(self) -> None:
        if not self._pending_buys:
            try:
                os.remove(PENDING_BUYS_FILE)
            except FileNotFoundError:
                pass
            return
        tmp = PENDING_BUYS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self._pending_buys, fh)
        os.replace(tmp, PENDING_BUYS_FILE)

    def clear_pending_buy(self, mint: str) -> None:
        """يُستدعى بعد حفظ المركز على القرص، أو بعد التأكد أن الشراء لم يتم."""
        if mint in self._pending_buys:
            del self._pending_buys[mint]
            self._save_pending_buys()

    def pending_buy_mints(self) -> list:
        return list(self._pending_buys)

    def _resolve_pending_buy(self, mint: str, balance: int):
        """يحسم شراءً سابقاً: FillResult إن وصل، None إن جاز الشراء من جديد، وخطأ إن بقي معلّقاً."""
        pending = self._pending_buys.get(mint)
        if pending is None:
            return None
        if balance > pending["balance"]:
            got = balance - pending["balance"]
            spent = max(0, pending["sol_before"] - self.sol_balance())
            return FillResult(pending["signature"] or "", int(pending["size_sol"] * LAMPORTS_PER_SOL), got, spent)
        status = None
        if pending["signature"]:
            res = _rpc("getSignatureStatuses", [[pending["signature"]], {"searchTransactionHistory": True}])
            status = ((res or {}).get("value") or [None])[0]
        failed = bool(status and status.get("err"))
        expired = status is None and time.time() - pending["sent_at"] >= TX_EXPIRY_S
        if not (failed or expired):
            raise RuntimeError("شراء سابق ما زال معلّقاً؛ لن يُرسل شراء ثانٍ حتى يُعرف مصيره.")
        self.clear_pending_buy(mint)
        return None

    def _halt_if_needed(self, why: str) -> None:
        if live_guard.read_stop(STOP_FILE) in (None, "", live_guard.USER_STOP_MARK):
            self._halt(why)                 # إيقاف المستخدم يُزال بزر؛ سبب الحماية يجب أن يحل محله

    def check_pending_buy_wallets(self) -> None:
        """لا تُحسم عمليات شراء معلّقة إلا بالمحفظة التي أرسلتها."""
        for mint, pending in self._pending_buys.items():
            if pending.get("wallet") != self.address:
                msg = (f"شراء معلّق لـ {mint} يخص محفظة أخرى أو محفظة غير محفوظة. "
                       "لن يُحسم بهذه المحفظة؛ راجع live_pending_buys.json يدوياً.")
                self._halt(msg)
                raise RuntimeError(msg)

    def settle_pending_buys(self) -> list:
        """عند البدء: يعيد عمليات الشراء التي وصلت ولم يُحفظ مركزها، ويمنع الدخول إن بقي شراء غير محسوم.

        كل عنصر: (mint, الحالة, fill أو None, بيانات الشراء).
        الحالة: landed أو failed أو unresolved.
        """
        self.check_pending_buy_wallets()
        results = []
        for mint, pending in list(self._pending_buys.items()):
            balance = self.token_balance(mint)
            if balance > pending["balance"]:
                got = balance - pending["balance"]
                spent = max(0, pending["sol_before"] - self.sol_balance())
                fill = FillResult(pending["signature"] or "", int(pending["size_sol"] * LAMPORTS_PER_SOL), got, spent)
                results.append((mint, "landed", fill, pending))
                continue
            status = None
            if pending["signature"]:
                res = _rpc("getSignatureStatuses", [[pending["signature"]], {"searchTransactionHistory": True}])
                status = ((res or {}).get("value") or [None])[0]
            failed = bool(status and status.get("err"))
            expired = status is None and time.time() - pending["sent_at"] >= TX_EXPIRY_S
            if failed or expired:
                self.clear_pending_buy(mint)
                results.append((mint, "failed", None, pending))
            else:
                results.append((mint, "unresolved", None, pending))
        return results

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

    # ---------- أرصدة الشبكة ----------
    def sol_balance(self) -> int:
        return int(_rpc("getBalance", [self.address, {"commitment": "confirmed"}])["value"])

    def token_balance(self, mint: str) -> int:
        res = _rpc("getTokenAccountsByOwner", [
            self.address, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
        total = 0
        for acc in (res or {}).get("value", []):
            info = acc["account"]["data"]["parsed"]["info"]
            total += int(info["tokenAmount"]["amount"])
        return total

    # ---------- Jupiter ----------
    def _quote(self, in_mint: str, out_mint: str, amount: int) -> dict:
        qs = urllib.parse.urlencode({
            "inputMint": in_mint, "outputMint": out_mint, "amount": amount,
            "slippageBps": self.cfg.live_slippage_bps, "restrictIntermediateTokens": "true",
        })
        quote = _http(f"{JUPITER_BASE}/quote?{qs}", headers=_jup_headers())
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
        res = _http(f"{JUPITER_BASE}/swap", body, headers=_jup_headers())
        tx = res.get("swapTransaction")
        if not tx:
            raise RuntimeError(f"فشل بناء المعاملة: {str(res)[:200]}")
        return tx

    def _submit(self, in_mint: str, out_mint: str, amount: int) -> str:
        """يبني ويوقّع ويرسل؛ يُرجع توقيع المعاملة (لم يُؤكَّد بعد)."""
        quote = self._quote(in_mint, out_mint, amount)
        signed = solana_signer.sign_transaction_b64(self._swap_tx(quote), self._seed, self.address)
        req = jito_sender.build_request(signed, self.cfg.jito_tip_lamports)
        self._sent_at = time.time()
        res = jito_sender.send(req, live=True)
        return res["result"]

    def _confirm(self, signature: str, timeout_s: int = 45) -> bool:
        """True عند التأكيد، False عند انتهاء المهلة (حالة غير محسومة)، ويرفع خطأ إن فشلت على الشبكة."""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            time.sleep(2)
            res = _rpc("getSignatureStatuses", [[signature], {"searchTransactionHistory": True}])
            status = ((res or {}).get("value") or [None])[0]
            if status:
                if status.get("err"):
                    raise RuntimeError(f"فشلت المعاملة على الشبكة: {status['err']}")
                if status.get("confirmationStatus") in ("confirmed", "finalized"):
                    return True
        return False

    def _wait_balance(self, mint: str, predicate, timeout_s: int = 90) -> Optional[int]:
        """ينتظر حتى يحقق رصيد العملة الشرط؛ يُرجع الرصيد أو None عند انتهاء المهلة."""
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            bal = self.token_balance(mint)
            if predicate(bal):
                return bal
            time.sleep(3)
        return None

    def _halt(self, why: str) -> None:
        """إيقاف احترازي: يمنع الدخول الجديد حتى تراجع المحفظة يدوياً."""
        try:
            live_guard.safety_stop(STOP_FILE, why)
        except OSError:
            pass

    def _resolve_pending_sell(self, mint: str, balance: int) -> Optional[FillResult]:
        """يحسم بيعاً سابقاً: FillResult إن نُفّذ، None إن جاز البيع من جديد، وخطأ إن بقي معلّقاً."""
        pending = self._pending_sells.get(mint)
        if pending is None:
            return None
        if balance < pending["balance"]:
            fill = FillResult(pending["signature"] or "", pending["amount"], 0,
                              self.sol_balance() - pending["sol_before"])
            del self._pending_sells[mint]
            self._save_pending_sells()
            return fill
        status = None
        if pending["signature"]:
            res = _rpc("getSignatureStatuses", [[pending["signature"]], {"searchTransactionHistory": True}])
            status = ((res or {}).get("value") or [None])[0]
        failed = bool(status and status.get("err"))
        expired = status is None and time.time() - pending["sent_at"] >= TX_EXPIRY_S
        if not (failed or expired):
            raise RuntimeError("بيع سابق ما زال معلّقاً؛ لن يُرسل بيع ثانٍ حتى يُعرف مصيره.")
        del self._pending_sells[mint]
        self._save_pending_sells()
        return None

    # ---------- التنفيذ ----------
    def buy(self, mint: str, size_sol: float, stop_active: bool) -> FillResult:
        self.assert_allowed(stop_active, size_sol)
        if mint == WSOL_MINT:
            raise LiveTradingBlocked("لا يمكن شراء SOL بـ SOL.")
        self.check_pending_buy_wallets()
        tok_before, sol_before = self.token_balance(mint), self.sol_balance()
        earlier = self._resolve_pending_buy(mint, tok_before)
        if earlier is not None:
            return earlier
        if self._pending_buys:
            self._halt_if_needed("يوجد شراء سابق غير محسوم؛ الدخول الجديد متوقف.")
            raise LiveTradingBlocked("يوجد شراء سابق غير محسوم؛ لن يُرسل أي شراء جديد حتى تُستعاد حالته.")
        meta = dict(self._buy_meta or {})
        pending = {
            "wallet": self.address,
            "balance": tok_before, "sol_before": sol_before, "size_sol": size_sol,
            "signature": None, "sent_at": time.time(),
            "symbol": meta.get("symbol", ""), "entry": meta.get("entry"),
            "stop": meta.get("stop"),
        }
        # يُحفظ قبل الإرسال: إن انقطعت العملية أثناء الإرسال يبقى الشراء معروفاً بعد إعادة التشغيل.
        self._pending_buys[mint] = pending
        self._save_pending_buys()
        self._sent_at = None
        try:
            sig = pending["signature"] = self._submit(WSOL_MINT, mint, int(size_sol * LAMPORTS_PER_SOL))
        except Exception:
            if self._sent_at is None:
                self.clear_pending_buy(mint)   # لم يصل الإرسال، فلا شيء معلّق
            else:
                pending["sent_at"] = self._sent_at
                self._halt_if_needed(f"تعذر التأكد من إرسال شراء لـ {mint}.")
                self._save_pending_buys()
            raise
        halted = False
        try:
            pending["sent_at"] = self._sent_at or time.time()
            self._save_pending_buys()
            if not self._confirm(sig):
                # لا نعرف مصير المعاملة: نراجع رصيد المحفظة قبل أن ننسى العملية
                bal = self._wait_balance(mint, lambda b: b > tok_before)
                if bal is None:
                    self._halt(f"معاملة شراء غير محسومة: {sig}")
                    halted = True
                    raise RuntimeError(
                        f"انتهت مهلة تأكيد الشراء {sig} ولم تظهر العملة في المحفظة. "
                        "أُوقف الدخول الجديد (STOP.txt)؛ تحقق من المعاملة يدوياً.")
            tok_after = self.token_balance(mint)
            got = tok_after - tok_before
            if got <= 0:
                raise RuntimeError(f"لم تصل أي كمية بعد الشراء {sig}؛ تحقق يدوياً.")
            spent = max(0, sol_before - self.sol_balance())
            return FillResult(sig, int(size_sol * LAMPORTS_PER_SOL), got, spent)
        except Exception as exc:
            # بعد الإرسال لا يُرسل شراء آخر حتى لو كانت العملة مختلفة.
            if not halted:
                self._halt_if_needed(f"شراء حقيقي غير محسوم لـ {mint}: {type(exc).__name__}")
            raise

    def sell(self, mint: str, token_amount: int = 0, stop_active: bool = False) -> FillResult:
        # البيع مسموح مع STOP.txt (الخروج لا يزيد المخاطرة)، لكن تبقى بوابات paper/env.
        self.assert_allowed(False, 0.0)
        if token_amount <= 0:
            raise RuntimeError("كمية المركز غير معروفة؛ لن يُباع رصيد المحفظة كاملاً. راجع المركز يدوياً.")
        balance = self.token_balance(mint)
        earlier = self._resolve_pending_sell(mint, balance)
        if earlier is not None:
            return earlier
        amount = min(token_amount, balance)        # كمية المركز فقط؛ ما كان في المحفظة قبله لا يُباع
        if amount <= 0:
            raise RuntimeError("لا يوجد رصيد من العملة في المحفظة للبيع.")
        sol_before = self.sol_balance()
        pending = {"balance": balance, "sol_before": sol_before, "amount": amount, "signature": None}
        self._sent_at = None
        try:
            sig = pending["signature"] = self._submit(mint, WSOL_MINT, amount)
        finally:
            # إن فشل عرض السعر أو البناء قبل الإرسال فلا شيء معلّق، وتجوز الإعادة فوراً
            if pending["signature"] or self._sent_at is not None:
                pending["sent_at"] = self._sent_at or time.time()
                self._pending_sells[mint] = pending
                self._save_pending_sells()
        if not self._confirm(sig):
            left = self._wait_balance(mint, lambda b: b < balance)
            if left is None:
                raise RuntimeError(
                    f"انتهت مهلة تأكيد البيع {sig} ولم يتغير الرصيد؛ المركز يبقى مفتوحاً. تحقق يدوياً.")
        proceeds = self.sol_balance() - sol_before
        del self._pending_sells[mint]     # بعد قراءة الرصيد: إن فشلت القراءة تحسمه المحاولة القادمة بلا بيع ثانٍ
        self._save_pending_sells()
        return FillResult(sig, amount, 0, proceeds)
