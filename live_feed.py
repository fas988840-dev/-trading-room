# -*- coding: utf-8 -*-
"""
live_feed.py  (الإصدار 2)
قراءة أسعار وبيانات حقيقية للقراءة فقط وتمريرها إلى غرفة trading_room.py.

- تشغيل هذا الملف مباشرةً محاكاة دائماً: لا يرسل أي أمر شراء أو بيع، ولا يتصل بأي محفظة.
- تنبيه: run_live.py يستدعي scan_once() نفسها بوضع حقيقي، فلا تنطبق عليه عبارة «محاكاة».
- لا يحتوي مفاتيح؛ يقرأ مفاتيح البيانات (Helius/CryptoPanic) من keys.txt المستثنى من Git.
- يستخدم فحوصات الأمان الجديدة: صلاحيات mint/freeze، امتدادات Token-2022،
  انزلاق البيع عبر Jupiter، وأكبر 10 حاملين (إذا ضبطت SOLANA_RPC_URL).
- الأخبار من CryptoPanic عند ضبط CRYPTOPANIC_TOKEN، وإلا تبقى محايدة.
- مراقبة الحيتان في whale_feed.py للعرض فقط وغير موصولة بالقرار، فدرجتها هنا ثابتة 40.

التشغيل:
    python live_feed.py            فحص واحد
    python live_feed.py --loop 120 فحص متكرر كل 120 ثانية (الحد الأدنى 60)
يوقفه وجود ملف STOP.txt بجانبه (من غرفة التداول)، أو Ctrl+C.
"""

from __future__ import annotations

import csv
import os
import sys
import time
from datetime import datetime, timezone
from typing import List, Optional

import json
import urllib.parse
import urllib.request

try:
    HERE = os.path.dirname(os.path.abspath(__file__))
except NameError:
    HERE = os.getcwd()

# ============================================================
# المفاتيح: تُقرأ من ملف keys.txt بجانب هذا الملف (لا تضعها في الكود ولا ترسلها لأحد)
# صيغة الملف، سطر لكل مفتاح:
#   HELIUS_API_KEY=المفتاح
#   CRYPTOPANIC_TOKEN=المفتاح
# ============================================================

def load_keys() -> dict:
    keys = {}
    path = os.path.join(HERE, "keys.txt")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                if "=" in line and not line.strip().startswith("#"):
                    k, v = line.split("=", 1)
                    keys[k.strip()] = v.strip()
    return keys


KEYS = load_keys()
if KEYS.get("HELIUS_API_KEY"):
    # يجب ضبطه قبل استيراد trading_room لأنه يُقرأ عند الاستيراد
    os.environ["SOLANA_RPC_URL"] = ("https://mainnet.helius-rpc.com/?api-key="
                                    + urllib.parse.quote(KEYS["HELIUS_API_KEY"], safe=""))

import trading_room as tr
from trading_room import ChiefOrchestrator, Notifier, Opportunity, TradingConfig

# ============================================================
# الإعدادات: عدّل القائمة فقط  (رمز، عنوان mint، الفئة)
# الفئة: "main" للأصول الرئيسية، "meme" للميم
# ============================================================

WATCHLIST = [
    ("SOL", "So11111111111111111111111111111111111111112", "main"),
    ("JUP", "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN", "main"),
]

PRICE_LOG = os.path.join(HERE, "price_history.csv")
DECISION_LOG = os.path.join(HERE, "decisions_v2.csv")   # ملف جديد حتى لا يختلف ترتيب الأعمدة
PRICE_FIELDS = ["time", "symbol", "price"]
DECISION_FIELDS = ["time", "symbol", "action", "score", "reason", "price",
                   "liquidity_usd", "top10_pct", "sell_slippage_pct", "data_source"]
AGENT_LOG = os.path.join(HERE, "agent_scores.csv")      # درجات الوكلاء لكل قرار (للوحة المتابعة)
AGENT_KEYS = ["whale", "meme", "news", "technical", "leverage", "portfolio", "risk"]   # بترتيب الغرفة
CLOSED_LOG = os.path.join(HERE, "closed_trades_paper.csv")
CLOSED_FIELDS = ["time", "symbol", "entry", "exit_price", "pnl_pct", "pnl_sol", "leverage", "reason"]

# سجلات run_live.py: منفصلة حتى لا تظهر صفقة حقيقية في اللوحة كأنها محاكاة، ولا تكتب عمليتان في ملف واحد
LIVE_PRICE_LOG = os.path.join(HERE, "price_history_live.csv")
LIVE_DECISION_LOG = os.path.join(HERE, "decisions_live.csv")
LIVE_AGENT_LOG = os.path.join(HERE, "agent_scores_live.csv")
LIVE_CLOSED_LOG = os.path.join(HERE, "closed_trades_live.csv")


def use_live_logs() -> None:
    global PRICE_LOG, DECISION_LOG, AGENT_LOG, CLOSED_LOG
    PRICE_LOG, DECISION_LOG = LIVE_PRICE_LOG, LIVE_DECISION_LOG
    AGENT_LOG, CLOSED_LOG = LIVE_AGENT_LOG, LIVE_CLOSED_LOG


# ============================================================
# السجلات
# ============================================================

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def append_csv(path: str, fields: List[str], row: dict) -> None:
    new_file = not os.path.exists(path) or os.path.getsize(path) == 0
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        if new_file:
            w.writeheader()
        w.writerow({k: row.get(k, "") for k in fields})


def log_price(symbol: str, price: float) -> None:
    append_csv(PRICE_LOG, PRICE_FIELDS, {"time": now_iso(), "symbol": symbol, "price": price})


def log_decision(opp: Opportunity, decision) -> None:
    append_csv(DECISION_LOG, DECISION_FIELDS, {
        "time": now_iso(), "symbol": opp.symbol, "action": decision.action,
        "score": decision.weighted_score, "reason": decision.reason, "price": opp.price,
        "liquidity_usd": round(opp.liquidity_usd), "top10_pct": opp.top10_pct,
        "sell_slippage_pct": opp.sell_slippage_pct, "data_source": opp.data_source,
    })
    if len(decision.reports) == len(AGENT_KEYS):      # فارغة عند الإيقاف الطارئ
        append_csv(AGENT_LOG, ["time", "symbol"] + AGENT_KEYS, {
            "time": now_iso(), "symbol": opp.symbol,
            **{key: rep.score for key, rep in zip(AGENT_KEYS, decision.reports)}})


def log_closed_trade(trade) -> None:
    """يسجل إغلاق الصفقة الافتراضية الناتج عن تحديث السعر."""
    append_csv(CLOSED_LOG, CLOSED_FIELDS, {
        "time": now_iso(), "symbol": trade.symbol, "entry": trade.entry,
        "exit_price": trade.exit_price, "pnl_pct": trade.pnl_pct,
        "pnl_sol": trade.pnl_sol, "leverage": trade.leverage, "reason": trade.reason,
    })


# ============================================================
# بناء الفرصة من بيانات حقيقية (يعيد استخدام دوال trading_room)
# ============================================================

def fetch_news(symbol: str, limit: int = 10) -> List[tuple]:
    """أخبار CryptoPanic للعملة: قائمة (العنوان، الوزن من -1 إلى +1) من تصويت المجتمع."""
    token = KEYS.get("CRYPTOPANIC_TOKEN")
    if not token:
        return []
    q = urllib.parse.urlencode({"auth_token": token, "currencies": symbol, "public": "true"})
    for base in ("https://cryptopanic.com/api/developer/v2/posts/",
                 "https://cryptopanic.com/api/v1/posts/"):
        try:
            req = urllib.request.Request(base + "?" + q, headers={"User-Agent": "trading-room"})
            data = json.loads(urllib.request.urlopen(req, timeout=10).read())
        except Exception:
            continue
        news = []
        for post in (data.get("results") or [])[:limit]:
            v = post.get("votes") or {}
            pos = (v.get("positive") or 0) + (v.get("liked") or 0)
            neg = (v.get("negative") or 0) + (v.get("disliked") or 0) + (v.get("toxic") or 0)
            weight = (pos - neg) / (pos + neg + 2)       # بلا أصوات = 0 (محايد)
            news.append((post.get("title", ""), round(weight, 2)))
        return news
    print(f"[أخبار] تعذر الاتصال بـ CryptoPanic لـ {symbol}")
    return []


def build_opportunity(symbol: str, mint: str, category: str) -> Optional[Opportunity]:
    opp = tr.fetch_real_opportunity(mint)
    if opp is None:
        return None
    opp.symbol = symbol
    opp.category = category
    opp.news = fetch_news(symbol)
    return opp



# ============================================================
# سعر مراقبة المراكز المفتوحة عندما تُرفض بيانات أعمق مجمّع
# ============================================================

MONITOR_MIN_LIQUIDITY = 50_000.0


def _num(value) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def pick_monitor_price(pairs: List[dict], mint: str) -> Optional[float]:
    """سعر أنشط مجمّع (حجم 24 ساعة) تداول خلال الساعة الأخيرة وسيولته كافية.

    يُستخدم فقط لفحص وقف الخسارة لمركز مفتوح عندما تتعذر بيانات القرار (أعمق مجمّع خامل).
    None إن لم يوجد مجمّع حديث: لا نفحص الوقف بسعر قديم.
    """
    best = None
    for pair in tr.consistent_price_pairs(pairs, mint):
        if pair.get("chainId") != "solana" or (pair.get("baseToken") or {}).get("address") != mint:
            continue
        price = _num(pair.get("priceUsd"))
        liquidity = _num((pair.get("liquidity") or {}).get("usd")) or 0.0
        volume = _num((pair.get("volume") or {}).get("h24")) or 0.0
        hour = (pair.get("txns") or {}).get("h1") or {}
        trades = (_num(hour.get("buys")) or 0) + (_num(hour.get("sells")) or 0)
        if price and price > 0 and liquidity >= MONITOR_MIN_LIQUIDITY and trades > 0:
            if best is None or volume > best[0]:
                best = (volume, price)
    return best[1] if best else None


def deepest_pool_idle(mint: str) -> Optional[bool]:
    """هل أعمق مجمّع Solana (الذي يختار سعره fetch_real_opportunity) بلا أي صفقة خلال الساعة الأخيرة؟

    يقرأ الأزواج المحفوظة من نفس الطلب، فلا طلب إضافي. None إن لم تتوفر الأزواج: لا نعرف.
    وجود volume.m5 لا يعني أن المجمّع نشط؛ قد يبقى الحقل موجوداً بقيمة قديمة أو صفر.
    """
    pairs = getattr(tr, "LAST_DEX_PAIRS", {}).get(mint)
    if not pairs:
        return None
    try:
        pair = max(pairs, key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0))
    except (TypeError, ValueError):
        return None
    hour = (pair.get("txns") or {}).get("h1")
    if not isinstance(hour, dict):
        return None                      # لا بيانات تداول للساعة: لا نحكم بأنه خامل
    counts = [_num(hour.get("buys")), _num(hour.get("sells"))]
    if any(n is not None and n > 0 for n in counts):
        return False
    return True if counts == [0, 0] else None      # عدد ناقص أو تالف ليس دليلاً على الخمول


def monitor_open_position(room: ChiefOrchestrator, symbol: str, mint: str):
    """يمرر سعراً حديثاً من مجمّع نشط إلى فحص الوقف. لا يفتح أي مركز ولا يقيّم دخولاً."""
    data = tr._http_json(tr.DEXSCREENER_URL + mint) or {}
    price = pick_monitor_price(data.get("pairs") or [], mint)
    if price is None:
        print(f"[{symbol}] مركز مفتوح ولا سعر حديث لفحص الوقف؛ سيُعاد الفحص في الدورة القادمة.")
        return None
    closed = room.executor.on_price(symbol, price)
    if closed is not None:
        log_closed_trade(closed)
    else:
        closed = apply_trend_exit(room, symbol)     # السعر حُدّث للتو
    pos = room.portfolio.positions.get(symbol)
    if pos is not None:
        print(f"[{symbol}] مراقبة المركز القائم بسعر مجمّع نشط {price:.8g} | "
              f"الدخول {pos.entry:.8g} | الوقف {pos.stop:.8g}")
    return closed



# ============================================================
# قاعدة الاتجاه: آخر إغلاق ساعة مكتمل مقابل متوسط 720 ساعة
# ============================================================

TREND_PAIRS = {"SOL": "SOLUSDT", "JUP": "JUPUSDT"}
TREND_KLINES_URL = "https://data-api.binance.vision/api/v3/klines"
TREND_KLINES_LIMIT = 1000  # أقصى ما تعيده Binance في طلب واحد، ومنه شمعة الساعة الحالية
_TREND_CACHE: dict = {}   # (symbol، النافذة) -> (ساعة آخر إغلاق مكتمل، الحالة)


def trend_state(symbol: str, now: Optional[float] = None, window: int = 720) -> Optional[str]:
    """'above' أو 'below' أو 'flat' مقابل متوسط window ساعة، من شموع الساعة المكتملة فقط. None إن تعذرت البيانات.

    لا دخول جديد إلا عند 'above'. الخروج من مركز مفتوح عند 'below' فقط.
    """
    pair = TREND_PAIRS.get(symbol)
    if pair is None:
        return None
    if not 1 <= window < TREND_KLINES_LIMIT:
        print(f"[اتجاه] trend_window_hours={window} خارج المدى المدعوم (1 إلى {TREND_KLINES_LIMIT - 1})")
        return None
    now = time.time() if now is None else now
    hour = int(now) // 3600
    cached = _TREND_CACHE.get((symbol, window))
    if cached and cached[0] == hour:
        return cached[1]
    rows = tr._http_json(f"{TREND_KLINES_URL}?symbol={pair}&interval=1h&limit={TREND_KLINES_LIMIT}")
    if not isinstance(rows, list):
        return None
    closes = []
    now_ms = now * 1000
    try:
        for k in rows:
            if int(k[6]) >= now_ms:
                continue          # شمعة الساعة الحالية لم تُغلق بعد
            close = float(k[4])
            if not (close > 0) or close != close or close == float("inf"):
                return None
            closes.append(close)
    except (TypeError, ValueError, IndexError):
        return None
    if len(closes) < window:
        return None
    avg = sum(closes[-window:]) / window
    last = closes[-1]
    state = "above" if last > avg else "below" if last < avg else "flat"
    _TREND_CACHE[(symbol, window)] = (hour, state)
    return state


def trend_ok(symbol: str, cfg: TradingConfig) -> Optional[bool]:
    """إشارة الدخول التي ينتظرها evaluate: None تعني أن البيانات غير متاحة."""
    state = trend_state(symbol, window=cfg.trend_window_hours)
    return None if state is None else state == "above"


def _trend_enabled(room) -> bool:
    return bool(getattr(room.cfg, "trend_rule", False))


def apply_trend_exit(room: ChiefOrchestrator, symbol: str):
    """يغلق مركزاً مفتوحاً إذا نزل آخر إغلاق ساعة تحت متوسط 720 ساعة. لا يفتح مراكز."""
    if not _trend_enabled(room) or symbol not in room.portfolio.positions:
        return None
    window = room.cfg.trend_window_hours
    if trend_state(symbol, window=window) != "below":
        return None
    pos = room.portfolio.positions[symbol]
    price = pos.last_price
    closed = room.executor.close_position(symbol, price, f"خروج اتجاه: إغلاق الساعة تحت متوسط {window} ساعة")
    log_closed_trade(closed)
    print(f"[{symbol}] خروج اتجاه: آخر إغلاق ساعة تحت متوسط {window} ساعة.")
    return closed

# ============================================================
# الفحص
# ============================================================

def scan_once(room: ChiefOrchestrator) -> None:
    print("=" * 56)
    if room.cfg.paper_mode:
        print("وضع المحاكاة فقط: أسعار حقيقية للقراءة، بدون أي أمر تنفيذ")
    else:
        print("⚠️ تداول حقيقي: قد تُنفَّذ أوامر شراء وبيع بأموال حقيقية")
    print("وقت التشغيل (UTC):", now_iso())
    print("Helius:", "مفعّل" if KEYS.get("HELIUS_API_KEY") else "غير مضبوط",
          "| CryptoPanic:", "مفعّل" if KEYS.get("CRYPTOPANIC_TOKEN") else "غير مضبوط")
    kind = "مركز المحاكاة" if room.cfg.paper_mode else "المركز الحقيقي"
    for symbol, mint, category in WATCHLIST:
        try:
            _scan_symbol(room, symbol, mint, category, kind)
        except Exception as exc:  # noqa: BLE001 - خطأ عملة واحدة لا يمنع فحص وقف بقية المراكز
            print(f"[{symbol}] خطأ في فحص هذه العملة: {type(exc).__name__}: {tr.redact_secrets(str(exc))}")
            # إن بقي مركز مفتوحاً (مثلاً فشل البيع) أعد فحص وقفه بسعر مجمّع نشط في الدورة نفسها.
            if symbol in room.portfolio.positions:
                try:
                    monitor_open_position(room, symbol, mint)
                except Exception as exc2:  # noqa: BLE001
                    print(f"[{symbol}] تعذرت إعادة فحص الوقف: {type(exc2).__name__}: "
                          f"{tr.redact_secrets(str(exc2))}")


def _scan_symbol(room: ChiefOrchestrator, symbol: str, mint: str, category: str, kind: str) -> None:
    opp = build_opportunity(symbol, mint, category)
    if opp is None:
        # بيانات القرار ناقصة (غالباً أعمق مجمّع خامل). المركز المفتوح يبقى مراقباً بسعر حديث.
        if symbol in room.portfolio.positions:
            monitor_open_position(room, symbol, mint)
        else:
            print(f"[{symbol}] تعذر جلب البيانات")
        return
    log_price(symbol, opp.price)
    # مرّر كل سعر جديد إلى محرك المحاكاة لمراقبة الوقف والتأمين.
    if symbol in room.portfolio.positions and deepest_pool_idle(mint):
        # أعمق مجمّع بلا تداول خلال الساعة وإن بلّغ عن m5: سعره قديم. افحص الوقف بسعر مجمّع نشط فقط.
        print(f"[{symbol}] أعمق مجمّع خامل (لا صفقات خلال الساعة)؛ فحص وقف المركز بسعر مجمّع نشط.")
        # بلا سعر حديث لا خروج اتجاه أيضاً: كان سيُسجَّل بسعر قديم. يُعاد الفحص في الدورة القادمة.
        monitor_open_position(room, symbol, mint)
        if symbol in room.portfolio.positions:
            pos = room.portfolio.positions[symbol]
            print(f"[{symbol}] مراقبة {kind} القائم | الدخول {pos.entry:.8g} | "
                  f"آخر سعر {pos.last_price:.8g} | الوقف {pos.stop:.8g}")
        return
    closed_trade = room.executor.on_price(symbol, opp.price)
    if closed_trade is not None:
        log_closed_trade(closed_trade)
    elif symbol in room.portfolio.positions:
        trend_closed = apply_trend_exit(room, symbol)
        if trend_closed is not None:
            closed_trade = trend_closed
    print(f"\n### {symbol} @ {opp.price:.6g} | سيولة ${opp.liquidity_usd:,.0f} | "
          f"انزلاق {round(opp.sell_slippage_pct, 2) if opp.sell_slippage_pct is not None else '؟'}% | "
          f"top10 {opp.top10_pct if opp.top10_pct is not None else '؟'}%")

    # لا تفتح مركزاً ثانياً للرمز نفسه، ولا تعاود الدخول في دورة إغلاق المركز.
    if closed_trade is not None:
        print(f"[{symbol}] أُغلق {kind} في هذه الدورة؛ تم تخطي إعادة الدخول.")
        return
    if symbol in room.portfolio.positions:
        pos = room.portfolio.positions[symbol]
        print(f"[{symbol}] مراقبة {kind} القائم | الدخول {pos.entry:.8g} | "
              f"آخر سعر {pos.last_price:.8g} | الوقف {pos.stop:.8g}")
        return

    if _trend_enabled(room):
        decision = room.evaluate(opp, trend_ok=trend_ok(symbol, room.cfg))
    else:
        decision = room.evaluate(opp)
    log_decision(opp, decision)
    print(f"أخبار: {len(opp.news)} | النتيجة: {decision.action} | الدرجة {decision.weighted_score}")


def main(argv: List[str]) -> None:
    cfg = TradingConfig()
    cfg.paper_mode = True          # مفروض دائماً
    room = ChiefOrchestrator(cfg, Notifier())

    if len(argv) >= 2 and argv[0] == "--loop":
        interval = max(60, int(argv[1]))
        while not tr.emergency_stop_active():
            scan_once(room)
            time.sleep(interval)
        print("إيقاف طارئ: STOP.txt موجود")
    else:
        scan_once(room)


if __name__ == "__main__":
    main(sys.argv[1:])
