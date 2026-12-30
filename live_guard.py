# -*- coding: utf-8 -*-
"""
live_guard.py
حماية مشتركة بين اللوحة والمشغّل الحي. لا توقيع ولا محفظة ولا شبكة هنا.

- STOP.txt: يميّز إيقاف المستخدم من اللوحة عن إيقاف الحماية. زر التشغيل يزيل الأول فقط.
- قفل نسخة واحدة: يمنع عمل نسختين من run_live.py معاً على أي نظام (Linux وMac وiPad وWindows).
"""

from __future__ import annotations

import os
import time
from typing import Optional

try:
    import fcntl
except ImportError:
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None

LOCK_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "live_runner.lock")
USER_STOP_MARK = "أوقفه المستخدم من لوحة المتابعة"


class AlreadyRunning(Exception):
    """نسخة أخرى من run_live.py تعمل، أو تعذر التأكد من عدم وجودها."""


# ============================================================
# STOP.txt
# ============================================================

def read_stop(path: str) -> Optional[str]:
    """None إن لم يوجد الملف، وإلا محتواه. ملف لا يُقرأ يُعامل كإيقاف حماية."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read(2000).strip()
    except FileNotFoundError:
        return None
    except OSError:
        return "تعذرت قراءة STOP.txt"


def user_stop(path: str) -> None:
    """إيقاف من اللوحة. لا يغيّر ملفاً موجوداً، فلا يضيع سبب إيقاف الحماية."""
    try:
        with open(path, "x", encoding="utf-8") as fh:
            fh.write(USER_STOP_MARK + "\n")
    except FileExistsError:
        pass


def safety_stop(path: str, why: str) -> None:
    """إيقاف حماية يحتاج مراجعة يدوية. يحل محل إيقاف المستخدم، ولا يمحو سبب حماية أقدم."""
    before = read_stop(path)
    lines = [] if before in (None, "", USER_STOP_MARK) else before.splitlines()
    if why not in lines:
        lines.append(why)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def clear_user_stop(path: str) -> bool:
    """يزيل STOP.txt فقط إن كتبه زر الإلغاء. True إن لم يعد هناك إيقاف."""
    found = read_stop(path)
    if found is None:
        return True
    if found != USER_STOP_MARK:
        return False
    aside = path + ".clearing"
    try:
        os.replace(path, aside)
    except FileNotFoundError:
        return True
    if read_stop(aside) != USER_STOP_MARK:      # كُتب سبب حماية بين القراءة والإزالة
        os.replace(aside, path)
        return False
    os.remove(aside)
    return True


# ============================================================
# قفل نسخة واحدة
# ============================================================

_LOCK_AT = 1000          # على Windows القفل يمنع القراءة، فنقفل بايتاً بعيداً عن رقم العملية


def acquire_run_lock():
    """قفل المشغّل الحي، مع رقم عمليته. يعيد المحاولة لأن اللوحة تلمس القفل لحظة عندما تفحصه."""
    for attempt in range(5):
        try:
            fh = acquire_lock()
            break
        except AlreadyRunning:
            if attempt == 4:
                raise
            time.sleep(0.1)
    fh.truncate(0)
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


def lock_owner() -> int:
    """رقم العملية التي حجزت القفل آخر مرة، أو 0 إن لم يُعرف. للعرض فقط."""
    try:
        with open(LOCK_FILE, encoding="utf-8") as fh:
            return int(fh.read(20))
    except (OSError, ValueError):
        return 0


def acquire_lock(path: Optional[str] = None):
    """يحجز القفل ويعيد الملف المفتوح (يبقى محجوزاً حتى يُغلق أو تنتهي العملية). AlreadyRunning إن كان محجوزاً."""
    fh = open(path or LOCK_FILE, "a+", encoding="utf-8")
    try:
        if fcntl is not None:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        elif msvcrt is not None:
            fh.seek(_LOCK_AT)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            raise OSError("لا يوجد قفل ملفات على هذا النظام")
    except OSError as exc:
        fh.close()
        raise AlreadyRunning("نسخة أخرى من run_live.py تعمل، أو تعذر حجز قفل النسخة الواحدة.") from exc
    return fh


def lock_held(path: Optional[str] = None) -> bool:
    """هل تعمل نسخة حية الآن؟ لا يعتمد على رقم العملية الذي قد يُعاد استخدامه."""
    if not os.path.exists(path or LOCK_FILE):
        return False
    try:
        acquire_lock(path).close()
        return False
    except (AlreadyRunning, OSError):
        return True
