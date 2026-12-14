"""角色 Agent：统一接口与离线实现。

真实模型适配器在后续部分接入，接口保持不变：
``agent.respond(stage, role, context) -> dict``。
这样离线演示、单元测试和真实调用走同一条流程。
"""

from __future__ import annotations

import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Protocol

from .contracts import ContractError, normalize_question, validate_stances, validate_synthesis
from .features import normalize_features
from .roles import DISCUSSION_ROLES, Role
from .runner import AgentRunner, current_turn, metered_call


class Agent(Protocol):
    name: str

    def respond(self, stage: str, role: Role, context: dict[str, Any]) -> dict[str, Any]:
        ...


def brief(idea: str, limit: int = 32) -> str:
    """取想法摘要，用于模板中引用原始输入。"""
    text = re.sub(r"\s+", "", idea).strip("。！？!?，,")
    return text if len(text) <= limit else text[:limit] + "…"


def _claim_of(claims: list[dict[str, Any]], role_id: str, index: int = 0) -> dict[str, Any] | None:
    rows = [row for row in claims if row.get("role") == role_id]
    if not rows:
        return None
    return rows[min(index, len(rows) - 1)]


class MockAgent(AgentRunner):
    """离线角色模拟：内容由模板与关键词生成，行为与真实模型一致地受契约约束。

    它不是“假装很聪明”的模型，而是让流程、校验、编号、状态机可以在没有
    API Key 的环境里完整跑通，并作为真实模型的回归基线。
    """

    name = backend = "mock"
    live = False

    def _generate(self, stage: str, role: Role, context: dict[str, Any]) -> dict[str, Any]:
        if stage == "human_review":
            # 离线澄清夹具只能整理自身提出的两个事实题。
            facts = set(self._clarify(role)["questions"])
            return {"items": [
                {"id": row["id"], "action": "human",
                 "questions": [{"text": row["text"], "options": []}]}
                if context.get("stage") == "clarify" and row["text"] in facts
                else {"id": row["id"], "action": "discuss"}
                for row in context["items"]]}
        if stage == "clarify":
            return self._clarify(role)
        if stage == "features":
            return self._features(context)
        if stage == "respond":
            return self._respond(role, context)
        if stage == "review":
            return self._review(role, context)
        if stage == "counterexample":
            return self._counterexample(context)
        if stage == "diverge":
            return self._diverge(role, context)
        if stage == "critique":
            return self._critique(role, context)
        if stage == "sign":
            return self._sign(role, context)
        if stage == "synthesize":
            return self._synthesize(context)
        raise ValueError(f"MockAgent 不支持阶段：{stage}")

    # ---------- 首轮澄清 ----------

    @staticmethod
    def _features(context: dict[str, Any]) -> dict[str, Any]:
        idea = str(context.get("idea") or "")
        if "微信" in idea:
            names = ["聊天会话", "好友通讯录", "消息通知", "群聊", "朋友圈", "登录注册"]
        else:
            names = ["需求录入", "列表与检索", "详情查看", "提交与审批", "通知提醒", "统计导出"]
        items = context.get("snapshot", {}).get("items", [])
        refs = [item["id"] for item in items
                if item.get("type") == "requirement"] or [
                    item["id"] for item in context.get("claims", [])] or [
                    item["id"] for item in context.get("options", [])]
        ref = refs[0] if refs else ""
        return {
            "features": [
                {"name": name, "description": f"提供{name}能力",
                 "source_refs": [ref] if ref else [], "inferred": True,
                 "priority": "high"}
                for name in names
            ],
        }

    @staticmethod
    def _clarify(role: Role) -> dict[str, Any]:
        """只提“没有答复就无法继续”的问题，每个想法最多问一轮。"""
        questions = [
            "这个想法最终由谁验收？",
            "首版的交付期限是什么时候？",
        ]
        return {"role": role.id, "claims": [], "assumptions": [],
                "objections": [], "questions": questions}

    # ---------- 独立发散 ----------

    def _diverge(self, role: Role, context: dict[str, Any]) -> dict[str, Any]:
        text = brief(context["idea"])
        builders = {
            "ba": self._ba,
            "user": self._user,
            "tech": self._tech,
            "innovation": self._innovation,
            "risk": self._risk,
            "skeptic": self._skeptic,
        }
        return builders[role.id](text)

    @staticmethod
    def _ba(text: str) -> dict[str, Any]:
        return {
            "role": "ba",
            "claims": [
                {"text": f"问题定义应收窄为「{text}」这一条主线，首版不覆盖衍生场景",
                 "reason": "原始描述只给出目标，没有提出运营、商业化或跨组织的需求",
                 "evidence": "fact", "assumes": [0]},
                {"text": "至少需要一个可量化的成功指标，否则无法判断首版是否有效",
                 "reason": "当前描述是功能导向，缺少可验证的验收目标",
                 "evidence": "rule", "assumes": []},
            ],
            "assumptions": [
                {"text": "目标用户集中在同一组织或社群内，需求频次稳定",
                 "verify_by": "访谈 5 名目标用户，记录最近一次同类行为"},
            ],
            "questions": [],  # 首轮澄清已收集验收责任。
        }

    @staticmethod
    def _user(text: str) -> dict[str, Any]:
        return {
            "role": "user",
            "claims": [
                {"text": "首次使用的关键路径应控制在 3 步以内，否则多数用户会在中途放弃",
                 "reason": "同类工具的首屏路径普遍不超过 3 步，超过后完成率明显下降",
                 "evidence": "rule", "assumes": [0]},
                {"text": "用户的真实动机是省时间而不是功能多，功能列表越长迁移成本越高",
                 "reason": "迁移成本来自学习新流程，而不是缺少功能",
                 "evidence": "value", "assumes": []},
            ],
            "assumptions": [
                {"text": "用户愿意在手机端完成完整流程，不需要桌面端",
                 "verify_by": "5 人可用性测试，记录完成率与放弃点"},
            ],
            "questions": ["用户现在用什么方式解决同一个问题？"],
        }

    @staticmethod
    def _tech(text: str) -> dict[str, Any]:
        return {
            "role": "tech",
            "claims": [
                {"text": "首版用单体服务加关系型数据库即可，先不引入消息队列和微服务",
                 "reason": "没有高并发与异步任务的证据，提前拆分只会增加联调成本",
                 "evidence": "rule", "assumes": [0]},
                {"text": "所有外部依赖都应可替换，避免被单一平台接口锁死",
                 "reason": "平台审核与接口变更是最常见的上线阻塞",
                 "evidence": "rule", "assumes": []},
            ],
            "assumptions": [
                {"text": "首版日活低于 1000，单体服务足以支撑",
                 "verify_by": "按目标组织规模做容量估算"},
            ],
            "questions": ["是否必须接入某个指定平台或已有账号体系？"],
        }

    @staticmethod
    def _innovation(text: str) -> dict[str, Any]:
        return {
            "role": "innovation",
            "claims": [
                {"text": "以组织或标签为维度的定向匹配，比全站搜索更有差异",
                 "reason": "垂直场景的转化取决于供给密度，而不是功能数量",
                 "evidence": "value", "assumes": [0]},
                {"text": "先做一个可以被截图传播的单点功能，比一次性做全流程更容易获得首批用户",
                 "reason": "冷启动阶段的口碑来自一个具体可感知的能力",
                 "evidence": "value", "assumes": []},
            ],
            "assumptions": [
                {"text": "同一组织内的供给密度足够形成匹配",
                 "verify_by": "统计现有渠道的日成交量"},
            ],
            "questions": ["有没有一个别人做过但体验很差的环节可以切入？"],
        }

    @staticmethod
    def _risk(text: str) -> dict[str, Any]:
        return {
            "role": "risk",
            "claims": [
                {"text": "内容审核与线下纠纷是首版最大的非技术风险，需要免责声明与举报入口",
                 "reason": "涉及用户发布与线下交付的产品，投诉集中在信息真实性与责任划分",
                 "evidence": "assumption", "assumes": [0]},
                {"text": "首版若承诺具体交付时效，会放大不可控的履约风险",
                 "reason": "履约依赖第三方，超出团队控制范围",
                 "evidence": "rule", "assumes": []},
            ],
            "assumptions": [
                {"text": "用户生成内容需要审核，否则会出现违规与纠纷",
                 "verify_by": "查阅平台内容规范与历史投诉记录"},
            ],
            "questions": ["出现虚假信息或纠纷时由谁处理，处理时限是多少？"],
        }

    @staticmethod
    def _skeptic(text: str) -> dict[str, Any]:
        return {
            "role": "skeptic",
            "claims": [
                {"text": f"若目标用户已在现成渠道完成同类交易，平台上线首月很难获得有效供给，功能完整也无法留存",
                 "reason": "反例：班级群里已有稳定的二手交易习惯，发一条消息的成本远低于注册与发布",
                 "evidence": "rule", "assumes": [0]},
                {"text": "当前讨论没有界定「不做什么」，范围会随着讨论不断膨胀",
                 "reason": "缺少非目标约束时，每个角色都会把自己的关注点加入首版",
                 "evidence": "rule", "assumes": []},
            ],
            "assumptions": [
                {"text": "现有替代渠道的摩擦成本足以让用户愿意迁移",
                 "verify_by": "对比现有渠道完成一次交易的步骤数与耗时"},
            ],
            "questions": ["第一批供给从哪里来，由谁负责拉新？"],
        }

    # ---------- 结构化批判 ----------

    def _critique(self, role: Role, context: dict[str, Any]) -> dict[str, Any]:
        claims = context["claims"]
        plans = {
            "ba": ("innovation", 0, "major",
                   "定向匹配依赖供给密度，首版用户量不足以支撑这个差异化前提",
                   "差异化无法在第一版被验证，投入的运营成本没有回收路径"),
            "user": ("tech", 0, "minor",
                   "单体架构不阻碍体验，但 3 步路径需要前端交互提前定稿",
                   "否则技术实现完成后还要返工交互，延长交付周期"),
            "tech": ("user", 0, "major",
                   "3 步是体验目标，不是可验收指标，无法判断是否达成",
                   "验收阶段会因为没有量化口径产生争议"),
            "innovation": ("ba", 0, "major",
                   "范围收窄过头会把可感知的差异化一起砍掉，回到同质化工具",
                   "首版没有记忆点，获客只能依赖补贴"),
            "risk": ("tech", 1, "major",
                   "依赖可替换意味着要多写一层适配，首版工作量被低估",
                   "联调时间挤压验收时间，风险转移到交付阶段"),
            "skeptic": ("ba", 0, "blocking",
                   "范围收窄没有配套的非目标清单，无法阻止后续需求膨胀",
                   "每轮讨论都可以合法地新增范围，最终无法按期交付"),
        }
        owner, index, severity, text, consequence = plans[role.id]
        target = _claim_of(claims, owner, index)
        objections = []
        if target:
            objections.append({"target": target["id"], "text": text,
                               "consequence": consequence, "severity": severity})
        if role.id == "skeptic" and len(claims) > 2:
            second = _claim_of(claims, "innovation", 1)
            if second:
                objections.append({
                    "target": second["id"],
                    "text": "单点传播功能没有说明传播对象与动机，可能只是内部自嗨",
                    "consequence": "获客假设不成立时，首版无法验证真实需求",
                    "severity": "major",
                })
        questions = []
        if role.id == "skeptic":
            questions = ["阻断异议解除前，是否允许先按 A 方案开发？"]
        output: dict[str, Any] = {"role": role.id, "claims": [], "assumptions": [],
                                  "objections": objections, "questions": questions}
        if role.id == "user":
            output["position_changed"] = {
                "from": "agree", "to": "conditional",
                "why": "在未量化路径步骤之前，不能确认体验目标可以达成",
            }
        return output

    # ---------- 收敛：回应异议、整合复核、伪共识反例 ----------

    def _respond(self, role: Role, context: dict[str, Any]) -> dict[str, Any]:
        mine = [row for row in context["objections"] if row["target_role"] == role.id]
        responses = []
        for row in mine[:2]:
            text = row["text"]
            if row["severity"] == "blocking":
                position, argument, evidence = "accept", "接受该异议，在方案中补齐对应内容", "rule"
            elif "同质化" in text:
                position, argument, evidence = ("refute",
                                                "收窄范围不等于放弃差异化，差异化能力保留在候选方案 B/C",
                                                "rule")
            elif "供给" in text:
                position, argument, evidence = ("conditional",
                                                "认可供给是前提，但需用数据验证后才能判定",
                                                "assumption")
            elif "单体架构" in text:
                position, argument, evidence = ("refute",
                                                "首版没有高并发证据，单体架构不阻碍体验目标",
                                                "rule")
            elif "单点传播" in text:
                position, argument, evidence = ("refute",
                                                "传播能力已登记为后续版本，不影响首版闭环",
                                                "rule")
            elif "可验收" in text:
                position, argument, evidence = "accept", "接受，改写为可量化的验收项", "rule"
            elif "可替换" in text:
                position, argument, evidence = "accept", "接受，首版增加一层适配并计入工作量", "rule"
            elif row.get("divergence") == "fact":
                position, argument, evidence = ("conditional", "认可问题，但需要先补充证据才能定论",
                                                "assumption")
            else:
                position, argument, evidence = ("refute",
                                                "该异议针对的前提在首版范围外，不构成本期约束",
                                                "rule")
            responses.append({"objection": row["id"], "position": position,
                              "argument": argument, "evidence": evidence})
        return {"role": role.id, "claims": [], "assumptions": [], "objections": [],
                "responses": responses, "questions": []}

    def _review(self, role: Role, context: dict[str, Any]) -> dict[str, Any]:
        adopted = set(context.get("adopted", []))
        not_adopted = set(context.get("not_adopted", []))
        reviews = []
        for claim in context.get("claims", []):
            if claim["id"] in adopted:
                verdict, note = "preserved", "意见已写入决策，未被歪曲"
            elif claim["id"] in not_adopted:
                verdict, note = "deferred", "已登记为未采纳，理由可查"
            else:
                verdict, note = "preserved", "整合稿保留该主张，未发现失真"
            reviews.append({"claim": claim["id"], "verdict": verdict, "note": note})
        return {"role": role.id, "claims": [], "assumptions": [], "objections": [],
                "reviews": reviews, "questions": []}

    def _counterexample(self, context: dict[str, Any]) -> dict[str, Any]:
        return {
            "role": "skeptic",
            "claims": [{
                "text": "全体一致本身值得怀疑：首版若拿不到首批供给，讨论中的共识无法转化为真实使用",
                "reason": "反例：同类产品在冷启动阶段失败的原因通常是供给不足，而不是方案设计缺陷",
                "evidence": "rule", "assumes": [],
            }],
            "assumptions": [], "objections": [], "questions": [],
        }

    # ---------- 方案签署 ----------

    def _sign(self, role: Role, context: dict[str, Any]) -> dict[str, Any]:
        options = {row["key"]: row["id"] for row in context["options"]}
        table = {
            "ba": [("A", "agree", "范围可控，能最早验证需求真实性", ""),
                   ("B", "conditional", "接受体验优化，但需先确认审核责任归属", "审核责任人写入确认书"),
                   ("C", "oppose", "运营投入超出首版可承受范围", "")],
            "user": [("A", "conditional", "核心路径可用，但需量化 3 步目标", "把 3 步写成验收项"),
                     ("B", "agree", "体验优先符合使用预期", ""),
                     ("C", "unreviewed", "尚未看到运营方案细节", "")],
            "tech": [("A", "agree", "技术风险最低", ""),
                     ("B", "oppose", "实时通信会增加联调与运维成本", ""),
                     ("C", "conditional", "定向匹配需要额外索引设计", "索引方案先评审")],
            "innovation": [("A", "oppose", "没有差异化，难以获得首批用户", ""),
                           ("B", "agree", "可通过体验形成口碑", ""),
                           ("C", "agree", "供给密度是核心变量", "")],
            "risk": [("A", "conditional", "需补免责声明与举报入口", "上线前完成合规检查"),
                     ("B", "oppose", "纠纷面扩大且缺少处理人力", ""),
                     ("C", "conditional", "运营激励可能带来刷量", "设置反刷量规则")],
            "skeptic": [("A", "conditional", "只在供给问题有答案后成立", "首批供给来源明确"),
                        ("B", "oppose", "体验优化无法解决冷启动", ""),
                        ("C", "oppose", "运营优先把最大不确定性放在首版", "")],
        }
        stances = []
        for key, stance, reason, condition in table[role.id]:
            if key not in options:
                continue
            stances.append({"option": options[key], "stance": stance,
                            "reason": reason, "condition": condition})
        return {"role": role.id, "stances": stances}

    # ---------- 整合 ----------

    def _synthesize(self, context: dict[str, Any]) -> dict[str, Any]:
        text = brief(context["idea"])
        claims = context["claims"]
        pick = lambda role, index=0: (
            _claim_of(claims, role, index)["id"] if _claim_of(claims, role, index) else None)

        options = [
            {"key": "A", "name": "最小可交付闭环",
             "scope": ["想法输入与结构化整理", "核心流程走通并产出可查看的结果", "基础记录与导出"],
             "cost_days": "8-12", "risk": "低",
             "tradeoffs": "功能最少，但能最快拿到真实反馈",
             "based_on": [item for item in (pick("ba"), pick("tech")) if item]},
            {"key": "B", "name": "体验优先",
             "scope": ["A 的全部范围", "关键路径压缩到 3 步以内", "空状态与异常路径处理"],
             "cost_days": "15-20", "risk": "中",
             "tradeoffs": "留存更好，但首批供给问题仍未解决",
             "based_on": [item for item in (pick("user"), pick("user", 1)) if item]},
            {"key": "C", "name": "运营优先",
             "scope": ["A 的全部范围", "面向组织或标签的定向匹配", "邀请与激励流程"],
             "cost_days": "18-25", "risk": "中高",
             "tradeoffs": "需要持续运营投入，冷启动不确定性最大",
             "based_on": [item for item in (pick("innovation"), pick("innovation", 1)) if item]},
        ]
        decisions = [
            {"scope": "首版范围", "choice": "以 A 为基线，B 中已量化的体验项择优并入",
             "reason": "阻断异议集中在供给与范围，A 能最快验证需求是否真实存在",
             "based_on": [item for item in (pick("ba"), pick("tech")) if item]},
            {"scope": "成功指标", "choice": "首周完成核心流程的用户数 ≥ 20，次日回访率 ≥ 30%",
             "reason": "两项都能从现有数据直接统计，不依赖额外埋点体系",
             "based_on": [item for item in (pick("ba", 1), pick("user")) if item]},
        ]
        not_adopted = [
            {"claim": pick("innovation", 1) or "", "reason": "首版聚焦核心流程，传播能力留到后续版本"},
            {"claim": pick("risk", 1) or "", "reason": "已由非目标与免责声明覆盖，不单独立项"},
        ]
        not_adopted = [row for row in not_adopted if row["claim"]]
        non_goals = [
            {"item": "在线支付与履约", "reason": "涉及第三方资质与资金安全，首版不承担"},
            {"item": "跨组织推广与商业化", "reason": "供给密度未验证前，推广只会放大获客成本"},
            {"item": "复杂权限与多租户", "reason": "首版面向单一组织，权限模型可后置"},
        ]
        narrative = {
            "background": f"用户提出「{text}」。目前只有目标描述，缺少范围边界、验收口径与风险约束，"
                          "需要先把它整理成可讨论、可确认的方案。",
            "users": "同一组织或社群内的成员，需求频次稳定，使用场景集中在手机端。",
            "value": "把分散在即时通讯与线下沟通里的流程，收敛为一条可检索、可追溯的路径。",
            "tech": "单体服务加关系型数据库，前端单页；外部依赖保持可替换，避免被单一平台锁死。",
            "ops": "先依靠组织内种子用户冷启动，暂无商业化安排，相关假设待验证。",
            "metrics": "首周完成核心流程的用户数、次日回访率、单次流程耗时。",
        }
        packages = [
            {"name": "需求与契约定稿", "deliverable": "需求规格与接口契约", "optimistic": 2, "likely": 3, "pessimistic": 5},
            {"name": "核心流程实现", "deliverable": "可运行的核心链路", "optimistic": 5, "likely": 8, "pessimistic": 14},
            {"name": "基础数据与记录", "deliverable": "数据模型与存储", "optimistic": 2, "likely": 4, "pessimistic": 6},
            {"name": "界面与异常处理", "deliverable": "可用界面与错误提示", "optimistic": 3, "likely": 5, "pessimistic": 8},
            {"name": "联调与验收", "deliverable": "验收报告与遗留问题清单", "optimistic": 2, "likely": 4, "pessimistic": 7},
        ]
        questions = ["首批种子用户由谁负责，目标是多少？", "是否需要接入既有账号体系？"]
        return {"options": options, "decisions": decisions, "not_adopted": not_adopted,
                "non_goals": non_goals, "narrative": narrative,
                "work_packages": packages, "open_questions": questions}



# ---------------------------------------------------------------- 真实模型

STAGE_HINTS: dict[str, str] = {
    "human_review": '{"items":[{"id":"原编号","action":"resolved|engineering|recommend|defer|human|merge|discuss","target_id":"已有待答卡编号",'
                    '"resolution":"具体结论","reason":"取舍或延期的理由","basis_ids":["给定依据编号"],'
                    '"verify_by":"如何验证讨论建议","why_user":"只有用户能提供什么","impact":"缺答卡住什么",'
                    '"handled":"原题其他维度在讨论中的处理结论",'
                    '"fields":[{"key":"output.format","question":"一句话业务问题","impact":"影响哪条验收或对外行为","condition":"适用条件"}],'
                    '"questions":[{"text":"一个普通人能判断的业务问题？","options":["具体选择及影响"]}]}]}',

    "clarify": '{"role":"<role id>","questions":["没有答复就无法继续的问题"]}',
    "diverge": '{"role":"<role id>","claims":[{"text":"主张","reason":"依据",'
               '"evidence":"fact|rule|value|assumption","assumes":[0],'
               '"requirement_ids":["R-01"]}],'
               '"assumptions":[{"text":"假设","verify_by":"验证方式"}],'
               '"objections":[],"questions":["待确认问题"]}',
    "critique": '{"role":"<role id>","claims":[],"assumptions":[],'
                '"objections":[{"target":"CLM-001","text":"异议","consequence":"后果",'
                '"severity":"blocking|major|minor"}],"questions":[]}',
    "respond": '{"role":"<role id>","claims":[],"assumptions":[],"objections":[],'
               '"responses":[{"objection":"OBJ-001","position":"accept|refute|conditional",'
               '"argument":"理由","evidence":"fact|rule|value|assumption"}],"questions":[]}',
    "synthesize": '{"options":[{"key":"A","name":"方案名","scope":["范围"],'
                  '"cost_days":"10 天","risk":"风险","tradeoffs":"取舍",'
                  '"based_on":["CLM-001"]}],"decisions":[{"scope":"范围","choice":"选择",'
                  '"reason":"理由","based_on":["CLM-001"]}],"not_adopted":[],'
                  '"non_goals":[{"item":"不做的事","reason":"原因"}],'
                  '"narrative":{"background":"","users":"","value":"","tech":"",'
                  '"ops":"","metrics":""},"work_packages":[{"name":"工作包",'
                  '"deliverable":"交付物","optimistic":1,"likely":2,"pessimistic":4}],'
                  '"open_questions":[]}',
    "sign": '{"role":"<role id>","stances":[{"option":"OPT-001",'
            '"stance":"agree|conditional|oppose|unreviewed","reason":"理由",'
            '"condition":"有条件时的条件"}],"claims":[],"assumptions":[],'
            '"objections":[],"questions":[]}',
    "counterexample": '{"role":"skeptic","claims":[{"text":"反例","reason":"依据",'
                      '"evidence":"rule","assumes":[]}],"assumptions":[],'
                      '"objections":[],"questions":[]}',
    "review": '{"role":"<role id>","reviews":[{"claim":"CLM-001",'
              '"verdict":"preserved|deferred|omitted|distorted","note":"说明"}],'
              '"claims":[],"assumptions":[],"objections":[],"questions":[]}',
    "features": '{"features":[{"name":"聊天会话","description":"一对一聊天能力",'
                '"source_refs":["R-01"],"inferred":true,"priority":"high",'
                '"interfaces":[{"name":"接口名","caller":"调用方","input":"输入契约","output":"输出契约"}],'
                '"acceptance_cases":[{"input":"具体输入","expected":"可观察结果","requirement_ids":["R-01"]}]}]}',
    "draft": '{"decisions":[{"requirement_ids":["R-01"],"choice":"方案",'
             '"reason":"理由","cost_days":2.0,"satisfies":"full|partial|declined",'
             '"risk":"风险"}],"claims":[{"text":"主张","requirement_ids":["R-01"],'
             '"evidence":"fact|rule|value|assumption"}],'
             '"assumptions":[{"text":"假设","verify_by":"验证方式"}],'
             '"risks":["风险"]}',
}

STAGE_RULES = {
    "human_review": "逐项整理原编号。按已确认原文、讨论决定、用户必须决定的事项依次检查。"
                    "role 给出的 blocking 是候选判断，不能当作问题必须交人的依据。"
                    "resolved 逐字引用能完整回答问题的 IDEA、约束或人工答复。"
                    "engineering 用于纯内部实现，给出具体裁决和依据。"
                    "recommend 用于普通、可修改的设计取舍，给出可用的具体默认做法、basis_ids、reason 和 verify_by。"
                    "条目有 review_evidence 时，参考其中的原主张、决定和已接受修订处理整合复核。"
                    "用 recommend 给出需要补入方案的具体行为或验收用例，引用本条 review_evidence 中的相关编号。"
                    "保留已明确的约束和已落实的行为，长复核说明只需补齐其中指出的缺口，例子是预期结果而非实测事实。"
                    "示例、提示文案、默认格式、依赖某功能才出现的实现细节以及落实已有目标的常规方案，优先在讨论中决定。"
                    "讨论建议保留为备选，可在最终确认时调整。不能违背原始约束、替用户确认事实或凭空增加强制范围。"
                    "原型招募、用户行为调研、今后才会发生的场景或还未满足前提的事项用 defer，说明为什么当前可以继续。"
                    "已被待答卡完整覆盖就用 merge，给出 target_id。含义等价的不同问法只留一个决定。"
                    "只有用户掌握的必要事实、或真实存在且无法合理默认的重大业务取舍才用 human。"
                    "human 给出已确认来源 basis_ids、why_user、缺答阻断的具体工作 impact。空泛的'影响验收'不算理由。"
                    "每一问必须独立、完整、能回答。不要把条件、例子、文案建议或调研问题拆成卡片。"
                    "同一范围的多个说法合成一道题。仅当涉及多项独立且必须由用户做的决定才分题，最多三问。"
                    "fields 与 questions 一一对应。相同决定使用相同的稳定小写英文 key。"
                    "原题剩余属于讨论的维度写入 handled，给出已有结论、建议或延期依据。"
                    "选择题给互斥的具体选项及后果，事实填写题才使用空选项。"
                    "初审时仍需讨论的用 discuss，最终门不能用 discuss 把事项转交用户。",

    "clarify": "允许零道问题。最多问两个只有用户知道、缺了就无法讨论的业务事实。"
               "能合理给出可修改的首版默认方案就留给讨论，首轮不要问具体实现、例行产品取舍或测试组织。"
               "每个问题用一句话问一件事，不附加技术背景或多段解释。",

    "diverge": "从本角色关注点出发，给 2—3 条有依据的主张，至少 1 条假设；"
               "不要为了填满 questions 制造问题，能建议默认值的放在主张里。无必要外部事实缺口时 questions 为空数组。"
               "主张尽量带上给定快照的需求编号 requirement_ids。",
    "critique": "只针对其他角色的具体主张提出异议，必须写后果与严重级。"
                "有 focused_objections 时只核对这些争议及前次回应，只有发现实质性遗漏才新增异议。"
                "没有新增时将 objections、claims 和 questions 均返回为空数组。",
    "respond": "逐条回应指到本角色的异议，至少 1 条；objection 只能用给定编号，立场三选一。"
               "有 previous_response 时只补充新依据、方案改动或仍需满足的条件。",
    "synthesize": "至少 2 个候选方案、2 个工作包；只能引用给定的主张编号。"
                  "正式决策须覆盖原始要求。列入候选方案不代表已经采纳。普通设计取舍给出可调整默认值，"
                  "open_questions 只保留无法自行解决的具体问题，可以为空。",
    "sign": "对每个候选方案给出四态立场之一；有条件必须写条件，反对必须写理由。",
    "counterexample": "提出一个能推翻当前共识的具体反例。",
    "review": "复核自己的主张，claim 只能用给定编号。以正式采纳的决策为准，"
              "仅在候选方案出现、未采纳的主张用 deferred。正式决策漏掉必要内容用 omitted，改变原意用 distorted。",
    "features": "归纳 3~12 条功能；名称 2~24 字，写能力不写过程约束；"
                "每条 source_refs 至少一条且只能用给定编号；推断项标 inferred=true。"
                "当 specification_profile 为 ai-srs/v1，每条有效 R 编号须直接出现在对应功能的 source_refs，"
                "不得以讨论主张编号代替。不要把未选的替代方案当需求，不得扩大用户范围。"
                "每个功能补 interfaces 数组，每项 name、caller、input、output 均须具体，"
                "禁止 handle01、payload、result 等占位接口。补 acceptance_cases 数组，每项含 input、expected、"
                "requirement_ids，原文给出的样例和预期必须保留，每条关联需求至少一个可复现的场景。"
                "描述相关约束如何被满足，勿把禁止项描述为实现范围。若有 previous_audit_issues，"
                "逐项修复并返回完整功能清单。",
    "draft": "覆盖快照里的每一条明确要求；只能引用给定编号；成本必须大于 0。",
}


class LLMAgent(AgentRunner):
    """OpenAI 兼容接口的角色 Agent。

    与 MockAgent 实现同一个 ``respond(stage, role, context)``：调用方不需要知道
    背后是模板还是模型。解析失败会把校验错误回注给模型重试；每次调用都记入
    ``ai_calls.jsonl``（模型、耗时、token、状态），便于审计与成本核算。
    """

    name = "llm"
    backend = "api"

    def __init__(self, *, base_url: str | None = None, api_key: str | None = None,
                 model: str | None = None, timeout: float = 60.0, retries: int = 2,
                 audit_path: str | Path | None = None,
                 role_configs=None, extra_body=None,
                 audit_backend: str = "api", audit_profile: str = "",
                 transport: Callable[[list[dict[str, str]], float, bool],
                                     tuple[str, dict[str, Any]]] | None = None) -> None:
        self.base_url = (base_url or os.getenv("AI_BASE_URL")
                         or "https://api.openai.com/v1").rstrip("/")
        self.api_key = api_key or os.getenv("AI_API_KEY") or os.getenv("DASHSCOPE_API_KEY") or ""
        self.model = model or os.getenv("AI_MODEL") or ""
        if not self.api_key and transport is None:
            raise ContractError("LLM_NOT_CONFIGURED",
                                "缺少 AI_API_KEY，无法发起真实模型调用", "api_key")
        if not self.model:
            raise ContractError("LLM_NOT_CONFIGURED", "缺少 AI_MODEL", "model")
        self.timeout = timeout
        self.retries = max(0, int(retries))
        self.audit_path = Path(audit_path) if audit_path else None
        self.audit_backend = audit_backend
        self.audit_profile = audit_profile
        self.transport = transport
        self.json_mode = os.getenv("AI_JSON_MODE", "1").lower() not in ("0", "false")
        self.extra_body = self._load_extra_body() if extra_body is None else extra_body
        self.role_configs = role_configs or {}
        self._lock = threading.Lock()

    @staticmethod
    def _load_extra_body() -> dict[str, Any]:
        raw = os.getenv("AI_EXTRA_BODY", "").strip()
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            raise ContractError("LLM_NOT_CONFIGURED",
                                "AI_EXTRA_BODY 不是合法 JSON", "AI_EXTRA_BODY") from None
        if not isinstance(data, dict):
            raise ContractError("LLM_NOT_CONFIGURED",
                                "AI_EXTRA_BODY 必须是 JSON 对象", "AI_EXTRA_BODY")
        return data

    def bind_run(self, run_dir: str | Path) -> None:
        """把审计日志落到某次运行的目录；由 pipeline / specflow 调用。"""
        super().bind_run(run_dir)
        self.audit_path = Path(run_dir) / "ai_calls.jsonl"

    def _generate(self, stage: str, role: Role, context: dict[str, Any]) -> dict[str, Any]:
        if stage not in STAGE_HINTS:
            raise ContractError("UNKNOWN_STAGE", f"LLMAgent 不支持阶段：{stage}", "stage")
        config = self.role_configs.get(role.id)
        if config:
            client = LLMAgent(**config, retries=self.retries, transport=self.transport,
                              audit_backend=self.audit_backend,
                              audit_path=self.audit_path)
            client._lock = self._lock
            return client._generate(stage, role, context)
        messages = [
            {"role": "system", "content": self._system_prompt(stage, role)},
            {"role": "user", "content": json.dumps(
                {"stage": stage, "role": role.id, "context": context},
                ensure_ascii=False, sort_keys=True)},
        ]
        if stage == "review" or (stage == "sign" and context.get("review")):
            messages[0]["content"] += (
                "结合 accepted_revisions 复核修订后的主张。已明确接受的取舍不算歪曲。"
                "仅需增加测试样例且行为已明确时用 deferred，在 note 中列出输入及预期。"
                "若违反原始需求或明确约束，仍须指出失真及对应决定。")
        if stage == "sign" and context.get("review"):
            messages[0]["content"] += (
                "同时复核 review.claims 中的每条主张。只对正式采纳的决策检查遗漏和歪曲。"
                "在同一 JSON 中追加 reviews 数组，逐条包含 claim、verdict 和 note。"
                "verdict 仅用 preserved、deferred、omitted、distorted，候选未采纳用 deferred。")
        if stage == "critique" and context.get("compact"):
            messages[0]["content"] += "只指出有具体后果的缺陷，没有则返回空数组，不制造问题。"
        temperature = 0.2 if stage in ("synthesize", "draft") else role.temperature
        last_error = ""
        retries = 0 if stage == "human_review" else self.retries
        for attempt in range(retries + 1):
            started = time.perf_counter()
            usage = {}
            try:
                content, usage = metered_call(lambda: self._chat(messages, temperature, stage), self.model)
                data = self._parse_json(content)
                data = self._postprocess(stage, role, context, data)
            except ContractError as error:
                last_error = f"{error.code}: {error.message}"
                if current_turn.get() and current_turn.get()[1].get("cancelled_before_request"):
                    raise
                if error.code.startswith("CLI_"):
                    self._log(stage, role, attempt, "error", started, usage=usage, error=last_error)
                    raise
                self._log(stage, role, attempt, "invalid", started, usage=usage, error=last_error)
                if attempt >= retries:
                    break
                messages = messages[:2] + [
                    {"role": "assistant", "content": content if "content" in locals() else ""},
                    {"role": "user", "content": f"输出不合格：{last_error}。"
                                                f"请只返回修正后的 JSON，不要解释。"
                                                f"必须符合这个形状：{STAGE_HINTS[stage]}"},
                ]
                continue
            except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as error:
                last_error = f"LLM_UNAVAILABLE: {error}"
                self._log(stage, role, attempt, "error", started, usage={}, error=last_error)
                if attempt >= retries:
                    raise ContractError("LLM_UNAVAILABLE",
                                        f"模型调用失败：{error}", "transport") from None
                time.sleep(min(2 ** attempt, 4))
                continue
            diagnostics = data.get("question_diagnostics", [])
            self._log(stage, role, attempt, "ok", started, usage=usage, error=" | ".join(diagnostics))
            return data
        raise ContractError("LLM_BAD_OUTPUT",
                            f"{stage} 阶段输出未通过校验：{last_error}", stage)

    # ---------- 请求与解析 ----------

    def _system_prompt(self, stage: str, role: Role) -> str:
        return (
            f"你是「{role.name}」。关注点：{role.focus}。"
            f"必须回答：{'；'.join(role.must_answer)}。禁区：{role.forbidden}。"
            f"当前阶段：{stage}。{STAGE_RULES[stage]}"
            "只输出一个 JSON 对象，不要 Markdown 围栏、不要解释。"
            f"输出形状：{STAGE_HINTS[stage]}"
        )

    def _chat(self, messages: list[dict[str, str]], temperature: float,
              stage: str) -> tuple[str, dict[str, Any]]:
        if self.transport is not None:
            return self.transport(messages, temperature, True)
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }
        if self.json_mode:
            payload["response_format"] = {"type": "json_object"}
        payload.update(self.extra_body)
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.api_key}"},
            method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", "ignore").replace(self.api_key, "••••")[:300]
            if error.code in (408, 409, 429) or error.code >= 500:
                raise urllib.error.URLError(f"HTTP {error.code}: {detail}") from None
            raise ContractError("LLM_REQUEST_FAILED",
                                f"模型返回 HTTP {error.code}：{detail}", "http") from None
        try:
            content = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise ContractError("LLM_BAD_RESPONSE", "模型响应缺少 choices", "body") from None
        return content, body.get("usage") or {}

    @staticmethod
    def _parse_json(content: str) -> dict[str, Any]:
        text = (content or "").strip()
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            start, end = text.find("{"), text.rfind("}")
            if start < 0 or end <= start:
                raise ContractError("LLM_BAD_JSON", "输出里没有 JSON 对象", "content") from None
            try:
                data = json.loads(text[start:end + 1])
            except json.JSONDecodeError as error:
                raise ContractError("LLM_BAD_JSON", f"JSON 解析失败：{error}", "content") from None
        if not isinstance(data, dict):
            raise ContractError("LLM_BAD_JSON", "输出必须是 JSON 对象", "content")
        return data

    # ---------- 各阶段的最低结构要求 ----------

    def _postprocess(self, stage: str, role: Role, context: dict[str, Any],
                     data: dict[str, Any]) -> dict[str, Any]:
        if stage == "human_review":
            # 行级校验和有限重试由人工门负责，保留同批合法结果。
            return data
        if stage == "features":
            return self._normalize_features(data, context)
        if stage == "synthesize":
            known = {row["id"] for row in context.get("claims", [])}
            normalized = self._normalize_synthesis(data, known)
            return {**validate_synthesis(normalized, known_claims=known),
                    "question_diagnostics": normalized["question_diagnostics"]}
        if stage == "sign":
            known = {row["id"] for row in context.get("options", [])}
            rows = []
            for row in (data.get("stances") or []):
                if not isinstance(row, dict) or row.get("option") not in known:
                    continue
                row["option"] = str(row["option"])
                row["reason"] = str(row.get("reason") or "").strip()
                row["condition"] = str(row.get("condition") or "").strip()
                rows.append(row)
            data["stances"] = rows
            signed = validate_stances(data, role_id=role.id, known_options=known)
            if context.get("review") and isinstance(data.get("reviews"), list):
                signed["reviews"] = data["reviews"]
            return signed
        if stage == "draft":
            return self._normalize_draft(data, context)

        if stage == "critique" and context.get("compact") and "objections" not in data:
            raise ContractError("INVALID_OUTPUT", "没有异议时须显式返回 objections 空数组", "objections")
        if stage == "clarify" and "questions" not in data:
            raise ContractError("INVALID_OUTPUT", "无需澄清时须显式返回 questions 空数组", "questions")
        for key in ("claims", "assumptions", "objections", "questions"):
            data.setdefault(key, [])
            if not isinstance(data[key], list):
                raise ContractError("INVALID_OUTPUT", f"{key} 必须是数组", key)
        data["role"] = role.id

        # 模型常见的形状偏差先归一化，避免整条 run 因一个字段中止
        claims = []
        for row in data["claims"]:
            if not isinstance(row, dict):
                continue
            row["text"] = str(row.get("text") or "").strip()
            if not row["text"]:
                continue
            row["reason"] = str(row.get("reason") or "").strip() or "模型未说明依据"
            row["assumes"] = []
            if row.get("evidence") not in ("fact", "rule", "value", "assumption"):
                row["evidence"] = "rule"
            claims.append(row)
        data["claims"] = claims

        assumptions = []
        for row in data["assumptions"]:
            if not isinstance(row, dict):
                continue
            row["text"] = str(row.get("text") or "").strip()
            if not row["text"]:
                continue
            row["verify_by"] = str(row.get("verify_by") or "").strip() or "待验证"
            assumptions.append(row)
        data["assumptions"] = assumptions

        objections = []
        for row in data["objections"]:
            if not isinstance(row, dict):
                continue
            row["text"] = str(row.get("text") or "").strip() or "未说明异议"
            row["consequence"] = str(row.get("consequence") or "").strip() or "未说明后果"
            objections.append(row)
        data["objections"] = objections
        questions, diagnostics = self._normalize_questions(data["questions"], "questions")
        data.update(questions=questions, question_diagnostics=diagnostics)

        if stage == "draft":
            return data
        if stage == "diverge" and not data["claims"]:
            raise ContractError("EMPTY_DIVERGE", "至少给出 1 条主张", "claims")
        if stage == "clarify":
            # 模型常把 claims 写成字符串数组；澄清阶段不产生主张，直接丢弃非对象项
            for key in ("claims", "assumptions", "objections"):
                data[key] = [row for row in data.get(key) or [] if isinstance(row, dict)]
            # 信息充分时允许零澄清问题，不再强制模型制造问题。
        if stage == "critique":
            known = {row["id"] for row in context.get("claims", [])}
            no_new = bool(context.get("focused_objections") or context.get("compact")) and not data["objections"]
            kept = []
            for row in data["objections"]:
                target = str(row.get("target") or "").strip()
                if target not in known:
                    continue
                row["target"] = target
                row["severity"] = (row.get("severity")
                                   if row.get("severity") in ("blocking", "major", "minor")
                                   else "major")
                row["consequence"] = str(row.get("consequence") or "").strip() \
                    or "未说明后果"
                row["text"] = str(row.get("text") or "").strip() or "未说明异议"
                kept.append(row)
            data["objections"] = kept
            if not kept and not data["claims"] and not data["questions"] and not no_new:
                raise ContractError("EMPTY_CRITIQUE",
                                    "至少提出一条针对给定论点的异议", "objections")
        if stage == "respond":
            known = {row["id"] for row in context.get("objections", [])}
            kept = []
            for row in data.get("responses", []):
                if not isinstance(row, dict) or row.get("objection") not in known:
                    continue
                if row.get("position") not in ("accept", "refute", "conditional"):
                    continue
                row["argument"] = str(row.get("argument") or "").strip() or "未提供理由"
                if row.get("evidence") not in ("fact", "rule", "value", "assumption"):
                    row["evidence"] = "rule"
                kept.append(row)
            data["responses"] = kept
            if not kept:
                raise ContractError("EMPTY_RESPONSES",
                                    "必须回应至少一条给定异议，objection 用给定编号",
                                    "responses")
        if stage == "review":
            known = {row["id"] for row in context.get("claims", [])}
            kept = []
            for row in data.get("reviews", []):
                if not isinstance(row, dict) or row.get("claim") not in known:
                    continue
                if row.get("verdict") not in ("preserved", "deferred", "omitted", "distorted"):
                    continue
                row["note"] = str(row.get("note") or "").strip() or "未说明"
                kept.append(row)
            data["reviews"] = kept
            if not kept:
                raise ContractError("EMPTY_REVIEWS",
                                    "必须复核至少一条自己的论点，claim 用给定编号",
                                    "reviews")
        return data

    @staticmethod
    def _normalize_features(data: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        return normalize_features(data, context)

    @staticmethod
    def _normalize_questions(rows, field):
        questions, diagnostics = [], []
        if not isinstance(rows, list):
            return questions, [f"{field}: INVALID_FIELD 必须是数组"]
        for index, row in enumerate(rows):
            path = f"{field}[{index}]"
            try:
                questions.append(normalize_question(row, path))
            except ContractError as error:
                diagnostics.append(f"{path}: {error.code} {error.message}")
        return questions, diagnostics

    @staticmethod
    def _normalize_synthesis(data: dict[str, Any], known: set[str]) -> dict[str, Any]:
        def text(value: Any, default: str = "") -> str:
            return str(value if value is not None else "").strip() or default

        options = []
        for index, row in enumerate(data.get("options") or []):
            if not isinstance(row, dict):
                continue
            name = text(row.get("name"), f"方案{index + 1}")
            scope = [text(item) for item in (row.get("scope") or []) if text(item)]
            options.append({
                "key": text(row.get("key"), chr(65 + index)),
                "name": name,
                "scope": scope or [name],
                "cost_days": text(row.get("cost_days"), "待估算"),
                "risk": text(row.get("risk"), "未说明"),
                "tradeoffs": text(row.get("tradeoffs"), "未说明"),
                "based_on": [str(item) for item in (row.get("based_on") or [])
                             if str(item) in known],
            })
        data["options"] = options

        decisions = []
        for row in data.get("decisions") or []:
            if not isinstance(row, dict):
                continue
            scope, choice = text(row.get("scope")), text(row.get("choice"))
            if not scope or not choice:
                continue
            decisions.append({
                "scope": scope, "choice": choice,
                "reason": text(row.get("reason"), "未说明理由"),
                "based_on": [str(item) for item in (row.get("based_on") or [])
                             if str(item) in known],
            })
        data["decisions"] = decisions

        data["not_adopted"] = [
            {"claim": str(row["claim"]), "reason": text(row.get("reason"), "未说明理由")}
            for row in (data.get("not_adopted") or [])
            if isinstance(row, dict) and str(row.get("claim")) in known
        ]
        data["non_goals"] = [
            {"item": text(row.get("item")), "reason": text(row.get("reason"), "未说明理由")}
            for row in (data.get("non_goals") or [])
            if isinstance(row, dict) and text(row.get("item"))
        ]

        narrative = data.get("narrative") if isinstance(data.get("narrative"), dict) else {}
        data["narrative"] = {key: text(narrative.get(key), "未说明")
                             for key in ("background", "users", "value",
                                         "tech", "ops", "metrics")}

        packages = []
        for index, row in enumerate(data.get("work_packages") or []):
            if not isinstance(row, dict):
                continue
            try:
                optimistic = float(row.get("optimistic"))
                likely = float(row.get("likely"))
                pessimistic = float(row.get("pessimistic"))
            except (TypeError, ValueError):
                optimistic, likely, pessimistic = 1.0, 2.0, 4.0
            if not (0 < optimistic <= likely <= pessimistic):
                optimistic, likely, pessimistic = 1.0, 2.0, max(2.0, pessimistic)
            packages.append({
                "name": text(row.get("name"), f"工作包{index + 1}"),
                "deliverable": text(row.get("deliverable"), "可运行版本"),
                "optimistic": optimistic, "likely": likely, "pessimistic": pessimistic,
            })
        if not packages:
            packages = [{"name": "交付", "deliverable": "可运行版本",
                         "optimistic": 1.0, "likely": 2.0, "pessimistic": 4.0}]
        data["work_packages"] = packages

        questions, diagnostics = LLMAgent._normalize_questions(data.get("open_questions", []),
                                                               "open_questions")
        data.update(open_questions=questions, question_diagnostics=diagnostics)
        return data

    @staticmethod
    def _normalize_draft(data: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        items = context.get("snapshot", {}).get("items", [])
        requirements = {item["id"]: item["text"] for item in items
                        if item.get("type") == "requirement"}
        rows = data.get("decisions")
        if not isinstance(rows, list) or not rows:
            raise ContractError("EMPTY_DRAFT", "草案没有 decisions", "decisions")
        satisfies_map = {"full": "full", "完全满足": "full",
                         "partial": "partial", "部分满足": "partial",
                         "declined": "declined", "不满足": "declined"}
        rows = [row for row in rows if isinstance(row, dict)
                and any(str(item) in requirements
                        for item in (row.get("requirement_ids") or []))]
        if not rows:
            raise ContractError("EMPTY_DRAFT", "草案没有可用的需求决策", "decisions")
        data["decisions"] = rows
        covered: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            refs = [str(item) for item in (row.get("requirement_ids") or [])
                    if str(item) in requirements]
            if not refs:
                continue
            covered.update(refs)
            row["requirement_ids"] = refs
            raw_cost = row.get("cost_days")
            if isinstance(raw_cost, bool):
                raw_cost = None
            if isinstance(raw_cost, str):
                match = re.search(r"\d+(?:\.\d+)?", raw_cost)
                raw_cost = float(match.group()) if match else None
            try:
                row["cost_days"] = float(raw_cost)
            except (TypeError, ValueError):
                row["cost_days"] = 2.0
            if row["cost_days"] <= 0:
                row["cost_days"] = 1.0
            row["satisfies"] = satisfies_map.get(str(row.get("satisfies") or "").strip(),
                                                 "full")
            row["choice"] = (str(row.get("choice") or "").strip()
                             or f"{requirements[refs[0]]}的最小实现")
            row["reason"] = str(row.get("reason") or "").strip() or "模型未说明理由"
            row["risk"] = str(row.get("risk") or "").strip()
        missing = sorted(set(requirements) - covered)
        if missing:
            raise ContractError("DRAFT_COVERAGE",
                                f"草案遗漏需求：{', '.join(missing)}", "decisions")
        return data

    # ---------- 审计 ----------

    def _log(self, stage: str, role: Role, attempt: int, status: str,
             started: float, *, usage: dict[str, Any], error: str = "") -> None:
        if self.audit_path is None:
            return
        record = {
            "turn_id": current_turn.get()[1]["turn_id"] if current_turn.get() else None,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "stage": stage, "role": role.id,
            "attempt": current_turn.get()[1]["attempt"] - 1 if current_turn.get() else attempt,
            "model": self.model, "status": status,
            "backend": self.audit_backend,
            **({"profile": self.audit_profile} if self.audit_profile else {}),
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "cached_prompt_tokens": usage.get("cached_prompt_tokens"),
            "error": error,
        }
        with self._lock:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            with self.audit_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")


def isolated_context(idea: str, constraints: list[str]) -> dict[str, Any]:
    """独立发散阶段的上下文：只有输入，没有任何其他角色的产出。"""
    return {"idea": idea, "constraints": deepcopy(constraints), "claims": []}


__all__ = ["Agent", "MockAgent", "LLMAgent", "DISCUSSION_ROLES",
           "isolated_context", "brief"]
