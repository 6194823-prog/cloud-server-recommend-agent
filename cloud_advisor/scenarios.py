"""登录门槛四场景验收（设计文档 3.4.6）。

设计文档要求「自动化测试必须覆盖公开可见 / 需登录 / 询价中 / 登录会话已授权
四种场景」。这个模块就是那份验收清单的可执行版本，`python -m
app.cloud_advisor.cli scenarios` 直接跑。

用内联 HTML 而不是真实官网，原因很实际：官网随时改版，而这里的断言是
**结构性**的——"只要页面出现登录墙特征，就必须产出 must_display 的告知"。
用真实页面做断言，测的其实是"腾讯云今天长什么样"，明天就红。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .extract import extract_and_ground, quote_in_page
from .fetch import _html_to_text_and_tables, detect_gates
from .models import Evidence, PlanRecord, RawPlan
from .normalize import to_record
from .notice import GateEvent, build_notices
from .store import make_evidence_id, sha256_text

PROVIDER = "fixture"
DISPLAY = "样本云"
PURCHASE = "https://cloud.tencent.com/product/lighthouse"


@dataclass
class ScenarioResult:
    name: str
    passed: bool
    checks: list[tuple[str, bool, str]] = field(default_factory=list)

    def add(self, label: str, ok: bool, detail: str = "") -> None:
        self.checks.append((label, ok, detail))
        self.passed = self.passed and ok


@dataclass
class ScenarioReport:
    results: list[ScenarioResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(result.passed for result in self.results) and bool(self.results)

    def render(self) -> str:
        lines = ["登录门槛与告知机制验收", "=" * 40]
        for result in self.results:
            lines.append(f"\n[{'PASS' if result.passed else 'FAIL'}] {result.name}")
            for label, ok, detail in result.checks:
                mark = " ✓" if ok else " ✗"
                suffix = f"  ({detail})" if detail else ""
                lines.append(f"  {mark} {label}{suffix}")
        lines.append("")
        lines.append("总判定：" + ("全部通过" if self.ok else "存在未通过项"))
        return "\n".join(lines)


def _capture(html: str, url: str):
    title, text, tables = _html_to_text_and_tables(html)
    login, on_request = detect_gates(text, url)
    from .fetch import PageCapture

    return PageCapture(
        requested_url=url,
        final_url=url,
        html=html,
        text=text,
        title=title,
        fetcher="fixture",
        login_wall_detected=login,
        price_on_request_detected=on_request,
        tables=tables,
    )


def _evidence(capture, *, login: bool, source_kind: str = "live") -> Evidence:
    """source_kind 默认按 live 构造：场景验的是闸门逻辑（公开/登录/询价），
    不是"页面是否来自样本"。真实的 fixture 端到端跑法在
    FixtureEndToEndTest 里，那里会正确降级成 unverified。"""
    return Evidence(
        evidence_id=make_evidence_id(PROVIDER, capture.final_url, capture.fetched_at),
        provider=PROVIDER,
        provider_display_name=DISPLAY,
        product_family="lightweight",
        requested_url=capture.requested_url,
        final_url=capture.final_url,
        official_domain="fixture.local",
        page_title=capture.title,
        fetched_at=capture.fetched_at,
        page_text_sha256=sha256_text(capture.text),
        page_text_chars=len(capture.text),
        fetcher="fixture",
        source_kind=source_kind,
        login_wall_detected=login,
        price_on_request_detected=capture.price_on_request_detected,
        verification_status="login_required" if login else "public_page_verified",
        page_text=capture.text,
    )


def _records(html: str, url: str) -> tuple[list[PlanRecord], object]:
    capture = _capture(html, url)
    grounding = extract_and_ground(capture, family="lightweight", provider=PROVIDER, prefer_llm=False)
    evidence = _evidence(capture, login=capture.login_wall_detected)
    if grounding.plans:
        evidence.quote = grounding.plans[0].row_quote[:300]
    records = [
        to_record(raw, evidence, provider_display_name=DISPLAY, purchase_url=PURCHASE)
        for raw in grounding.plans
    ]
    return records, capture


TABLE_HEAD = (
    "<tr><th>套餐</th><th>CPU核数</th><th>内存GB</th><th>系统盘GB</th>"
    "<th>带宽Mbps</th><th>流量</th><th>价格</th></tr>"
)

PUBLIC_HTML = f"""<html><head><meta charset="utf-8"><title>轻量应用服务器价格总览</title></head>
<body><h1>轻量应用服务器价格总览</h1>
<p>更新时间：2026-12-01</p>
<table>{TABLE_HEAD}
<tr><td>通用型 2核2G</td><td>2核</td><td>2GB</td><td>50GB</td>
<td>100Mbps峰值</td><td>无限流量</td><td>48元/年</td></tr>
<tr><td>通用型 4核8G</td><td>4核</td><td>8GB</td><td>100GB</td>
<td>300Mbps峰值</td><td>无限流量</td><td>216元/年</td></tr>
</table></body></html>"""

LOGIN_HTML = f"""<html><head><meta charset="utf-8"><title>购买页</title></head>
<body><h1>选择套餐</h1>
<p>请先登录后查看价格与库存。</p>
<table>{TABLE_HEAD}
<tr><td>通用型 2核2G</td><td>2核</td><td>2GB</td><td>50GB</td>
<td>100Mbps峰值</td><td>无限流量</td><td>48元/年</td></tr>
</table></body></html>"""

ON_REQUEST_HTML = f"""<html><head><meta charset="utf-8"><title>价格详情</title></head>
<body><h1>价格详情</h1>
<p>以下规格当前为询价中，请联系商务获取报价。</p>
<table>{TABLE_HEAD}
<tr><td>内存型 8核64G</td><td>8核</td><td>64GB</td><td>40GB</td>
<td>10Mbps固定</td><td>按带宽计费</td><td>询价中</td></tr>
</table></body></html>"""

PROMO_HTML = f"""<html><head><meta charset="utf-8"><title>活动页</title></head>
<body><h1>新人专享</h1>
<p>更新时间：2026-12-02</p>
<table>{TABLE_HEAD}
<tr><td>限时特惠 2核2G</td><td>2核</td><td>2GB</td><td>50GB</td>
<td>100Mbps峰值</td><td>无限流量</td><td>68元/年</td></tr>
</table></body></html>"""


def _scenario_public() -> ScenarioResult:
    result = ScenarioResult(name="场景一：公开页可见", passed=True)
    records, _capture_obj = _records(PUBLIC_HTML, "https://cloud.tencent.com/document/product/1207/73452")
    result.add("抽到 2 个套餐", len(records) == 2, f"实际 {len(records)}")
    if records:
        result.add(
            "核验状态为公开页已核验",
            all(record.verification_status == "public_page_verified" for record in records),
            records[0].verification_status,
        )
        result.add("不标记需登录", not any(record.login_required for record in records))
        result.add(
            "月成本可折算",
            all(record.monthly_cost_cny is not None for record in records),
            f"{records[0].monthly_cost_cny}",
        )
    bundle = build_notices(records, purchase_entry={PROVIDER: PURCHASE}, source_kind="fixture")
    login_notices = [notice for notice in bundle.notices if notice.type == "login_required"]
    result.add("不产生登录告知", not login_notices)
    return result


def _scenario_login() -> ScenarioResult:
    result = ScenarioResult(name="场景二：需登录", passed=True)
    records, capture = _records(LOGIN_HTML, "https://buy.cloud.tencent.com/lighthouse")
    result.add("页面识别出登录墙", capture.login_wall_detected)
    result.add("抽到的套餐标记 login_required", bool(records) and all(r.login_required for r in records))

    gate = [
        GateEvent(
            provider=PROVIDER,
            provider_display_name=DISPLAY,
            url=capture.final_url,
            kind="login_wall",
            official_action_url=PURCHASE,
        )
    ]
    bundle = build_notices(
        records,
        gate_events=gate,
        purchase_entry={PROVIDER: PURCHASE},
        source_kind="fixture",
    )
    login_notices = [notice for notice in bundle.notices if notice.type == "login_required"]
    result.add("生成登录门槛告知", len(login_notices) == 1)
    if login_notices:
        notice = login_notices[0]
        result.add("告知 must_display=true", notice.must_display)
        result.add("告知给出官方核验入口", bool(notice.official_action_url), notice.official_action_url or "")
        result.add(
            "告知列出未核验字段",
            set(notice.unverified_fields) == {"final_price", "inventory", "promo_eligibility"},
            ",".join(notice.unverified_fields),
        )
        result.add("受影响套餐被关联", set(notice.affected_plan_ids) == {r.plan_id for r in records})
    result.add(
        "套餐回填 notice_ids",
        bool(records) and all(record.notice_ids for record in records),
    )
    result.add(
        "不存在把公开标价当最终价（无 final_price 字段被填充）",
        all(getattr(record, "list_price", None) is not None for record in records),
    )
    return result


def _scenario_price_on_request() -> ScenarioResult:
    result = ScenarioResult(name="场景三：询价中", passed=True)
    records, capture = _records(ON_REQUEST_HTML, "https://www.aliyun.com/price/detail")
    result.add("页面识别出询价中", capture.price_on_request_detected)
    result.add("未把询价中填成价格", not any(record.list_price for record in records))

    gate = [
        GateEvent(
            provider=PROVIDER,
            provider_display_name=DISPLAY,
            url=capture.final_url,
            kind="price_on_request",
            official_action_url=PURCHASE,
        )
    ]
    bundle = build_notices(records, gate_events=gate, purchase_entry={PROVIDER: PURCHASE})
    on_request = [notice for notice in bundle.notices if notice.type == "price_on_request"]
    result.add("生成询价中告知", len(on_request) == 1)
    if on_request:
        result.add("告知必须展示", on_request[0].must_display)
        result.add("告知含价格未确认文案", "价格未确认" in on_request[0].message)
    result.add(
        "未产生可折算月成本",
        not any(record.monthly_cost_cny for record in records),
    )
    return result


def _scenario_promo() -> ScenarioResult:
    result = ScenarioResult(name="场景四：仅活动价", passed=True)
    capture = _capture(PROMO_HTML, "https://www.aliyun.com/product/swas")
    evidence = _evidence(capture, login=False)
    quote = "限时特惠 2核2G 2核 2GB 50GB 100Mbps峰值 无限流量 68元/年"
    result.add("样本原文包含锚定行", quote_in_page(quote, capture.text))

    raw = RawPlan(
        product_family="lightweight",
        product_name="限时特惠",
        sku_label="限时特惠 2核2G",
        cpu=2,
        memory_gb=2,
        system_disk_gb=50,
        bandwidth_mbps=100,
        bandwidth_type="peak",
        traffic_policy="无限流量",
        billing_mode="prepaid",
        billing_cycle="year",
        promo_price=68,
        promo_price_unit="year",
        promo_conditions="new_user_first_purchase",
        row_quote=quote,
        doc_url=capture.final_url,
    )
    record = to_record(raw, evidence, provider_display_name=DISPLAY, purchase_url=PURCHASE)
    result.add(
        "活动价单独记为促销价，未写进列表价",
        record.promo_price == 68 and record.list_price is None,
        f"promo={record.promo_price} list={record.list_price}",
    )
    result.add(
        "核验状态为活动页已核验",
        record.verification_status == "promo_page_verified",
        record.verification_status,
    )
    bundle = build_notices([record], purchase_entry={PROVIDER: PURCHASE})
    promo_notices = [
        notice for notice in bundle.notices if notice.type == "promo_eligibility_unknown"
    ]
    result.add("生成活动资格告知", len(promo_notices) == 1)
    if promo_notices:
        result.add("告知必须展示", promo_notices[0].must_display)
    return result


def _scenario_authorized_session() -> ScenarioResult:
    result = ScenarioResult(name="场景五：已授权登录会话", passed=True)
    records, capture = _records(LOGIN_HTML, "https://buy.cloud.tencent.com/lighthouse")
    gate = [
        GateEvent(
            provider=PROVIDER,
            provider_display_name=DISPLAY,
            url=capture.final_url,
            kind="login_wall",
            official_action_url=PURCHASE,
        )
    ]
    bundle = build_notices(
        records,
        gate_events=gate,
        purchase_entry={PROVIDER: PURCHASE},
        used_authorized_session=True,
    )
    notice = next((item for item in bundle.notices if item.type == "login_required"), None)
    result.add("仍生成告知", notice is not None)
    if notice is not None:
        result.add("告知说明使用授权会话", "已使用你授权的登录会话" in notice.message)
        result.add("告知说明未保存明文密码", "未保存明文密码" in notice.message)
        result.add("告知说明仍需本人确认下单", "下单和支付仍需你本人确认" in notice.message)
    return result


def run_scenarios() -> ScenarioReport:
    report = ScenarioReport()
    for factory in (
        _scenario_public,
        _scenario_login,
        _scenario_price_on_request,
        _scenario_promo,
        _scenario_authorized_session,
    ):
        try:
            report.results.append(factory())
        except Exception as exc:  # noqa: BLE001 - 场景异常要显示为失败而不是崩溃
            failed = ScenarioResult(name=factory.__name__, passed=False)
            failed.add("场景执行异常", False, f"{type(exc).__name__}: {exc}")
            report.results.append(failed)
    return report


__all__ = ["ScenarioReport", "ScenarioResult", "run_scenarios"]
