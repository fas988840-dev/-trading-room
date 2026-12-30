# -*- coding: utf-8 -*-
"""
whale_feed.py
مراقبة الحيتان على Solana: عرض وتسجيل فقط.

- غير موصول بقرارات الغرفة: لا يستدعيه live_feed.py ولا run_live.py، ولا يملأ whale_events،
  فلا يؤثر في أي درجة أو صفقة (محاكاة أو حقيقية).
- لا يطلب مفتاح محفظة، ولا يستخدم إلا طرق RPC للقراءة المذكورة في READ_ONLY_METHODS.

ماذا يراقب:
1) اكتشاف تلقائي (الافتراضي، بلا قائمة عناوين): أي محفظة تشتري أو تبيع كمية كبيرة من عملات WATCHLIST.
   لا يشمل SOL لأن معاملاته أكثر من أن تُقرأ بهذه الطريقة.
2) المحافظ التي تكتبها في whales.txt (اختياري): شراء/بيع كبير لأي عملة، من تغيّر أرصدتها داخل المعاملة.
3) أكبر حاملي عملات WATCHLIST (من live_feed.py): تغيّر الحيازة بين فحصين. هذا مؤشر غير مباشر
   (proxy)، فقد يكون الحساب منصة أو مجمّع سيولة، وليس دليلاً على شراء أو بيع.

صيغة whales.txt، سطر لكل محفظة (العنوان العام فقط، لا المفتاح السري أبداً):
    العنوان اسم اختياري

التشغيل:
    python whale_feed.py              فحص واحد
    python whale_feed.py --loop 300   فحص متكرر (الحد الأدنى 60 ثانية)، ويوقفه Ctrl+C
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import live_feed          # أولاً: يقرأ keys.txt ويضبط SOLANA_RPC_URL
import trading_room as tr

# ============================================================
# الإعدادات
# ============================================================

MIN_SOL = 10.0               # أصغر صفقة تُعرض إن كان المقابل SOL
MIN_USD = 1000.0             # أصغر صفقة تُعرض إن كان المقابل USDC/USDT
MAX_TX_PER_WALLET = 10       # أحدث المعاملات لكل محفظة في كل فحص (كل معاملة طلب RPC)
MAX_TX_PER_TOKEN = 40        # الاكتشاف التلقائي: أحدث المعاملات الناجحة لكل عملة في كل فحص
HOLDER_CHANGE_PCT = 0.1      # أصغر تغيّر لحامل واحد يُعرض (% من المعروض)
SOL_NOISE = 0.01             # رسوم وإيجار حسابات، لا تُعد مقابل صفقة
USD_NOISE = 0.01
MAX_TX_VERSION = 1           # الشبكة تستخدم الإصدار 1؛ القيمة 0 تجعل RPC يرفض تلك المعاملات
MAX_FOLLOWED = 20            # أقصى عدد محافظ مكتشفة تُتابَع لاحقاً (كل محفظة طلبات RPC في كل فحص)

WHALES_FILE = os.path.join(live_feed.HERE, "whales.txt")
STATE_FILE = os.path.join(live_feed.HERE, "whale_state.json")
EVENT_LOG = os.path.join(live_feed.HERE, "whale_events.csv")
EVENT_FIELDS = ["time", "wallet", "label", "action", "mint", "amount", "value", "currency", "signature"]

WSOL = "So11111111111111111111111111111111111111112"
STABLES = {tr.USDC_MINT, "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"}   # USDC و USDT
READ_ONLY_METHODS = frozenset({
    "getSignaturesForAddress", "getTransaction", "getTokenLargestAccounts", "getTokenSupply"})
ADDRESS_RE = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")
ACTIONS = {"buy": "شراء", "sell": "بيع", "swap": "مبادلة عملات",
           "transfer_in": "تحويل وارد", "transfer_out": "تحويل صادر", "other": "غير مصنفة"}


def rpc(method: str, params: list):
    """طلب RPC للقراءة فقط؛ يرفض أي طريقة خارج القائمة. None عند الفشل."""
    if method not in READ_ONLY_METHODS:
        raise ValueError(f"طريقة غير مسموحة في whale_feed: {method}")
    return tr._rpc(method, params)


# ============================================================
# الملفات
# ============================================================

def load_whales(path: Optional[str] = None) -> Dict[str, str]:
    """{العنوان: الاسم}. السطر غير الصالح يُتخطى دون طباعة محتواه (قد يكون مفتاحاً لُصق بالخطأ)."""
    path = path or WHALES_FILE
    whales: Dict[str, str] = {}
    if not os.path.exists(path):
        return whales
    with open(path, encoding="utf-8-sig") as fh:
        for number, line in enumerate(fh, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            address, _, label = line.partition(" ")
            if not ADDRESS_RE.fullmatch(address):
                print(f"[whales.txt] السطر {number} ليس عنوان محفظة صالحاً؛ تم تخطيه")
                continue
            whales[address] = label.strip() or short(address)
    return whales


def load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    for key in ("wallets", "holders", "failed", "tokens", "followed", "unfollowed"):
        if not isinstance(state.get(key), dict):
            state[key] = {}
    return state


def save_state(state: dict) -> None:
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp, STATE_FILE)


def short(address: str) -> str:
    return f"{address[:4]}...{address[-4:]}"


# ============================================================
# 2) معاملات المحافظ
# ============================================================

def balance_changes(tx: dict, wallet: str) -> Tuple[float, float, Dict[str, float]]:
    """(تغيّر SOL بعد استبعاد الرسوم وشاملاً wSOL، تغيّر USDC/USDT، تغيّر بقية العملات) للمحفظة."""
    meta = tx["meta"]
    sol = 0.0
    keys = [k["pubkey"] if isinstance(k, dict) else k
            for k in tx["transaction"]["message"]["accountKeys"]]
    if wallet in keys:
        i = keys.index(wallet)
        lamports = meta["postBalances"][i] - meta["preBalances"][i]
        if i == 0:                      # أول حساب هو دافع الرسوم
            lamports += meta.get("fee") or 0
        sol = lamports / 1e9

    raw: Dict[str, int] = {}            # بالوحدات الصغرى حتى لا تظهر فروق تقريب وهمية
    decimals: Dict[str, int] = {}
    for field, sign in (("preTokenBalances", -1), ("postTokenBalances", 1)):
        for bal in meta.get(field) or []:
            if bal.get("owner") == wallet:
                mint, amount = bal["mint"], bal["uiTokenAmount"]
                raw[mint] = raw.get(mint, 0) + sign * int(amount["amount"])
                decimals[mint] = int(amount["decimals"])
    tokens = {m: v / 10 ** decimals[m] for m, v in raw.items() if v}
    sol += tokens.pop(WSOL, 0.0)
    usd = sum(tokens.pop(m, 0.0) for m in STABLES)
    return sol, usd, tokens


def classify(tx: Optional[dict], wallet: str) -> Optional[dict]:
    """يصنّف المعاملة من تغيّر الأرصدة. None إن فشلت المعاملة أو لم تغيّر عملات المحفظة."""
    if not tx or not tx.get("meta") or tx["meta"].get("err") is not None:
        return None
    sol, usd, tokens = balance_changes(tx, wallet)
    sol = sol if abs(sol) >= SOL_NOISE else 0.0
    usd = usd if abs(usd) >= USD_NOISE else 0.0

    if not tokens:                      # صفقة على SOL نفسه مقابل عملة مستقرة
        if sol * usd < 0:
            return {"action": "buy" if sol > 0 else "sell", "mint": WSOL,
                    "amount": abs(sol), "value": abs(usd), "currency": "USD"}
        return None
    if len(tokens) == 2 and not sol and not usd:
        (m1, a1), (m2, a2) = tokens.items()
        if a1 * a2 < 0:
            mint, amount = (m1, a1) if a1 > 0 else (m2, a2)
            return {"action": "swap", "mint": mint, "amount": amount, "value": None, "currency": ""}
    if len(tokens) == 1:
        (mint, amount), = tokens.items()
        event = {"mint": mint, "amount": abs(amount), "value": None, "currency": ""}
        if not sol and not usd:
            return {**event, "action": "transfer_in" if amount > 0 else "transfer_out"}
        quotes = [(q, c) for q, c in ((sol, "SOL"), (usd, "USD")) if q]
        # صفقة واضحة فقط: مقابل واحد يتحرك عكس العملة. غير ذلك قد يكون إضافة/سحب سيولة.
        if len(quotes) == 1 and quotes[0][0] * amount < 0:
            return {**event, "action": "buy" if amount > 0 else "sell",
                    "value": abs(quotes[0][0]), "currency": quotes[0][1]}
    mint = max(tokens, key=lambda m: abs(tokens[m]))
    return {"action": "other", "mint": mint, "amount": abs(tokens[mint]), "value": None, "currency": ""}


def is_notable(event: dict, watched: set) -> bool:
    """الشراء والبيع بحسب القيمة؛ وما لا قيمة معروفة له يُعرض لعملات القائمة فقط (تجنباً للرسائل المزعجة)."""
    if event["value"] is not None:
        return event["value"] >= (MIN_SOL if event["currency"] == "SOL" else MIN_USD)
    return event["mint"] in watched


def check_wallet(wallet: str, label: str, state: dict, watched: Dict[str, str], notifier) -> None:
    last = state["wallets"].get(wallet)
    options = {"limit": MAX_TX_PER_WALLET}
    if last:
        options["until"] = last
    signatures = rpc("getSignaturesForAddress", [wallet, options])
    if signatures is None:
        print(f"[{label}] تعذر جلب المعاملات")
        return
    if last and len(signatures) == MAX_TX_PER_WALLET:
        print(f"[{label}] معاملات كثيرة منذ آخر فحص؛ قُرئت أحدث {MAX_TX_PER_WALLET} فقط وقد يفوت بعضها")

    shown = 0
    for item in reversed(signatures):   # من الأقدم إلى الأحدث
        signature = item["signature"]
        if item.get("err") is None:
            tx = rpc("getTransaction", [signature, {"encoding": "jsonParsed",
                                                    "maxSupportedTransactionVersion": MAX_TX_VERSION}])
            if tx is None and state["failed"].get(wallet) != signature:
                state["failed"][wallet] = signature
                print(f"[{label}] تعذر جلب معاملة؛ يُعاد جلبها في الفحص القادم")
                break
            if tx is None:              # فشلت مرتين: نتخطاها حتى لا تتوقف متابعة المحفظة عندها
                print(f"[{label}] تعذر جلب معاملة مرتين فتُخطيت، راجعها يدوياً: {signature}")
            try:
                event = classify(tx, wallet)
            except (KeyError, IndexError, TypeError, ValueError):
                print(f"[{label}] صيغة معاملة غير متوقعة: {signature}")
                event = None
            if event and is_notable(event, set(watched)):
                shown += 1
                report_event(event, wallet, label, signature, item.get("blockTime"), watched,
                             notifier.send if last else print, state)   # أول فحص: معاملات قديمة، بلا Telegram
        state["wallets"][wallet] = signature
    if not shown:
        print(f"[{label}] لا صفقات كبيرة جديدة ({len(signatures)} معاملة)")


# ============================================================
# 1) الاكتشاف التلقائي: صفقات كبيرة على عملة، أياً كانت المحفظة
# ============================================================

def find_trade(tx: dict, mint: str) -> Optional[Tuple[str, dict]]:
    """(المحفظة، الصفقة) لأول موقّع اشترى العملة أو باعها. دافع الرسوم قد يكون وسيطاً، فنفحص كل الموقّعين."""
    for key in tx["transaction"]["message"]["accountKeys"]:
        if key.get("signer"):
            event = classify(tx, key["pubkey"])
            if event and event["mint"] == mint and event["action"] in ("buy", "sell"):
                return key["pubkey"], event
    return None


def check_token(symbol: str, mint: str, state: dict, known: Dict[str, str], notifier) -> None:
    last = state["tokens"].get(mint)
    signatures = rpc("getSignaturesForAddress", [mint, {"limit": 1000, **({"until": last} if last else {})}])
    if signatures is None:
        print(f"[{symbol}] تعذر جلب معاملات العملة")
        return
    good = [s for s in signatures if s.get("err") is None]
    batch = good[:MAX_TX_PER_TOKEN]
    failed = shown = 0
    for item in reversed(batch):        # من الأقدم إلى الأحدث
        tx = rpc("getTransaction", [item["signature"], {"encoding": "jsonParsed",
                                                        "maxSupportedTransactionVersion": MAX_TX_VERSION}])
        try:
            trade = find_trade(tx, mint)
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            failed += 1
            continue
        # محافظ whales.txt تُعرض في قسمها، فلا نكررها هنا
        # المحافظ المتابَعة تُفحص في قسم المتابعة، فلا يُسجَّل حدثها مرتين
        if trade and trade[0] not in known and trade[0] not in state.get("followed", {}) \
                and is_notable(trade[1], set()):
            shown += 1
            wallet, event = trade
            report_event(event, wallet, wallet, item["signature"], item.get("blockTime"), {mint: symbol},
                         notifier.send if last else print, state)
    if signatures:
        state["tokens"][mint] = signatures[0]["signature"]
    print(f"[{symbol}] صفقات كبيرة: {shown} | قُرئت {len(batch) - failed} معاملة من {len(good)}")
    if last and len(good) > len(batch):
        print("   لم تُقرأ كل المعاملات؛ قلّل مدة --loop أو ارفع MAX_TX_PER_TOKEN")


# ============================================================
# 4) متابعة المحافظ المكتشفة (عرض فقط)
# ============================================================

def logged_events() -> set:
    """(المحفظة، التوقيع) للأحداث المسجلة، حتى لا يُسجَّل الحدث نفسه مرتين (اكتشاف العملة ثم متابعة المحفظة).
    التوقيع وحده لا يكفي: معاملة واحدة قد تحوي صفقتين لمحفظتين."""
    import csv
    try:
        with open(EVENT_LOG, newline="", encoding="utf-8") as fh:
            return {(row.get("wallet"), row.get("signature")) for row in csv.DictReader(fh) if row.get("signature")}
    except OSError:
        return set()


def read_events() -> List[dict]:
    import csv
    try:
        with open(EVENT_LOG, newline="", encoding="utf-8") as fh:
            return list(csv.DictReader(fh))
    except OSError:
        return []


def follow_wallet(state: dict, wallet: str, signature: str, when: str) -> None:
    """يحفظ عنواناً عاماً لمحفظة ظهرت في صفقة شراء/بيع كبيرة، ويبدأ متابعتها من تلك المعاملة."""
    if not ADDRESS_RE.fullmatch(wallet or ""):
        return
    for key in ("followed", "unfollowed", "wallets"):   # حالة اختبار قديمة قد لا تحوي هذه المفاتيح
        if not isinstance(state.get(key), dict):
            state[key] = {}
    followed = state["followed"]
    if wallet in followed or wallet in state["unfollowed"]:
        return
    followed[wallet] = {"since": when, "signature": signature}
    # المتابعة تبدأ بعد معاملة الاكتشاف، فلا تُعاد قراءة صفقات قديمة ولا تُسجَّل مرة أخرى
    if signature and wallet not in state["wallets"]:
        state["wallets"][wallet] = signature
    while len(followed) > MAX_FOLLOWED:
        oldest = min(followed, key=lambda w: followed[w].get("since") or "")
        del followed[oldest]
        state["unfollowed"][oldest] = True      # حتى لا يعيدها seed_followed من السجل في الفحص التالي


def seed_followed(state: dict) -> None:
    """يضيف للقائمة المحافظ التي سُجّلت صفقاتها الكبيرة في whale_events.csv (شراء/بيع فقط)."""
    first: Dict[str, dict] = {}
    latest: Dict[str, dict] = {}
    for row in read_events():
        wallet = row.get("wallet") or ""
        if row.get("action") in ("buy", "sell") and ADDRESS_RE.fullmatch(wallet):
            first.setdefault(wallet, row)        # صفقة الاكتشاف: منها تُحسب الصفقات اللاحقة في اللوحة
            latest[wallet] = row                 # آخر صفقة مسجلة: منها تبدأ قراءة المعاملات الجديدة
    for key in ("followed", "unfollowed", "wallets"):
        if not isinstance(state.get(key), dict):
            state[key] = {}
    for wallet, row in first.items():
        if wallet in state["followed"] or wallet in state["unfollowed"]:
            continue
        fresh = wallet not in state["wallets"]
        follow_wallet(state, wallet, row.get("signature") or "", row.get("time") or "")
        if wallet in state["followed"]:
            state["followed"][wallet]["cursor"] = latest[wallet].get("signature") or ""
            if latest[wallet].get("signature") and fresh:      # نبدأ من آخر صفقة مسجلة لا من أول واحدة
                state["wallets"][wallet] = latest[wallet]["signature"]


def report_event(event: dict, wallet: str, label: str, signature: str,
                 block_time: Optional[int], watched: Dict[str, str], output,
                 state: Optional[dict] = None) -> None:
    if signature and (wallet, signature) in logged_events():
        return                          # مسجّل من قبل عبر المسار الآخر
    when = (datetime.fromtimestamp(block_time, timezone.utc).isoformat(timespec="seconds")
            if block_time else "")
    value = f" مقابل {event['value']:,.2f} {event['currency']}" if event["value"] is not None else ""
    name = watched.get(event["mint"]) or ("SOL" if event["mint"] == WSOL else event["mint"])
    output(f"[حوت] {label} | {ACTIONS[event['action']]} {event['amount']:,.4f} {name}{value} | "
           f"{when} | {signature}")
    live_feed.append_csv(EVENT_LOG, EVENT_FIELDS, {
        **event, "time": when, "wallet": wallet, "label": label, "signature": signature})
    if state is not None and event["action"] in ("buy", "sell"):
        follow_wallet(state, wallet, signature, when)


# ============================================================
# 3) أكبر الحاملين (مؤشر غير مباشر)
# ============================================================

def check_holders(symbol: str, mint: str, state: dict) -> None:
    if "SOLANA_RPC_URL" not in os.environ:
        print(f"[{symbol}] أكبر الحاملين: يلزم HELIUS_API_KEY في keys.txt (الخادم العام يرفض هذا الاستعلام)")
        return
    largest = rpc("getTokenLargestAccounts", [mint])
    supply = rpc("getTokenSupply", [mint])
    try:
        total = int(supply["value"]["amount"])
        now = {a["address"]: int(a["amount"]) / total * 100 for a in largest["value"]}
    except (TypeError, KeyError, ValueError, ZeroDivisionError):
        print(f"[{symbol}] تعذر جلب أكبر الحاملين")
        return
    if not now:
        print(f"[{symbol}] لا توجد بيانات حاملين")
        return
    before = state["holders"].get(mint)
    state["holders"][mint] = now
    print(f"[{symbol}] أكبر {len(now)} حساباً يملكون {sum(now.values()):.2f}% من المعروض")
    if not before:
        print("   أول فحص: حُفظت القيم للمقارنة لاحقاً")
        return
    changes = [(a, now[a] - before[a]) for a in now if a in before]
    changes = [c for c in changes if abs(c[1]) >= HOLDER_CHANGE_PCT]
    for address, delta in sorted(changes, key=lambda c: -abs(c[1])):
        print(f"   {short(address)} تغيّرت حيازته {delta:+.2f}% من المعروض (مؤشر فقط، ليس شراءً/بيعاً مؤكداً)")
    entered, left = len(now.keys() - before.keys()), len(before.keys() - now.keys())
    if entered or left:
        print(f"   دخل القائمة {entered} وخرج منها {left}")
    if not (changes or entered or left):
        print("   لا تغيّر يُذكر")


# ============================================================
# التشغيل
# ============================================================

def scan_once(notifier) -> None:
    print("=" * 56)
    print("مراقبة الحيتان: عرض فقط، لا تؤثر في قرارات الغرفة ولا تنفذ أوامر")
    print("وقت الفحص (UTC):", live_feed.now_iso())
    whales = load_whales()
    watched = {mint: symbol for symbol, mint, _ in live_feed.WATCHLIST}
    state = load_state()
    seed_followed(state)
    for mint, symbol in watched.items():
        if mint != WSOL:
            check_token(symbol, mint, state, whales, notifier)
            save_state(state)
    for wallet, label in whales.items():
        check_wallet(wallet, label, state, watched, notifier)
        save_state(state)
    tracked = [(w, i) for w, i in state["followed"].items() if w not in whales]
    if tracked:
        print(f"متابعة {len(tracked)} محفظة اكتُشفت من صفقات كبيرة (عرض فقط)")
    for wallet, info in tracked:
        check_wallet(wallet, short(wallet), state, watched, notifier)
        save_state(state)
    for mint, symbol in watched.items():
        if mint != WSOL:                # SOL عملة الشبكة، ولا قائمة حاملين لها بهذه الطريقة
            check_holders(symbol, mint, state)
            save_state(state)


def main(argv: List[str]) -> int:
    interval = None
    if argv:
        if len(argv) != 2 or argv[0] != "--loop" or not argv[1].isdigit():
            print("الاستخدام: python whale_feed.py [--loop ثوانٍ]")
            return 2
        interval = max(60, int(argv[1]))
    notifier = tr.Notifier()
    try:
        while True:
            scan_once(notifier)
            if interval is None:
                return 0
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\nأُوقفت المراقبة")
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
