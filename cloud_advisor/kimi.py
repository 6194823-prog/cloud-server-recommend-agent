"""Kimi（Moonshot）客户端封装。

Moonshot 的接口兼容 OpenAI 协议，所以直接用 openai SDK 指过去即可。
封装解决四件事：

1. **流式调用**。这是必须的，不是优化：`reasoning_effort="max"` 时模型单次要推理
   几分钟，非流式请求会一直没有任何字节返回，直接撞上读超时（实测第一次跑就是
   300 秒超时后重试）。流式每收到一个 chunk 就刷新超时，所以慢响应不会被打断。
2. **分阶段推理强度**。澄清段只是判断「信息够不够」，用 max 是白等几分钟；
   生成段要长链推理才用 max。
3. **JSON 清洗**。模型经常把 JSON 包在 ```json 围栏里，或者前后多说一句话，
   直接 json.loads 会失败。
4. **用量统计**。PRD 生成是多轮调用，成本要能说清楚。
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field

from openai import AsyncOpenAI, OpenAI

from .settings import settings

logger = logging.getLogger(__name__)

FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)

# 429/5xx 是临时故障，值得重试；其余错误立刻上抛
RETRYABLE_MARKERS = ("429", "500", "502", "503", "504", "timeout", "connection")


class KimiError(RuntimeError):
    """Kimi 调用失败。带上是哪一步失败，方便直接告诉用户。"""


@dataclass
class Usage:
    """累计用量。"""

    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    elapsed_ms: int = 0
    stages: list[str] = field(default_factory=list)

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def add(self, other: "Usage") -> None:
        self.calls += other.calls
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.reasoning_tokens += other.reasoning_tokens
        self.elapsed_ms += other.elapsed_ms
        self.stages.extend(other.stages)

    def describe(self) -> str:
        parts = [f"{self.total_tokens} tokens"]
        if self.reasoning_tokens:
            parts.append(f"含推理 {self.reasoning_tokens}")
        parts.append(f"{self.calls} 次调用")
        parts.append(f"{self.elapsed_ms / 1000:.0f}s")
        return " · ".join(parts)


def _extract_json(text: str) -> dict:
    """从模型输出里抠出 JSON 对象。

    模型有三种常见坏习惯：包 ```json 围栏、前面加一句「好的，这是结果」、
    结尾跟一段解释。这里逐个处理，最后才交给 json.loads。
    """
    cleaned = FENCE_RE.sub("", (text or "").strip())
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise KimiError(f"模型输出不含 JSON 对象：{cleaned[:200]}")
    snippet = cleaned[start : end + 1]
    try:
        return json.loads(snippet)
    except json.JSONDecodeError as exc:
        raise KimiError(f"JSON 解析失败（{exc.msg}）：{snippet[:200]}") from exc


def _should_retry(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(marker in message for marker in RETRYABLE_MARKERS)


def _usage_from(raw, elapsed_ms: int, stage: str) -> Usage:
    usage = Usage(calls=1, elapsed_ms=elapsed_ms)
    if raw is not None:
        usage.prompt_tokens = int(getattr(raw, "prompt_tokens", 0) or 0)
        usage.completion_tokens = int(getattr(raw, "completion_tokens", 0) or 0)
        details = getattr(raw, "completion_tokens_details", None)
        if details is not None:
            usage.reasoning_tokens = int(getattr(details, "reasoning_tokens", 0) or 0)
    if stage:
        usage.stages.append(stage)
    return usage


class _Base:
    """同步/异步共用的参数装配。"""

    def __init__(
        self,
        api_key: str | None,
        base_url: str | None,
        model: str | None,
        reasoning_effort: str | None,
        timeout: float | None,
        attempts: int,
    ) -> None:
        key = api_key or settings.kimi_api_key
        if not key:
            raise KimiError("未配置 KIMI_API_KEY，无法调用模型")
        self.api_key = key
        self.base_url = base_url or settings.kimi_base_url
        self.model = model or settings.kimi_model
        self.reasoning_effort = reasoning_effort or settings.kimi_reasoning_effort
        self.timeout = timeout or settings.kimi_timeout
        self.attempts = attempts
        self._effort_style = "kwarg"

    def _payload(self, messages: list[dict], effort: str | None, **kwargs) -> dict:
        payload: dict = {"model": self.model, "messages": messages, "stream": True, **kwargs}
        # 流式要显式要 usage，否则最后一个 chunk 里没有它
        payload.setdefault("stream_options", {"include_usage": True})
        effort = effort or self.reasoning_effort
        if effort:
            if self._effort_style == "kwarg":
                payload["reasoning_effort"] = effort
            else:
                payload.setdefault("extra_body", {})["reasoning_effort"] = effort
        return payload

    def _switch_effort_style(self) -> None:
        logger.info("SDK 不接受 reasoning_effort 参数，改用 extra_body")
        self._effort_style = "header"


class KimiClient(_Base):
    """同步调用。本地脚本与自检用。"""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        timeout: float | None = None,
        attempts: int = 2,
    ) -> None:
        super().__init__(api_key, base_url, model, reasoning_effort, timeout, attempts)
        self._client = OpenAI(api_key=self.api_key, base_url=self.base_url, timeout=self.timeout)

    def chat(
        self,
        messages: list[dict],
        stage: str = "",
        effort: str | None = None,
        on_chunk=None,
        **kwargs,
    ) -> tuple[str, Usage]:
        """发一次对话（流式），返回（正文，本次用量）。

        on_chunk 收到每个增量文本片段，可用于在飞书/企微里刷新进度。
        """
        last_error: Exception | None = None
        for attempt in range(self.attempts):
            started = time.time()
            try:
                stream = self._client.chat.completions.create(
                    **self._payload(messages, effort, **kwargs)
                )
            except TypeError as exc:
                if self._effort_style == "kwarg" and "reasoning_effort" in str(exc):
                    self._switch_effort_style()
                    continue
                raise KimiError(f"调用失败：{exc}") from exc
            except Exception as exc:
                last_error = exc
                if attempt < self.attempts - 1 and _should_retry(exc):
                    wait = 2**attempt
                    logger.warning("第 %s 次调用失败（%s），%ss 后重试", attempt + 1, exc, wait)
                    time.sleep(wait)
                    continue
                raise KimiError(f"调用失败：{type(exc).__name__}: {exc}") from exc

            pieces: list[str] = []
            raw_usage = None
            try:
                for chunk in stream:
                    if getattr(chunk, "usage", None):
                        raw_usage = chunk.usage
                    for choice in chunk.choices or []:
                        delta = getattr(choice, "delta", None)
                        text = getattr(delta, "content", None) if delta else None
                        if text:
                            pieces.append(text)
                            if on_chunk:
                                on_chunk(text)
            except Exception as exc:
                raise KimiError(f"流式读取中断：{type(exc).__name__}: {exc}") from exc

            content = "".join(pieces)
            if not content.strip():
                raise KimiError("模型返回了空内容")
            return content, _usage_from(raw_usage, int((time.time() - started) * 1000), stage)
        raise KimiError(f"重试 {self.attempts} 次仍失败：{last_error}")

    def chat_json(
        self, messages: list[dict], stage: str = "", effort: str | None = None, **kwargs
    ) -> tuple[dict, Usage]:
        text, usage = self.chat(messages, stage=stage, effort=effort, **kwargs)
        return _extract_json(text), usage


class AsyncKimiClient(_Base):
    """异步调用。机器人跑在事件循环里，同步调用会卡住心跳。"""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        timeout: float | None = None,
        attempts: int = 2,
    ) -> None:
        super().__init__(api_key, base_url, model, reasoning_effort, timeout, attempts)
        self._client = AsyncOpenAI(
            api_key=self.api_key, base_url=self.base_url, timeout=self.timeout
        )

    async def chat(
        self,
        messages: list[dict],
        stage: str = "",
        effort: str | None = None,
        on_chunk=None,
        **kwargs,
    ) -> tuple[str, Usage]:
        import asyncio

        last_error: Exception | None = None
        for attempt in range(self.attempts):
            started = time.time()
            try:
                stream = await self._client.chat.completions.create(
                    **self._payload(messages, effort, **kwargs)
                )
            except TypeError as exc:
                if self._effort_style == "kwarg" and "reasoning_effort" in str(exc):
                    self._switch_effort_style()
                    continue
                raise KimiError(f"调用失败：{exc}") from exc
            except Exception as exc:
                last_error = exc
                if attempt < self.attempts - 1 and _should_retry(exc):
                    wait = 2**attempt
                    logger.warning("第 %s 次调用失败（%s），%ss 后重试", attempt + 1, exc, wait)
                    await asyncio.sleep(wait)
                    continue
                raise KimiError(f"调用失败：{type(exc).__name__}: {exc}") from exc

            pieces: list[str] = []
            raw_usage = None
            try:
                async for chunk in stream:
                    if getattr(chunk, "usage", None):
                        raw_usage = chunk.usage
                    for choice in chunk.choices or []:
                        delta = getattr(choice, "delta", None)
                        text = getattr(delta, "content", None) if delta else None
                        if text:
                            pieces.append(text)
                            if on_chunk:
                                on_chunk(text)
            except Exception as exc:
                raise KimiError(f"流式读取中断：{type(exc).__name__}: {exc}") from exc

            content = "".join(pieces)
            if not content.strip():
                raise KimiError("模型返回了空内容")
            return content, _usage_from(raw_usage, int((time.time() - started) * 1000), stage)
        raise KimiError(f"重试 {self.attempts} 次仍失败：{last_error}")

    async def chat_json(
        self, messages: list[dict], stage: str = "", effort: str | None = None, **kwargs
    ) -> tuple[dict, Usage]:
        text, usage = await self.chat(messages, stage=stage, effort=effort, **kwargs)
        return _extract_json(text), usage


__all__ = ["KimiClient", "AsyncKimiClient", "KimiError", "Usage", "_extract_json"]
