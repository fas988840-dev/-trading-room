# -*- coding: utf-8 -*-
"""
dashboard.py
لوحة متابعة محلية: أسعار، قرارات المحاكاة وأسبابها، صفقات الحيتان.

- عرض ومحاكاة فقط: لا مفتاح محفظة، لا إيداع (paper_mode مفروض). أزرار التشغيل والإلغاء تتحكم بعملية run_live.py المنفصلة.
- صفحة واحدة محلية بلا موارد خارجية. لا تُرفع بياناتك إلى أي مكان.

التشغيل:
    python dashboard.py              يبني dashboard.html من السجلات الموجودة ثم يخرج
    python dashboard.py --loop 300   يفحص الأسعار والحيتان كل 300 ثانية (الحد الأدنى 60) ويحدّث اللوحة
                                     على http://127.0.0.1:8765 (من هذا الجهاز فقط). الإيقاف Ctrl+C
"""

from __future__ import annotations

import csv
import http.server
import os
import re
import statistics
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Dict, List, Optional

import live_guard
import live_feed          # أولاً: يقرأ keys.txt ويضبط SOLANA_RPC_URL
import trading_room as tr
import whale_feed

OUT_FILE = os.path.join(live_feed.HERE, "dashboard.html")
DISPLAY_LOG = os.path.join(live_feed.HERE, "dashboard_prices.csv")   # أسعار للعرض فقط، لا يقرؤها أي قرار
DISPLAY_MIN_LIQUIDITY = 50_000.0
PORT = 8765
STOP_FILE = os.path.join(live_feed.HERE, tr.STOP_FILE_NAME)          # نفس الملف الذي يقرؤه emergency_stop_active
INTENT_FILE = os.path.join(live_feed.HERE, "live_start_intent.txt")   # تسجيل نية فقط؛ لا يشغّل شيئاً
LIVE_COMMAND = "python run_live.py --i-understand --loop 300"
CHART_DAYS = 7
MAX_POINTS = 600
AGENT_NAMES = {"whale": "الحيتان", "meme": "الحجم والزخم", "news": "الأخبار", "technical": "التحليل الفني",
               "leverage": "الرافعة", "portfolio": "حجم الصفقة", "risk": "المخاطر"}
SIGNATURE_RE = re.compile(r"[1-9A-HJ-NP-Za-km-z]{64,90}")


# ============================================================
# قراءة السجلات
# ============================================================

def read_csv(path: str) -> List[dict]:
    """صفوف السجل من الأقدم إلى الأحدث؛ الصفوف التالفة تُتخطى."""
    if not os.path.exists(path):
        return []
    rows = []
    with open(path, newline="", encoding="utf-8", errors="replace") as fh:
        for row in csv.DictReader(fh):
            row["when"] = parse_time(row.get("time"))
            if row["when"]:
                rows.append(row)
    return rows


def parse_time(text: Optional[str]) -> Optional[datetime]:
    try:
        when = datetime.fromisoformat(text or "")
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def number(text) -> Optional[float]:
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if tr.math.isfinite(value) else None


# ============================================================
# سعر العرض (مستقل عن بيانات القرار)
# ============================================================

def pick_display_price(pairs: List[dict], mint: str) -> Optional[float]:
    """سعر أنشط مجمّع (حجم 24 ساعة) تداول خلال الساعة الأخيرة وسيولته كافية.

    القرار يعتمد أعمق مجمّع، وقد يكون خاملاً فيتأخر سعره ويُرفض. هنا نحتاج سعراً حديثاً للعرض فقط.
    None إن لم يوجد مجمّع مناسب: فراغ في الرسم أصدق من سعر قديم.
    """
    best = None
    for pair in tr.consistent_price_pairs(pairs, mint):
        if pair.get("chainId") != "solana" or (pair.get("baseToken") or {}).get("address") != mint:
            continue
        price = number(pair.get("priceUsd"))
        liquidity = number((pair.get("liquidity") or {}).get("usd")) or 0.0
        volume = number((pair.get("volume") or {}).get("h24")) or 0.0
        hour = (pair.get("txns") or {}).get("h1") or {}
        trades = (number(hour.get("buys")) or 0) + (number(hour.get("sells")) or 0)
        if price and price > 0 and liquidity >= DISPLAY_MIN_LIQUIDITY and trades > 0:
            if best is None or volume > best[0]:
                best = (volume, price)
    return best[1] if best else None


def record_display_prices() -> None:
    for symbol, mint, _category in live_feed.WATCHLIST:
        data = tr._http_json(tr.DEXSCREENER_URL + mint) or {}
        price = pick_display_price(data.get("pairs") or [], mint)
        if price is None:
            print(f"[لوحة] لا سعر حديث لعرض {symbol}")
            continue
        live_feed.append_csv(DISPLAY_LOG, live_feed.PRICE_FIELDS,
                             {"time": live_feed.now_iso(), "symbol": symbol, "price": price})


# ============================================================
# أجزاء الصفحة (كل نص من السجلات يمر عبر escape)
# ============================================================

def ltr(text) -> str:
    return f'<bdi dir="ltr">{escape(str(text))}</bdi>'


def clock(when: datetime) -> str:
    return ltr(when.astimezone().strftime("%m-%d %H:%M"))


def price_text(value: Optional[float]) -> str:
    return "—" if value is None else f"${value:,.2f}" if value >= 1 else f"${value:.4g}"


def table(headers: List[str], rows: List[List[str]], empty: str) -> str:
    if not rows:
        return f'<p class="empty">{escape(empty)}</p>'
    head = "".join(f"<th scope=\"col\">{escape(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f'<div class="scroll"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def tile(label: str, value: str, note: str = "") -> str:
    return (f'<div class="tile"><div class="label">{escape(label)}</div><div class="value">{value}</div>'
            f'<div class="note">{note}</div></div>')


def price_chart(symbol: str, rows: List[dict]) -> str:
    """خط سعر واحد لكل عملة (لا محوران في رسم واحد)."""
    points = [(r["when"].timestamp(), number(r.get("price"))) for r in rows if r.get("symbol") == symbol]
    points = [p for p in points if p[1] is not None and p[1] > 0]
    # إخفاء القفزات الشاذة من رسم SOL وJUP فقط؛ يبقى السجل الأصلي محفوظاً.
    excluded_times = set()
    if symbol in ("SOL", "JUP") and len(points) >= 5:
        kept = []
        pending = []
        initial = statistics.median(v for _, v in points[:5])

        def differs(value, center):
            return value > center * 10 or value < center / 10

        for point in points:
            center = statistics.median(v for _, v in kept[-5:]) if kept else initial
            if differs(point[1], center):
                if pending and differs(point[1], statistics.median(v for _, v in pending)):
                    excluded_times.update(t for t, _ in pending)
                    pending = []
                pending.append(point)
                # خمس قراءات متتالية متوافقة قد تعني تغيّر المستوى فعلاً.
                if len(pending) >= 5:
                    kept.extend(pending)
                    pending = []
            else:
                excluded_times.update(t for t, _ in pending)
                pending = []
                kept.append(point)
        excluded_times.update(t for t, _ in pending)
        points = kept
    excluded = len(excluded_times)
    title = f'<h2>{escape(symbol)}</h2>'
    if len(points) < 2:
        return f'<section class="card">{title}<p class="empty">يظهر الرسم بعد فحصين ناجحين.</p></section>'
    if len(points) > MAX_POINTS:
        step = -(-len(points) // MAX_POINTS)
        points = points[::-1][::step][::-1]          # نحافظ على أحدث نقطة
    width, height, top, bottom = 600, 190, 12, 168
    t0, t1 = points[0][0], points[-1][0]
    low, high = min(p for _, p in points), max(p for _, p in points)
    pad = (high - low) * 0.08 or high * 0.01
    low, high = low - pad, high + pad
    xy = [(6 + (t - t0) / ((t1 - t0) or 1) * 520, bottom - (p - low) / (high - low) * (bottom - top))
          for t, p in points]
    gap = max(900.0, 3 * statistics.median(b[0] - a[0] for a, b in zip(points, points[1:])))
    path = " ".join(
        f"{'M' if i == 0 or points[i][0] - points[i - 1][0] > gap or any(points[i - 1][0] < t < points[i][0] for t in excluded_times) else 'L'}{x:.1f} {y:.1f}"
        for i, (x, y) in enumerate(xy))          # الانقطاع يظهر فراغاً لا خطاً وهمياً
    grid = ""
    for k in range(3):
        value = low + (high - low) * (0.1 + 0.4 * k)
        y = bottom - (value - low) / (high - low) * (bottom - top)
        grid += (f'<line class="grid" x1="6" x2="526" y1="{y:.1f}" y2="{y:.1f}"/>'
                 f'<text class="tick" x="534" y="{y + 4:.1f}">{escape(price_text(value))}</text>')
    data = ";".join(f"{x:.1f},{y:.1f},{datetime.fromtimestamp(t).strftime('%m-%d %H:%M')},{price_text(p).replace(',', '')}"
                    for (x, y), (t, p) in zip(xy, points))
    change = (points[-1][1] / points[0][1] - 1) * 100
    start, end = (ltr(datetime.fromtimestamp(t).strftime("%m-%d %H:%M")) for t in (t0, t1))
    note = (f'<p class="sub">أُخفيت من الرسم قراءات شاذة عددها {excluded}، آخر سعر معروض هو من '
            f'{ltr(datetime.fromtimestamp(t1).strftime("%m-%d %H:%M"))}.</p>') if excluded else ""
    return (f'<section class="card">{title}<p class="sub">{ltr(price_text(points[-1][1]))} · '
            f'{ltr(f"{change:+.2f}%")} منذ بداية الرسم</p>{note}'
            f'<div class="plot" dir="ltr"><svg viewBox="0 0 {width} {height}" role="img" tabindex="0" '
            f'data-points="{escape(data)}" aria-label="سعر {escape(symbol)}: {escape(price_text(points[-1][1]))}">'
            f'{grid}<path class="line" d="{path}"/><line class="cross" y1="{top}" y2="{bottom}" x1="0" x2="0"/>'
            f'<circle class="dot" cx="{xy[-1][0]:.1f}" cy="{xy[-1][1]:.1f}" r="4.5"/></svg><div class="tip"></div></div>'
            f'<div class="range"><span>{start}</span><span>{end}</span></div></section>')


def score_card(symbol: str, decision: dict, agents: Optional[dict], cfg: tr.TradingConfig) -> str:
    score = number(decision.get("score")) or 0.0
    bars = ""
    if agents:
        for key, name in AGENT_NAMES.items():
            value = number(agents.get(key))
            if value is None:
                continue
            bars += (f'<div class="bar" title="{escape(name)}: {value:.0f} من 100"><span>{escape(name)} '
                     f'<small>{ltr(f"{cfg.weights[key] * 100:.0f}%")}</small></span><div class="track">'
                     f'<i style="width:{max(0.0, min(100.0, value)):.0f}%"></i></div><b>{value:.0f}</b></div>')
        bars = f'<p class="sub">درجة كل وكيل من 100، وبجانبه وزنه:</p>{bars}'
    # مع قاعدة الاتجاه لا حد للدرجة: القرار من الاتجاه والفيتو
    needed = " · للعرض، القرار بقاعدة الاتجاه" if cfg.trend_rule else f" · المطلوب {cfg.entry_threshold:.0f}"
    mark = "" if cfg.trend_rule else f'<em style="right:{cfg.entry_threshold:.0f}%"></em>'
    return (f'<section class="card"><h2>آخر قرار: {escape(symbol)}</h2>'
            f'<p class="sub">{action_text(decision.get("action", ""))} · {clock(decision["when"])}</p>'
            f'<div class="score"><b>{score:.1f}</b> من 100 {needed}</div>'
            f'<div class="track big"><i style="width:{max(0.0, min(100.0, score)):.1f}%"></i>'
            f'{mark}</div>'
            f'<p>{escape(decision.get("reason", ""))}</p>{bars}</section>')


def live_activity() -> str:
    """قرارات وصفقات run_live.py، منفصلة عن المحاكاة. فارغة إن لم يعمل قط."""
    decisions, closed = read_csv(live_feed.LIVE_DECISION_LOG), read_csv(live_feed.LIVE_CLOSED_LOG)
    if not decisions and not closed:
        return ""
    rows = [[clock(r["when"]), escape(r.get("symbol") or ""), action_text(r.get("action") or "", "حقيقي"),
             ltr(price_text(number(r.get("price")))), escape(r.get("reason") or "")] for r in reversed(decisions[-10:])]
    done = [[clock(r["when"]), escape(r.get("symbol") or ""), ltr(f'{number(r.get("pnl_pct")) or 0:+.2f}%'),
             ltr(f'{number(r.get("pnl_sol")) or 0:+.5f}'), escape(r.get("reason") or "")] for r in reversed(closed[-10:])]
    return ('<section class="card warn wide"><h2>سجل التداول الحقيقي (أموال حقيقية)</h2>'
            + table(["الوقت", "العملة", "القرار", "السعر", "السبب"], rows, "لا قرارات حقيقية.")
            + table(["الوقت", "العملة", "النسبة", "SOL", "السبب"], done, "لا صفقات حقيقية مغلقة.") + "</section>")


def action_text(action: str, mode: str = "محاكاة") -> str:
    return f"✓ دخول ({mode})" if action == "ENTER" else "✕ تجاهل" if action == "IGNORE" else escape(action)


def build(room: Optional[tr.ChiefOrchestrator] = None, now: Optional[datetime] = None, refresh: bool = False,
          interactive: bool = False) -> str:
    cfg = room.cfg if room else tr.TradingConfig()
    now = now or datetime.now(timezone.utc)
    prices = [r for r in read_csv(live_feed.PRICE_LOG) if r["when"] >= now - timedelta(days=CHART_DAYS)]
    display = [r for r in read_csv(DISPLAY_LOG) if r["when"] >= now - timedelta(days=CHART_DAYS)]
    shown = {r.get("symbol") for r in display}       # مصدر واحد لكل رسم، فلا تظهر قفزات وهمية بين مجمّعين
    decisions, closed = read_csv(live_feed.DECISION_LOG), read_csv(live_feed.CLOSED_LOG)
    agents = {(r.get("symbol"), r["when"]): r for r in read_csv(live_feed.AGENT_LOG)}
    whales = sorted(read_csv(whale_feed.EVENT_LOG), key=lambda r: r["when"])
    symbols = [s for s, _, _ in live_feed.WATCHLIST]

    day = [r for r in decisions if r["when"] >= now - timedelta(days=1)]
    entered = sum(r.get("action") == "ENTER" for r in day)
    whales_day = [r for r in whales if r["when"] >= now - timedelta(days=1)]
    pnl = [number(r.get("pnl_sol")) or 0.0 for r in closed]
    stop = tr.emergency_stop_active()
    last = max([r["when"] for r in prices + decisions], default=None)
    stale = last is None or now - last > timedelta(minutes=20)

    tiles = tile("فرص فُحصت خلال 24 ساعة", str(len(day)), f"دخول {entered} · تجاهل {len(day) - entered}")
    tiles += tile("صفقات حيتان خلال 24 ساعة", str(len(whales_day)),
                  f'شراء {sum(r.get("action") == "buy" for r in whales_day)} · '
                  f'بيع {sum(r.get("action") == "sell" for r in whales_day)}')
    tiles += tile("صفقات محاكاة مغلقة", str(len(closed)),
                  f"رابحة {sum(p > 0 for p in pnl)} · خاسرة {sum(p < 0 for p in pnl)}" if closed else "لا صفقات بعد")
    tiles += tile("نتيجة المحاكاة", ltr(f"{sum(pnl):+.5f} SOL") if closed else "—", "بأموال وهمية")

    latest: Dict[str, dict] = {r.get("symbol", ""): r for r in decisions}
    charts = "".join(price_chart(s, display if s in shown else prices) for s in symbols)
    scores = ""
    for s in symbols:
        if s in latest:
            row = latest[s]
            match = next((agents[(s, row["when"] + timedelta(seconds=d))] for d in (0, 1)
                          if (s, row["when"] + timedelta(seconds=d)) in agents), None)
            scores += score_card(s, row, match, cfg)
        else:
            scores += (f'<section class="card"><h2>آخر قرار: {escape(s)}</h2><p class="empty">لا قرارات بعد. '
                       'إن تكرر ذلك فأعمق مجمّع للعملة خامل، فتُرفض قبل التقييم. سعرها أعلاه للعرض فقط.</p></section>')

    names = {mint: s for s, mint, _ in live_feed.WATCHLIST}
    whale_rows = []
    for r in reversed(whales[-20:]):
        value, signature, wallet = number(r.get("value")), r.get("signature") or "", r.get("wallet") or ""
        label = r.get("label") or wallet
        mint = r.get("mint") or ""
        link = (f'<a href="https://solscan.io/tx/{signature}" target="_blank" rel="noopener noreferrer">عرض</a>'
                if SIGNATURE_RE.fullmatch(signature) else "—")
        whale_rows.append([
            clock(r["when"]), escape(whale_feed.ACTIONS.get(r.get("action", ""), r.get("action") or "")),
            ltr(names.get(mint) or whale_feed.short(mint)), ltr(f'{number(r.get("amount")) or 0:,.2f}'),
            ltr(f'{value:,.2f} {r.get("currency") or ""}') if value is not None else "—",
            ltr(whale_feed.short(label)) if label == wallet else escape(label), link])

    # المحافظ المتابَعة: عناوين عامة فقط، اكتُشفت من صفقات شراء/بيع كبيرة. عرض فقط.
    followed = whale_feed.load_state().get("followed") or {}
    follow_rows, later_rows = [], []
    by_wallet: Dict[str, List[dict]] = {}
    for r in whales:
        by_wallet.setdefault(r.get("wallet") or "", []).append(r)
    for wallet, info in sorted(followed.items(), key=lambda kv: (kv[1] or {}).get("since") or ""
                               if isinstance(kv[1], dict) else ""):
        if not whale_feed.ADDRESS_RE.fullmatch(wallet) or not isinstance(info, dict):
            continue
        anchor = info.get("signature") or ""
        rows = by_wallet.get(wallet, [])
        idx = next((i for i, r in enumerate(rows) if r.get("signature") == anchor), None)
        later = rows[idx + 1:] if idx is not None else [r for r in rows if r.get("signature") != anchor]
        follow_rows.append([
            f'<a href="https://solscan.io/account/{wallet}" target="_blank" rel="noopener noreferrer">'
            f'{ltr(whale_feed.short(wallet))}</a>',
            escape(info.get("since") or "—"), str(len(rows)), str(len(later))])
        for r in later:
            mint = r.get("mint") or ""
            value = number(r.get("value"))
            later_rows.append((r["when"], [
                clock(r["when"]), ltr(whale_feed.short(wallet)),
                escape(whale_feed.ACTIONS.get(r.get("action", ""), r.get("action") or "")),
                ltr(names.get(mint) or whale_feed.short(mint)),
                ltr(f'{value:,.2f} {r.get("currency") or ""}') if value is not None else "—"]))
    later_rows = [row for _, row in sorted(later_rows, key=lambda item: item[0])]   # بترتيب الوقت لا بترتيب المحفظة
    followed_html = table(["المحفظة", "بداية المتابعة (UTC)", "صفقات مسجلة", "صفقات لاحقة"], follow_rows,
                          "لا محافظ متابَعة بعد. تُضاف المحفظة عند تسجيل صفقة شراء أو بيع كبيرة لها.")
    followed_html += '<h2 style="margin-top:12px">صفقات لاحقة للمحافظ المتابَعة</h2>' + table(
        ["الوقت", "المحفظة", "النوع", "العملة", "القيمة"], later_rows[-20:],
        "لا صفقات لاحقة مسجلة بعد للمحافظ المتابَعة.")

    open_rows = [[escape(p.symbol), ltr(price_text(p.entry)), ltr(price_text(p.last_price)),
                  ltr(f"{(p.last_price / p.entry - 1) * 100:+.2f}%"), ltr(price_text(p.stop))]
                 for p in (room.portfolio.positions.values() if room else [])]
    closed_rows = [[clock(r["when"]), escape(r.get("symbol") or ""), ltr(f'{number(r.get("pnl_pct")) or 0:+.2f}%'),
                    ltr(f'{number(r.get("pnl_sol")) or 0:+.5f}'), escape(r.get("reason") or "")]
                   for r in reversed(closed[-10:])]
    decision_rows = [[clock(r["when"]), escape(r.get("symbol") or ""), action_text(r.get("action") or ""),
                      ltr(r.get("score") or ""), ltr(price_text(number(r.get("price")))), escape(r.get("reason") or "")]
                     for r in reversed(decisions[-15:])]

    status = ("⚠ البيانات قديمة: لا فحص منذ أكثر من 20 دقيقة" if stale else "● البيانات حديثة")
    return PAGE.format(
        refresh='<meta http-equiv="refresh" content="60">' if refresh else "",
        status=status + (" · ⛔ STOP.txt مفعّل" if stop else ""),
        controls=controls_section(interactive), live=live_activity(), rules=rules_section(),
        updated=clock(now), last=clock(last) if last else "—", tiles=tiles, charts=charts, scores=scores,
        followed=followed_html,
        whales=table(["الوقت", "النوع", "العملة", "الكمية", "القيمة", "المحفظة", "المعاملة"], whale_rows,
                     "لا صفقات كبيرة مسجلة بعد. تظهر هنا من 10 SOL أو 1000 دولار فأعلى."),
        open=table(["العملة", "الدخول", "الآن", "التغير", "الوقف"], open_rows,
                   "لا مراكز محاكاة مفتوحة." if room else "تظهر المراكز المفتوحة أثناء التشغيل المستمر فقط."),
        closed=table(["الوقت", "العملة", "النسبة", "SOL", "السبب"], closed_rows, "لا صفقات محاكاة مغلقة بعد."),
        decisions=table(["الوقت", "العملة", "القرار", "الدرجة", "السعر", "السبب"], decision_rows,
                        "لا قرارات بعد. تظهر هنا بعد أول فحص."))


PAGE = """<!doctype html>
<html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
{refresh}<title>لوحة المتابعة</title><style>
:root{{--page:#f9f9f9;--card:#fff;--ink:#191919;--ink2:#666;--line:#e7e7e7;--axis:#c2c2c2;--series:#257de0;color-scheme:light}}
@media(prefers-color-scheme:dark){{:root{{--page:#0b0b0b;--card:#191919;--ink:#efefef;--ink2:#9c9c9c;--line:#303030;--axis:#474747;--series:#338ced;color-scheme:dark}}}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--page);color:var(--ink);font:15px/1.6 system-ui,-apple-system,sans-serif}}
main{{max-width:1160px;margin:auto;padding:20px 16px 40px;display:grid;gap:14px}}
header{{display:flex;flex-wrap:wrap;gap:4px 14px;align-items:baseline}}h1{{font-size:22px;margin:0}}h2{{font-size:16px;margin:0 0 4px}}
.badge{{border:1px solid var(--axis);border-radius:99px;padding:1px 12px;font-size:13px}}.meta,.sub,.note,.label,.empty,.range{{color:var(--ink2);font-size:13px}}
.meta{{flex-basis:100%}}.sub{{margin:0 0 8px}}.empty{{margin:4px 0}}
.card,.tile{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;min-width:0}}
.warn{{border-inline-start:4px solid #fbb315}}
button{{font:inherit;padding:8px 14px;margin:4px 0;border-radius:8px;border:1px solid var(--axis);background:var(--card);color:var(--ink);cursor:pointer}}.tiles{{display:grid;gap:14px;grid-template-columns:repeat(auto-fit,minmax(150px,1fr))}}
.two{{display:grid;gap:14px;align-items:start;grid-template-columns:repeat(auto-fit,minmax(min(100%,420px),1fr))}}.value{{font-size:26px;font-weight:650}}
.plot{{position:relative}}svg{{display:block;width:100%;height:auto;overflow:visible;touch-action:pan-y;outline-offset:4px}}
.grid{{stroke:var(--line)}}.tick{{fill:var(--ink2);font-size:12px}}.line{{fill:none;stroke:var(--series);stroke-width:2;stroke-linejoin:round;stroke-linecap:round}}
.dot{{fill:var(--series);stroke:var(--card);stroke-width:2}}.cross{{stroke:var(--axis);visibility:hidden}}
.tip{{position:absolute;top:0;visibility:hidden;background:var(--card);border:1px solid var(--axis);border-radius:8px;padding:4px 10px;font-size:13px;pointer-events:none;white-space:nowrap;transform:translateX(-50%)}}
.tip b{{display:block}}.range{{display:flex;justify-content:space-between;direction:ltr;padding-inline-end:12%}}
.score b{{font-size:24px}}.track{{position:relative;height:8px;border-radius:4px;background:var(--line);flex:1}}.track i{{display:block;height:100%;border-radius:4px;background:var(--series)}}
.big{{height:12px;margin:8px 0 10px}}.track em{{position:absolute;top:-4px;bottom:-4px;width:2px;background:var(--ink)}}
.bar{{display:flex;align-items:center;gap:10px;margin:5px 0;font-size:13px}}.bar span{{width:130px}}.bar small{{color:var(--ink2)}}.bar b{{width:28px;text-align:end;font-variant-numeric:tabular-nums}}
.scroll{{overflow-x:auto}}table{{border-collapse:collapse;width:100%;font-size:14px;font-variant-numeric:tabular-nums}}
th,td{{text-align:start;padding:7px 10px;border-bottom:1px solid var(--line);white-space:nowrap}}th{{color:var(--ink2);font-weight:500;font-size:13px}}td:last-child{{white-space:normal;min-width:90px}}.wide td:last-child{{min-width:210px}}tr:last-child td{{border:0}}a{{color:var(--series)}}bdi{{white-space:nowrap}}
@media(max-width:560px){{.tick{{font-size:19px}}.value{{font-size:21px}}}}
</style></head><body><main>
<header><h1>لوحة المتابعة</h1><span class="badge">أرقام اللوحة محاكاة · التداول الحقيقي عملية منفصلة</span>
<div class="meta">{status} · آخر فحص {last} · بُنيت الصفحة {updated}</div></header>
{controls}{live}{rules}
<div class="card warn">قاعدة الاتجاه الحالية خسرت في الاختبار التاريخي على سنتين حتى 2026-12-30: SOL <bdi dir="ltr">-48%</bdi> وJUP <bdi dir="ltr">-79%</bdi>. قرارات هذه اللوحة للتعلّم، وليست توصية شراء.</div>
<div class="tiles">{tiles}</div><div class="two">{charts}</div><div class="two">{scores}</div>
<section class="card"><h2>صفقات الحيتان</h2><p class="sub">للعرض فقط ولا تدخل في القرار. قد تكون المحفظة بوتاً أو منصة.</p>{whales}</section>
<section class="card"><h2>متابعة محافظ الحيتان</h2><p class="sub">للعرض فقط ولا تدخل في القرار. عناوين عامة فقط؛ قد تكون المحفظة بوتاً أو منصة.</p>{followed}</section>
<div class="two"><section class="card"><h2>مراكز المحاكاة المفتوحة</h2>{open}</section><section class="card"><h2>صفقات المحاكاة المغلقة</h2>{closed}</section></div>
<section class="card wide"><h2>آخر القرارات</h2>{decisions}</section>
</main><script>
document.querySelectorAll('svg[data-points]').forEach(function(svg){{
  var pts=svg.dataset.points.split(';').map(function(p){{return p.split(',')}}),tip=svg.parentNode.querySelector('.tip'),
      cross=svg.querySelector('.cross'),dot=svg.querySelector('.dot'),at=pts.length-1;
  function show(i){{at=Math.max(0,Math.min(pts.length-1,i));var p=pts[at];
    cross.setAttribute('x1',p[0]);cross.setAttribute('x2',p[0]);cross.style.visibility=tip.style.visibility='visible';
    dot.setAttribute('cx',p[0]);dot.setAttribute('cy',p[1]);
    var b=document.createElement('b');b.textContent=p[3];tip.replaceChildren(b,p[2]);
    tip.style.left=Math.max(12,Math.min(80,p[0]/6))+'%';}}
  function hide(){{show(pts.length-1);cross.style.visibility=tip.style.visibility='hidden';}}
  function move(e){{var r=svg.getBoundingClientRect(),x=(e.clientX-r.left)/r.width*600,best=0;
    pts.forEach(function(p,i){{if(Math.abs(p[0]-x)<Math.abs(pts[best][0]-x))best=i}});show(best);}}
  svg.addEventListener('pointermove',move);svg.addEventListener('pointerdown',move);svg.addEventListener('pointerleave',hide);
  svg.addEventListener('focus',function(){{show(at)}});svg.addEventListener('blur',hide);
  svg.addEventListener('keydown',function(e){{if(e.key==='ArrowLeft')show(at-1);else if(e.key==='ArrowRight')show(at+1);else return;e.preventDefault();}});
}});
</script></body></html>
"""


# ============================================================
# تحكم التداول الحقيقي من اللوحة: تشغيل وإلغاء، محلي فقط.
# زر التشغيل يشغّل run_live.py فقط إذا كان SOLANA_SECRET_KEY موجوداً مسبقاً في بيئة عملية اللوحة.
# إن لم يكن موجوداً يُرفض الطلب وتُعرض رسالة أن المفتاح غير موجود، ولا تطلب الصفحة المفتاح ولا تقبله.
# زر الإلغاء ينشئ STOP.txt: يمنع الدخول الجديد فقط، ولا يبيع المراكز، ولا يوقف العملية، فتبقى مراقبة الوقف تعمل.
# اللوحة لا تستورد وحدات التوقيع؛ تشغّل run_live.py كعملية منفصلة.
# ============================================================

LIVE_PID_FILE = os.path.join(live_feed.HERE, "live_runner.pid")       # رقم عملية run_live.py التي شغّلتها اللوحة
LIVE_LOG_FILE = os.path.join(live_feed.HERE, "live_runner.log")       # مخرجات run_live.py (لا تطبع المفتاح)
LIVE_NOTICE_FILE = os.path.join(live_feed.HERE, "live_control_notice.txt")  # آخر رسالة من أزرار اللوحة
LIVE_CONFIRM_VALUE = "I_ACCEPT_REAL_LOSSES"
REVIEW_STOP_TEXT = ("STOP.txt ليس من زر الإلغاء، وقد يكون إيقاف حماية بعد معاملة غير محسومة. "
                    "راجع المحفظة وسبب الإيقاف، ثم احذف الملف بنفسك.")
_LIVE_LOCK = threading.Lock()
_LIVE_PROC: Optional[subprocess.Popen] = None


def stop_path() -> str:
    return STOP_FILE


def record_start_intent() -> None:
    """يسجّل أن المستخدم ضغط «تجهيز التشغيل». لا يبدأ التداول الحقيقي."""
    with open(INTENT_FILE, "w", encoding="utf-8") as fh:
        fh.write(live_feed.now_iso() + "\n")


def create_stop_file() -> None:
    """ينشئ STOP.txt: يمنع الدخول الجديد فقط، ولا يبيع المراكز المفتوحة."""
    live_guard.user_stop(stop_path())


def live_secret_available() -> bool:
    """هل مفتاح المحفظة موجود مسبقاً في بيئة عملية اللوحة؟ يفحص الوجود فقط ولا يعرض القيمة ولا يحفظها."""
    return bool((os.environ.get("SOLANA_SECRET_KEY") or "").strip())


def live_runner_pid() -> Optional[int]:
    """None إن لم تعمل نسخة حية. وإلا رقمها، أو 0 إن كان الرقم غير معروف."""
    global _LIVE_PROC
    if _LIVE_PROC is not None:
        if _LIVE_PROC.poll() is None:
            return _LIVE_PROC.pid
        _LIVE_PROC = None
    # القفل يحجزه run_live.py نفسه، فيُكتشف على أي نظام وحتى لو شُغّل من الطرفية.
    if not live_guard.lock_held():
        return None
    return live_guard.lock_owner()


def _write_notice(text: str) -> None:
    with open(LIVE_NOTICE_FILE, "w", encoding="utf-8") as fh:
        fh.write(live_feed.now_iso() + "\n" + text + "\n")


def _read_notice() -> str:
    try:
        with open(LIVE_NOTICE_FILE, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return ""
    return " ".join(line.strip() for line in lines[1:3])[:300]


def start_live_trading() -> str:
    """زر التشغيل: يشغّل run_live.py فقط إن كان المفتاح في بيئة اللوحة. لا يقرأ جسم الطلب ولا يطلب مفتاحاً."""
    global _LIVE_PROC
    with _LIVE_LOCK:
        if not live_secret_available():
            notice = ("رُفض التشغيل: مفتاح المحفظة السري غير موجود في بيئة تشغيل اللوحة. "
                      "لم يبدأ التداول الحقيقي. لا تكتب المفتاح في هذه الصفحة أو في أي محادثة.")
            _write_notice(notice)
            return notice
        had_stop = os.path.exists(stop_path())
        pid = live_runner_pid()
        if pid is not None:
            if not live_guard.clear_user_stop(stop_path()):
                notice = "عملية التداول الحقيقي تعمل، لكن الدخول الجديد يبقى ممنوعاً. " + REVIEW_STOP_TEXT
            elif had_stop:
                notice = f"عملية التداول الحقيقي تعمل (رقم {pid}). أُزيل STOP.txt فعاد الدخول الجديد مسموحاً."
            else:
                notice = f"التداول الحقيقي يعمل بالفعل (رقم {pid}). لم تُشغَّل نسخة ثانية."
            _write_notice(notice)
            return notice
        # يُزال إيقاف المستخدم قبل التشغيل لا بعده، فأي إلغاء أثناء الانتظار يبقى سارياً.
        allowed = live_guard.clear_user_stop(stop_path())
        env = dict(os.environ)
        # ضغط زر التشغيل في اللوحة هو تأكيد المستخدم؛ يُمرَّر للعملية الابنة فقط ولا يُكتب على القرص.
        env["TRADING_ROOM_LIVE"] = LIVE_CONFIRM_VALUE
        log = open(LIVE_LOG_FILE, "a", encoding="utf-8")
        try:
            proc = subprocess.Popen(
                [sys.executable, os.path.join(live_feed.HERE, "run_live.py"), "--i-understand", "--loop", "300"],
                cwd=live_feed.HERE, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True)
        finally:
            log.close()
        _LIVE_PROC = proc
        with open(LIVE_PID_FILE, "w", encoding="utf-8") as fh:
            fh.write(f"{proc.pid}\n")
        time.sleep(1.0)
        if proc.poll() is not None:
            if had_stop:
                create_stop_file()           # لم يبدأ شيء: نعيد الإيقاف كما كان
            notice = (f"انتهت عملية التداول الحقيقي فور تشغيلها برمز {proc.returncode}. "
                      "راجع live_runner.log. لم يبدأ التداول.")
            _write_notice(notice)
            return notice
        if not allowed:
            detail = " لمراقبة وقف المراكز فقط. " + REVIEW_STOP_TEXT
        elif os.path.exists(stop_path()):
            detail = "، لكن الدخول الجديد أُلغي أثناء البدء."
        else:
            detail = " وأُزيل STOP.txt ليُسمح بالدخول الجديد." if had_stop else "."
        notice = f"شُغّلت عملية التداول الحقيقي (رقم {proc.pid}){detail}"
        _write_notice(notice)
        return notice


def cancel_live_entries() -> str:
    """زر الإلغاء: ينشئ STOP.txt فيمنع الدخول الجديد. لا يوقف العملية ولا يبيع أي مركز، فتبقى مراقبة الوقف."""
    create_stop_file()
    pid = live_runner_pid()
    if pid is not None:
        notice = (f"أُلغي الدخول الجديد (STOP.txt). عملية التداول الحقيقي ما زالت تعمل (رقم {pid}) "
                  "وتواصل مراقبة وقف المراكز المفتوحة. لم يُبَع أي مركز.")
    else:
        notice = ("أُلغي الدخول الجديد (STOP.txt). لا توجد عملية تداول حقيقي شغّلتها اللوحة، "
                  "لذلك لا توجد مراقبة وقف من اللوحة. لم يُبَع أي مركز.")
    _write_notice(notice)
    return notice


def live_state() -> tuple:
    """(الرمز، النص): blocked_no_key أو running أو stopped."""
    pid = live_runner_pid()
    stopped = os.path.exists(stop_path())
    if pid is not None and not stopped:
        return "running", f"يعمل: عملية التداول الحقيقي مشغّلة (رقم {pid})"
    if pid is not None and stopped:
        return "stopped", (f"متوقف: STOP.txt موجود والدخول الجديد ممنوع. العملية ما زالت تعمل (رقم {pid}) "
                           "وتراقب وقف المراكز المفتوحة")
    if not live_secret_available():
        text = "محظور: مفتاح المحفظة السري غير موجود في بيئة تشغيل اللوحة، لذلك زر التشغيل سيرفض"
        if stopped:
            text += ". وSTOP.txt موجود أيضاً فيمنع الدخول الجديد"
        return "blocked_no_key", text
    if stopped:
        return "stopped", "متوقف: STOP.txt موجود والدخول الجديد ممنوع، وعملية التداول الحقيقي غير مشغّلة"
    return "stopped", "متوقف: عملية التداول الحقيقي غير مشغّلة"


def controls_section(interactive: bool) -> str:
    code, status = live_state()
    notice = _read_notice()
    if interactive:
        buttons = (
            '<form method="post" action="/control/start-live" style="display:inline">'
            '<button type="submit">تشغيل التداول الحقيقي</button></form> '
            '<form method="post" action="/control/stop" style="display:inline">'
            '<button type="submit">إلغاء / إيقاف الدخول الجديد (STOP.txt)</button></form>')
    else:
        buttons = ('<p class="sub">الأزرار تعمل فقط عند فتح اللوحة من '
                   '<bdi dir="ltr">http://127.0.0.1:8765</bdi> أثناء <bdi dir="ltr">python dashboard.py --loop 300</bdi>.</p>')
    reason = live_guard.read_stop(stop_path())
    review = ("" if reason in (None, live_guard.USER_STOP_MARK) else
              f'<p><b>⛔ {escape(REVIEW_STOP_TEXT)}</b> السبب المسجل: '
              f'{escape(tr.redact_secrets(reason)[:300]) or "لا يوجد"}</p>')
    notice_line = f'<p class="sub">آخر إجراء من اللوحة: {escape(notice)}</p>' if notice else ""
    titles = {"running": "التداول الحقيقي: يعمل", "stopped": "التداول الحقيقي: متوقف",
              "blocked_no_key": "التداول الحقيقي: محظور، المفتاح غير موجود"}
    return (
        f'<section class="card warn"><h2>{titles[code]}</h2>'
        f'<p class="sub">الحالة: {escape(status)} · اللوحة نفسها تعمل بالمحاكاة دائماً، وهذا القسم يعرض حالة المشغّل الحقيقي ويتحكم به.</p>'
        + review + buttons + notice_line +
        '<p class="sub">زر التشغيل يشغّل <bdi dir="ltr">run_live.py</bdi> فقط إذا كان مفتاح المحفظة السري موجوداً مسبقاً '
        'في بيئة تشغيل اللوحة. إن لم يكن موجوداً يرفض الطلب ويعرض أن المفتاح غير موجود. '
        'الصفحة لا تطلب المفتاح ولا تقبله.</p>'
        '<p class="sub">زر الإلغاء ينشئ <bdi dir="ltr">STOP.txt</bdi> فيمنع الدخول الجديد فقط. لا يوقف عملية التداول، '
        'فتستمر مراقبة وقف المراكز المفتوحة، ولا يبيع أي مركز. الضغط على التشغيل لاحقاً يزيل <bdi dir="ltr">STOP.txt</bdi> الذي أنشأه هذا الزر فقط.</p>'
        '<p class="sub">للتشغيل من الطرفية بدلاً من اللوحة:</p>'
        f'<pre dir="ltr" style="white-space:pre-wrap">{escape(LIVE_COMMAND)}</pre>'
        f'<p class="sub">في الطرفية تُكتب عبارة التأكيد <bdi dir="ltr">{escape("I_ACCEPT_REAL_LOSSES")}</bdi> ويُدخل المفتاح السري '
        'بإدخال مخفي فقط. لا تكتب المفتاح السري في هذه الصفحة أو في أي محادثة.</p>'
        '<p class="sub">تحذير: لم يُجرَّب الشراء والبيع الحقيقيان على الشبكة، وقد تخسر المبلغ كاملاً. '
        'القواعد الحالية خسرت في الاختبار التاريخي.</p></section>')


def rules_section() -> str:
    """الرافعة والوقف المتحرك والوكلاء كما هي في الكود، بلا اختراع."""
    cfg = tr.TradingConfig()
    agents = "، ".join(f"{escape(AGENT_NAMES[k])} {ltr(f'{cfg.weights[k] * 100:.0f}%')}" for k, _ in
                       [(k, None) for k in AGENT_NAMES])
    if cfg.trend_rule:
        window = ltr(cfg.trend_window_hours)
        trailing = (f'<p class="sub">الدخول إذا كان آخر إغلاق ساعة فوق متوسط {window} ساعة ولم يعترض أي وكيل (فيتو). '
                    f'الخروج إذا نزل الإغلاق تحته.</p>'
                    '<p class="sub">لا تأمين ولا وقف متحرك مع هذه القاعدة.</p>')
        role = "، وأي وكيل يستطيع منع الدخول. الدرجة نفسها لا تقرر الدخول"
    else:
        trailing = (f'<p class="sub">عند ربح {ltr(f"{cfg.breakeven_trigger_pct * 100:.0f}%")} ينتقل الوقف إلى سعر الدخول (تأمين).</p>'
                    f'<p class="sub">بعد التأمين يتبع الوقف أعلى قمة بمسافة {ltr(f"{cfg.trail_pct * 100:.0f}%")} ولا ينزل أبداً.</p>')
        role = f'، والدخول يحتاج {ltr(f"{cfg.entry_threshold:.0f}")} من 100'
    return (
        '<div class="two"><section class="card"><h2>الرافعة المالية</h2>'
        f'<p class="sub">سقف الأصول الرئيسية {ltr(f"{cfg.max_leverage_main:.1f}x")}، '
        f'وعملات الميم {ltr(f"{cfg.max_leverage_meme:.1f}x")} (ممنوعة). '
        f'عند رافعة أكبر من 1x يُخفَّض حجم الصفقة {ltr(f"{cfg.leverage_size_haircut * 100:.0f}%")}.</p>'
        '<p class="sub">التنفيذ الحقيقي spot فقط: يرفض أي رافعة أكبر من 1x، ولا توجد منصة عقود دائمة أو رافعة حقيقية موصولة.</p></section>'
        '<section class="card"><h2>الدخول والخروج</h2>'
        f'<p class="sub">وقف خسارة أولي {ltr(f"{cfg.initial_stop_pct * 100:.0f}%")} تحت سعر الدخول.</p>'
        + trailing +
        '<p class="sub">يُفحص الوقف مرة كل دورة، ويتوقف إذا أُغلق البرنامج.</p></section></div>'
        '<section class="card"><h2>وكلاء التداول</h2>'
        f'<p class="sub">سبعة وكلاء يعطون درجات مرجّحة{role}: {agents}.</p>'
        '<p class="sub">وكيل الحيتان وزنه موجود، لكن أحداث الحيتان للعرض فقط وغير موصولة بالقرار، فدرجته ثابتة 40 حالياً.</p></section>')


# ============================================================
# التشغيل
# ============================================================

_PAGE_LOCK = threading.Lock()


def write_page(page: str) -> None:
    with _PAGE_LOCK:                 # الأزرار والحلقة يكتبان من خيطين مختلفين
        with open(OUT_FILE + ".tmp", "w", encoding="utf-8") as fh:
            fh.write(page)
        os.replace(OUT_FILE + ".tmp", OUT_FILE)


def _local_request(handler: http.server.BaseHTTPRequestHandler) -> bool:
    """يقبل الطلب فقط إذا كان موجهاً لهذا الجهاز (يمنع DNS rebinding) ومن صفحة اللوحة نفسها."""
    port = handler.server.server_address[1]
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    if (handler.headers.get("Host") or "").lower() not in hosts:
        return False
    origin = handler.headers.get("Origin")
    if origin is not None and origin.lower() not in {f"http://{h}" for h in hosts}:
        return False
    return True


def start_server(state: dict, port: int = PORT) -> Optional[http.server.ThreadingHTTPServer]:
    """يقدّم الصفحة من الذاكرة فقط، لهذا الجهاز فقط. لا يقدّم أي ملف (keys.txt في المجلد نفسه).

    POST المحلي: /control/stop ينشئ STOP.txt، و/control/start-live يشغّل run_live.py فقط إن كان
    SOLANA_SECRET_KEY في بيئة اللوحة، و/control/prepare-start يسجّل نية فقط. لا يُقرأ جسم الطلب ولا أي مفتاح منه."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes = b"", kind: str = "text/html; charset=utf-8"):
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            # منع وضع اللوحة داخل صفحة أخرى تخدع المستخدم ليضغط أزرارها
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_GET(self):
            if self.path != "/" or not _local_request(self):
                self.send_error(404)
                return
            self._send(200, state["page"].encode("utf-8"))

        def do_POST(self):
            # لا يُقرأ جسم الطلب إطلاقاً، فلا يمكن إدخال مفتاح أو أي بيانات عبر الصفحة.
            if not _local_request(self) or self.path not in ("/control/stop", "/control/prepare-start",
                                                               "/control/start-live"):
                self.send_error(404)
                return
            if self.path == "/control/stop":
                cancel_live_entries()
            elif self.path == "/control/start-live":
                start_live_trading()
            else:
                record_start_intent()
            rebuild = state.get("rebuild")
            if rebuild:
                state["page"] = rebuild()
                write_page(state["page"])
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass
    try:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError as exc:
        print(f"تعذر فتح الصفحة على المنفذ {port} ({exc})؛ افتح dashboard.html مباشرة")
        return None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main(argv: List[str]) -> int:
    if not argv:
        write_page(build())
        print(f"بُنيت اللوحة: {OUT_FILE}")
        return 0
    if len(argv) != 2 or argv[0] != "--loop" or not argv[1].isdigit():
        print("الاستخدام: python dashboard.py [--loop ثوانٍ]")
        return 2
    interval = max(60, int(argv[1]))
    cfg = tr.TradingConfig()
    cfg.paper_mode = True          # مفروض دائماً
    notifier = tr.Notifier()
    room = tr.ChiefOrchestrator(cfg, notifier)
    def rebuild() -> str:
        return build(room, refresh=True, interactive=True)
    state = {"page": rebuild(), "rebuild": rebuild}
    server = start_server(state)
    if server:
        print(f"اللوحة: http://127.0.0.1:{PORT}")
    try:
        while True:
            for name, scan in (("أسعار العرض", record_display_prices),
                               ("السوق", lambda: live_feed.scan_once(room)),
                               ("الحيتان", lambda: whale_feed.scan_once(notifier))):
                try:
                    scan()
                except Exception as exc:  # noqa: BLE001 - فشل فحص لا يوقف اللوحة
                    print(f"[لوحة] فشل فحص {name}: {type(exc).__name__}: {tr.redact_secrets(exc)}")
                state["page"] = rebuild()
                write_page(state["page"])
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\nأُوقفت اللوحة")
        return 0
    finally:
        if server:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
