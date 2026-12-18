"""轻量行情抓取（东方财富公开接口，纯 requests，不依赖 akshare）。

实测结论：这个 AMD 网关不支持原生联网搜索（会直接报 does not support native
web search），所以行情数据必须自己取，再喂给模型。数字准不准是财经内容的命门。
"""
from __future__ import annotations

import logging
from datetime import datetime

import requests

log = logging.getLogger(__name__)

HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"}
UT = "bd1d9ddb04089700cf9c27f6f7426281"

INDICES = [
    ("1.000001", "上证指数"),
    ("0.399001", "深证成指"),
    ("0.399006", "创业板指"),
    ("1.000688", "科创50"),
]


def _get(url: str, tries: int = 3, timeout: int = 20):
    for i in range(tries):
        try:
            r = requests.get(url, headers=HEADERS, timeout=timeout)
            if r.status_code == 200:
                return r.json()
            log.warning("行情接口 HTTP %s（%d/%d）", r.status_code, i + 1, tries)
        except Exception as exc:  # noqa: BLE001
            log.warning("行情接口异常 %s（%d/%d）", exc, i + 1, tries)
    return None


def fetch_indices() -> list[dict]:
    secids = ",".join(s for s, _ in INDICES)
    url = (
        "https://push2.eastmoney.com/api/qt/ulist.np/get"
        f"?fltt=2&secids={secids}&fields=f2,f3,f4,f6,f12,f14"
    )
    d = _get(url)
    if d and d.get("data"):
        out = []
        for x in d["data"].get("diff", []):
            out.append(
                {
                    "name": x.get("f14"),
                    "close": x.get("f2"),
                    "pct": x.get("f3"),
                    "amount": x.get("f6"),
                }
            )
        if out:
            return out
    log.warning("东财指数接口不可用，切换到腾讯行情")
    return _fetch_indices_tencent()


def _fetch_indices_tencent() -> list[dict]:
    """腾讯行情兜底。字段：3=现价 31=涨跌 32=涨跌幅 37=成交额(万)。"""
    codes = "sh000001,sz399001,sz399006,sh000688"
    try:
        r = requests.get(
            f"https://qt.gtimg.cn/q={codes}",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=20,
        )
        if r.status_code != 200:
            return []
        text = r.content.decode("gbk", errors="ignore")
    except Exception as exc:  # noqa: BLE001
        log.warning("腾讯行情异常：%s", exc)
        return []

    out = []
    for line in text.split(";"):
        if "=" not in line or '"' not in line:
            continue
        raw = line.split('"')[1]
        f = raw.split("~")
        if len(f) < 38:
            continue
        try:
            out.append(
                {
                    "name": f[1],
                    "close": float(f[3]),
                    "pct": float(f[32]),
                    "amount": float(f[37]) * 1e4,  # 万元 → 元
                }
            )
        except (ValueError, IndexError):
            continue
    return out



def fetch_boards(top: int = 5) -> dict:
    base = (
        "https://push2.eastmoney.com/api/qt/clist/get"
        f"?pn=1&np=1&ut={UT}&fltt=2&invt=2&fid=f3&fs=m:90+t:2&fields=f3,f14"
    )
    up, down = [], []
    d = _get(f"{base}&po=1&pz={top}")
    if d and d.get("data"):
        up = [{"name": x["f14"], "pct": x["f3"]} for x in d["data"].get("diff", [])]
    d = _get(f"{base}&po=0&pz={top}")
    if d and d.get("data"):
        down = [{"name": x["f14"], "pct": x["f3"]} for x in d["data"].get("diff", [])]
    return {"up": up, "down": down}


def fetch_limit_counts(date_str: str) -> dict:
    """涨停 / 跌停家数。失败则返回空字典，不影响主流程。"""
    ymd = date_str.replace("-", "")
    out: dict = {}
    try:
        r = requests.get(
            "https://push2ex.eastmoney.com/getTopicZTPool",
            params={
                "ut": "7eea3edcaed734bea9cbfc24409ed989",
                "dpt": "wz.ztzt",
                "Pageindex": 0,
                "pagesize": 1,
                "sort": "fbt:asc",
                "date": ymd,
            },
            headers=HEADERS,
            timeout=20,
        )
        if r.status_code == 200:
            out["涨停"] = (r.json().get("data") or {}).get("tc")
    except Exception as exc:  # noqa: BLE001
        log.warning("涨停池获取失败：%s", exc)

    try:
        r = requests.get(
            "https://push2ex.eastmoney.com/getTopicDTPool",
            params={
                "ut": "7eea3edcaed734bea9cbfc24409ed989",
                "dpt": "wz.dtzt",
                "Pageindex": 0,
                "pagesize": 1,
                "sort": "fund:asc",
                "date": ymd,
            },
            headers=HEADERS,
            timeout=20,
        )
        if r.status_code == 200:
            out["跌停"] = (r.json().get("data") or {}).get("tc")
    except Exception as exc:  # noqa: BLE001
        log.warning("跌停池获取失败：%s", exc)

    return out


def fetch_all(date_str: str | None = None) -> dict:
    date_str = date_str or datetime.now().strftime("%Y-%m-%d")
    data = {
        "date": date_str,
        "indices": fetch_indices(),
        "boards": fetch_boards(),
        "limits": fetch_limit_counts(date_str),
    }
    if not data["indices"]:
        log.warning("未取到指数数据，可能是非交易日或接口变更")
    return data
