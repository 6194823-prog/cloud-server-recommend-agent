# 说明：保留一行注释作为"牺牲层"，避免编辑工具误伤模块 docstring 首行。
"""本项目自己的配置：只放云选型 Agent 真正需要的四个字段。

为什么不再依赖原来那个 app/config.py：那份配置属于另一个项目（AI 日报、
企业微信机器人、飞书对话），字段有六十多个，与云选型毫无关系。
把它一起搬过来会造成两个后果——读者以为这些机器人和选型有关，
以及任何一次密钥轮换都要同时改两个不相干的系统。

所以这里只保留实际用到的字段，键名与原项目保持一致，便于从旧环境迁移。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    """极简 .env 读取：不引入额外依赖，也不会覆盖已存在的环境变量。

    之所以不用 python-dotenv：这是一个可离线运行的工具，
    多一个依赖就多一个在 CI 和临时机器上装不上的理由。
    """
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


_load_dotenv(BASE_DIR / ".env")


def _env(key: str, default: str) -> str:
    value = os.getenv(key)
    return default if value is None or value.strip() == "" else value.strip()


def _env_float(key: str, default: float) -> float:
    try:
        return float(_env(key, str(default)))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    http_proxy: str
    kimi_api_key: str
    kimi_base_url: str
    kimi_model: str
    kimi_reasoning_effort: str
    kimi_effort_clarify: str
    kimi_timeout: float


def load_settings() -> Settings:
    return Settings(
        data_dir=BASE_DIR / _env("DATA_DIR", "data"),
        http_proxy=_env("PROXY_URL", "") or _env("HTTPS_PROXY", "") or _env("HTTP_PROXY", ""),
        kimi_api_key=_env("KIMI_API_KEY", ""),
        kimi_base_url=_env("KIMI_BASE_URL", "https://api.moonshot.cn/v1").rstrip("/"),
        kimi_model=_env("KIMI_MODEL", "kimi-k3.1-pro"),
        kimi_reasoning_effort=_env("KIMI_REASONING_EFFORT", "max"),
        kimi_effort_clarify=_env("KIMI_EFFORT_CLARIFY", "low"),
        kimi_timeout=_env_float("KIMI_TIMEOUT", 300),
    )


settings = load_settings()


__all__ = ["BASE_DIR", "Settings", "load_settings", "settings"]
