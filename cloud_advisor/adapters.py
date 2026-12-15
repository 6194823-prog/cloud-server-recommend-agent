# 说明：本文件首行同样出现过编辑写坏的情况，保留一行注释作为"牺牲层"。
"""平台适配器（设计文档第 7 章）。

每个云厂商对应一个 `CloudSource` 实现，但**只有来源不同，链路相同**：
discover → fetch → extract → normalize → healthcheck 五步固定。
所以这里只有一个通用实现 `RegistrySource`，厂商差异全部沉在
`config/cloud_sources.yaml` 里。这么做的直接好处是设计文档第 6 章那条
「官网改版时只更新对应适配器」变成了「只改 YAML，不动代码」。

真正需要写代码的厂商差异通常只有两类：抽取规则和字段映射。
这两类在 `extract.py`（原文锚定抽取）和 `normalize.py`（统一口径）里，
以"规则 + 兜底"的形式存在，而不是给每家复制一份适配器文件——
五个平台五份几乎相同的 200 行，是维护灾难而不是扩展性。

`CloudSource` 的五步接口保持和文档一致，任一平台失败只降级当前平台，
异常不允许冒泡到编排层（`fetch` 抛 FetchError 是唯一例外，由编排层收敛）。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Protocol

from .config import advisor_config
from .extract import extract_and_ground
from .fetch import FetchError, PageCapture
from .models import Evidence, GroundingResult, PlanRecord, RawPlan, now_cn
from .normalize import to_record
from .registry import ProductSpec, ProviderSpec, Route, registry
from .security import UrlRejected, assert_allowed
from .store import Store, make_evidence_id, sha256_text

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PlanCandidate:
    """一次「要打开哪个页面、为了拿哪个产品族」的声明。

    注意这里没有用户可控的 URL：候选全部由注册表派生，
    `assert_allowed` 还会再校验一次，双保险。
    """

    provider: str
    product_id: str
    product_family: str
    product_display_name: str
    route_kind: str
    url: str
    login_expected: bool = False


@dataclass
class EvidenceBundle:
    """一次抓取的产物包：证据 + 原始页面 + 候选来源。"""

    candidate: PlanCandidate
    evidence: Evidence
    capture: PageCapture


@dataclass
class SourceHealth:
    provider: str
    provider_display_name: str
    ok: bool = False
    pages_discovered: int = 0
    pages_fetched: int = 0
    pages_failed: int = 0
    # 抓取成功、但页面上没有任何可锚定的公开金额（价格只在交互式计算器里）。
    # 与"抽取失败"是两件事：前者是厂商没公开，后者是我们的问题。
    pages_without_price: int = 0
    plans_extracted: int = 0
    plans_grounded: int = 0
    rejected: int = 0
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "provider": self.provider,
            "display_name": self.provider_display_name,
            "ok": self.ok,
            "pages_discovered": self.pages_discovered,
            "pages_fetched": self.pages_fetched,
            "pages_failed": self.pages_failed,
            "pages_without_price": self.pages_without_price,
            "plans_extracted": self.plans_extracted,
            "plans_grounded": self.plans_grounded,
            "rejected": self.rejected,
            "notes": self.notes[:20],
        }


class CloudSource(Protocol):
    """设计文档第 7 章的接口。Protocol 而非基类：测试里可以塞假实现。"""

    provider_id: str

    def discover(self) -> list[PlanCandidate]: ...

    async def fetch(self, candidate: PlanCandidate) -> EvidenceBundle: ...

    def extract(self, bundle: EvidenceBundle) -> GroundingResult: ...

    def normalize(self, raw: RawPlan, evidence: Evidence) -> PlanRecord: ...

    def healthcheck(self) -> SourceHealth: ...


def _route_priority(route: Route) -> int:
    """先抓价格文档，再抓产品页。价格文档通常是静态帮助文档，
    格式稳定、能拿到 doc_updated_at，性价比最高；产品页常是动态卡片。"""
    order = {
        "pricing_doc": 0,
        "billing_doc": 1,
        "product": 2,
        "purchase_doc": 3,
        "faq": 4,
        "purchase": 5,
    }
    return order.get(route.kind, 9)


class RegistrySource:
    """注册表驱动的通用适配器。五个平台共用同一份实现。"""

    def __init__(self, spec: ProviderSpec, fetcher, store: Store | None = None) -> None:
        self.spec = spec
        self.provider_id = spec.provider_id
        self.fetcher = fetcher
        self.store = store
        self.family_of: dict[str, str] = {
            product.product_id: product.family for product in spec.products.values()
        }

    # ---------------- discover ----------------

    def discover(self) -> list[PlanCandidate]:
        """把注册表展开成候选页面清单，按"最可能出货"的顺序排。

        特意跳过 `login_expected=True` 的购买页：公开抓取只能拿到登录墙，
        打开它只会消耗一次请求并产出一条噪音证据。购买页的用途是
        「告知里的官方核验入口」，那是 notice 的职责，不是抓取的目标。
        """
        candidates: list[PlanCandidate] = []
        for product in self.spec.products.values():
            for route in sorted(product.routes, key=_route_priority):
                if route.login_expected:
                    continue
                try:
                    url = assert_allowed(route.url, self.spec.allowed_domains)
                except UrlRejected as exc:
                    logger.warning(
                        "%s 的来源地址未通过准入，已跳过：%s（%s）",
                        self.provider_id,
                        route.url,
                        exc,
                    )
                    continue
                candidates.append(
                    PlanCandidate(
                        provider=self.provider_id,
                        product_id=product.product_id,
                        product_family=product.family,
                        product_display_name=product.display_name,
                        route_kind=route.kind,
                        url=url,
                        login_expected=route.login_expected,
                    )
                )
        return candidates[: advisor_config.max_pages_per_provider]

    # ---------------- fetch ----------------

    async def fetch(self, candidate: PlanCandidate) -> EvidenceBundle:
        """抓一页并落证据。失败抛 FetchError，由调用方决定降级方式。"""
        # 再校验一次：注册表被改错时这里是最后一道闸
        url = assert_allowed(candidate.url, self.spec.allowed_domains)
        capture = await self.fetcher.capture(url)

        fetched_at = capture.fetched_at
        evidence = Evidence(
            evidence_id=make_evidence_id(self.provider_id, candidate.url, fetched_at),
            provider=self.provider_id,
            provider_display_name=self.spec.display_name,
            product_family=candidate.product_family,
            requested_url=candidate.url,
            final_url=capture.final_url,
            official_domain=_domain(capture.final_url),
            page_title=capture.title,
            fetched_at=fetched_at,
            doc_updated_at=capture.doc_updated_at,
            page_text_sha256=sha256_text(capture.text),
            page_text_chars=len(capture.text),
            viewport=capture.viewport,
            locale=capture.locale,
            fetcher=capture.fetcher,
            source_kind="fixture" if capture.fetcher == "fixture" else "live",
            login_wall_detected=capture.login_wall_detected,
            price_on_request_detected=capture.price_on_request_detected,
            verification_status=_evidence_status(capture),
            page_text=capture.text,
        )

        if self.store is not None:
            self.store.save_evidence(
                evidence,
                html=capture.html if advisor_config.keep_screenshots else "",
                screenshot=capture.screenshot_full,
                screenshot_element=capture.screenshot_element,
            )
        return EvidenceBundle(candidate=candidate, evidence=evidence, capture=capture)

    # ---------------- extract ----------------

    def extract(self, bundle: EvidenceBundle, *, llm_client=None) -> GroundingResult:
        return extract_and_ground(
            bundle.capture,
            family=bundle.candidate.product_family,
            provider=self.provider_id,
            llm_client=llm_client,
        )

    # ---------------- normalize ----------------

    def purchase_entry_for(self, product_id: str) -> str | None:
        """该产品的官方购买入口。产品级优先，缺省回退厂商级。

        回退不是"凑合用"：厂商级入口至少还指向同一家官网的购买页；
        但绝不能因为产品级缺失就拼一个"猜测的"深层链接。
        """
        product = self.spec.product(product_id)
        if product is not None and product.purchase_entry:
            return product.purchase_entry
        return self.spec.purchase_entry or None

    def positioning_for(self, product_id: str) -> str:
        """产品定位（individual / business / enterprise）。

        这是工程判断，不是官网事实：轻量应用服务器的定位就是个人与低负载建站，
        把它推荐给"企业内部生产系统"是需要提示的，但它不影响价格字段。
        """
        product = self.spec.product(product_id)
        if product is not None and product.positioning:
            return product.positioning
        return "business"

    def normalize(
        self,
        raw: RawPlan,
        evidence: Evidence,
        *,
        purchase_url: str | None = None,
        product_positioning: str = "business",
    ) -> PlanRecord:
        return to_record(
            raw,
            evidence,
            provider_display_name=self.spec.display_name,
            purchase_url=purchase_url or self.spec.purchase_entry or None,
            product_positioning=product_positioning,
        )

    # ---------------- healthcheck ----------------

    def healthcheck(self) -> SourceHealth:
        health = SourceHealth(
            provider=self.provider_id,
            provider_display_name=self.spec.display_name,
        )
        candidates = self.discover()
        health.pages_discovered = len(candidates)
        if not candidates:
            health.notes.append("注册表里没有可抓取的公开页面")
            return health
        health.ok = True
        if any(c.login_expected for product in self.spec.products.values() for c in product.routes):
            health.notes.append("存在需登录的官方购买页，相关价格只能通过告知表达")
        return health


def _domain(url: str) -> str:
    from urllib.parse import urlsplit

    return (urlsplit(url).hostname or "").lower()


def _evidence_status(capture: PageCapture) -> str:
    if capture.fetcher == "fixture":
        return "unverified"
    if capture.login_wall_detected:
        return "login_required"
    if capture.price_on_request_detected:
        return "price_on_request"
    return "public_page_verified"


def build_sources(
    provider_ids: list[str] | None,
    *,
    fetcher,
    store: Store | None = None,
) -> list[RegistrySource]:
    """按请求构造适配器。未知/未启用的 provider 由 resolve_providers 丢弃。"""
    specs: list[ProviderSpec] = _resolve(provider_ids)
    return [RegistrySource(spec, fetcher, store) for spec in specs]


def _resolve(provider_ids: list[str] | None) -> list[ProviderSpec]:
    from .registry import resolve_providers

    return resolve_providers(provider_ids)


@dataclass
class PageRun:
    """单页执行结果。把异常收敛成返回值，编排层据此判断是否要发页面级告知。"""

    candidate: PlanCandidate
    records: list[PlanRecord] = field(default_factory=list)
    grounding: GroundingResult = field(default_factory=GroundingResult)
    evidence: Evidence | None = None
    capture: PageCapture | None = None
    error: Exception | None = None
    # 闸门单独存一份，而不是每次都从 capture 推：命中缓存时没有 capture，
    # 但「这一页需要登录」这件事仍然要传给编排层发告知。
    gate_kind: str | None = None
    cached: bool = False
    cache_age_hours: float | None = None

    @property
    def gate(self) -> str | None:
        """页面级闸门。登录墙优先于询价中——价格页跳登录时两者文案都成立，
        但告诉用户「需登录」才是他能采取行动的那条。"""
        if self.gate_kind:
            return self.gate_kind
        if self.capture is None:
            return None
        if self.capture.login_wall_detected:
            return "login_wall"
        if self.capture.price_on_request_detected:
            return "price_on_request"
        return None

    @property
    def ok(self) -> bool:
        return self.error is None


def _gate_from_capture(capture: PageCapture) -> str | None:
    if capture.login_wall_detected:
        return "login_wall"
    if capture.price_on_request_detected:
        return "price_on_request"
    return None


def _from_cache(source: RegistrySource, candidate: PlanCandidate, hit: dict) -> PageRun:
    """把缓存命中的结果还原成 PageRun。

    还原而不是"直接用旧记录"：归一化会在价格单位、活动价条件上带来新逻辑，
    重新跑一遍 normalize 才能保证缓存命中和实时抓取走的是同一条口径。
    """
    evidence = Evidence.model_validate(hit["evidence"])
    plans = [RawPlan.model_validate(item) for item in hit.get("plans", [])]
    run = PageRun(
        candidate=candidate,
        evidence=evidence,
        grounding=GroundingResult(plans=plans),
        gate_kind=hit.get("gate"),
        cached=True,
        cache_age_hours=hit.get("age_hours"),
    )
    if plans:
        evidence.quote = plans[0].row_quote[:400]
    purchase_url = source.purchase_entry_for(candidate.product_id)
    positioning = source.positioning_for(candidate.product_id)
    run.records = [
        source.normalize(
            raw,
            evidence,
            purchase_url=purchase_url,
            product_positioning=positioning,
        )
        for raw in plans
    ]
    return run


async def run_page(
    source: RegistrySource,
    candidate: PlanCandidate,
    *,
    llm_client=None,
    cache: Store | None = None,
    cache_ttl_hours: int = 0,
) -> PageRun:
    """跑单页的完整链路，任何异常都只影响这一页。

    设计文档 12 章与验收项「页面失败隔离」要求：一页挂掉只丢这一页。
    抽取里有同步的 LLM 调用，放进线程，避免阻塞事件循环里其他平台的抓取。

    命中页面缓存时跳过「抓取 + 抽取」两步：重复研究同一批官网，
    这两步占了全部耗时的九成以上，而页面内容在 TTL 内通常没变。
    """
    if cache is not None and cache_ttl_hours > 0:
        try:
            hit = cache.get_page_cache(
                provider=source.provider_id, url=candidate.url, ttl_hours=cache_ttl_hours
            )
        except Exception:  # noqa: BLE001 - 缓存坏了不该毁掉研究
            logger.warning("读取页面缓存失败，本条按未缓存处理", exc_info=True)
            hit = None
        if hit is not None:
            logger.info(
                "页面缓存命中（%.1f 小时前）：%s", hit.get("age_hours") or 0.0, candidate.url
            )
            return _from_cache(source, candidate, hit)

    try:
        bundle = await source.fetch(candidate)
    except (FetchError, UrlRejected) as exc:
        return PageRun(candidate=candidate, error=exc)
    except Exception as exc:  # noqa: BLE001 - 兜底，任何抓取异常都只影响本页
        return PageRun(candidate=candidate, error=exc)

    run = PageRun(
        candidate=candidate,
        evidence=bundle.evidence,
        capture=bundle.capture,
        gate_kind=_gate_from_capture(bundle.capture),
    )

    try:
        run.grounding = await asyncio.to_thread(source.extract, bundle, llm_client=llm_client)
    except Exception as exc:  # noqa: BLE001
        run.error = exc
        return run

    if run.grounding.plans:
        # 证据的 quote 用第一条被锚定的原文行：它有据可查，且能直接展示
        bundle.evidence.quote = run.grounding.plans[0].row_quote[:400]
        # 只缓存"确实抽到了东西"的页面。抽到 0 条可能是这次 LLM 调用失败，
        # 把空结果缓存 12 小时，等于让一次偶发故障冻结一个平台。
        if cache is not None and cache_ttl_hours > 0:
            try:
                cache.save_page_cache(
                    provider=source.provider_id,
                    url=candidate.url,
                    page_hash=bundle.evidence.page_text_sha256,
                    fetched_at=bundle.evidence.fetched_at,
                    evidence=bundle.evidence.model_dump(mode="json"),
                    plans=[raw.model_dump(mode="json") for raw in run.grounding.plans],
                    gate=run.gate_kind,
                )
            except Exception:  # noqa: BLE001
                logger.warning("写入页面缓存失败，已忽略", exc_info=True)

    purchase_url = source.purchase_entry_for(candidate.product_id)
    positioning = source.positioning_for(candidate.product_id)
    run.records = [
        source.normalize(
            raw,
            bundle.evidence,
            purchase_url=purchase_url,
            product_positioning=positioning,
        )
        for raw in run.grounding.plans
    ]
    return run


__all__ = [
    "CloudSource",
    "EvidenceBundle",
    "PlanCandidate",
    "RegistrySource",
    "SourceHealth",
    "build_sources",
    "run_page",
]
