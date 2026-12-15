# 说明：本文件首行同样出现过编辑写坏的情况，保留一行注释作为"牺牲层"。
"""评测：把设计文档 13.2 里「可自动验证」的指标算出来。

这里刻意只算**过程可判定**的指标（引用覆盖率、无依据率、告知覆盖率、
导出保留率、失败隔离），不算「公开页面字段抽取准确率 ≥95%」。

原因：字段抽取准确率必须有人对着一份**人工标注**的标准答案逐条核对。
如果让实现自己生成"期望值"再去比对，等于自己批改自己的卷子——
数字会很好看，但没有任何诊断价值。这类指标我在报告里标 N/A 而不是编一个数。

评测默认跑 fixture 模式：不联网、不调模型、秒级可复现。
真实官网的评测需要人工标注，属于另一件事。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .models import Notice, PlanRecord, ResearchResult
from .orchestrator import ResearchOptions, research
from .registry import resolve_providers

DEFAULT_QUESTIONS = Path(__file__).resolve().parent.parent / "config" / "golden_questions.yaml"
DEFAULT_FIXTURES = Path(__file__).resolve().parent / "fixtures"


@dataclass
class QuestionOutcome:
    qid: str
    text: str
    tags: list[str] = field(default_factory=list)
    plans: int = 0
    recommendations: int = 0
    notices: int = 0
    ok: bool = True
    error: str | None = None
    trace: dict = field(default_factory=dict)


@dataclass
class Metrics:
    """指标值统一用 None 表示「本次不适用」，不要用 0 冒充。"""

    citation_coverage: float | None = None
    no_evidence_rate: float | None = None
    login_notice_coverage: float | None = None
    export_retention_rate: float | None = None
    screenshot_coverage: float | None = None
    isolation_ok: bool | None = None
    plans_total: int = 0
    login_plans_total: int = 0
    runs_with_notices: int = 0


@dataclass
class EvalReport:
    outcomes: list[QuestionOutcome] = field(default_factory=list)
    metrics: Metrics = field(default_factory=Metrics)
    notes: list[str] = field(default_factory=list)

    @property
    def runs_ok(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.ok)

    def render(self) -> str:
        m = self.metrics
        lines = [
            "黄金问题集评测（fixture 模式：不联网、不调模型）",
            "=" * 56,
            f"题目数：{len(self.outcomes)}　成功：{self.runs_ok}　失败：{len(self.outcomes) - self.runs_ok}",
            f"抽出套餐总数：{m.plans_total}　需登录套餐数：{m.login_plans_total}",
            "",
            "指标（None = 本次不适用，不是 0）：",
        ]

        def pct(value: float | None) -> str:
            return "N/A" if value is None else f"{value * 100:.1f}%"

        lines.extend(
            [
                f"  结论引用覆盖率      ：{pct(m.citation_coverage)}",
                f"  无依据结论率        ：{pct(m.no_evidence_rate)}（目标 <1%）",
                f"  需登录告知覆盖率    ：{pct(m.login_notice_coverage)}（目标 100%）",
                f"  导出保留告知率      ：{pct(m.export_retention_rate)}（目标 100%）",
                f"  价格结论截图覆盖率  ：{pct(m.screenshot_coverage)}（fixture 模式无截图，故 N/A）",
                "  页面失败隔离        ：" + ("通过" if m.isolation_ok else "未通过" if m.isolation_ok is False else "N/A"),
                "  字段抽取准确率      ：N/A（需人工标注标准答案，机器自标无意义）",
            ]
        )
        if self.notes:
            lines.append("")
            lines.extend(f"说明：{note}" for note in self.notes)

        failures = [outcome for outcome in self.outcomes if not outcome.ok]
        if failures:
            lines.append("")
            lines.append("失败题目：")
            for outcome in failures:
                lines.append(f"  - {outcome.qid} {outcome.text[:40]}：{outcome.error}")
        return "\n".join(lines)


def load_questions(path: Path | None = None) -> list[dict]:
    path = path or DEFAULT_QUESTIONS
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return list(raw.get("questions") or [])


def _citation_stats(result: ResearchResult) -> tuple[int, int, int]:
    """返回（套餐数, 引用完整数, 无依据数）。

    引用完整 = 每个 evidence_id 都能在本次结果里找到；
    无依据 = 一条证据都挂不上，或挂了不存在的证据。
    """
    known = {evidence.evidence_id for evidence in result.evidence}
    total = 0
    cited = 0
    ungrounded = 0
    for plan in result.comparison:
        total += 1
        refs = plan.evidence_ids or []
        if not refs:
            ungrounded += 1
            continue
        if all(ref in known for ref in refs):
            cited += 1
        else:
            ungrounded += 1
    return total, cited, ungrounded


def _login_notice_covered(plan: PlanRecord, notices: list[Notice]) -> bool:
    for notice in notices:
        if not notice.must_display:
            continue
        if notice.type != "login_required":
            continue
        if plan.plan_id in notice.affected_plan_ids:
            return True
    return False


async def _run_question(question: dict, fixture_dir: str) -> QuestionOutcome:
    text = str(question.get("text") or "")
    outcome = QuestionOutcome(
        qid=str(question.get("id") or ""),
        text=text,
        tags=[str(t) for t in (question.get("tags") or [])],
    )
    options = ResearchOptions(
        providers=question.get("providers"),
        fetch_mode="fixture",
        fixture_dir=fixture_dir,
        use_llm=False,
        persist=False,
    )
    try:
        run = await research(text, options=options)
    except Exception as exc:  # noqa: BLE001 - 评测要记录失败而不是整体中断
        outcome.ok = False
        outcome.error = f"{type(exc).__name__}: {exc}"
        return outcome

    result = run.result
    outcome.plans = len(result.comparison)
    outcome.recommendations = len(result.recommendations)
    outcome.notices = len(result.notices)
    outcome.trace = {
        "citation": _citation_stats(result),
        "login_plans": [plan for plan in result.comparison if plan.login_required],
        "notices": result.notices,
        "markdown": result.markdown,
        "screenshots": sum(
            1 for evidence in result.evidence if evidence.screenshot_full_path
        ),
        "evidences": len(result.evidence),
    }
    return outcome


async def _check_isolation(fixture_dir: str) -> bool:
    """页面失败隔离：一家平台的页面全挂，另一家必须照样出结果。

    fixture 模式下 huaweicloud 没有样本页 → 必然失败；
    tencent 有样本页 → 必须仍抽出套餐。这条不通过，说明异常在往上冒。
    """
    run = await research(
        "2核2G 预算 100 元/月以内",
        options=ResearchOptions(
            providers=["tencent", "huaweicloud"],
            fetch_mode="fixture",
            fixture_dir=fixture_dir,
            use_llm=False,
            persist=False,
        ),
    )
    tencent_plans = [plan for plan in run.result.comparison if plan.provider == "tencent"]
    return bool(tencent_plans)


async def run_evaluation(
    questions_path: Path | None = None,
    fixture_dir: str | None = None,
    limit: int | None = None,
) -> EvalReport:
    report = EvalReport()
    questions = load_questions(questions_path)
    if limit:
        questions = questions[: max(1, limit)]
    fixtures = fixture_dir or str(DEFAULT_FIXTURES)

    for question in questions:
        report.outcomes.append(await _run_question(question, fixtures))

    metrics = Metrics()
    for outcome in report.outcomes:
        trace = outcome.trace or {}
        citation = trace.get("citation") or (0, 0, 0)
        plans, cited, ungrounded = citation
        metrics.plans_total += plans
        metrics._cited = getattr(metrics, "_cited", 0) + cited
        metrics._ungrounded = getattr(metrics, "_ungrounded", 0) + ungrounded

        login_plans = trace.get("login_plans") or []
        notices = trace.get("notices") or []
        for plan in login_plans:
            metrics.login_plans_total += 1
            metrics._covered = getattr(metrics, "_covered", 0) + (
                1 if _login_notice_covered(plan, notices) else 0
            )

        must_display = [notice for notice in notices if notice.must_display]
        if must_display:
            metrics.runs_with_notices += 1
            markdown = str(trace.get("markdown") or "")
            retained = "## 4. 登录与未确认告知" in markdown
            metrics._retained = getattr(metrics, "_retained", 0) + (1 if retained else 0)

        evidences = int(trace.get("evidences") or 0)
        shots = int(trace.get("screenshots") or 0)
        metrics._evidences = getattr(metrics, "_evidences", 0) + evidences
        metrics._shots = getattr(metrics, "_shots", 0) + shots

    if metrics.plans_total:
        metrics.citation_coverage = getattr(metrics, "_cited", 0) / metrics.plans_total
        metrics.no_evidence_rate = getattr(metrics, "_ungrounded", 0) / metrics.plans_total
    if metrics.login_plans_total:
        metrics.login_notice_coverage = (
            getattr(metrics, "_covered", 0) / metrics.login_plans_total
        )
    if metrics.runs_with_notices:
        metrics.export_retention_rate = (
            getattr(metrics, "_retained", 0) / metrics.runs_with_notices
        )
    if getattr(metrics, "_evidences", 0):
        metrics.screenshot_coverage = getattr(metrics, "_shots", 0) / metrics._evidences

    metrics.isolation_ok = await _check_isolation(fixtures)
    report.metrics = metrics

    if metrics.plans_total == 0:
        report.notes.append("本次没有任何套餐抽出，说明样本页与题目不匹配，指标不可信")
    if metrics.screenshot_coverage is not None and metrics.screenshot_coverage == 0:
        report.notes.append("fixture 模式不产生截图，截图覆盖率仅对真实抓取有意义")
    active = [spec.display_name for spec in resolve_providers(None)]
    report.notes.append(f"当前启用平台：{'、'.join(active)}")
    return report


__all__ = [
    "EvalReport",
    "Metrics",
    "QuestionOutcome",
    "load_questions",
    "run_evaluation",
]
