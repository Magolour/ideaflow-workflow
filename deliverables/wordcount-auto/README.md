# IdeaFlow WordCount

纯标准库命令行文本统计工具：输出小写单词数与字符数，零计算器专用逻辑。

本工程由 IdeaFlow 自动装配生成：业务模块、配对单测、跨模块集成测试、入口与契约清单由流水线按 `scaffold_contract.json` 落盘，本 README 由 `app_manifest.json` 渲染。

## 环境要求

- python>=3.11
- 无第三方依赖，标准库即可运行

## 运行

```bash
python main.py <参数>
```

## 使用示例

| 命令 | 期望输出 | 退出码 |
| --- | --- | --- |
| `python main.py "Hello world"` | `words=2 chars=11` | 0 |
| `python main.py "IdeaFlow rocks"` | `words=2 chars=14` | 0 |
| `python main.py ""` | `words=0 chars=0` | 0 |
| `python main.py "Hello, world! 2026"` | `words=3 chars=18` | 0 |
| `python main.py` | `error: missing text` | 2 |

## 测试

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

单测按模块配对生成（`tests/test_<module>.py`），集成测试覆盖入口对全部上游模块的调用链。

## 工程结构

```text
app_manifest.json
main.py
requirements.lock
requirements.txt
scaffold_contract.json
src/textstats/__init__.py
src/textstats/formatting.py
src/textstats/stats.py
src/textstats/tokenizer.py
tests/__init__.py
tests/t_acc_cases.json
tests/test_formatting.py
tests/test_integration.py
tests/test_stats.py
tests/test_tokenizer.py
```

## 契约

- `scaffold_contract.json`：阶段 1 工程骨架与共享接口契约；
- `app_manifest.json`：成品运行清单（启动命令、探活、功能测试、用户剧本）；
- `tests/t_acc_cases.json`：ACC 验收项到可执行用例的映射。
