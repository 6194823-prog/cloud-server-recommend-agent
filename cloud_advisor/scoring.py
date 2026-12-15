"""推荐引擎：硬过滤 → 加权评分 → 分档推荐。

设计文档 10.1 的分工是硬性的：**模型只解释，不计算价格**。
所以这个模块里没有任何 LLM 调用，全部是确定性算术。理由是造价类结论一旦
经过模型，就无法回答"这个第一名的分数怎么来的"。这里的每个分数都能摊开成
一张表给人看。

评分的写法上有个细节：所有分项先归一到 0~1 再乘权重，
缺失数据给 0.5（中性）而不是 0。给 0 会把"官网没写 SLA"的公司排到最后，
而"没写"和"写得差"是两件事——前者进 unknowns，后者才该扣分。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .config import WEIGHT_LABELS
from .models import Constraints, PlanRecord, Recommendation

NEUTRAL = 0.5

# 地域粗粒度映射。用户的 regions 通常是 "cn" 这种缩写，而官方页面写的是
# 「中国内地地域」「华北2（北京）」或者一串城市名 —— 直接拿 "cn" 去子串匹配，
# 会把所有大陆套餐都判成"不在请求范围"，等于把用户要的东西全过滤掉。
CN_REGION_TOKENS = (
    "中国内地",
    "中国大陆",
    "国内",
    "华北",
    "华东",
    "华南",
    "华中",
    "西南",
    "西北",
    "北京",
    "上海",
    "广州",
    "深圳",
    "成都",
    "南京",
    "杭州",
    "武汉",
    "重庆",
    "天津",
    "苏州",
    "青岛",
    "张家口",
    "河源",
    "cn-",
)
HK_REGION_TOKENS = ("香港", "hongkong", "hong kong", "hk")


def _region_matches(region: str, wanted: set[str]) -> bool:
    """地域是否落在请求范围内。判不出来（region 为空）时放行，
    宁可展示一个地域未知的套餐，也不要静默把它删掉。"""
    text = (region or "").strip()
    if not text:
        return True
    lowered = text.lower()
    if any(token in wanted for token in ("cn", "china", "mainland")):
        if any(token in text for token in CN_REGION_TOKENS):
            return True
    if "hk" in wanted or "hongkong" in wanted:
        if any(token in lowered for token in HK_REGION_TOKENS):
            return True
    return any(token in lowered for token in wanted)


@dataclass
class ScoringOutcome:
    eligible: list[PlanRecord] = field(default_factory=list)
    excluded: list[tuple[PlanRecord, str]] = field(default_factory=list)
    recommendations: list[Recommendation] = field(default_factory=list)
    unknowns: list[dict] = field(default_factory=list)
    weights: dict[str, float] = field(default_factory=dict)


def _normalize(values: list[float]) -> dict[int, float]:
    """min-max 归一。所有值相同时全给 1.0——没有差异就不该制造差异。"""
    if not values:
        return {}
    low, high = min(values), max(values)
    if high - low < 1e-9:
        return {index: 1.0 for index in range(len(values))}
    return {index: (value - low) / (high - low) for index, value in enumerate(values)}


def _hard_filter(plan: PlanRecord, constraints: Constraints) -> str | None:
    """返回剔除原因；None 表示通过。

    只做「明确违反用户硬约束」的剔除。价格未知的套餐不在这里剔除——
    它应该进候选但被标注，而不是被 quietly 丢掉（设计文档 3.4.5 禁止静默省略）。
    """
    if constraints.min_cpu is not None and (plan.cpu or 0) < constraints.min_cpu:
        return f"CPU 低于要求 {constraints.min_cpu:g} 核"
    if constraints.min_memory_gb is not None and (plan.memory_gb or 0) < constraints.min_memory_gb:
        return f"内存低于要求 {constraints.min_memory_gb:g} GB"
    if constraints.min_disk_gb is not None and (plan.system_disk_gb or 0) < constraints.min_disk_gb:
        return f"系统盘低于要求 {constraints.min_disk_gb:g} GB"
    if constraints.require_fixed_bandwidth and plan.bandwidth_type in {"peak", "shared", "traffic"}:
        return "不满足「必须固定带宽」要求（该套餐为峰值/共享/按流量带宽）"
    if constraints.max_monthly_cny is not None:
        if plan.monthly_cost_cny is None:
            return None  # 价格未知不剔除，交给 notice 告知
        if plan.monthly_cost_cny > constraints.max_monthly_cny:
            return (
                f"月均成本 {plan.monthly_cost_cny:.2f} 元高于预算 "
                f"{constraints.max_monthly_cny:.2f} 元"
            )
    if constraints.regions:
        wanted = {region.lower() for region in constraints.regions}
        if not _region_matches(plan.region or "", wanted):
            return f"地域 {plan.region} 不在请求范围"
    return None


def _cost_score(plan: PlanRecord) -> float:
    return 0.0 if plan.monthly_cost_cny is None else plan.monthly_cost_cny


def _perf_raw(plan: PlanRecord) -> float:
    if plan.cpu is None or plan.memory_gb is None:
        return 0.0
    if not plan.monthly_cost_cny:
        # 价格未知：不能因为「除不了」就判它性价比最高，用绝对规格做保底
        return (plan.cpu * plan.memory_gb) / 100.0
    return (plan.cpu * plan.memory_gb) / plan.monthly_cost_cny


def _network_score(plan: PlanRecord) -> float:
    """带宽 + 流量政策。峰值带宽打折：它意味着流量超了会限速或另外计费。"""
    bandwidth = plan.bandwidth_mbps or 0.0
    if plan.bandwidth_type == "peak":
        bandwidth *= 0.75
    elif plan.bandwidth_type == "shared":
        bandwidth *= 0.6
    elif plan.bandwidth_type == "traffic":
        bandwidth *= 0.8
    bonus = 0.0
    policy = plan.traffic_policy or ""
    if "无限" in policy or "不限" in policy:
        bonus = 40.0
    elif plan.monthly_traffic_gb:
        bonus = min(plan.monthly_traffic_gb / 50.0, 40.0)
    return bandwidth + bonus


def _storage_score(plan: PlanRecord) -> float:
    disk = plan.system_disk_gb or 0.0
    if plan.disk_type and "ESSD" in plan.disk_type.upper():
        return disk * 1.2
    if plan.disk_type and "SSD" in plan.disk_type.upper():
        return disk * 1.1
    return disk


def _sla_score(plan: PlanRecord) -> float | None:
    """SLA 我们不猜。公开页没写就返回 None，由呼叫方按中性分处理并进 unknowns。"""
    return None


def _elasticity_score(plan: PlanRecord) -> float | None:
    """升降配限制只从原文里读。读不到同样返回 None，不按产品类型臆测。"""
    return None


def score_plans(
    plans: list[PlanRecord],
    constraints: Constraints,
    weights: dict[str, float],
    *,
    top_n: int = 3,
) -> ScoringOutcome:
    outcome = ScoringOutcome(weights=dict(weights))

    eligible: list[PlanRecord] = []
    for plan in plans:
        reason = _hard_filter(plan, constraints)
        if reason:
            plan.excluded_reason = reason
            outcome.excluded.append((plan, reason))
        else:
            eligible.append(plan)

    if not eligible:
        return outcome

    cost_norm = _normalize([_cost_score(plan) for plan in eligible])
    # 成本越低越好，归一后取反
    cost_norm = {index: 1.0 - value for index, value in cost_norm.items()}
    perf_norm = _normalize([_perf_raw(plan) for plan in eligible])
    net_norm = _normalize([_network_score(plan) for plan in eligible])
    storage_norm = _normalize([_storage_score(plan) for plan in eligible])

    for index, plan in enumerate(eligible):
        breakdown = {
            "cost": round(cost_norm.get(index, NEUTRAL), 4),
            "perf": round(perf_norm.get(index, NEUTRAL), 4),
            "network": round(net_norm.get(index, NEUTRAL), 4),
            "storage": round(storage_norm.get(index, NEUTRAL), 4),
            # SLA / 弹性没有公开数据，给中性分并在 unknowns 里说明，
            # 而不是假装算出来了
            "sla": NEUTRAL,
            "elasticity": NEUTRAL,
        }
        plan.score_breakdown = breakdown
        plan.score = round(
            sum(breakdown[key] * weights.get(key, 0.0) for key in breakdown), 4
        )
        if plan.monthly_cost_cny is None:
            outcome.unknowns.append(
                {
                    "plan_id": plan.plan_id,
                    "field": "monthly_cost_cny",
                    "reason": plan.unknown_reason or "price_not_publicly_verified",
                }
            )

    eligible.sort(key=lambda plan: (plan.score is None, -(plan.score or 0)))

    # ---- 分档 ----
    primary = eligible[0]
    outcome.recommendations.append(
        Recommendation(
            role="primary",
            plan_id=primary.plan_id,
            headline=primary.headline,
            score=primary.score,
            notice_ids=primary.notice_ids,
        )
    )

    priced = [plan for plan in eligible if plan.monthly_cost_cny is not None]
    if priced:
        budget = min(priced, key=lambda plan: plan.monthly_cost_cny or 0)
        if budget.plan_id != primary.plan_id:
            outcome.recommendations.append(
                Recommendation(
                    role="budget",
                    plan_id=budget.plan_id,
                    headline=budget.headline,
                    score=budget.score,
                    notice_ids=budget.notice_ids,
                )
            )

    best_spec = max(
        eligible,
        key=lambda plan: (plan.cpu or 0) * (plan.memory_gb or 0),
    )
    if best_spec.plan_id not in {rec.plan_id for rec in outcome.recommendations}:
        outcome.recommendations.append(
            Recommendation(
                role="performance",
                plan_id=best_spec.plan_id,
                headline=best_spec.headline,
                score=best_spec.score,
                notice_ids=best_spec.notice_ids,
            )
        )

    # 不推荐项：有明确短板的。只说有据可查的短板，不编。
    for plan in eligible:
        if len(outcome.recommendations) >= top_n + 2:
            break
        if plan.plan_id in {rec.plan_id for rec in outcome.recommendations}:
            continue
        problems = _avoid_reasons(plan)
        if problems:
            outcome.recommendations.append(
                Recommendation(
                    role="avoid",
                    plan_id=plan.plan_id,
                    headline=plan.headline,
                    explanation="；".join(problems),
                    score=plan.score,
                    notice_ids=plan.notice_ids,
                )
            )
            break

    outcome.eligible = eligible
    return outcome


def _avoid_reasons(plan: PlanRecord) -> list[str]:
    reasons: list[str] = []
    if plan.monthly_cost_cny is None and plan.login_required:
        reasons.append("价格需登录才能确认，无法给出成本判断")
    if plan.monthly_cost_cny is None and plan.verification_status == "price_on_request":
        reasons.append("官方页面显示询价中，价格未公开")
    if plan.bandwidth_type == "peak":
        reasons.append("峰值为带宽上限，实际可用带宽低于标称值，流量超额另计")
    if plan.monthly_cost_cny is not None and plan.cpu and plan.memory_gb:
        unit_price = plan.monthly_cost_cny / (plan.cpu * plan.memory_gb)
        if unit_price > 15:
            reasons.append("单位算力成本偏高")
    return reasons


def explain_weights(weights: dict[str, float]) -> str:
    parts = [
        f"{WEIGHT_LABELS.get(key, key)} {value * 100:.0f}%"
        for key, value in weights.items()
    ]
    return "、".join(parts)


__all__ = ["ScoringOutcome", "explain_weights", "score_plans"]
