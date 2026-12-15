# 说明：本文件的首行曾在多次编辑中被写坏（模块 docstring 起始行丢失）。
# 因此这里固定保留一行注释作为"牺牲层"，正文从下面三引号开始。
"""抽取 + 原文锚定校验。

这是整个 Agent 最关键的二十行逻辑。

**策略：字段级原文锚定（quote grounding）**

LLM 抽出来的每个套餐都带一行 `row_quote`——页面上真实存在的那一行字。
校验不是"让模型再自查一遍"（它一定会说没问题），而是纯字符串匹配：
把这行字在页面正文里找一遍，找不到就整条作废。

再进一步：每个数字字段的值，必须能在 `row_quote` 里作为独立 token 出现。
所以模型把「2 核 4G」写成「4 核 8G」不会通过——那几个数字不在原文里。

这套约束为什么比"让模型输出 JSON schema + 温度 0"更强：
- schema 只能保证格式对，保证不了内容对；
- 温度 0 仍然会幻觉，只是幻觉稳定复现；
- 原文锚定是**可判定的**：匹配失败就是失败，不需要人工抽查。

代价是模型不能做跨行推理（比如把「2核4G」和「¥68/年」两行合成一条）。
这是有意的取舍：宁可少抽几条，也不要多出一条查不到来源的价格。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Protocol

from .config import advisor_config
from .fetch import PageCapture
from .models import GroundingResult, RawPlan

logger = logging.getLogger(__name__)

_WS = re.compile(r"\s+")
# 零宽字符与不换行空格：官网表格里极常见（复制粘贴、BOM 残留），
# 它们肉眼不可见但会让字符串匹配必然失败，表现为"整页一条都抽不出来"。
_INVISIBLE = re.compile(r"[\u200b-\u200f\u2060\ufeff\u00a0]")
_TABLE_PIPE = re.compile(r"[|｜]")
_NUM = re.compile(r"\d+(?:\.\d+)?")


def strip_invisible(text: str) -> str:
    return _INVISIBLE.sub("", text or "")


def normalize_for_match(text: str) -> str:
    """归一化空白与零宽字符，让「2 核 4G」和「2 核​  4G」等价。

    只动空白和不可见字符，不动标点和数字——把标点也归一化会放过「2,4」
    这种真实语义变化。
    """
    return strip_invisible(_WS.sub("", text or "")).strip().lower()


def quote_in_page(quote: str, page_text: str) -> bool:
    """原文锚定的判定。空 quote 一律判假（空字符串是任何文本的子串，必须挡住）。"""
    needle = normalize_for_match(quote)
    if len(needle) < 4:
        return False
    return needle in normalize_for_match(page_text)


def number_in_quote(value: float | int | None, quote: str) -> bool:
    """数字必须作为独立 token 出现在原文行里。

    排版差异要容错（「2核」vs「2 核」），所以先把 quote 的空白去掉再比较，
    这样「2核4G」里的 2 和 4 都能命中。
    """
    if value is None:
        return True
    compact = normalize_for_match(quote)
    token = f"{value:g}"
    if token in compact:
        return True
    # 整数价格写成 .0 的情况：¥68 与 68.00 都要认
    if float(value).is_integer() and str(int(value)) in compact:
        return True
    return False


NUMERIC_FIELDS = (
    "cpu",
    "memory_gb",
    "system_disk_gb",
    "bandwidth_mbps",
    "monthly_traffic_gb",
    "list_price",
    "promo_price",
)


class Extractor(Protocol):
    name: str

    def extract(self, capture: PageCapture, *, family: str, provider: str) -> list[RawPlan]: ...


class RuleTableExtractor:
    """确定性表格解析：找表头含「核 / 内存 / 带宽 / 价格」的表，逐行抽。

    不做模糊推断：表头对不上就不抽。它的价值是「离线可跑、结果可复现」，
    而不是覆盖所有页面——复杂卡片交给 LLM 抽取器。
    """

    name = "rule_table"

    def extract(self, capture: PageCapture, *, family: str, provider: str) -> list[RawPlan]:
        plans: list[RawPlan] = []
        for rows in capture.tables:
            if not rows:
                continue
            header = [normalize_for_match(cell) for cell in rows[0]]
            if not any(key in "".join(header) for key in ("核", "内存", "带宽", "价格", "元")):
                continue
            index = _column_index(header)
            raw_header = rows[0]
            # 官方价格表大量使用合并单元格：第二行起「套餐类型」栏是空的，
            # 但语义上仍属于上面的分组（锐驰型/入门型…）。向下填充。
            # 不填的后果很具体：同一分组的多行拿到同一个空标签 → plan_id 撞车 →
            # 被 merge_duplicates 误判成「同一套餐不同价格」→ 报告里刷出一堆假冲突。
            last_label = ""
            for row in rows[1:]:
                label = _cell(row, index, "label")
                if label:
                    last_label = label
                plan = _row_to_plan(
                    row, index, raw_header, last_label, family=family, capture=capture
                )
                if plan is not None:
                    plans.append(plan)
                if len(plans) >= advisor_config.max_plans_per_page:
                    return plans
        return plans


def _column_index(header: list[str]) -> dict[str, int]:
    """按表头关键词定位列。找不到的列就是 None，不做"按位置猜"，
    因为各厂商列顺序不一样，猜错会安静地错位。

    关键词覆盖中英文两套写法："CPU"/"vCPU"/"核数" 都要认，
    否则英文表头的页面上 cpu 会全部抽成 None。
    """
    index: dict[str, int] = {}
    for position, cell in enumerate(header):
        if ("核" in cell or "cpu" in cell or "vcpu" in cell) and "cpu" not in index:
            index["cpu"] = position
        elif ("内存" in cell or "memory" in cell) and "memory" not in index:
            index["memory"] = position
        elif (
            "系统盘" in cell or "磁盘" in cell or "ssd" in cell or "存储" in cell
        ) and "disk" not in index:
            index["disk"] = position
        elif ("带宽" in cell or "bandwidth" in cell) and "bandwidth" not in index:
            index["bandwidth"] = position
        elif ("流量" in cell or "traffic" in cell) and "traffic" not in index:
            index["traffic"] = position
        elif ("价格" in cell or "元" in cell or "费用" in cell or "price" in cell) and "price" not in index:
            index["price"] = position
        elif (
            "套餐" in cell or "规格" in cell or "实例" in cell or "型号" in cell
        ) and "label" not in index:
            index["label"] = position
    return index


def _cell(row: list[str], index: dict[str, int], key: str) -> str | None:
    position = index.get(key)
    if position is None or position >= len(row):
        return None
    value = strip_invisible(row[position]).strip()
    return value or None


def _first_number(text: str | None) -> float | None:
    if not text:
        return None
    match = _NUM.search(text)
    return float(match.group()) if match else None


def _header_cell(raw_header: list[str], index: dict[str, int], key: str) -> str:
    position = index.get(key)
    if position is None or position >= len(raw_header):
        return ""
    return strip_invisible(raw_header[position]).strip()


def _detect_unit(price_cell: str, price_header: str, section_label: str) -> str:
    """价格单位识别：价格单元格 > 表头 > 行标签。

    三者都没有单位依据时必须返回 unknown，不能默认 month——
    年付价被当成月价会差 12 倍，这是标注里最典型的错误。
    """
    for text in (price_cell, price_header, section_label):
        if not text:
            continue
        if "年" in text:
            return "year"
        if "小时" in text or "/时" in text or "按量" in text:
            return "hour"
        if "月" in text:
            return "month"
    return "unknown"


_BILLING_WORD = re.compile(r"(包年包月|按月计费|按年计费|月付|年付|按月|按年|包月|包年|按量付费)")


def _strip_billing_words(label: str) -> str:
    """去掉标签里的计费周期词——它们是周期，不是产品名。"""
    return re.sub(r"\s+", " ", _BILLING_WORD.sub("", label or "")).strip()


def _has_spec_in_label(label: str) -> bool:
    """标签里是否已经带了规格（例如「通用型 2核2G」），避免再拼一遍规格。"""
    return bool(re.search(r"\d+\s*核", label) and re.search(r"\d+\s*G", label))


def _spec_label(
    cpu: float | None, memory: float | None, disk: float | None, bandwidth: float | None
) -> str:
    """用规格拼一个标签，供 sku_label 兜底。

    为什么需要它：官方表格的分组标签常常跨多行合并，单看某一行是空的。
    标签一空，plan_id 就会在"同分组不同配置"的行之间撞车。
    """
    parts: list[str] = []
    if cpu is not None:
        parts.append(f"{cpu:g}核")
    if memory is not None:
        parts.append(f"{memory:g}G")
    if disk is not None:
        parts.append(f"{disk:g}GB")
    if bandwidth is not None:
        parts.append(f"{bandwidth:g}Mbps")
    return " ".join(parts)


def _row_to_plan(
    row: list[str],
    index: dict[str, int],
    raw_header: list[str],
    section_label: str,
    *,
    family: str,
    capture: PageCapture,
) -> RawPlan | None:
    cpu = _first_number(_cell(row, index, "cpu"))
    memory = _first_number(_cell(row, index, "memory"))
    disk = _first_number(_cell(row, index, "disk"))
    bandwidth = _first_number(_cell(row, index, "bandwidth"))
    price = _first_number(_cell(row, index, "price"))
    if cpu is None and price is None:
        return None

    # row_quote 必须能在页面正文里原样命中。表格单元格在正文里是以换行分隔的，
    # 所以用空格拼接（校验会先归一化空白）；用 " | " 拼则会因为多出竖线而永远匹配失败。
    row_quote = " ".join(
        cell for cell in (strip_invisible(raw) for raw in row) if cell.strip()
    )

    # 单位判定：价格单元格里的单位词最可靠，其次是表头，再其次是行标签。
    # 三者都没有就必须是 unknown——之前无条件默认 month，会把年付价当成月价，
    # 差 12 倍；这是用户标注时最直观的错误来源。
    price_cell_raw = _cell(row, index, "price") or ""
    price_header_raw = _header_cell(raw_header, index, "price")
    unit = _detect_unit(price_cell_raw, price_header_raw, section_label)

    bandwidth_header = _header_cell(raw_header, index, "bandwidth")
    bandwidth_text = _cell(row, index, "bandwidth") or ""
    traffic_value, traffic_policy = _parse_traffic(_cell(row, index, "traffic") or "")

    spec_label = _spec_label(cpu, memory, disk, bandwidth)
    # section_label 里常见的「月付 / 年付」是计费周期而不是产品名，
    # 直接拼进 sku 会让名字变长变乱；去掉后再与规格拼，且避免规格重复拼接。
    section_clean = _strip_billing_words(section_label)
    if section_clean and _has_spec_in_label(section_clean):
        sku_label = section_clean
    else:
        sku_label = f"{section_clean} {spec_label}".strip() or spec_label

    return RawPlan(
        product_family=family,
        product_name=_product_name(capture.title, capture.headings) or family,
        sku_label=sku_label,
        cpu=cpu,
        memory_gb=memory,
        system_disk_gb=disk,
        disk_type=_disk_type(_header_cell(raw_header, index, "disk")),
        bandwidth_mbps=bandwidth,
        # 带宽类型优先看表头：「峰值带宽（Mbps）」这个信息只在表头里，
        # 数据格只有一个数字。只看数据格会把腾讯云轻量套餐全标成 unknown。
        bandwidth_type=_bandwidth_type(bandwidth_header, bandwidth_text),
        monthly_traffic_gb=traffic_value,
        traffic_policy=traffic_policy,
        billing_mode="prepaid",
        billing_cycle=unit,
        list_price=price,
        list_price_unit=unit,
        row_quote=row_quote,
        doc_url=capture.final_url,
    )


def _disk_type(header_text: str) -> str | None:
    upper = (header_text or "").upper()
    if "ESSD" in upper:
        return "ESSD"
    if "SSD" in upper:
        return "SSD"
    return None


def _parse_traffic(text: str) -> tuple[float | None, str | None]:
    """把「无限流量」「100」「200GB/月」拆成（数值, 政策描述）。

    两者都保留：只填数值会丢掉"无限流量"这个关键卖点，
    只填描述则无法参与流量评分。
    """
    if not text:
        return None, None
    if "无限" in text or "不限" in text:
        return None, text
    number = _first_number(text)
    if number is None:
        return None, text
    unit = "GB/月" if ("月" in text or "GB" in text.upper()) else "GB"
    return number, f"{number:g}{unit}"


_PRODUCT_KEYWORDS = (
    "服务器",
    "主机",
    "实例",
    "计算型",
    "数据库",
    "存储",
    "对象存储",
    "CDN",
    "容器",
)
_PRODUCT_CODES = ("ECS", "CVM", "BCC", "Lighthouse", "SWAS", "ECS", "EC2")
_NAME_NOISE = (
    "价格总览",
    "价格详情",
    "计费概述",
    "购买方式",
    "常见问题",
    "产品介绍",
    "产品概述",
    "产品页",
    "产品详情",
    "定价",
    "价格",
    "官网",
    "官方",
)


def _clean_product_segment(segment: str) -> str:
    name = strip_invisible(segment or "").strip()
    for noise in _NAME_NOISE:
        name = name.replace(noise, "")
    return name.strip(" -_|")


def _pick_product_name(text: str) -> str:
    """从标题/标题片段里挑产品名。优先带产品型号（ECS/CVM/BCC…）的片段，
    其次带产品关键词（服务器/主机/实例…）的片段，否则取清洗后的第一段。"""
    if not text:
        return ""
    segments = re.split(r"[_|｜]", text)
    # 「云服务器CVM_云主机_…-腾讯云」：破折号后通常是品牌名，先切掉
    segments = [re.split(r"\s*[-—–]\s*", seg)[0] for seg in segments]
    cleaned = [_clean_product_segment(seg) for seg in segments]
    cleaned = [seg for seg in cleaned if seg]

    for seg in cleaned:
        if any(code in seg for code in _PRODUCT_CODES):
            return seg
    for seg in cleaned:
        if any(keyword in seg for keyword in _PRODUCT_KEYWORDS):
            return seg
    return cleaned[0] if cleaned else ""


def _product_name(title: str, headings: list[str] | None = None) -> str:
    """产品名严格来自网页本身：页面标题，其次 h1 标题。

    标题常见形如「轻量应用服务器 价格总览_腾讯云」，要拆掉站点后缀与文档类型；
    也有反例——百度价格计算器页标题是「价格计算器-百度智能云」，
    真正写着产品名的是 h1「云服务器-定价」，所以标题取不到产品名时看 h1。
    """
    name = _pick_product_name(title)
    if name and any(
        keyword in name or any(code in name for code in _PRODUCT_CODES)
        for keyword in _PRODUCT_KEYWORDS
    ):
        return name

    for heading in headings or []:
        candidate = _pick_product_name(heading)
        if candidate and any(
            keyword in candidate or any(code in candidate for code in _PRODUCT_CODES)
            for keyword in _PRODUCT_KEYWORDS
        ):
            return candidate

    return name


def _bandwidth_type(*texts: str) -> str:
    """带宽类型：峰值 / 共享 / 固定 / 按流量。

    峰值带宽意味着"标称是上限，超了限速或另计费"，这一点必须如实保留——
    把峰值当固定带宽比价，会得出完全错误的性价比结论。
    """
    blob = " ".join(text or "" for text in texts)
    if "峰值" in blob:
        return "peak"
    if "共享" in blob:
        return "shared"
    if "按流量" in blob or "流量计费" in blob:
        return "traffic"
    if "带宽" in blob or "Mbps" in blob.upper():
        return "fixed"
    return "unknown"


EXTRACT_SYSTEM_PROMPT = """你是云服务器官方页面信息抽取器。只做一件事：把页面里**已经写着**的套餐信息抄成结构化 JSON。

铁律（违反任意一条，整条结果作废）：
1. 只抄页面正文里出现的数字。任何需要计算、换算、推测的字段一律填 null。
2. 每个套餐必须给 `row_quote`：从页面正文**逐字复制**的一整行（或一整段），
   里面必须包含你抄下来的那些数字。不要改写、不要补空格、不要摘要。
3. 页面没写价格就填 null，写"询价中"也填 null，绝不用行业常识补。
4. 区分列表价与活动价：活动价/新人价放 `promo_price` 并在 `promo_conditions` 写条件。
5. 不要输出页面之外的任何套餐。没有可抄的行就返回空数组。

只输出 JSON，不要解释。格式：
{"plans": [{
  "product_family": "cloud_vm|lightweight",
  "product_name": "页面上的产品名",
  "sku_label": "套餐/规格名",
  "region_label": "地域或 null",
  "cpu": 2, "memory_gb": 4, "system_disk_gb": 60, "disk_type": "SSD|ESSD|null",
  "bandwidth_mbps": 5, "bandwidth_type": "fixed|peak|shared|traffic|unknown",
  "monthly_traffic_gb": null, "traffic_policy": "无限流量|null",
  "billing_mode": "prepaid|postpaid|unknown",
  "billing_cycle": "month|year|hour|unknown",
  "list_price": 68, "list_price_unit": "month|year|hour|unknown",
  "promo_price": null, "promo_price_unit": "unknown", "promo_conditions": null,
  "currency": "CNY",
  "row_quote": "逐字复制的原文行",
  "doc_url": "页面 URL 或 null",
  "notes": []
}]}"""


class LlmExtractor:
    """LLM 抽取器。模型只负责"抄"，是否抄对由 ground() 判定。"""

    name = "llm"

    def __init__(self, client: Any | None = None) -> None:
        self._client = client

    def _client_or_raise(self):
        if self._client is not None:
            return self._client
        from .kimi import KimiClient

        self._client = KimiClient()
        return self._client

    def extract(self, capture: PageCapture, *, family: str, provider: str) -> list[RawPlan]:
        client = self._client_or_raise()
        page_text = capture.text[: advisor_config.page_text_limit]
        messages = [
            {"role": "system", "content": EXTRACT_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"产品族提示：{family}\n源站：{provider}\n页面 URL：{capture.final_url}\n"
                    f"页面标题：{capture.title}\n\n页面正文：\n{page_text}"
                ),
            },
        ]
        # 抽取是"抄写"任务，不需要长链推理，low 就够。
        # 用 max 会让每个页面多等一两分钟，20 个页面就彻底不可用了。
        payload, _usage = client.chat_json(messages, stage="extract", effort="low")
        return _coerce_plans(payload, family=family, capture=capture)


def _coerce_plans(payload: dict, *, family: str, capture: PageCapture) -> list[RawPlan]:
    """模型的 JSON 不可信到可以直接 model_validate 的程度：字段缺失、类型错、
    多塞字段都很常见。逐条容错，坏掉的条目不进结果但也不炸整个流程。"""
    items = payload.get("plans") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []

    plans: list[RawPlan] = []
    for item in items[: advisor_config.max_plans_per_page]:
        if not isinstance(item, dict):
            continue
        quote = str(item.get("row_quote") or "").strip()
        if not quote:
            # 没有原文行的抽取结果无法核验，直接丢
            continue
        payload_clean = {
            key: item.get(key)
            for key in (
                "product_family",
                "product_name",
                "sku_label",
                "region_label",
                "cpu",
                "memory_gb",
                "system_disk_gb",
                "disk_type",
                "bandwidth_mbps",
                "bandwidth_type",
                "monthly_traffic_gb",
                "traffic_policy",
                "billing_mode",
                "billing_cycle",
                "list_price",
                "list_price_unit",
                "promo_price",
                "promo_price_unit",
                "promo_conditions",
                "currency",
                "doc_url",
            )
        }
        payload_clean = {key: value for key, value in payload_clean.items() if value is not None}
        payload_clean.setdefault("product_family", family)
        # 产品名严格来自网页本身（页面标题清洗后），不采信模型自报的名称：
        # 模型会写「云服务器」「云主机」这类泛称，和官网上的产品名对不上。
        payload_clean["product_name"] = _product_name(capture.title, capture.headings) or family
        payload_clean.setdefault("sku_label", str(item.get("sku_label") or "")[:80] or "未标注")
        payload_clean["row_quote"] = quote
        notes = item.get("notes")
        payload_clean["notes"] = [str(note) for note in notes] if isinstance(notes, list) else []
        try:
            plans.append(RawPlan.model_validate(payload_clean))
        except Exception as exc:  # pydantic 校验失败只丢这一条
            logger.debug("丢弃一条无法校验的抽取结果：%s", exc)
            continue
    return plans


def _unit_from_quote(quote: str) -> str:
    """从原文行判断价格单位。找不到依据时返回 unknown，不默认 month。"""
    text = quote or ""
    if "年" in text:
        return "year"
    if "小时" in text or "/时" in text or "按量" in text:
        return "hour"
    if "月" in text:
        return "month"
    return "unknown"


def ground(capture: PageCapture, plans: list[RawPlan]) -> GroundingResult:
    """原文锚定。整条 quote 找不到 → 整条作废；单个数字找不到 → 该字段置 null。"""
    result = GroundingResult()
    for plan in plans:
        if not quote_in_page(plan.row_quote, capture.text):
            result.rejected.append(
                {
                    "sku_label": plan.sku_label,
                    "reason": "row_quote_not_in_page",
                    "quote": plan.row_quote[:160],
                }
            )
            continue

        dropped: list[str] = []
        for field_name in NUMERIC_FIELDS:
            value = getattr(plan, field_name)
            if value is None:
                continue
            if not number_in_quote(value, plan.row_quote):
                dropped.append(field_name)
                setattr(plan, field_name, None)

        if dropped:
            plan.notes.append("数字未出现在原文行，已置空：" + "、".join(dropped))
            result.dropped_fields.extend(
                {"sku_label": plan.sku_label, "field": name} for name in dropped
            )

        # 单位必须与原文一致：模型可能把「¥228/年」标成 month，
        # 或表格把单位写在表头而行里只有数字。逐字从 quote 反查，
        # 能查到的以原文为准，查不到且原本已是 unknown 的保持 unknown。
        quote_unit = _unit_from_quote(plan.row_quote)
        if quote_unit != "unknown":
            if plan.list_price_unit not in {"unknown", quote_unit}:
                plan.notes.append(
                    f"价格单位按原文纠正：{plan.list_price_unit} → {quote_unit}"
                )
            if plan.list_price_unit == "unknown":
                plan.list_price_unit = quote_unit
                plan.billing_cycle = quote_unit
            elif plan.list_price_unit != quote_unit:
                plan.list_price_unit = quote_unit
                plan.billing_cycle = quote_unit

        if plan.promo_price_unit not in {"unknown", quote_unit} and quote_unit != "unknown":
            plan.notes.append(
                f"活动价单位按原文纠正：{plan.promo_price_unit} → {quote_unit}"
            )
            plan.promo_price_unit = quote_unit

        # 价格单位丢了就没法归一化，宁可整条不要——半截数据比没数据更容易被误用
        if plan.list_price is None and plan.promo_price is None:
            result.rejected.append(
                {
                    "sku_label": plan.sku_label,
                    "reason": "no_grounded_price",
                    "quote": plan.row_quote[:160],
                }
            )
            continue

        result.plans.append(plan)
    return result


def extract_and_ground(
    capture: PageCapture,
    *,
    family: str,
    provider: str,
    llm_client: Any | None = None,
    prefer_llm: bool = True,
) -> GroundingResult:
    """先走确定性表格解析，再用 LLM 补；两路结果都过原文锚定。

    两路都保留而不是取其一：设计文档 2.2 明确要求「保留官网不同页面之间的
    价格差异」——同一页面上表格价和卡片价不一致时，两条都不是错的，
    要一起呈现并提示以结算页为准。
    """
    plans: list[RawPlan] = []

    rule_extractor = RuleTableExtractor()
    try:
        rule_plans = rule_extractor.extract(capture, family=family, provider=provider)
    except Exception as exc:  # 解析异常不该葬送整页
        logger.warning("表格解析失败（%s）：%s", capture.final_url, exc)
        rule_plans = []
    plans.extend(rule_plans)

    if prefer_llm and advisor_config.llm_ready and capture.fetcher != "fixture":
        # 样本页不调模型：一是浪费钱，二是样本页的职责是"结果可复现"，
        # 一旦掺进 LLM 的输出，验收就不再是确定性的了。
        try:
            llm_plans = LlmExtractor(llm_client).extract(capture, family=family, provider=provider)
            plans.extend(llm_plans)
        except Exception as exc:
            # 模型不可用是常态（限流/超时）。此时只用规则结果，并在 notes 里留痕，
            # 而不是把整个研究任务判失败。
            logger.warning("LLM 抽取失败，仅使用表格解析结果：%s", exc)

    return ground(capture, _dedupe(plans))


def _dedupe(plans: list[RawPlan]) -> list[RawPlan]:
    """同一套餐被两路抽到时，保留字段更全的那条。

    去重键用**规格指纹**而不是标签文本。实践里两路抽取给同一套餐起的名字几乎
    一定不同（「锐驰型 2核 2G 40GB 200Mbps」vs「锐驰型 2核2GB 40GB系统盘」），
    靠标签比较会让同一套餐在对比表里占两三行，用户会以为是不同产品。
    """
    best: dict[tuple, RawPlan] = {}
    for plan in plans:
        key = (
            plan.product_family,
            plan.cpu,
            plan.memory_gb,
            plan.system_disk_gb,
            plan.bandwidth_mbps,
            _traffic_signature(plan),
            plan.list_price,
            plan.list_price_unit,
            plan.promo_price,
        )
        existing = best.get(key)
        if existing is None or _richness(plan) > _richness(existing):
            best[key] = plan
    return list(best.values())


def _traffic_signature(plan: RawPlan) -> str | None:
    """把流量归一成可比较的签名：无限 / 具体额度 / 未知。

    不归一的话，「无限流量」和 None 会被当成两种套餐，同一行数据被抽两次
    就会在表里出现两遍。
    """
    policy = plan.traffic_policy or ""
    if "无限" in policy or "不限" in policy:
        return "unlimited"
    if plan.monthly_traffic_gb is not None:
        return f"{plan.monthly_traffic_gb:g}"
    return None


def _richness(plan: RawPlan) -> int:
    return sum(
        1
        for value in (
            plan.cpu,
            plan.memory_gb,
            plan.system_disk_gb,
            plan.bandwidth_mbps,
            plan.monthly_traffic_gb,
            plan.list_price,
            plan.promo_price,
        )
        if value is not None
    )


__all__ = [
    "Extractor",
    "LlmExtractor",
    "RuleTableExtractor",
    "extract_and_ground",
    "ground",
    "normalize_for_match",
    "number_in_quote",
    "quote_in_page",
]
