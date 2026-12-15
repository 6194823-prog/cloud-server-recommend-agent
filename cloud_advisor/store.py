"""证据库与套餐库。

用 SQLite 而不是纯 JSON 文件，理由是设计文档第 8 章那条容易被忽略的要求：
**页面改版后旧证据保留，不覆盖**。同一 URL 在不同日期会有多条证据，
纯文件按 URL 命名就会覆盖掉历史，评审问「上个月的价格依据呢」就答不上来。

证据 id 形如 `ev_20261213_143000_tencent_a1b2c3`，天然按时间排序。
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterable, Iterator

from .models import Evidence, Notice, PlanRecord, now_cn

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS evidence (
    evidence_id   TEXT PRIMARY KEY,
    provider      TEXT NOT NULL,
    product_family TEXT NOT NULL,
    source_url    TEXT NOT NULL,
    final_url     TEXT NOT NULL,
    fetched_at    TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    payload       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_evidence_provider ON evidence(provider, fetched_at);

CREATE TABLE IF NOT EXISTS plans (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id    TEXT NOT NULL,
    provider   TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    payload    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_plans_plan ON plans(plan_id, fetched_at);

CREATE TABLE IF NOT EXISTS notices (
    notice_id  TEXT PRIMARY KEY,
    type       TEXT NOT NULL,
    created_at TEXT NOT NULL,
    payload    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            TEXT NOT NULL,
    request_id    TEXT NOT NULL,
    provider      TEXT NOT NULL,
    url           TEXT NOT NULL,
    used_authorized_session INTEGER NOT NULL DEFAULT 0,
    notice_ids    TEXT NOT NULL DEFAULT '[]',
    unverified_fields TEXT NOT NULL DEFAULT '[]'
);

-- 页面级结果缓存：同一 URL 在 TTL 内直接复用「已抽好的套餐 + 证据」，
-- 跳过浏览器渲染和一次 LLM 抽取调用。这是重复研究最主要的耗时来源。
CREATE TABLE IF NOT EXISTS page_cache (
    cache_key  TEXT PRIMARY KEY,
    provider   TEXT NOT NULL,
    url        TEXT NOT NULL,
    page_hash  TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    payload    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_page_cache_provider ON page_cache(provider, url);
"""


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def make_evidence_id(provider: str, url: str, fetched_at: datetime) -> str:
    digest = sha256_text(f"{provider}|{url}|{fetched_at.isoformat()}")[:6]
    return f"ev_{fetched_at.strftime('%Y%m%d_%H%M%S')}_{provider}_{digest}"


class Store:
    def __init__(self, db_path: Path | None = None, evidence_dir: Path | None = None) -> None:
        from .config import advisor_config

        self.cfg = advisor_config
        self.db_path = db_path or self.cfg.db_path
        self.evidence_dir = evidence_dir or self.cfg.evidence_dir
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        try:
            conn.row_factory = sqlite3.Row
            yield conn
            conn.commit()
        finally:
            conn.close()

    # ---------------- 证据 ----------------

    def save_evidence(self, evidence: Evidence, *, html: str = "", screenshot: bytes | None = None,
                      screenshot_element: bytes | None = None) -> Evidence:
        """落库 + 把 HTML/截图写成独立文件。文件路径回填到 Evidence 里。"""
        day_dir = self.evidence_dir / evidence.fetched_at.strftime("%Y%m%d")
        day_dir.mkdir(parents=True, exist_ok=True)

        if html:
            html_path = day_dir / f"{evidence.evidence_id}.html"
            html_path.write_text(html, encoding="utf-8")
            evidence.html_snapshot_path = str(html_path)

        if screenshot and self.cfg.keep_screenshots:
            shot_path = day_dir / f"{evidence.evidence_id}-full.png"
            shot_path.write_bytes(screenshot)
            evidence.screenshot_full_path = str(shot_path)

        if screenshot_element and self.cfg.keep_screenshots:
            shot_path = day_dir / f"{evidence.evidence_id}-card.png"
            shot_path.write_bytes(screenshot_element)
            evidence.screenshot_element_path = str(shot_path)

        payload = evidence.model_dump(mode="json")
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO evidence "
                "(evidence_id, provider, product_family, source_url, final_url, fetched_at, created_at, payload) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    evidence.evidence_id,
                    evidence.provider,
                    evidence.product_family,
                    evidence.requested_url,
                    evidence.final_url,
                    evidence.fetched_at.isoformat(),
                    now_cn().isoformat(),
                    json.dumps(payload, ensure_ascii=False),
                ),
            )
        return evidence

    def get_evidence(self, evidence_id: str) -> Evidence | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload FROM evidence WHERE evidence_id = ?", (evidence_id,)
            ).fetchone()
        if not row:
            return None
        return Evidence.model_validate(json.loads(row["payload"]))

    def recent_evidence(self, limit: int = 50) -> list[Evidence]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT payload FROM evidence ORDER BY fetched_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [Evidence.model_validate(json.loads(row["payload"])) for row in rows]

    # ---------------- 套餐 ----------------

    def save_plans(self, plans: Iterable[PlanRecord]) -> int:
        rows = [
            (
                plan.plan_id,
                plan.provider,
                plan.fetched_at.isoformat(),
                json.dumps(plan.model_dump(mode="json"), ensure_ascii=False),
            )
            for plan in plans
        ]
        if not rows:
            return 0
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO plans (plan_id, provider, fetched_at, payload) VALUES (?, ?, ?, ?)",
                rows,
            )
        return len(rows)

    def latest_plans(self, limit: int = 200) -> list[PlanRecord]:
        """每个 plan_id 只取最新一条——价格会变，但历史不能丢，只是不进默认视图。"""
        sql = (
            "SELECT payload FROM plans WHERE (plan_id, fetched_at) IN "
            "(SELECT plan_id, MAX(fetched_at) FROM plans GROUP BY plan_id) "
            "ORDER BY fetched_at DESC LIMIT ?"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, (limit,)).fetchall()
        return [PlanRecord.model_validate(json.loads(row["payload"])) for row in rows]

    # ---------------- 告知 ----------------

    def save_notices(self, notices: Iterable[Notice]) -> int:
        rows = [
            (
                notice.notice_id,
                notice.type,
                now_cn().isoformat(),
                json.dumps(notice.model_dump(mode="json"), ensure_ascii=False),
            )
            for notice in notices
        ]
        if not rows:
            return 0
        with self._connect() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO notices (notice_id, type, created_at, payload) "
                "VALUES (?, ?, ?, ?)",
                rows,
            )
        return len(rows)

    # ---------------- 审计（设计文档 12.4）----------------

    def audit(
        self,
        *,
        request_id: str,
        provider: str,
        url: str,
        used_authorized_session: bool,
        notice_ids: list[str],
        unverified_fields: list[str],
    ) -> None:
        """只记录「谁在什么时候核验了什么、告知了哪些未核验项」。
        按 12.4 要求，绝不落密码、Cookie、支付信息——这里连 header 都不存。"""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO audit (ts, request_id, provider, url, used_authorized_session, "
                "notice_ids, unverified_fields) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    now_cn().isoformat(),
                    request_id,
                    provider,
                    url,
                    int(used_authorized_session),
                    json.dumps(notice_ids, ensure_ascii=False),
                    json.dumps(unverified_fields, ensure_ascii=False),
                ),
            )

    def audit_log(self, limit: int = 50) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    # ---------------- 页面结果缓存 ----------------

    @staticmethod
    def _cache_key(provider: str, url: str) -> str:
        return sha256_text(f"{provider}|{url}")[:32]

    def save_page_cache(
        self,
        *,
        provider: str,
        url: str,
        page_hash: str,
        fetched_at: datetime,
        evidence: dict,
        plans: list[dict],
        gate: str | None,
    ) -> None:
        """存「这一页抽出来的东西」，不存原文正文。

        存正文会让缓存表迅速膨胀到几百 MB，而正文的用途只有锚定校验——
        那是抽取时的事，命中缓存时已经校验过了。
        """
        payload = {"evidence": evidence, "plans": plans, "gate": gate}
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO page_cache "
                "(cache_key, provider, url, page_hash, fetched_at, payload) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    self._cache_key(provider, url),
                    provider,
                    url,
                    page_hash,
                    fetched_at.isoformat(),
                    json.dumps(payload, ensure_ascii=False),
                ),
            )

    def get_page_cache(
        self, *, provider: str, url: str, ttl_hours: int
    ) -> dict | None:
        """取 TTL 内的缓存。过期不删：历史留着，但不再作为默认结果返回——
        「页面改版后旧证据保留」这条要求对缓存同样成立。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload, fetched_at FROM page_cache WHERE cache_key = ?",
                (self._cache_key(provider, url),),
            ).fetchone()
        if row is None:
            return None
        fetched_at = datetime.fromisoformat(row["fetched_at"])
        age_hours = (now_cn() - fetched_at).total_seconds() / 3600
        if age_hours > ttl_hours:
            return None
        payload = json.loads(row["payload"])
        payload["age_hours"] = round(age_hours, 2)
        return payload


__all__ = ["Store", "make_evidence_id", "sha256_text"]
