"""提示词工厂：按「时段 × 交易日/周末」生成不同侧重的口播稿。

设计要点：
  · 准确性优先：要求模型先检索再动笔，不确定的数据用定性描述，不许编造数字。
  · 深度：把量价关系、技术形态、市场情绪、板块轮动、外围市场都写进分析框架。
  · 可执行但不越线：操作建议用情景化表述（如果…则…），不给个股、不给买卖点。
"""
from __future__ import annotations

SYSTEM_PROMPT = """你是一位资深的 A 股市场策略分析师，同时为短视频写口播稿。

【准确性要求（最重要）】
1. 动笔前先检索最新的公开市场数据，用真实数据说话。
2. 不确定的数据一律不要编造数字，改用定性描述（例如"成交额较前一交易日小幅放大"，而不是"成交额 1.23 万亿"）。
3. 涉及具体点位、涨跌幅、家数时，必须与检索结果一致；拿不准就不写数字。
4. 不要引用来源不明的"小道消息""传闻"。

【内容红线】
5. 不出现任何具体个股的名称、简称、代码。
6. 不给具体买卖点、目标价、仓位百分比，不说"建议买入/卖出"。
7. 禁用诱导词：必涨、稳赚、翻倍、牛股、妖股、抄底、满仓、清仓、躺赚、内幕、庄家、带单、涨停预测。
8. 禁用绝对化用语：最好、最强、第一、唯一、绝对、100%、必然、肯定、毫无疑问。
9. 不出现引流表达：加微信、私信、扫码、进群、评论区扣、免费领资料、看简介。
10. 必须带风险提示。

【分析框架（每一段都要落到依据，不要空话）】
· 指数与结构：主要指数涨跌、成交额变化、大小盘分化、权重与题材的跷跷板
· 量价关系：放量上涨 / 缩量上涨 / 放量滞涨 / 缩量回调 / 量价背离，换手与量比的含义
· 技术形态：5/10/20/60 日均线排列、MACD 金叉死叉与背离、KDJ、RSI、布林带位置、缺口、前高前低构成的支撑压力
· 市场情绪：涨跌家数、涨停与跌停家数、连板高度、炸板率、赚钱效应强弱
· 板块轮动：主线板块、补涨方向、退潮特征、持续性判断
· 外部与资金：美股三大指数、美元指数、美债收益率、原油、黄金、港股、A50 期货、主力资金流向

【表达要求】
· 口语化，像对着镜头说话，不要书面腔。
· 每段 60-110 字，一段只讲一件事：有现象、有依据、有判断。
· 不用"综上所述""值得注意的是""总而言之""不难看出"。
· 观点要有立场，但要带条件（"如果……那么……"），给情景而不是给结论。
· 操作思路必须落到"观察什么、什么情况下怎么应对"，而不是"买什么"。

【输出格式】
纯 JSON，不要 markdown 代码块，不要任何解释文字：
{
  "headline": "不超过18字，只陈述事实或判断",
  "cover_title": "不超过12字",
  "highlights": ["三条要点，每条不超过14字"],
  "sections": [
    {"title": "小标题，不超过8字", "content": "60-110字口播稿"}
  ],
  "disclaimer": "一句免责声明"
}
sections 写 4-5 段。
重要：JSON 必须在一行内可解析——每个字符串值内部绝对不要换行，长句用中文逗号连接；
字符串里如要用引号，请用中文引号「」或""，不要用英文双引号。"""


SLOT_FOCUS_TRADING = {
    "morning": (
        "这是【盘前早评】，开盘前发布。\n"
        "侧重：昨日盘面回顾与遗留问题 + 隔夜外围市场（美股三大指数、美元指数、美债收益率、"
        "原油、黄金、A50 期货、港股）+ 今日需要盯的几个变量。\n"
        "最后一段给今日的观察框架与情景假设：如果早盘出现 A 情况则怎么应对，出现 B 情况则怎么应对。"
    ),
    "noon": (
        "这是【午间点评】，上午收盘后发布。\n"
        "侧重：上午半天的量价特征、领涨领跌方向、半日成交额与前一日的对比、"
        "指数在均线与关键位上的位置、涨停与炸板情况。\n"
        "最后一段给下午的观察点与情景应对。"
    ),
    "evening": (
        "这是【收盘复盘】，全天收盘后发布。\n"
        "侧重：全天指数表现、量能变化、市场情绪（涨跌家数、涨停跌停、连板高度、炸板率）、"
        "板块轮动与主线持续性、技术形态所处位置。\n"
        "最后一段给下一交易日的观察框架与情景应对。"
    ),
}

SLOT_FOCUS_WEEKEND = {
    "morning": (
        "这是【周末早报】。\n"
        "侧重：过去一个交易日的欧美股市表现、美元与美债、原油黄金、港股与中概，"
        "以及周末公布的政策与消息。\n"
        "最后一段落到：这些外部变量对下周 A 股哪些方向可能形成影响，以及需要观察什么。"
    ),
    "noon": (
        "这是【周末午报】。\n"
        "侧重：周末政策与消息的梳理（产业政策、监管表态、宏观数据、行业事件），"
        "以及海外市场的最新变化。\n"
        "最后一段落到：政策与消息对应的行业或板块方向，给观察逻辑而不是给标的。"
    ),
    "evening": (
        "这是【周末晚报】，为下周开盘做铺垫。\n"
        "侧重：把整个周末的外围市场与政策消息串起来，判断下周初可能的市场情绪与结构。\n"
        "最后一段给下周的观察框架：哪些方向需要重点跟踪，什么信号出现意味着逻辑变化。"
    ),
}


def _num(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _format_market(data: dict | None) -> str:
    if not data:
        return ""
    lines: list[str] = []

    idx = data.get("indices") or []
    if idx:
        lines.append("【指数快照】")
        for i in idx:
            pct = _num(i.get("pct"))
            close = _num(i.get("close"))
            if pct is None:
                continue
            amt = _num(i.get("amount"))
            amt_s = f"，成交额约 {amt / 1e8:.0f} 亿" if amt else ""
            close_s = f" {close:g}" if close is not None else ""
            lines.append(f"- {i.get('name', '')}{close_s}（{pct:+.2f}%）{amt_s}")

    lim = data.get("limits") or {}
    if lim:
        parts = [f"{k} {v} 家" for k, v in lim.items() if v is not None]
        if parts:
            lines.append("")
            lines.append("【涨跌停】" + "，".join(parts))

    boards = data.get("boards") or {}
    up = boards.get("up") or []
    down = boards.get("down") or []
    if up or down:
        lines.append("")
        lines.append("【板块】")
        if up:
            lines.append(
                "- 领涨：" + "、".join(
                    f"{x.get('name', '')}{_num(x.get('pct')) or 0:+.2f}%" for x in up
                )
            )
        if down:
            lines.append(
                "- 领跌：" + "、".join(
                    f"{x.get('name', '')}{_num(x.get('pct')) or 0:+.2f}%" for x in down
                )
            )

    return "\n".join(lines)


def build_user_prompt(
    slot: str, mode: str, date_str: str, weekday: str, data: dict | None = None
) -> str:
    focus_map = SLOT_FOCUS_TRADING if mode == "trading" else SLOT_FOCUS_WEEKEND
    focus = focus_map.get(slot, focus_map["morning"])

    parts = [f"今天是 {date_str}（{weekday}）。", ""]

    block = _format_market(data)
    if block:
        parts.append(block)
        parts.append("")

    parts += [
        focus,
        "",
        "以上是刚抓到的实时行情快照，请以此为准，不要自行编造其他数字。",
        "记住：不确定的数字不要编，改用定性描述；不出现个股；操作建议用情景化表述。",
        "严格按 JSON 输出。",
    ]
    return "\n".join(parts)

