"""成员 5 端到端联调脚本（真实双上游）。

依次走：规格确认 → 导出手工规格 → 编排器建图 → 计划批准 → 图编辑（加边/改类型/删边）
→ 暂停/恢复 → 任务完成 → 交付三态与确认 → 回放 → 总结。

    python e2e_member5.py --req http://127.0.0.1:8011 --orch http://127.0.0.1:8012 --proxy http://127.0.0.1:8080
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


def call(method: str, url: str, payload=None, timeout: float = 60.0):
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            body = json.loads(raw.decode("utf-8")) if raw else None
            return response.status, body
    except urllib.error.HTTPError as error:
        raw = error.read()
        try:
            body = json.loads(raw.decode("utf-8")) if raw else None
        except json.JSONDecodeError:
            body = {"raw": raw[:400].decode("utf-8", "replace")}
        return error.code, body


def show(label: str, status: int, body, keep=None):
    if isinstance(body, dict) and keep:
        body = {k: body.get(k) for k in keep}
    text = json.dumps(body, ensure_ascii=False)
    print(f"[{label}] {status} {text[:600]}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--req", default="http://127.0.0.1:8011")
    parser.add_argument("--orch", default="http://127.0.0.1:8012")
    parser.add_argument("--proxy", default="http://127.0.0.1:8080")
    parser.add_argument("--job", required=True, help="需求模块 job id")
    parser.add_argument("--run", required=True, help="需求模块 run id（运行目录名）")
    parser.add_argument("--case", default="campus-books")
    args = parser.parse_args()

    R, O, P = args.req, args.orch, args.proxy
    ok = True
    steps = []

    def step(name, status, body, keep=None, expect=(200, 202)):
        nonlocal ok
        good = status in expect
        ok = ok and good
        show(name, status, body, keep)
        steps.append((name, status, good))
        return body

    # 1) 读讨论与规格
    status, job = call("GET", f"{R}/api/job?id={args.job}")
    job_view = (job or {}).get("job") or {}
    step("1 GET /api/job", status, {"id": job_view.get("id"), "state": job_view.get("state")})
    result = job_view.get("result") or {}
    question = result.get("question")
    spec = result.get("spec") or {}
    spec_ref = {"spec_id": spec.get("id"), "version": spec.get("version"), "hash": spec.get("hash")}
    print(f"    spec={spec_ref['spec_id']} v{spec_ref['version']} status={spec.get('status')} "
          f"共识={((result.get('discussion') or {}).get('consensus') or {}).get('state')}")

    # 2) 回答人工问题（有就问，选择推荐项；契约要求 spec_ref）
    if question and question.get("status") == "open":
        option = question.get("recommended") or (question.get("options") or [{}])[0].get("key", "B")
        status, body = call("POST", f"{R}/api/spec/answer", {
            "run_id": args.run, "spec_ref": spec_ref, "question_id": question.get("id"),
            "option": option, "answer": f"演示：选择 {option}，先保证可交付", "actor": "human:web",
        })
        step("2 POST /api/spec/answer", status, body, expect=(200, 409))
        if status == 200:
            spec_ref = {"spec_id": body["spec"]["spec_id"] if "spec_id" in (body.get("spec") or {})
                        else (body.get("spec") or {}).get("id"),
                        "version": (body.get("spec") or {}).get("version"),
                        "hash": (body.get("spec") or {}).get("hash")}
            print(f"    规格升版到 v{spec_ref['version']}")

    # 3) 规格确认（门禁）
    status, body = call("POST", f"{R}/api/spec/confirm", {
        "run_id": args.run, "actor": "human:web", "reason": "演示确认规格",
    })
    if status != 200:
        print("    confirm 响应：", json.dumps(body, ensure_ascii=False)[:300], "（已确认过的规格会拒绝重复确认，继续）")
    step("3 POST /api/spec/confirm", status, body, keep=["status", "version"], expect=(200, 409))

    # 4) 取可直接喂给编排器的规格
    status, spec_input = call("GET", f"{R}/api/download?run_id={urllib.parse.quote(args.run)}&artifact=spec-input")
    if status != 200:
        print("[4 GET spec-input] 失败", status, spec_input)
        return 1
    print(f"[4 GET spec-input] 200 spec={spec_input.get('spec_id')} v{spec_input.get('version')} "
          f"review={((spec_input.get('review') or {}).get('status'))}")

    # 5) 编排器建图（设计规格入口）
    status, start = call("POST", f"{O}/api/start", spec_input)
    step("5 POST /api/start", status, start, keep=["accepted"])
    progress = (start or {}).get("progress") or {}
    if status != 200:
        print("建图失败，先修上游")
        return 1
    status, progress = call("GET", f"{O}/api/progress")
    plan_id = progress.get("plan_id")
    plan_version = progress.get("plan_version")
    print(f"    plan={plan_id} v{plan_version} status={progress.get('status')} "
          f"gate={(progress.get('waiting_on') or {}).get('gate_type')} tasks={progress.get('total')}")
    tasks = progress.get("tasks") or []
    kinds = {}
    for t in tasks:
        kinds[t.get("kind")] = kinds.get(t.get("kind"), 0) + 1
    print(f"    任务类型分布 {kinds}；测试/评审任务 {[t['task_id'] for t in tasks if t.get('kind') != 'code']}")

    # 6) 计划评审问题
    review = progress.get("plan_review") or {}
    print(f"[6 plan_review] issues={[(i.get('code'), i.get('task_id')) for i in (review.get('issues') or [])]}")

    # 7) 图编辑：加边 / 改类型 / 删边（都要在批准前）
    edges = progress.get("edges") or []
    pairs = {(e["from"], e["to"]) for e in edges}
    pend = [t["task_id"] for t in tasks if t.get("status") == "pending"]
    add = None
    for a in pend:
        for b in pend:
            if a != b and (a, b) not in pairs:
                add = (a, b)
                break
        if add:
            break
    if add:
        status, body = call("POST", f"{O}/api/graph/edit", {
            "plan_id": plan_id, "plan_version": plan_version, "actor": "human:web",
            "reason": "演示：加一条依赖",
            "ops": [{"op": "add_edge", "from": add[0], "to": add[1], "type": "force"}],
        })
        if status != 200:
            print("    graph/edit 错误体：", json.dumps(body, ensure_ascii=False)[:300])
        step(f"7a POST /api/graph/edit add {add[0]}->{add[1]}", status, body,
             keep=["plan", "edges", "layers"])
        if status == 200:
            plan_version = body["plan"]["version"]
            # 重复加边 → GRAPH_EDGE_EXISTS
            status2, body2 = call("POST", f"{O}/api/graph/edit", {
                "plan_id": plan_id, "plan_version": plan_version, "actor": "human:web",
                "reason": "演示：重复加边应被拒绝",
                "ops": [{"op": "add_edge", "from": add[0], "to": add[1], "type": "force"}],
            })
            step("7b 重复加边（期望 GRAPH_EDGE_EXISTS）", status2, body2, expect=(409, 422))
            # 改类型
            status3, body3 = call("POST", f"{O}/api/graph/edit", {
                "plan_id": plan_id, "plan_version": plan_version, "actor": "human:web",
                "reason": "演示：改成 data 边",
                "ops": [{"op": "set_edge_type", "from": add[0], "to": add[1], "type": "data"}],
            })
            step("7c set_edge_type", status3, body3, keep=["plan"])
            if status3 == 200:
                plan_version = body3["plan"]["version"]
            # 删边
            status4, body4 = call("POST", f"{O}/api/graph/edit", {
                "plan_id": plan_id, "plan_version": plan_version, "actor": "human:web",
                "reason": "演示：删掉刚加的边",
                "ops": [{"op": "del_edge", "from": add[0], "to": add[1]}],
            })
            step("7d del_edge", status4, body4, keep=["plan"])
            if status4 == 200:
                plan_version = body4["plan"]["version"]
            # 成环（期望 GRAPH_CYCLE）
            status5, body5 = call("POST", f"{O}/api/graph/edit", {
                "plan_id": plan_id, "plan_version": plan_version, "actor": "human:web",
                "reason": "演示：反向成环应被拒绝",
                "ops": [{"op": "add_edge", "from": add[1], "to": add[0], "type": "force"}],
            })
            step("7e 反向成环（期望 GRAPH_CYCLE）", status5, body5, expect=(409, 422))

    # 8) 计划批准（契约：带 plan_id + plan_version）
    status, body = call("POST", f"{O}/api/events", {
        "type": "human_op", "action": "approve", "plan_id": plan_id,
        "plan_version": plan_version, "operator": "human:web",
    })
    step("8 POST /api/events approve plan", status, body, keep=["accepted"])

    time.sleep(1.0)
    status, progress = call("GET", f"{O}/api/progress")
    tasks = (progress or {}).get("tasks") or []
    running = [t["task_id"] for t in tasks if t.get("status") == "running"]
    print(f"[8b progress] status={progress.get('status')} running={running}")

    # 9) 暂停 / 恢复
    if running:
        tid = running[0]
        status, body = call("POST", f"{O}/api/events", {
            "type": "human_op", "action": "pause", "task_id": tid, "operator": "human:web",
        })
        step(f"9a pause {tid}", status, body, keep=["accepted"])
        status, body = call("POST", f"{O}/api/events", {
            "type": "human_op", "action": "resume", "task_id": tid, "operator": "human:web",
        })
        step(f"9b resume {tid}", status, body, keep=["accepted"])

    # 10) 回报完成，直到交付
    for _ in range(60):
        status, progress = call("GET", f"{O}/api/progress")
        tasks = (progress or {}).get("tasks") or []
        status_now = progress.get("status")
        running = [t["task_id"] for t in tasks if t.get("status") == "running"]
        waiting = progress.get("waiting_on") or {}
        if status_now == "delivery_pending":
            break
        if waiting.get("gate_type") in ("task_execution", "task_failed"):
            call("POST", f"{O}/api/events", {
                "type": "human_op", "action": "approve", "task_id": waiting.get("object_id"),
                "operator": "human:web",
            })
            continue
        if not running:
            break
        for tid in running:
            call("POST", f"{O}/api/events", {
                "type": "ai_report", "task_id": tid, "result": "done",
                "detail": "演示执行完成",
            })
        time.sleep(0.8)

    status, progress = call("GET", f"{O}/api/progress")
    delivery = progress.get("delivery") or {}
    items = delivery.get("items") or []
    states = {}
    for item in items:
        states[item.get("acceptance")] = states.get(item.get("acceptance"), 0) + 1
    print(f"[10 progress] status={progress.get('status')} delivery={delivery.get('status')} 三态={states}")

    # 11) 交付确认
    status, body = call("POST", f"{O}/api/events", {
        "type": "human_op", "action": "approve", "operator": "human:web", "reason": "演示交付确认",
    })
    step("11 交付确认", status, body, keep=["accepted"])

    # 12) 回放 + 总结
    status, body = call("GET", f"{O}/api/replay?seq=5")
    step("12a GET /api/replay?seq=5", status, body, keep=["at"])
    if status == 200:
        state = body.get("state") or {}
        print(f"    回放状态 status={state.get('status')} done={state.get('done')} {len(state.get('tasks') or [])} 个任务")
    status, body = call("GET", f"{O}/api/replay?seq=99999")
    step("12b seq 越界（期望 400 SEQ_OUT_OF_RANGE）", status, body, expect=(400,))
    status, body = call("GET", f"{O}/api/summary")
    step("12c GET /api/summary", status, body, keep=["status", "duration", "rework", "coverage"])
    if status == 200:
        cov = body.get("coverage")
        print(f"    coverage 形态：{type(cov).__name__} = {json.dumps(cov, ensure_ascii=False)[:120]}")

    # 13) 代理层：页面实际走的路径
    status, body = call("GET", f"{P}/api/progress")
    step("13 GET(proxy) /api/progress", status, body, keep=["status", "plan_id", "mode", "phase"])
    status, body = call("GET", f"{P}/api/job?id={args.job}")
    step("14 GET(proxy) /api/job", status, body, keep=["id", "state"])

    print("\n=== 汇总 ===")
    for name, code, good in steps:
        print(("  OK  " if good else "  FAIL") + f"  {code:>3}  {name}")
    print("全部通过" if ok else "有失败项（见上）")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
