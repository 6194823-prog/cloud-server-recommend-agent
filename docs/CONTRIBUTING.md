# 贡献指南

谢谢你愿意改进这个项目。在动手之前，有几条约束需要先说明——它们不是风格偏好，是这个项目存在的前提。

---

## 三条不可让步的约束

### 1. 没有证据就没有结论

任何价格、规格数字都必须能在抓取到的页面原文里逐字找到。实现方式是字符串匹配，不是让模型自查。

```python
# 正确：数字来自已保存的页面文本
if str(price) not in evidence.page_text:
    raise UnverifiedPrice(...)

# 错误：模型说"应该是 65 元"
price = llm.extract(...)  # 没有校验就写进 list_price
```

新增字段时，同样要给出可校验的锚点。做不到就放进 `unknowns`，不要猜。

### 2. 公开标价 ≠ 最终结算价

需要登录才能确认的字段（最终价、库存、优惠资格）**不能**写进 `list_price` 等价格字段，只能通过 `notice` 告知。

判断标准：页面明确要求登录/输入账号才显示的数字，就不是公开标价。

### 3. 告知由代码生成，模型只负责解释

`notice.py` 里的文案是常量，由字段和状态触发。不允许让模型自由生成告知——那会产出「大概需要登录吧」这种既不可执行也无法审计的表述。

模型生成的解释文本必须过 `synthesize.py` 的数字校验：任何在证据里找不到的数字，整句删除。

---

## 新增一家云厂商

**只改配置，不改代码**——这是架构的硬要求。如果发现需要改 Python 才能接入，说明抽象漏了，请先提 Issue 讨论。

步骤：

1. 在 `config/cloud_sources.yaml` 添加厂商条目：

```yaml
providers:
  yourcloud:
    display_name: 你的云
    official_domains: [www.yourcloud.com]
    products:
      your_product:
        display_name: 云服务器
        family: cloud_vm
        # 产品定位：individual / business / enterprise
        # 这是工程判断，不是官方事实，用于企业场景下提示轻量产品
        positioning: business
        purchase_entry: https://buy.yourcloud.com/...
        routes:
          - kind: product
            url: https://www.yourcloud.com/product/cvm
          - kind: pricing_doc
            url: https://www.yourcloud.com/document/pricing
```

2. 用健康检查确认可达：

```bash
python -m cloud_advisor.cli health
```

3. 真实跑一次，把结果贴进 PR：

```bash
python -m cloud_advisor.cli research "2核4G 预算 150 元/月" --providers yourcloud
```

请在 PR 里附上：抓到了几个页面、抽出了几条套餐、有没有截图、有没有产出告知。

**注意**：如果该站的定价表是前端渲染的非 `<table>` 结构，抽取会失败。这时正确的做法是记录「该页无表格结构」，而不是降级放宽锚定标准——后者会让错误价格混进结论，比抽不到更严重。

---

## 修改抽取规则

`extract.py` 的关键约束是**双路交叉校验**：规则抽取和模型抽取各出一份结果，只有能对上原文的才保留。

改这里之前请先跑：

```bash
python -m cloud_advisor.cli eval          # 30 题黄金问题集，秒级
python -m unittest discover -s tests -p "test_cloud_advisor.py"
```

`eval` 看的是过程指标（引用覆盖率、无依据率、告知覆盖率），它们能防回归，但**不能证明读数正确**。读数是否正确只有人工标注能验证，见下文。

---

## 提交前的检查清单

```bash
# 1. 单元测试：35 个不变量
python -m unittest discover -s tests -p "test_cloud_advisor.py"

# 2. 登录门槛五场景验收
python -m cloud_advisor.cli scenarios

# 3. 黄金问题集（过程指标）
python -m cloud_advisor.cli eval

# 4. 离线端到端：不联网、不调模型
python -m cloud_advisor.cli research "2核4G 预算 100 元/月" --fixture --no-llm --out build/smoke.md --html
```

四项全过再提 PR。CI 会在 Ubuntu + Windows、Python 3.11/3.12 上重复跑这些。

---

## 关于抽取准确率

改动了抽取逻辑的 PR，建议顺带做一次人工标注：

```bash
python -m cloud_advisor.cli label --limit 30    # 生成 CSV + 带截图的查看页
# 对照截图把 verdict 填成 ok / wrong
python -m cloud_advisor.cli accuracy --labels data/labels.csv
```

在 PR 描述里贴出准确率变化。**没有标注数据的"感觉更准了"不作为合入依据。**

---

## 代码风格

- 中文注释，解释「为什么」而不是「做了什么」——代码本身能看出做了什么
- 类型标注尽量完整，`from __future__ import annotations` 已在各模块启用
- 不引入新的重量级依赖。当前原则：能离线跑的优先，缺依赖时必须能优雅降级
- 不要用 `*.html` 这类过宽的 `.gitignore` 规则——曾经因此把界面文件排除在仓库外，clone 下来打开首页是 404

---

## 提交信息

用中文，格式：

```
feat: 简短描述做了什么
fix: 修了什么缺陷
docs: 文档变更
refactor: 不改变行为的重构
test: 测试相关
```

正文说明**为什么**要这么改，以及怎么验证的。如果修了一个 bug，写清它的表现和根因——尤其是那种"只在特定后端才暴露"的问题，下次遇到同类情况能快速定位。

---

## 数据使用边界（不接受相关 PR）

以下方向不会合入：

- 保存明文账号密码、Cookie 或支付信息
- 绕过登录、验证码、风控
- 代下单、代付款
- 用推测值填充无法核验的价格字段，哪怕标注为"估计"

这个项目的价值在于「说不确定」，而不是「什么都能答」。
