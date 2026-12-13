# 成员 3：非计算器规格试跑说明（零硬编码证据）

> 目的：证明总装流水线是通用产线，不是为计算器写死的。
> 产物：`deliverables/wordcount-auto`（文本统计 CLI）+ `deliverables/wordcount-auto-evidence`
> 生成命令：`build_project.py --spec cases/specs/wordcount.spec.json --profile cases/specs/wordcount.app.json ...`

## 一、换产品只换了三份输入

| 输入 | 计算器 | 文本统计 |
| --- | --- | --- |
| 规格 | `calculator.spec.json` | `wordcount.spec.json` |
| 产品画像 | `calculator.app.json` | `wordcount.app.json` |
| 模型回复（离线回放）| `replies/calculator/*.py` | `replies/wordcount/*.py` |

核心代码（`scaffold_contract.py` / `testgen.py` / `assembly.py` / `repair.py` /
`build_project.py` / `codegen.py`）**一行未改**，也没有任何计算器专用文件名、
关键词或特判分支。

## 二、产物与验收

```text
wordcount-auto/
├── main.py                       # 入口：split_words → summarize → format_summary
├── README.md
├── scaffold_contract.json        # 3 个模块：tokenizer / stats / formatting
├── app_manifest.json             # stage=verified
├── manifest.json
├── requirements.txt / requirements.lock
├── src/textstats/
│   ├── tokenizer.py              # split_words(text)
│   ├── stats.py                  # summarize(text)（import tokenizer）
│   └── formatting.py             # format_summary(summary)
└── tests/
    ├── test_tokenizer.py / test_stats.py / test_formatting.py
    ├── test_integration.py
    └── t_acc_cases.json          # ACC-01..04
```

运行：

```bash
python main.py "Hello world"        # words=2 chars=11
python main.py "IdeaFlow rocks"     # words=2 chars=14
python main.py ""                   # words=0 chars=0
python main.py                      # stderr: error: missing text，退出码 2
python -m unittest discover -s tests -p "test_*.py" -v
```

自检结果：13 个用例全绿、集成测试覆盖全部 3 个上游模块、`app_manifest.stage=verified`，
`tests.test_build_project` 还断言产物正文不含 `calccore` / `calculator` / `format_result`
等计算器字样。

T-ACC（policy v2，完整门禁）：`deliverables/wordcount-auto-evidence/tacc/TACC-V2-A1/acceptance_report.json`
`status=passed / exit=0`，8 项检查全 passed（functional_check、g1_engineering、anti_shell、
entry_behavior、integrity、case_execution、coverage、baseline），零计算器专用逻辑。

## 三、边界

- 只使用英文分词（规格 `non_goals` 已声明不做中文分词）；
- 与计算器产物一样，本机无模型凭据时业务源码来自离线回放录制；
- T-ACC 基线为成员 3 演练身份冻结，正式验收由成员 6 重新冻结；
- 该产物用于证明通用性，不作为验收 B 的签收对象（验收 B 使用计算器工程）。
