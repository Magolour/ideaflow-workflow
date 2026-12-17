"""Build actual projects and run independent acceptance using replay or configured models."""
import argparse
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'modules/orchestrator/python'))
from agent import RealtimeAgent
from build_project import TranscriptProvider
from execution_contract import atomic_json, workspace_files


def evaluate(case, directory, *, live=False):
    start = time.monotonic()
    spec_path = ROOT / 'cases/specs' / (case + '.spec.json')
    spec = json.loads(spec_path.read_text(encoding='utf-8'))
    root = directory / case
    if root.exists():
        raise ValueError('Output already exists; use a fresh output directory: ' + str(root))
    provider = None if live else TranscriptProvider(ROOT / 'cases/specs' / (case + '.transcript.json'))
    runtime = RealtimeAgent(root, auto_exec=False, provider=provider, upload_path=root / 'uploaded.json')
    runtime.auto_deps = False
    with runtime.lock:
        runtime.start(spec, spec_path.read_bytes())
        runtime.process({'type': 'human_op', 'action': 'approve', 'operator': 'smoke-test'})
        for _ in range(100):
            running = next((t for t in runtime.tasks.values() if t['status'] == 'running'), None)
            if running is None:
                break
            runtime.process({'type': 'ai_report', 'task_id': running['task_id'], 'result': 'done',
                             'dispatch_id': running['execution']['dispatch_id']})
        runtime.save()
        gate = runtime.delivery_gate()
        report = {'case': case, 'mode': 'live' if live else 'replay', 'status': runtime.status,
                  'gate': gate, 'waiting_on': runtime.waiting_on,
                  'model_calls': runtime.model_calls, 'tokens': None, 'cost': None,
                  'duration_seconds': round(time.monotonic() - start, 3),
                  'files': workspace_files(root)}
        if gate['technical_verified']:
            runtime._decide_delivery('approve', 'independent smoke acceptance', 'smoke-test',
                                     expected_evidence=gate['evidence_hash'])
            filename, data = runtime.export_workspace_zip()
            (directory / filename).write_bytes(data)
            # A later source change must invalidate that successful report.
            entry = root / 'main.py'
            original = entry.read_bytes()
            entry.write_bytes(original + b'\n# changed after independent acceptance\n')
            report['stale_evidence_blocked'] = not runtime.delivery_gate()['can_confirm']
            entry.write_bytes(original)
        report['passed'] = bool(gate['technical_verified'] and report.get('stale_evidence_blocked'))
        atomic_json(directory / (case + '-report.json'), report)
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--cases', nargs='+', default=['wordcount', 'calculator'])
    parser.add_argument('--live', action='store_true')
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    reports = []
    for case in args.cases:
        if case not in {'wordcount', 'calculator'}:
            parser.error('Use the checked-in calculator or wordcount case.')
        report = evaluate(case, args.out.resolve(), live=args.live)
        reports.append(report)
        print(json.dumps({k: report[k] for k in ('case', 'mode', 'passed', 'status', 'duration_seconds')},
                         ensure_ascii=False), flush=True)
    atomic_json(args.out / 'summary.json', reports)
    return 0 if all(r['passed'] for r in reports) else 1


if __name__ == '__main__':
    raise SystemExit(main())
