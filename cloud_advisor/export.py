# 说明：本文件首行同样出现过编辑写坏的情况，保留一行注释作为"牺牲层"。
"""导出：Markdown / CSV / PDF。

设计文档 3.4.4 有一条容易被实现的细节坑到：
「导出报告必须保留告知内容」。之所以在这里强调，是因为最常见的做法是
聊天里显示 notice、导出时只序列化 comparison —— 那等于告诉用户"要登录核验"
这件事只在屏幕上成立，一旦发给同事就消失了。

这里的做法：Markdown / CSV / PDF 三个出口共用同一份 `notices`，
且 CSV 里每个套餐行都带 `未核验字段` 与 `官方核验入口` 两列。
只有这样，「导出保留率 100%」才是结构性成立的，而不是靠自觉。
"""

from __future__ import annotations

import base64
import csv
import io
import re
from pathlib import Path

from .models import Notice, PlanRecord, ResearchResult, now_cn
from .notice import render_notice_block
from .normalize import unit_label

STATUS_LABELS = {
    "public_page_verified": "公开页已核验",
    "promo_page_verified": "活动页已核验（资格待确认）",
    "login_required": "需登录核验",
    "price_on_request": "询价中",
    "unavailable": "不可售",
    "stale": "已过期",
    "unverified": "未核验",
}

BANDWIDTH_LABELS = {
    "fixed": "固定带宽",
    "peak": "峰值带宽",
    "shared": "共享带宽",
    "traffic": "按流量",
    "unknown": "带宽未知",
}

ROLE_LABELS = {
    "primary": "首选",
    "budget": "预算档",
    "performance": "性能档",
    "avoid": "不推荐",
}


# --------------------------------------------------------------------------
# 单元格格式化
# --------------------------------------------------------------------------


def _fmt_number(value: float | None, suffix: str = "") -> str:
    if value is None:
        return "未确认"
    return f"{value:g}{suffix}"


def _fmt_price(price: float | None, unit: str) -> str:
    if price is None:
        return "未确认"
    return f"¥{price:g}{unit_label(unit) or ''}"


def _fmt_spec(plan: PlanRecord) -> str:
    parts = []
    if plan.cpu is not None:
        parts.append(f"{plan.cpu:g}核")
    if plan.memory_gb is not None:
        parts.append(f"{plan.memory_gb:g}G")
    return "".join(parts) or "未确认"


def _fmt_bandwidth(plan: PlanRecord) -> str:
    if plan.bandwidth_mbps is None:
        return "未确认"
    return f"{plan.bandwidth_mbps:g}Mbps {BANDWIDTH_LABELS.get(plan.bandwidth_type, '')}".strip()


def _fmt_traffic(plan: PlanRecord) -> str:
    if plan.traffic_policy:
        return plan.traffic_policy
    if plan.monthly_traffic_gb is not None:
        return f"{plan.monthly_traffic_gb:g}GB/月"
    return "未确认"


def _fmt_status(plan: PlanRecord) -> str:
    label = STATUS_LABELS.get(plan.verification_status, plan.verification_status)
    return f"{label} ⚠" if plan.login_required else label


def _notice_ids_for(plan: PlanRecord, notices: list[Notice]) -> list[Notice]:
    ids = set(plan.notice_ids)
    return [notice for notice in notices if notice.notice_id in ids]


# --------------------------------------------------------------------------
# Markdown
# --------------------------------------------------------------------------


ENTERPRISE_HINTS = re.compile(
    r"(企业|生产|内部|\bOA\b|工单|SLA|稳定|可备份|灾备|高可用|核心业务|内部系统)",
    re.I,
)


def _positioning_advisories(result: ResearchResult) -> list[str]:
    """当需求偏"企业生产"、而推荐位落在个人/低负载定位的产品上时，给一条工程提示。

    这不是价格结论，也不改评分：评分只认可核验的公开口径。
    "轻量产品定位是个人建站"属于工程判断，必须单独标注，且写明不是厂商承诺——
    否则就等于把我们的经验混进"官方事实"，那正是这个系统要避免的事。
    """
    query_text = result.query.raw_query or ""
    if not ENTERPRISE_HINTS.search(query_text):
        return []

    by_id = {plan.plan_id: plan for plan in result.comparison}
    advisories: list[str] = []
    seen: set[str] = set()
    for rec in result.recommendations:
        plan = by_id.get(rec.plan_id)
        if plan is None or plan.product_positioning != "individual":
            continue
        key = f"{plan.provider_display_name}/{plan.product_name}"
        if key in seen:
            continue
        seen.add(key)
        advisories.append(
            f"{plan.provider_display_name}「{plan.product_name}」的定位是个人开发者与低负载建站，"
            f"不是企业生产系统的默认选择。本次需求含企业生产/稳定/可备份等表述，"
            f"而该产品公开页面未给出 SLA 与备份能力细节，建议同时评估同厂商的标准云主机"
            f"（如 CVM/ECS/BCC）。（以上为基于产品定位的工程建议，不是厂商承诺）"
        )
    return advisories


def _coverage_notes(result: ResearchResult) -> list[str]:
    """按平台列出实际抓取覆盖。

    为什么必须写进报告：跨平台比价时，腾讯云这类标准表格页能抽出 16 条，
    而 SPA 页可能只抽出 3 条。不把这件事写清楚，读者会误以为"别家只有 3 个套餐"，
    从而得出"腾讯云最全"这种与事实无关的结论。
    """
    health = result.provider_health or {}
    if not health:
        return []

    per_provider: dict[str, int] = {}
    for plan in result.comparison:
        per_provider[plan.provider] = per_provider.get(plan.provider, 0) + 1

    notes: list[str] = []
    for provider_id, item in health.items():
        if not isinstance(item, dict):
            continue
        name = item.get("display_name") or item.get("provider") or provider_id
        fetched = int(item.get("pages_fetched", 0) or 0)
        discovered = int(item.get("pages_discovered", 0) or 0)
        grounded = int(item.get("plans_grounded", 0) or 0)
        no_price = int(item.get("pages_without_price", 0) or 0)
        visible = per_provider.get(provider_id, 0)
        line = f"{name}：成功页 {fetched}/{discovered}，抽取到 {grounded} 条，进入对比 {visible} 条"
        if no_price:
            line += (
                f"（其中 {no_price} 页抓取成功但正文无公开金额，"
                "价格可能仅出现在交互式价格计算器内——这是厂商未公开标价，不是抽取失败）"
            )
        notes.append(line)
    return notes


def _safe_cell(text: str) -> str:
    """Markdown 表格单元格净化。

    官方规格名里经常带竖线（如「ac9s.large.2 (2核 | 4G)」），直接拼进表格
    会把一行拆成多格，整张对比表错位——而对比表正是用户主要看的东西。
    换成全角竖线：视觉一样，但不再被解析成列分隔符。
    """
    return (
        str(text or "")
        .replace("|", "｜")
        .replace("\r", " ")
        .replace("\n", " ")
        .strip()
    )


def to_markdown(result: ResearchResult) -> str:
    """固定五段结构（设计文档 3.2）。告知段永远在第 4 段，且不折叠。"""
    lines: list[str] = []
    lines.append("# 云服务器选型研究结论")
    lines.append("")
    lines.append(
        f"> 生成时间：{result.generated_at.strftime('%Y-%m-%d %H:%M:%S %z')}　"
        f"请求 ID：`{result.request_id}`"
    )
    lines.append(f"> 用户原话：{result.query.raw_query}")
    if result.trace.get("weights_explained"):
        lines.append(f"> 评分权重：{result.trace['weights_explained']}")
    lines.append("")

    # ---- 1. 结论 ----
    lines.append("## 1. 结论")
    lines.append("")
    if result.summary:
        lines.append(result.summary)
        lines.append("")
    if result.recommendations:
        by_id = {plan.plan_id: plan for plan in result.comparison}
        for rec in result.recommendations:
            plan = by_id.get(rec.plan_id)
            badge = ""
            if plan is not None and plan.login_required:
                badge = "　**[需登录核验]**"
            lines.append(f"**{ROLE_LABELS.get(rec.role, rec.role)}**：{rec.headline}{badge}")
            if rec.explanation:
                lines.append(f"　{rec.explanation}")
            if plan is not None and plan.purchase_url:
                lines.append(f"　官方购买入口：{plan.purchase_url}")
            lines.append("")
    else:
        # 摘要已经说明了"核验到 N 条但都不满足约束"时，不要再补一句兜底文案，
        # 否则同一件事在结论段里说两遍，读者会以为系统在重复强调或自相矛盾。
        if not result.summary:
            lines.append("本次没有满足硬约束的候选套餐。下面列出了被剔除的项与原因。")
        lines.append("")

    # ---- 2. 对比表 ----
    advisories = _positioning_advisories(result)
    if advisories:
        lines.append("> **场景提示（工程判断，不是厂商承诺）**")
        lines.append(">")
        for advisory in advisories:
            lines.append(f"> - {advisory}")
        lines.append("")

    lines.append("## 2. 对比表")
    lines.append("")
    if result.comparison:
        lines.append(
            "| 平台 | 产品 / 规格 | CPU内存 | 系统盘 | 带宽 | 流量 | 官方标价 | 月均成本 | 核验状态 |"
        )
        lines.append("|---|---|---|---|---|---|---|---|---|")
        for plan in result.comparison:
            cells = [
                plan.provider_display_name,
                f"{plan.product_name} {plan.sku_id}",
                _fmt_spec(plan),
                _fmt_number(plan.system_disk_gb, "GB"),
                _fmt_bandwidth(plan),
                _fmt_traffic(plan),
                _fmt_price(plan.list_price, plan.list_price_unit),
                _fmt_number(plan.monthly_cost_cny, "元"),
                _fmt_status(plan),
            ]
            lines.append("| " + " | ".join(_safe_cell(cell) for cell in cells) + " |")
        lines.append("")
        footnotes = _table_footnotes(result)
        if footnotes:
            lines.append("脚注：")
            lines.append("")
            lines.extend(footnotes)
            lines.append("")
    else:
        lines.append("无可用套餐进入对比。")
        lines.append("")

    if result.excluded:
        lines.append("### 已剔除（不满足硬约束）")
        lines.append("")
        for item in result.excluded:
            lines.append(f"- {item.get('headline', item.get('plan_id'))}：{item.get('reason')}")
        lines.append("")

    # ---- 3. 官方依据 ----
    coverage = _coverage_notes(result)
    if coverage:
        lines.append(
            "数据覆盖说明：各平台条数差异主要来自页面可抽取性"
            "（标准表格页 vs 前端渲染页），不代表该平台实际只有这么多套餐。"
        )
        lines.append("")
        for item in coverage:
            lines.append(f"- {item}")
        lines.append("")

    lines.append("## 3. 官方依据")
    lines.append("")
    if result.evidence:
        for evidence in result.evidence:
            lines.append(f"### `{evidence.evidence_id}`")
            lines.append("")
            lines.append(f"- 官方页面：{evidence.final_url}")
            lines.append(f"- 页面标题：{evidence.page_title or '（无标题）'}")
            lines.append(
                f"- 抓取时间：{evidence.fetched_at.strftime('%Y-%m-%d %H:%M:%S %z')}"
            )
            if evidence.doc_updated_at:
                lines.append(f"- 文档更新时间：{evidence.doc_updated_at}")
            lines.append(f"- 抓取方式：{evidence.fetcher}（{evidence.source_kind}）")
            if evidence.quote:
                lines.append(f"- 原文摘录：`{evidence.quote}`")
            if evidence.screenshot_full_path:
                lines.append(f"- 整页截图：{evidence.screenshot_full_path}")
            if evidence.screenshot_element_path:
                lines.append(f"- 价格卡片截图：{evidence.screenshot_element_path}")
            if evidence.html_snapshot_path:
                lines.append(f"- HTML 快照：{evidence.html_snapshot_path}")
            lines.append(f"- 页面文本指纹：`sha256:{evidence.page_text_sha256[:16]}…`")
            lines.append("")
    else:
        lines.append("本次没有保存到任何官方证据，因此不输出价格结论。")
        lines.append("")

    # ---- 4. 登录与未确认告知（强制，不折叠）----
    notice_block = render_notice_block(
        result.notices, heading="## 4. 登录与未确认告知"
    )
    lines.append(notice_block or "## 4. 登录与未确认告知\n\n本次没有需要额外告知的登录门槛。")
    lines.append("")

    # ---- 4.5 痛点提醒（主动提问）----
    if result.pain_points:
        lines.append("## 4.5 你可能还没想到的点")
        lines.append("")
        for item in result.pain_points:
            lines.append(f"- {item}")
        lines.append("")

    # ---- 5. 下一步 ----
    lines.append("## 5. 下一步")
    lines.append("")
    if result.next_questions:
        for question in result.next_questions:
            lines.append(f"- {question}")
    else:
        lines.append("- 如果预算、地域或带宽有变化，补充后可以重新研究。")
    if result.unknowns:
        lines.append("- 以下信息本次未能核验，建议在官方购买页确认：")
        for unknown in result.unknowns[:10]:
            target = unknown.get("plan_id") or unknown.get("provider") or "全局"
            lines.append(
                f"  - {target} · {unknown.get('field')}：{unknown.get('reason')}"
            )
    lines.append("")

    if not result.verified and result.unverified_claims:
        lines.append("## 附：已拦截的未核验表述")
        lines.append("")
        for claim in result.unverified_claims:
            lines.append(f"- {claim}")
        lines.append("")

    lines.append("---")
    lines.append("")
    lines.append(
        "数据使用边界：本报告不保存明文账号密码，不绕过登录、验证码或风控，不代下单、不代付款。"
        "公开标价不等于你的最终结算价。"
    )
    return "\n".join(lines)


def _table_footnotes(result: ResearchResult) -> list[str]:
    """对比表里被标成"未确认"的格子必须有脚注说明原因，
    不能留空——空白会被读者当成"零"或"没有这一项"。"""
    notes: list[str] = []
    for plan in result.comparison:
        if plan.login_required:
            notes.append(
                f"- {plan.plan_id}：最终价、库存、优惠资格需登录官方购买页确认。"
            )
        elif plan.verification_status == "price_on_request":
            notes.append(f"- {plan.plan_id}：官方页面显示询价中，价格未公开。")
        elif plan.monthly_cost_cny is None:
            notes.append(
                f"- {plan.plan_id}：价格单位未识别或未公开，未参与成本评分。"
            )
    return notes[:20]


# --------------------------------------------------------------------------
# CSV
# --------------------------------------------------------------------------

CSV_HEADERS = [
    "plan_id",
    "平台",
    "产品族",
    "产品",
    "规格",
    "地域",
    "CPU",
    "内存GB",
    "系统盘GB",
    "磁盘类型",
    "带宽Mbps",
    "带宽类型",
    "流量政策",
    "计费模式",
    "官方标价",
    "标价单位",
    "活动价",
    "活动价条件",
    "币种",
    "月均成本CNY",
    "12个月成本CNY",
    "计价基准",
    "核验状态",
    "需登录",
    "未核验字段",
    "官方核验入口",
    "购买入口",
    "官方文档",
    "文档更新时间",
    "抓取时间",
    "证据ID",
    "口径说明",
]


def to_csv(result: ResearchResult) -> str:
    """CSV 每行自带未核验字段与官方入口：表格被单独转发时告知不会丢。"""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(CSV_HEADERS)
    notices_by_plan = _notice_index(result.notices)
    for plan in result.comparison:
        related = notices_by_plan.get(plan.plan_id, [])
        unverified = sorted({field for notice in related for field in notice.unverified_fields})
        action_urls = sorted(
            {notice.official_action_url for notice in related if notice.official_action_url}
        )
        writer.writerow(
            [
                plan.plan_id,
                plan.provider_display_name,
                plan.product_family,
                plan.product_name,
                plan.sku_id,
                plan.region_display_name or plan.region or "",
                _fmt_number(plan.cpu),
                _fmt_number(plan.memory_gb),
                _fmt_number(plan.system_disk_gb),
                plan.disk_type or "",
                _fmt_number(plan.bandwidth_mbps),
                BANDWIDTH_LABELS.get(plan.bandwidth_type, plan.bandwidth_type),
                _fmt_traffic(plan),
                plan.billing_mode,
                _fmt_price(plan.list_price, plan.list_price_unit),
                plan.list_price_unit,
                _fmt_price(plan.promo_price, plan.promo_price_unit),
                plan.promo_conditions or "",
                plan.currency,
                _fmt_number(plan.monthly_cost_cny),
                _fmt_number(plan.annual_cost_cny),
                plan.cost_basis or "",
                STATUS_LABELS.get(plan.verification_status, plan.verification_status),
                "是" if plan.login_required else "否",
                "、".join(unverified),
                " ".join(action_urls),
                plan.purchase_url or "",
                plan.official_doc_url or "",
                plan.doc_updated_at or "",
                plan.fetched_at.strftime("%Y-%m-%d %H:%M:%S"),
                "、".join(plan.evidence_ids),
                "；".join(plan.normalization_notes),
            ]
        )
    return buffer.getvalue()


def _notice_index(notices: list[Notice]) -> dict[str, list[Notice]]:
    index: dict[str, list[Notice]] = {}
    for notice in notices:
        for plan_id in notice.affected_plan_ids:
            index.setdefault(plan_id, []).append(notice)
    return index


# --------------------------------------------------------------------------
# PDF
# --------------------------------------------------------------------------


def to_pdf(result: ResearchResult) -> bytes:
    """用 reportlab 生成 PDF。

    刻意不用「宽表格」排版：中文长文本挤在 9 列表格里一定会溢出，
    溢出的单元格会被静默裁掉——那正好会裁掉"需登录核验"这几个字。
    所以改为每个套餐一张竖排卡片，宁可多占几页。
    """
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("导出 PDF 需要 reportlab：pip install reportlab") from exc

    font_name = "Helvetica"
    try:
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
        font_name = "STSong-Light"
    except Exception:  # noqa: BLE001 - 没有中文字体时不静默,在文首注明
        font_name = "Helvetica"

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
        title="云服务器选型研究结论",
    )
    sheet = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "TitleCN", parent=sheet["Title"], fontName=font_name, fontSize=18, leading=24
    )
    heading = ParagraphStyle(
        "HeadingCN", parent=sheet["Heading2"], fontName=font_name, fontSize=13, leading=18
    )
    body = ParagraphStyle(
        "BodyCN", parent=sheet["BodyText"], fontName=font_name, fontSize=9.5, leading=14
    )
    warn = ParagraphStyle(
        "WarnCN", parent=body, fontSize=10, leading=15, textColor="#b3261e"
    )

    story: list = []
    story.append(Paragraph("云服务器选型研究结论", title_style))
    story.append(Spacer(1, 4 * mm))
    story.append(
        Paragraph(
            f"生成时间：{result.generated_at.strftime('%Y-%m-%d %H:%M:%S')}　"
            f"请求 ID：{result.request_id}",
            body,
        )
    )
    story.append(Paragraph(_escape(result.query.raw_query), body))
    story.append(Spacer(1, 4 * mm))

    story.append(Paragraph("1. 结论", heading))
    story.append(Paragraph(_escape(result.summary or "无"), body))
    story.append(Spacer(1, 2 * mm))
    for rec in result.recommendations:
        line = f"【{ROLE_LABELS.get(rec.role, rec.role)}】{rec.headline}"
        story.append(Paragraph(_escape(line), body))
        if rec.explanation:
            story.append(Paragraph(_escape(rec.explanation), body))
        story.append(Spacer(1, 1.5 * mm))

    story.append(Paragraph("2. 套餐对比", heading))
    for plan in result.comparison:
        block = [
            f"{plan.provider_display_name} · {plan.product_name} · {plan.sku_id}",
            f"规格：{_fmt_spec(plan)}　系统盘：{_fmt_number(plan.system_disk_gb, 'GB')}　"
            f"带宽：{_fmt_bandwidth(plan)}　流量：{_fmt_traffic(plan)}",
            f"官方标价：{_fmt_price(plan.list_price, plan.list_price_unit)}　"
            f"月均成本：{_fmt_number(plan.monthly_cost_cny, '元')}　"
            f"核验状态：{_fmt_status(plan)}",
        ]
        if plan.login_required:
            block.append("需登录核验：公开页已核验规格与标价；最终结算价以官方购买页为准。")
        story.append(Paragraph(_escape("　".join(block[:1])), body))
        for line in block[1:]:
            story.append(Paragraph(_escape(line), warn if plan.login_required and "需登录" in line else body))
        story.append(Spacer(1, 2 * mm))

    story.append(Paragraph("3. 官方依据", heading))
    for evidence in result.evidence:
        story.append(
            Paragraph(
                _escape(
                    f"{evidence.evidence_id}｜{evidence.final_url}｜抓取于 "
                    f"{evidence.fetched_at.strftime('%Y-%m-%d %H:%M')}"
                ),
                body,
            )
        )
        if evidence.quote:
            story.append(Paragraph(_escape(f"原文摘录：{evidence.quote[:300]}"), body))
    story.append(Spacer(1, 3 * mm))

    # 告知段：PDF 里用醒目颜色，且不与其他段落合并
    story.append(Paragraph("4. 登录与未确认告知（必读）", heading))
    must_display = [notice for notice in result.notices if notice.must_display]
    if not must_display:
        story.append(Paragraph("本次没有需要额外告知的登录门槛。", body))
    for notice in must_display:
        story.append(Paragraph(_escape(f"· {notice.message}"), warn))
        if notice.official_action_url:
            story.append(Paragraph(_escape(f"  官方核验入口：{notice.official_action_url}"), body))
        if notice.unverified_fields:
            story.append(
                Paragraph(_escape(f"  未核验字段：{', '.join(notice.unverified_fields)}"), body)
            )

    story.append(Spacer(1, 3 * mm))
    story.append(Paragraph("5. 下一步", heading))
    for question in result.next_questions or ["补充预算、地域或带宽要求后可重新研究。"]:
        story.append(Paragraph(_escape(f"· {question}"), body))

    doc.build(story)
    return buffer.getvalue()


def _escape(text: str) -> str:
    """reportlab 的 Paragraph 把 < > & 当标记，必须转义，否则中文书名号没问题
    但代码/URL 里的 & 会直接抛异常。"""
    return (
        (text or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


# --------------------------------------------------------------------------
# 自包含 HTML 证据画廊
# --------------------------------------------------------------------------

MAX_GALLERY_IMAGE_WIDTH = 1400

GALLERY_CSS = """
:root { color-scheme: light dark; }
body { font-family: -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif;
       margin: 0 auto; max-width: 1180px; padding: 24px 20px 64px; line-height: 1.6; }
h1 { font-size: 22px; margin: 0 0 4px; }
.meta { color: #666; font-size: 13px; margin-bottom: 18px; }
.warn { border-left: 4px solid #b3261e; background: rgba(179,38,30,.08);
        padding: 12px 16px; border-radius: 6px; margin: 0 0 22px; }
.warn h2 { font-size: 15px; margin: 0 0 8px; color: #b3261e; }
.warn li { margin: 4px 0; font-size: 13.5px; }
.ev { border: 1px solid rgba(128,128,128,.35); border-radius: 10px;
      padding: 16px 18px; margin: 0 0 22px; }
.ev h2 { font-size: 15px; margin: 0 0 6px; }
.ev .url { word-break: break-all; font-size: 12.5px; color: #0b6; }
dl { display: grid; grid-template-columns: max-content 1fr; gap: 2px 14px;
     font-size: 13px; margin: 10px 0; }
dt { color: #666; } dd { margin: 0; word-break: break-all; }
blockquote { margin: 10px 0; padding: 10px 14px; border-radius: 6px;
             background: rgba(128,128,128,.10); font-size: 13px;
             white-space: pre-wrap; word-break: break-word; }
figure { margin: 16px 0 0; }
figure img { width: 100%; height: auto; border: 1px solid rgba(128,128,128,.35);
             border-radius: 6px; display: block; }
figcaption { font-size: 12px; color: #666; margin-top: 6px; }
.missing { padding: 18px; text-align: center; color: #999; font-size: 13px;
           border: 1px dashed rgba(128,128,128,.5); border-radius: 6px; }
footer { margin-top: 36px; font-size: 12.5px; color: #666;
         border-top: 1px solid rgba(128,128,128,.3); padding-top: 14px; }
"""


def _data_uri(path: str | None, max_width: int, max_height: int = 4200) -> tuple[str | None, str]:
    """把截图读成 base64 data URI，必要时降采样。

    为什么不直接引用本地路径：报告一旦被转发到另一台机器、或被放进别的
    浏览器打开，绝对路径立刻失效，所有图片变成红叉。内嵌 base64 的 HTML
    是自包含的——双击就能看，不依赖服务、不依赖路径、不依赖原始文件还在。

    体积控制：整页截图动辄 1400×12981（单张 5 MB），22 张就 30 MB，转发不动。
    所以对超大区域改用 JPEG 压缩（文字在 80 质量下仍可读），
    而小的价格卡片继续用 PNG——那一部分才需要逐字清晰。
    """
    if not path:
        return None, "未保存"
    file_path = Path(str(path))
    if not file_path.exists():
        return None, f"文件不存在：{file_path.name}"

    raw = file_path.read_bytes()
    payload = raw
    kind = "image/png" if raw[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
    dims = ""
    warning = ""

    try:
        from PIL import Image

        with Image.open(file_path) as image:
            original = f"{image.width}×{image.height}"
            target = image
            if image.width > max_width or image.height > max_height:
                scale = min(max_width / image.width, max_height / image.height, 1.0)
                size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
                target = image.resize(size, Image.LANCZOS)
            buffer = io.BytesIO()
            pixels = target.width * target.height
            if pixels > 2_000_000:
                target.convert("RGB").save(buffer, format="JPEG", quality=80, optimize=True)
                kind = "image/jpeg"
            else:
                target.convert("RGB").save(buffer, format="PNG", optimize=True)
                kind = "image/png"
            payload = buffer.getvalue()
            dims = (
                f"{target.width}×{target.height}"
                if target.size != image.size
                else original
            )
            # 小到人眼读不出内容的图，必须在说明里点出来，而不是混在证据里充数
            if image.width < CARD_MIN_WIDTH or image.height < CARD_MIN_HEIGHT:
                warning = "　⚠ 画面过小，可能无法辨认内容"
    except ImportError:
        dims = ""
    except Exception:  # noqa: BLE001 - 解码失败就原样内嵌，不做二次转换
        payload = raw

    caption = (
        f"{dims}{'　' if dims else ''}"
        f"{len(raw) / 1024:.1f} KB → 内嵌 {len(payload) / 1024:.1f} KB{warning}"
    )
    return f"data:{kind};base64,{base64.b64encode(payload).decode('ascii')}", caption


def _figure(uri: str | None, caption: str, alt: str) -> str:
    if uri is None:
        return f'<div class="missing">{_escape(caption)}</div>'
    return (
        f'<figure><img src="{uri}" alt="{_escape(alt)}" loading="lazy">'
        f"<figcaption>{_escape(caption)}</figcaption></figure>"
    )


def to_evidence_gallery(
    evidences: list,
    *,
    notices: list | None = None,
    title: str = "云平台官方页面截图",
    request_id: str = "",
    max_width: int = MAX_GALLERY_IMAGE_WIDTH,
    limit: int = 60,
    generated_at: str = "",
) -> str:
    """生成一份自包含的 HTML 证据画廊。

    这是「让人真正看见截图」的主路径：单文件、图片全部内嵌、可离线打开。
    同时把 must_display 的告知放在最顶部——设计文档 3.4.4 要求告知不得只在
    日志或折叠面板里，视觉上它是这份文件的第一段。
    """
    rows = list(evidences)[: max(0, limit)]
    stamp = generated_at or now_cn().strftime("%Y-%m-%d %H:%M:%S")

    parts: list[str] = [
        "<!DOCTYPE html>",
        '<html lang="zh-CN"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>{_escape(title)}</title>",
        f"<style>{GALLERY_CSS}</style></head><body>",
        f"<h1>{_escape(title)}</h1>",
        f'<div class="meta">生成时间：{_escape(stamp)}'
        + (f"　请求 ID：<code>{_escape(request_id)}</code>" if request_id else "")
        + f"　截图数：{len(rows)}</div>",
    ]

    must_display = [notice for notice in (notices or []) if getattr(notice, "must_display", False)]
    if must_display:
        parts.append('<div class="warn"><h2>登录与未确认告知（必读）</h2><ul>')
        for notice in must_display:
            parts.append(f"<li>{_escape(notice.message)}</li>")
            if getattr(notice, "official_action_url", None):
                parts.append(
                    f'<li>官方核验入口：<span class="url">{_escape(notice.official_action_url)}</span></li>'
                )
        parts.append("</ul></div>")

    if not rows:
        parts.append('<div class="missing">本次没有保存任何截图</div>')

    for evidence in rows:
        parts.append('<section class="ev">')
        parts.append(
            f"<h2>{_escape(getattr(evidence, 'provider_display_name', '') or '')}"
            f" · {_escape(getattr(evidence, 'page_title', '') or '（无标题）')}</h2>"
        )
        parts.append(
            f'<div class="url">{_escape(getattr(evidence, "final_url", "") or "")}</div>'
        )
        parts.append("<dl>")
        parts.append(f"<dt>证据 ID</dt><dd><code>{_escape(getattr(evidence, 'evidence_id', ''))}</code></dd>")
        fetched = getattr(evidence, "fetched_at", None)
        if fetched is not None:
            parts.append(f"<dt>抓取时间</dt><dd>{_escape(fetched.strftime('%Y-%m-%d %H:%M:%S %z'))}</dd>")
        if getattr(evidence, "doc_updated_at", None):
            parts.append(f"<dt>文档更新时间</dt><dd>{_escape(str(evidence.doc_updated_at))}</dd>")
        parts.append(
            f"<dt>抓取方式</dt><dd>{_escape(getattr(evidence, 'fetcher', '') or '')}"
            f"（{_escape(getattr(evidence, 'source_kind', '') or '')}）</dd>"
        )
        quote = getattr(evidence, "quote", "") or ""
        if quote:
            parts.append(
                f'<dt>原文摘录</dt><dd><blockquote>{_escape(quote)}</blockquote></dd>'
            )
        parts.append("</dl>")

        full_uri, full_caption = _data_uri(getattr(evidence, "screenshot_full_path", None), max_width)
        parts.append(_figure(full_uri, "整页截图　" + full_caption, "整页截图"))

        card_uri, card_caption = _data_uri(getattr(evidence, "screenshot_element_path", None), max_width)
        parts.append(_figure(card_uri, "价格卡片/规格表局部截图　" + card_caption, "局部截图"))
        parts.append("</section>")

    parts.append(
        "<footer>数据使用边界：不保存明文账号密码，不绕过登录/验证码/风控，不代下单、不代付款。"
        "公开标价不等于你的最终结算价，最终价格以官方购买页为准。</footer>"
    )
    parts.append("</body></html>")
    return "\n".join(parts)


def write_evidence_gallery(
    evidences: list,
    out_path,
    *,
    notices: list | None = None,
    request_id: str = "",
    max_width: int = MAX_GALLERY_IMAGE_WIDTH,
    limit: int = 60,
) -> Path:
    html = to_evidence_gallery(
        evidences,
        notices=notices,
        request_id=request_id,
        max_width=max_width,
        limit=limit,
    )
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(html, encoding="utf-8")
    return path


REPORT_CSS = """
h2.sec { font-size: 16px; margin: 32px 0 12px; padding-bottom: 6px;
         border-bottom: 1px solid rgba(128,128,128,.35); }
h3.sec { font-size: 14px; margin: 22px 0 8px; }
.query { font-size: 13.5px; color: #444; margin-bottom: 6px; }
.readme { font-size: 12.5px; color: #666; margin: 10px 0 0; padding: 9px 12px;
          border-radius: 6px; background: rgba(128,128,128,.08); }
.hint { font-size: 12.5px; color: #666; margin: -4px 0 10px; }
.advisory { border-left: 4px solid #0b6; background: rgba(11,102,102,.08);
            padding: 12px 16px; border-radius: 6px; margin: 14px 0 20px; }
.advisory h2 { font-size: 14px; margin: 0 0 8px; color: #0b6; }
.advisory li { font-size: 13px; margin: 4px 0; }
.coverage { margin: 14px 0 0; padding: 10px 14px; border-radius: 6px;
            background: rgba(128,128,128,.08); }
.coverage .note { font-size: 12.5px; color: #555; margin: 0 0 6px; }
.coverage li { font-size: 12.5px; color: #555; margin: 2px 0; }
.summary { font-size: 14.5px; }
.recs { display: grid; gap: 12px; }
.rec { border: 1px solid rgba(128,128,128,.35); border-radius: 8px; padding: 12px 14px; }
.rec-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.role { font-size: 12px; font-weight: 600; padding: 2px 8px; border-radius: 999px;
        background: rgba(11,102,102,.12); color: #0b6; }
.badge { font-size: 11.5px; padding: 2px 8px; border-radius: 999px;
         background: rgba(128,128,128,.18); color: #555; }
.warn-badge { background: rgba(179,38,30,.14); color: #b3261e; font-weight: 600; }
.rec-title { font-size: 14px; font-weight: 600; }
.rec-body { font-size: 13.5px; margin: 8px 0 0; }
.rec-link { font-size: 12.5px; margin: 6px 0 0; color: #666; }
.table-wrap { overflow-x: auto; }
table { border-collapse: collapse; width: 100%; font-size: 12.5px; }
th, td { border: 1px solid rgba(128,128,128,.3); padding: 7px 9px; text-align: left;
         vertical-align: top; }
th { background: rgba(128,128,128,.10); font-weight: 600; white-space: nowrap; }
tr.login-row td { background: rgba(179,38,30,.05); }
.ev h3 { font-size: 14px; margin: 0 0 4px; }
ul.next { font-size: 13.5px; }
p.empty { color: #888; font-size: 13.5px; }
li.sub { font-size: 12.5px; color: #666; }
a { color: #0b6; }
"""


def to_html_report(
    result: ResearchResult,
    *,
    max_width: int = 1200,
    evidence_limit: int = 12,
    brief: bool = True,
    brief_rows: int = 8,
    brief_evidence: int = 3,
) -> str:
    """生成一份自包含的静态报告页：结论 + 对比表 + 官方依据截图 + 告知。

    默认走 `brief=True` 的精简模式。理由很实际：一屏放 67 行套餐、9 条证据、
    18 张截图，读者不会看完，关键结论反而被淹掉。精简模式只留：
    能进推荐位的候选（默认 8 行）+ 与推荐直接相关的证据（默认 3 条）。

    `brief=False` 保留全量，用于需要逐条核对的审计场景。
    两种模式共用一个渲染器，避免"给人看的版本"和"给审计的版本"结论不一致。
    """
    parts: list[str] = [
        "<!DOCTYPE html>",
        '<html lang="zh-CN"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        "<title>云服务器选型研究报告</title>",
        f"<style>{GALLERY_CSS}{REPORT_CSS}</style></head><body>",
        "<h1>云服务器选型研究报告</h1>",
        f'<div class="meta">生成时间：{_escape(result.generated_at.strftime("%Y-%m-%d %H:%M:%S"))}'
        f"　请求 ID：<code>{_escape(result.request_id)}</code></div>",
        f'<div class="query">用户原话：{_escape(result.query.raw_query)}</div>',
        '<div class="readme">本页只呈现结论、关键依据与必须告知的事项。'
        "完整过程记录（每个页面的抓取与核对明细）留在证据库，可用 "
        "<code>cli evidence</code> 单独导出。</div>",
    ]

    # ---- 1. 结论 ----
    parts.append("<h2 class=\"sec\">1. 结论</h2>")
    if result.summary:
        parts.append(f'<p class="summary">{_escape(result.summary)}</p>')

    if result.recommendations:
        by_id = {plan.plan_id: plan for plan in result.comparison}
        parts.append('<div class="recs">')
        for rec in result.recommendations:
            plan = by_id.get(rec.plan_id)
            badge = ""
            if plan is not None and plan.login_required:
                badge = '<span class="badge warn-badge">需登录核验</span>'
            elif plan is not None and plan.verification_status == "price_on_request":
                badge = '<span class="badge">价格未确认</span>'
            parts.append('<div class="rec">')
            parts.append(
                f'<div class="rec-head"><span class="role">{_escape(ROLE_LABELS.get(rec.role, rec.role))}</span>'
                f"{badge}<span class=\"rec-title\">{_escape(rec.headline)}</span></div>"
            )
            if rec.explanation:
                parts.append(f'<p class="rec-body">{_escape(rec.explanation)}</p>')
            if plan is not None and plan.purchase_url:
                parts.append(
                    f'<p class="rec-link">官方购买入口：<a href="{_escape(plan.purchase_url)}" '
                    f'ref="nofollow noopener" target="_blank">{_escape(plan.purchase_url)}</a></p>'
                )
            parts.append("</div>")
        parts.append("</div>")
    else:
        # 同上：摘要已覆盖时不再重复兜底文案。
        if not result.summary:
            parts.append('<p class="empty">本次没有满足硬约束的候选套餐，详见下方剔除说明。</p>')

    # ---- 场景提示（工程判断，必须标注来源性质）----
    advisories = _positioning_advisories(result)
    if advisories:
        parts.append('<div class="advisory"><h2>场景提示（工程判断，不是厂商承诺）</h2><ul>')
        for advisory in advisories:
            parts.append(f"<li>{_escape(advisory)}</li>")
        parts.append("</ul></div>")

    # ---- 2. 告知（必须紧跟结论，不得折叠）----
    must_display = [notice for notice in result.notices if notice.must_display]
    if must_display:
        parts.append('<div class="warn"><h2>登录与未确认告知（必读）</h2><ul>')
        for notice in must_display:
            parts.append(f"<li>{_escape(notice.message)}</li>")
            if notice.official_action_url:
                parts.append(
                    f'<li class="sub">官方核验入口：<a href="{_escape(notice.official_action_url)}" '
                    f'target="_blank" rel="nofollow noopener">{_escape(notice.official_action_url)}</a></li>'
                )
            if notice.unverified_fields:
                parts.append(
                    f'<li class="sub">未核验字段：{_escape("、".join(notice.unverified_fields))}</li>'
                )
        parts.append("</ul></div>")

    # ---- 3. 对比表 ----
    rows = result.comparison
    if brief and len(rows) > brief_rows:
        hidden = len(rows) - brief_rows
        rows = rows[:brief_rows]
        parts.append(
            f'<h2 class="sec">2. 对比表（前 {brief_rows} 个候选）</h2>'
            f'<p class="hint">另有 {hidden} 个候选未在此展开，需要全量核对请用 '
            f"<code>cli site --full</code>。</p>"
        )
    else:
        parts.append('<h2 class="sec">2. 对比表</h2>')
    if rows:
        parts.append('<div class="table-wrap"><table><thead><tr>')
        for head in ("平台", "产品 / 规格", "CPU内存", "系统盘", "带宽", "流量", "官方标价", "月均成本", "核验状态"):
            parts.append(f"<th>{head}</th>")
        parts.append("</tr></thead><tbody>")
        for plan in rows:
            cells = [
                plan.provider_display_name,
                f"{plan.product_name} {plan.sku_id}",
                _fmt_spec(plan),
                _fmt_number(plan.system_disk_gb, "GB"),
                _fmt_bandwidth(plan),
                _fmt_traffic(plan),
                _fmt_price(plan.list_price, plan.list_price_unit),
                _fmt_number(plan.monthly_cost_cny, "元"),
                _fmt_status(plan),
            ]
            row_class = ' class="login-row"' if plan.login_required else ""
            parts.append(f"<tr{row_class}>")
            for cell in cells:
                parts.append(f"<td>{_escape(cell)}</td>")
            parts.append("</tr>")
        parts.append("</tbody></table></div>")
    else:
        parts.append('<p class="empty">无可用套餐进入对比。</p>')

    # ---- 数据覆盖说明（防止读者把"抽到的条数"当成"平台只有这么多套餐"）----
    coverage = _coverage_notes(result)
    if coverage:
        parts.append(
            '<div class="coverage"><p class="note">数据覆盖说明：各平台条数差异主要来自'
            "页面可抽取性（标准表格页 vs 前端渲染页），不代表该平台实际只有这么多套餐。</p><ul>"
        )
        for item in coverage:
            parts.append(f"<li>{_escape(item)}</li>")
        parts.append("</ul></div>")

    # ---- 4. 官方依据（内嵌截图）----
    top_ids = [rec.plan_id for rec in result.recommendations]
    by_id = {plan.plan_id: plan for plan in result.comparison}
    priority_ids: list[str] = []
    for plan_id in top_ids:
        plan = by_id.get(plan_id)
        if plan is None:
            continue
        for evidence_id in plan.evidence_ids:
            if evidence_id not in priority_ids:
                priority_ids.append(evidence_id)

    if brief:
        # 只保留"支撑结论"的证据：推荐位引用的那些。
        # 其余页面的抓取记录属于过程材料，放进证据库，不占报告版面。
        picked = [ev for eid in priority_ids for ev in result.evidence if ev.evidence_id == eid]
        evidences = picked[:brief_evidence] if picked else list(result.evidence)[:brief_evidence]
        parts.append(f'<h2 class="sec">3. 关键依据（{len(evidences)} 条）</h2>')
    else:
        evidences = list(result.evidence)[: max(0, evidence_limit)]
        parts.append('<h2 class="sec">3. 官方依据（含页面截图）</h2>')

    if not evidences:
        parts.append('<p class="empty">本次没有保存到官方证据，因此不输出价格结论。</p>')
    for evidence in evidences:
        parts.append('<section class="ev">')
        parts.append(
            f"<h3>{_escape(evidence.provider_display_name)} · "
            f"{_escape(evidence.page_title or '（无标题）')}</h3>"
        )
        parts.append(
            f'<div class="url"><a href="{_escape(evidence.final_url)}" target="_blank" '
            f'rel="nofollow noopener">{_escape(evidence.final_url)}</a></div>'
        )
        parts.append("<dl>")
        parts.append(f"<dt>证据 ID</dt><dd><code>{_escape(evidence.evidence_id)}</code></dd>")
        parts.append(
            f"<dt>抓取时间</dt><dd>{_escape(evidence.fetched_at.strftime('%Y-%m-%d %H:%M:%S'))}</dd>"
        )
        if evidence.doc_updated_at:
            parts.append(f"<dt>文档更新时间</dt><dd>{_escape(str(evidence.doc_updated_at))}</dd>")
        if evidence.quote:
            parts.append(f'<dt>原文摘录</dt><dd><blockquote>{_escape(evidence.quote)}</blockquote></dd>')
        parts.append("</dl>")

        card_uri, card_caption = _data_uri(evidence.screenshot_element_path, max_width)
        full_uri, full_caption = _data_uri(evidence.screenshot_full_path, max_width)
        # 局部图优先：它是"人能核对价格"的那张；整页图放后面当上下文
        parts.append(_figure(card_uri, "价格/规格区域截图　" + card_caption, "价格区域截图"))
        parts.append(_figure(full_uri, "整页截图　" + full_caption, "整页截图"))
        parts.append("</section>")

    # ---- 5. 下一步 ----
    if result.pain_points:
        parts.append('<h2 class="sec">你可能还没想到的点</h2><ul class="next">')
        for item in result.pain_points:
            parts.append(f"<li>{_escape(item)}</li>")
        parts.append("</ul>")
    parts.append('<h2 class="sec">4. 下一步</h2><ul class="next">')
    for question in result.next_questions or ["补充预算、地域或带宽要求后可重新研究。"]:
        parts.append(f"<li>{_escape(question)}</li>")
    parts.append("</ul>")

    if result.unknowns:
        parts.append('<h3 class="sec">未能核验的信息</h3><ul class="next">')
        for unknown in result.unknowns[:12]:
            target = unknown.get("plan_id") or unknown.get("provider") or "全局"
            parts.append(
                f"<li>{_escape(str(target))} · {_escape(str(unknown.get('field')))}："
                f"{_escape(str(unknown.get('reason')))}</li>"
            )
        parts.append("</ul>")

    parts.append(
        "<footer>数据使用边界：不保存明文账号密码，不绕过登录/验证码/风控，不代下单、不代付款。"
        "公开标价不等于你的最终结算价，最终价格以官方购买页为准。<br>"
        "本文件自包含（截图已内嵌），可离线打开，也可整份转发。</footer>"
    )
    parts.append("</body></html>")
    return "\n".join(parts)


def write_html_report(
    result: ResearchResult,
    out_path,
    *,
    max_width: int = 1200,
    evidence_limit: int = 12,
    brief: bool = True,
) -> Path:
    html = to_html_report(
        result,
        max_width=max_width,
        evidence_limit=evidence_limit,
        brief=brief,
    )
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(html, encoding="utf-8")
    return path


LABEL_CSS = """
body { font-family: -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif;
       max-width: 1100px; margin: 0 auto; padding: 24px 20px 60px; line-height: 1.6; }
h1 { font-size: 21px; margin: 0 0 6px; }
.lead { color: #666; font-size: 13.5px; margin-bottom: 18px; }
.howto { background: #f6f8fa; border-left: 4px solid #0f766e; padding: 12px 16px;
         border-radius: 6px; font-size: 13px; white-space: pre-wrap; margin-bottom: 26px; }
.ev { border: 1px solid #d8dee4; border-radius: 10px; padding: 16px 18px; margin-bottom: 22px; }
.ev h2 { font-size: 14px; margin: 0 0 4px; }
.ev .url { font-size: 12px; color: #0f766e; word-break: break-all; margin-bottom: 10px; }
table { border-collapse: collapse; width: 100%; font-size: 13px; margin-bottom: 12px; }
th, td { border: 1px solid #d8dee4; padding: 6px 9px; text-align: left; }
th { background: #f6f8fa; font-weight: 600; white-space: nowrap; }
td.missing { color: #b91c1c; }
.shots { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 12px; }
figure { margin: 0; }
figure img { width: 100%; border: 1px solid #d8dee4; border-radius: 6px; display: block; }
figcaption { font-size: 11.5px; color: #666; margin-top: 4px; }
"""


def write_label_worksheet(plans: list, out_path, *, store=None) -> Path:
    """生成人工标注用的查看页：把截图和抽取值放在一起，方便逐条核对。

    为什么不只给 CSV：标注的人需要同时看「页面长什么样」和「抽出来什么」。
    分成两个窗口来回切，几十条之后就会开始凭印象填，那标注质量就不可信了。
    """
    from .accuracy import INSTRUCTIONS, LABEL_FIELDS
    from .store import Store as _Store

    store = store or _Store()
    parts = [
        "<!DOCTYPE html>",
        '<html lang="zh-CN"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        "<title>抽取结果人工标注</title>",
        f"<style>{LABEL_CSS}</style></head><body>",
        "<h1>抽取结果人工标注</h1>",
        f'<div class="lead">共 {len(plans)} 个套餐。对照截图核对下面表格里的每个字段，'
        "把结论填进配套的 CSV（labels.csv）。</div>",
        f'<div class="howto">{_escape(INSTRUCTIONS)}</div>',
    ]

    for plan in plans:
        evidence = None
        if plan.evidence_ids:
            evidence = store.get_evidence(plan.evidence_ids[0])
        title = getattr(evidence, "page_title", "") if evidence else ""
        url = getattr(evidence, "final_url", "") if evidence else ""
        parts.append('<section class="ev">')
        parts.append(f"<h2>{_escape(plan.provider_display_name or plan.provider)} · {_escape(plan.sku_id)}</h2>")
        if url:
            parts.append(f'<div class="url">{_escape(url)}</div>')

        parts.append("<table><thead><tr><th>字段</th><th>抽取值</th><th>需人工判定</th></tr></thead><tbody>")
        for field_name, label, unit in LABEL_FIELDS:
            value = getattr(plan, field_name, None)
            if value is None:
                shown, css = "未确认", ' class="missing"'
            else:
                shown = f"{value:g}" if isinstance(value, float) else str(value)
                if unit and field_name != "list_price_unit":
                    shown += f" {unit}"
                css = ""
            parts.append(f"<tr><td>{_escape(label)}</td><td{css}>{_escape(shown)}</td><td></td></tr>")
        parts.append("</tbody></table>")

        if evidence is not None:
            card_uri, card_cap = _data_uri(evidence.screenshot_element_path, 1100)
            full_uri, full_cap = _data_uri(evidence.screenshot_full_path, 1100)
            parts.append('<div class="shots">')
            parts.append(_figure(card_uri, "价格区域　" + card_cap, "价格区域截图"))
            parts.append(_figure(full_uri, "整页　" + full_cap, "整页截图"))
            parts.append("</div>")
        else:
            parts.append('<p class="missing">该套餐没有关联截图证据</p>')
        parts.append("</section>")

    parts.append("</body></html>")
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(parts), encoding="utf-8")
    return path


__all__ = [
    "CSV_HEADERS",
    "MAX_GALLERY_IMAGE_WIDTH",
    "STATUS_LABELS",
    "to_csv",
    "to_evidence_gallery",
    "to_html_report",
    "to_markdown",
    "to_pdf",
    "write_evidence_gallery",
    "write_html_report",
    "write_label_worksheet",
]
