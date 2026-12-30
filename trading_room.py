# -*- coding: utf-8 -*-
"""
trading_room.py
غرفة تداول متعددة الوكلاء (Multi-Agent Trading Room)

- يعمل بمكتبات بايثون القياسية فقط (بدون تثبيت أي حزمة).
- الوضع الافتراضي محاكاة (paper_mode = True): لا يُرسَل أي أمر حقيقي عند تشغيل هذا الملف أو live_feed.py.
- التداول الحقيقي لا يبدأ إلا من run_live.py وبعد كل بوابات التأكيد فيه.
- لا يحتوي الملف على أي مفاتيح خاصة أو كلمات سر أو عبارات استرداد للمحفظة.
- مفتاح إيقاف طارئ: إنشاء ملف STOP.txt بجانب هذا الملف يمنع أي دخول جديد، وحذفه يستأنف العمل.
- التشغيل بلا معاملات يستخدم بيانات تجريبية؛ أما --live MINT فيقرأ بيانات حقيقية ويبقى محاكاة.
- هذا الملف تعليمي وتجريبي، وليس نصيحة استثمارية.
"""

from __future__ import annotations

import json
import math
import os
import re
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import jito_sender


# ============================================================
# 1) الإعدادات
# ============================================================

@dataclass
class TradingConfig:
    """كل القيم القابلة للتعديل في مكان واحد."""

    # --- وضع التشغيل ---
    paper_mode: bool = True               # True = محاكاة فقط (الافتراضي)

    # --- المحفظة (Phantom - شبكة Solana) ---
    network: str = "Solana"
    start_sol: float = 0.31284             # الرصيد الحالي بعملة SOL
    gas_reserve_sol: float = 0.10         # احتياطي الرسوم: لا يُلمس أبداً
    sol_price_usd: float = 57.9           # تقدير لسعر SOL، حدّثه يدوياً

    # --- توزيع رأس المال ---
    max_meme_alloc: float = 0.12          # 12% من المتاح كحد أقصى لصفقة الميم
    max_main_alloc: float = 0.20          # 20% من المتاح كحد أقصى للأصول الرئيسية
    min_trade_sol: float = 0.01           # أصغر صفقة مسموحة

    # --- Jito (الحد الأدنى للإكرامية 1000 lamports) ---
    # في المحاكاة تكلفة محسوبة فقط؛ وفي run_live.py تُدفع فعلياً.
    jito_tip_lamports: int = 10_000       # إكرامية Jito لكل صفقة (0.00001 SOL)

    # --- التنفيذ الحقيقي (مقفل افتراضياً، انظر live_executor.py) ---
    live_max_trade_sol: float = 0.02      # سقف حجم الصفقة الحية الواحدة
    live_slippage_bps: int = 300          # أقصى انزلاق مقبول: 3%

    # --- الرافعة المالية ---
    max_leverage_meme: float = 1.0        # ممنوعة تماماً على عملات الميم
    max_leverage_main: float = 2.0        # حد أقصى منخفض للأصول الرئيسية
    leverage_size_haircut: float = 0.50   # عند وجود رافعة يُخفَّض الحجم 50%

    # --- الأمان والمخاطر ---
    min_liquidity_usd: float = 50_000.0
    max_open_positions: int = 3
    daily_loss_limit_pct: float = 0.10    # إيقاف التداول عند خسارة 10% في اليوم

    # --- فلتر الحجم/السيولة (حجم 5 دقائق ÷ السيولة) ---
    hot_vol_liq_ratio: float = 1.0        # فوق هذه النسبة تبدأ عقوبة الدرجة
    max_vol_liq_ratio: float = 3.0        # فوقها يُرفض الميم (احتمال تداول وهمي أو ضخ)

    # --- إدارة الصفقة ---
    initial_stop_pct: float = 0.08        # وقف خسارة أولي: 8%
    breakeven_trigger_pct: float = 0.15   # عند ربح 15% ينتقل الوقف إلى نقطة الدخول
    trail_pct: float = 0.10               # الوقف المتحرك: 10% أسفل أعلى قمة

    # --- قاعدة الاتجاه (اختيرت على الفترة الأقدم وتحققت على الفترة الأحدث) ---
    # الدخول فقط إذا كان آخر إغلاق ساعة مكتملاً فوق متوسط 720 ساعة، والخروج إذا نزل تحته.
    # مع هذه القاعدة يبقى الوقف الأولي 8%، ولا يُستخدم التأمين ولا الوقف المتحرك (كما في الاختبار).
    trend_rule: bool = True
    trend_window_hours: int = 720

    # --- قرار الغرفة ---
    entry_threshold: float = 65.0         # الحد الأدنى للدرجة المرجحة للدخول
    weights: Dict[str, float] = field(default_factory=lambda: {
        "whale": 0.15,
        "meme": 0.20,
        "news": 0.15,
        "technical": 0.20,
        "leverage": 0.05,
        "portfolio": 0.05,
        "risk": 0.20,
    })


# ============================================================
# 2) هياكل البيانات
# ============================================================

@dataclass
class Opportunity:
    """بيانات فرصة تداول، تُمرَّر لكل الوكلاء."""
    symbol: str
    category: str                     # "meme" أو "main"
    price: float                      # سعر الدخول المقترح
    liquidity_usd: float
    volume_5m_usd: float
    mint_revoked: bool                # هل أُلغيت صلاحية الإصدار Mint Authority؟
    freeze_revoked: bool              # هل أُلغيت صلاحية التجميد Freeze Authority؟
    whale_events: List[dict]          # {"wallet", "action": buy/sell, "sol", "smart", "early"}
    news: List[Tuple[str, float]]     # (عنوان الخبر، وزنه من -1 إلى +1)
    price_history: List[float]        # أسعار سابقة (10 قيم على الأقل)
    requested_leverage: float = 1.0
    # حقول من بيانات حقيقية (None = غير معروف، وغير المعروف يُعامل بحذر)
    top10_pct: Optional[float] = None          # نسبة أعلى 10 حاملين من المعروض
    sell_slippage_pct: Optional[float] = None  # انزلاق بيع 500 دولار (Jupiter)
    risky_extensions: List[str] = field(default_factory=list)  # امتدادات Token-2022 الخطرة
    data_source: str = "demo"                  # "demo" أو "live"
    mint: str = ""                             # عنوان العملة (مطلوب للتنفيذ الحقيقي)


@dataclass
class AgentReport:
    """تقرير موحد يرسله كل وكيل إلى المدير العام."""
    agent: str
    verdict: str                      # PASS / WARN / FAIL
    score: float                      # من 0 إلى 100
    reasons: List[str] = field(default_factory=list)
    data: dict = field(default_factory=dict)
    veto: bool = False                # فيتو: يلغي الصفقة فوراً


@dataclass
class Position:
    """صفقة مفتوحة."""
    symbol: str
    entry: float
    margin_sol: float                 # الهامش المستثمر بعملة SOL
    leverage: float
    stop: float                       # سعر الوقف الحالي
    peak: float                       # أعلى سعر وصلت إليه الصفقة
    last_price: float
    breakeven: bool = False           # هل تم تأمين الصفقة؟
    mint: str = ""                    # للتنفيذ الحقيقي فقط
    token_amount: int = 0             # كمية العملة المشتراة (وحدات صغرى) للتنفيذ الحقيقي
    live: bool = False
    fee_sol: float = 0.0              # إكرامية Jito المدفوعة (تدخل في الربح/الخسارة المعلنة)
    cost_sol: float = 0.0             # (حي) SOL المدفوع فعلياً عند الشراء شاملاً الرسوم

    def market_value(self) -> float:
        """القيمة الحالية للهامش بعد احتساب الربح أو الخسارة."""
        ret = (self.last_price - self.entry) / self.entry * self.leverage
        return max(0.0, self.margin_sol * (1 + ret))


@dataclass
class ClosedTrade:
    """سجل صفقة مغلقة."""
    symbol: str
    entry: float
    exit_price: float
    pnl_pct: float                    # الربح أو الخسارة بالنسبة المئوية (بعد الرافعة)
    pnl_sol: float                    # الربح أو الخسارة بعملة SOL
    leverage: float
    reason: str

    def pnl_usd(self, sol_price_usd: float) -> float:
        """تحويل الربح إلى دولار تقريبي."""
        return self.pnl_sol * sol_price_usd


@dataclass
class Decision:
    """قرار المدير العام النهائي لكل فرصة."""
    symbol: str
    action: str                       # ENTER أو IGNORE
    weighted_score: float
    reason: str
    size_sol: float
    leverage: float
    reports: List[AgentReport] = field(default_factory=list)


# ============================================================
# 3) دوال مساعدة
# ============================================================

def clamp(value: float, low: float, high: float) -> float:
    """يحصر القيمة بين حدين."""
    return max(low, min(high, value))


def verdict_from_score(score: float) -> str:
    """يحوّل الدرجة إلى تقييم نصي."""
    if score >= 60:
        return "PASS"
    if score >= 40:
        return "WARN"
    return "FAIL"


def make_report(agent: str, score: float, reasons: List[str],
                data: Optional[dict] = None, veto: bool = False) -> AgentReport:
    """دالة مساعدة لإنشاء تقرير موحد."""
    score = round(clamp(score, 0.0, 100.0), 1)
    verdict = "FAIL" if veto else verdict_from_score(score)
    return AgentReport(agent=agent, verdict=verdict, score=score,
                       reasons=list(reasons), data=dict(data or {}), veto=veto)


def security_problems(opp: Opportunity, cfg: TradingConfig) -> List[str]:
    """فلتر أمان موحد لكل التصنيفات؛ التصنيف لا يعفي من فحوص السلامة."""
    problems = []
    for label, value in (("السعر", opp.price), ("السيولة", opp.liquidity_usd),
                         ("حجم 5 دقائق", opp.volume_5m_usd)):
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value < 0):
            problems.append(f"بيانات غير صالحة: {label} = {value!r}")
    if problems:
        return problems
    if opp.price <= 0:
        problems.append("بيانات غير صالحة: السعر صفر")
    if opp.liquidity_usd < cfg.min_liquidity_usd:
        problems.append(f"سيولة ${opp.liquidity_usd:,.0f} أقل من الحد ${cfg.min_liquidity_usd:,.0f}")
    if not opp.mint_revoked:
        problems.append("صلاحية Mint Authority لم تُلغَ (يمكن إصدار عملات جديدة)")
    if not opp.freeze_revoked:
        problems.append("صلاحية Freeze Authority لم تُلغَ (يمكن تجميد المحافظ)")
    ratio = opp.volume_5m_usd / max(opp.liquidity_usd, 1.0)
    if ratio > cfg.max_vol_liq_ratio:
        problems.append(
            f"حجم 5 دقائق {ratio:.1f} ضعف السيولة (الحد {cfg.max_vol_liq_ratio:.1f}): احتمال تداول وهمي أو ضخ"
        )
    # فحوص البيانات الحقيقية (تُتخطى في البيانات التجريبية لأنها None)
    if opp.risky_extensions:
        problems.append("امتدادات Token-2022 خطرة: " + ", ".join(opp.risky_extensions))
    if opp.top10_pct is not None and opp.top10_pct > 40.0:
        problems.append(f"أعلى 10 حاملين يملكون {opp.top10_pct:.0f}% من المعروض (الحد 40%)")
    if opp.sell_slippage_pct is not None and opp.sell_slippage_pct > 10.0:
        problems.append(f"انزلاق بيع 500 دولار {opp.sell_slippage_pct:.1f}% (الحد 10%)")
    return problems


SECRET_ENV_NAMES = ("SOLANA_SECRET_KEY", "TELEGRAM_BOT_TOKEN", "JUPITER_API_KEY",
                    "HELIUS_API_KEY", "CRYPTOPANIC_TOKEN")
_SECRET_PATTERNS = (
    re.compile(r"((?:api[-_]?key|auth_token|access_token|token)=)[^&'\"\n]+", re.IGNORECASE),
    re.compile(r"(/bot)[^/\n]+(?=/)"),
)


def redact_secrets(text: str) -> str:
    """يحجب المفاتيح من أي نص قبل طباعته أو إرساله (رسائل أخطاء urllib قد تحمل الرابط أو الترويسة كاملة)."""
    text = str(text)
    values = [os.environ.get(name, "").strip() for name in SECRET_ENV_NAMES]
    # بعض مزودي RPC يضعون المفتاح داخل مسار الرابط لا في الاستعلام
    try:
        values.append(urllib.parse.urlsplit(os.environ.get("SOLANA_RPC_URL", "")).path.strip("/"))
    except ValueError:
        pass
    for value in values:
        if len(value) >= 6:
            for form in (value, repr(value)[1:-1]):   # الترويسات تُطبع بصيغة repr
                text = text.replace(form, "***")
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(r"\1***", text)
    return text


def _url_host(url: str) -> str:
    """اسم المضيف فقط: المسار والاستعلام قد يحملان مفتاحاً."""
    try:
        return urllib.parse.urlsplit(url).hostname or "؟"
    except ValueError:
        return "؟"


STOP_FILE_NAME = "STOP.txt"
WSOL_MINT = "So11111111111111111111111111111111111111112"


def emergency_stop_active() -> bool:
    """مفتاح الإيقاف الطارئ: وجود ملف STOP.txt بجانب هذا السكربت يمنع أي دخول جديد.
    أنشئ الملف (فارغاً) لإيقاف الغرفة، واحذفه لاستئنافها. وقف الخسارة للصفقات المفتوحة يعمل كالمعتاد."""
    try:
        base = os.path.dirname(os.path.abspath(__file__))
    except NameError:
        base = os.getcwd()
    return os.path.exists(os.path.join(base, STOP_FILE_NAME))


# ============================================================
# 4) المحفظة
# ============================================================

class Portfolio:
    """إدارة رصيد المحفظة والصفقات المفتوحة والمغلقة."""

    def __init__(self, cfg: TradingConfig):
        self.cfg = cfg
        self.cash_sol = cfg.start_sol               # الرصيد الكلي (يشمل الاحتياطي)
        self.positions: Dict[str, Position] = {}
        self.closed: List[ClosedTrade] = []
        self.traded_symbols: set = set()            # لمنع تكرار الصفقات في الجلسة
        self.day_start_equity = self.equity()

    def available_sol(self) -> float:
        """المتاح للتداول = الرصيد الكلي - احتياطي الرسوم."""
        return max(0.0, self.cash_sol - self.cfg.gas_reserve_sol)

    def equity(self) -> float:
        """القيمة الإجمالية = النقد + القيمة الحالية للصفقات المفتوحة."""
        return self.cash_sol + sum(p.market_value() for p in self.positions.values())

    def daily_pnl_pct(self) -> float:
        """نسبة الربح أو الخسارة اليومية."""
        if self.day_start_equity <= 0:
            return 0.0
        return (self.equity() - self.day_start_equity) / self.day_start_equity


# ============================================================
# 5) التنبيهات (الطرفية دائماً، و Telegram إن كان مضبوطاً)
# ============================================================

def send_telegram(token: str, chat_id: str, text: str) -> bool:
    """يرسل رسالة عبر Telegram Bot. لا يوقف البرنامج عند الفشل."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
    try:
        with urllib.request.urlopen(url, data=data, timeout=10) as resp:
            return resp.getcode() == 200
    except Exception as exc:
        print(f"[Telegram] تعذّر الإرسال: {redact_secrets(exc)}")
        return False


class Notifier:
    """ينشر كل تنبيه في الطرفية، ويرسله إلى Telegram إذا كانت المتغيرات مضبوطة."""

    def __init__(self):
        self.token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        self.chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.token and self.chat_id)

    def send(self, text: str) -> bool:
        text = redact_secrets(text)
        print(text)
        if not self.telegram_enabled:
            return False
        return send_telegram(self.token, self.chat_id, text)


# ============================================================
# 6) الوكلاء (1 إلى 7)
# ============================================================

class Agent:
    """الصنف الأساسي لكل وكيل يمنح درجة."""

    name = "Agent"

    def __init__(self, cfg: TradingConfig):
        self.cfg = cfg

    def analyze(self, opp: Opportunity, ctx: dict) -> AgentReport:
        raise NotImplementedError


class WhaleTracker(Agent):
    """الوكيل 1: متابعة الحيتان والمحافظ الذكية ودخولها المبكر."""

    name = "Whale & Smart Money"

    def analyze(self, opp: Opportunity, ctx: dict) -> AgentReport:
        # أحداث proxy ليست صفقات حيتان مؤكدة؛ لا تدخل في الحساب أو الدرجة.
        # تُعرض كمعلومة فقط. الأحداث الفعلية الواردة عبر whale_events هي وحدها المحتسبة.
        actual_events = [e for e in opp.whale_events if not e.get("proxy")]
        proxy_events = [e for e in opp.whale_events if e.get("proxy")]
        buys = sum(e["sol"] for e in actual_events if e.get("action") == "buy")
        sells = sum(e["sol"] for e in actual_events if e.get("action") == "sell")
        smart_early = sum(
            1 for e in actual_events
            if e.get("action") == "buy" and e.get("smart") and e.get("early")
        )
        total = buys + sells
        if total == 0:
            reasons = ["لا توجد أحداث شراء/بيع فعلية مؤكدة من whale_feed"]
            data = {}
            if proxy_events:
                change = proxy_events[0].get("change_pct", 0.0)
                reasons.append(
                    f"معلومة proxy فقط: تغيّر الحيازة {change:+.2f}%؛ "
                    "لا تُعامل كشراء أو بيع"
                )
                data["proxy_change_pct"] = change
            return make_report(self.name, 40, reasons, data)

        net = (buys - sells) / total
        score = 50 + 35 * net + 5 * min(smart_early, 3)
        reasons = [
            f"شراء {buys:.2f} SOL مقابل بيع {sells:.2f} SOL",
            f"محافظ ذكية دخلت مبكراً: {smart_early}",
        ]
        return make_report(self.name, score, reasons,
                           {"buys_sol": buys, "sells_sol": sells, "smart_early": smart_early})


class MemeScanner(Agent):
    """الوكيل 2: فحص عملات الميم والزخم، مع فلتر أمان صارم."""

    name = "Meme & Momentum"

    def analyze(self, opp: Opportunity, ctx: dict) -> AgentReport:
        ratio = opp.volume_5m_usd / max(opp.liquidity_usd, 1.0)   # نسبة حجم/سيولة
        data = {"vol_liq_ratio": round(ratio, 3)}

        problems = security_problems(opp, self.cfg)
        if problems:
            return make_report(self.name, 0, ["فشل فلتر الأمان:"] + problems, data)

        if ratio <= 0.5:
            score = ratio * 200                          # نسبة 0.5 تعطي 100
            note = f"نسبة الحجم/السيولة {ratio:.2f}"
        elif ratio <= self.cfg.hot_vol_liq_ratio:
            score = 100.0
            note = f"نسبة الحجم/السيولة {ratio:.2f}"
        else:                                            # مرتفعة جداً: تنزل الدرجة إلى 0 عند الحد الأقصى
            span = max(self.cfg.max_vol_liq_ratio - self.cfg.hot_vol_liq_ratio, 1e-9)
            score = clamp(100 * (1 - (ratio - self.cfg.hot_vol_liq_ratio) / span), 0.0, 100.0)
            note = f"نسبة الحجم/السيولة {ratio:.2f} مرتفعة جداً (احتمال تداول وهمي)"
        return make_report(self.name, score, [note], data)


class NewsSentiment(Agent):
    """الوكيل 3: درجة المشاعر من -100 إلى +100، مع عقوبة للأخبار السلبية الحرجة."""

    name = "News & Sentiment"
    CRITICAL_WORDS = ("exploit", "hack", "rug", "scam", "drain", "delist", "lawsuit")

    def analyze(self, opp: Opportunity, ctx: dict) -> AgentReport:
        if not opp.news:
            return make_report(self.name, 50, ["لا توجد أخبار"], {"sentiment": 0})

        raw = sum(w for _, w in opp.news) / len(opp.news) * 100   # من -100 إلى +100
        reasons = []

        critical = [t for t, _ in opp.news
                    if any(k in t.lower() for k in self.CRITICAL_WORDS)]
        if critical:
            raw -= 40                                             # عقوبة الأخبار الحرجة
            reasons.append(f"أخبار سلبية حرجة: {len(critical)}")

        sentiment = round(clamp(raw, -100, 100), 1)
        score = (sentiment + 100) / 2                             # تحويل إلى 0..100 للترجيح
        reasons.insert(0, f"درجة المشاعر: {sentiment:+.1f} من 100")
        return make_report(self.name, score, reasons, {"sentiment": sentiment})


class TechnicalAnalyst(Agent):
    """الوكيل 4: جودة نقطة الدخول، الزخم، والدعم والمقاومة."""

    name = "Technical & Quant"

    def analyze(self, opp: Opportunity, ctx: dict) -> AgentReport:
        h = opp.price_history
        if len(h) < 10:
            return make_report(self.name, 50, ["بيانات تاريخية غير كافية (أقل من 10)"])

        last = h[-1]
        sma5 = sum(h[-5:]) / 5
        sma10 = sum(h[-10:]) / 10
        momentum = (last - h[-5]) / h[-5]                 # زخم آخر 5 فترات
        support = min(h[-10:])
        resistance = max(h[-10:])
        dist_support = (last - support) / support         # البعد عن الدعم
        rsi = self._rsi(h[-11:])

        score = 50.0
        reasons = []
        if last > sma5 > sma10:
            score += 15
            reasons.append("السعر فوق المتوسطين (اتجاه صاعد)")
        score += clamp(momentum * 200, -20, 20)
        reasons.append(f"زخم 5 فترات {momentum * 100:+.1f}%")
        if dist_support > 0.20:
            score -= 15
            reasons.append(f"سعر ممتد {dist_support * 100:.0f}% فوق الدعم (دخول متأخر)")
        elif dist_support < 0.05:
            score += 10
            reasons.append("نقطة دخول قريبة من الدعم")
        if rsi > 80:
            score -= 10
            reasons.append(f"RSI {rsi:.0f} في منطقة تشبع شرائي")

        data = {"sma5": sma5, "sma10": sma10, "support": support,
                "resistance": resistance, "rsi": round(rsi, 1)}
        return make_report(self.name, score, reasons, data)

    @staticmethod
    def _rsi(prices: List[float]) -> float:
        """مؤشر القوة النسبية المبسط."""
        changes = [b - a for a, b in zip(prices, prices[1:])]
        gains = sum(c for c in changes if c > 0) / len(changes)
        losses = -sum(c for c in changes if c < 0) / len(changes)
        if losses == 0:
            return 100.0
        rs = gains / losses
        return 100 - 100 / (1 + rs)


class LeverageController(Agent):
    """الوكيل 5: يمنع الرافعة على الميم، ويحدد سقفاً منخفضاً للأصول الرئيسية."""

    name = "Leverage & Perps"

    def analyze(self, opp: Opportunity, ctx: dict) -> AgentReport:
        cap = self.cfg.max_leverage_meme if opp.category == "meme" else self.cfg.max_leverage_main
        requested = max(1.0, opp.requested_leverage)
        allowed = min(requested, cap)
        ctx["leverage"] = allowed                         # يقرؤها وكيل التوزيع لتخفيض الحجم

        reasons = [f"طلب {requested:.1f}x - السقف {cap:.1f}x - المعتمد {allowed:.1f}x"]
        if allowed < requested:
            reasons.append("تم خفض الرافعة تلقائياً")
        score = 100.0 if allowed == requested else 50.0
        return make_report(self.name, score, reasons, {"allowed_leverage": allowed})


class PortfolioAllocator(Agent):
    """الوكيل 6: يوزع المتاح بعد خصم احتياطي الرسوم."""

    name = "Portfolio Allocator"

    def analyze(self, opp: Opportunity, ctx: dict) -> AgentReport:
        portfolio: Portfolio = ctx["portfolio"]
        available = portfolio.available_sol()
        pct = self.cfg.max_meme_alloc if opp.category == "meme" else self.cfg.max_main_alloc
        size = available * pct

        reasons = [
            f"المتاح {available:.6f} SOL بعد احتياطي {self.cfg.gas_reserve_sol:.2f}",
            f"سقف الصفقة {pct * 100:.0f}% = {size:.6f} SOL",
        ]
        if ctx.get("leverage", 1.0) > 1.0:
            size *= (1 - self.cfg.leverage_size_haircut)
            reasons.append(f"تخفيض الحجم {self.cfg.leverage_size_haircut * 100:.0f}% بسبب الرافعة")

        size = min(round(size, 6), available)            # لا يتجاوز المتاح أبداً حتى مع التقريب
        ctx["size_sol"] = size
        score = 100.0 if size >= self.cfg.min_trade_sol else 30.0
        return make_report(self.name, score, reasons,
                           {"size_sol": size, "available_sol": round(available, 6)})


class RiskGuardian(Agent):
    """الوكيل 7: الحدود الصارمة. يرفض أي صفقة مكررة أو غير آمنة أو صغيرة جداً."""

    name = "Risk & Guardrails"

    def analyze(self, opp: Opportunity, ctx: dict) -> AgentReport:
        portfolio: Portfolio = ctx["portfolio"]
        cfg = self.cfg
        blocks = []

        if portfolio.daily_pnl_pct() <= -cfg.daily_loss_limit_pct:
            blocks.append(f"بلغت الخسارة اليومية حد {cfg.daily_loss_limit_pct * 100:.0f}% والتداول موقوف")
        repeat = opp.symbol in portfolio.traded_symbols and not cfg.trend_rule
        if opp.symbol in portfolio.positions or repeat:
            # قاعدة الاتجاه تعيد الدخول عندما يعود السعر فوق المتوسط، كما في اختبارها التاريخي.
            blocks.append("صفقة مكررة لنفس العملة")
        if len(portfolio.positions) >= cfg.max_open_positions:
            blocks.append(f"بلغ عدد الصفقات المفتوحة الحد ({cfg.max_open_positions})")
        if ctx.get("size_sol", 0.0) < cfg.min_trade_sol:
            blocks.append(f"حجم الصفقة أصغر من الحد الأدنى {cfg.min_trade_sol} SOL")
        blocks.extend(security_problems(opp, cfg))

        if blocks:
            return make_report(self.name, 0, ["مرفوضة: " + b for b in blocks],
                               {"blocked": True}, veto=True)

        invested = sum(p.margin_sol for p in portfolio.positions.values())
        exposure = invested / max(portfolio.equity(), 1e-9)
        score = max(40.0, 100 - exposure * 100)
        return make_report(self.name, score,
                           [f"الحدود سليمة - التعرض الحالي {exposure * 100:.0f}%"],
                           {"blocked": False})


# ============================================================
# 7) وكيل التنفيذ (الوكيل 8)
# ============================================================

class LiveStateCorrupt(RuntimeError):
    """ملف المراكز الحية موجود لكن لا يمكن قراءته؛ لا يجوز افتراض عدم وجود مراكز."""


class ExecutionEngine:
    """الوكيل 8: فتح الصفقات، الوقف الأولي، التأمين (Breakeven)، والوقف المتحرك."""

    name = "Execution & Trailing Stop"

    def __init__(self, cfg: TradingConfig, portfolio: Portfolio, notifier: Notifier):
        self.cfg = cfg
        self.portfolio = portfolio
        self.notifier = notifier
        self.swapper = None   # منفّذ حقيقي اختياري (LiveSwapper)

    def open_position(self, opp: Opportunity, size_sol: float, leverage: float) -> Position:
        """يفتح صفقة. في هذا الملف تكون محاكاة فقط."""
        if not self.cfg.paper_mode:
            return self._open_live(opp, size_sol, leverage)

        if emergency_stop_active():
            raise RuntimeError("إيقاف طارئ: وُجد ملف STOP.txt، لا دخول جديد.")
        available = self.portfolio.available_sol()
        tip_lamports = jito_sender.clamp_tip(self.cfg.jito_tip_lamports)
        tip_sol = tip_lamports / jito_sender.LAMPORTS_PER_SOL
        if size_sol <= 0 or size_sol + tip_sol > available + 1e-9:
            raise RuntimeError(
                f"حجم الصفقة {size_sol:.6f} SOL + إكرامية Jito {tip_sol:.6f} SOL "
                f"يتجاوز المتاح {available:.6f} SOL "
                f"(احتياطي الرسوم {self.cfg.gas_reserve_sol:.2f} SOL محمي)."
            )

        stop = opp.price * (1 - self.cfg.initial_stop_pct)
        pos = Position(symbol=opp.symbol, entry=opp.price, margin_sol=size_sol,
                       leverage=leverage, stop=stop, peak=opp.price, last_price=opp.price,
                       fee_sol=tip_sol)
        self.portfolio.cash_sol -= size_sol + tip_sol   # الإكرامية تكلفة ضائعة في المحاكاة
        self.portfolio.positions[opp.symbol] = pos
        self.portfolio.traded_symbols.add(opp.symbol)
        self.notifier.send(
            f"[فتح صفقة - محاكاة] {opp.symbol} | دخول {opp.price:.8f} | "
            f"حجم {size_sol:.6f} SOL | رافعة {leverage:.1f}x | وقف أولي {stop:.8f} | "
            f"إكرامية Jito {tip_lamports} lamports (محاكاة، لا إرسال)"
        )
        return pos

    def _open_live(self, opp: Opportunity, size_sol: float, leverage: float) -> Position:
        """شراء حقيقي عبر Jupiter + Jito. يرفض ما لم تتحقق كل بوابات الأمان."""
        if self.swapper is None:
            raise RuntimeError("التنفيذ الحقيقي غير مهيّأ (لا swapper). استخدم enable_live().")
        if leverage > 1.0:
            raise RuntimeError("الرافعة غير مدعومة في التنفيذ الحقيقي (spot فقط).")
        if not opp.mint:
            raise RuntimeError("لا يوجد عنوان mint للعملة.")
        tip_sol = jito_sender.clamp_tip(self.cfg.jito_tip_lamports) / jito_sender.LAMPORTS_PER_SOL
        size_sol = min(size_sol, self.cfg.live_max_trade_sol)   # السقف الحي: نقلّص ولا نرفض
        available = self.portfolio.available_sol()
        if size_sol < self.cfg.min_trade_sol or size_sol + tip_sol > available + 1e-9:
            raise RuntimeError("الحجم + الإكرامية خارج المتاح أو أقل من الحد الأدنى (احتياطي الرسوم محمي).")
        stop = opp.price * (1 - self.cfg.initial_stop_pct)
        # يُحفظ مع الشراء المعلّق حتى يمكن استعادة المركز إن انقطعت العملية قبل حفظه.
        self.swapper._buy_meta = {"symbol": opp.symbol, "entry": opp.price, "stop": stop}
        try:
            fill = self.swapper.buy(opp.mint, size_sol, emergency_stop_active())
        finally:
            self.swapper._buy_meta = None
        spent = fill.sol_delta / jito_sender.LAMPORTS_PER_SOL if fill.sol_delta > 0 else size_sol + tip_sol
        pos = Position(symbol=opp.symbol, entry=opp.price, margin_sol=size_sol, leverage=1.0,
                       stop=stop, peak=opp.price, last_price=opp.price,
                       mint=opp.mint, token_amount=fill.out_amount, live=True,
                       fee_sol=max(0.0, spent - size_sol), cost_sol=spent)
        self.portfolio.cash_sol -= spent
        self.portfolio.positions[opp.symbol] = pos
        self.portfolio.traded_symbols.add(opp.symbol)
        self.save_live_state()
        clear = getattr(self.swapper, "clear_pending_buy", None)
        if clear is not None:
            clear(opp.mint)
        self.notifier.send(
            f"[فتح صفقة - حقيقي] {opp.symbol} | حجم {size_sol:.6f} SOL | "
            f"وقف أولي {stop:.8f} | tx {fill.signature}")
        return pos

    LIVE_STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "live_positions.json")

    def save_live_state(self) -> None:
        """يحفظ المراكز الحية على القرص؛ بدونه يضيع الوقف عند إعادة تشغيل البرنامج."""
        data = {sym: vars(p) for sym, p in self.portfolio.positions.items() if p.live}
        tmp = self.LIVE_STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, self.LIVE_STATE_FILE)

    def restore_live_state(self) -> int:
        """يستعيد المراكز الحية المحفوظة. يُرجع عددها."""
        try:
            with open(self.LIVE_STATE_FILE, encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return 0
        except ValueError as exc:       # يشمل JSONDecodeError
            raise LiveStateCorrupt(
                f"{os.path.basename(self.LIVE_STATE_FILE)} تالف ولا يمكن قراءته.") from exc
        # ملف موجود لكنه تالف: لا نفترض أنه لا مراكز، فقد يكون هناك مركز حي بلا مراقبة.
        if not isinstance(data, dict):
            raise LiveStateCorrupt(f"{os.path.basename(self.LIVE_STATE_FILE)} ليس بالصيغة المتوقعة.")
        restored = {}
        try:
            for sym, raw in data.items():
                restored[sym] = Position(**raw)
        except TypeError as exc:
            raise LiveStateCorrupt(
                f"{os.path.basename(self.LIVE_STATE_FILE)} يحوي مركزاً بصيغة غير متوقعة.") from exc
        for sym, pos in restored.items():
            self.portfolio.positions[sym] = pos
            self.portfolio.traded_symbols.add(sym)
        return len(restored)


    def _warn_pending_buy(self, swapper, mint: str, kind: str, message: str) -> None:
        warnings = getattr(self, "_pending_buy_warnings", None)
        if warnings is None:
            warnings = self._pending_buy_warnings = {}
        record = getattr(swapper, "_pending_buys", {}).get(mint, {})
        key = (kind, record.get("sent_at"), record.get("signature"))
        if warnings.get(mint) != key:
            warnings[mint] = key
            self.notifier.send(message)

    def adopt_pending_buys(self, swapper) -> int:
        """يستعيد شراءً حياً وصل ولم يُحفظ مركزه، ويمنع الدخول الجديد إن بقي الشراء غير محسوم.

        يُرجع عدد المراكز التي استُعيدت. لا يرسل أي شراء.
        """
        adopted = 0
        warnings = getattr(self, "_pending_buy_warnings", {})
        for old_mint in list(warnings):
            if old_mint not in getattr(swapper, "_pending_buys", {}):
                del warnings[old_mint]
        settled = swapper.settle_pending_buys()
        for mint, status, fill, pending in settled:
            symbol = pending.get("symbol") or ""
            if symbol and symbol in self.portfolio.positions:
                swapper.clear_pending_buy(mint)
                continue
            if status == "landed":
                if not symbol or pending.get("entry") in (None, 0):
                    swapper._halt_if_needed(f"شراء وصل ولم يُعرف مركزه: {mint}")
                    self._warn_pending_buy(swapper, mint, "missing",
                        f"[تحذير] شراء {mint} وصل ولم تُحفظ بيانات المركز. أُنشئ STOP.txt. راجع المحفظة يدوياً.")
                    continue
                entry = float(pending["entry"])
                stop = float(pending["stop"]) if pending.get("stop") else entry * (1 - self.cfg.initial_stop_pct)
                size_sol = float(pending.get("size_sol") or 0.0)
                spent = fill.sol_delta / jito_sender.LAMPORTS_PER_SOL if fill.sol_delta > 0 else size_sol
                pos = Position(symbol=symbol, entry=entry, margin_sol=size_sol, leverage=1.0,
                               stop=stop, peak=entry, last_price=entry,
                               mint=mint, token_amount=fill.out_amount, live=True,
                               fee_sol=max(0.0, spent - size_sol), cost_sol=spent)
                self.portfolio.positions[symbol] = pos
                self.portfolio.traded_symbols.add(symbol)
                self.save_live_state()
                swapper.clear_pending_buy(mint)
                adopted += 1
                self.notifier.send(
                    f"[استعادة شراء] {symbol} وصل بعد انقطاع قبل حفظ المركز. أُعيد تحت مراقبة الوقف.")
            elif status == "unresolved":
                swapper._halt_if_needed(f"شراء غير محسوم: {pending.get('signature') or mint}")
                self._warn_pending_buy(swapper, mint, "unresolved",
                    f"[تحذير] شراء سابق لـ {symbol or mint} ما زال معلّقاً. أُنشئ STOP.txt ولن يُرسل شراء ثانٍ.")
        return adopted

    def enable_live(self, swapper) -> None:
        """يربط منفّذ Jupiter/Jito. بدونه يبقى الحي مرفوضاً."""
        self.swapper = swapper

    def on_price(self, symbol: str, price: float) -> Optional[ClosedTrade]:
        """يُستدعى مع كل تحديث للسعر. يُرجع الصفقة المغلقة إن أُغلقت."""
        # Reject malformed feed ticks; never let NaN/inf/zero trigger or corrupt a stop.
        try:
            price = float(price)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(price) or price <= 0:
            return None

        pos = self.portfolio.positions.get(symbol)
        if pos is None:
            return None

        cfg = self.cfg
        pos.last_price = price
        pos.peak = max(pos.peak, price)
        gain = (price - pos.entry) / pos.entry

        # 1) التأمين: عند ربح 15% لا يقل الوقف عن نقطة الدخول
        # قاعدة الاتجاه المختبرة تستخدم الوقف الأولي فقط، بلا تأمين ولا وقف متحرك.
        if not cfg.trend_rule and not pos.breakeven and gain >= cfg.breakeven_trigger_pct:
            pos.breakeven = True
            self.notifier.send(
                f"[تأمين] {symbol} وصل +{gain * 100:.1f}% - الوقف لا يقل عن نقطة الدخول"
            )

        # 2) الوقف المتحرك: يتبع أعلى قمة بعد التأمين، ولا يتراجع أبداً
        if pos.breakeven:
            trailing = pos.peak * (1 - cfg.trail_pct)
            pos.stop = max(pos.stop, pos.entry, trailing)

        # 3) فحص الخروج
        if pos.leverage > 1 and gain * pos.leverage <= -0.9:
            return self.close_position(symbol, price, "تصفية قريبة (رافعة)")
        if price <= pos.stop:
            reason = "وقف متحرك" if pos.breakeven else "وقف خسارة أولي"
            return self.close_position(symbol, price, reason)
        if pos.live:
            # احفظ القمة والوقف المتحرك والتأمين، وإلا عادت بعد إعادة التشغيل إلى الوقف الأولي.
            try:
                self.save_live_state()
            except OSError as exc:
                self.notifier.send(f"[تحذير] تعذر حفظ حالة المركز الحي {symbol}: {type(exc).__name__}")
        return None

    def close_position(self, symbol: str, price: float, reason: str) -> ClosedTrade:
        """يغلق الصفقة ويحسب الربح أو الخسارة."""
        pos = self.portfolio.positions.get(symbol)
        live_proceeds = None
        if pos is not None and pos.live:
            # بيع حقيقي أولاً؛ إن فشل تبقى الصفقة مفتوحة ويُرفع الخطأ (لا نفترض الإغلاق)
            fill = self.swapper.sell(pos.mint, pos.token_amount)
            if fill.sol_delta > 0:
                live_proceeds = fill.sol_delta / jito_sender.LAMPORTS_PER_SOL   # الصافي الفعلي من الشبكة
        pos = self.portfolio.positions.pop(symbol)
        if live_proceeds is not None:
            # حي: الربح/الخسارة من SOL الفعلي (المستلم - المدفوع) لا من سعر التغذية
            self.portfolio.cash_sol += live_proceeds
            pnl_sol = live_proceeds - (pos.cost_sol or pos.margin_sol + pos.fee_sol)
            net_pct = pnl_sol / pos.cost_sol if pos.cost_sol else 0.0
        else:
            price_ret = (price - pos.entry) / pos.entry
            margin_ret = max(-1.0, price_ret * pos.leverage)     # لا تُخسر أكثر من الهامش
            gross_sol = pos.margin_sol * margin_ret
            self.portfolio.cash_sol += pos.margin_sol + gross_sol  # الإكرامية خُصمت من الرصيد عند الفتح
            pnl_sol = gross_sol - pos.fee_sol                      # الصافي المعلن بعد الإكرامية
            net_pct = pnl_sol / pos.margin_sol if pos.margin_sol else 0.0

        trade = ClosedTrade(
            symbol=symbol, entry=pos.entry, exit_price=price,
            pnl_pct=round(net_pct * 100, 2), pnl_sol=round(pnl_sol, 6),
            leverage=pos.leverage, reason=reason,
        )
        self.portfolio.closed.append(trade)
        if self.swapper is not None:
            self.save_live_state()
        self.notifier.send(
            f"[إغلاق] {symbol} | {trade.pnl_pct:+.2f}% | {trade.pnl_sol:+.6f} SOL | {reason}"
        )
        return trade


# ============================================================
# 8) المدير العام للغرفة (الوكيل 9)
# ============================================================

class ChiefOrchestrator:
    """الوكيل 9: المدير العام. يجمع التقارير بأوزان مرجّحة ويتخذ القرار النهائي."""

    name = "Chief Orchestrator"

    def __init__(self, cfg: TradingConfig, notifier: Notifier):
        self.cfg = cfg
        self.notifier = notifier
        self.portfolio = Portfolio(cfg)
        self.executor = ExecutionEngine(cfg, self.portfolio, notifier)

        # الوكلاء السبعة الذين يمنحون درجات، بالترتيب داخل غرفة النقاش
        self.pipeline = [
            ("whale", WhaleTracker(cfg)),
            ("meme", MemeScanner(cfg)),
            ("news", NewsSentiment(cfg)),
            ("technical", TechnicalAnalyst(cfg)),
            ("leverage", LeverageController(cfg)),
            ("portfolio", PortfolioAllocator(cfg)),
            ("risk", RiskGuardian(cfg)),
        ]

    def evaluate(self, opp: Opportunity, trend_ok: Optional[bool] = None) -> Decision:
        """يشغّل كل الوكلاء ثم يتخذ القرار: دخول أو تجاهل.

        trend_ok: مع قاعدة الاتجاه، True يعني أن آخر إغلاق ساعة فوق متوسط 720 ساعة.
        عندها يُسمح بالدخول حتى لو كانت الدرجة المرجحة دون الحد، لكن أي فيتو يمنع الدخول.
        None أو False يمنع الدخول الجديد.
        """
        if emergency_stop_active():
            reason = "إيقاف طارئ: ملف STOP.txt موجود"
            self.notifier.send(f"[إيقاف طارئ] {opp.symbol}: تجاهل - {reason}")
            return Decision(symbol=opp.symbol, action="IGNORE", weighted_score=0.0,
                            reason=reason, size_sol=0.0, leverage=1.0)

        if not self.cfg.paper_mode and opp.mint == WSOL_MINT:
            # الشراء الحقيقي يُدفع بـ SOL. نتجاهل بهدوء: رفع خطأ هنا يقطع الدورة فلا يُفحص وقف بقية المراكز.
            reason = "لا يمكن شراء SOL بـ SOL في التداول الحقيقي"
            self.notifier.send(f"[قرار الغرفة] {opp.symbol}: تجاهل - {reason}")
            return Decision(symbol=opp.symbol, action="IGNORE", weighted_score=0.0,
                            reason=reason, size_sol=0.0, leverage=1.0)

        ctx = {"portfolio": self.portfolio, "leverage": 1.0, "size_sol": 0.0}

        scored = []
        for key, agent in self.pipeline:
            scored.append((key, agent.analyze(opp, ctx)))

        total_weight = sum(self.cfg.weights.values())
        weighted = sum(self.cfg.weights[k] * rep.score for k, rep in scored) / total_weight
        vetoes = [rep for _, rep in scored if rep.veto]

        if vetoes:
            action, reason = "IGNORE", "فيتو - " + vetoes[0].reasons[0]
        elif self.cfg.trend_rule:
            if trend_ok is True:
                action, reason = "ENTER", f"اتجاه صاعد: آخر إغلاق ساعة فوق متوسط {self.cfg.trend_window_hours} ساعة وبدون فيتو"
            elif trend_ok is False:
                action, reason = "IGNORE", f"الاتجاه غير صاعد: آخر إغلاق ساعة ليس فوق متوسط {self.cfg.trend_window_hours} ساعة"
            else:
                action, reason = "IGNORE", "بيانات الاتجاه غير متاحة: لا دخول جديد"
        elif weighted >= self.cfg.entry_threshold:
            action, reason = "ENTER", "الدرجة المرجحة تجاوزت الحد وبدون فيتو"
        else:
            action, reason = "IGNORE", "الدرجة المرجحة أقل من الحد"

        decision = Decision(
            symbol=opp.symbol, action=action, weighted_score=round(weighted, 1),
            reason=reason,
            size_sol=ctx["size_sol"] if action == "ENTER" else 0.0,
            leverage=ctx["leverage"] if action == "ENTER" else 1.0,
            reports=[rep for _, rep in scored],
        )
        self._print_debate(opp, scored, decision)

        if action == "ENTER":
            self.executor.open_position(opp, decision.size_sol, decision.leverage)

        label = "دخول" if action == "ENTER" else "تجاهل"
        self.notifier.send(f"[قرار الغرفة] {opp.symbol}: {label} - {reason}")
        return decision

    def _print_debate(self, opp: Opportunity, scored: list, decision: Decision) -> None:
        """يطبع ملخص غرفة النقاش لكل فرصة."""
        print("=" * 60)
        print(f"غرفة النقاش: {opp.symbol} ({opp.category}) | سعر الدخول {opp.price:.8f}")
        print("-" * 60)
        for _, rep in scored:
            print(f"{rep.agent:<22}{rep.score:>6.1f}  {rep.verdict}")
            for line in rep.reasons:
                print(f"      - {line}")
        print("-" * 60)
        print(f"الدرجة المرجحة: {decision.weighted_score:.1f} / 100 (الحد {self.cfg.entry_threshold:.0f})")
        print(f"القرار النهائي: {decision.action} - {decision.reason}")
        audit = {
            "symbol": opp.symbol,
            "action": decision.action,
            "score": decision.weighted_score,
            "agents": {k: rep.score for k, rep in scored},
        }
        print("سجل JSON:", json.dumps(audit, ensure_ascii=False))
        print("=" * 60)


# ============================================================
# 9) طباعة الملخصات
# ============================================================

def print_portfolio(title: str, portfolio: Portfolio, cfg: TradingConfig) -> None:
    """يطبع ملخص المحفظة."""
    equity = portfolio.equity()
    print("-" * 60)
    print(f"ملخص المحفظة - {title} ({cfg.network})")
    print(f"الرصيد النقدي الكلي : {portfolio.cash_sol:.6f} SOL (~${portfolio.cash_sol * cfg.sol_price_usd:.2f})")
    print(f"احتياطي الرسوم      : {cfg.gas_reserve_sol:.6f} SOL (محمي)")
    print(f"المتاح للتداول      : {portfolio.available_sol():.6f} SOL")
    print(f"صفقات مفتوحة        : {len(portfolio.positions)}")
    print(f"القيمة الإجمالية    : {equity:.6f} SOL (~${equity * cfg.sol_price_usd:.2f})")
    print("-" * 60)


def print_closed_trades(portfolio: Portfolio, cfg: TradingConfig) -> None:
    """يطبع سجل الصفقات المغلقة وإجمالي النتيجة."""
    print("--- سجل الصفقات المغلقة ---")
    if not portfolio.closed:
        print("لا توجد صفقات مغلقة بعد")
        return

    total_sol = 0.0
    for t in portfolio.closed:
        total_sol += t.pnl_sol
        print(f"{t.symbol}: دخول {t.entry:.8f} | خروج {t.exit_price:.8f}")
        print(f"   النسبة {t.pnl_pct:+.2f}% | {t.pnl_sol:+.6f} SOL "
              f"(~{t.pnl_usd(cfg.sol_price_usd):+.2f} USD) | {t.reason}")
    print(f"إجمالي الربح/الخسارة: {total_sol:+.6f} SOL (~{total_sol * cfg.sol_price_usd:+.2f} USD)")


# ============================================================
# 10) بيانات تجريبية ومحاكاة حركة السعر
# ============================================================

def build_demo_opportunities() -> List[Opportunity]:
    """فرصتان تجريبيتان: عملة ميم آمنة، وعملة ميم عالية المخاطر."""
    safe_meme = Opportunity(
        symbol="SAFE-MEME", category="meme", price=0.000120,
        liquidity_usd=180_000, volume_5m_usd=60_000,
        mint_revoked=True, freeze_revoked=True,
        whale_events=[
            {"wallet": "W1", "action": "buy", "sol": 12.0, "smart": True, "early": True},
            {"wallet": "W2", "action": "buy", "sol": 6.5, "smart": True, "early": False},
            {"wallet": "W3", "action": "sell", "sol": 1.2, "smart": False, "early": False},
        ],
        news=[
            ("Community launch on X with 50k followers", 0.6),
            ("Listed on a new DEX aggregator", 0.4),
            ("Minor volume spike reported", 0.1),
        ],
        price_history=[0.000110, 0.000108, 0.000112, 0.000115, 0.000109,
                       0.000114, 0.000117, 0.000116, 0.000118, 0.000120],
        requested_leverage=1.0,
    )

    risky_meme = Opportunity(
        symbol="RISK-MEME", category="meme", price=0.0000030,
        liquidity_usd=9_000, volume_5m_usd=25_000,
        mint_revoked=False, freeze_revoked=False,
        whale_events=[
            {"wallet": "W9", "action": "sell", "sol": 30.0, "smart": False, "early": True},
        ],
        news=[
            ("Dev wallet suspected of rug pull by analysts", -0.9),
            ("Contract exploit warning circulating on Telegram", -0.7),
        ],
        price_history=[0.0000042, 0.0000039, 0.0000036, 0.0000031, 0.0000028,
                       0.0000025, 0.0000022, 0.0000020, 0.0000019, 0.0000030],
        requested_leverage=3.0,   # سيُرفض ويُخفض إلى 1.0x تلقائياً
    )
    return [safe_meme, risky_meme]


def build_wash_volume_demo() -> Opportunity:
    """ميم سليمة ظاهرياً، لكن حجم 5 دقائق يعادل أكثر من 3 أضعاف السيولة (مؤشر تداول وهمي)."""
    return Opportunity(
        symbol="WASH-MEME", category="meme", price=0.000050,
        liquidity_usd=60_000, volume_5m_usd=200_000,
        mint_revoked=True, freeze_revoked=True,
        whale_events=[
            {"wallet": "W5", "action": "buy", "sol": 8.0, "smart": True, "early": True},
        ],
        news=[("Trending on social media", 0.5)],
        price_history=[0.000040, 0.000041, 0.000042, 0.000043, 0.000044,
                       0.000045, 0.000046, 0.000047, 0.000049, 0.000050],
        requested_leverage=1.0,
    )


# نسب تغير السعر من سعر الدخول في كل تحديث (محاكاة)
DEMO_PRICE_PATHS = {
    "SAFE-MEME": [0.03, 0.08, 0.12, 0.18, 0.25, 0.21, 0.14, 0.12],
}


def simulate_price_moves(room: ChiefOrchestrator, opp: Opportunity, returns: List[float]) -> Optional[ClosedTrade]:
    """يحرك السعر خطوة بخطوة ويترك وكيل التنفيذ يدير الوقف."""
    print(f"--- محاكاة حركة السعر لـ {opp.symbol} ---")
    for ret in returns:
        price = opp.price * (1 + ret)
        print(f"سعر {price:.8f} ({ret * 100:+.1f}% من الدخول)")
        trade = room.executor.on_price(opp.symbol, price)
        if trade is not None:
            return trade

    pos = room.portfolio.positions.get(opp.symbol)
    if pos is not None:
        print(f"الصفقة ما زالت مفتوحة | وقف حالي {pos.stop:.8f}")
    return None


# ============================================================
# 10-ب) بيانات حقيقية (قراءة فقط، لا مفتاح محفظة)
# ============================================================
# المصادر (من محادثاتنا السابقة): DexScreener للسعر والسيولة والحجم،
# Solana RPC لصلاحيات Mint/Freeze وامتدادات Token-2022 وتركّز الحاملين،
# Jupiter لمحاكاة بيع 500 دولار (الانزلاق الحقيقي).
# الحيتان تبقى فارغة هنا (whale_feed.py للعرض فقط وغير موصول بالقرار)؛ والأخبار يضيفها live_feed.py إن وُجد مفتاح CryptoPanic.
# هذا القسم لا ينفّذ أي أمر شراء أو بيع. تحقق من توثيق كل منصة لأن الـ endpoints تتغير.

DEXSCREENER_URL = "https://api.dexscreener.com/latest/dex/tokens/"
LAST_DEX_PAIRS: dict = {}     # آخر أزواج Solana قرأها fetch_real_opportunity لكل mint (بلا طلب إضافي)
JUPITER_QUOTE_URL = "https://api.jup.ag/swap/v1/quote"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
SOLANA_RPC_URL = os.environ.get("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")
DANGEROUS_EXTENSIONS = {"permanentDelegate", "transferFeeConfig", "transferHook"}


def _http_json(url: str, payload: Optional[dict] = None, timeout: int = 10,
               headers: Optional[dict] = None) -> Optional[dict]:
    """طلب JSON بسيط. يُرجع None عند أي فشل."""
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    for attempt in range(4):  # إعادة المحاولة عند 429 بانتظار متزايد: 2، 4، 8 ثوانٍ
        try:
            req = urllib.request.Request(
                url, data=data,
                headers={"Content-Type": "application/json", "User-Agent": "trading-room/1.0",
                         **(headers or {})})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < 3:
                time.sleep(2 ** (attempt + 1))
                continue
            print(f"[بيانات] فشل الطلب {_url_host(url)}: {redact_secrets(exc)}")
            return None
        except Exception as exc:  # noqa: BLE001
            print(f"[بيانات] فشل الطلب {_url_host(url)}: {redact_secrets(exc)}")
            return None
    return None


def _rpc(method: str, params: list) -> Optional[dict]:
    time.sleep(0.5)  # تخفيف خطأ 429 على RPC العام
    res =_http_json(SOLANA_RPC_URL, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    return (res or {}).get("result")


def fetch_mint_info(mint: str) -> Optional[dict]:
    """صلاحيات Mint/Freeze والامتدادات الخطرة والخانات العشرية. None إن تعذر التحقق."""
    result = _rpc("getAccountInfo", [mint, {"encoding": "jsonParsed"}])
    try:
        info = result["value"]["data"]["parsed"]["info"]
    except (TypeError, KeyError):
        return None
    exts = {e.get("extension") for e in info.get("extensions", []) if isinstance(e, dict)}
    return {
        "mint_revoked": info.get("mintAuthority") is None,
        "freeze_revoked": info.get("freezeAuthority") is None,
        "decimals": int(info.get("decimals", 0)),
        "risky_extensions": sorted(exts & DANGEROUS_EXTENSIONS),
    }


def fetch_top10_pct(mint: str) -> Optional[float]:
    """نسبة أعلى 10 حسابات من المعروض. تشمل حساب مجمّع السيولة غالباً، فهي تقدير متحفظ.
    استعلام ثقيل يرفضه RPC العام كثيراً، لذلك يُتخطى (None) ما لم يُضبط SOLANA_RPC_URL."""
    if "SOLANA_RPC_URL" not in os.environ:
        return None
    largest = _rpc("getTokenLargestAccounts", [mint])
    supply = _rpc("getTokenSupply", [mint])
    try:
        total = float(supply["value"]["uiAmount"])
        top = sum(float(a.get("uiAmount") or 0) for a in largest["value"][:10])
        return top / total * 100.0 if total > 0 else None
    except (TypeError, KeyError):
        return None


def fetch_sell_slippage_pct(mint: str, price: float, decimals: int, usd: float = 500.0) -> Optional[float]:
    """يحاكي بيع usd دولار عبر Jupiter ويُرجع الانزلاق % مقابل السعر المعلن."""
    if price <= 0:
        return None
    amount = int(usd / price * (10 ** decimals))
    q = urllib.parse.urlencode({"inputMint": mint, "outputMint": USDC_MINT,
                                "amount": amount, "slippageBps": 50})
    key = os.environ.get("JUPITER_API_KEY")   # اختياري: يرفع حد الطلبات
    res = _http_json(f"{JUPITER_QUOTE_URL}?{q}", headers={"x-api-key": key} if key else None)
    try:
        out_usd = int(res["outAmount"]) / 1e6
        return max(0.0, (1 - out_usd / usd) * 100.0)
    except (TypeError, KeyError, ValueError):
        return None


def approx_price_history(price: float, change: dict) -> List[float]:
    """تقريب 10 نقاط سعرية من نسب التغير (24س، 6س، 1س، 5د). تقريبي وليس شموعاً حقيقية."""
    anchors = []  # (ساعات قبل الآن، السعر)
    for key, hours in (("h24", 24.0), ("h6", 6.0), ("h1", 1.0), ("m5", 5 / 60)):
        pct = change.get(key)
        if pct is not None and pct > -99.0:
            anchors.append((hours, price / (1 + pct / 100.0)))
    anchors.append((0.0, price))
    anchors.sort(reverse=True)
    if len(anchors) < 2:
        return [price] * 10
    hist = []
    for i in range(10):
        t = anchors[0][0] * (1 - i / 9)
        for (h1, p1), (h2, p2) in zip(anchors, anchors[1:]):
            if h2 <= t <= h1:
                w = 0.0 if h1 == h2 else (h1 - t) / (h1 - h2)
                hist.append(p1 + (p2 - p1) * w)
                break
        else:
            hist.append(price)
    return hist


def consistent_price_pairs(pairs: List[dict], mint: str) -> List[dict]:
    """يستبعد مجمّعات عملة أخرى والأسعار التي تخالف بقية مجمّعات العملة نفسها بشدة."""
    relevant = []
    for pair in pairs:
        base = (pair.get("baseToken") or {}).get("address")
        if base and base != mint:
            continue
        relevant.append(pair)

    def positive(value):
        try:
            result = float(value)
        except (TypeError, ValueError):
            return None
        return result if math.isfinite(result) and result > 0 else None

    prices = []
    liquid_prices = []
    for pair in relevant:
        if pair.get("chainId") != "solana":
            continue
        if (pair.get("baseToken") or {}).get("address") != mint:
            continue
        price = positive(pair.get("priceUsd"))
        if price is None:
            continue
        prices.append(price)
        liquidity = positive((pair.get("liquidity") or {}).get("usd")) or 0.0
        if liquidity >= 50_000:
            liquid_prices.append(price)

    reference = liquid_prices if len(liquid_prices) >= 3 else prices
    if len(reference) < 3:
        return relevant
    median = statistics.median(reference)
    result = []
    for pair in relevant:
        price = positive(pair.get("priceUsd"))
        if price is not None and (price > median * 2 or price < median / 2):
            continue
        result.append(pair)
    return result


def fetch_real_opportunity(mint: str, requested_leverage: float = 1.0) -> Optional[Opportunity]:
    """يبني Opportunity من بيانات حية لعملة Solana عبر عنوان الـ mint (أعمق سيولة)."""
    res = _http_json(DEXSCREENER_URL + mint)
    pairs = [p for p in (res or {}).get("pairs") or [] if p.get("chainId") == "solana"]
    original_count = len(pairs)
    pairs = consistent_price_pairs(pairs, mint)
    if len(pairs) != original_count:
        print(f"[بيانات] استُبعدت مجمّعات لعملة أخرى أو بأسعار شاذة لـ {mint[:8]}...")
    LAST_DEX_PAIRS[mint] = pairs   # نفس الاستجابة، ليعرف live_feed هل أعمق مجمّع خامل
    if not pairs:
        print(f"[بيانات] لا توجد أزواج Solana للعنوان {mint[:8]}...")
        return None
    pair = max(pairs, key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0))
    try:
        price = float(pair.get("priceUsd"))
        liquidity_usd = float((pair.get("liquidity") or {}).get("usd"))
        volume = pair.get("volume") or {}
        # A missing m5 field is missing data, not permission to invent a 5m value from h1.
        if "m5" not in volume or volume.get("m5") is None:
            print(f"[بيانات] حجم 5 دقائق غير متاح لـ {mint[:8]}...؛ تم رفض الفرصة")
            return None
        vol_5m = float(volume["m5"])
    except (TypeError, ValueError):
        return None
    if (not math.isfinite(price) or price <= 0 or
            not math.isfinite(liquidity_usd) or liquidity_usd < 0 or
            not math.isfinite(vol_5m) or vol_5m < 0):
        print(f"[بيانات] قيم سعر/سيولة/حجم غير صالحة لـ {mint[:8]}...")
        return None
    mi = fetch_mint_info(mint)
    if mi is None:
        print(f"[بيانات] تعذر التحقق من صلاحيات {mint[:8]}... تُعامل كغير آمنة")
        mi = {"mint_revoked": False, "freeze_revoked": False, "decimals": 6, "risky_extensions": []}
    return Opportunity(
        symbol=(pair.get("baseToken") or {}).get("symbol", mint[:6]),
        category="meme", price=price,
        liquidity_usd=liquidity_usd,
        volume_5m_usd=vol_5m,
        mint_revoked=mi["mint_revoked"], freeze_revoked=mi["freeze_revoked"],
        whale_events=[], news=[],
        # DexScreener percentage changes are not candle data. Keep the technical
        # history neutral until a genuine OHLCV source is connected.
        price_history=[price] * 10,
        requested_leverage=requested_leverage,
        top10_pct=fetch_top10_pct(mint),
        sell_slippage_pct=fetch_sell_slippage_pct(mint, price, mi["decimals"]),
        risky_extensions=mi["risky_extensions"],
        data_source="live",
        mint=mint,
    )


def run_live_scan(mints: List[str]) -> None:
    """يقيّم عملات حقيقية بالبيانات الحية. يبقى paper_mode ولا يُرسل أي أمر."""
    cfg = TradingConfig()
    cfg.paper_mode = True  # مفروض دائماً هنا
    import live_feed           # هنا لا أعلى الملف: live_feed يستورد هذا الملف
    symbols = {mint: symbol for symbol, mint, _ in live_feed.WATCHLIST}
    room = ChiefOrchestrator(cfg, Notifier())
    print_portfolio("قبل الفحص", room.portfolio, cfg)
    for mint in mints:
        opp = fetch_real_opportunity(mint)
        if opp is None:
            continue
        print(f"\n### {opp.symbol} | سيولة ${opp.liquidity_usd:,.0f} | سعر {opp.price:.8f} | "
              f"top10 {opp.top10_pct if opp.top10_pct is not None else '؟'}% | "
              f"انزلاق {opp.sell_slippage_pct if opp.sell_slippage_pct is not None else '؟'}%")
        # بيانات الاتجاه متاحة لعملات WATCHLIST فقط؛ غيرها يُرفض بسبب «غير متاحة»
        room.evaluate(opp, trend_ok=live_feed.trend_ok(symbols.get(mint, ""), cfg) if cfg.trend_rule else None)
    print_portfolio("بعد الفحص", room.portfolio, cfg)


# ============================================================
# 11) التشغيل التجريبي
# ============================================================

if __name__ == "__main__":
    import sys
    if len(sys.argv) > 2 and sys.argv[1] == "--live":
        run_live_scan(sys.argv[2:])   # python trading_room.py --live MINT1 MINT2
        sys.exit(0)
    cfg = TradingConfig()
    cfg.trend_rule = False       # العرض بعملات وهمية بلا بيانات اتجاه: يشرح الدرجات والوقف المتحرك فقط
    notifier = Notifier()
    room = ChiefOrchestrator(cfg, notifier)

    print("=" * 60)
    print("غرفة التداول متعددة الوكلاء - وضع المحاكاة" if cfg.paper_mode else "تحذير: الوضع الحي")
    print(f"Telegram: {'مفعّل' if notifier.telegram_enabled else 'معطّل (الطباعة فقط)'}")
    print(f"الإيقاف الطارئ: {'مفعّل - لا دخول جديد' if emergency_stop_active() else 'غير مفعّل'}")
    print_portfolio("قبل التداول", room.portfolio, cfg)

    safe_meme, risky_meme = build_demo_opportunities()

    # الاختبار 1: عملة ميم آمنة، تُفتح وتُدار بالوقف المتحرك
    print("\n### الاختبار 1: عملة ميم آمنة")
    d1 = room.evaluate(safe_meme)
    if d1.action == "ENTER":
        simulate_price_moves(room, safe_meme, DEMO_PRICE_PATHS[safe_meme.symbol])

    # الاختبار 2: عملة ميم عالية المخاطر، يجب أن يرفضها وكيل المخاطر
    print("\n### الاختبار 2: عملة ميم عالية المخاطر")
    room.evaluate(risky_meme)

    # الاختبار 3: حجم تداول مشبوه (أكثر من 3 أضعاف السيولة)، يجب أن يرفضه فلتر الأمان
    print("\n### الاختبار 3: حجم تداول مشبوه")
    room.evaluate(build_wash_volume_demo())

    print()
    print_portfolio("بعد التداول", room.portfolio, cfg)
    print_closed_trades(room.portfolio, cfg)
