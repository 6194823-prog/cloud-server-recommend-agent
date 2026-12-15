"""告知引擎：登录门槛与未确认项（设计文档 3.4 全节 + 12.2）。

这个模块存在的唯一理由是：**告知不能由模型生成**。

如果让模型在总结里"顺口提一句有些价格要登录才能看"，那它一定有时会漏，
而漏掉一次就构成"把公开标价冒充最终结算价"。所以这里的每条文案都是常量，
由套餐的确定性字段（login_required / verification_status）触发，代码拼装。

三个约束：
1. 单向生成：notice 来自 PlanRecord 与 GateEvent，PlanRecord 不反过来依赖 notice 文本。
2. 分组不逐条：同一平台的同类问题合成一条 notice，用 affected_plan_ids 列出
   受影响套餐。否则 20 个套餐会刷出 20 条一模一样的提示，用户会直接划过去。
3. 页面层失败也要告知：抓取被登录墙挡住时根本没有套餐记录，
   但用户有权知道"这家平台这次没读到"，所以 GateEvent 同样生成 notice。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .models import Notice, PlanRecord, now_cn

# 设计文档 3.4.3 的标准文案。任何改动都要同步改文档，不要在现场临时措辞。
COPY = {
    "login_required": (
        "该套餐的最终价格、库存和优惠资格需登录 **{provider}官方购买页** 确认。"
        "当前展示的是官网公开价/活动价，不代表你的账号最终结算价。"
    ),
    "login_required_card": (
        "**需登录核验**：公开页已核验规格与标价；最终结算价以官方购买页为准。"
    ),
    "price_on_request": (
        "**价格未确认**：{provider}官方页面当前显示“询价中”或要求登录，"
        "不能据此推断最终价格。如需采购请通过官方商务渠道询价。"
    ),
    "promo_eligibility_unknown": (
        "{provider}当前只公开了活动价/新人价，无法确认你的账号是否具备资格"
        "（常见条件：新用户首购、限购件数、活动时间窗）。常规价请以官方购买页为准。"
    ),
    "price_conflict": (
        "{provider}官网不同页面标价不一致，已把两处证据都保留：{detail}。"
        "两处都不是错误数据，实际以官方购买页结算价为准。"
    ),
    "page_partial": (
        "本次未能完整读取{provider}的官方页面（{detail}）。该平台的部分套餐可能缺失，"
        "结论中不包含未能核验的部分。"
    ),
    "stale": (
        "{provider}的证据抓取于 {detail}，已超过有效期（{ttl} 小时）。"
        "云厂商调价频繁，重新研究前请先在官方页面复核。"
    ),
    "fixture_data": (
        "本次结果基于离线样本页，不是实时官方页面，仅用于验证流程与告知机制，"
        "不能作为采购依据。"
    ),
    "authorized_session": (
        "已使用你授权的登录会话核验{provider}官方页面。系统未保存明文密码；"
        "下单和支付仍需你本人确认。"
    ),
}

UNVERIFIED_FIELDS_LOGIN = ("final_price", "inventory", "promo_eligibility")
UNVERIFIED_FIELDS_PROMO = ("promo_eligibility",)


@dataclass(frozen=True)
class GateEvent:
    """页面级闸门事件。

    和 PlanRecord 分开是因为它要覆盖「读不到套餐」的情况：
    被登录墙拦下的页面抽不出任何 RawPlan，但这件事必须让用户知道。
    """

    provider: str
    provider_display_name: str
    url: str
    kind: str  # login_wall / price_on_request / fetch_failed / partial
    detail: str = ""
    official_action_url: str | None = None


@dataclass
class NoticeBundle:
    notices: list[Notice] = field(default_factory=list)
    unknowns: list[dict] = field(default_factory=list)

    def by_id(self) -> dict[str, Notice]:
        return {notice.notice_id: notice for notice in self.notices}

    @property
    def must_display(self) -> list[Notice]:
        return [notice for notice in self.notices if notice.must_display]


def _notice_id(kind: str, provider: str) -> str:
    """按平台+类型固定 id：重复研究同一平台时 id 不变，前端不会重复弹提示。"""
    return f"notice_{kind}_{provider}"


def _plan_unverified_fields(plan: PlanRecord) -> list[str]:
    if plan.login_required:
        return list(UNVERIFIED_FIELDS_LOGIN)
    if plan.verification_status == "price_on_request":
        return ["final_price"]
    if plan.verification_status == "promo_page_verified":
        return list(UNVERIFIED_FIELDS_PROMO)
    return []


def build_notices(
    plans: list[PlanRecord],
    *,
    gate_events: list[GateEvent] | None = None,
    purchase_entry: dict[str, str] | None = None,
    evidence_ttl_hours: int = 168,
    source_kind: str = "live",
    used_authorized_session: bool = False,
) -> NoticeBundle:
    """从套餐记录与页面事件生成告知，并把 notice_id 回填到套餐上。

    回填是必须的：设计文档 3.4.4 要求套餐卡片显示"需登录核验"徽标，
    前端就是靠 plan.notice_ids 索引到那条 must_display 的 notice。
    """
    gate_events = gate_events or []
    purchase_entry = purchase_entry or {}
    bundle = NoticeBundle()
    generated_at = now_cn()

    def add(
        kind: str,
        *,
        provider: str,
        message: str,
        affected: list[str],
        unverified: list[str],
        action_url: str | None,
        severity: str = "important",
    ) -> Notice:
        notice = Notice(
            notice_id=_notice_id(kind, provider),
            type=kind,
            severity=severity,  # type: ignore[arg-type]
            must_display=True,
            message=message,
            affected_plan_ids=affected,
            unverified_fields=unverified,
            official_action_url=action_url,
            generated_at=generated_at,
        )
        bundle.notices.append(notice)
        return notice

    # ---- 1. 需登录核验 ----
    login_plans = [plan for plan in plans if plan.login_required]
    login_by_provider: dict[str, list[PlanRecord]] = {}
    for plan in login_plans:
        login_by_provider.setdefault(plan.provider, []).append(plan)
    # 页面被登录墙挡下但没有抽出套餐的情况，也要按平台开一条
    for event in gate_events:
        if event.kind == "login_wall":
            login_by_provider.setdefault(event.provider, [])

    for provider, group in login_by_provider.items():
        display = (
            group[0].provider_display_name
            if group
            else _display_name(provider, gate_events)
        )
        if used_authorized_session:
            message = COPY["authorized_session"].format(provider=display)
        else:
            message = COPY["login_required"].format(provider=display)
        notice = add(
            "login_required",
            provider=provider,
            message=message,
            affected=[plan.plan_id for plan in group],
            unverified=list(UNVERIFIED_FIELDS_LOGIN),
            action_url=_action_url(
                group,
                purchase_entry.get(provider)
                or _event_url(provider, gate_events, "login_wall"),
            ),
        )
        for plan in group:
            _attach(plan, notice.notice_id)
        bundle.unknowns.extend(
            {
                "plan_id": plan.plan_id,
                "field": "final_price",
                "reason": "final_price_and_inventory_require_login",
                "official_action_url": notice.official_action_url,
            }
            for plan in group
        )

    # ---- 2. 询价中 ----
    on_request = [plan for plan in plans if plan.verification_status == "price_on_request"]
    for provider, group in _group_by_provider(on_request).items():
        display = group[0].provider_display_name
        notice = add(
            "price_on_request",
            provider=provider,
            message=COPY["price_on_request"].format(provider=display),
            affected=[plan.plan_id for plan in group],
            unverified=["final_price"],
            action_url=_action_url(
                group,
                purchase_entry.get(provider)
                or _event_url(provider, gate_events, "price_on_request"),
            ),
        )
        for plan in group:
            _attach(plan, notice.notice_id)
            bundle.unknowns.append(
                {
                    "plan_id": plan.plan_id,
                    "field": "final_price",
                    "reason": "official_page_shows_price_on_request",
                }
            )
    # 页面级「询价中」但没有套餐的（例如整页只有询价按钮）
    for event in gate_events:
        if event.kind == "price_on_request" and event.provider not in {
            plan.provider for plan in on_request
        }:
            add(
                "price_on_request",
                provider=event.provider,
                message=COPY["price_on_request"].format(
                    provider=event.provider_display_name
                ),
                affected=[],
                unverified=["final_price"],
                action_url=event.official_action_url or purchase_entry.get(event.provider),
            )

    # ---- 3. 只有活动价，资格未知 ----
    promo_only = [
        plan for plan in plans if plan.verification_status == "promo_page_verified"
    ]
    for provider, group in _group_by_provider(promo_only).items():
        notice = add(
            "promo_eligibility_unknown",
            provider=provider,
            message=COPY["promo_eligibility_unknown"].format(
                provider=group[0].provider_display_name
            ),
            affected=[plan.plan_id for plan in group],
            unverified=list(UNVERIFIED_FIELDS_PROMO),
            action_url=_action_url(group, purchase_entry.get(provider)),
        )
        for plan in group:
            _attach(plan, notice.notice_id)

    # ---- 4. 官网两处价格不一致 ----
    conflicts = [plan for plan in plans if plan.availability == "price_conflict"]
    for provider, group in _group_by_provider(conflicts).items():
        notes = [
            note
            for plan in group
            for note in plan.normalization_notes
            if "价格不一致" in note
        ]
        detail = "；".join(notes[:2]) or "见证据面板"
        if len(notes) > 2:
            detail += f"（另有 {len(notes) - 2} 处差异，详见证据面板）"
        notice = add(
            "price_conflict",
            provider=provider,
            message=COPY["price_conflict"].format(
                provider=group[0].provider_display_name, detail=detail or "见证据面板"
            ),
            affected=[plan.plan_id for plan in group],
            unverified=["final_price"],
            action_url=_action_url(group, purchase_entry.get(provider)),
            severity="info",
        )
        for plan in group:
            _attach(plan, notice.notice_id)

    # ---- 5. 页面读取失败 / 需登录才能继续（平台级）----
    for event in gate_events:
        if event.kind not in {"fetch_failed", "partial"}:
            continue
        notice = add(
            "page_partial",
            provider=event.provider,
            message=COPY["page_partial"].format(
                provider=event.provider_display_name, detail=event.detail or "访问异常"
            ),
            affected=[],
            unverified=["final_price", "spec"],
            action_url=event.official_action_url or purchase_entry.get(event.provider),
        )
        bundle.unknowns.append(
            {
                "provider": event.provider,
                "field": "page_content",
                "reason": event.detail or "fetch_failed",
                "official_action_url": notice.official_action_url,
            }
        )

    # ---- 6. 离线样本 ----
    if source_kind == "fixture":
        add(
            "fixture_data",
            provider="all",
            message=COPY["fixture_data"],
            affected=[plan.plan_id for plan in plans],
            unverified=["all"],
            action_url=None,
            severity="important",
        )

    _dedupe(bundle)
    return bundle


def _action_url(group: list[PlanRecord], fallback: str | None) -> str | None:
    """告知里的官方核验入口，优先用套餐自己记录的购买页。

    为什么不能只用厂商级入口：轻量应用服务器和云主机的购买页是不同 URL。
    告知让用户"去官方购买页确认"，结果点进去是另一个产品线，
    这条告知就等于没发——用户会按错误产品的价格做决策。
    """
    for plan in group:
        if plan.purchase_url:
            return plan.purchase_url
    return fallback


def _group_by_provider(plans: list[PlanRecord]) -> dict[str, list[PlanRecord]]:
    grouped: dict[str, list[PlanRecord]] = {}
    for plan in plans:
        grouped.setdefault(plan.provider, []).append(plan)
    return grouped


def _display_name(provider: str, events: list[GateEvent]) -> str:
    for event in events:
        if event.provider == provider:
            return event.provider_display_name
    return provider


def _event_url(provider: str, events: list[GateEvent], kind: str) -> str | None:
    for event in events:
        if event.provider == provider and event.kind == kind:
            return event.official_action_url or event.url
    return None


def _attach(plan: PlanRecord, notice_id: str) -> None:
    if notice_id not in plan.notice_ids:
        plan.notice_ids.append(notice_id)


def _dedupe(bundle: NoticeBundle) -> None:
    seen: dict[str, Notice] = {}
    for notice in bundle.notices:
        existing = seen.get(notice.notice_id)
        if existing is None:
            seen[notice.notice_id] = notice
            continue
        # 同 id 合并受影响套餐，不产生第二条
        for plan_id in notice.affected_plan_ids:
            if plan_id not in existing.affected_plan_ids:
                existing.affected_plan_ids.append(plan_id)
    bundle.notices = list(seen.values())


def render_notice_block(
    notices: list[Notice],
    plan_ids: list[str] | None = None,
    *,
    heading: str = "## 登录与未确认告知",
) -> str:
    """把告知渲染成 Markdown 段落。导出报告与聊天回复共用同一份渲染，
    保证「导出必须保留告知」不是靠两处各写一遍来满足的。

    标题由调用方传入：聊天里不需要"第 4 节"这种编号，导出报告需要。
    把编号写死在这里，会让聊天回复冒出一个莫名其妙的序号。
    """
    selected = [
        notice
        for notice in notices
        if notice.must_display
        and (
            plan_ids is None
            or not notice.affected_plan_ids
            or set(notice.affected_plan_ids) & set(plan_ids)
        )
    ]
    if not selected:
        return ""
    lines = [heading, ""]
    for notice in selected:
        lines.append(f"- {notice.message}")
        if notice.official_action_url:
            lines.append(f"  - 官方核验入口：{notice.official_action_url}")
        if notice.unverified_fields:
            lines.append(f"  - 未核验字段：{', '.join(notice.unverified_fields)}")
    return "\n".join(lines)


__all__ = [
    "COPY",
    "GateEvent",
    "NoticeBundle",
    "UNVERIFIED_FIELDS_LOGIN",
    "UNVERIFIED_FIELDS_PROMO",
    "build_notices",
    "render_notice_block",
]
