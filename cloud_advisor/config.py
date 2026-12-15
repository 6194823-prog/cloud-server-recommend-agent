"""云服务器 Agent 的配置。

只放本模块特有的旋钮；API Key、模型名、超时、代理这些复用 `app.config.settings`，
避免同一个密钥在两个地方各配一份（那是最容易配错、也最容易泄漏的形态）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from .settings import BASE_DIR, settings


def _env(key: str, default: str) -> str:
    value = os.getenv(key)
    return default if value is None or value.strip() == "" else value.strip()


def _env_float(key: str, default: float) -> float:
    try:
        return float(_env(key, str(default)))
    except ValueError:
        return default


def _env_int(key: str, default: int) -> int:
    try:
        return int(_env(key, str(default)))
    except ValueError:
        return default


def _env_bool(key: str, default: bool) -> bool:
    return _env(key, "true" if default else "false").lower() in {"1", "true", "yes", "on"}


# 默认权重：来自设计文档 10.1 节。用户可以覆盖，覆盖后仍然写进报告里，
# 否则「为什么这家排第一」会变成一个无法复现的黑盒结论。
DEFAULT_WEIGHTS: dict[str, float] = {
    "cost": 0.35,
    "perf": 0.20,
    "network": 0.20,
    "storage": 0.10,
    "sla": 0.10,
    "elasticity": 0.05,
}

WEIGHT_LABELS: dict[str, str] = {
    "cost": "12 个月成本",
    "perf": "CPU/内存性价比",
    "network": "网络与流量",
    "storage": "存储",
    "sla": "SLA/可用性",
    "elasticity": "弹性与迁移能力",
}


@dataclass(frozen=True)
class AdvisorConfig:
    data_dir: Path
    # 抓取
    fetch_mode: str  # auto / playwright / http / fixture
    max_pages_per_provider: int
    max_concurrency: int
    nav_timeout_ms: int
    viewport_width: int
    viewport_height: int
    locale: str
    user_agent: str
    # 抽取
    page_text_limit: int
    max_plans_per_page: int
    # 时效
    evidence_ttl_hours: int
    # 缓存（同一页面在 TTL 内直接复用已抽好的结果，跳过抓取与 LLM 抽取）
    use_page_cache: bool
    page_cache_ttl_hours: int
    # 评分
    weights: dict[str, float]
    top_n: int
    # 存储
    keep_screenshots: bool

    @property
    def evidence_dir(self) -> Path:
        return self.data_dir / "evidence"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "cloud_advisor.sqlite3"

    @property
    def registry_path(self) -> Path:
        return BASE_DIR / "config" / "cloud_sources.yaml"

    @property
    def llm_ready(self) -> bool:
        return bool(settings.kimi_api_key)


def load_config() -> AdvisorConfig:
    raw_weights = {}
    override = _env("CLOUD_ADVISOR_WEIGHTS", "")
    for pair in override.split(","):
        if "=" not in pair:
            continue
        name, _, value = pair.partition("=")
        try:
            raw_weights[name.strip()] = float(value)
        except ValueError:
            continue
    weights = {**DEFAULT_WEIGHTS, **raw_weights}
    total = sum(weights.values())
    if total > 0:
        weights = {key: round(value / total, 4) for key, value in weights.items()}

    return AdvisorConfig(
        data_dir=settings.data_dir / "cloud_advisor",
        # 默认 auto：有 Playwright 就用浏览器（能等到动态价格卡片、能截图），
        # 没有就退回 HTTP。退回是常态而非例外——缺浏览器不该让整个 Agent 停摆。
        fetch_mode=_env("CLOUD_ADVISOR_FETCH_MODE", "auto").lower(),
        max_pages_per_provider=_env_int("CLOUD_ADVISOR_MAX_PAGES", 6),
        # 并发默认 6：浏览器抓取瓶颈在网络等待，不是 CPU。
        # 但别无限开——同一家官网并发过高会被风控限速，反而更慢。
        max_concurrency=max(1, _env_int("CLOUD_ADVISOR_CONCURRENCY", 6)),
        nav_timeout_ms=_env_int("CLOUD_ADVISOR_NAV_TIMEOUT_MS", 45000),
        viewport_width=_env_int("CLOUD_ADVISOR_VIEWPORT_W", 1440),
        viewport_height=_env_int("CLOUD_ADVISOR_VIEWPORT_H", 1200),
        locale=_env("CLOUD_ADVISOR_LOCALE", "zh-CN"),
        user_agent=_env(
            "CLOUD_ADVISOR_UA",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        ),
        page_text_limit=_env_int("CLOUD_ADVISOR_PAGE_TEXT_LIMIT", 60000),
        max_plans_per_page=_env_int("CLOUD_ADVISOR_MAX_PLANS_PER_PAGE", 30),
        evidence_ttl_hours=_env_int("CLOUD_ADVISOR_EVIDENCE_TTL_HOURS", 168),
        use_page_cache=_env_bool("CLOUD_ADVISOR_USE_CACHE", True),
        page_cache_ttl_hours=_env_int("CLOUD_ADVISOR_CACHE_TTL_HOURS", 12),
        weights=weights,
        top_n=_env_int("CLOUD_ADVISOR_TOP_N", 3),
        keep_screenshots=_env_bool("CLOUD_ADVISOR_KEEP_SCREENSHOTS", True),
    )


advisor_config = load_config()


__all__ = [
    "AdvisorConfig",
    "DEFAULT_WEIGHTS",
    "WEIGHT_LABELS",
    "advisor_config",
    "load_config",
]
