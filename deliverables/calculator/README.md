# Calculator

一个只使用 Python 标准库的命令行四则运算计算器。

## 运行

```bash
python arith.py "3 + 4"
```

预期输出：

```text
7
```

支持一个 `+`、`-`、`*` 或 `/`，支持整数、小数和带负号的操作数。
除法按实数计算，整数结果显示整数，其他结果保留四位小数。

## 示例

```text
python arith.py "3 + 4"      -> 7
python arith.py "-2.5 * 4"   -> -10
python arith.py "7 / 2"      -> 3.5000
python arith.py "1 / 3"      -> 0.3333
python arith.py "1 / 0"      -> error: division by zero（退出码非 0）
python arith.py "2 +"        -> error: invalid expression（退出码非 0）
```

## 可导入接口

```python
from arith import evaluate
evaluate("7 / 2")  # 3.5
```

## 文件

- `arith.py`：命令行入口和 `evaluate(expression)`
- `ops.py`：四则运算与结果格式化
- `requirements.txt` / `requirements.lock`：本工程无第三方依赖
- `manifest.json`：交付清单与哈希
