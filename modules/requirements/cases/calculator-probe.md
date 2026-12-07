# 命令行计算器验收探针

做一个只用 Python 标准库的命令行四则运算计算器，支持 `+`、`-`、`*`、`/`，除零报错并返回非 0 退出码。

首版验收必须包含完整可执行命令：

- 运行 `python -B eval/arith_check.py --target arith.py --count 400 --seed 20261130`，400/400 通过。
- 运行 `python arith.py 3 + 4`，标准输出为 7。

约束：只用标准库，不引入第三方依赖；错误输出到 stderr，正常输出到 stdout。
