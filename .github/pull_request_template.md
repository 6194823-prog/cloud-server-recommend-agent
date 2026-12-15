## 改了什么

<!-- 一两句话说清。不要罗列文件，说意图。 -->

## 为什么

<!-- 解决的什么问题？如果是修 bug，说明它的表现和根因。 -->

## 怎么验证的

请勾选已完成的检查：

- [ ] `python -m unittest discover -s tests -p "test_cloud_advisor.py"`
- [ ] `python -m cloud_advisor.cli scenarios`
- [ ] `python -m cloud_advisor.cli eval`
- [ ] `python -m cloud_advisor.cli research "..." --fixture --no-llm`（离线端到端）

如果改动了抽取逻辑：

- [ ] 做过人工标注，并在此贴出准确率变化

```
改前：总体 __%  | 改后：总体 __%
（命令：python -m cloud_advisor.cli accuracy --labels data/labels.csv）
```

## 是否影响项目约束

- [ ] 没有引入推测值填充价格字段
- [ ] 新平台接入只改了 `config/cloud_sources.yaml`
- [ ] 告知文案仍由代码生成，未交给模型自由生成

## 其他

<!-- 已知限制、后续计划、截图等 -->
