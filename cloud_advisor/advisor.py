# 说明：保留一行注释作为"牺牲层"，避免编辑工具误伤模块 docstring 首行。
"""主动诊断：在用户没说透时，识别痛点并主动发问。

为什么要有它：用户只会说「企业内部 OA，50 人使用，2核4G」，
但真正影响选型的是备份、公网访问、带宽、活动价续费这些他还没想到的事。
只在结果末尾丢一句"补充预算后可重新研究"是不够的——那不叫提问，叫免责声明。

这里全部是确定性规则，不调模型：规则可复现、可测试，
也不会编造用户没说过的需求。
"""

from __future__ import annotations

import re


def _has(text: str, pattern: str) -> bool:
    return bool(re.search(pattern, text, re.I))


def diagnose(raw_query: str, constraints=None, comparison=None) -> dict:
    """根据原话与解析出的约束，产出痛点提醒与主动追问。

    返回 {"pain_points": [...], "questions": [...]}。
    pain_points 是"你可能没细想、但很影响结论"的提醒；
    questions 是"答了就能把推荐定得更准"的追问。
    """
    text = raw_query or ""
    pain_points: list[str] = []
    questions: list[str] = []

    # ---- 场景识别：先说这类需求通常踩什么坑 ----
    if _has(text, r"企业|内部|OA|工单|办公|ERP|CRM|内部系统"):
        pain_points.append(
            "企业内部系统通常并发不高，但一旦被外网访问，带宽和安全就成了主要成本；"
            "如果只在公司内网用，带宽可以压到最低。"
        )
        questions.append("这套系统需要在公网访问吗？还是只在内网/办公网使用？")
        questions.append("数据需要备份吗？备份保留多久、是本地备份还是异地？")
        if _has(text, r"稳定|可备份|生产|高可用"):
            pain_points.append(
                "「稳定」「可备份」两个要求官网标价里看不出来："
                "轻量产品与标准云主机的 SLA、快照/备份能力不同，需要单独确认。"
            )

    if _has(text, r"游戏|小游戏|实时|在线|并发|高并发|直播"):
        pain_points.append(
            "实时类业务最怕的不是 CPU，而是带宽与流量超量计费和中途被打限速；"
            "峰值带宽 ≠ 固定带宽。"
        )
        questions.append("预计同时在线多少人？峰值带宽大概要多少 Mbps？")
        questions.append("会做多地域部署或 CDN 吗？")

    if _has(text, r"个人|建站|博客|演示|测试|学习|练手"):
        pain_points.append(
            "个人用途优先看活动价与续费价：首年活动价便宜不等于第二年便宜，"
            "续费价通常按刊例价。"
        )
        questions.append("更看重首年便宜，还是长期续费价稳定？")

    if _has(text, r"数据库|MySQL|PostgreSQL|Redis|Mongo"):
        pain_points.append(
            "数据库与应用同机部署会抢内存和磁盘 IO；数据盘和系统盘分开通常更稳。"
        )
        questions.append("数据库是和应用同机，还是打算单独买云数据库？")

    # ---- 约束缺失：问了才能算准 ----
    if constraints is not None:
        if getattr(constraints, "max_monthly_cny", None) is None:
            questions.append("预算大概是多少？（元/月，或写明元/年）")
        if getattr(constraints, "min_memory_gb", None) is None:
            questions.append("内存至少要多少？（比如 2GB 还是 4GB）")
        if getattr(constraints, "min_cpu", None) is None:
            questions.append("CPU 至少要几核？")
        if getattr(constraints, "min_disk_gb", None) is None:
            questions.append("系统盘/数据盘大概需要多大？")
    if not _has(text, r"带宽|Mbps|流量"):
        questions.append("带宽有要求吗？大概多少 Mbps、要不要固定带宽？")
    if not _has(text, r"地区|地域|香港|华北|华东|华南|北京|上海|广州"):
        questions.append("服务器放在哪个地域？（影响价格、访问速度和备案）")

    # ---- 对结果做针对性提醒 ----
    if comparison:
        providers = {p.provider_display_name for p in comparison if p.provider_display_name}
        if len(providers) <= 2 and len(providers) > 0:
            pain_points.append(
                f"本次只从 {len(providers)} 家平台拿到了有效价格；"
                "其他平台可能因登录门槛或页面结构没抽到，不代表它们没有更便宜的选择。"
            )
        cheap = [p for p in comparison if p.monthly_cost_cny is not None]
        if cheap:
            floor = min(p.monthly_cost_cny for p in cheap)
            if floor <= 10:
                pain_points.append(
                    "出现了极低价（≤10 元/月）的套餐，先确认是不是首年活动价、"
                    "限购一次或需要新用户资格——续费价通常不是这个数。"
                )

    # 去重，保持顺序
    pain_points = list(dict.fromkeys(pain_points))
    questions = list(dict.fromkeys(questions))
    return {"pain_points": pain_points, "questions": questions}


# --------------------------------------------------------------------------
# 研究前的澄清提问：把「一句话需求」拆成「我理解到的 + 还缺什么 + 可点选项」
# --------------------------------------------------------------------------

def _budget_options(text: str) -> list[dict]:
    if _has(text, r"企业|内部|OA|工单|办公"):
        return [
            {"label": "300 元/月以内", "value": "预算 300 元/月以内"},
            {"label": "500 元/月以内", "value": "预算 500 元/月以内"},
            {"label": "1000 元/月以内", "value": "预算 1000 元/月以内"},
            {"label": "3000 元/月以内", "value": "预算 3000 元/月以内"},
        ]
    if _has(text, r"游戏|在线|并发|直播"):
        return [
            {"label": "100 元/月以内", "value": "预算 100 元/月以内"},
            {"label": "200 元/月以内", "value": "预算 200 元/月以内"},
            {"label": "500 元/月以内", "value": "预算 500 元/月以内"},
        ]
    return [
        {"label": "50 元/月以内", "value": "预算 50 元/月以内"},
        {"label": "100 元/月以内", "value": "预算 100 元/月以内"},
        {"label": "200 元/月以内", "value": "预算 200 元/月以内"},
        {"label": "500 元/月以内", "value": "预算 500 元/月以内"},
    ]


def clarify(raw_query: str, constraints=None) -> dict:
    """研究前的澄清：复述理解 + 痛点提醒 + 带选项的追问。

    与 diagnose 的区别：diagnose 是研究完成后贴在报告末尾的补充；
    clarify 在点「开始比价」之前调用，让用户点几下就能补齐关键约束，
    比让用户重打一长段需求友好得多。同样全部是确定性规则，不调模型。

    返回：
      understanding: 已提取到的约束（人话短句）
      pain_points:   针对该场景的常见坑
      questions:     [{"id","question","options":[{"label","value"}],"allow_text":bool}]
      ready:          是否已经可以开始比价（核心约束齐全）
    """
    from .synthesize import rule_parse

    text = raw_query or ""
    parsed = rule_parse(text)
    c = constraints or parsed.constraints

    understanding: list[str] = []
    if parsed.intent:
        understanding.append(f"场景：{parsed.intent[:60]}")
    if c.min_cpu is not None or c.min_memory_gb is not None:
        spec = []
        if c.min_cpu is not None:
            spec.append(f"{c.min_cpu:g} 核")
        if c.min_memory_gb is not None:
            spec.append(f"{c.min_memory_gb:g}G 内存")
        understanding.append("规格下限：" + " / ".join(spec))
    if c.max_monthly_cny is not None:
        understanding.append(
            f"预算：≤ {c.max_monthly_cny:g} 元/月（约 {c.max_monthly_cny * 12:.0f} 元/年）"
        )
    if parsed.providers:
        understanding.append("只看这些平台：" + "、".join(parsed.providers))
    if "hk" in parsed.regions:
        understanding.append("地域：中国香港")
    elif parsed.regions:
        understanding.append("地域：中国大陆")

    questions: list[dict] = []

    if c.max_monthly_cny is None:
        questions.append(
            {
                "id": "budget",
                "question": "预算大概多少？（点一个，或在输入框里写具体数字）",
                "options": _budget_options(text),
                "allow_text": True,
            }
        )

    if c.min_cpu is None or c.min_memory_gb is None:
        questions.append(
            {
                "id": "spec",
                "question": "配置大概要什么档位？（规格是硬下限，低于它的套餐会被直接剔除）",
                "options": [
                    {"label": "2核2G（个人/演示）", "value": "2核2G"},
                    {"label": "2核4G（小型业务）", "value": "2核4G"},
                    {"label": "4核8G（中型业务）", "value": "4核8G"},
                    {"label": "8核16G（较高负载）", "value": "8核16G"},
                ],
                "allow_text": True,
            }
        )

    if not _has(text, r"带宽|Mbps|流量"):
        questions.append(
            {
                "id": "bandwidth",
                "question": "网络方面有硬要求吗？",
                "options": [
                    {"label": "固定带宽（更稳）", "value": "要固定带宽"},
                    {"label": "不限流量/峰值带宽即可", "value": "不限流量即可"},
                    {"label": "没要求，越便宜越好", "value": "带宽没特别要求"},
                ],
                "allow_text": False,
            }
        )

    if _has(text, r"企业|内部|OA|工单|办公|稳定|可备份|生产"):
        questions.append(
            {
                "id": "access",
                "question": "这套系统会在哪里被访问？",
                "options": [
                    {"label": "只在公司内网 / VPN", "value": "只在内网使用"},
                    {"label": "需要公网访问", "value": "需要公网访问"},
                ],
                "allow_text": False,
            }
        )
        questions.append(
            {
                "id": "backup",
                "question": "数据需要备份吗？",
                "options": [
                    {"label": "需要自动快照/备份", "value": "需要自动备份"},
                    {"label": "手动备份就行", "value": "手动备份即可"},
                    {"label": "暂时不需要", "value": "不需要备份"},
                ],
                "allow_text": False,
            }
        )

    if not _has(text, r"地区|地域|香港|华北|华东|华南|北京|上海|广州"):
        questions.append(
            {
                "id": "region",
                "question": "服务器放在哪个地域？",
                "options": [
                    {"label": "中国大陆", "value": "中国大陆"},
                    {"label": "中国香港", "value": "中国香港"},
                ],
                "allow_text": True,
            }
        )

    advice = diagnose(text, c, None)
    ready = c.max_monthly_cny is not None and (
        c.min_cpu is not None or c.min_memory_gb is not None
    )
    return {
        "understanding": understanding,
        "pain_points": advice["pain_points"],
        "questions": questions[:4],
        "ready": ready,
    }


__all__ = ["clarify", "diagnose"]
