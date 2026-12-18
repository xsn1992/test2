"""A 股当日行情抓取。所有接口都做了降级，单个接口失败不影响整体。"""
from __future__ import annotations

import logging
from datetime import datetime

import akshare as ak

log = logging.getLogger(__name__)


def _safe(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        log.warning("接口调用失败 %s: %s", getattr(fn, "__name__", fn), exc)
        return None


def fetch_indices(wanted: list[str]) -> list[dict]:
    """抓取重要指数行情。返回 [{name, close, pct, amount}]。"""
    df = _safe(ak.stock_zh_index_spot_em, symbol="沪深重要指数")
    if df is None or df.empty:
        return []

    out: list[dict] = []
    for name in wanted:
        row = df[df["名称"] == name]
        if row.empty:
            continue
        r = row.iloc[0]
        out.append(
            {
                "name": name,
                "close": round(float(r["最新价"]), 2),
                "pct": round(float(r["涨跌幅"]), 2),
                "amount": float(r.get("成交额", 0) or 0),
            }
        )
    return out


def fetch_breadth() -> dict:
    """涨跌家数、涨跌停家数、赚钱效应。"""
    df = _safe(ak.stock_market_activity_legu)
    if df is None or df.empty:
        return {}
    mapping = dict(zip(df["项目"], df["值"]))
    keep = ["上涨", "下跌", "平盘", "涨停", "跌停", "活跃度"]
    return {k: mapping.get(k) for k in keep if k in mapping}


def fetch_industry_boards(top: int = 5) -> dict:
    """行业板块涨跌幅前 top / 后 top。"""
    df = _safe(ak.stock_board_industry_name_em)
    if df is None or df.empty:
        return {}
    df = df.sort_values("涨跌幅", ascending=False)
    up = [
        {"name": r["板块名称"], "pct": round(float(r["涨跌幅"]), 2)}
        for _, r in df.head(top).iterrows()
    ]
    down = [
        {"name": r["板块名称"], "pct": round(float(r["涨跌幅"]), 2)}
        for _, r in df.tail(top).iterrows()
    ]
    return {"up": up, "down": down}


def fetch_all(wanted_indices: list[str]) -> dict:
    """汇总当日行情快照。"""
    data = {
        "date": datetime.now().strftime("%Y-%m-%d"),
        "weekday": ["周一", "周二", "周三", "周四", "周五", "周六", "周日"][
            datetime.now().weekday()
        ],
        "indices": fetch_indices(wanted_indices),
        "breadth": fetch_breadth(),
        "boards": fetch_industry_boards(),
    }
    if not data["indices"]:
        log.error("未取到任何指数数据，可能是非交易日或接口变更")
    return data
