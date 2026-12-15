"""抓取层：浏览器 worker + HTTP 兜底 + 页面闸门识别。

为什么必须有 HTTP 兜底：Playwright 要装浏览器二进制（几百 MB），
在 CI、临时机器、他人复现环境里大概率没有。缺浏览器就整个 Agent 报错退出，
是不可接受的降级策略——价格文档页大多是服务器渲染的静态 HTML，httpx 拿得到。

两种抓取器共享同一套「闸门识别」（登录墙 / 询价中 / 更新时间），
否则同一页面用不同抓法会得到不同 verification_status，那就没法审了。
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx

from .settings import settings
from .config import advisor_config
from .models import FetcherKind, now_cn
from .security import looks_like_login_url, normalize_url

logger = logging.getLogger(__name__)

# 登录墙文字特征。只取「明确的登录提示」，不用「登录」两个字——
# 顶栏永远有「登录」按钮，用它判断会把每个正常页面都标成需要登录。
LOGIN_WALL_PATTERNS = (
    re.compile(r"请(先)?登录(后)?(查看|访问|继续)"),
    re.compile(r"登录后(可|才能|即可)(查看|获取)"),
    re.compile(r"账号登录.*(查看|获取)价格"),
    re.compile(r"sign\s*in\s+to\s+(view|see)\s+(the\s+)?pric", re.I),
    re.compile(r"please\s+log\s*in", re.I),
    # 火山引擎定价页的措辞：页面本身能打开，但价格要登录后才准确。
    # 不识别这一句，整站就会表现为"抓取成功但 0 条套餐"的沉默失败——
    # 而真相是"厂商把价格放在登录后"，这必须变成一条告知而不是空白。
    re.compile(r"未登录状态.{0,40}(价格|报价)"),
    re.compile(r"(获取|查看).{0,12}更准确的价格"),
    re.compile(r"登录.{0,10}(查看|获取).{0,10}(准确|实际|最终)?价格"),
)

# 询价中 / 价格不公开
PRICE_ON_REQUEST_PATTERNS = (
    re.compile(r"询价中"),
    re.compile(r"价格(待)?(咨询|询价)"),
    re.compile(r"请(联系|咨询)(商务|销售|客服)(获取|了解)价格"),
    re.compile(r"contact\s+(sales|us)\s+for\s+pricing", re.I),
)

# 文档更新时间：官方帮助文档基本都有，取到就能填 doc_updated_at
DOC_UPDATED_PATTERNS = (
    re.compile(r"(?:最近)?(?:更新|修改)时间[：:]\s*(\d{4}[-/年]\d{1,2}[-/月]\d{1,2})"),
    re.compile(r"更新于[：:]\s*(\d{4}[-/年]\d{1,2}[-/月]\d{1,2})"),
    re.compile(r"(?:last\s+updated|updated)[：: ]\s*(\d{4}-\d{2}-\d{2})", re.I),
)

_PRICE_TOKEN = re.compile(r"(?:[¥￥]\s*\d|\d+(?:\.\d+)?\s*(?:元|/月|/年|每月|每年))")

NOISE_SELECTORS_HINT = ("script", "style", "noscript", "svg", "iframe")

# 局部截图（价格卡片）的候选选择器。
# 只盯 table/price/card 三个太窄；只取"第一个匹配"更糟——页面上第一个
# [class*=card] 常常是个图标容器，截出来 95x36 的色块。
CARD_SELECTORS = (
    "table",
    "[class*=price]",
    "[class*=Price]",
    "[class*=card]",
    "[class*=Card]",
    "[class*=goods]",
    "[class*=Goods]",
    "[class*=plan]",
    "[class*=Plan]",
    "[class*=spec]",
    "[class*=Spec]",
    "[class*=product]",
    "[class*=Product]",
    "[class*=item]",
    "[class*=Item]",
    "section",
)

# 小于这个尺寸的局部截图人眼无法辨认内容，宁可不存。
# 存一张 95x36 的色块比不存更糟：报告看起来"证据齐全"，实际什么都证明不了。
# 面积和长宽两个门槛都要，只看面积会放过"100×800"这种细长条——它面积够大但读不出表。
CARD_MIN_AREA = 320 * 120
CARD_MIN_WIDTH = 240
CARD_MIN_HEIGHT = 90
# 大于这个尺寸就不是"局部"了，退化成整页截图，失去"聚焦价格卡片"的意义。
CARD_MAX_AREA = 1600 * 1400

# 前端渲染的空壳页：HTML 不小，但正文几乎为空。
# 腾讯云/Aliyun 的文档页在无 JS、无 Cookie 时就是这种形态——不识别出来，
# 就会表现为"抓取成功但抽不到任何套餐"，看日志的人会以为是抽取器坏了。
SHELL_HTML_MIN_BYTES = 5000
SHELL_TEXT_MIN_CHARS = 200


class FetchError(RuntimeError):
    """抓取失败。带上原因，编排器据此只降级当前平台。"""


@dataclass
class PageCapture:
    """一次页面抓取的完整产物。Evidence 由它派生。"""

    requested_url: str
    final_url: str
    html: str
    text: str
    title: str = ""
    screenshot_full: bytes | None = None
    screenshot_element: bytes | None = None
    fetcher: FetcherKind = "http"
    doc_updated_at: str | None = None
    login_wall_detected: bool = False
    price_on_request_detected: bool = False
    viewport: str = ""
    locale: str = "zh-CN"
    fetched_at: datetime = field(default_factory=now_cn)
    tables: list[list[list[str]]] = field(default_factory=list)
    # 页面 h1 文本：标题不可用时的兜底（比如百度价格计算器页标题是
    # 「价格计算器-百度智能云」，但 h1 写着「云服务器-定价」）。
    headings: list[str] = field(default_factory=list)

    @property
    def price_tokens(self) -> list[str]:
        return _PRICE_TOKEN.findall(self.text)


def detect_doc_updated_at(text: str) -> str | None:
    for pattern in DOC_UPDATED_PATTERNS:
        match = pattern.search(text)
        if match:
            return match.group(1).replace("年", "-").replace("月", "-").replace("日", "").replace("/", "-")
    return None


PRICE_AMOUNT = re.compile(
    r"[¥￥]\s*[0-9]+(?:\.[0-9]+)?"
    r"|[0-9]+(?:\.[0-9]+)?\s*元(?:\s*/\s*(?:月|年|小时|天|核|GB|Mbps))?"
)


def has_visible_price(text: str) -> bool:
    """页面上是否存在可锚定的公开金额。

    为什么需要它：火山引擎的 ECS 产品页正文两万多字，但**没有任何金额**——
    它的价格只在交互式价格计算器里，需要选规格算出来。
    这类页面"抓取成功、抽出 0 条"是正确的，不是抽取器坏了。
    报告必须把"页面没有公开价格"和"抽取失败"分开说，否则等于把厂商的商业策略
    报成我们的技术缺陷。
    """
    return bool(PRICE_AMOUNT.search(text or ""))


def detect_gates(text: str, final_url: str) -> tuple[bool, bool]:
    """返回 (是否需要登录, 是否询价中)。

    URL 命中登录路径也算——有些站直接把价格页 302 到 passport，
    落地页看起来正常但 URL 已经说明问题了。

    「询价中」这个判定要和"页面上有正常价格"互斥：阿里云产品页里
    "价格咨询"这类措辞出现在客服区，如果只看关键字，整页套餐都会被标成
    询价中，用户就永远看不到公开标价——那是另一种形式的信息丢失。
    """
    login = looks_like_login_url(final_url) or any(
        pattern.search(text) for pattern in LOGIN_WALL_PATTERNS
    )
    has_public_price = bool(_PRICE_TOKEN.search(text))
    on_request = not has_public_price and any(
        pattern.search(text) for pattern in PRICE_ON_REQUEST_PATTERNS
    )
    return login, on_request


def is_empty_shell(html: str, text: str, tables=None) -> bool:
    """判断抓到的页面是不是前端渲染的空壳。

    判据刻意保守：HTML 够大但正文极小，**且没抽到任何表格**。
    「没抽到表格」这个条件很关键：华为云的价格计算器正文只有一百多字，
    但页面里明明有 4 个表格——只看正文长度会把这份可用证据判成空壳丢掉。
    HTML 小且正文也小的是正常精简页（例如纯跳转页），也不该误判。
    """
    if tables:
        return False
    return len(html) >= SHELL_HTML_MIN_BYTES and len(text.strip()) < SHELL_TEXT_MIN_CHARS


def _html_headings(html: str) -> list[str]:
    """页面 h1 文本。标题不可用时的兜底来源（例如百度价格计算器页标题是
    「价格计算器-百度智能云」，而 h1 才是「云服务器-定价」）。"""
    try:
        from bs4 import BeautifulSoup
    except ImportError:  # pragma: no cover
        return []
    soup = BeautifulSoup(html, "html.parser")
    out: list[str] = []
    for tag in soup.find_all("h1"):
        text = tag.get_text(" ", strip=True)
        if text:
            out.append(text[:120])
    return out[:3]


def _html_to_text_and_tables(html: str) -> tuple[str, str, list[list[list[str]]]]:
    """用 bs4 抽标题、正文与表格。

    bs4 是硬依赖里最轻的一个（requirements 已有）；没有它就退回正则粗抽，
    但绝不因为「解析库缺失」直接失败。
    """
    try:
        from bs4 import BeautifulSoup
    except ImportError:  # pragma: no cover - 正常环境都有
        text = re.sub(r"<[^>]+>", " ", html)
        return "", re.sub(r"\s+", " ", text).strip(), []

    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(strip=True) if soup.title else ""

    tables: list[list[list[str]]] = []
    for table in soup.find_all("table"):
        rows: list[list[str]] = []
        for tr in table.find_all("tr"):
            cells = [cell.get_text(" ", strip=True) for cell in tr.find_all(["th", "td"])]
            if any(cells):
                rows.append(cells)
        if rows:
            tables.append(rows)

    for tag in soup(list(NOISE_SELECTORS_HINT)):
        tag.decompose()

    text = soup.get_text("\n", strip=True)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return title, text, tables


def _proxy() -> str | None:
    return settings.http_proxy or None


class BaseFetcher:
    kind: FetcherKind = "http"

    async def capture(self, url: str) -> PageCapture:  # pragma: no cover - 抽象
        raise NotImplementedError

    async def aclose(self) -> None:
        """释放资源。默认无操作；持有浏览器这类长连接资源的抓取器覆盖它。

        编排层在 finally 里统一调用，所以"忘记关浏览器"这件事在结构上不会发生——
        否则进程会挂着 Chrome 不退，下一次运行还会撞 profile 锁。
        """
        return None


class HttpFetcher(BaseFetcher):
    """静态 HTTP 抓取。拿不到截图，Evidence 里会如实留空而不是放占位图。"""

    kind: FetcherKind = "http"

    async def capture(self, url: str) -> PageCapture:
        headers = {
            "User-Agent": advisor_config.user_agent,
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Accept": "text/html,application/xhtml+xml",
        }
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(30.0, connect=10.0),
                follow_redirects=True,
                proxy=_proxy(),
                headers=headers,
            ) as client:
                response = await client.get(normalize_url(url))
        except httpx.HTTPError as exc:
            raise FetchError(f"HTTP 抓取失败：{type(exc).__name__}: {exc}") from exc

        if response.status_code >= 400:
            raise FetchError(f"HTTP {response.status_code}：{url}")

        html = response.text
        title, text, tables = _html_to_text_and_tables(html)
        if is_empty_shell(html, text, tables):
            # 报错而不是返回空页：让编排层产出「页面未能完整读取」的告知，
            # 用户才知道该平台的套餐是"没读到"而不是"不存在"。
            raise FetchError(
                f"页面由前端渲染，HTTP 抓取拿不到正文（HTML {len(html)} 字节，正文 {len(text)} 字）。"
                "该页需用浏览器（Playwright）渲染后才能核验"
            )
        login, on_request = detect_gates(text, str(response.url))
        return PageCapture(
            requested_url=url,
            final_url=str(response.url),
            html=html,
            # 不在这里截断：锚定校验要在完整正文里找原文行。
            # 截断只发生在喂给模型之前（见 extract.py），否则落在页脚之后的
            # 价格表会被整段切掉，表现为"抓到了却抽不到"。
            text=text,
            title=title,
            fetcher="http",
            doc_updated_at=detect_doc_updated_at(text),
            login_wall_detected=login,
            price_on_request_detected=on_request,
            viewport="",
            locale=advisor_config.locale,
            tables=tables,
            headings=_html_headings(html),
        )


# 区域里必须真的出现"价格/规格"文字，否则截下来只是"一张定价区的图，但没有价格"。
REGION_PRICE_HINT = re.compile(
    r"(元\s*/\s*[月年]|/\s*[月年]|[¥￥]\s*\d|无限流量|Mbps|核\b|\d+\s*GB|折扣|新用户|特惠)",
    re.I,
)


async def _shoot_best_region(page) -> bytes | None:
    """在页面上挑一块"人能看清、且真的有价格"的区域截图。

    之前只按面积打分，结果挑中过一张"定价截图"——区域够大，但里面只有标题和
    按钮，一个数字都没有。这种图比没有图更糟：它让报告看起来有证据，
    实际核对不了任何价格。

    现在的判据是两条同时成立：
    1. 尺寸够大（人能看清）；
    2. 区域内确实出现价格/规格关键词（有内容可核对）。
    再据此打分，最后带 padding 截一块完整的上下文。
    """
    scored: list[tuple[float, Any, dict]] = []
    for selector in CARD_SELECTORS:
        try:
            locator = page.locator(selector)
            count = await locator.count()
        except Exception:  # noqa: BLE001 - 单个选择器失效不影响其他候选
            continue
        for index in range(min(count, 10)):
            node = locator.nth(index)
            try:
                box = await node.bounding_box()
            except Exception:  # noqa: BLE001
                continue
            if not box:
                continue
            width = float(box.get("width") or 0)
            height = float(box.get("height") or 0)
            if width < CARD_MIN_WIDTH or height < CARD_MIN_HEIGHT:
                continue
            area = width * height
            if area > CARD_MAX_AREA:
                # 整页容器不算"局部"：它提供上下文，但没有聚焦价格
                continue
            try:
                snippet = (await node.inner_text())[:4000]
            except Exception:  # noqa: BLE001
                snippet = ""
            hits = len(REGION_PRICE_HINT.findall(snippet))
            if hits == 0:
                # 没有价格/规格文字的区块，截了也核对不了任何结论
                continue
            # 价格命中数为主、面积为辅：宁可要一张密集中等大小的价格表
            scored.append((hits * (area ** 0.5), node, box))

    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)

    pad = 16
    for _score, _node, box in scored[:3]:
        clip = {
            "x": max(0.0, float(box["x"]) - pad),
            "y": max(0.0, float(box["y"]) - pad),
            "width": float(box["width"]) + pad * 2,
            "height": float(box["height"]) + pad * 2,
        }
        try:
            shot = await page.screenshot(clip=clip)
        except Exception:  # noqa: BLE001
            continue
        # 二次护栏：即使区域够大，编码出来的图也可能异常小（纯白/空容器）
        if shot and len(shot) > 1200:
            return shot
    return None


class PlaywrightFetcher(BaseFetcher):
    """浏览器抓取：等网络空闲、截整页、截价格卡片。

    动态卡片（活动价、按地域切换）只有浏览器拿得到，所以它是首选；
    但它不是必需依赖，`available()` 为假时编排器自动降级。

    **优先复用系统已安装的 Chrome/Edge**：Playwright 自带的 chromium 需要额外
    下载 300+ MB，在受限网络里经常下不下来（实测 ECONNRESET）。而 Windows 机器
    几乎都装了 Edge，直接 `channel="msedge"` 就能用，省掉整个下载环节。
    """

    kind: FetcherKind = "playwright"

    # 探测顺序：Chrome → Edge → 自带 chromium。找到能用的就记住，后续页面不再重试。
    CHANNELS: tuple[str | None, ...] = ("chrome", "msedge", None)
    _channel: Any = False  # False = 尚未探测；None = 用自带 chromium

    @staticmethod
    def available() -> bool:
        try:
            import playwright  # noqa: F401
        except ImportError:
            return False
        return True

    async def _launch(self, pw):
        """按 CHANNELS 顺序尝试启动，成功即缓存 channel。"""
        cached = type(self)._channel
        candidates = (cached,) if cached is not False else self.CHANNELS
        errors: list[str] = []
        for channel in candidates:
            try:
                browser = (
                    await pw.chromium.launch(headless=True)
                    if channel is None
                    else await pw.chromium.launch(headless=True, channel=channel)
                )
                type(self)._channel = channel
                return browser
            except Exception as exc:  # noqa: BLE001 - 缺哪个浏览器都只是候选失败
                errors.append(f"{channel or 'bundled'}: {type(exc).__name__}")
        raise FetchError(
            "浏览器启动失败，且没有可用的系统 Chrome/Edge。"
            "请执行 python -m playwright install chromium 后重试（"
            + "；".join(errors[:3])
            + "）"
        )

    @classmethod
    def probe(cls) -> str | None:
        """同步探测当前能用的浏览器。供 health 命令使用。"""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return None
        try:
            with sync_playwright() as pw:
                candidates = (cls._channel,) if cls._channel is not False else cls.CHANNELS
                for channel in candidates:
                    try:
                        browser = (
                            pw.chromium.launch(headless=True)
                            if channel is None
                            else pw.chromium.launch(headless=True, channel=channel)
                        )
                        browser.close()
                        cls._channel = channel
                        return channel or "bundled-chromium"
                    except Exception:  # noqa: BLE001
                        continue
        except Exception:  # noqa: BLE001
            return None
        return None

    def __init__(self) -> None:
        self._pw: Any = None
        self._browser: Any = None
        self._lock: Any = None

    def _get_lock(self):
        # 锁必须在事件循环里创建：在 __init__ 里建会绑定到错误的 loop，
        # 在 asyncio.run 里重用时直接报 "attached to a different loop"。
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def _ensure_browser(self):
        """一次启动、整轮复用。

        之前每抓一页都 `async_playwright()` + `launch()` 一整套，冷启动实测
        3~5 秒，12 页就是 40~60 秒纯开销——这不是抓取慢，是反复开浏览器慢。
        """
        async with self._get_lock():
            if self._browser is not None:
                return self._browser
            from playwright.async_api import async_playwright

            self._pw = await async_playwright().start()
            self._browser = await self._launch(self._pw)
            return self._browser

    async def aclose(self) -> None:
        """关浏览器、停 playwright。编排层在 finally 里调用。"""
        browser, pw = self._browser, self._pw
        self._browser = None
        self._pw = None
        if browser is not None:
            try:
                await browser.close()
            except Exception:  # noqa: BLE001
                logger.debug("关闭浏览器失败，已忽略", exc_info=True)
        if pw is not None:
            try:
                await pw.stop()
            except Exception:  # noqa: BLE001
                logger.debug("停止 playwright 失败，已忽略", exc_info=True)

    async def capture(self, url: str) -> PageCapture:
        """抓一页；偶发超时重试一次，再失败才交给上层降级。

        实测腾讯官网在并发下偶尔等不到 load 事件，单次失败就整页判死会把
        一整家平台挤出报告（备选是退出码 0 但结论偷偷换了主角）。重试一次成本
        很低，能把这种瞬时失败挡在降级之前。
        """
        try:
            return await self._capture_once(url)
        except FetchError as first_error:
            logger.info("浏览器抓取失败，重试一次（%s）：%s", url, first_error)
            await asyncio.sleep(1.5)
            return await self._capture_once(url)

    async def _capture_once(self, url: str) -> PageCapture:
        cfg = advisor_config
        try:
            browser = await self._ensure_browser()
            context = await browser.new_context(
                viewport={"width": cfg.viewport_width, "height": cfg.viewport_height},
                locale=cfg.locale,
                user_agent=cfg.user_agent,
                extra_http_headers={"Accept-Language": "zh-CN,zh;q=0.9"},
            )
            try:
                page = await context.new_page()
                try:
                    await page.goto(url, wait_until="networkidle", timeout=cfg.nav_timeout_ms)
                except Exception:
                    # networkidle 在长轮询页面永远等不到，退回 domcontentloaded 再等一会儿。
                    # domcontentloaded 也可能因网络抖动等不到——不能让这一步把整页判死：
                    # 已经渲染出来的内容照样抓，真为空壳下面还有 is_empty_shell 兜底。
                    try:
                        await page.wait_for_load_state(
                            "domcontentloaded", timeout=cfg.nav_timeout_ms
                        )
                    except Exception:  # noqa: BLE001
                        logger.debug("domcontentloaded 等待超时，继续读取已渲染内容（%s）", url)
                    await page.wait_for_timeout(2500)

                html = await page.content()
                title = await page.title()
                full_shot = await page.screenshot(full_page=True)

                element_shot = await _shoot_best_region(page)

                text = await page.evaluate(
                    "() => (document.body ? document.body.innerText : '')"
                )
                final_url = page.url
            finally:
                # 只关 context 不关 browser。会话隔离靠 context，
                # 进程复用靠 browser —— 这两件事不是一回事，合并会两头都做不好。
                try:
                    await context.close()
                except Exception:  # noqa: BLE001
                    logger.debug("关闭 context 失败，已忽略", exc_info=True)
        except FetchError:
            raise
        except Exception as exc:  # playwright 的异常类型随版本变，统一收口
            raise FetchError(f"浏览器抓取失败：{type(exc).__name__}: {exc}") from exc

        _, _, tables = _html_to_text_and_tables(html)
        login, on_request = detect_gates(text, final_url)
        if is_empty_shell(html, text, tables):
            raise FetchError(
                f"浏览器渲染后正文仍为空（HTML {len(html)} 字节，正文 {len(text)} 字），"
                "该页面可能要求登录或被风控拦截"
            )
        return PageCapture(
            requested_url=url,
            final_url=final_url,
            html=html,
            text=text,
            title=title,
            screenshot_full=full_shot,
            screenshot_element=element_shot,
            fetcher="playwright",
            doc_updated_at=detect_doc_updated_at(text),
            login_wall_detected=login,
            price_on_request_detected=on_request,
            viewport=f"{cfg.viewport_width}x{cfg.viewport_height}",
            locale=cfg.locale,
            tables=tables,
            headings=_html_headings(html),
        )


class FixtureFetcher(BaseFetcher):
    """读本地样本页。自动化测试与离线演示用，Evidence 会标 source_kind=fixture。

    刻意保留这个入口：登录门槛告知那套逻辑必须有可复现的测试，
    而要复现「询价中」「需登录」「公开可见」三种页面，靠真实官网是碰运气。
    """

    kind: FetcherKind = "fixture"

    def __init__(self, fixture_dir) -> None:
        from pathlib import Path

        self.fixture_dir = Path(fixture_dir)

    async def capture(self, url: str) -> PageCapture:
        name = url.rstrip("/").split("/")[-1] or "index"
        path = self.fixture_dir / f"{name}.html"
        if not path.exists():
            raise FetchError(f"样本页不存在：{path}")
        html = path.read_text(encoding="utf-8")
        title, text, tables = _html_to_text_and_tables(html)
        login, on_request = detect_gates(text, url)
        return PageCapture(
            requested_url=url,
            final_url=url,
            html=html,
            text=text,
            title=title,
            fetcher="fixture",
            doc_updated_at=detect_doc_updated_at(text),
            login_wall_detected=login,
            price_on_request_detected=on_request,
            locale=advisor_config.locale,
            tables=tables,
            headings=_html_headings(html),
        )


class AutoFetcher(BaseFetcher):
    """先浏览器、失败再 HTTP。降级发生在"页"级别，不是"进程"级别。

    为什么不是"没装 playwright 就整体走 HTTP"：单页失败的原因很多
    （超时、偶发 5xx、某页被风控），这时整站退回 HTTP 会拿到一个空壳页，
    还不如让同一家平台的其它页面继续用浏览器。反过来，浏览器彻底起不来时
    每一页都会失败，HTTP 兜底仍然兜得住静态文档页。
    """

    def __init__(self, primary: BaseFetcher, fallback: BaseFetcher) -> None:
        self.primary = primary
        self.fallback = fallback
        self._last: str = primary.kind

    @property
    def kind(self) -> FetcherKind:  # type: ignore[override]
        """报告最近一次实际使用的抓取器，trace 里才不会谎称"用了浏览器"。"""
        return self._last  # type: ignore[return-value]

    async def capture(self, url: str) -> PageCapture:
        try:
            capture = await self.primary.capture(url)
            self._last = self.primary.kind
            return capture
        except FetchError as primary_error:
            logger.info("浏览器抓取失败，该页降级为 HTTP（%s）：%s", url, primary_error)
            capture = await self.fallback.capture(url)
            self._last = self.fallback.kind
            return capture

    async def aclose(self) -> None:
        for fetcher in (self.primary, self.fallback):
            try:
                await fetcher.aclose()
            except Exception:  # noqa: BLE001 - 清理失败不该影响已产出的结果
                logger.debug("关闭抓取器失败，已忽略", exc_info=True)


def build_fetcher(mode: str | None = None, fixture_dir=None) -> BaseFetcher:
    """按配置选抓取器。auto 的降级顺序：浏览器 → HTTP，逐页降级。"""
    mode = (mode or advisor_config.fetch_mode).lower()
    if mode == "fixture":
        if fixture_dir is None:
            raise FetchError("fixture 模式需要指定样本目录")
        return FixtureFetcher(fixture_dir)
    if mode == "playwright":
        if not PlaywrightFetcher.available():
            raise FetchError("要求 playwright 模式，但未安装 playwright")
        return PlaywrightFetcher()
    if mode == "http":
        return HttpFetcher()
    if PlaywrightFetcher.available():
        return AutoFetcher(PlaywrightFetcher(), HttpFetcher())
    logger.info("未安装 playwright，抓取降级为 HTTP（无截图，Evidence 会标注）")
    return HttpFetcher()


__all__ = [
    "BaseFetcher",
    "FetchError",
    "FixtureFetcher",
    "HttpFetcher",
    "PageCapture",
    "PlaywrightFetcher",
    "build_fetcher",
    "detect_doc_updated_at",
    "detect_gates",
]
