"""Exercise the frozen static delivery with a real browser and independent T-ACC."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "modules/orchestrator/python"))
import agentic_executor as executor
import assembly
import plan_adapter
import scaffold_check

GAME = """<!doctype html><html><head><title>Snake</title></head><body>
<canvas id="board" width="200" height="200"></canvas><output id="score">0</output>
<button id="start">Start</button><script>
const ctx=document.querySelector('#board').getContext('2d');
let snake=[[2,2],[1,2]], food=[3,2], dx=1, dy=0, timer;
function draw(){
 ctx.clearRect(0,0,200,200); ctx.fillStyle='red';ctx.fillRect(...food.map(n=>10*n),9,9);
 ctx.fillStyle='green';for(const [x,y] of snake)ctx.fillRect(x*10,y*10,9,9);
}
function move(){
 const [x,y]=snake[0], a=x+dx,b=y+dy;
 if(a<0||a>=20||b<0||b>=20||snake.some(([i,j])=>i===a&&j===b)){
  clearInterval(timer);return;
 }
 snake.unshift([a,b]);
 if(a===food[0]&&b===food[1]){
  document.querySelector('#score').textContent=snake.length-2;
  food=[Math.floor(Math.random()*20),Math.floor(Math.random()*20)];
 }else snake.pop();
 draw();
}
onkeydown=e=>{
 const d={ArrowUp:[0,-1],ArrowDown:[0,1],ArrowLeft:[-1,0],ArrowRight:[1,0]}[e.key];
 if(d&&d[0]*dx+d[1]*dy===0)[dx,dy]=d;
};
document.querySelector('#start').onclick=()=>{if(!timer){move();timer=setInterval(move,300)}};
draw();
</script></body></html>"""


def project(tmp_path, mode="single"):
    spec = json.loads((ROOT / "tests/fixtures/static_counter_pipeline/spec.json").read_bytes())
    spec["spec_id"] = "SPEC-SNAKE-001"
    spec["requirements"][0]["text"] = "Snake board and food scoring"
    module = spec["modules"][0]
    module.update(name="Board", responsibility="Draw snake", acceptance_items=["ACC-01"])
    acc = spec["acceptance"][0]
    acc.update(criterion="Show board", input="open", expected="#board")
    spec["acceptance"].append(dict(acc, id="ACC-02", criterion="Eating food increases score",
                                   input="click #start", expected="#score = 1"))
    if mode == "shared":
        spec["layout_mode"] = "package"
        spec["modules"].append(dict(module, id="M-02", name="Scoring", responsibility="Score",
                                    acceptance_items=["ACC-02"]))
        spec["mapping"][0]["module_ids"].append("M-02")
        spec["acceptance"][1]["module_ids"] = ["M-02"]
    if mode == "bundle":
        paths = ["index.html", "app.js"]
        spec["delivery_contract"].update(delivery="multi_file", required_artifacts=paths)
        module.update(scope_kind="asset_bundle", write_paths=paths, owned_paths=paths)
    root = tmp_path / "project"
    root.mkdir()
    (root / "spec.json").write_text(json.dumps(spec), encoding="utf8")
    build = executor.prepare_agentic(root, spec)
    return root, spec, build


@pytest.mark.parametrize("mode", ["single", "shared", "bundle"])
def test_static_pipeline(tmp_path, mode):
    root, spec, build = project(tmp_path, mode)
    tasks = plan_adapter.plan_from_spec(spec, with_test_tasks=False)["tasks"]
    assert len(tasks) == len(spec["modules"])
    if mode == "shared":
        assert [executor.match_module(build["scaffold"], t)["module_id"] for t in tasks] == [
            "MOD-M-01", "MOD-M-02"]

    def generate(out_dir, prompt, timeout):
        assert "unittest" not in prompt and "test_." not in prompt
        page = out_dir / "index.html"
        if page.exists():
            assert "board" in page.read_text()
            page.write_text(GAME)
        elif mode == "bundle":
            head, tail = GAME.split("<script>")
            js, end = tail.split("</script>")
            page.write_text(head + '<script src="app.js"></script>' + end)
            (out_dir / "app.js").write_text(js)
        else:
            page.write_text(GAME if mode == "single" else GAME.replace("move();timer", "timer"))
        return {"exit_code": 0}
    for task in tasks:
        result = executor.execute_code_task(root, spec, build, task, runner=generate)
        assert set(result["changed_files"]) == set(task["write_paths"])
    assert not list(root.rglob("test_*.py"))
    cases = executor.build_agentic_case_mapping(root, spec, build["scaffold"], build["profile"])
    assert {c["executor"] for c in cases["cases"]} == {"page", "browser"}
    assert {a for c in cases["cases"] for a in c["acceptance_ids"]} == {"ACC-01", "ACC-02"}
    if mode == "shared":
        assert {c["acceptance_ids"][0]: c["module_ids"] for c in cases["cases"]} == {
            "ACC-01": ["MOD-M-01"], "ACC-02": ["MOD-M-02"]}
    executor.assemble_agentic(root, spec, build)
    assert build["cases"] == cases
    assert scaffold_check.check_scaffold(root)["status"] == "passed"
    assert not assembly.verify_g1_manifest(root)
    files = json.loads((root / "project_files.json").read_bytes())["files"]
    assert {"index.html", "tests/t_acc_cases.json"} <= set(files)
    smoke = executor.verify_agentic_delivery(root, spec, build)
    assert smoke["status"] == "passed", smoke
    assert smoke["checks"][-1]["http_status"] == 200
    baseline = tmp_path / "baseline-v1.json"
    report = tmp_path / "attempt-01/acceptance_report.json"
    for script, out, args in [
        ("freeze_baseline", baseline, ["--approved-by", "human:test", "--reason", "fixture"]),
        ("run_t_acc", report, ["--baseline", str(baseline), "--attempt-id", "attempt-01"]),
    ]:
        proc = subprocess.run([sys.executable, str(ROOT / f"scripts/{script}.py"),
                               "--workspace", str(root), "--spec", str(root / "spec.json"),
                               "--out", str(out), *args], capture_output=True, timeout=120)
        assert proc.returncode == 0, (proc.stdout, proc.stderr, out.read_bytes() if out.exists() else "")
    assert json.loads(report.read_bytes())["status"] == "passed"
    web = json.loads((report.parent / "web/web_evidence.json").read_bytes())
    assert web["runtime"]["url"].startswith("http://127.0.0.1:")
    assert not web["console_errors"]
    anti = json.loads((report.parent / "anti_shell.json").read_bytes())
    assert len(anti["browser_cases"]) == 2
    assert set(anti["modules"]) == {"MOD-" + m["id"] for m in spec["modules"]}


@pytest.mark.parametrize("bad", [
    "<html><body>empty</body></html>",
    GAME.replace("</body>", '<img src="missing.png"></body>'),
    GAME.replace('id="board"', 'id="other"').replace("'#board'", "'#other'"),
    GAME.replace("draw();", "throw Error('broken');"),
    GAME.replace("snake.length-2", "0"),
], ids=["shell", "broken-link", "missing-board", "script-error", "score-stuck"])
def test_bad_static_page_is_rejected(tmp_path, bad):
    root, spec, build = project(tmp_path)
    (root / "index.html").write_text(bad)
    result = executor.verify_agentic_delivery(root, spec, build)
    assert result["status"] == "failed", result
    assert "STATIC_CHECK_FAILED" in str(result), result


def test_partial_checks_and_static_candidate(tmp_path):
    root, spec, build = project(tmp_path)
    build["profile"]["web"] = {"checks": [
        dict(id="board", type="page", acceptance_ids=["ACC-01"], category="normal",
             path="/", must_contain=['id="board"'])]}
    page = root / "index.html"
    page.write_text(GAME.replace("snake.length-2", "0"))
    cases = executor.build_agentic_case_mapping(root, spec, build["scaffold"], build["profile"])
    assert [c["test_ref"] for c in cases["cases"]] == ["web:board", "web:browser:ACC-02"]
    before = page.read_bytes()
    frozen = (root / "tests/t_acc_cases.json").read_bytes()

    def repair(text):
        def generate(out_dir, prompt, timeout):
            assert "score stuck" in prompt and "unittest" not in prompt
            (out_dir / "index.html").write_text(text)
            return {"exit_code": 0}
        return executor.repair_task(root, spec, build, {"task_id": "T1"},
                                    {"stdout_tail": "score stuck"}, runner=generate)
    with pytest.raises(executor.AgenticExecutionError, match="STATIC_CHECK_FAILED"):
        repair(GAME.replace("snake.length-2", "2"))
    assert page.read_bytes() == before
    assert repair(GAME)["committed"]
    assert page.read_text() == GAME
    assert (root / "tests/t_acc_cases.json").read_bytes() == frozen


def test_natural_language_static_acceptance_uses_dom_checks(tmp_path):
    root, spec, build = project(tmp_path, "single")
    spec["acceptance"][0].update(
        input="在断网且未启动本地服务器的桌面环境中，玩家直接打开唯一的 index.html",
        expected="页面完整显示游戏，无需登录、下载资源或连接服务。",
        criterion="打开 index.html → 页面完整显示游戏，无需登录、下载资源或连接服务。",
    )
    spec["acceptance"][1].update(
        input="首次打开页面，玩家查看初始画面",
        expected="可见20×20棋盘、中央向右的3格蛇、一个位于空闲格的食物、本局得分0、等待开始标识、开始按钮及键盘操作说明。",
        criterion="首次打开页面 → 可见20×20棋盘与初始画面。",
    )
    (root / "spec.json").write_text(json.dumps(spec, ensure_ascii=False), encoding="utf8")
    (root / "index.html").write_text(GAME, encoding="utf8")
    cases = executor.build_agentic_case_mapping(root, spec, build["scaffold"], build["profile"])
    browser_cases = [c for c in cases["cases"] if c["executor"] == "browser"]
    assert len(browser_cases) == 1
    assert set(browser_cases[0]["acceptance_ids"]) == {"ACC-01", "ACC-02"}
    assert all(step.get("action") != "expect_text" for step in browser_cases[0]["execution"]["steps"])
    smoke = executor.verify_agentic_delivery(root, spec, build)
    assert smoke["status"] == "passed", smoke

    # Broken script must still be rejected even for natural-language acceptance items.
    (root / "index.html").write_text(GAME.replace("draw();", "throw Error('broken');"), encoding="utf8")
    bad = executor.verify_agentic_delivery(root, spec, build)
    assert bad["status"] == "failed" and "STATIC_CHECK_FAILED" in str(bad)


def test_final_review_repair_routes_non_python_entry_to_agentic(tmp_path, monkeypatch):
    import agent as agent_module
    import repair as module_repair

    root, spec, build = project(tmp_path, "single")
    (root / "index.html").write_text(GAME, encoding="utf8")
    ag = agent_module.RealtimeAgent(root, mock=True, upload_path=root / "uploaded.json")
    try:
        ag.spec = spec
        ag._build = {**build, "mode": "agentic"}
        ag.mock = False
        ag._final_review_round = 1
        ag.plan_id = "PLAN-SPEC-001"
        ag.started = True
        called = {}

        def fake_repair_task(work, sp, bld, task, evidence, **kwargs):
            called["write_paths"] = list(task.get("write_paths") or [])
            called["command"] = evidence.get("command")
            return {"changed": True, "committed": True, "path": "index.html",
                    "changed_files": ["index.html"]}

        def fail_python_entry(*_args, **_kwargs):
            raise AssertionError("Non-Python entry must not call Python apply_integration_repair")

        monkeypatch.setattr(ag, "_agentic_runner", lambda *_a, **_k: (lambda *_x, **_y: {"exit_code": 0}))
        monkeypatch.setattr(ag, "_record_module_repair", lambda *_a, **_k: None)
        monkeypatch.setattr(agent_module.agentic_executor, "repair_task", fake_repair_task)
        monkeypatch.setattr(module_repair, "apply_integration_repair", fail_python_entry)

        review = {
            "status": "issues_found",
            "summary": "契约不一致",
            "findings": [{
                "severity": "blocking",
                "file": "index.html",
                "line": 1,
                "evidence": "棋盘数据结构不一致",
                "suggestion": "按共享接口契约修复 index.html",
            }],
        }
        ok = ag._schedule_final_review_repair(review)
        assert ok is True
        assert called["write_paths"] == ["index.html"]
        assert called["command"] == "repair:final_review"
        assert ag.tasks["FR-R1"]["status"] == "done"
    finally:
        ag.close()


def test_project_review_does_not_truncate_single_file_static_web(tmp_path):
    import project_review

    root = tmp_path / "single_web"
    root.mkdir()
    body_lines = [f"// line {i}: snake logic step" for i in range(1, 501)]
    html = "<!doctype html><html><head><title>Snake</title></head><body><script>\n" + "\n".join(body_lines) + "\n</script></body></html>"
    assert len(html) > project_review.MAX_FILE_CHARS * 3
    (root / "index.html").write_text(html, encoding="utf-8")
    entries, summary = project_review.project_files(root)
    idx = [e for e in entries if e["path"] == "index.html"][0]
    assert idx["truncated"] is False
    assert "line 500: snake logic step" in idx["content"]
    all_map = project_review._load_full_file_map(root)
    assert all_map["index.html"]["truncated"] is False
    assert "line 500: snake logic step" in all_map["index.html"]["content"]
