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
import live_guard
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


def _has_pending_buys(swapper) -> bool:
    pending = getattr(swapper, "_pending_buys", None)
    return isinstance(pending, dict) and bool(pending)


def _sync_cash(room, swapper) -> None:
    """يصحّح الرصيد النقدي من الشبكة (الانزلاق والرسوم الفعلية) قبل كل دورة.

    رصيد SOL على الشبكة هو النقد غير المستثمر فقط (قيمة المراكز صارت عملات)، كما في المحاكاة بعد الشراء.
    خصم قيمة المراكز منه مرة أخرى كان يقلّل المتاح ويُظهر خسارة يومية غير حقيقية.
    """
    room.portfolio.cash_sol = max(0.0, _balance_sol(swapper))


def main(argv: List[str]) -> int:
    if "--i-understand" not in argv:
        print("مرفوض: أضف --i-understand لتأكيد أنك تتداول بأموال حقيقية.")
        return 2
    try:
        lock = live_guard.acquire_run_lock()      # نسختان على المحفظة نفسها قد تشتريان أو تبيعان مرتين
    except (live_guard.AlreadyRunning, OSError) as exc:
        print(f"مرفوض: {exc}")
        return 2
    with lock:
        return _run(argv)


def _run(argv: List[str]) -> int:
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
        # STOP.txt لا يمنع التشغيل: يمنع الشراء فقط (evaluate وbuy يفحصانه)، وتبقى مراقبة وقف المراكز المفتوحة.
        swapper.assert_allowed(False)
    except (live_executor.LiveTradingBlocked, live_executor.PendingSellsCorrupt,
            live_executor.PendingBuysCorrupt) as exc:
        print(f"الحي محظور: {exc}")
        return 2
    except ValueError:           # لا نطبع تفاصيل الخطأ: قد تحوي جزءاً من المفتاح
        print("الحي محظور: المفتاح السري غير صالح (المطلوب base58 بطول 64 بايت).")
        return 2
    if tr.emergency_stop_active():
        print("STOP.txt موجود: لن يُفتح أي دخول جديد، وتستمر مراقبة وقف المراكز المفتوحة إن وُجدت.")

    # الرصيد الحقيقي من الشبكة بدل القيمة الثابتة في الإعدادات
    try:
        cfg.start_sol = _balance_sol(swapper)
    except Exception as exc:  # noqa: BLE001 - لا traceback قد يكشف رابط RPC
        print(f"تعذرت قراءة رصيد المحفظة: {type(exc).__name__}: {tr.redact_secrets(str(exc))}")
        return 2
    live_feed.use_live_logs()          # سجلات حية منفصلة عن المحاكاة

    notifier = tr.Notifier()
    room = tr.ChiefOrchestrator(cfg, notifier)
    room.executor.enable_live(swapper)
    try:
        restored = room.executor.restore_live_state()
    except tr.LiveStateCorrupt as exc:
        try:
            live_guard.safety_stop(live_executor.STOP_FILE, "ملف المراكز الحية تالف: راجع المحفظة وlive_positions.json.")
        except OSError:
            pass
        print(f"تعذرت استعادة المراكز الحية: {exc} أُنشئ STOP.txt لمنع الدخول الجديد. "
              "راجع المحفظة وlive_positions.json يدوياً قبل أي تشغيل.")
        return 2
    if restored:
        print(f"استُعيد {restored} مركز حي من live_positions.json (الوقف يعمل عليها).")
    try:
        adopted = room.executor.adopt_pending_buys(swapper)
    except Exception as exc:  # noqa: BLE001 - لا نتابع دخولاً جديداً إن تعذر حسم شراء سابق
        try:
            live_guard.safety_stop(live_executor.STOP_FILE, "تعذر حسم شراء معلّق عند البدء: راجع المحفظة.")
        except OSError:
            pass
        print(f"تعذر حسم شراء معلّق: {type(exc).__name__}: {tr.redact_secrets(str(exc))} "
              "أُنشئ STOP.txt لمنع الدخول الجديد.")
        adopted = 0
    if adopted:
        print(f"استُعيد {adopted} شراء وصل ولم يكن مركزه محفوظاً (الوقف يعمل عليه).")
    print(f"المحفظة {swapper.address[:4]}...{swapper.address[-4:]} | الرصيد {cfg.start_sol:.5f} SOL | "
          f"سقف الصفقة {cfg.live_max_trade_sol} SOL | احتياطي الرسوم {cfg.gas_reserve_sol} SOL")
    if cfg.start_sol < cfg.gas_reserve_sol + cfg.min_trade_sol:
        print(f"الرصيد {cfg.start_sol:.5f} SOL أقل من احتياطي الرسوم {cfg.gas_reserve_sol} SOL "
              f"+ الحد الأدنى للصفقة {cfg.min_trade_sol} SOL: لن يُفتح دخول جديد حتى يزيد الرصيد.")

    interval = 300
    if "--loop" in argv:
        interval = max(60, int(argv[argv.index("--loop") + 1]))
    first_cycle = True
    recovery_error = None
    while True:
        # الشراء الذي يتأخر وصوله يُستعاد أثناء التشغيل، قبل مراقبة المراكز.
        if not first_cycle and _has_pending_buys(swapper):
            try:
                room.executor.adopt_pending_buys(swapper)
                recovery_error = None
            except Exception as exc:  # noqa: BLE001 - تبقى مراقبة المراكز المفتوحة
                swapper._halt_if_needed("تعذر حسم شراء معلّق أثناء التشغيل.")
                error = f"{type(exc).__name__}: {tr.redact_secrets(str(exc))}"
                if error != recovery_error:
                    notifier.send(f"[خطأ استعادة شراء] {error}")
                recovery_error = error
        first_cycle = False
        try:
            _sync_cash(room, swapper)
            live_feed.scan_once(room)
        except Exception as exc:  # noqa: BLE001 - لا نُسقط الحلقة؛ المراكز المفتوحة تحتاج مراقبة
            notifier.send(f"[خطأ تنفيذ] {type(exc).__name__}: {exc}")
        has_pending = _has_pending_buys(swapper)
        if "--loop" not in argv and not has_pending and not any(p.live for p in room.portfolio.positions.values()):
            return 0   # دورة واحدة فقط إن لم يبقَ مركز حي؛ وإلا نستمر بمراقبة الوقف
        if tr.emergency_stop_active() and not has_pending and not room.portfolio.positions:
            print("إيقاف طارئ ولا مراكز مفتوحة.")
            return 0
        time.sleep(interval)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
