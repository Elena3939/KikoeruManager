"""DLsite 发售日的区间语义，供排序和资源探测共用。"""

import calendar
import re
from datetime import date
from typing import Any, Optional


def normalize_expected_release_date(value: Any) -> str:
    """保留 DLsite 预告的日期精度，避免把月份或旬写成某一天。"""
    text = str(value or "").strip()
    match = re.search(
        r"(20\d{2})\s*[-/.年]\s*(\d{1,2})(?!\d)"
        r"(?:\s*[-/.月]\s*(\d{1,2})(?!\d))?\s*月?\s*([上中下]旬)?",
        text,
    )
    if match:
        year, month, day, phase = match.groups()
        value = f"{year}-{int(month):02d}"
        if day:
            value += f"-{int(day):02d}"
        elif phase:
            value += f" {phase}"
        return value if release_date_end(value) is not None else ""
    if is_unreleased(text):
        return "未定"
    return ""


def release_date_end(value: Any, *, today: Optional[date] = None) -> Optional[date]:
    """模糊日期取区间末日，避免在预计发售区间结束前探测资源。"""
    text = str(value or "").strip()
    current = today or date.today()
    match = re.search(r"(?:(\d{4})[-/.年]\s*)?(\d{1,2})月", text)
    if match is None:
        match = re.search(r"(\d{4})[-/.](\d{1,2})(?!\d)", text)
    if match is None:
        return None
    year, month = int(match.group(1) or current.year), int(match.group(2))
    if not 1 <= month <= 12:
        return None
    suffix = text[match.end():].strip()
    exact = re.match(r"(?:[-/.]\s*)?(\d{1,2})(?!\d)", suffix)
    day = (
        int(exact.group(1)) if exact else
        10 if "上旬" in suffix else
        20 if "中旬" in suffix else
        calendar.monthrange(year, month)[1]
    )
    try:
        return date(year, month, day)
    except ValueError:
        return None


def release_date_window(value: Any, *, today: Optional[date] = None) -> Optional[tuple[date, date]]:
    """返回精确日期或模糊日期区间，便于按发售区间逐日调度。"""
    text = str(value or "").strip()
    current = today or date.today()
    match = re.search(r"(?:(\d{4})[-/.年]\s*)?(\d{1,2})月", text)
    if match is None:
        match = re.search(r"(\d{4})[-/.](\d{1,2})(?!\d)", text)
    if match is None:
        return None

    year, month = int(match.group(1) or current.year), int(match.group(2))
    end = release_date_end(text, today=current)
    if end is None:
        return None

    suffix = text[match.end():].strip()
    exact = re.match(r"(?:[-/.]\s*)?(\d{1,2})(?!\d)", suffix)
    if exact:
        start = end
    elif "上旬" in suffix:
        start = date(year, month, 1)
    elif "中旬" in suffix:
        start = date(year, month, 11)
    elif "下旬" in suffix:
        start = date(year, month, 21)
    else:
        start = date(year, month, 1)
    return start, end


def is_unreleased(value: Any, *, today: Optional[date] = None) -> bool:
    text = str(value or "").strip().lower()
    if any(word in text for word in (
        "未定", "未確定", "未确定", "未発表", "未发表", "予定", "tbd", "tba", "coming soon",
    )):
        return True
    end = release_date_end(value, today=today)
    return end is not None and end > (today or date.today())
