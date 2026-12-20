"""内容合规清洗。

之前是「命中就终止」，现在改成「先修再发」：
  · 一级红线（荐股 / 收益承诺 / 诱导）→ 删掉整句
  · 二级绝对化用语（广告法）→ 自动替换成温和说法
  · 三级引流词 → 删掉整句
  · 六位数字（疑似股票代码）→ 删掉整句

清洗完写一份 report，人工可以复查改了什么。
"""
from __future__ import annotations

import re

# ========== 一级：必须删句 ==========
RED_WORDS = [
    "必涨", "稳赚", "翻倍", "牛股", "妖股", "抄底", "满仓", "清仓",
    "建议买入", "建议卖出", "目标价", "止损位", "保证收益", "包赚",
    "零风险", "翻本", "躺赚", "内幕", "庄家", "一夜暴富", "稳赚不赔",
    "必赚", "铁定", "保底", "必翻", "涨停预测", "带单",
]

# ========== 二级：替换 ==========
ABSOLUTE_MAP = {
    "最好": "较好", "最强": "较强", "最牛": "较强", "最高": "较高",
    "最低": "较低", "最大": "较大", "唯一": "少数",
    "绝对": "相对", "100%": "较大概率", "百分百": "较大概率",
    "必然": "可能", "肯定会": "有可能", "一定会": "有可能",
    "毫无疑问": "相对而言", "毋庸置疑": "相对而言",
}

# "第一" 只在与排名连用时替换，避免把"第一，……"这种序数词改坏
RANK_FIRST_RE = re.compile(r"(排名|位列|排在|位居|全国|行业|全市|全场)第一")

# ========== 三级：引流词，删句 ==========
FUNNEL_WORDS = [
    "加微信", "加我微信", "私信我", "私信", "点击链接", "点链接", "扫码",
    "进群", "加群", "评论区扣", "免费领", "领取资料", "VX", "vx", "加V",
    "主页链接", "看简介",
]

STOCK_CODE_RE = re.compile(r"(?<!\d)\d{6}(?!\d)")

DEFAULT_DISCLAIMER = (
    "仅为系统个人操作建议，不构成任何投资建议。"
    "以上内容仅为公开市场数据复盘与知识分享，市场有风险，投资需谨慎。"
)

# 抖音财经内容建议在正文里出现的风险标识词
# 注意：用「不构成任何投资建议」整句做关键词，避免把用户指定的免责句误判为缺失而覆盖
RISK_KEYWORDS = ["风险", "不构成任何投资建议", "投资需谨慎", "个人操作建议"]


def _split_sentences(text: str) -> list[str]:
    if not text:
        return []
    return [s for s in re.split(r"(?<=[。！？!?；;])", text) if s.strip()]


def _clean_text(text: str) -> tuple[str, list[dict]]:
    changes: list[dict] = []
    kept: list[str] = []

    for sent in _split_sentences(text):
        hit_red = [w for w in RED_WORDS if w in sent]
        hit_funnel = [w for w in FUNNEL_WORDS if w in sent]
        code = STOCK_CODE_RE.search(sent)

        if hit_red or hit_funnel or code:
            reason = []
            if hit_red:
                reason.append(f"红线词{hit_red}")
            if hit_funnel:
                reason.append(f"引流词{hit_funnel}")
            if code:
                reason.append(f"疑似代码{code.group()}")
            changes.append({"type": "drop", "reason": "、".join(reason), "text": sent.strip()})
            continue

        for k, v in ABSOLUTE_MAP.items():
            if k in sent:
                sent = sent.replace(k, v)
                changes.append({"type": "replace", "from": k, "to": v})

        if RANK_FIRST_RE.search(sent):
            sent = RANK_FIRST_RE.sub(lambda m: m.group(1) + "靠前", sent)
            changes.append({"type": "replace", "from": "第一", "to": "靠前"})

        kept.append(sent)

    return "".join(kept).strip(), changes


def sanitize_payload(payload: dict, platform: str = "douyin") -> tuple[dict, list[dict]]:
    """清洗整份口播稿。返回 (新payload, 变更记录)。"""
    all_changes: list[dict] = []

    new = dict(payload)

    for field in ("headline", "cover_title"):
        if new.get(field):
            cleaned, ch = _clean_text(new[field])
            if not cleaned:
                cleaned = "收盘复盘" if field == "cover_title" else "今日市场收盘复盘"
            new[field] = cleaned
            all_changes.extend(ch)

    sections = []
    for sec in payload.get("sections", []):
        title, ch1 = _clean_text(sec.get("title", ""))
        content, ch2 = _clean_text(sec.get("content", ""))
        all_changes.extend(ch1 + ch2)
        if not content:
            continue
        sections.append({"title": title or "复盘", "content": content})
    new["sections"] = sections

    # 封面三条要点
    highlights = []
    for hl in payload.get("highlights", []) or []:
        cleaned, ch = _clean_text(hl)
        all_changes.extend(ch)
        if cleaned:
            highlights.append(cleaned)
    new["highlights"] = highlights

    # 免责声明：没有就补，有但缺关键词也补
    disc = payload.get("disclaimer", "")
    if not disc or not any(k in disc for k in RISK_KEYWORDS):
        new["disclaimer"] = DEFAULT_DISCLAIMER
        all_changes.append({"type": "append", "reason": "补全免责声明", "text": DEFAULT_DISCLAIMER})

    return new, all_changes


def is_clean(payload: dict) -> bool:
    """最终复检：还有没有残留风险。"""
    blob = str(payload)
    return not (
        any(w in blob for w in RED_WORDS)
        or any(w in blob for w in FUNNEL_WORDS)
        or STOCK_CODE_RE.search(blob)
    )
