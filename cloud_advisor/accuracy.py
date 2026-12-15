# 说明：保留一行注释作为"牺牲层"，避免编辑工具误伤模块 docstring 首行。
"""人工标注与抽取准确率验收（设计文档 13.4）。

为什么必须有这个模块：过程指标（引用覆盖率、无依据率）只能证明「每条结论都挂了证据」，
证明不了「这个 45 元是从页面上那一行读对的，而不是错位读到隔壁列」。
后者只能靠人对着页面逐条核对。

工作流只有三步：
  1. `cli label`   生成标注表（CSV + 带截图的 HTML 查看页）
  2. 人在 CSV 里把 `verdict` 填成 ok / wrong（填 wrong 时补上正确值）
  3. `cli accuracy` 算准确率，并列出所有判错的条目

刻意不做的事：不预填 verdict、不根据抽取结果推测"应该是对的"。
自己批自己的卷子，数字会很好看，但没有诊断价值。
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from pathlib import Path

from .models import PlanRecord
from .store import Store

# 只标注"人眼能直接核对"的字段。verification_status 这类派生字段不在其中：
# 它由规则推导，核对它等于核对规则本身，没有独立信息量。
LABEL_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("cpu", "CPU 核数", "核"),
    ("memory_gb", "内存", "GB"),
    ("system_disk_gb", "系统盘", "GB"),
    ("bandwidth_mbps", "带宽", "Mbps"),
    ("list_price", "标价数值", ""),
    ("list_price_unit", "标价单位", "月/年"),
)

FIELD_NAMES = {key for key, _, _ in LABEL_FIELDS}

HEADERS = [
    "evidence_id",
    "plan_id",
    "provider",
    "sku",
    "field",
    "extracted",
    "verdict",
    "correct",
    "note",
]

VERDICTS = {"ok", "wrong", "skip"}

INSTRUCTIONS = """填写说明
========
verdict 列只允许三个值：
  ok     —— 抽取值正确
  wrong  —— 抽取值错误，请在 correct 列填上正确值
  skip   —— 页面本身没写这个字段，无法判定（例如页面确实不公开带宽）

留空表示「还没标注」，不会计入准确率，但会拉低标注覆盖率。

怎么核对：打开同目录的 labels.html，每条证据都配了价格区域截图和整页截图，
以及该证据下抽出的全部字段。对着截图看数字即可，不需要懂代码。

几个常见判断标准：
- 抽取为「未确认」，但页面截图里明明有该字段 → 判 wrong，并填上正确值
- 页面单位是「元/年」，抽取单位是「月」→ 判 wrong
- 页面写「2核 | 4G」，抽取 cpu=2、memory_gb=4 → 判 ok
"""


@dataclass
class FieldStat:
    field: str
    label: str
    ok: int = 0
    wrong: int = 0
    skip: int = 0
    blank: int = 0

    @property
    def judged(self) -> int:
        return self.ok + self.wrong

    @property
    def accuracy(self) -> float | None:
        return None if self.judged == 0 else self.ok / self.judged

    @property
    def coverage(self) -> float | None:
        total = self.ok + self.wrong + self.skip + self.blank
        return None if total == 0 else (self.ok + self.wrong + self.skip) / total


@dataclass
class AccuracyReport:
    stats: list[FieldStat] = field(default_factory=list)
    mismatches: list[dict] = field(default_factory=list)
    total_rows: int = 0
    labeled_rows: int = 0

    @property
    def overall_accuracy(self) -> float | None:
        ok = sum(stat.ok for stat in self.stats)
        wrong = sum(stat.wrong for stat in self.stats)
        return None if ok + wrong == 0 else ok / (ok + wrong)

    @property
    def overall_coverage(self) -> float | None:
        if self.total_rows == 0:
            return None
        return self.labeled_rows / self.total_rows

    def render(self, target: float = 0.95) -> str:
        lines = [
            "抽取准确率验收（设计文档 13.4）",
            "=" * 52,
        ]
        overall = self.overall_accuracy
        coverage = self.overall_coverage
        lines.append(
            "总体准确率：" + ("N/A（还没有任何判定）" if overall is None else f"{overall * 100:.1f}%")
        )
        if coverage is not None:
            lines.append(f"标注覆盖率：{coverage * 100:.1f}%（{self.labeled_rows}/{self.total_rows} 行）")
        if overall is not None:
            verdict = "达标" if overall >= target else f"未达标（目标 {target * 100:.0f}%）"
            lines.append(f"判定：{verdict}")
        lines.append("")
        lines.append(f"{'字段':<14}{'准确率':>8}{'正确':>7}{'错误':>7}{'跳过':>7}{'未标注':>8}")
        for stat in self.stats:
            acc = "N/A" if stat.accuracy is None else f"{stat.accuracy * 100:.1f}%"
            lines.append(
                f"{stat.label:<14}{acc:>8}{stat.ok:>7}{stat.wrong:>7}{stat.skip:>7}{stat.blank:>8}"
            )

        if self.mismatches:
            lines.append("")
            lines.append(f"判错条目（{len(self.mismatches)} 条，按字段）：")
            for item in self.mismatches[:40]:
                lines.append(
                    f"  - [{item['field']}] {item['provider']} {item['sku'][:32]}"
                    f"：抽取 {item['extracted']} → 应为 {item['correct']}"
                    + (f"（{item['note']}）" if item.get("note") else "")
                )
            if len(self.mismatches) > 40:
                lines.append(f"  …另有 {len(self.mismatches) - 40} 条，见 CSV")
        return "\n".join(lines)


def _extract_value(plan: PlanRecord, field_name: str) -> str:
    value = getattr(plan, field_name, None)
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def build_label_sheet(
    store: Store | None = None,
    out_csv: str | Path = "data/labels.csv",
    *,
    limit_plans: int = 30,
    html_path: str | Path | None = None,
) -> dict:
    """生成标注表。返回统计信息供 CLI 打印。"""
    store = store or Store()
    plans = [plan for plan in store.latest_plans(limit=500) if plan.evidence_ids]
    plans = plans[: max(1, limit_plans)]

    rows: list[dict] = []
    for plan in plans:
        evidence_id = plan.evidence_ids[0]
        for field_name, _label, _unit in LABEL_FIELDS:
            rows.append(
                {
                    "evidence_id": evidence_id,
                    "plan_id": plan.plan_id,
                    "provider": plan.provider_display_name or plan.provider,
                    "sku": plan.sku_id,
                    "field": field_name,
                    "extracted": _extract_value(plan, field_name),
                    "verdict": "",
                    "correct": "",
                    "note": "",
                }
            )

    csv_path = Path(out_csv)
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    # utf-8-sig：Excel 直接双击打开不会乱码
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=HEADERS)
        writer.writeheader()
        writer.writerows(rows)

    html_target = Path(html_path) if html_path else csv_path.with_suffix(".html")
    from .export import write_label_worksheet

    write_label_worksheet(plans, html_target, store=store)

    return {
        "plans": len(plans),
        "rows": len(rows),
        "csv": str(csv_path.resolve()),
        "html": str(html_target.resolve()),
    }


def score_labels(labels_path: str | Path) -> AccuracyReport:
    """读取填好的标注表，计算分字段准确率。"""
    path = Path(labels_path)
    if not path.exists():
        raise FileNotFoundError(f"标注表不存在：{path}")

    report = AccuracyReport()
    stats = {name: FieldStat(field=name, label=label) for name, label, _ in LABEL_FIELDS}
    report.stats = list(stats.values())

    # utf-8-sig 兼容 Excel 另存后带 BOM 的情况
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            report.total_rows += 1
            field_name = (row.get("field") or "").strip()
            stat = stats.get(field_name)
            if stat is None:
                continue
            verdict = (row.get("verdict") or "").strip().lower()
            if verdict == "ok":
                stat.ok += 1
                report.labeled_rows += 1
            elif verdict == "wrong":
                stat.wrong += 1
                report.labeled_rows += 1
                report.mismatches.append(
                    {
                        "field": field_name,
                        "provider": (row.get("provider") or "").strip(),
                        "sku": (row.get("sku") or "").strip(),
                        "extracted": (row.get("extracted") or "").strip() or "未确认",
                        "correct": (row.get("correct") or "").strip() or "（未填写）",
                        "note": (row.get("note") or "").strip(),
                    }
                )
            elif verdict == "skip":
                stat.skip += 1
                report.labeled_rows += 1
            else:
                stat.blank += 1

    return report


__all__ = [
    "AccuracyReport",
    "FieldStat",
    "HEADERS",
    "INSTRUCTIONS",
    "LABEL_FIELDS",
    "build_label_sheet",
    "score_labels",
]
