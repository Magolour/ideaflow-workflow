"""Two-phase repair on an external candidate. Never derive trusted hashes on replay."""
from pathlib import Path
from uuid import uuid4
import json

import assembly
import delivery_files as files
import coordinator as coord
from execution_contract import atomic_json
from file_scope import check_fs_structural_conflict


def inventory(root):
    return {r['path']: r['sha256'] for r in files._inventory(Path(root), 1)['files']}


def begin_repair(root, directory, origin, *, exit_code, allowed, inventory_dir):
    root, directory = Path(root), Path(directory)
    if directory.resolve().is_relative_to(root.resolve()):
        raise ValueError('REPAIR_CONTROL_INSIDE_PRODUCT')
    expected = {'t_acc_failed': ('draft', 1), 'final_review_issues': ('verified', 0)}
    with coord.transaction(directory) as state:
        before = inventory(root)
        app = json.loads((root / 'app_manifest.json').read_bytes())
        if origin not in expected or expected[origin] != (app['stage'], exit_code):
            raise ValueError('REPAIR_ORIGIN_MISMATCH')
        if assembly.verify_g1_manifest(root):
            raise ValueError('STALE_G1_MANIFEST')
        folder = directory / 'repairs' / uuid4().hex
        work = folder / 'candidate'
        intent = dict(repair_origin=origin, before_metadata_hashes={k: before[k] for k in files._METADATA},
                      before=before, allowed=sorted(allowed), inventory_dir=str(inventory_dir))
        path = folder / 'repair-intent.initialized'
        files._publish(path, files._encoded(intent), exclusive=True)
        state.update(repair_origin=origin, repair_path=str(path), repair_hash=coord.sha(path))
        coord.set_state(state, 'REPAIR_INITIALIZED')
    for name, expected_hash in before.items():
        raw = (root / name).read_bytes()
        if files._sha(raw) != expected_hash:
            raise ValueError('REPAIR_ANCHOR_CHANGED')
        files._publish(work / name, raw, exclusive=True)
    return work


def _read_intent(state):
    path = Path(state['repair_path'])
    raw = path.read_bytes()
    if files._sha(raw) != state['repair_hash']:
        raise ValueError('REPAIR_INTENT_CHANGED')
    return path.parent, json.loads(raw)


def commit_repair(root, directory, work):
    with coord.writer_lock(directory):
        state = coord.load_state(directory)
        folder, intent = _read_intent(state)
        if state['recovery_state'] != 'REPAIR_INITIALIZED' or work != folder / 'candidate':
            raise ValueError('REPAIR_STATE_CONFLICT')
        before = intent['before']
        if inventory(root) != before:
            raise ValueError('REPAIR_ANCHOR_CHANGED')
        app = assembly._manifest_document(json.loads((root / 'app_manifest.json').read_bytes()),
                                          verified=False, acceptance_report_path=None, verified_at=None)
        files._publish(work / 'app_manifest.json', files._encoded(app))
        manifest = assembly.write_g1_manifest(work, app)
        after = inventory(work)
        if before.keys() != after.keys() or assembly.verify_g1_manifest(work):
            raise ValueError('INVALID_REPAIR_CANDIDATE')
        journal = []
        for name in before:
            if name in files._METADATA or before[name] == after[name]:
                continue
            if (name not in intent['allowed'] or name.startswith('tests/')
                    or name in {'spec.json','scaffold_contract.json','project_files.json','conftest.py',
                                'pytest.ini','pyproject.toml','tox.ini','setup.cfg'}):
                raise ValueError('REPAIR_SCOPE_VIOLATION')
            if name.endswith('.py'):
                compile((work / name).read_bytes(), name, 'exec')
            journal.append(dict(path=name, before=before[name], after=after[name]))
        if not journal:
            raise ValueError('EMPTY_REPAIR')
        intent.update(repair_journal=journal, after_metadata_hashes={k: after[k] for k in files._METADATA},
                      target_metadata_payloads=dict(zip(files._METADATA, (app, manifest))))
        path = folder / 'repair-intent.prepared'
        files._publish(path, files._encoded(intent), exclusive=True)
        state.update(repair_path=str(path), repair_hash=coord.sha(path))
        coord.set_state(state, 'REPAIR_PREPARED')
        atomic_json(Path(directory) / 'generation.json', state)
        finish_repair(root, state)
        atomic_json(Path(directory) / 'generation.json', state)


def finish_repair(root, state):
    root = Path(root)
    folder, intent = _read_intent(state)
    if state['recovery_state'] != 'REPAIR_PREPARED':
        raise ValueError('REPAIR_NOT_PREPARED')
    actual = inventory(root)
    before = intent['before']
    targets = {r['path']: r['after'] for r in intent['repair_journal']}
    targets.update(intent['after_metadata_hashes'])
    if actual.keys() != before.keys() or any(
            actual[k] not in (before[k], targets.get(k)) for k in actual):
        raise ValueError('REPAIR_BYTES_CONFLICT')
    check_fs_structural_conflict(folder / 'candidate', list(targets))
    pending = {}
    for name, expected in targets.items():
        if actual[name] == expected:
            continue
        raw = (files._encoded(intent['target_metadata_payloads'][name]) if name in files._METADATA
               else (folder / 'candidate' / name).read_bytes())
        if files._sha(raw) != expected:
            raise ValueError('REPAIR_PAYLOAD_CONFLICT')
        pending[name] = raw
    for name, raw in pending.items():
        files._publish(root / name, raw)
    if inventory(root) != {**before, **targets} or assembly.verify_g1_manifest(root):
        raise ValueError('REPAIR_COMMIT_CONFLICT')
    sealed = files.seal_inventory(root, Path(intent['inventory_dir']))
    state.update(inventory_path=str(sealed), inventory_hash=coord.sha(sealed))
    coord.set_state(state, 'RETEST_REQUIRED')
