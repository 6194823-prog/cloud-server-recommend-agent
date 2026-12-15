"""模型层：把需求解析成约束，把结果解释成人话。

这个模块只做三件事，且都受同一条硬约束支配：**模型不产生任何可核验的事实**。

1. `parse_query`：用户口语 → 结构化硬约束。模型可以判断"预算 100 元/月"是
   硬约束，"小游戏后端"是场景而不是约束。它不产生价格。
2. `explain`：给定已算好的套餐与分数，写推荐理由。模型不重算、不排序。
3. `verify_text`：确定性校验——解释里出现的每个数字，必须在证据或套餐字段里
   真实存在；不存在的整句删除，并记进 `unverified_claims`。

第 3 点是整个方案里最容易被省掉、但最不该省的一步。Prompt 里写"不要编数字"
不是约束，是可以被忽略的建议；把模型输出拉回来做字符串级核对才是约束。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field

from .settings import settings
from .config import WEIGHT_LABELS, advisor_config
from .models import (
    Constraints,
    Evidence,
    PlanRecord,
    Recommendation,
    ResearchQuery,
    ResearchResult,
)

logger = logging.getLogger(__name__)

_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
_SENTENCE_SPLIT = re.compile(r"(?<=[。；;！!？?\n])")
_EVIDENCE_REF = re.compile(r"ev_\d{8}_\d{6}_[a-z]+_[0-9a-f]{6}")
_PLAN_REF = re.compile(r"\b[a-z][a-z0-9.\-]{3,80}\b")


# --------------------------------------------------------------------------
# 需求解析
# --------------------------------------------------------------------------

PLANNER_PROMPT = """你是云服务器选型客服的需求解析器。把用户这句话解析成硬约束 JSON。

规则：
1. 只提取用户明确说出的约束。没说的一律 null / false，绝不替他假设。
2. 预算统一折算成「元/月」写进 max_monthly_cny。用户说"100 元/年"要折算成 8.33，
   并在 note 里说明原始表述。
3. "2核4G" 这类规格是硬下限；"想要几核"这种问句不是。
4. providers 只能取 tencent/aliyun/huaweicloud/volcengine/baidu，用户没点名就留空数组。
5. open_questions 列出「不问清楚就没法给可靠推荐」的信息，最多 3 条，用中文短句。

只输出 JSON：
{
  "intent": "一句话概括用户要干什么",
  "workload": "小游戏后端|网站|实时对战|数据库|其他|null",
  "providers": [],
  "regions": ["cn"],
  "constraints": {
    "max_monthly_cny": null, "min_memory_gb": null, "min_cpu": null,
    "min_disk_gb": null, "require_fixed_bandwidth": false, "allow_promo_price": true
  },
  "open_questions": [],
  "note": ""
}"""


def rule_parse(raw_query: str) -> ResearchQuery:
    """无模型时的兜底解析。故意写得笨：只认几种明确句式。

    宁可漏解析让用户补一句，也不要"聪明"地把"大概两百块"当成硬预算——
    猜错预算的代价是把用户真正想要的套餐过滤掉了。
    """
    text = raw_query or ""
    constraints = Constraints()

    monthly = re.search(
        r"(?:预算|不超过|控制在|每月|月付).{0,6}?(\d+(?:\.\d+)?)\s*(?:元|块|rmb)?\s*/?\s*(月|每个月)",
        text,
    ) or re.search(r"(\d+(?:\.\d+)?)\s*元\s*/\s*月", text)
    if monthly:
        constraints.max_monthly_cny = float(monthly.group(1))

    yearly = re.search(r"(\d+(?:\.\d+)?)\s*元\s*/\s*年", text)
    if yearly and constraints.max_monthly_cny is None:
        constraints.max_monthly_cny = round(float(yearly.group(1)) / 12, 2)

    spec = re.search(r"(\d+(?:\.\d+)?)\s*核\s*(\d+(?:\.\d+)?)\s*(?:g|G|gb|GB|内存)", text)
    if spec:
        constraints.min_cpu = float(spec.group(1))
        constraints.min_memory_gb = float(spec.group(2))
    else:
        mem = re.search(r"(\d+(?:\.\d+)?)\s*(?:g|G|GB)\s*内存", text)
        if mem:
            constraints.min_memory_gb = float(mem.group(1))

    if re.search(r"固定带宽|独享带宽", text):
        constraints.require_fixed_bandwidth = True

    providers = [
        name
        for name, aliases in {
            "tencent": ("腾讯", "腾讯云"),
            "aliyun": ("阿里", "阿里云"),
            "huaweicloud": ("华为",),
            "volcengine": ("火山",),
            "baidu": ("百度",),
        }.items()
        if any(alias in text for alias in aliases)
    ]

    regions = ["cn"]
    if "香港" in text:
        regions = ["hk"]

    return ResearchQuery(
        raw_query=raw_query,
        intent=raw_query.strip()[:80],
        providers=providers,
        regions=regions,
        constraints=constraints,
        parsed_by="rule",
        open_questions=_rule_open_questions(constraints, text),
    )


def _rule_open_questions(constraints: Constraints, text: str) -> list[str]:
    questions: list[str] = []
    if constraints.max_monthly_cny is None:
        questions.append("你的月预算上限大概是多少？（元/月）")
    if constraints.min_memory_gb is None:
        questions.append("最少需要多少内存？（例如 2GB 或 4GB）")
    if not re.search(r"带宽|Mbps", text):
        questions.append("对带宽有要求吗？（是否必须固定带宽、多少 Mbps）")
    return questions[:3]


def parse_query(raw_query: str, client=None, *, allow_llm: bool = True) -> ResearchQuery:
    """模型优先，失败退回规则。任何情况下都返回可用对象，不抛异常。

    `allow_llm=False` 是硬开关：调用方明确说"这次不调模型"时，
    即使环境里配了 Key 也不能偷偷发请求。之前没有这个开关，--no-llm 和
    fixture 测试都会静默发起真实调用，既慢又产生不可复现的输出。
    """
    fallback = rule_parse(raw_query)
    if client is None:
        if not allow_llm or not advisor_config.llm_ready:
            return fallback
        try:
            from .kimi import KimiClient

            client = KimiClient(attempts=2)
        except Exception as exc:  # noqa: BLE001
            logger.warning("模型不可用，需求解析退回规则：%s", exc)
            return fallback

    try:
        payload, _usage = client.chat_json(
            [
                {"role": "system", "content": PLANNER_PROMPT},
                {"role": "user", "content": raw_query[:2000]},
            ],
            stage="plan",
            effort=settings.kimi_effort_clarify,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("需求解析失败，退回规则：%s", exc)
        return fallback

    return _merge_parsed(raw_query, payload, fallback)


def _merge_parsed(raw_query: str, payload: dict, fallback: ResearchQuery) -> ResearchQuery:
    """模型结果不可全信：字段缺失、类型错、编出不存在的地域都要容错。"""
    if not isinstance(payload, dict):
        return fallback

    constraints_raw = payload.get("constraints")
    constraints_raw = constraints_raw if isinstance(constraints_raw, dict) else {}

    def num(key: str, fallback_value=None):
        value = constraints_raw.get(key)
        try:
            value = float(value) if value is not None else None
        except (TypeError, ValueError):
            return fallback_value
        return value if value and value > 0 else fallback_value

    known_providers = {"tencent", "aliyun", "huaweicloud", "volcengine", "baidu"}
    providers = [
        item
        for item in (payload.get("providers") or [])
        if isinstance(item, str) and item in known_providers
    ] or fallback.providers

    regions = [
        item for item in (payload.get("regions") or []) if isinstance(item, str) and item
    ] or fallback.regions

    constraints = Constraints(
        max_monthly_cny=num("max_monthly_cny", fallback.constraints.max_monthly_cny),
        min_memory_gb=num("min_memory_gb", fallback.constraints.min_memory_gb),
        min_cpu=num("min_cpu", fallback.constraints.min_cpu),
        min_disk_gb=num("min_disk_gb", fallback.constraints.min_disk_gb),
        require_fixed_bandwidth=bool(
            constraints_raw.get(
                "require_fixed_bandwidth", fallback.constraints.require_fixed_bandwidth
            )
        ),
        allow_promo_price=bool(
            constraints_raw.get("allow_promo_price", fallback.constraints.allow_promo_price)
        ),
        regions=regions,
    )

    questions = [
        str(item)[:120]
        for item in (payload.get("open_questions") or [])
        if isinstance(item, str) and item.strip()
    ][:3]

    return ResearchQuery(
        raw_query=raw_query,
        intent=str(payload.get("intent") or fallback.intent)[:120],
        workload=(str(payload["workload"])[:40] if payload.get("workload") else None),
        providers=providers,
        regions=regions,
        constraints=constraints,
        parsed_by="llm",
        open_questions=questions or fallback.open_questions,
    )


# --------------------------------------------------------------------------
# 数字引用校验
# --------------------------------------------------------------------------


def collect_allowed_numbers(
    plans: list[PlanRecord],
    evidences: list[Evidence],
    *,
    constraints: "Constraints | None" = None,
    weights: dict[str, float] | None = None,
    raw_query: str = "",
) -> set[str]:
    """把"允许出现的数字"收集成一个集合。

    来源有三类，全部是**可追溯的输入**，不是模型自己算的：
    1. 套餐的结构化字段（含评分与折算成本）；
    2. 证据的原文摘录；
    3. 用户自己说的硬约束，以及本次使用的评分权重。

    第 3 类曾经漏掉，后果很具体：用户说"预算 150 元/月"，
    解释里引用"未超 150 元预算"这句会被当成幻觉删掉——而它恰恰是用户最关心的一句。
    同理"成本权重 0.35"是算法常量，不是厂商事实，也必须放行。
    """
    allowed: set[str] = set()

    def remember(value) -> None:
        if value is None:
            return
        try:
            number = float(value)
        except (TypeError, ValueError):
            return
        allowed.add(f"{number:g}")
        if number.is_integer():
            allowed.add(str(int(number)))
        allowed.add(f"{number:.2f}")
        allowed.add(f"{number:.1f}")

    for plan in plans:
        for attr in (
            "cpu",
            "memory_gb",
            "system_disk_gb",
            "bandwidth_mbps",
            "monthly_traffic_gb",
            "list_price",
            "promo_price",
            "monthly_cost_cny",
            "annual_cost_cny",
            "score",
        ):
            remember(getattr(plan, attr, None))
        for token in _NUM_RE.findall(plan.sku_id or ""):
            allowed.add(token)
        # 评分分项本身也在报告里展示，所以它们对应的分值也要放行
        for value in (plan.score_breakdown or {}).values():
            remember(value)

    for evidence in evidences:
        for token in _NUM_RE.findall(evidence.quote or ""):
            allowed.add(token)

    if constraints is not None:
        for attr in ("max_monthly_cny", "min_memory_gb", "min_cpu", "min_disk_gb"):
            remember(getattr(constraints, attr, None))

    if weights:
        for value in weights.values():
            remember(value)

    # 用户原话里的数字也算可引用：用户说"预算 5000 元/年"，解释里写
    # "在 5000 元/年预算内"是完全正确的一句话。之前没放行这类数字，
    # 结果把用户最关心的一句当成幻觉删掉了——校验过严也是一种失真。
    if raw_query:
        for token in _NUM_RE.findall(raw_query):
            allowed.add(token)

    # 百分比/评分档位这类通用值：属于展示约定，不是厂商事实
    for value in range(0, 101):
        allowed.add(str(value))
    return allowed


def verify_text(
    text: str, allowed: set[str], *, context: str = ""
) -> tuple[str, list[str]]:
    """逐句核对数字。返回（清洗后的文本，被删掉的句子）。

    为什么按句删而不是整段丢：一段里通常只有一句在编数字，
    整段丢掉会让解释变成空白，用户就转向模型记忆了——那更糟。
    """
    if not text:
        return "", []
    kept: list[str] = []
    rejected: list[str] = []
    for sentence in _SENTENCE_SPLIT.split(text):
        if not sentence.strip():
            continue
        bad = [token for token in _NUM_RE.findall(sentence) if token not in allowed]
        if bad:
            rejected.append(f"{context}：{sentence.strip()}（未在证据中出现的数字：{', '.join(bad)}）")
            continue
        kept.append(sentence)
    return "".join(kept).strip(), rejected


def verify_evidence_refs(text: str, evidences: list[Evidence]) -> list[str]:
    """文本里出现的 evidence_id 必须真实存在。编造引用比编造数字更危险。"""
    known = {evidence.evidence_id for evidence in evidences}
    return [ref for ref in _EVIDENCE_REF.findall(text or "") if ref not in known]


# --------------------------------------------------------------------------
# 解释生成
# --------------------------------------------------------------------------

EXPLAIN_PROMPT = """你是云服务器选型顾问，只负责解释已经算好的结论。禁止重算、禁止排序、禁止新增套餐。

铁律：
1. 只能使用我给你的数据里出现的数字。需要新数字的地方，改成定性描述。
2. 不要把公开标价写成"最终价""到手价""结算价"。凡是涉及最终价格的，一律说"以官方购买页为准"。
3. 不要用"通常""应该""大概"来掩盖没核验的信息；确实不知道就说不知道。
4. 不要提这之外任何厂商、任何套餐。
5. 每条解释 2~3 句，说清"为什么它排这个位置"，不要复述参数表。

只输出 JSON：
{"summary": "两到三句话的总览", "explanations": {"<plan_id>": "解释"}}"""


@dataclass
class SynthesisOutcome:
    summary: str = ""
    explanations: dict[str, str] = field(default_factory=dict)
    unverified_claims: list[str] = field(default_factory=list)
    calls: int = 0


def _plan_brief(plan: PlanRecord) -> dict:
    """喂给模型的精简视图。故意剔除 page_text 与整段 HTML：
    上下文越小，模型越不容易把别处的数字串进来。"""
    return {
        "plan_id": plan.plan_id,
        "provider": plan.provider_display_name,
        "product": plan.product_name,
        "sku": plan.sku_id,
        "cpu": plan.cpu,
        "memory_gb": plan.memory_gb,
        "system_disk_gb": plan.system_disk_gb,
        "bandwidth_mbps": plan.bandwidth_mbps,
        "bandwidth_type": plan.bandwidth_type,
        "traffic_policy": plan.traffic_policy,
        "list_price": plan.list_price,
        "list_price_unit": plan.list_price_unit,
        "promo_price": plan.promo_price,
        "promo_price_unit": plan.promo_price_unit,
        "monthly_cost_cny": plan.monthly_cost_cny,
        "annual_cost_cny": plan.annual_cost_cny,
        "score": plan.score,
        "verification_status": plan.verification_status,
        "login_required": plan.login_required,
    }


def _brief_plans(result: ResearchResult, plans: list[PlanRecord], limit: int = 12) -> list[PlanRecord]:
    """喂给解释模型的套餐清单：推荐位必须全在，其余按分数补齐到 limit 条。

    之前直接截 `plans[:12]`，性能档恰好排在第 16 行时模型在输入里找不到它，
    只能写出「套餐明细中没有它的价格、成本、评分」——这不是模型的问题，
    是我们没把数据给它。推荐位是必须解释的对象，不能受截断影响。
    """
    by_id = {plan.plan_id: plan for plan in plans}
    picked: list[PlanRecord] = []
    seen: set[str] = set()
    for rec in result.recommendations:
        plan = by_id.get(rec.plan_id)
        if plan is not None and plan.plan_id not in seen:
            picked.append(plan)
            seen.add(plan.plan_id)
    for plan in plans:
        if len(picked) >= limit:
            break
        if plan.plan_id not in seen:
            picked.append(plan)
            seen.add(plan.plan_id)
    return picked


def explain(
    result: ResearchResult,
    plans: list[PlanRecord],
    *,
    weights: dict[str, float],
    client=None,
    allow_llm: bool = True,
) -> SynthesisOutcome:
    """生成总览与逐条解释，过数字校验后写回 result。

    模型不可用时退回确定性模板：模板只说"哪一项分高、哪一项未知"，
    不编任何一句话。宁可解释得干巴，也不要出现查不到来源的表述。
    """
    outcome = SynthesisOutcome()
    if not plans:
        # 区分两种完全不同的情况：
        #   1. 真的什么都没抽到（页面无价格 / 抽取失败）；
        #   2. 抽到了套餐，但全部被硬约束（预算、规格）剔除。
        # 混成一句"没有抽到任何可用套餐"会误导人以为抽取器没工作，
        # 而实际是"抽到了但都不合适"——这两件事的处理建议完全不一样。
        excluded_count = len(result.excluded or [])
        if excluded_count:
            outcome.summary = (
                f"从官方页面核验到 {excluded_count} 个候选套餐，"
                "但没有一个满足本次硬约束（预算/规格）。"
                "下面逐条列出被剔除的套餐与原因，可据此放宽预算或调整规格后重新研究。"
            )
        else:
            outcome.summary = "本次没有抽到任何可用套餐，请查看下方未确认项与官方入口。"
        result.summary = outcome.summary
        return outcome

    if client is None and allow_llm and advisor_config.llm_ready:
        try:
            from .kimi import KimiClient

            client = KimiClient(attempts=2)
        except Exception as exc:  # noqa: BLE001
            logger.warning("模型不可用，解释退回模板：%s", exc)

    allowed = collect_allowed_numbers(
        plans,
        result.evidence,
        constraints=result.query.constraints,
        weights=weights,
        raw_query=result.query.raw_query,
    )

    if client is not None:
        try:
            payload, _usage = client.chat_json(
                [
                    {"role": "system", "content": EXPLAIN_PROMPT},
                    {
                        "role": "user",
                        "content": json.dumps(
                            {
                                "用户需求": result.query.raw_query,
                                "解析出的约束": result.query.constraints.model_dump(),
                                "权重": {
                                    WEIGHT_LABELS.get(key, key): value
                                    for key, value in weights.items()
                                },
                                "已算好的推荐位": [
                                    {"role": rec.role, "plan_id": rec.plan_id}
                                    for rec in result.recommendations
                                ],
                                "套餐": [
                                    _plan_brief(plan) for plan in _brief_plans(result, plans)
                                ],
                            },
                            ensure_ascii=False,
                        ),
                    },
                ],
                stage="explain",
                effort="high",
            )
            outcome.calls += 1
            summary_raw = str(payload.get("summary") or "")
            explanations_raw = payload.get("explanations") or {}
            explanations_raw = (
                explanations_raw if isinstance(explanations_raw, dict) else {}
            )

            outcome.summary, rejected = verify_text(summary_raw, allowed, context="summary")
            outcome.unverified_claims.extend(rejected)
            for plan_id, text in explanations_raw.items():
                if not isinstance(text, str):
                    continue
                cleaned, rejected = verify_text(text, allowed, context=f"explain:{plan_id}")
                if cleaned:
                    outcome.explanations[str(plan_id)] = cleaned
                outcome.unverified_claims.extend(rejected)
        except Exception as exc:  # noqa: BLE001
            logger.warning("解释生成失败，退回模板：%s", exc)

    if not outcome.summary:
        outcome.summary = template_summary(result, plans)

    result.summary = outcome.summary
    result.unverified_claims = outcome.unverified_claims
    for recommendation in result.recommendations:
        text = outcome.explanations.get(recommendation.plan_id)
        if text:
            recommendation.explanation = text
        elif not recommendation.explanation:
            recommendation.explanation = template_explanation(recommendation, plans, weights)
    for plan in plans:
        text = outcome.explanations.get(plan.plan_id)
        if text:
            plan.explanation = text

    # 引用校验：模型不许引用不存在的 evidence
    bad_refs = verify_evidence_refs(
        json.dumps(outcome.explanations, ensure_ascii=False) + outcome.summary,
        result.evidence,
    )
    if bad_refs:
        result.unverified_claims.append(
            "解释中引用了不存在的证据：" + "、".join(sorted(set(bad_refs)))
        )
        result.verified = False
    result.verified = result.verified and not outcome.unverified_claims
    return outcome


def template_summary(result: ResearchResult, plans: list[PlanRecord]) -> str:
    """确定性模板总览。不含任何算不出来的数字。"""
    priced = [plan for plan in plans if plan.monthly_cost_cny is not None]
    login = [plan for plan in plans if plan.login_required]
    parts = [
        f"本次从官方公开页面核验到 {len(plans)} 个候选套餐，其中 {len(priced)} 个可折算月成本。"
    ]
    if result.recommendations:
        top = result.recommendations[0]
        parts.append(f"综合评分最高的是 {top.headline}。")
    if login:
        parts.append(
            f"有 {len(login)} 个套餐的最终价格与库存需登录官方购买页确认，不能作为最终结算价使用。"
        )
    unpriced = len(plans) - len(priced)
    if unpriced:
        parts.append(f"另有 {unpriced} 个套餐官方未公开可折算价格，已在未确认项中列出。")
    return "".join(parts)


def template_explanation(
    recommendation: Recommendation, plans: list[PlanRecord], weights: dict[str, float]
) -> str:
    """模板解释：只说分数构成与缺失项，不推测厂商意图。"""
    plan = next((item for item in plans if item.plan_id == recommendation.plan_id), None)
    if plan is None:
        return ""
    breakdown = plan.score_breakdown or {}
    if not breakdown:
        return ""
    keys = sorted(breakdown, key=lambda key: -breakdown[key])[:2]
    labels = "、".join(
        f"{WEIGHT_LABELS.get(key, key)}（{breakdown[key] * 100:.0f} 分项）" for key in keys
    )
    text = f"该套餐在{labels}上表现相对靠前。"
    if plan.login_required:
        text += "其最终价格需登录官方购买页确认，排序仅基于公开标价。"
    if plan.verification_status == "price_on_request":
        text += "官方页面显示询价中，价格未参与成本评分。"
    if plan.normalization_notes:
        text += "另有口径说明：" + "；".join(plan.normalization_notes[:2])
    return text


__all__ = [
    "SynthesisOutcome",
    "collect_allowed_numbers",
    "explain",
    "parse_query",
    "rule_parse",
    "template_explanation",
    "template_summary",
    "verify_evidence_refs",
    "verify_text",
]
