"""طبقة إرسال Jito (sendTransaction) لغرفة التداول.

- مكتبة بايثون القياسية فقط (تعمل على Python3IDE في iPad).
- الوضع الافتراضي dry-run: يبني الطلب ويتحقق منه ولا يرسل شيئاً.
- الإرسال الفعلي (send) مغلق ما لم يُمرَّر live=True صراحةً، ولا يستدعيه أي كود في الغرفة حالياً.
- التوقيع خارج هذا الملف: يُستقبل نص معاملة موقّعة جاهزة (base64) فقط، ولا يلمس المفاتيح الخاصة.

مرجع Jito: POST {block-engine}/api/v1/transactions بطريقة sendTransaction،
ترميز base64 (base58 مهجور)، وحد أدنى للإكرامية 1000 lamports،
والطريقة تفرض skip_preflight=true فلا محاكاة قبل الإرسال.
"""

import base64
import binascii
import json
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Optional

JITO_URL = "https://mainnet.block-engine.jito.wtf/api/v1/transactions"
MIN_TIP_LAMPORTS = 1000          # حد Jito الأدنى للحزمة
LAMPORTS_PER_SOL = 1_000_000_000
MAX_TX_BYTES = 1232              # حد حجم معاملة Solana الخام


@dataclass
class JitoRequest:
    url: str
    payload: dict
    tip_lamports: int

    @property
    def tip_sol(self) -> float:
        return self.tip_lamports / LAMPORTS_PER_SOL


def clamp_tip(tip_lamports: int) -> int:
    """لا ينزل عن الحد الأدنى لـ Jito."""
    return max(int(tip_lamports), MIN_TIP_LAMPORTS)


def build_request(signed_tx_b64: str, tip_lamports: int = 10_000,
                  bundle_only: bool = True, url: str = JITO_URL) -> JitoRequest:
    """يبني طلب sendTransaction بعد التحقق من أن المعاملة base64 سليمة وبحجم مقبول.

    bundle_only=True يضيف ?bundleOnly=true (حماية من الارتداد: تُرسل كحزمة من معاملة واحدة).
    ملاحظة: الإكرامية يجب أن تكون مضمّنة داخل المعاملة الموقّعة نفسها (تحويل لحساب إكرامية Jito)،
    وهنا نسجّلها ونتحقق من حدها الأدنى فقط.
    """
    try:
        raw = base64.b64decode(signed_tx_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"المعاملة ليست base64 صالحة: {exc}") from exc
    if not raw or len(raw) > MAX_TX_BYTES:
        raise ValueError(f"حجم المعاملة {len(raw)} بايت خارج الحد المسموح ({MAX_TX_BYTES}).")

    tip = clamp_tip(tip_lamports)
    full_url = url
    if bundle_only:
        parts = urllib.parse.urlsplit(url)
        query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if not any(k == "bundleOnly" for k, _ in query):
            query.append(("bundleOnly", "true"))
        full_url = urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))
    payload = {
        "id": 1,
        "jsonrpc": "2.0",
        "method": "sendTransaction",
        "params": [signed_tx_b64, {"encoding": "base64"}],
    }
    return JitoRequest(url=full_url, payload=payload, tip_lamports=tip)


def send(req: JitoRequest, live: bool = False, timeout: int = 10) -> Optional[dict]:
    """الإرسال الفعلي. يرفض ما لم يكن live=True صراحةً.

    يُرجع JSON الرد (فيه result = توقيع المعاملة)، ويرفع استثناء عند الفشل أو عند وجود error في الرد.
    """
    if not live:
        raise RuntimeError("الإرسال الحي مغلق. استخدم dry_run() للمحاكاة.")
    data = json.dumps(req.payload).encode("utf-8")
    http_req = urllib.request.Request(
        req.url, data=data,
        headers={"Content-Type": "application/json", "User-Agent": "trading-room/1.0"})
    with urllib.request.urlopen(http_req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    if not isinstance(body, dict) or body.get("error") or "result" not in body:
        raise RuntimeError(f"رفض Jito الإرسال: {str(body)[:300]}")
    return body


def dry_run(req: JitoRequest) -> dict:
    """محاكاة: يعيد ما كان سيُرسل دون أي اتصال بالشبكة."""
    return {
        "dry_run": True,
        "url": req.url,
        "method": req.payload["method"],
        "encoding": req.payload["params"][1]["encoding"],
        "tip_lamports": req.tip_lamports,
        "tip_sol": req.tip_sol,
    }
