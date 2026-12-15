"""HTTP 接口（设计文档第 11 章）。

三个刻意的实现选择：

1. **研究任务是异步的**。一次五平台研究要几十秒到两分钟，
   同步接口必然超时。所以 `POST /v1/research` 只登记任务并返回 job_id，
   结果走 `GET /v1/jobs/{id}` 或 SSE 流。
2. **任务存在进程内存里**。MVP 阶段够用，但这是明确的技术债：
   多 worker 部署时必须换成 Redis/SQLite 队列，否则轮询会打到另一个进程上。
   代码里把 JobStore 单独抽出来，就是为了换实现时不用动路由。
3. **notices 是响应的一级字段，不是附注**。设计文档 3.4.4 明确要求 API 必须
   返回 notices 数组并带 must_display=true，前端不得折叠隐藏。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from . import __version__
from .config import advisor_config
from .export import to_csv, to_pdf
from .jobs import Job, build_job_store
from .models import ResearchQuery, ResearchResult, now_cn
from .orchestrator import ResearchOptions, research
from .store import Store

logger = logging.getLogger(__name__)


def _redis_url() -> str | None:
    """未配置 REDIS_URL 时返回 None，走进程内存储。

    线上多 worker 部署必须配。配置了但连不上会在启动时直接抛错，
    不静默降级——那样会变成"偶尔查不到任务"的间歇性故障，极难排查。
    """
    value = os.getenv("REDIS_URL")
    return value.strip() if value and value.strip() else None


jobs = build_job_store(_redis_url())

# 运行中的任务句柄只存在本进程，不参与状态查询。
# asyncio.Task 无法序列化，放进 Redis 既无意义也不可能。
_running: dict[str, asyncio.Task] = {}


class ResearchRequest(BaseModel):
    query: str = Field(..., min_length=2, max_length=2000)
    providers: list[str] | None = None
    constraints: dict | None = Field(
        default=None,
        description="覆盖解析结果的硬约束，例如 max_monthly_cny / min_memory_gb",
    )
    evidence: dict | None = None
    use_llm: bool = True
    fetch_mode: str | None = Field(
        default=None, description="auto / playwright / http / fixture"
    )

class ResearchAccepted(BaseModel):
    job_id: str
    status: str
    stream_url: str
    status_url: str


class CompareRequest(BaseModel):
    plan_ids: list[str] = Field(..., min_length=1, max_length=10)
    raw_query: str = ""


class ClarifyRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=2000)


class ExportRequest(BaseModel):
    job_id: str
    format: str = Field(default="markdown", pattern="^(markdown|csv|pdf)$")


app = FastAPI(
    title="Cloud Server Recommendation Agent",
    version=__version__,
    description=(
        "从云厂商官方公开页面核价，结论可回溯到页面原文；"
        "需登录才能确认的价格只通过 notices 告知，不填入价格字段。"
    ),
)

WEB_DIR = Path(__file__).resolve().parent / "web"


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    """对话界面入口。

    刻意做成单文件、无构建步骤：下载下来 `python -m cloud_advisor.cli serve`
    就能用，不需要 npm / webpack。这个项目要的是「别人能跑起来」，
    不是一个需要先配好前端工具链的演示。
    """
    page = WEB_DIR / "index.html"
    if not page.exists():
        raise HTTPException(status_code=500, detail="界面文件缺失：web/index.html")
    return HTMLResponse(page.read_text(encoding="utf-8"))


def _overridden_query(request: ResearchRequest) -> ResearchQuery | None:
    """显式传入的约束覆盖模型解析结果。

    存在的意义是让"模型解析错了"可以绕过：用户/前端可以钉死预算与规格，
    不依赖那次 LLM 调用的运气。
    """
    if not request.constraints:
        return None
    from .models import Constraints

    constraints = Constraints()
    for key, value in request.constraints.items():
        if hasattr(constraints, key):
            setattr(constraints, key, value)
    from .synthesize import rule_parse

    base = rule_parse(request.query)
    base.constraints = constraints
    base.parsed_by = "manual"
    if request.providers:
        base.providers = request.providers
    return base


@app.get("/healthz")
async def healthz() -> dict:
    from .registry import registry

    return {
        "ok": True,
        "version": __version__,
        "llm_ready": advisor_config.llm_ready,
        "fetch_mode": advisor_config.fetch_mode,
        "providers": {
            spec.provider_id: {
                "enabled": spec.enabled,
                "products": sorted(spec.products),
            }
            for spec in registry.providers.values()
        },
    }


@app.post("/v1/clarify")
async def clarify_requirement(request: ClarifyRequest) -> dict:
    """研究前的澄清提问：复述理解 + 痛点提醒 + 带选项的追问。

    纯规则、毫秒级返回，不调模型、不联网。前端拿到后先让用户点选补齐
    预算/规格/网络/备份等关键项，再带着完整需求去 POST /v1/research。
    """
    from .advisor import clarify

    return clarify(request.query)


@app.post("/v1/research", response_model=ResearchAccepted, status_code=202)
async def create_research(request: ResearchRequest) -> ResearchAccepted:
    if request.fetch_mode and request.fetch_mode not in {"auto", "playwright", "http", "fixture"}:
        raise HTTPException(status_code=422, detail="fetch_mode 只能是 auto/playwright/http/fixture")
    job = jobs.create(request.query)

    # fixture 模式必须同时给出样本目录，否则编排层会直接报
    # "fixture 模式需要指定样本目录"，用户只看到一句研究未能开始。
    # 这里用与 CLI 相同的默认目录，避免两处行为不一致。
    fixture_dir = None
    if request.fetch_mode == "fixture":
        fixture_dir = str(Path(__file__).resolve().parent / "fixtures")

    options = ResearchOptions(
        providers=request.providers,
        fetch_mode=request.fetch_mode,
        fixture_dir=fixture_dir,
        use_llm=request.use_llm,
    )
    _running[job.job_id] = asyncio.create_task(
        _run_job(job, request, options, _overridden_query(request))
    )
    return ResearchAccepted(
        job_id=job.job_id,
        status="queued",
        stream_url=f"/v1/jobs/{job.job_id}/stream",
        status_url=f"/v1/jobs/{job.job_id}",
    )


async def _run_job(job: Job, request: ResearchRequest, options: ResearchOptions, query) -> None:
    job.status = "running"
    jobs.save(job)

    def progress(event: dict) -> None:
        # 每次进度都落存储：Redis 后端下另一个 worker 也要能看到
        jobs.append_event(job, event)

    try:
        run = await research(request.query, options=options, query=query, progress=progress)
        job.result = run.result.model_dump(mode="json")
        job.markdown = run.result.markdown
        job.status = "done"
    except Exception as exc:  # noqa: BLE001 - 任务失败要让调用方看到原因
        logger.exception("研究任务失败")
        job.error = f"{type(exc).__name__}: {exc}"
        job.status = "failed"
    finally:
        jobs.save(job)
        _running.pop(job.job_id, None)


@app.get("/v1/jobs/{job_id}")
async def get_job(job_id: str) -> dict:
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在或已过期")
    payload = job.snapshot()
    if job.result is not None:
        # page_text 已在 model_dump 时排除，不会把整页正文塞进响应
        payload["result"] = job.result
        payload["markdown"] = job.markdown
    return payload


@app.get("/v1/jobs/{job_id}/stream")
async def stream_job(job_id: str) -> StreamingResponse:
    """SSE。支持"晚订阅"：先回放已有事件，再持续推送，任务结束后关闭。

    注意循环里必须**每次重新读存储**，不能把开头的 job 对象一路用下去。
    内存后端下两者是同一个对象，看不出问题；Redis 后端下每次 get 都是
    新反序列化的副本，用旧对象会永远看到 queued 状态——
    表现为"任务其实早跑完了，前端却一直转圈到超时"。
    """
    if jobs.get(job_id) is None:
        raise HTTPException(status_code=404, detail="任务不存在或已过期")

    async def event_stream():
        cursor = 0
        idle = 0.0
        while True:
            job = jobs.get(job_id)
            if job is None:
                yield 'event: timeout\ndata: {"message":"任务已过期"}\n\n'
                return
            while cursor < len(job.events):
                event = job.events[cursor]
                cursor += 1
                yield f"event: progress\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
            if job.status in {"done", "failed"}:
                payload = {
                    "status": job.status,
                    "error": job.error,
                    "result": job.result,
                    "markdown": job.markdown,
                }
                yield f"event: final\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                return
            await asyncio.sleep(0.5)
            idle += 0.5
            if idle > 600:
                yield "event: timeout\ndata: {\"message\":\"研究超时\"}\n\n"
                return

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/v1/evidence/{evidence_id}")
async def get_evidence(evidence_id: str) -> dict:
    evidence = Store().get_evidence(evidence_id)
    if evidence is None:
        raise HTTPException(status_code=404, detail="证据不存在")
    return evidence.model_dump(mode="json")


@app.get("/v1/evidence/{evidence_id}/screenshot")
async def get_evidence_screenshot(evidence_id: str, kind: str = "full") -> Response:
    """直接返回截图二进制，让浏览器能打开看。

    为什么不只在 Markdown 里写本地路径：路径在别的机器上打不开，
    图片就变成一串文本。这个端点让截图有一个可被任何人访问的 URL，
    前提是他能访问这个服务。
    """
    evidence = Store().get_evidence(evidence_id)
    if evidence is None:
        raise HTTPException(status_code=404, detail="证据不存在")
    if kind not in {"full", "card"}:
        raise HTTPException(status_code=422, detail="kind 只能是 full 或 card")

    path_str = (
        evidence.screenshot_full_path if kind == "full" else evidence.screenshot_element_path
    )
    if not path_str:
        raise HTTPException(status_code=404, detail=f"该证据没有 {kind} 截图")
    path = Path(path_str)
    if not path.exists():
        raise HTTPException(status_code=404, detail="截图文件已丢失")

    media = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    return Response(
        content=path.read_bytes(),
        media_type=media,
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/v1/evidence/{evidence_id}/gallery")
async def get_evidence_gallery(evidence_id: str) -> Response:
    """单条证据的自包含 HTML（图片内嵌），浏览器直接打开就能看。"""
    from .export import to_evidence_gallery

    evidence = Store().get_evidence(evidence_id)
    if evidence is None:
        raise HTTPException(status_code=404, detail="证据不存在")
    html = to_evidence_gallery([evidence], title=f"证据 {evidence_id}")
    return Response(content=html, media_type="text/html; charset=utf-8")


@app.get("/v1/plans")
async def list_plans(limit: int = 100) -> dict:
    plans = Store().latest_plans(limit=min(max(limit, 1), 500))
    return {"count": len(plans), "plans": [plan.model_dump(mode="json") for plan in plans]}


@app.post("/v1/compare")
async def compare(request: CompareRequest) -> dict:
    """按 plan_id 取最近一次记录做同口径对比。

    这里不重新抓页面：对比是已有证据的重排，重新抓会让"同一个套餐两次对比
    价格不同"而无法解释是价格变了还是抓错了。
    """
    from .notice import build_notices
    from .scoring import score_plans
    from .synthesize import rule_parse

    store = Store()
    latest = {plan.plan_id: plan for plan in store.latest_plans(limit=500)}
    missing = [plan_id for plan_id in request.plan_ids if plan_id not in latest]
    if missing:
        raise HTTPException(status_code=404, detail=f"未找到套餐：{', '.join(missing)}")

    selected = [latest[plan_id] for plan_id in request.plan_ids]
    bundle = build_notices(selected, purchase_entry={})
    query = rule_parse(request.raw_query or "指定套餐对比")
    outcome = score_plans(selected, query.constraints, advisor_config.weights)
    return {
        "plans": [plan.model_dump(mode="json") for plan in selected],
        "notices": [notice.model_dump(mode="json") for notice in bundle.notices],
        "scores": {
            plan.plan_id: {"score": plan.score, "breakdown": plan.score_breakdown}
            for plan in selected
        },
        "weights": advisor_config.weights,
        "ranking": [plan.plan_id for plan in outcome.eligible],
    }


@app.post("/v1/export")
async def export_report(request: ExportRequest) -> Response:
    job = jobs.get(request.job_id)
    if job is None or job.result is None:
        raise HTTPException(status_code=404, detail="任务不存在或尚未产出结果")

    # 任务结果在存储里是纯 JSON（Redis 后端要求可序列化），
    # 导出时需要还原成模型对象，CSV/PDF 渲染依赖模型的字段结构。
    result = ResearchResult.model_validate(job.result)
    result.markdown = job.markdown
    if request.format == "markdown":
        return Response(
            content=result.markdown or result.model_dump_json(indent=2),
            media_type="text/markdown; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="cloud-server-{result.request_id}.md"'
            },
        )
    if request.format == "csv":
        return Response(
            content=to_csv(result),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="cloud-server-{result.request_id}.csv"'
            },
        )
    try:
        pdf = to_pdf(result)
    except RuntimeError as exc:
        raise HTTPException(status_code=501, detail=str(exc)) from exc
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="cloud-server-{result.request_id}.pdf"'
        },
    )


@app.get("/v1/audit")
async def audit_log(limit: int = 50) -> dict:
    """审计日志（设计文档 12.4）。只含核验与告知记录，不含密码/Cookie/支付信息。"""
    return {"entries": Store().audit_log(limit=min(max(limit, 1), 200))}


__all__ = ["app", "jobs"]
