"""数据模型：全部对齐设计文档第 5、8、11.3 章。

这里的字段命名刻意和文档一致（`login_required`、`verification_status`、
`must_display`），因为交付物要能直接对上验收清单，改名会让核对变成猜谜。

模型层面强制的一件事：**价格字段可以为 None，但不能是"猜的"**。
`Unknown` 不是失败状态，`None + unknown_reason` 才是正确表达「官方没公开」的方式。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

VerificationStatus = Literal[
    "public_page_verified",  # 公开页已核验
    "promo_page_verified",  # 活动页已核验，但资格可能受账号限制
    "login_required",  # 需登录官方页面确认
    "price_on_request",  # 官方显示询价中
    "unavailable",  # 当前不可售 / 无库存
    "stale",  # 数据超过有效期
    "unverified",  # 未完成核验
]

BandwidthType = Literal["fixed", "peak", "shared", "traffic", "unknown"]
BillingMode = Literal["prepaid", "postpaid", "unknown"]
BillingCycle = Literal["month", "year", "hour", "unknown"]
CostBasis = Literal["list", "promo"]
SourceKind = Literal["live", "fixture"]
FetcherKind = Literal["playwright", "http", "fixture"]

NoticeType = Literal[
    "login_required",
    "price_on_request",
    "promo_eligibility_unknown",
    "price_conflict",
    "page_partial",
    "stale",
    "fixture_data",
]


def now_cn() -> datetime:
    """带时区的当前时间。全链路只用带时区的时间，避免报告里出现"昨天"的疑义。"""
    return datetime.now(timezone.utc).astimezone()


class Constraints(BaseModel):
    max_monthly_cny: float | None = None
    min_memory_gb: float | None = None
    min_cpu: float | None = None
    min_disk_gb: float | None = None
    require_fixed_bandwidth: bool = False
    allow_promo_price: bool = True
    regions: list[str] = Field(default_factory=list)

    @field_validator("max_monthly_cny", "min_memory_gb", "min_cpu", "min_disk_gb")
    @classmethod
    def _positive(cls, value: float | None) -> float | None:
        if value is None:
            return None
        return value if value > 0 else None


class EvidenceOptions(BaseModel):
    include_screenshots: bool = True
    include_official_docs: bool = True


class ResearchQuery(BaseModel):
    """用户提问 + 解析出的硬约束。`raw_query` 原样保留，报告里要能回显用户原话。"""

    raw_query: str
    intent: str = ""
    workload: str | None = None
    providers: list[str] = Field(default_factory=list)
    regions: list[str] = Field(default_factory=lambda: ["cn"])
    constraints: Constraints = Field(default_factory=Constraints)
    evidence: EvidenceOptions = Field(default_factory=EvidenceOptions)
    parsed_by: Literal["llm", "rule", "manual"] = "rule"
    open_questions: list[str] = Field(default_factory=list)


class Evidence(BaseModel):
    """一条官方证据。quote 必须能在 page_text 里原样找到，这条约束由 verify 模块保证。"""

    evidence_id: str
    provider: str
    provider_display_name: str
    product_family: str
    requested_url: str
    final_url: str
    official_domain: str
    page_title: str = ""
    fetched_at: datetime = Field(default_factory=now_cn)
    doc_updated_at: str | None = None
    quote: str = ""
    page_text_sha256: str = ""
    page_text_chars: int = 0
    screenshot_full_path: str | None = None
    screenshot_element_path: str | None = None
    html_snapshot_path: str | None = None
    viewport: str = ""
    locale: str = "zh-CN"
    fetcher: FetcherKind = "http"
    source_kind: SourceKind = "live"
    login_wall_detected: bool = False
    price_on_request_detected: bool = False
    verification_status: VerificationStatus = "unverified"
    # 原文不落进 JSON 报告时也要能复现校验，所以单独存，序列化时剔除
    page_text: str = Field(default="", exclude=True)


class RawPlan(BaseModel):
    """抽取阶段的原始套餐：字段值 + 它来自哪一行原文。

    `row_quote` 是这套设计的支点——它不是"摘要"，而是页面上的一整行。
    校验方式是最朴素的一种：这行字能不能在页面正文里原样找到。
    """

    product_family: str
    product_name: str
    sku_label: str
    region_label: str | None = None
    cpu: float | None = None
    memory_gb: float | None = None
    system_disk_gb: float | None = None
    disk_type: str | None = None
    bandwidth_mbps: float | None = None
    bandwidth_type: BandwidthType = "unknown"
    monthly_traffic_gb: float | None = None
    traffic_policy: str | None = None
    billing_mode: BillingMode = "unknown"
    billing_cycle: BillingCycle = "unknown"
    list_price: float | None = None
    list_price_unit: BillingCycle = "unknown"
    promo_price: float | None = None
    promo_price_unit: BillingCycle = "unknown"
    promo_conditions: str | None = None
    currency: str = "CNY"
    row_quote: str
    doc_url: str | None = None
    notes: list[str] = Field(default_factory=list)


class GroundingResult(BaseModel):
    """抽取后的原文校验结果。被丢掉的部分要留痕，不能静默消失。"""

    plans: list[RawPlan] = Field(default_factory=list)
    rejected: list[dict[str, str]] = Field(default_factory=list)
    dropped_fields: list[dict[str, str]] = Field(default_factory=list)


class PlanRecord(BaseModel):
    """标准化后的套餐记录。这就是落库、对比表、导出报告共用的那一份。"""

    plan_id: str
    provider: str
    provider_display_name: str
    product_family: str
    product_name: str
    # 产品定位：individual（个人/低负载建站）/ business（企业常规）/ enterprise（企业生产高可用）。
    # 这是"工程判断"而非官方事实，用于企业场景下对轻量产品给出提示，不参与价格计算。
    product_positioning: str = "business"
    sku_id: str
    region: str | None = None
    region_display_name: str | None = None
    cpu: float | None = None
    memory_gb: float | None = None
    system_disk_gb: float | None = None
    disk_type: str | None = None
    bandwidth_mbps: float | None = None
    bandwidth_type: BandwidthType = "unknown"
    monthly_traffic_gb: float | None = None
    traffic_policy: str | None = None
    billing_mode: BillingMode = "unknown"
    billing_cycle: BillingCycle = "unknown"
    list_price: float | None = None
    list_price_unit: BillingCycle = "unknown"
    promo_price: float | None = None
    promo_price_unit: BillingCycle = "unknown"
    promo_conditions: str | None = None
    currency: str = "CNY"
    purchase_url: str | None = None
    official_doc_url: str = ""
    doc_updated_at: str | None = None
    fetched_at: datetime = Field(default_factory=now_cn)
    availability: str = "unknown"
    login_required: bool = False
    verification_status: VerificationStatus = "unverified"
    unknown_reason: str | None = None
    notice_ids: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    normalization_notes: list[str] = Field(default_factory=list)

    # ---- 同口径归一化结果（由 normalize 模块写入，模型不得触碰）----
    annual_cost_cny: float | None = None
    monthly_cost_cny: float | None = None
    cost_basis: CostBasis | None = None

    # ---- 评分结果 ----
    score: float | None = None
    score_breakdown: dict[str, float] = Field(default_factory=dict)
    excluded_reason: str | None = None

    # ---- 模型解释（不含任何数字，见 synthesize 模块）----
    explanation: str = ""

    @property
    def headline(self) -> str:
        parts = [
            self.provider_display_name,
            self.product_name,
            self.sku_id,
        ]
        if self.cpu is not None and self.memory_gb is not None:
            parts.append(f"{self.cpu:g}核{self.memory_gb:g}G")
        return " · ".join(part for part in parts if part)


class Notice(BaseModel):
    """必须展示给用户的告知。`must_display=True` 的项由前端与导出报告共同强制渲染。"""

    notice_id: str
    type: NoticeType
    severity: Literal["important", "info"] = "important"
    must_display: bool = True
    message: str
    affected_plan_ids: list[str] = Field(default_factory=list)
    unverified_fields: list[str] = Field(default_factory=list)
    official_action_url: str | None = None
    generated_at: datetime = Field(default_factory=now_cn)


class Recommendation(BaseModel):
    role: Literal["primary", "budget", "performance", "avoid"]
    plan_id: str
    headline: str
    explanation: str = ""
    score: float | None = None
    notice_ids: list[str] = Field(default_factory=list)


class ResearchResult(BaseModel):
    """对外最终响应，字段对齐设计文档 11.3。"""

    request_id: str
    generated_at: datetime = Field(default_factory=now_cn)
    query: ResearchQuery
    summary: str = ""
    recommendations: list[Recommendation] = Field(default_factory=list)
    comparison: list[PlanRecord] = Field(default_factory=list)
    excluded: list[dict[str, Any]] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)
    notices: list[Notice] = Field(default_factory=list)
    unknowns: list[dict[str, Any]] = Field(default_factory=list)
    next_questions: list[str] = Field(default_factory=list)
    # 主动诊断出的痛点提醒：用户没说透但很影响结论的点（备份、带宽、续费价等）
    pain_points: list[str] = Field(default_factory=list)
    weights_used: dict[str, float] = Field(default_factory=dict)
    provider_health: dict[str, Any] = Field(default_factory=dict)
    trace: dict[str, Any] = Field(default_factory=dict)
    markdown: str = Field(default="", exclude=True)
    verified: bool = True
    unverified_claims: list[str] = Field(default_factory=list)


__all__ = [
    "BandwidthType",
    "BillingCycle",
    "BillingMode",
    "Constraints",
    "CostBasis",
    "Evidence",
    "EvidenceOptions",
    "FetcherKind",
    "GroundingResult",
    "Notice",
    "NoticeType",
    "PlanRecord",
    "RawPlan",
    "Recommendation",
    "ResearchQuery",
    "ResearchResult",
    "SourceKind",
    "VerificationStatus",
    "now_cn",
]
