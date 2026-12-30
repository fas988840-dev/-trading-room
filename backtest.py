# -*- coding: utf-8 -*-
"""
backtest.py
اختبار قواعد الغرفة على أسعار تاريخية حقيقية. قراءة فقط: لا محفظة، لا مفاتيح، لا أوامر.

ما يُختبر:
قاعدة الاتجاه (المستخدمة حالياً، TradingConfig.trend_rule):
- الدخول إذا كان آخر إغلاق ساعة فوق متوسط trend_window_hours، والخروج إذا نزل تحته، مع الوقف الأولي فقط.

القواعد السابقة (للمقارنة):
- الدخول: درجة وكيل التحليل الفني (TechnicalAnalyst) على إغلاقات الساعة >= الحد.
- الخروج: قواعد ExecutionEngine نفسها (وقف أولي، تأمين، وقف متحرك) بفحص السعر كل 5 دقائق.
- التكلفة: نسبة تُخصم عند الشراء وعند البيع (رسوم المبادلة + الانزلاق + إكرامية Jito).

ما لا يُختبر (لا توجد له بيانات تاريخية هنا): الحيتان، الأخبار، ونسبة الحجم إلى السيولة.
فالنتيجة تخص الجزء الفني وإدارة الصفقة، لا الدرجة المركبة للغرفة كاملة.

فروق عن الغرفة: يسمح بإعادة الدخول في العملة نفسها (الغرفة تدخل كل عملة مرة واحدة في الجلسة)،
ويفترض استثمار كامل المبلغ في كل صفقة حتى تصح المقارنة مع الاحتفاظ بالعملة.

التشغيل:
    python backtest.py [--days 730]
"""

from __future__ import annotations

import bisect
import csv
import os
import random
import sys
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

import trading_room as tr

KLINES_URL = "https://data-api.binance.vision/api/v3/klines"   # بيانات سوق عامة بلا مفتاح
PAIRS = {"SOL": "SOLUSDT", "JUP": "JUPUSDT"}
STEP = 300                    # شمعة 5 دقائق = مدة --loop الافتراضية
HOUR = 3600
ENTRY_SCORE = 65.0            # ثُبّت قبل رؤية النتائج: حد دخول الغرفة نفسه
COST_PCT = 0.3                # % لكل جهة
HISTORY = 11                  # عدد الإغلاقات التي يقرؤها وكيل التحليل الفني
RANDOM_RUNS = 500
CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "backtest_data")


@dataclass
class Candles:
    """شموع 5 دقائق مرتبة: وقت الفتح (ثوانٍ)، سعر الفتح، سعر الإغلاق."""
    time: List[int]
    open: List[float]
    close: List[float]


@dataclass
class Trade:
    entry_i: int
    exit_i: int
    entry: float
    exit: float
    reason: str
    net: float                # العائد بعد التكلفة (0.01 = 1%)


# ============================================================
# البيانات
# ============================================================

def download(symbol: str, days: int, now: Optional[float] = None) -> Candles:
    end = int(now or time.time()) // STEP * STEP
    start = end - days * 86400
    path = os.path.join(CACHE_DIR, f"{symbol}_{start // 86400}_{days}.csv")
    if os.path.exists(path):
        with open(path, newline="", encoding="utf-8") as fh:
            rows = [(int(t), float(o), float(c)) for t, o, c in csv.reader(fh)]
    else:
        print(f"تنزيل أسعار {symbol} (أول مرة فقط، وقد يستغرق دقائق)...")
        rows, cursor = [], start
        while cursor < end:
            page = tr._http_json(f"{KLINES_URL}?symbol={PAIRS[symbol]}&interval=5m&limit=1000"
                                 f"&startTime={cursor * 1000}&endTime={end * 1000 - 1}")
            if page is None:
                raise RuntimeError(f"تعذر تنزيل أسعار {symbol}")
            if not page:
                break
            rows += [(int(k[0]) // 1000, float(k[1]), float(k[4])) for k in page]
            cursor = rows[-1][0] + STEP
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(path + ".tmp", "w", newline="", encoding="utf-8") as fh:
            csv.writer(fh).writerows(rows)
        os.replace(path + ".tmp", path)
    if not rows:
        raise RuntimeError(f"لا توجد أسعار لـ {symbol}")
    return Candles([r[0] for r in rows], [r[1] for r in rows], [r[2] for r in rows])


# ============================================================
# القواعد
# ============================================================

def hourly_scores(c: Candles, cfg: tr.TradingConfig) -> Dict[int, float]:
    """{فهرس أول شمعة بعد إغلاق الساعة: الدرجة}. تستخدم إغلاقات سابقة لتلك الشمعة فقط."""
    analyst = tr.TechnicalAnalyst(cfg)
    closes: List[Tuple[int, float]] = []
    scores: Dict[int, float] = {}
    for i in range(1, len(c.time)):
        hour, previous = c.time[i] // HOUR, c.time[i - 1] // HOUR
        if hour == previous:
            continue
        closes.append((previous, c.close[i - 1]))
        recent = closes[-HISTORY:]
        # نافذة بلا فجوات، والدخول في الساعة التالية مباشرة
        if len(recent) == HISTORY and recent[-1][0] - recent[0][0] == HISTORY - 1 and hour == previous + 1:
            opp = tr.Opportunity("X", "main", recent[-1][1], 0.0, 0.0, True, True, [], [],
                                 [p for _, p in recent])
            scores[i] = analyst.analyze(opp, {}).score
    return scores


def find_exit(c: Candles, entry_i: int, cfg: tr.TradingConfig) -> Tuple[int, str]:
    """يطبق قواعد ExecutionEngine.on_price (بلا رافعة) على كل إغلاق 5 دقائق بعد الدخول."""
    entry = peak = c.open[entry_i]
    stop, secured = entry * (1 - cfg.initial_stop_pct), False
    for i in range(entry_i, len(c.close)):
        price = c.close[i]
        peak = max(peak, price)
        if (price - entry) / entry >= cfg.breakeven_trigger_pct:
            secured = True
        if secured:
            stop = max(stop, entry, peak * (1 - cfg.trail_pct))
        if price <= stop:
            return i, "وقف متحرك" if secured else "وقف خسارة أولي"
    return len(c.close) - 1, "نهاية الفترة"


def hourly_trend(c: Candles, window: int) -> Dict[int, bool]:
    """{فهرس أول شمعة بعد إغلاق الساعة: هل الإغلاق فوق متوسط آخر window ساعة؟} كما في live_feed.trend_state."""
    closes: List[float] = []
    total, trend = 0.0, {}
    for i in range(1, len(c.time)):
        hour, previous = c.time[i] // HOUR, c.time[i - 1] // HOUR
        if hour == previous:
            continue
        closes.append(c.close[i - 1])
        total += closes[-1] - (closes[-window - 1] if len(closes) > window else 0.0)
        if len(closes) >= window and hour == previous + 1:
            average = total / window
            if closes[-1] != average:                 # عند التساوي لا دخول ولا خروج
                trend[i] = closes[-1] > average
    return trend


def find_trend_exit(c: Candles, entry_i: int, cfg: tr.TradingConfig, trend: Dict[int, bool]) -> Tuple[int, str]:
    """الوقف الأولي عند كل إغلاق 5 دقائق، وخروج الاتجاه في أول فحص بعد إغلاق ساعة تحت المتوسط."""
    stop = c.open[entry_i] * (1 - cfg.initial_stop_pct)
    for i in range(entry_i, len(c.close)):
        if c.close[i] <= stop:
            return i, "وقف خسارة أولي"
        if trend.get(i) is False:
            return i, "خروج اتجاه"
    return len(c.close) - 1, "نهاية الفترة"


def run(c: Candles, wants_entry: Callable[[int], bool], points: List[int], cfg: tr.TradingConfig,
        cost_pct: float, exits: Dict[int, Tuple[int, str]],
        exit_rule: Optional[Callable[[int], Tuple[int, str]]] = None) -> List[Trade]:
    """مركز واحد في كل وقت؛ الدخول بسعر فتح الشمعة التالية للإشارة."""
    trades, free_from, cost = [], 0, cost_pct / 100
    for i in points:
        if i < free_from or not wants_entry(i):
            continue
        if i not in exits:
            exits[i] = exit_rule(i) if exit_rule else find_exit(c, i, cfg)
        j, reason = exits[i]
        entry, out = c.open[i], c.close[j]
        trades.append(Trade(i, j, entry, out, reason, out * (1 - cost) / (entry * (1 + cost)) - 1))
        free_from = j + 1
    return trades


# ============================================================
# القياس
# ============================================================

def compound(returns: List[float]) -> float:
    total = 1.0
    for r in returns:
        total *= 1 + r
    return total - 1


def max_drawdown(c: Candles, trades: List[Trade]) -> float:
    """أكبر هبوط من قمة، محسوباً على كل شمعة أثناء الصفقات."""
    equity = peak = 1.0
    worst = 0.0
    for t in trades:
        for i in range(t.entry_i, t.exit_i + 1):
            value = equity * c.close[i] / t.entry
            peak = max(peak, value)
            worst = min(worst, value / peak - 1)
        equity *= 1 + t.net
        worst = min(worst, equity / peak - 1)
    return worst


def hold(c: Candles, cost_pct: float) -> Trade:
    cost, last = cost_pct / 100, len(c.close) - 1
    return Trade(0, last, c.open[0], c.close[last], "احتفاظ",
                 c.close[last] * (1 - cost) / (c.open[0] * (1 + cost)) - 1)


def mean_interval(returns: List[float], rng: random.Random, runs: int = 2000) -> Tuple[float, float]:
    """مجال ثقة 95% لمتوسط عائد الصفقة (bootstrap)."""
    n = len(returns)
    means = sorted(sum(rng.choices(returns, k=n)) / n for _ in range(runs))
    return means[int(runs * 0.025)], means[int(runs * 0.975)]


def in_sol(c: Candles, sol: Candles, trades: List[Trade]) -> List[float]:
    """عوائد الصفقات مقومة بـ SOL، لأن الشراء الحقيقي يُدفع من رصيد SOL."""
    def price(t: int) -> float:
        return sol.close[max(0, bisect.bisect_right(sol.time, t) - 1)]
    return [(1 + t.net) * price(c.time[t.entry_i]) / price(c.time[t.exit_i]) - 1 for t in trades]


def pct(x: float) -> str:
    return f"{x * 100:+.1f}%"


VALIDATION_FROM = 1777507200      # 2026-04-30 UTC: قاعدة الاتجاه اختيرت على ما قبله فقط


def report_trend(symbol: str, c: Candles, sol: Optional[Candles], cfg: tr.TradingConfig) -> None:
    """القاعدة التي تتداول بها الغرفة فعلاً."""
    trend = hourly_trend(c, cfg.trend_window_hours)
    points, exits = sorted(trend), {}
    rule = lambda i: find_trend_exit(c, i, cfg, trend)
    trades = run(c, lambda i: trend[i], points, cfg, COST_PCT, exits, rule)
    print("-" * 60)
    print(f"{symbol} | قاعدة الاتجاه {cfg.trend_window_hours} ساعة (المستخدمة حالياً)")
    if not trades:
        print("لا صفقات")
        return
    returns = [t.net for t in trades]
    print(f"   {pct(compound(returns))} | أكبر هبوط {pct(max_drawdown(c, trades))} | صفقات {len(trades)} | "
          f"رابحة {sum(r > 0 for r in returns) / len(returns) * 100:.0f}% | متوسط الصفقة {pct(sum(returns) / len(returns))}")
    if sol is not None:
        print(f"   مقوّمة بـ SOL: {pct(compound(in_sol(c, sol, trades)))} (الاحتفاظ بـ SOL = 0%)")
    free = compound([t.net for t in run(c, lambda i: trend[i], points, cfg, 0.0, exits, rule)])
    print(f"   بلا أي تكلفة: {pct(free)}")
    cut = bisect.bisect_left(c.time, VALIDATION_FROM)
    if 0 < cut < len(c.time) - 1:
        late = Candles(c.time[cut:], c.open[cut:], c.close[cut:])
        after = [t.net for t in trades if t.entry_i >= cut]
        print(f"   بعد 2026-04-30 (لم تُستخدم في الاختيار): {pct(compound(after))} ({len(after)} صفقة) | "
              f"الاحتفاظ {pct(hold(late, COST_PCT).net)}")


def report(symbol: str, c: Candles, sol: Optional[Candles], cfg: tr.TradingConfig) -> None:
    rng = random.Random(7)
    scores = hourly_scores(c, cfg)
    points, exits = sorted(scores), {}
    trades = run(c, lambda i: scores[i] >= ENTRY_SCORE, points, cfg, COST_PCT, exits)
    span = (c.time[-1] - c.time[0]) // STEP + 1
    day = lambda t: time.strftime("%Y-%m-%d", time.gmtime(t))
    print("=" * 60)
    print(f"{symbol} | {day(c.time[0])} إلى {day(c.time[-1])} | شموع ناقصة: {span - len(c.time)}")
    h = hold(c, COST_PCT)
    print(f"الاحتفاظ بالعملة: {pct(h.net)} | أكبر هبوط {pct(max_drawdown(c, [h]))}")
    if not trades:
        print(f"لا صفقات عند حد {ENTRY_SCORE:.0f}")
        return
    returns = [t.net for t in trades]
    total = compound(returns)
    wins = [r for r in returns if r > 0]
    low, high = mean_interval(returns, rng)
    busy = sum(t.exit_i - t.entry_i + 1 for t in trades) / len(c.time)
    print(f"القواعد السابقة (حد {ENTRY_SCORE:.0f}، تكلفة {COST_PCT}% لكل جهة): {pct(total)} | "
          f"أكبر هبوط {pct(max_drawdown(c, trades))}")
    print(f"   صفقات {len(trades)} | رابحة {len(wins) / len(trades) * 100:.0f}% | داخل السوق {busy * 100:.0f}% من الوقت")
    print(f"   متوسط الصفقة {pct(sum(returns) / len(returns))} (مجال 95%: {pct(low)} إلى {pct(high)}) | "
          f"أسوأ صفقة {pct(min(returns))}")
    if sol is not None:
        sol_part = compound(in_sol(c, sol, trades))
        print(f"   مقوّمة بـ SOL: {pct(sol_part)} (الاحتفاظ بـ SOL = 0%)")

    # دخول عشوائي بالخروج والتكلفة نفسيهما وبمعدل الدخول نفسه: هل لإشارة الدخول فائدة؟
    held = [False] * len(c.time)
    for t in trades:
        held[t.entry_i + 1:t.exit_i + 1] = [True] * (t.exit_i - t.entry_i)
    rate = len(trades) / max(1, sum(not held[i] for i in points))
    randoms = sorted(compound([t.net for t in run(c, lambda i: rng.random() < rate, points, cfg, COST_PCT, exits)])
                     for _ in range(RANDOM_RUNS))
    beaten = sum(r < total for r in randoms) / RANDOM_RUNS
    print(f"دخول عشوائي ({RANDOM_RUNS} مرة): الوسيط {pct(randoms[RANDOM_RUNS // 2])} | "
          f"القواعد تفوقت على {beaten * 100:.0f}% منها")

    middle = c.time[0] + (c.time[-1] - c.time[0]) // 2
    halves = [compound([t.net for t in trades if (c.time[t.entry_i] < middle) == first]) for first in (True, False)]
    print(f"النصف الأول {pct(halves[0])} | النصف الثاني {pct(halves[1])}")

    print("الحساسية (للاطلاع، لا لاختيار الأفضل):")
    for threshold in (60.0, 65.0, 70.0, 75.0):
        cells = []
        for cost in (0.0, 0.3, 1.0):
            r = [t.net for t in run(c, lambda i: scores[i] >= threshold, points, cfg, cost, exits)]
            cells.append(f"تكلفة {cost}%: {pct(compound(r))} ({len(r)})")
        print(f"   حد {threshold:.0f} | " + " | ".join(cells))


def main(argv: List[str]) -> int:
    days = 730
    if argv:
        if len(argv) != 2 or argv[0] != "--days" or not argv[1].isdigit() or not int(argv[1]):
            print("الاستخدام: python backtest.py [--days عدد]")
            return 2
        days = int(argv[1])
    cfg = tr.TradingConfig()
    data = {symbol: download(symbol, days) for symbol in PAIRS}
    print("اختبار تاريخي: الجزء الفني وإدارة الصفقة فقط، بلا حيتان ولا أخبار ولا نسبة سيولة")
    for symbol, candles in data.items():
        sol = None if symbol == "SOL" else data["SOL"]
        report(symbol, candles, sol, cfg)
        report_trend(symbol, candles, sol, cfg)
    print("=" * 60)
    print("الأداء السابق لا يضمن المستقبل، وأسعار Binance قد تختلف قليلاً عن Jupiter.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
