"""مشغّل التداول الحقيقي (Jupiter + Jito). مقفل افتراضياً.

الاستخدام على جهازك (لا يعمل بدون كل الشروط):
    python run_live.py --i-understand --loop 300
سيسألك عن عبارة التأكيد والمفتاح السري (base58، 64 بايت) تفاعلياً. أو اضبطهما كمتغيرات بيئة:
    SOLANA_SECRET_KEY و TRADING_ROOM_LIVE=I_ACCEPT_REAL_LOSSES

نصائح قبل أول تشغيل: ابدأ بمحفظة منفصلة فيها مبلغ تقبل خسارته كاملاً.
الإيقاف الفوري: أنشئ ملف STOP.txt بجانب الملف (يمنع الدخول الجديد).
"""

import getpass
import warnings
import os
import sys
import time
from typing import List

import live_feed  # أولاً: يقرأ keys.txt ويضبط SOLANA_RPC_URL قبل أن يقرأه live_executor عند الاستيراد
import live_executor
import trading_room as tr


def _hidden_input(prompt: str) -> str:
    """إدخال مخفي؛ إن تعذّر إخفاء الحروف (بيئة بلا TTY) نرفض بدل أن يظهر المفتاح."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt).strip()
        except getpass.GetPassWarning:
            print("تعذّر إخفاء الإدخال في هذه البيئة؛ لن أطلب المفتاح هنا. "
                  "اضبط SOLANA_SECRET_KEY كمتغير بيئة بدلاً من ذلك.")
            return ""


def _balance_sol(swapper) -> float:
    res = live_executor._http(live_executor.SOLANA_RPC_URL, {
        "jsonrpc": "2.0", "id": 1, "method": "getBalance", "params": [swapper.address]})
    return res["result"]["value"] / live_executor.LAMPORTS_PER_SOL


def _sync_cash(room, swapper) -> None:
    """يصحّح الرصيد النقدي من الشبكة (الانزلاق والرسوم الفعلية) قبل كل دورة."""
    invested = sum(p.margin_sol for p in room.portfolio.positions.values() if p.live)
    room.portfolio.cash_sol = max(0.0, _balance_sol(swapper) - invested)


def main(argv: List[str]) -> int:
    if "--i-understand" not in argv:
        print("مرفوض: أضف --i-understand لتأكيد أنك تتداول بأموال حقيقية.")
        return 2
    cfg = tr.TradingConfig()
    cfg.paper_mode = False

    # للأجهزة بلا متغيرات بيئة (مثل Python3IDE على iPad): إدخال تفاعلي، لا يُخزَّن ولا يُطبع
    if os.environ.get("TRADING_ROOM_LIVE") != live_executor.LIVE_ENV_VALUE:
        typed = input(f"اكتب {live_executor.LIVE_ENV_VALUE} للتأكيد (أي شيء آخر يلغي): ").strip()
        if typed != live_executor.LIVE_ENV_VALUE:
            print("أُلغي التشغيل.")
            return 2
        os.environ["TRADING_ROOM_LIVE"] = typed
    secret = os.environ.get("SOLANA_SECRET_KEY") or _hidden_input("المفتاح السري (لن يظهر): ")
    if not secret:
        return 2
    try:
        swapper = live_executor.LiveSwapper(cfg, secret)
        swapper.assert_allowed(tr.emergency_stop_active())
    except live_executor.LiveTradingBlocked as exc:
        print(f"الحي محظور: {exc}")
        return 2

    # الرصيد الحقيقي من الشبكة بدل القيمة الثابتة في الإعدادات
    cfg.start_sol = _balance_sol(swapper)
    live_feed.CLOSED_LOG = os.path.join(live_feed.HERE, "closed_trades_live.csv")  # سجل حي منفصل عن المحاكاة

    notifier = tr.Notifier()
    room = tr.ChiefOrchestrator(cfg, notifier)
    room.executor.enable_live(swapper)
    restored = room.executor.restore_live_state()
    if restored:
        print(f"استُعيد {restored} مركز حي من live_positions.json (الوقف يعمل عليها).")
    print(f"المحفظة {swapper.address[:4]}...{swapper.address[-4:]} | الرصيد {cfg.start_sol:.5f} SOL | "
          f"سقف الصفقة {cfg.live_max_trade_sol} SOL | احتياطي الرسوم {cfg.gas_reserve_sol} SOL")

    interval = 300
    if "--loop" in argv:
        interval = max(60, int(argv[argv.index("--loop") + 1]))
    while True:
        try:
            _sync_cash(room, swapper)
            live_feed.scan_once(room)
        except Exception as exc:  # noqa: BLE001 - لا نُسقط الحلقة؛ المراكز المفتوحة تحتاج مراقبة
            notifier.send(f"[خطأ تنفيذ] {type(exc).__name__}: {exc}")
        if "--loop" not in argv and not any(p.live for p in room.portfolio.positions.values()):
            return 0   # دورة واحدة فقط إن لم يبقَ مركز حي؛ وإلا نستمر بمراقبة الوقف
        if tr.emergency_stop_active() and not room.portfolio.positions:
            print("إيقاف طارئ ولا مراكز مفتوحة.")
            return 0
        time.sleep(interval)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
