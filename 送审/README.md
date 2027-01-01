# IdeaFlow 送审材料导读

本目录用于集中存放《软件工程与项目实践》课程团队项目（第 7 组）**IdeaFlow 多智能体人机协同软件工程工作台**的送审与答辩辅助材料。

---

## 一、目录清单

| 类别 | 路径 / 文件 | 说明 | 状态 |
| --- | --- | --- | --- |
| **预答辩 PPT**（必须） | [`./IdeaFlow_预答辩汇报.pptx`](./IdeaFlow_预答辩汇报.pptx) | 全组预答辩汇报 PPT，**逐页讲稿已内嵌至备注（Notes）栏**，第 12 页内嵌完整产品实机演示视频 | 已就绪 |
| **工程笔记（含流程图）** | [`./工程笔记/项目迭代与工程笔记.md`](./工程笔记/项目迭代与工程笔记.md) | 457 次提交的五大演进流程图、端到端闭环架构图、6+1 审稿门禁流、双案例排错清单（教务系统 v2 + Snake v2.0）与工程经验沉淀 | 已就绪 |
| **仓库根说明** | [`../README.md`](../README.md) | 含「送审」必选章节、核心特性、架构说明、快速开始与完整文档索引 | 已就绪 |
| **契约与验收规范** | [`../contracts/README.md`](../contracts/README.md) · [`../docs/testing_policy.md`](../docs/testing_policy.md) | `contracts/v2` 公共契约体系与 T-ACC 独立验收考纲 | 已就绪 |
| **案例规格示例** | [`../docs/testing/jiaowu/`](../docs/testing/jiaowu/) · [`../cases/specs/`](../cases/specs/) | 高校教务管理系统需求/规格与标准计算器样本 | 已就绪 |

---

## 二、案例项目链接汇总

1. **高校教务管理系统 v2（复杂全栈 Web 端到端闭环案例）**
   - GitHub 地址：[`https://github.com/Magolour/ideaflow-jiaowu-system`](https://github.com/Magolour/ideaflow-jiaowu-system)
   - 核心指标：10 模块 / 98 条冻结 ACC / 30+ 任务 / 621 项单测全通过 / 8/8 网页真机探活 0 报错 / 最终语义评审抓出 2 处真实边界 Bug 并闭环 / 交付确认 `DLV-0008` / 交付后定向返修 `T10`（183 秒完成复验）。
2. **贪吃蛇 Web v2.0（Snake v2.0）**
   - GitHub 地址：[`https://github.com/Magolour/ideaflow-snake-web`](https://github.com/Magolour/ideaflow-snake-web)
   - 核心指标：验证前端静态资产/共享路径约束、DAG 拓扑规整、前端非 Python ACC 页级探活与交付后重开返修闭环。

---

## 三、送审与提交前核对清单（对照课程要求）

### 【1】送审准备
- [ ] 在群文件 `<过程记录表>` 的 Sheet `<TW 团队项目>` 填写：
  - `TWGIT URL1 (WF4SE)`：平台 GitHub 全地址（`https://github.com/Magolour/ideaflow-workflow`）
  - `TW GIT URL2 (SE PRJ)`：案例项目 GitHub 全地址（多个案例用英文分号 `;` 分隔）
- [x] 将最终版预答辩 PPT（确认**讲稿已写入备注栏**，含第 12 页产品演示视频）放入本目录（`./送审/`）
- [x] 更新根 `README.md` 与本文件中的案例项目 GitHub 链接及 PPT 精确文件名并推送至 GitHub

### 【2】群文件提交准备（`<003Teamwork>/<Bx>`）
- [ ] **代码**：打包平台最新代码为 `code.zip` 或 `code.rar`（**不含 `.git` 历史、不含 `送审/` 目录、不含案例项目**）
- [ ] **答辩**：上传与 Git `送审/` 目录一致的 PPT 及辅助材料（视频、工程笔记等）
- [ ] **贡献**：按 B0 模板填写并提交 `贡献分配表.csv`
