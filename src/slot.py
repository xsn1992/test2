"""时段判定：按北京时间自动判断当前是早/中/晚，以及交易日/周末。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

BJ = timezone(timedelta(hours=8))

WEEKDAY_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

SLOT_LABEL_TRADING = {
    "morning": "早盘前瞻",
    "noon": "午间点评",
    "evening": "收盘复盘",
}

SLOT_LABEL_WEEKEND = {
    "morning": "周末早报",
    "noon": "周末午报",
    "evening": "周末晚报",
}


def now_bj() -> datetime:
    return datetime.now(BJ)


def detect_slot(dt: datetime | None = None) -> str:
    dt = dt or now_bj()
    h = dt.hour
    if h < 10:
        return "morning"
    if h < 14:
        return "noon"
    return "evening"


def detect_mode(dt: datetime | None = None) -> str:
    dt = dt or now_bj()
    return "weekend" if dt.weekday() >= 5 else "trading"


def slot_label(slot: str, mode: str) -> str:
    table = SLOT_LABEL_WEEKEND if mode == "weekend" else SLOT_LABEL_TRADING
    return table.get(slot, "市场复盘")


def weekday_cn(dt: datetime | None = None) -> str:
    dt = dt or now_bj()
    return WEEKDAY_CN[dt.weekday()]
