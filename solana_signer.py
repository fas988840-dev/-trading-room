"""توقيع معاملات Solana بمكتبة بايثون القياسية فقط (Ed25519 حسب RFC 8032) + base58.

- لا يقرأ مفتاحاً من أي ملف ولا يطبعه ولا يسجّله؛ يستقبله من المستدعي (متغير بيئة) فقط.
- بطيء نسبياً (بايثون صرف) لكنه كافٍ لتوقيع معاملة واحدة في كل صفقة.
"""

import base64
import hashlib
from typing import Tuple

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58encode(data: bytes) -> str:
    n = int.from_bytes(data, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    pad = len(data) - len(data.lstrip(b"\0"))
    return "1" * pad + out


def b58decode(text: str) -> bytes:
    n = 0
    for ch in text.strip():
        idx = _B58.find(ch)
        if idx < 0:
            raise ValueError("حرف غير صالح في base58")
        n = n * 58 + idx
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    pad = len(text.strip()) - len(text.strip().lstrip("1"))
    return b"\0" * pad + raw


# ---------------- Ed25519 (RFC 8032) ----------------
_P = 2 ** 255 - 19
_Q = 2 ** 252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_I = pow(2, (_P - 1) // 4, _P)


def _recover_x(y: int, sign: int) -> int:
    xx = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P != 0:
        x = x * _I % _P
    if (x * x - xx) % _P != 0:
        raise ValueError("نقطة غير صالحة")
    if x & 1 != sign:
        x = _P - x
    return x


_GY = 4 * pow(5, _P - 2, _P) % _P
_G = (_recover_x(_GY, 0), _GY, 1, _recover_x(_GY, 0) * _GY % _P)


def _add(a, b):
    A = (a[1] - a[0]) * (b[1] - b[0]) % _P
    B = (a[1] + a[0]) * (b[1] + b[0]) % _P
    C = 2 * a[3] * b[3] * _D % _P
    D = 2 * a[2] * b[2] % _P
    E, F, G, H = B - A, D - C, D + C, B + A
    return (E * F % _P, G * H % _P, F * G % _P, E * H % _P)


def _mul(s: int, pt):
    q = (0, 1, 1, 0)
    while s > 0:
        if s & 1:
            q = _add(q, pt)
        pt = _add(pt, pt)
        s >>= 1
    return q


def _compress(pt) -> bytes:
    zi = pow(pt[2], _P - 2, _P)
    x, y = pt[0] * zi % _P, pt[1] * zi % _P
    return int(y | ((x & 1) << 255)).to_bytes(32, "little")


def _clamp(h: bytes) -> int:
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a


def public_key(seed: bytes) -> bytes:
    h = hashlib.sha512(seed).digest()
    return _compress(_mul(_clamp(h), _G))


def sign(seed: bytes, msg: bytes) -> bytes:
    h = hashlib.sha512(seed).digest()
    a = _clamp(h)
    pub = _compress(_mul(a, _G))
    r = int.from_bytes(hashlib.sha512(h[32:] + msg).digest(), "little") % _Q
    R = _compress(_mul(r, _G))
    k = int.from_bytes(hashlib.sha512(R + pub + msg).digest(), "little") % _Q
    s = (r + k * a) % _Q
    return R + s.to_bytes(32, "little")


# ---------------- مفتاح Phantom ----------------
def load_keypair(secret_b58: str) -> Tuple[bytes, str]:
    """يقبل المفتاح السري بصيغة base58 (64 بايت كما يصدّره Phantom). يُرجع (seed, العنوان)."""
    raw = b58decode(secret_b58)
    if len(raw) != 64:
        raise ValueError("المفتاح السري يجب أن يكون 64 بايت (base58).")
    seed, pub = raw[:32], raw[32:]
    if public_key(seed) != pub:
        raise ValueError("المفتاح السري تالف: العنوان لا يطابق المفتاح.")
    return seed, b58encode(pub)


# ---------------- المعاملات ----------------
def _read_compact(buf: bytes, pos: int) -> Tuple[int, int]:
    val, shift = 0, 0
    while True:
        byte = buf[pos]
        pos += 1
        val |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return val, pos
        shift += 7


def fee_payer(tx: bytes) -> str:
    """عنوان دافع الرسوم (أول حساب) من معاملة Solana خام."""
    n_sigs, pos = _read_compact(tx, 0)
    pos += 64 * n_sigs
    if tx[pos] & 0x80:      # رسالة بإصدار (v0)
        pos += 1
    pos += 3                # الترويسة
    n_keys, pos = _read_compact(tx, pos)
    if n_keys < 1:
        raise ValueError("لا توجد حسابات في المعاملة")
    return b58encode(tx[pos:pos + 32])


def sign_transaction_b64(tx_b64: str, seed: bytes, expected_address: str) -> str:
    """يوقّع معاملة (من Jupiter) بتوقيع واحد. يرفض إن لم يكن دافع الرسوم محفظتك."""
    tx = bytearray(base64.b64decode(tx_b64, validate=True))
    n_sigs, pos = _read_compact(bytes(tx), 0)
    if n_sigs != 1:
        raise ValueError(f"المعاملة تتطلب {n_sigs} توقيعات؛ المدعوم توقيع واحد فقط.")
    if fee_payer(bytes(tx)) != expected_address:
        raise ValueError("دافع الرسوم في المعاملة ليس محفظتك؛ رُفض التوقيع.")
    message = bytes(tx[pos + 64:])
    tx[pos:pos + 64] = sign(seed, message)
    return base64.b64encode(bytes(tx)).decode()
