# Cloud Server Recommendation Agent

输入一句话需求，从云厂商官方公开页面抓价格，比完给出推荐。每条价格都能点回原文和截图，
查不到的就写明"没查到"，不猜。

![对话界面](docs/screenshots/ui-welcome.png)

## 用起来是什么样

打开网页版，先说需求。系统会先问几个关键项（预算、配置、带宽、内网还是公网、备份、地域），
点选即可，不用重打一长段话。

![澄清卡片](docs/screenshots/ui-clarify.png)

点"开始比价"后，逐页抓官方页面，最后给出结论、对比表和截图证据。

![结果页](docs/screenshots/ui-result.png)

结论后面附官方购买入口。需要你自己确认的内容（登录后才能看到的最终价、活动资格）单独列一块，不折叠。

![追问](docs/screenshots/ui-followup.png)

看完还能继续问，追问直接基于上一轮已抓到的数据回答，不会临时编新数字。

## 产出

一句话需求会得到三样东西：

1. **结论**：首选 / 预算档 / 性能档 / 不建议，各带理由和官方购买入口
2. **对比表**：统一折算成月成本、年成本，标注核验状态
3. **官方依据**：每页的整页截图与价格区域截图、原文摘录、HTML 快照、页面文本指纹

## 怎么保证数据可信

| 规则 | 做法 |
|---|---|
| 没有证据就不给结论 | 价格数字必须能在页面原文的某一行里逐字找到，靠字符串匹配验证，不让模型自查 |
| 公开标价不是最终价 | 需要登录才能确认的字段不写进价格字段，只走"告知" |
| 告知由代码生成 | 模型只写解释，解释里的每个数字都要回查证据，查不到的整句删掉 |

需要告知的情况包括：最终价需登录确认、活动价的资格与限购条件、页面没有公开价格（只在计算器里）、
同一页面存在多个标价。

## 支持的平台

| 平台 | 抓取来源 |
|---|---|
| 腾讯云 | CVM 产品页、轻量价格总览、计费与购买文档、活动页 |
| 阿里云 | ECS 产品页、SWAS 产品页、价格计算器、帮助中心 |
| 华为云 | ECS 产品页、价格计算器 |
| 火山引擎 | 产品页、ECS 定价表、官方文档 |
| 百度智能云 | BCC 产品页、价格计算器、官方文档 |

五家的域名、入口页和抓取规则都写在 `config/cloud_sources.yaml`，加平台只改配置。

## 跑起来

```bash
pip install -r requirements.txt
pip install playwright && playwright install chromium   # 截图与动态价格需要
cp .env.example .env        # 填 KIMI_API_KEY 可选；不填也能跑，解释会退回模板
```

三个不联网、不花钱的自检：

```bash
python -m cloud_advisor.cli health       # 各平台与抓取器是否可用
python -m cloud_advisor.cli scenarios    # 登录门槛五场景验收
python -m cloud_advisor.cli eval         # 黄金问题集过程指标
```

跑一次真实研究：

```bash
python -m cloud_advisor.cli research "企业内部自建 OA 系统，50 人使用，2核4G，预算 5000 元/年" \
    --providers tencent aliyun huaweicloud volcengine baidu \
    --out data/report.md --html --csv
```

`.html` 是自包含的：截图以 base64 内嵌，双击就能离线打开，也可以直接转发。

离线调样式（读本地样本页，秒级）：

```bash
python -m cloud_advisor.cli research "2核4G 预算 100 元/月" --fixture --no-llm
```

起网页版：

```bash
python -m cloud_advisor.cli serve --port 8077
```

打开 http://127.0.0.1:8077。界面是单文件、无构建步骤，不需要 npm。

## 接口

| 方法 | 路径 | 用途 |
|---|---|---|
| `GET` | `/` | 对话界面 |
| `POST` | `/v1/clarify` | 研究前澄清：复述理解、痛点提醒、带选项的追问（纯规则，毫秒级） |
| `POST` | `/v1/research` | 提交研究任务，返回 job_id |
| `GET` | `/v1/jobs/{id}/stream` | SSE 实时进度（支持晚订阅，先回放再推送） |
| `GET` | `/v1/jobs/{id}` | 任务状态与结果 |
| `GET` | `/v1/evidence/{id}` | 证据详情 |
| `GET` | `/v1/evidence/{id}/screenshot?kind=full\|card` | 看截图 |
| `GET` | `/v1/evidence/{id}/gallery` | 单条证据的自包含页面 |
| `GET` | `/docs` | Swagger |

报告为什么分层：第一眼看结论和推荐卡；第二眼看须知（始终展开）；第三眼看对比表；
其余候选、剔除原因、截图都折叠。告知不折叠，它是用户下单前必须看到的。

## 命令

| 命令 | 作用 |
|---|---|
| `research` | 跑一次研究，支持 `--html / --csv / --pdf / --json / --full` |
| `health` | 检查官方来源、抓取器、权重 |
| `scenarios` | 登录门槛五场景验收 |
| `eval` | 黄金问题集评测（引用覆盖率、无依据率、告知覆盖率） |
| `evidence` | 把已存证据导出成可离线打开的截图画廊 |
| `site` | 把已入库结果渲染成静态报告页 |
| `serve` | 启动 HTTP 服务 |

常用配置项：

| 变量 | 默认 | 说明 |
|---|---|---|
| `CLOUD_ADVISOR_CONCURRENCY` | 6 | 并发页面数 |
| `CLOUD_ADVISOR_MAX_PAGES` | 6 | 每家平台最多抓几页 |
| `CLOUD_ADVISOR_USE_CACHE` | true | 页面级结果缓存 |
| `CLOUD_ADVISOR_CACHE_TTL_HOURS` | 12 | 缓存有效期，厂商调价后要下调 |
| `CLOUD_ADVISOR_WEIGHTS` | 见 config | 评分权重，覆盖后仍写进报告，保证结论可复现 |

## 目录

```
cloud_advisor/
├── models.py        数据模型（Evidence / PlanRecord / Notice / ResearchResult）
├── config.py        Agent 旋钮（抓取、缓存、权重）
├── registry.py      官方来源注册表加载
├── security.py      域名白名单校验
├── fetch.py         抓取：浏览器复用、截图、登录门槛识别、空壳检测
├── extract.py       原文锚定抽取（规则 + LLM，双路交叉校验）
├── normalize.py     同口径归一化（统一到月成本 / 年成本）
├── scoring.py       硬约束过滤 + 加权评分
├── notice.py        告知引擎（文案是常量，由字段触发）
├── synthesize.py    需求解析 + 解释生成 + 数字校验
├── adapters.py      注册表驱动的平台适配器
├── orchestrator.py  流水线编排
├── store.py         证据库与套餐库（SQLite）
├── export.py        MD / CSV / PDF / 自包含 HTML / 截图画廊
├── api.py           FastAPI 服务
├── cli.py           命令行
├── scenarios.py     登录门槛五场景验收
└── evaluation.py    黄金问题集评测
config/
├── cloud_sources.yaml    五家平台注册表
└── golden_questions.yaml 黄金问题集
tests/
└── test_cloud_advisor.py 不变量测试
```

## 取舍记录

- **证据存 SQLite 而不是 JSON**：要求"页面改版后旧证据保留、不覆盖"。按 URL 存文件会覆盖历史，
  过一阵问"上个月的价格依据呢"就答不上来。
- **抓取允许降级**：Playwright 要几百 MB 浏览器，CI 和临时机器上常常没有。
  缺浏览器时整体报错不可接受——价格文档页大多是服务端渲染的，httpx 拿得到。
- **告知文案是常量**：让模型自由写，会出现"大概需要登录吧"这种既不能执行也无法审计的句子。
- **缓存命中率写进报告**：不然"这次快了很多"容易被读成抓取变快，实际是读了 12 小时前的页面。
- **解释清单不按分数截断**：推荐位必须全部进模型输入，否则它会写出"资料里没有这个套餐"。

## 已知限制

- 全量抽取准确率没做正式验收。过程指标已验证，单位、产品名、来源链接三类高频错误已修，
  但没有人工标注的标准答案做逐条核对；`label` + `accuracy` 两个命令为此留了入口。
- 平台覆盖不均匀：标准表格页能抽 30 条以上，纯前端渲染页可能只有 3–5 条。
  报告里会标注覆盖差异，避免误读成"这家只有这么多套餐"。
- 火山引擎部分价格需登录：公开页只给刊例价，最终价与库存走告知。
  其定价页标题是品牌名，页面内没有产品名，这类页面产品名就显示页面标题原文。
- 产品定位是工程判断（轻量产品面向个人与低负载建站），标注为"工程判断，不是厂商承诺"，不参与评分。

## 数据边界

不保存明文账号密码，不绕过登录、验证码与风控，不代下单、不代付款。
公开标价不等于最终结算价，最终价格以官方购买页为准。

## 许可

MIT，见 `LICENSE`。
