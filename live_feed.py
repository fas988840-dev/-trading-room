# -*- coding: utf-8 -*-
"""
live_feed.py  (الإصدار 2)
قراءة أسعار وبيانات حقيقية للقراءة فقط وتمريرها إلى غرفة trading_room.py.

- وضع المحاكاة فقط: لا يرسل أي أمر شراء أو بيع، ولا يتصل بأي محفظة.
- لا يحتوي مفاتيح ولا كلمات سر.
- يستخدم فحوصات الأمان الجديدة: صلاحيات mint/freeze، امتدادات Token-2022،
  انزلاق البيع عبر Jupiter، وأكبر 10 حاملين (إذا ضبطت SOLANA_RPC_URL).
- بيانات الحيتان والأخبار غير متصلة، لذلك تبقى قراراتها محايدة (لا دخول غالباً).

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

try:
    HERE = os.path.dirname(os.path.abspath(__file__))
except NameError:
    HERE = os.getcwd()

PRICE_LOG = os.path.join(HERE, "price_history.csv")
DECISION_LOG = os.path.join(HERE, "decisions_v2.csv")   # ملف جديد حتى لا يختلف ترتيب الأعمدة
PRICE_FIELDS = ["time", "symbol", "price"]
DECISION_FIELDS = ["time", "symbol", "action", "score", "reason", "price",
                   "liquidity_usd", "top10_pct", "sell_slippage_pct", "data_source"]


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


# ============================================================
# بناء الفرصة من بيانات حقيقية (يعيد استخدام دوال trading_room)
# ============================================================

def build_opportunity(symbol: str, mint: str, category: str) -> Optional[Opportunity]:
    opp = tr.fetch_real_opportunity(mint)
    if opp is None:
        return None
    opp.symbol = symbol
    opp.category = category
    return opp


# ============================================================
# الفحص
# ============================================================

def scan_once(room: ChiefOrchestrator) -> None:
    print("=" * 56)
    print("وضع المحاكاة فقط: أسعار حقيقية للقراءة، بدون أي أمر تنفيذ")
    print("وقت التشغيل (UTC):", now_iso())
    for symbol, mint, category in WATCHLIST:
        opp = build_opportunity(symbol, mint, category)
        if opp is None:
            print(f"[{symbol}] تعذر جلب البيانات")
            continue
        log_price(symbol, opp.price)
        print(f"\n### {symbol} @ {opp.price:.6g} | سيولة ${opp.liquidity_usd:,.0f} | "
              f"انزلاق {opp.sell_slippage_pct if opp.sell_slippage_pct is not None else '؟'}% | "
              f"top10 {opp.top10_pct if opp.top10_pct is not None else '؟'}%")
        decision = room.evaluate(opp)
        log_decision(opp, decision)
        print(f"النتيجة: {decision.action} | الدرجة {decision.weighted_score}")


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
