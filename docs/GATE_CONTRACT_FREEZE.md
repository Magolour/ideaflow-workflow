# 门禁契约变更候选（gate_report v2）

依据 WEEKLY_WORKFLOW_PLAN_V2.2；本次是安全语义收紧，尚未获得成员1/4/5联合确认，不能视为已经冻结。

## 字段与语义

报告继续使用 `gate/run_id/attempt_id/status/target/checks/evidence_dir/started_at/finished_at/operator`，可选 `parent_run_id`。

- 必需检查全部 passed 才可通过；任意 failed 或必需项 not_verified 都阻断。
- 仅 docker（P1）、首次判定缺少 expected_sha256 的 expected_hash 可 not_verified，且必须带原因。
- G2 passed 必须有最终 ZIP SHA-256；无法读取 ZIP 的 failed 报告不伪造哈希。
- 同一 attempt 已有门禁证据或正在执行时拒绝覆盖；重试新建 attempt_id。装配产物与门禁仍使用同一 artifacts/<attempt_id>/ 约定。
- G2 新增 clean_start、zip_unchanged，以及运行环境、启动、重启、README 命令、启动脚本的真实验证证据。
- Git 验证从 list-heads 升为独立克隆、fsck、完整提交号及提交内容比对。
- 交付确认必须由成员4验证当前版本及实时下载 ZIP 哈希；旧 passed 不能替代确认时校验。

## 契约文件哈希

以下哈希按 LF 归一化后的字节计算；Windows 检出为 CRLF 不影响校验。

| 文件 | SHA-256 |
| --- | --- |
| `contracts/v2/gate_report.schema.json` | `476917f8ee677c2e80818dff354afaf08658d42b2f10c6ea47bed255ede089d4` |
| `contracts/examples/gate_report.g1.normal.json` | `359173df86436fcb9cf5f0f6e798f0d852bc224422d23f62dab488a133becb6b` |
| `contracts/examples/gate_report.g2.normal.json` | `8957c4a80d3b262fcc9a1a288de11560e285f07ff0a729c599a26949132d8869` |
| `contracts/examples/gate_report.invalid.json` | `f8bd4f716f54c94c710266f4fbafaa0624fe1c049a08f4ae09820548bea7c296` |

旧示例只用于字段格式演示，不代表本次真实运行结果或完整准入证据。

## 协作确认

成员1确认范围；成员3确认完整 Git 提交、锁文件及脚本兼容；成员4确认失败回流、只读终态及实时下载哈希绑定；成员5确认新增检查项与错误展示。以上均待团队确认，本次不代签。

实际用法和已知安全边界见 `docs/QA_GATE.md`。
