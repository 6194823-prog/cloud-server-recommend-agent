"""同口径归一化：把各家五花八门的计价方式折算到能比的形式。

设计文档 9 章的要求，逐条落实：
- 月价和年价统一为 12 个月成本 → `annual_cost_cny`
- 活动价与列表价分开 → `cost_basis`，绝不混算
- 带宽必须区分固定/峰值/共享 → `bandwidth_type` 原样保留，不折算
- 不能比较的字段填 None，不强行计算

一个刻意的设计：**归一化结果不参与"是否可信"的判断**。
即使 annual_cost 是推算出来的（¥68/年 → 月均 5.67），记录里也保留
原始的 `list_price` + `list_price_unit`。用户看到的永远是官方原价，
折算值只用来排序。把折算值当报价展示，就是"伪造官方价格"。
"""

from __future__ import annotations

from .models import Evidence, PlanRecord, RawPlan

HOURS_PER_YEAR = 8760
MONTHS_PER_YEAR = 12


def _annualize(price: float | None, unit: str) -> float | None:
    if price is None:
        return None
    if unit == "year":
        return price
    if unit == "month":
        return price * MONTHS_PER_YEAR
    if unit == "hour":
        return price * HOURS_PER_YEAR
    return None


def slugify(*parts: str | None) -> str:
    """plan_id 要稳定：同一套餐每次研究都得到同一个 id，否则对比表会不断增殖。"""
    pieces: list[str] = []
    for part in parts:
        if not part:
            continue
        cleaned = (
            str(part)
            .strip()
            .lower()
            .replace(" ", "-")
            .replace("/", "-")
            .replace("_", "-")
        )
        cleaned = "".join(char for char in cleaned if char.isalnum() or char in "-.")
        cleaned = "-".join(chunk for chunk in cleaned.split("-") if chunk)
        if cleaned:
            pieces.append(cleaned[:40])
    return "-".join(pieces) or "plan"


def make_plan_id(
    provider: str,
    family: str,
    sku_label: str,
    cpu: float | None,
    memory_gb: float | None,
    *,
    system_disk_gb: float | None = None,
    bandwidth_mbps: float | None = None,
) -> str:
    """plan_id 必须"同套餐稳定、不同套餐可区分"。

    带上系统盘和带宽不只是为了好看：官方表格里同一分组常常有
    「2核2G 40GB 2Mbps」和「2核2G 40GB 3Mbps」两档，只按 CPU/内存 生成 id
    会把它们合并成一条，价格差异就被误报成"官网价格不一致"。
    """
    return slugify(
        provider,
        family,
        sku_label,
        f"{cpu:g}c" if cpu is not None else None,
        f"{memory_gb:g}g" if memory_gb is not None else None,
        f"{system_disk_gb:g}gb" if system_disk_gb is not None else None,
        f"{bandwidth_mbps:g}m" if bandwidth_mbps is not None else None,
    )


def to_record(
    raw: RawPlan,
    evidence: Evidence,
    *,
    provider_display_name: str,
    purchase_url: str | None,
    product_positioning: str = "business",
    product_name: str | None = None,
) -> PlanRecord:
    """RawPlan + Evidence → PlanRecord。这是唯一有权写 list_price 的地方。"""
    sku_id = raw.sku_label or "未标注"
    plan_id = make_plan_id(
        evidence.provider,
        raw.product_family,
        sku_id,
        raw.cpu,
        raw.memory_gb,
        system_disk_gb=raw.system_disk_gb,
        bandwidth_mbps=raw.bandwidth_mbps,
    )

    # 价格可信度：页面本身要了登录，就不存在"已核验的公开价"
    if evidence.login_wall_detected:
        verification = "login_required"
        login_required = True
        unknown_reason = "final_price_and_inventory_require_login"
    elif evidence.price_on_request_detected:
        verification = "price_on_request"
        login_required = False
        unknown_reason = "official_page_shows_price_on_request"
    elif raw.promo_price is not None and raw.list_price is None:
        verification = "promo_page_verified"
        login_required = False
        unknown_reason = "only_promo_price_visible_eligibility_unknown"
    elif evidence.source_kind == "fixture":
        verification = "unverified"
        login_required = False
        unknown_reason = "offline_fixture_page_not_official"
    else:
        verification = "public_page_verified"
        login_required = False
        unknown_reason = None

    notes: list[str] = list(raw.notes)
    list_annual = _annualize(raw.list_price, raw.list_price_unit)
    promo_annual = _annualize(raw.promo_price, raw.promo_price_unit)

    if list_annual is not None:
        annual = list_annual
        basis = "list"
    elif promo_annual is not None:
        annual = promo_annual
        basis = "promo"
        notes.append("仅有活动价/新人价，已按 promo 计价并标注资格未知")
    else:
        annual = None
        basis = None
        notes.append("价格单位未知，无法折算 12 个月成本，不参与成本评分")

    if raw.list_price_unit == "unknown" and raw.list_price is not None:
        notes.append("列表价单位未识别，请以官方购买页为准")

    return PlanRecord(
        plan_id=plan_id,
        provider=evidence.provider,
        provider_display_name=provider_display_name,
        product_family=raw.product_family,
        product_name=product_name or raw.product_name,
        product_positioning=product_positioning,
        sku_id=sku_id,
        region=raw.region_label,
        region_display_name=raw.region_label,
        cpu=raw.cpu,
        memory_gb=raw.memory_gb,
        system_disk_gb=raw.system_disk_gb,
        disk_type=raw.disk_type,
        bandwidth_mbps=raw.bandwidth_mbps,
        bandwidth_type=raw.bandwidth_type,
        monthly_traffic_gb=raw.monthly_traffic_gb,
        traffic_policy=raw.traffic_policy,
        billing_mode=raw.billing_mode,
        billing_cycle=raw.billing_cycle,
        list_price=raw.list_price,
        list_price_unit=raw.list_price_unit,
        promo_price=raw.promo_price,
        promo_price_unit=raw.promo_price_unit,
        promo_conditions=raw.promo_conditions,
        currency=raw.currency,
        purchase_url=purchase_url,
        official_doc_url=evidence.final_url,
        doc_updated_at=evidence.doc_updated_at,
        fetched_at=evidence.fetched_at,
        availability="public_page_visible" if not login_required else "login_required",
        login_required=login_required,
        verification_status=verification,
        unknown_reason=unknown_reason,
        evidence_ids=[evidence.evidence_id],
        normalization_notes=notes,
        annual_cost_cny=round(annual, 2) if annual is not None else None,
        monthly_cost_cny=round(annual / MONTHS_PER_YEAR, 2) if annual is not None else None,
        cost_basis=basis,
    )


def merge_duplicates(records: list[PlanRecord]) -> list[PlanRecord]:
    """同一套餐出现在多个页面时合并：

    保留一条主记录，把其余页面的 evidence_id 挂上去，并把价格不一致记录下来。
    这正是设计文档 2.2 要求的「保留官网两处价格不一致」——不静默取其一。
    """
    grouped: dict[str, list[PlanRecord]] = {}
    for record in records:
        grouped.setdefault(record.plan_id, []).append(record)

    merged: list[PlanRecord] = []
    for rows in grouped.values():
        primary = rows[0]
        for other in rows[1:]:
            if other.evidence_ids and other.evidence_ids[0] not in primary.evidence_ids:
                primary.evidence_ids.extend(other.evidence_ids)

        # 价格冲突只在**不同页面**之间才算"官网两处标价不一致"。
        # 同一页面上出现多个价格，通常是列表价与折扣价并存，或不同 SKU 行，
        # 那不是"页面之间矛盾"，混为一谈会发出错误的告知。
        priced = [
            (record.list_price, record.list_price_unit, record.official_doc_url)
            for record in rows
            if record.list_price is not None
        ]
        distinct = {(price, unit) for price, unit, _ in priced}
        if len(distinct) > 1:
            urls = {url for _, _, url in priced}
            seen: set[tuple[float, str]] = set()
            shown: list[str] = []
            for price, unit, url in priced:
                key = (price, unit)
                if key in seen:
                    continue
                seen.add(key)
                shown.append(f"{url} 显示 {price:g}{unit_label(unit)}")
                if len(shown) >= 3:
                    break
            if len(urls) > 1:
                note = f"不同页面标价不一致：{'；'.join(shown)}；以官方购买页结算价为准"
                if note not in primary.normalization_notes:
                    primary.normalization_notes.append(note)
                primary.availability = "price_conflict"
            else:
                note = (
                    f"同一页面存在多个标价：{'；'.join(shown)}。"
                    "可能是列表价与活动价并存，需以官方购买页结算价为准"
                )
                if note not in primary.normalization_notes:
                    primary.normalization_notes.append(note)
                primary.availability = "price_conflict"
        merged.append(primary)
    return merged


def unit_label(unit: str) -> str:
    return {"year": "/年", "month": "/月", "hour": "/小时"}.get(unit, "")


__all__ = [
    "merge_duplicates",
    "make_plan_id",
    "slugify",
    "to_record",
    "unit_label",
]
