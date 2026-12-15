# 说明：保留一行注释作为"牺牲层"，避免编辑工具误伤模块 docstring 首行。
"""任务存储：进程内 dict 与 Redis 两种后端。

为什么要抽象出来：一次研究要几十秒到几分钟，任务状态必须跨请求保留。
进程内 dict 在单 worker 下够用，但只要有第二个 worker（或 reload、
gunicorn 多进程、容器多副本），轮询请求就可能落到另一个进程上，
表现为"任务明明跑完了，查询却一直 404"。

Redis 后端解决这个问题，同时带来一个必须遵守的约束：
**任务状态必须是可序列化的纯数据**。原来 `Job` 上挂着 `asyncio.Task`，
这个对象无法跨进程传递——所以这里把 task 引用从数据模型里拿掉，
单独存在本进程的内存表里（只用于取消，不参与状态查询）。
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol

logger = logging.getLogger(__name__)

JOB_TTL_SECONDS = 3600


@dataclass
class Job:
    """任务状态。所有字段都可 JSON 序列化，Redis 与内存后端共用。"""

    job_id: str
    raw_query: str
    status: str = "queued"  # queued / running / done / failed
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    events: list[dict] = field(default_factory=list)
    result: dict | None = None
    markdown: str = ""
    error: str | None = None

    def snapshot(self) -> dict:
        from .models import now_cn

        return {
            "job_id": self.job_id,
            "status": self.status,
            "created_at": now_cn().isoformat() if self.created_at else None,
            "events": self.events,
            "error": self.error,
            "has_result": self.result is not None,
        }

    def to_json(self) -> str:
        return json.dumps(
            {
                "job_id": self.job_id,
                "raw_query": self.raw_query,
                "status": self.status,
                "created_at": self.created_at,
                "updated_at": self.updated_at,
                "events": self.events,
                "result": self.result,
                "markdown": self.markdown,
                "error": self.error,
            },
            ensure_ascii=False,
        )

    @classmethod
    def from_json(cls, payload: str) -> "Job":
        data = json.loads(payload)
        return cls(
            job_id=data["job_id"],
            raw_query=data.get("raw_query", ""),
            status=data.get("status", "queued"),
            created_at=data.get("created_at") or time.time(),
            updated_at=data.get("updated_at") or time.time(),
            events=data.get("events") or [],
            result=data.get("result"),
            markdown=data.get("markdown") or "",
            error=data.get("error"),
        )


class JobStore(Protocol):
    """任务表接口。新增后端只需要实现这四个方法。"""

    backend: str

    def create(self, raw_query: str) -> Job: ...

    def get(self, job_id: str) -> Job | None: ...

    def save(self, job: Job) -> None: ...

    def append_event(self, job: Job, event: dict) -> None: ...


class MemoryJobStore:
    """进程内实现。单 worker 部署、本地开发、CI 用这个。"""

    backend = "memory"

    def __init__(self, ttl_seconds: int = JOB_TTL_SECONDS) -> None:
        self._jobs: dict[str, Job] = {}
        self._ttl = ttl_seconds

    def create(self, raw_query: str) -> Job:
        job = Job(job_id=f"job_{uuid.uuid4().hex[:12]}", raw_query=raw_query)
        self._jobs[job.job_id] = job
        self._sweep()
        return job

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def save(self, job: Job) -> None:
        job.updated_at = time.time()
        self._jobs[job.job_id] = job

    def append_event(self, job: Job, event: dict) -> None:
        job.events.append(event)
        job.updated_at = time.time()
        self._jobs[job.job_id] = job

    def _sweep(self) -> None:
        cutoff = time.time() - self._ttl
        for job_id in [key for key, job in self._jobs.items() if job.updated_at < cutoff]:
            self._jobs.pop(job_id, None)


class RedisJobStore:
    """Redis 实现。多 worker / 多副本部署用这个。

    存储结构刻意简单：一个 key 存整份任务 JSON，靠 Redis 的 EXPIRE 做自动过期。
    没有拆成 hash + list，是因为任务体本身只有几十 KB（事件列表很短），
    而拆结构会把"一次状态更新"变成多个命令，失败时容易出现半更新的状态。
    """

    backend = "redis"

    def __init__(self, url: str, ttl_seconds: int = JOB_TTL_SECONDS, prefix: str = "cloud-server:job:") -> None:
        import redis

        self._client = redis.Redis.from_url(url, decode_responses=True)
        self._ttl = ttl_seconds
        self._prefix = prefix
        # 启动即验证连通性：宁可启动时报错，也不要等第一次请求才暴露
        self._client.ping()

    def _key(self, job_id: str) -> str:
        return f"{self._prefix}{job_id}"

    def create(self, raw_query: str) -> Job:
        job = Job(job_id=f"job_{uuid.uuid4().hex[:12]}", raw_query=raw_query)
        self.save(job)
        return job

    def get(self, job_id: str) -> Job | None:
        payload = self._client.get(self._key(job_id))
        if payload is None:
            return None
        try:
            return Job.from_json(payload)
        except (ValueError, KeyError):  # noqa: PERF203 - 损坏的记录当作不存在
            logger.warning("任务记录损坏，已忽略：%s", job_id)
            self._client.delete(self._key(job_id))
            return None

    def save(self, job: Job) -> None:
        job.updated_at = time.time()
        self._client.set(self._key(job.job_id), job.to_json(), ex=self._ttl)

    def append_event(self, job: Job, event: dict) -> None:
        job.events.append(event)
        # 事件列表只留最近 200 条：进度信息对用户有用，但没必要无限增长
        if len(job.events) > 200:
            job.events = job.events[-200:]
        self.save(job)


def build_job_store(url: str | None = None, *, ttl_seconds: int = JOB_TTL_SECONDS) -> Any:
    """按配置选择后端。Redis 连不上时**不静默降级**。

    为什么不在连不上时自动退回内存：多 worker 部署下悄悄退回内存，
    表现就是"偶尔查不到任务"，这种间歇性故障比启动失败难查一个数量级。
    所以只有显式没配 REDIS_URL 才用内存，配了但连不上就抛错。
    """
    if not url:
        return MemoryJobStore(ttl_seconds=ttl_seconds)
    store = RedisJobStore(url, ttl_seconds=ttl_seconds)
    logger.info("任务存储使用 Redis：%s", url.split("@")[-1])
    return store


__all__ = [
    "JOB_TTL_SECONDS",
    "Job",
    "JobStore",
    "MemoryJobStore",
    "RedisJobStore",
    "build_job_store",
]
