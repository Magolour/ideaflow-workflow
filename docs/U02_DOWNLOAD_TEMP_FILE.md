# U02 下载收尾临时文件定位（成员 5）

> 场景：浏览器下载工作台成品 ZIP 显示 100% 后，文件仍停留在 `.crdownload` 临时文件，未完成重命名。
> 排查日期：2026-12-20；实测运行：`output/member5-weekly`（入口 2 导入 `cases/specs/jiaowu.spec.json`）。

## 1. 服务端实测（排除残缺响应）

对 `GET /api/workspace/download?project_id=…&run_id=…&revision=1`（经 8080 聚合服务代理到编排器）实测：

| 项 | 实测值 |
| --- | --- |
| 状态码 | `200` |
| `Content-Type` | `application/zip` |
| `Content-Disposition` | `attachment; filename="ideaflow-INST-2026-0001-delivery.zip"` |
| `Content-Length` 头 | `29858` |
| 实际 body 字节数 | `29858`（一致） |
| ZIP 完整性 | `zipfile.ZipFile(...).testzip()` 返回 `None`，11 个条目可读 |

`modules/visualization/server.py::_proxy` 会读完整上游 body 后以准确的 `Content-Length` 重发；编排器
`agent.py::export_workspace_zip` 也设置了明确长度。**服务端没有少发字节或截断连接**。

## 2. 结论：为何看着停在临时文件

1. 旧前端用 `<a href="/api/workspace/download" download>` 直接导航下载。浏览器先写
   `*.crdownload`，等整个响应收完（显示 100%）后还要走本地收尾：**安全扫描（Edge SmartScreen /
   Defender）与重命名**。在用户点「保留」或扫描结束前，100% 但仍是 `.crdownload` 属浏览器侧收尾，
   不代表服务端未发完。
2. 直接导航还有一个观测缺陷：页面无法得知下载是否成功；HTTP 4xx/5xx 时浏览器会把 JSON 错误页
   当文件保存，用户也看不到阻断原因。
3. 与 U01 联动：下载请求不带工程/运行/修订身份，后端无法判定是否过期页面。

## 3. 修复（已随 U01 一起提交）

- 成品 ZIP 下载改为 **fetch 整包 → Blob → `a[download]` 保存**：只有完整接收成功才写入本地；
  非 2xx 解析 JSON 错误并在页面 toast；409/过期给出「页面已过期」提示并同步工程/运行上下文。
- 单文件下载同样走绑定参数与错误处理。
- 下载提示中说明：若浏览器显示 `.crdownload` 或「保留」，需在下载栏点「保留」等待系统扫描完成。
- 下载携带 `project_id` / `run_id` / `revision`（`revision` 取后端提供的 `revision`，否则取工程代次 `active_epoch`）。

## 4. 验证

- `node --check modules/visualization/web/app.js` → OK
- `python -m unittest discover -s tests -p test_visualization.py` → 78 tests OK
  （含 `test_download_binding_query_and_stale_conflict`、`test_acceptance_layers_render_states`）
- 工作台实测 headers / 大小 / ZIP 完整性见 §1。

## 5. 环境边界

本机未安装 Playwright，无法在本轮真实验收中生成 T-ACC 浏览器截图；截图证据链路（`/api/tacc/evidence`
路由 + 验收分层卡片的截图预览）已由单测与路由实测覆盖，实际 `web_evidence.json` 截图预览待装有
Playwright 的终验环境复核。
