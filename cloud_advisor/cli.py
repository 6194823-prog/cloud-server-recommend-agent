"""命令行入口。

    python -m app.cloud_advisor.cli research "小游戏后端，2核4G，预算100元/月以内"
    python -m app.cloud_advisor.cli research "..." --fixture      # 离线样本，不联网
    python -m app.cloud_advisor.cli research "..." --no-llm       # 纯规则，不调模型
    python -m app.cloud_advisor.cli health                        # 只做来源准入检查
    python -m app.cloud_advisor.cli scenarios                     # 跑四种登录门槛场景
    python -m app.cloud_advisor.cli serve                         # 起 HTTP 服务

`--fixture` 存在的理由不是为了好看：登录门槛告知这套逻辑必须有
可复现的验证手段，而靠真实官网复现"询价中"页面是碰运气。
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from .config import advisor_config
from .export import to_csv, to_pdf
from .orchestrator import ResearchOptions, research_sync
from .registry import registry

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def cmd_research(args: argparse.Namespace) -> int:
    options = ResearchOptions(
        providers=args.providers,
        fetch_mode="fixture" if args.fixture else args.fetch_mode,
        fixture_dir=str(FIXTURE_DIR) if args.fixture else None,
        use_llm=not args.no_llm,
        persist=not args.no_persist,
    )
    run = research_sync(args.query, options=options)

    print(run.result.markdown)

    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(run.result.markdown, encoding="utf-8")
        print(f"\n[已写入] {out}", file=sys.stderr)
        if args.csv:
            csv_path = out.with_suffix(".csv")
            csv_path.write_text(to_csv(run.result), encoding="utf-8")
            print(f"[已写入] {csv_path}", file=sys.stderr)
        if args.pdf:
            try:
                pdf_path = out.with_suffix(".pdf")
                pdf_path.write_bytes(to_pdf(run.result))
                print(f"[已写入] {pdf_path}", file=sys.stderr)
            except RuntimeError as exc:
                print(f"[PDF 跳过] {exc}", file=sys.stderr)
        if args.html:
            # 用本次研究结果直接渲染，而不是从库里二次拼装：
            # 后者会把历史上所有抓过的套餐混进来，结论对不上这次的问题。
            from .export import write_html_report

            html_path = out.with_suffix(".html")
            write_html_report(
                run.result,
                html_path,
                max_width=args.max_width,
                brief=not args.full,
            )
            size_mb = html_path.stat().st_size / 1024 / 1024
            print(f"[已写入] {html_path}（{size_mb:.1f} MB，截图已内嵌）", file=sys.stderr)
            print(
                f"[打开看效果] 双击 {html_path.resolve()}",
                file=sys.stderr,
            )

    if args.json:
        print(json.dumps(run.result.model_dump(mode="json"), ensure_ascii=False, indent=2))
    return 0 if run.result.recommendations or args.fixture else 2


def cmd_health(args: argparse.Namespace) -> int:
    from .adapters import build_sources
    from .fetch import build_fetcher

    fetcher = build_fetcher(args.fetch_mode, fixture_dir=str(FIXTURE_DIR))
    sources = build_sources(None, fetcher=fetcher)
    print(f"抓取器：{fetcher.kind}　权重：{advisor_config.weights}")
    print(f"官方域名白名单：{', '.join(registry.all_domains())}")
    print("")
    for source in sources:
        health = source.healthcheck()
        flag = "OK " if health.ok else "空 "
        print(
            f"[{flag}] {health.provider_display_name}({health.provider}) "
            f"候选页 {health.pages_discovered}"
        )
        for note in health.notes:
            print(f"       - {note}")
    disabled = [spec.display_name for spec in registry.providers.values() if not spec.enabled]
    if disabled:
        print(f"\n第二阶段未启用：{', '.join(disabled)}")
    return 0


def cmd_scenarios(args: argparse.Namespace) -> int:
    """跑四种登录门槛场景，检查告知是否都生成且必须展示。"""
    from .scenarios import run_scenarios

    report = run_scenarios()
    print(report.render())
    return 0 if report.ok else 1


def cmd_eval(args: argparse.Namespace) -> int:
    """跑黄金问题集评测（fixture 模式，秒级可复现）。"""
    import asyncio

    from .evaluation import run_evaluation

    report = asyncio.run(
        run_evaluation(
            questions_path=Path(args.questions) if args.questions else None,
            fixture_dir=args.fixture_dir,
            limit=args.limit,
        )
    )
    print(report.render())
    return 0 if report.runs_ok == len(report.outcomes) else 1


def cmd_evidence(args: argparse.Namespace) -> int:
    """把已保存的证据截图导出成自包含 HTML 画廊，双击即可查看。"""
    from .export import write_evidence_gallery
    from .store import Store

    store = Store()
    evidences = store.recent_evidence(limit=args.limit)
    if not evidences:
        print("证据库里还没有任何证据，先跑一次 research。", file=sys.stderr)
        return 2

    out = write_evidence_gallery(
        evidences,
        args.out,
        request_id=args.request_id or "",
        limit=args.limit,
        max_width=args.max_width,
    )
    size_kb = out.stat().st_size / 1024
    with_shot = sum(1 for e in evidences if e.screenshot_full_path)
    with_card = sum(1 for e in evidences if e.screenshot_element_path)
    print(f"已生成：{out.resolve()}")
    print(f"  证据 {len(evidences)} 条｜整页截图 {with_shot} 张｜局部截图 {with_card} 张")
    print(f"  文件大小 {size_kb:.1f} KB（图片已内嵌，可离线打开、可整份转发）")
    print("  双击用浏览器打开即可看到云平台原始页面截图。")
    return 0


def cmd_site(args: argparse.Namespace) -> int:
    """把已入库的真实证据与套餐渲染成一份自包含的静态报告页。

    数据全部来自数据库里上一次真实抓取的结果——不重新联网、不重新调模型，
    所以这个页面反映的是"上次实际核验到的内容"，而不是临时编的示例。
    """
    from .config import advisor_config
    from .export import write_html_report
    from .models import ResearchResult, now_cn
    from .notice import build_notices
    from .scoring import score_plans
    from .store import Store
    from .synthesize import rule_parse, template_explanation, template_summary

    store = Store()
    plans = store.latest_plans(limit=args.limit)
    if args.providers:
        plans = [plan for plan in plans if plan.provider in set(args.providers)]
    if not plans:
        print("数据库里还没有套餐记录，先跑一次 research（或 --fixture）。", file=sys.stderr)
        return 2

    query = rule_parse(args.query or "已缓存套餐对比")
    outcome = score_plans(plans, query.constraints, advisor_config.weights)
    bundle = build_notices(outcome.eligible, source_kind="live")

    evidences = []
    seen: set[str] = set()
    for plan in outcome.eligible:
        for evidence_id in plan.evidence_ids:
            if evidence_id in seen:
                continue
            seen.add(evidence_id)
            evidence = store.get_evidence(evidence_id)
            if evidence is not None:
                evidences.append(evidence)

    result = ResearchResult(
        request_id=f"site_{now_cn().strftime('%Y%m%d_%H%M%S')}",
        query=query,
        recommendations=outcome.recommendations,
        comparison=outcome.eligible,
        excluded=[
            {"plan_id": plan.plan_id, "headline": plan.headline, "reason": reason}
            for plan, reason in outcome.excluded
        ],
        evidence=evidences,
        notices=bundle.notices,
        unknowns=bundle.unknowns + outcome.unknowns,
        next_questions=query.open_questions,
        weights_used=advisor_config.weights,
    )
    result.summary = template_summary(result, outcome.eligible)
    for recommendation in result.recommendations:
        if not recommendation.explanation:
            recommendation.explanation = template_explanation(
                recommendation, outcome.eligible, advisor_config.weights
            )

    path = write_html_report(
        result,
        args.out,
        max_width=args.max_width,
        evidence_limit=args.evidence_limit,
        brief=not args.full,
    )
    size_mb = path.stat().st_size / 1024 / 1024
    print(f"已生成：{path.resolve()}")
    print(
        f"  套餐 {len(outcome.eligible)} 条｜证据 {len(evidences)} 条｜"
        f"告知 {len(bundle.notices)} 条｜{size_mb:.1f} MB"
    )
    print("  双击用浏览器打开即可看到完整报告与云平台原始截图。")
    return 0


def cmd_label(args: argparse.Namespace) -> int:
    """生成人工标注表（CSV + 带截图的查看页）。"""
    from .accuracy import build_label_sheet

    stats = build_label_sheet(
        None,
        args.out,
        limit_plans=args.limit,
        html_path=args.html,
    )
    if stats["rows"] == 0:
        print("库里没有带证据的套餐，先跑一次 research。", file=sys.stderr)
        return 2
    print(f"已生成标注表：{stats['csv']}")
    print(f"  套餐 {stats['plans']} 个｜待标注 {stats['rows']} 行")
    print(f"  查看页（带截图）：{stats['html']}")
    print("")
    print("下一步：在 CSV 里把 verdict 填成 ok / wrong（wrong 时补 correct），")
    print("然后运行： python -m cloud_advisor.cli accuracy --labels " + stats["csv"])
    return 0


def cmd_accuracy(args: argparse.Namespace) -> int:
    """算抽取准确率（设计文档 13.4）。"""
    from .accuracy import score_labels

    try:
        report = score_labels(args.labels)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        print("先运行： python -m cloud_advisor.cli label", file=sys.stderr)
        return 2
    print(report.render(target=args.target))
    return 0 if (report.overall_accuracy or 0) >= args.target else 1


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    # 注意：这里的模块路径必须与包名一致。改名后如果留着旧路径，
    # 表现是 `serve` 一起就 ModuleNotFoundError，而其他命令都正常——
    # 这类错误只有真的把服务起一次才会暴露。
    uvicorn.run(
        "cloud_advisor.api:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        log_level="info",
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cloud-server-agent",
        description="Cloud Server Recommendation Agent：从官方公开页面核价并给出推荐",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="打开调试日志")
    sub = parser.add_subparsers(dest="command", required=True)

    research = sub.add_parser("research", help="跑一次研究")
    research.add_argument("query", help="用户需求原话")
    research.add_argument("--providers", nargs="*", default=None, help="限定平台")
    research.add_argument(
        "--fetch-mode", default=None, choices=["auto", "playwright", "http"], help="抓取方式"
    )
    research.add_argument("--fixture", action="store_true", help="用本地样本页，不联网")
    research.add_argument("--no-llm", action="store_true", help="不调用模型，纯规则模式")
    research.add_argument("--no-persist", action="store_true", help="不落库")
    research.add_argument("--out", default=None, help="把 Markdown 报告写到指定路径")
    research.add_argument("--csv", action="store_true", help="同时导出 CSV")
    research.add_argument("--pdf", action="store_true", help="同时导出 PDF")
    research.add_argument(
        "--html", action="store_true", help="同时导出静态报告页（截图已内嵌，可直接双击打开）"
    )
    research.add_argument(
        "--full",
        action="store_true",
        help="HTML 导出全量（默认精简：只留推荐位与关键依据）",
    )
    research.add_argument(
        "--max-width", type=int, default=1200, help="HTML 内嵌图片最大宽度"
    )
    research.add_argument("--json", action="store_true", help="额外打印 JSON")
    research.set_defaults(func=cmd_research)

    health = sub.add_parser("health", help="检查官方来源与抓取器")
    health.add_argument("--fetch-mode", default=None, choices=["auto", "playwright", "http"])
    health.set_defaults(func=cmd_health)

    scenarios = sub.add_parser("scenarios", help="跑登录门槛四场景验收")
    scenarios.set_defaults(func=cmd_scenarios)

    evaluate = sub.add_parser("eval", help="跑黄金问题集评测（过程指标）")
    evaluate.add_argument("--limit", type=int, default=None, help="只跑前 N 题")
    evaluate.add_argument("--questions", default=None, help="自定义问题集 YAML 路径")
    evaluate.add_argument("--fixture-dir", default=None, help="样本页目录")
    evaluate.set_defaults(func=cmd_eval)

    evidence = sub.add_parser("evidence", help="导出可离线打开的截图画廊（HTML）")
    evidence.add_argument(
        "--out",
        default="data/cloud_advisor/evidence-gallery.html",
        help="输出 HTML 路径",
    )
    evidence.add_argument("--limit", type=int, default=40, help="最多导出多少条证据")
    evidence.add_argument("--max-width", type=int, default=1400, help="内嵌图片最大宽度")
    evidence.add_argument("--request-id", default=None, help="可选，写入页眉")
    evidence.set_defaults(func=cmd_evidence)

    label = sub.add_parser("label", help="生成人工标注表（CSV + 带截图的查看页）")
    label.add_argument("--out", default="data/labels.csv", help="标注表 CSV 输出路径")
    label.add_argument("--html", default=None, help="带截图的查看页路径（默认与 CSV 同名）")
    label.add_argument("--limit", type=int, default=30, help="标注多少个套餐")
    label.set_defaults(func=cmd_label)

    accuracy = sub.add_parser("accuracy", help="计算抽取准确率（需先完成人工标注）")
    accuracy.add_argument("--labels", default="data/labels.csv", help="填好的标注表路径")
    accuracy.add_argument(
        "--target", type=float, default=0.95, help="达标线，默认 0.95（设计文档 13.4）"
    )
    accuracy.set_defaults(func=cmd_accuracy)

    site = sub.add_parser("site", help="把已入库的真实结果渲染成静态报告页（HTML）")
    site.add_argument(
        "--out",
        default="data/cloud_advisor/site/report.html",
        help="输出 HTML 路径",
    )
    site.add_argument("--query", default=None, help="用于重新计算推荐位的需求描述")
    site.add_argument("--providers", nargs="*", default=None, help="只看这些平台")
    site.add_argument("--limit", type=int, default=200, help="最多读取多少条套餐")
    site.add_argument("--evidence-limit", type=int, default=12, help="报告里展示多少条证据")
    site.add_argument("--max-width", type=int, default=1200, help="内嵌图片最大宽度")
    site.add_argument(
        "--full",
        action="store_true",
        help="输出全量方案（默认精简：只留推荐位与关键依据）",
    )
    site.set_defaults(func=cmd_site)

    serve = sub.add_parser("serve", help="启动 HTTP 服务")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8077)
    serve.add_argument("--reload", action="store_true")
    serve.set_defaults(func=cmd_serve)

    return parser


def _ensure_utf8_stdio() -> None:
    """把 stdout/stderr 切到 UTF-8。

    Windows 的 GitHub Actions runner 与控制台的 ANSI 代码页是 cp1252/GBK，
    输出「✓」「登录门槛」这类字符会抛 UnicodeEncodeError，整个命令以退出码 1
    结束——CI 里表现为「单元测试全过、scenarios 失败」，本地跑却一切正常。
    显式 reconfigure 是确定性的修法，不依赖用户去改 PYTHONIOENCODING。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - 被重定向到不支持 reconfigure 的对象时忽略
            pass


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging(getattr(args, "verbose", False))
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
