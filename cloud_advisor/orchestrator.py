"""研究编排：把适配器、证据库、告知、评分、解释串成一条可复现的流水线。

流水线顺序是设计文档第 9 章的直译，但有一处顺序是刻意的：
**notices 在 scoring 之前生成**。

因为评分结果里的推荐位会引用 `plan.notice_ids`，如果先评分后生成告知，
推荐位就会指向空的 notice 列表，前端卡片上的"需登录核验"徽标就点不开证据。
这类顺序错误在单测里很难看出来，只会在用的时候表现为"能显示但不联动"。

失败策略：任一平台、任一页面出错都只降级自己。
`provider_health` 与 `trace` 记录发生了什么，报告不会因为一家网站改版而变成空白。
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field

from .settings import settings
from .adapters import PageRun, RegistrySource, SourceHealth, build_sources, run_page
from .config import advisor_config
from .fetch import FetchError, build_fetcher, has_visible_price
from .models import (
    Evidence,
    PlanRecord,
    ResearchQuery,
    ResearchResult,
    now_cn,
)
from .normalize import merge_duplicates
from .notice import GateEvent, NoticeBundle, build_notices
from .scoring import explain_weights, score_plans
from .store import Store
from .synthesize import explain as synth_explain
from .synthesize import parse_query

logger = logging.getLogger(__name__)


@dataclass
class ResearchOptions:
    """一次研究的运行参数。和 ResearchQuery 分开：
    前者是"用户要什么"，后者是"这次怎么跑"，混在一起会让缓存与重放变难。"""

    providers: list[str] | None = None
    fetch_mode: str | None = None
    fixture_dir: str | None = None
    use_llm: bool = True
    persist: bool = True

    def as_dict(self) -> dict:
        return {
            "providers": self.providers,
            "fetch_mode": self.fetch_mode or advisor_config.fetch_mode,
            "fixture_mode": bool(self.fixture_dir),
            "use_llm": self.use_llm,
        }


@dataclass
class ResearchRun:
    result: ResearchResult
    plans: list[PlanRecord] = field(default_factory=list)
    health: dict[str, dict] = field(default_factory=dict)


def _llm_client(options: ResearchOptions):
    if not options.use_llm or not advisor_config.llm_ready:
        return None
    try:
        from .kimi import KimiClient

        return KimiClient(attempts=2)
    except Exception as exc:  # noqa: BLE001
        logger.warning("模型客户端初始化失败，本次研究以纯规则模式运行：%s", exc)
        return None


def _source_kind(options: ResearchOptions) -> str:
    return "fixture" if options.fixture_dir else "live"


async def research(
    raw_query: str,
    *,
    options: ResearchOptions | None = None,
    query: ResearchQuery | None = None,
    store: Store | None = None,
    request_id: str | None = None,
    progress=None,
) -> ResearchRun:
    """跑一次完整研究。返回 ResearchRun（result + 套餐列表 + 平台健康度）。

    `progress` 是可选回调，接收 {"stage": ..., ...} 这样的事件字典。
    SSE 推送用它，不传就是纯静默运行——编排层不依赖有没有人在听。
    """
    options = options or ResearchOptions()
    request_id = request_id or f"req_{uuid.uuid4().hex[:12]}"
    store = store if store is not None else (Store() if options.persist else None)
    client = _llm_client(options)

    def emit(stage: str, **payload) -> None:
        if progress is None:
            return
        try:
            progress({"stage": stage, "request_id": request_id, **payload})
        except Exception:  # noqa: BLE001 - 进度推送失败不能影响研究
            logger.debug("进度回调失败，已忽略", exc_info=True)

    emit("parse", message="解析用户需求与硬约束")
    # 1. 解析硬约束
    query = query or parse_query(raw_query, client=client, allow_llm=options.use_llm)
    if options.providers:
        query.providers = options.providers

    trace: dict = {
        "request_id": request_id,
        "started_at": now_cn().isoformat(),
        "options": options.as_dict(),
        "parsed_by": query.parsed_by,
        "llm_enabled": client is not None,
    }

    # 2. 构造适配器与抓取器
    try:
        fetcher = build_fetcher(options.fetch_mode, fixture_dir=options.fixture_dir)
    except FetchError as exc:
        # 抓取器都起不来（例如强制 playwright 但没装），这是唯一允许整单失败的情况
        result = _empty_result(request_id, query, str(exc))
        return ResearchRun(result=result)

    sources = build_sources(query.providers, fetcher=fetcher, store=store)
    if not sources:
        result = _empty_result(request_id, query, "没有可用的官方来源（请求里的平台都不在注册表中）")
        return ResearchRun(result=result)

    trace["providers"] = [source.provider_id for source in sources]
    trace["fetcher"] = fetcher.kind
    emit(
        "discover",
        message=f"开始访问 {len(sources)} 家官方来源",
        providers=[source.provider_id for source in sources],
        fetcher=fetcher.kind,
    )

    # 3. 并发抓取 + 抽取，单页失败只影响单页
    semaphore = asyncio.Semaphore(advisor_config.max_concurrency)

    # 页面缓存只在"真实抓取"时启用：样本页的职责是可复现，
    # 缓存会让人分不清"这次结果没变"是因为页面没变，还是因为读了上次的缓存。
    cache_ttl = (
        advisor_config.page_cache_ttl_hours
        if advisor_config.use_page_cache and options.fixture_dir is None
        else 0
    )

    async def guarded(source: RegistrySource, candidate) -> PageRun:
        async with semaphore:
            return await run_page(
                source,
                candidate,
                llm_client=client,
                cache=store,
                cache_ttl_hours=cache_ttl,
            )

    tasks: list[asyncio.Task] = []
    health: dict[str, SourceHealth] = {}
    for source in sources:
        try:
            candidates = source.discover()
        except Exception as exc:  # noqa: BLE001
            health[source.provider_id] = SourceHealth(
                provider=source.provider_id,
                provider_display_name=source.spec.display_name,
                notes=[f"discover 失败：{exc}"],
            )
            continue
        health[source.provider_id] = SourceHealth(
            provider=source.provider_id,
            provider_display_name=source.spec.display_name,
            ok=bool(candidates),
            pages_discovered=len(candidates),
            notes=[] if candidates else ["注册表中没有可抓取的公开页面"],
        )
        for candidate in candidates:
            tasks.append(asyncio.create_task(guarded(source, candidate)))

    runs: list[PageRun] = []
    try:
        if tasks:
            runs = list(await asyncio.gather(*tasks))
    finally:
        # 浏览器是长连接资源，必须在所有页面跑完后统一释放。
        # 放在 finally 里：中途异常退出也不能把 Chrome 留在后台，
        # 否则下次运行会撞 profile 锁，表现成"第一次能跑，第二次全失败"。
        try:
            await fetcher.aclose()
        except Exception:  # noqa: BLE001
            logger.debug("关闭抓取器失败，已忽略", exc_info=True)

    cache_hits = sum(1 for run in runs if run.cached)
    if cache_hits:
        logger.info("页面缓存命中 %d/%d，已跳过对应的抓取与抽取", cache_hits, len(runs))

    emit(
        "fetch",
        message=f"已抓取 {sum(1 for run in runs if run.ok)}/{len(runs)} 个官方页面",
        pages_total=len(runs),
        pages_ok=sum(1 for run in runs if run.ok),
        cache_hits=cache_hits,
    )

    # 4. 汇总
    records: list[PlanRecord] = []
    evidences: list[Evidence] = []
    gate_events: list[GateEvent] = []

    for run in runs:
        provider_health = health.get(run.candidate.provider)
        if provider_health is None:
            continue
        if run.error is not None:
            provider_health.pages_failed += 1
            provider_health.notes.append(
                f"{run.candidate.route_kind} {run.candidate.url} 失败：{_brief(run.error)}"
            )
            if run.capture is not None:
                gate_events.append(
                    GateEvent(
                        provider=run.candidate.provider,
                        provider_display_name=provider_health.provider_display_name,
                        url=run.candidate.url,
                        kind="partial",
                        detail=_brief(run.error),
                    )
                )
            else:
                gate_events.append(
                    GateEvent(
                        provider=run.candidate.provider,
                        provider_display_name=provider_health.provider_display_name,
                        url=run.candidate.url,
                        kind="fetch_failed",
                        detail=_brief(run.error),
                    )
                )
            continue

        provider_health.pages_fetched += 1
        provider_health.plans_extracted += len(run.grounding.plans) + len(run.grounding.rejected)
        provider_health.plans_grounded += len(run.grounding.plans)
        provider_health.rejected += len(run.grounding.rejected)
        # 抓取成功但一条都没抽出、且正文里没有任何可锚定金额：
        # 这是"页面没公开价格"，不是"抽取器坏了"。两者必须分开统计。
        if (
            not run.grounding.plans
            and run.capture is not None
            and not has_visible_price(run.capture.text)
        ):
            provider_health.pages_without_price += 1
            provider_health.notes.append(
                f"{run.candidate.url} 抓取成功但正文无公开金额（价格可能仅在交互式计算器内）"
            )

        if run.grounding.rejected:
            provider_health.notes.append(
                f"{run.candidate.url}：{len(run.grounding.rejected)} 条抽取未通过原文锚定，已丢弃"
            )

        gate = run.gate
        if gate is not None:
            gate_events.append(
                GateEvent(
                    provider=run.candidate.provider,
                    provider_display_name=provider_health.provider_display_name,
                    url=run.capture.final_url if run.capture else run.candidate.url,
                    kind=gate,
                    detail=run.candidate.route_kind,
                    official_action_url=_purchase_entry(run.candidate.provider),
                )
            )

        records.extend(run.records)
        if run.evidence is not None and (run.records or gate):
            evidences.append(run.evidence)

    # 5. 合并同套餐、去重
    merged = merge_duplicates(records)

    # 6. 告知（必须在评分前，见模块 docstring）
    notices: NoticeBundle = build_notices(
        merged,
        gate_events=gate_events,
        purchase_entry={
            source.provider_id: source.spec.purchase_entry
            for source in sources
            if source.spec.purchase_entry
        },
        evidence_ttl_hours=advisor_config.evidence_ttl_hours,
        source_kind=_source_kind(options),
    )

    # 7. 评分
    outcome = score_plans(
        merged, query.constraints, advisor_config.weights, top_n=advisor_config.top_n
    )
    emit(
        "score",
        message=f"完成同口径归一与加权评分（{len(merged)} 个套餐，{len(outcome.eligible)} 个进入对比）",
        plans_total=len(merged),
        plans_eligible=len(outcome.eligible),
    )

    # 8. 组装结果
    from .advisor import diagnose as diagnose_needs

    advice = diagnose_needs(query.raw_query, query.constraints, outcome.eligible)
    next_questions = list(dict.fromkeys([*advice["questions"], *query.open_questions]))[:6]

    result = ResearchResult(
        request_id=request_id,
        query=query,
        recommendations=outcome.recommendations,
        comparison=outcome.eligible,
        evidence=evidences,
        notices=notices.notices,
        unknowns=notices.unknowns + outcome.unknowns,
        next_questions=next_questions,
        pain_points=advice["pain_points"],
        weights_used=advisor_config.weights,
        provider_health={key: value.as_dict() for key, value in health.items()},
        excluded=[
            {"plan_id": plan.plan_id, "headline": plan.headline, "reason": reason}
            for plan, reason in outcome.excluded
        ],
    )

    # 9. 解释（模型只解释，且过数字校验）
    synth_explain(
        result,
        outcome.eligible,
        weights=advisor_config.weights,
        client=client,
        allow_llm=options.use_llm,
    )

    # 10. 落库与审计
    if store is not None:
        try:
            store.save_plans(merged)
            store.save_notices(notices.notices)
            for source in sources:
                provider_notices = [
                    notice.notice_id
                    for notice in notices.notices
                    if source.provider_id in notice.notice_id
                ]
                store.audit(
                    request_id=request_id,
                    provider=source.provider_id,
                    url=",".join(
                        run.candidate.url
                        for run in runs
                        if run.candidate.provider == source.provider_id
                    )[:900],
                    used_authorized_session=False,
                    notice_ids=provider_notices,
                    unverified_fields=sorted(
                        {
                            field
                            for notice in notices.notices
                            if source.provider_id in notice.notice_id
                            for field in notice.unverified_fields
                        }
                    ),
                )
        except Exception as exc:  # noqa: BLE001 - 落库失败不该让报告消失
            logger.warning("落库失败（结果仍返回）：%s", exc)
            result.unknowns.append(
                {"field": "persistence", "reason": f"落库失败：{exc}"}
            )

    # 11. 导出用 Markdown（导出与聊天共用同一份，避免两处不一致）
    from .export import to_markdown

    result.markdown = to_markdown(result)
    trace["finished_at"] = now_cn().isoformat()
    trace["weights_explained"] = explain_weights(advisor_config.weights)
    trace["pages_run"] = len(runs)
    # 缓存命中率必须写进报告：否则"这次快了很多"会被误读成"抓取变快了"，
    # 而真相可能是「读了 12 小时前的旧页面」。结论的可信度取决于这个数字。
    trace["cache_hits"] = cache_hits
    trace["cache_ttl_hours"] = cache_ttl
    result.trace = trace
    emit(
        "done",
        message="研究完成",
        recommendations=len(result.recommendations),
        notices=len(result.notices),
        verified=result.verified,
    )

    return ResearchRun(result=result, plans=outcome.eligible, health=result.provider_health)


def _purchase_entry(provider: str) -> str | None:
    """官方购买入口。取注册表里的登记值，不现场拼 URL。"""
    from .registry import registry

    spec = registry.provider(provider)
    return spec.purchase_entry if spec is not None else None


def _brief(exc: Exception) -> str:
    text = f"{type(exc).__name__}: {exc}"
    return text if len(text) <= 160 else text[:157] + "..."


def _empty_result(request_id: str, query: ResearchQuery, reason: str) -> ResearchResult:
    result = ResearchResult(request_id=request_id, query=query)
    result.unknowns.append({"field": "research", "reason": reason})
    result.summary = f"本次研究未能开始：{reason}"
    from .export import to_markdown

    result.markdown = to_markdown(result)
    return result


def research_sync(raw_query: str, **kwargs) -> ResearchRun:
    """同步入口。CLI 与简单脚本用，Web 服务内部仍走 async 版本。"""
    return asyncio.run(research(raw_query, **kwargs))


__all__ = ["ResearchOptions", "ResearchRun", "research", "research_sync"]
