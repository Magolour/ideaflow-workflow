# QA 门禁使用与验收边界

本次加固对应 WEEKLY_WORKFLOW_PLAN_V2.2 成员6。判定器不复用装配、打包实现。当前仓库基线为 `672a235`，该提交已移除 ReqRound，不能将缺失模块计为通过。

## G1 / G2

- G1 在启动前核对 `manifest.files` 的路径、SHA-256 与大小，项目内容与清单不一致直接失败，且不执行生成代码；`src` 下新增但未写入清单的 `.py` 也视为不一致。
- 服务型项目走 HTTP 探活；CLI 项目在 manifest 声明 `artifact_type: cli`、`smoke_cmd`、`smoke_expect_stdout`，G1 执行两次命令，G2 解压后同样执行；CLI 包不要求 `run.bat` / `run.sh` / `project.bundle`。
- G1 在临时项目副本、全新 venv 中验证；不继承宿主 Python 包。清除 Python/Conda 配置及常见凭证环境变量，安装锁定依赖，执行模块导入、启动、HTTP 200 探活、停止和重启。
- G2 对最终 ZIP 的字节副本验证，不重新打包；结束时复核原路径哈希。交付确认接口仍须在下载/确认时重新检查该哈希，不能只相信旧报告。
- ZIP 在读取成员数据前检查大小、数量、目录穿越、Windows 保留名、大小写冲突、重复条目、链接和加密项；二进制、UTF-16 和大文件也扫描密钥模式。
- manifest 文件项必须声明唯一安全路径、SHA-256 和整数大小；文件全集与包一致。
- Git bundle 必须可独立克隆、通过 fsck，完整提交号及提交文件字节必须与包一致。manifest 和 bundle 本身不参与 Git 文件比对，避免自引用；manifest 提供 `release_tag` 时，tag 必须指向同一提交。
- G2 实际解压、建立干净环境、启动与重启，并执行 README 对应命令及本平台启动脚本（run.bat / run.sh）。
- 同一 attempt 不允许覆盖或并发重判；重试使用新 attempt_id。已有装配产物可在同一 attempt 目录内，但已有门禁证据会拒绝复用。
- 必要检查未验证则失败。仅 Docker（P1）和首次未提供 expected_sha256 的下载哈希对比可记 not_verified；后者不代表已验证下载接口。

```bash
python modules/orchestrator/python/release_gate.py g1 --project projects/demo --run-id RUN1 --attempt-id G1-A1
python modules/orchestrator/python/release_gate.py g2 --zip release.zip --run-id RUN1 --attempt-id G2-A1
python modules/orchestrator/python/release_gate.py g2 --zip downloaded.zip --expected-sha256 <报告哈希> --run-id RUN1 --attempt-id G2-A2
```

报告和命令日志写到 `artifacts/<attempt_id>/`。异常默认失败并留报告；非法 attempt 或已有证据属于调用错误，不覆盖原报告。

## 当前支持范围与安全边界

- 锁文件目前支持逐行 `name==version`；拒绝路径、URL、安装选项和未锁定版本。只安装 wheel、不自动安装未列入锁文件的依赖，安装后执行 pip check。标准库项目可使用只有注释的空锁文件。
- Python 声明支持主次版本或准确补丁版本。G2 的启动/重启超时可用 `--timeout` 调整（默认 30 秒）。
- README 需有独立的 Python 命令行（与 manifest 对应），或明确提及本平台启动脚本；任意复杂 shell 文档不自动推断。
- venv 和临时目录不是恶意代码安全沙箱。执行不可信生成代码应在专用低权限工作机/容器进行；当前实现不能保证阻止恶意文件访问、网络访问或所有脱离父进程的子进程。
- 本次未验证真实模型全链路、成员4交付确认接口、发布 tag、Docker、无头 Edge 第14/15条。不得据此宣布项目整体企业级验收完成。

## CI

在 Python 3.11 的干净虚拟环境中执行以下两条命令。Basic checks 的 Windows 和 Ubuntu 作业使用同一份依赖清单。

```bash
python -m pip install -r requirements-dev.txt
python scripts/ci_guard.py --json artifacts/ci/report.json
```

本轮运行产物与装配工程的复核步骤见 [成员 6 独立验收记录](../eval/MEMBER6_ACCEPTANCE.md)。

分组：root、requirements、visualization、orchestrator。后两组与 root 有意重叠，不可相加当成独立用例总数。ReqRound 已被上游删除。单组默认超时 1800 秒，可用 `--timeout` 覆盖；根仓包含真实 Web/浏览器慢用例，900 秒会在完整执行前终止进程。

`ci_unittest.py` 记录发现与实际执行的完整用例 ID、失败原因及数量；CI 不再凭终端中的 OK 文本放行。零用例、执行缺失、重复执行、漏套件、失败、错误、跳过、预期失败、异常退出均拒绝。正式 CLI 不支持跳过白名单。CI 在 Windows 与 Linux 各跑一次（计划书要求），各自保存报告；本机 Windows 结果不能代替 Linux CI 实测。

## 契约变更

本次收紧 not_verified 放行规则，且 G2 无法读取文件时失败报告允许缺少 sha256（不能伪造哈希）。这是语义变更，按 gate_report/v2 候选提请成员1/4/5确认，不能声称团队已经冻结。旧报告需保留，不得据新规则自动追认旧 passed。
