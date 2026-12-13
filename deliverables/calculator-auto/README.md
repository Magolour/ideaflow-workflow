# IdeaFlow Calculator

纯标准库命令行四则运算计算器：支持优先级与括号，除零与非法表达式有明确错误语义。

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
| `python main.py "3 + 4"` | `7` | 0 |
| `python main.py "-2.5 * 4"` | `-10` | 0 |
| `python main.py "7 / 2"` | `3.5000` | 0 |
| `python main.py "1 / 3"` | `0.3333` | 0 |
| `python main.py "1 + 2 * 3"` | `7` | 0 |
| `python main.py "(1 + 2) * 3"` | `9` | 0 |
| `python main.py "1 / 0"` | `error: division by zero` | 1 |
| `python main.py "2 +"` | `error: invalid expression` | 1 |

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
src/calccore/__init__.py
src/calccore/formatting.py
src/calccore/ops.py
src/calccore/parser.py
tests/__init__.py
tests/t_acc_cases.json
tests/test_formatting.py
tests/test_integration.py
tests/test_ops.py
tests/test_parser.py
```

## 契约

- `scaffold_contract.json`：阶段 1 工程骨架与共享接口契约；
- `app_manifest.json`：成品运行清单（启动命令、探活、功能测试、用户剧本）；
- `tests/t_acc_cases.json`：ACC 验收项到可执行用例的映射。
