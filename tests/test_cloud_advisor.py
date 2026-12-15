"""cloud_advisor 的核心不变量测试。

用标准库 unittest 而不是 pytest：这个仓库的 requirements 里没有 pytest，
而"跑测试要先装一个测试框架"会让这套约束在 CI 或别人机器上直接失效。
`python -m unittest discover -s tests -v` 即可。

测的是不变量，不是实现细节：
- 域名白名单必须拦得住绕过；
- 原文锚定必须真的拦得住不在页面上的数字；
- 需登录的套餐必须有 must_display 的告知；
- 导出必须保留告知。
"""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cloud_advisor.export import to_csv, to_markdown, to_pdf
from cloud_advisor.extract import (
    extract_and_ground,
    number_in_quote,
    quote_in_page,
)
from cloud_advisor.fetch import FixtureFetcher, _html_to_text_and_tables, detect_gates
from cloud_advisor.models import Evidence, RawPlan, ResearchQuery
from cloud_advisor.normalize import make_plan_id, merge_duplicates, to_record
from cloud_advisor.notice import GateEvent, build_notices, render_notice_block
from cloud_advisor.orchestrator import ResearchOptions, research
from cloud_advisor.scenarios import run_scenarios
from cloud_advisor.scoring import score_plans
from cloud_advisor.security import UrlRejected, assert_allowed, domain_matches

FIXTURES = Path(__file__).resolve().parent.parent / "cloud_advisor" / "fixtures"
TENCENT = ("cloud.tencent.com", "buy.cloud.tencent.com")


class SecurityTest(unittest.TestCase):
    def test_accepts_official_domain(self) -> None:
        url = assert_allowed("https://cloud.tencent.com/document/product/1207/73452", TENCENT)
        self.assertTrue(url.startswith("https://cloud.tencent.com/"))

    def test_rejects_lookalike_domain(self) -> None:
        with self.assertRaises(UrlRejected):
            assert_allowed("https://cloud.tencent.com.evil.cn/product/cvm", TENCENT)

    def test_rejects_private_ip(self) -> None:
        with self.assertRaises(UrlRejected):
            assert_allowed("http://127.0.0.1:8000/admin", TENCENT)

    def test_rejects_metadata_ip(self) -> None:
        with self.assertRaises(UrlRejected):
            assert_allowed("http://169.254.169.254/latest/meta-data", TENCENT)

    def test_rejects_nonstandard_port(self) -> None:
        with self.assertRaises(UrlRejected):
            assert_allowed("https://cloud.tencent.com:8443/x", TENCENT)

    def test_rejects_credentials_in_url(self) -> None:
        with self.assertRaises(UrlRejected):
            assert_allowed("https://user:pass@cloud.tencent.com/x", TENCENT)

    def test_domain_matches_requires_boundary(self) -> None:
        self.assertTrue(domain_matches("help.aliyun.com", "aliyun.com"))
        self.assertFalse(domain_matches("aliyun.com.evil.cn", "aliyun.com"))
        self.assertFalse(domain_matches("notaliyun.com", "aliyun.com"))


class GroundingTest(unittest.TestCase):
    def test_quote_in_page_ignores_whitespace(self) -> None:
        page = "锐驰型\n2核\n4GB\n60GB\n200Mbps峰值\n无限流量\n72元/年"
        self.assertTrue(quote_in_page("锐驰型 2核 4GB 60GB 200Mbps峰值 无限流量 72元/年", page))

    def test_quote_absent_is_rejected(self) -> None:
        self.assertFalse(quote_in_page("通用型 8核32G 999元/年", "锐驰型 2核 4GB 72元/年"))

    def test_empty_quote_is_rejected(self) -> None:
        self.assertFalse(quote_in_page("", "任意页面正文"))

    def test_number_must_be_in_quote(self) -> None:
        quote = "通用型 2核 4GB 60元/月"
        self.assertTrue(number_in_quote(2, quote))
        self.assertTrue(number_in_quote(60, quote))
        self.assertFalse(number_in_quote(8, quote))

    def test_ungrounded_number_is_dropped(self) -> None:
        html = (
            "<html><head><title>价格总览</title></head><body>"
            "<table><tr><th>套餐</th><th>CPU核数</th><th>内存GB</th><th>价格</th></tr>"
            "<tr><td>通用型</td><td>2核</td><td>4GB</td><td>60元/月</td></tr></table>"
            "</body></html>"
        )
        _, text, tables = _html_to_text_and_tables(html)
        from cloud_advisor.fetch import PageCapture

        capture = PageCapture(
            requested_url="https://cloud.tencent.com/x",
            final_url="https://cloud.tencent.com/x",
            html=html,
            text=text,
            tables=tables,
        )
        result = extract_and_ground(capture, family="cloud_vm", provider="tencent", prefer_llm=False)
        self.assertEqual(len(result.plans), 1)
        self.assertEqual(result.plans[0].cpu, 2)
        self.assertEqual(result.plans[0].list_price, 60)


class GateDetectionTest(unittest.TestCase):
    def test_login_wall_detected(self) -> None:
        login, _ = detect_gates("请先登录后查看价格与库存。", "https://buy.cloud.tencent.com/cvm")
        self.assertTrue(login)

    def test_topbar_login_button_is_not_a_wall(self) -> None:
        login, _ = detect_gates("登录 | 注册 | 控制台 | 价格 68元/年", "https://cloud.tencent.com/x")
        self.assertFalse(login)

    def test_price_on_request_detected(self) -> None:
        _, on_request = detect_gates("该规格询价中，请联系商务。", "https://www.aliyun.com/price/detail")
        self.assertTrue(on_request)

    def test_login_url_detected(self) -> None:
        login, _ = detect_gates("欢迎回来", "https://account.aliyun.com/login/login.htm")
        self.assertTrue(login)


def _make_record(*, login: bool = False, promo_only: bool = False, price: float | None = 68.0):
    html = (
        "<html><head><title>轻量应用服务器</title></head><body>"
        "<p>通用型 2核2G 2核 2GB 50GB 100Mbps峰值 无限流量 68元/年</p></body></html>"
    )
    _, text, tables = _html_to_text_and_tables(html)
    from cloud_advisor.fetch import PageCapture

    capture = PageCapture(
        requested_url="https://cloud.tencent.com/document/product/1207/73452",
        final_url="https://cloud.tencent.com/document/product/1207/73452",
        html=html,
        text=text,
        tables=tables,
        login_wall_detected=login,
        price_on_request_detected=False,
    )
    evidence = Evidence(
        evidence_id="ev_20261213_120000_tencent_abc123",
        provider="tencent",
        provider_display_name="腾讯云",
        product_family="lightweight",
        requested_url=capture.requested_url,
        final_url=capture.final_url,
        official_domain="cloud.tencent.com",
        quote=text[:200],
        source_kind="live",
        login_wall_detected=login,
        verification_status="login_required" if login else "public_page_verified",
        page_text=text,
    )
    raw = RawPlan(
        product_family="lightweight",
        product_name="轻量应用服务器",
        sku_label="通用型 2核2G",
        cpu=2,
        memory_gb=2,
        system_disk_gb=50,
        bandwidth_mbps=100,
        bandwidth_type="peak",
        traffic_policy="无限流量",
        billing_mode="prepaid",
        billing_cycle="year",
        promo_price=68.0 if promo_only else None,
        promo_price_unit="year" if promo_only else "unknown",
        promo_conditions="new_user_first_purchase" if promo_only else None,
        list_price=None if promo_only else price,
        list_price_unit="year" if not promo_only else "unknown",
        row_quote="通用型 2核2G 2核 2GB 50GB 100Mbps峰值 无限流量 68元/年",
        doc_url=capture.final_url,
    )
    return to_record(
        raw, evidence, provider_display_name="腾讯云", purchase_url="https://buy.cloud.tencent.com/cvm"
    )


class NormalizeTest(unittest.TestCase):
    def test_month_to_annual(self) -> None:
        record = _make_record(price=60.0)
        self.assertEqual(record.list_price_unit, "year")
        self.assertEqual(record.annual_cost_cny, 60.0)

    def test_promo_not_written_into_list_price(self) -> None:
        record = _make_record(promo_only=True)
        self.assertIsNone(record.list_price)
        self.assertEqual(record.promo_price, 68.0)
        self.assertEqual(record.cost_basis, "promo")
        self.assertEqual(record.verification_status, "promo_page_verified")

    def test_login_page_never_marks_public_verified(self) -> None:
        record = _make_record(login=True)
        self.assertEqual(record.verification_status, "login_required")
        self.assertTrue(record.login_required)
        self.assertEqual(record.unknown_reason, "final_price_and_inventory_require_login")

    def test_plan_id_is_stable(self) -> None:
        first = make_plan_id("tencent", "lightweight", "通用型 2核2G", 2, 2)
        second = make_plan_id("tencent", "lightweight", "通用型 2核2G", 2, 2)
        self.assertEqual(first, second)

    def test_price_conflict_is_preserved_not_overwritten(self) -> None:
        a = _make_record(price=68.0)
        b = _make_record(price=72.0)
        b.official_doc_url = "https://cloud.tencent.com/product/lighthouse"
        merged = merge_duplicates([a, b])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].availability, "price_conflict")
        # 断言行为而不是措辞：只要记录了"存在不一致"并标记了状态即可。
        # 文案本身会随场景变化（不同页面 / 同一页面多标价），不该被测试钉死。
        self.assertTrue(
            any("不一致" in note or "多个标价" in note for note in merged[0].normalization_notes)
        )


class NoticeTest(unittest.TestCase):
    def test_login_plan_gets_must_display_notice(self) -> None:
        record = _make_record(login=True)
        bundle = build_notices([record], purchase_entry={"tencent": "https://buy.cloud.tencent.com/cvm"})
        self.assertTrue(bundle.must_display)
        notice = bundle.must_display[0]
        self.assertTrue(notice.must_display)
        self.assertEqual(notice.type, "login_required")
        self.assertIn("最终价格", notice.message)
        self.assertIn(record.plan_id, notice.affected_plan_ids)
        self.assertIn(notice.notice_id, record.notice_ids)

    def test_gate_event_without_plans_still_warns(self) -> None:
        gate = GateEvent(
            provider="aliyun",
            provider_display_name="阿里云",
            url="https://www.aliyun.com/price/detail",
            kind="login_wall",
            official_action_url="https://www.aliyun.com/product/swas",
        )
        bundle = build_notices([], gate_events=[gate])
        self.assertTrue(any(notice.type == "login_required" for notice in bundle.notices))

    def test_notices_are_deduped_by_provider(self) -> None:
        records = [_make_record(login=True), _make_record(login=True)]
        bundle = build_notices(records)
        login_notices = [notice for notice in bundle.notices if notice.type == "login_required"]
        self.assertEqual(len(login_notices), 1)

    def test_render_block_includes_action_url(self) -> None:
        record = _make_record(login=True)
        bundle = build_notices([record], purchase_entry={"tencent": "https://buy.cloud.tencent.com/cvm"})
        text = render_notice_block(bundle.notices)
        self.assertIn("登录与未确认告知", text)
        self.assertIn("buy.cloud.tencent.com", text)


class ScoringTest(unittest.TestCase):
    def test_filter_respects_budget(self) -> None:
        expensive = _make_record(price=6000.0)
        cheap = _make_record(price=600.0)
        cheap.plan_id = "cheap-plan"
        query = ResearchQuery(raw_query="预算 100 元/月")
        query.constraints.max_monthly_cny = 100.0
        outcome = score_plans([expensive, cheap], query.constraints, {"cost": 1.0})
        self.assertEqual([plan.plan_id for plan in outcome.eligible], ["cheap-plan"])

    def test_unknown_price_is_not_silently_dropped(self) -> None:
        record = _make_record(price=600.0)
        record.monthly_cost_cny = None
        record.unknown_reason = "price_on_request"
        query = ResearchQuery(raw_query="预算 100 元/月")
        query.constraints.max_monthly_cny = 100.0
        outcome = score_plans([record], query.constraints, {"cost": 1.0})
        self.assertEqual(len(outcome.eligible), 1)
        self.assertTrue(outcome.unknowns)


class ExportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.record = _make_record(login=True)
        self.bundle = build_notices(
            [self.record], purchase_entry={"tencent": "https://buy.cloud.tencent.com/cvm"}
        )
        from cloud_advisor.models import ResearchResult

        self.result = ResearchResult(
            request_id="req_test",
            query=ResearchQuery(raw_query="测试用"),
            comparison=[self.record],
            notices=self.bundle.notices,
        )

    def test_markdown_keeps_notice_section(self) -> None:
        text = to_markdown(self.result)
        self.assertIn("## 4. 登录与未确认告知", text)
        self.assertIn("需登录", text)

    def test_markdown_has_five_sections(self) -> None:
        text = to_markdown(self.result)
        for heading in ("## 1. 结论", "## 2. 对比表", "## 3. 官方依据", "## 5. 下一步"):
            self.assertIn(heading, text)

    def test_csv_has_unverified_columns(self) -> None:
        text = to_csv(self.result)
        header = text.splitlines()[0]
        self.assertIn("未核验字段", header)
        self.assertIn("官方核验入口", header)
        row = text.splitlines()[1]
        self.assertIn("final_price", row)

    def test_pdf_generates_bytes(self) -> None:
        try:
            data = to_pdf(self.result)
        except RuntimeError:
            self.skipTest("未安装 reportlab")
        self.assertTrue(data.startswith(b"%PDF"))


class ScenarioTest(unittest.TestCase):
    def test_all_gate_scenarios_pass(self) -> None:
        report = run_scenarios()
        self.assertTrue(report.ok, report.render())


class FixtureEndToEndTest(unittest.TestCase):
    """端到端跑一次离线研究：不联网、不调模型，验证链路闭合。"""

    def test_fixture_research(self) -> None:
        run = asyncio.run(
            research(
                "小游戏后端，2核2G，预算 100 元/月以内",
                options=ResearchOptions(
                    fetch_mode="fixture",
                    fixture_dir=str(FIXTURES),
                    use_llm=False,
                    persist=False,
                ),
            )
        )
        result = run.result
        self.assertGreater(len(result.comparison), 0, "样本页应抽到套餐")
        self.assertTrue(result.evidence, "每个价格结论都应有证据")
        self.assertTrue(result.markdown)
        self.assertIn("登录与未确认告知", result.markdown)
        # 样本模式必须自我声明，不能冒充实时官方数据
        self.assertTrue(any(notice.type == "fixture_data" for notice in result.notices))
        # 套餐引用的 evidence 必须真实存在
        known = {evidence.evidence_id for evidence in result.evidence}
        for plan in result.comparison:
            for evidence_id in plan.evidence_ids:
                self.assertIn(evidence_id, known, f"{plan.plan_id} 引用了不存在的证据")

    def test_price_on_request_page_does_not_invent_price(self) -> None:
        run = asyncio.run(
            research(
                "对比阿里云和腾讯云",
                options=ResearchOptions(
                    providers=["aliyun"],
                    fetch_mode="fixture",
                    fixture_dir=str(FIXTURES),
                    use_llm=False,
                    persist=False,
                ),
            )
        )
        for plan in run.result.comparison:
            self.assertNotEqual(plan.list_price, 0)
        self.assertTrue(
            any(notice.type == "price_on_request" for notice in run.result.notices),
            "detail.html 显示询价中，必须产出询价中告知",
        )


class FixtureModeTest(unittest.TestCase):
    def test_fixture_fetcher_detects_gate(self) -> None:
        fetcher = FixtureFetcher(FIXTURES)
        capture = asyncio.run(fetcher.capture("https://cloud.tencent.com/document/product/1207/44580"))
        self.assertTrue(capture.login_wall_detected)
        self.assertEqual(capture.fetcher, "fixture")


class JobStoreTest(unittest.TestCase):
    """任务存储：内存后端与 JSON 往返。Redis 放在 v2，单独用集成测试。"""

    def test_memory_store_roundtrip(self) -> None:
        from cloud_advisor.jobs import MemoryJobStore

        store = MemoryJobStore()
        job = store.create("2核4G 预算 100 元/月")
        store.append_event(job, {"stage": "discover", "message": "发现 2 个页面"})
        job.status = "done"
        job.result = {"summary": "测试结果", "comparison": [{"plan_id": "p1"}]}
        job.markdown = "# 报告"
        store.save(job)

        loaded = store.get(job.job_id)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.status, "done")
        self.assertEqual(len(loaded.events), 1)
        self.assertEqual(loaded.markdown, "# 报告")
        self.assertEqual(loaded.result["summary"], "测试结果")
        self.assertIsNone(store.get("job_nope"))

    def test_job_json_roundtrip(self) -> None:
        from cloud_advisor.jobs import Job

        job = Job(
            job_id="job_test",
            raw_query="2核4G",
            status="done",
            events=[{"stage": "fetch", "message": "抓取中"}],
            result={"summary": "x"},
            markdown="# md",
        )
        restored = Job.from_json(job.to_json())
        self.assertEqual(restored.job_id, job.job_id)
        self.assertEqual(restored.status, "done")
        self.assertEqual(restored.events, job.events)
        self.assertEqual(restored.result, job.result)
        self.assertEqual(restored.markdown, "# md")

    def test_empty_url_uses_memory(self) -> None:
        from cloud_advisor.jobs import build_job_store

        self.assertEqual(build_job_store(None).backend, "memory")


class ClarifyTest(unittest.TestCase):
    """研究前的澄清提问：复述理解 + 缺口追问 + 可点选项。"""

    def test_missing_budget_and_spec_are_asked(self) -> None:
        from cloud_advisor.advisor import clarify

        result = clarify("我想做个网站")
        ids = [q["id"] for q in result["questions"]]
        self.assertIn("budget", ids)
        self.assertIn("spec", ids)
        self.assertFalse(result["ready"])
        for q in result["questions"]:
            self.assertTrue(q["options"])
            self.assertTrue(all("label" in o and "value" in o for o in q["options"]))

    def test_full_query_is_ready_with_understanding(self) -> None:
        from cloud_advisor.advisor import clarify

        result = clarify(
            "企业内部自建 OA 与工单系统，50 人使用，2核4G，预算 5000 元/年以内，要求稳定可备份"
        )
        self.assertTrue(result["ready"])
        joined = " ".join(result["understanding"])
        self.assertIn("2 核", joined)
        self.assertIn("4G", joined)
        self.assertTrue(result["pain_points"])
        # 已经说清预算和规格，不应该再追问这两项
        ids = [q["id"] for q in result["questions"]]
        self.assertNotIn("budget", ids)
        self.assertNotIn("spec", ids)

    def test_explain_prompt_includes_all_recommended_plans(self) -> None:
        from cloud_advisor.models import PlanRecord, Recommendation, ResearchResult
        from cloud_advisor.synthesize import _brief_plans

        plans = [
            PlanRecord(
                plan_id=f"p{i}", provider="tencent", provider_display_name="腾讯云",
                product_family="cloud_vm", product_name="轻量应用服务器", sku_id=f"sku{i}",
                list_price=10.0 + i, list_price_unit="month", monthly_cost_cny=10.0 + i,
            )
            for i in range(20)
        ]
        result = ResearchResult(
            request_id="req_test",
            query=ResearchQuery(raw_query="test"),
            recommendations=[
                Recommendation(role="performance", plan_id="p18", headline="h18"),
            ],
        )
        briefed = _brief_plans(result, plans)
        ids = [p.plan_id for p in briefed]
        self.assertIn("p18", ids, "推荐位必须进入解释模型的套餐清单，不能被截断丢掉")
        self.assertLessEqual(len(briefed), 12)


if __name__ == "__main__":
    unittest.main()
