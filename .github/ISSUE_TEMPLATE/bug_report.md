---
name: Bug 报告
about: 抓取失败、抽取错误、报告异常等
title: "[bug] "
labels: bug
---

## 现象

<!-- 一句话说明发生了什么。例如：火山引擎抽到 0 条套餐，但页面里明明有价格表 -->

## 复现方式

```bash
# 请贴出完整命令，包括 --providers 和查询语句
python -m cloud_advisor.cli research "..." --providers ... --out ... --html
```

## 预期 vs 实际

| | 内容 |
|---|---|
| 期望 | |
| 实际 | |

## 环境信息

```bash
python -m cloud_advisor.cli health    # 请把输出贴在这里
```

- 操作系统：
- Python 版本：
- Playwright 是否可用：
- 是否配置了 REDIS_URL：

## 如果有出错的具体数据

<!-- 证据 ID、plan_id、页面 URL 都可以，有这些才能复查 -->

- 证据 ID：
- 官方页面 URL：
- 相关 plan_id：

## 补充说明

<!-- 截图、日志片段、你的判断 -->
