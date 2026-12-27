"""Project-owned iteration history, deliberately outside the restorable trees."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from threading import RLock
from uuid import uuid4

import coordinator
from project_store import _child, _read, _write, atomic_write


CLOSED = {'completed', 'rejected_by_user', 'superseded_by_next_feedback', 'discarded',
          'rolled_back', 'stale'}
STAGES = ('prepared', 'checkpoint_created', 'applying', 'applied', 'execution_started')
PREFIX = {'feedback': 'FB', 'drafts': 'CR', 'iterations': 'IT', 'transactions': 'TXN',
          'deliveries': 'DLV'}
_LOCK = RLock()


class IterationStore:
    def __init__(self, out_dir):
        self.workspace = Path(out_dir).resolve()
        parent = self.workspace.parent
        managed = (parent / 'project.json').is_file()
        name = 'iteration-control' if managed else self.workspace.name + '-iteration-control'
        self.root = _child(parent, name)
        if self.root.is_relative_to(self.workspace):
            raise ValueError('Iteration control must be outside the workspace')
        with _LOCK:
            self.root.mkdir(parents=True, exist_ok=True)
            for folder in (*PREFIX, 'archived_evidence'):
                _child(self.root, folder).mkdir(exist_ok=True)
            if not self._ledger.exists():
                _write(self._ledger, dict(feedback_seq=0, iteration_seq=1, delivery_seq=0,
                                          active_feedback_id=None))
            _child(self.root, 'audit.jsonl').touch(exist_ok=True)
            self._reconcile_feedback()

    def recover_project_state(self):
        from coordinator import recover_project_state
        return recover_project_state(self.root, self.workspace)

    def generation_snapshot(self):
        from coordinator import load_state, FIELDS
        state = load_state(self.root)
        return {key: state.get(key) for key in FIELDS}

    @property
    def _ledger(self):
        return _child(self.root, 'ledger.json')

    def ledger(self):
        return _read(self._ledger)

    def _next(self, field, floor=0):
        with _LOCK:
            ledger = self.ledger()
            ledger[field] = max(ledger[field], floor) + 1
            _write(self._ledger, ledger)
            return ledger[field]

    def next_feedback_id(self):
        return f"FB-{self._next('feedback_seq'):04d}"

    def next_iteration_id(self):
        return f"IT-{self._next('iteration_seq'):04d}"

    def next_delivery_seq(self, floor=0):
        return self._next('delivery_seq', floor)

    def _path(self, folder, key):
        if not isinstance(key, str) or not re.fullmatch(PREFIX[folder] + '-[a-zA-Z0-9_-]+', key):
            raise ValueError('Invalid iteration record ID')
        return _child(_child(self.root, folder), key + '.json')

    def _rows(self, folder):
        return [_read(self._path(folder, path.stem))
                for path in sorted(_child(self.root, folder).glob('*.json'))]

    def _reconcile_feedback(self):
        active = [row['feedback_id'] for row in self._rows('feedback') if row['status'] not in CLOSED]
        if len(active) > 1:
            raise RuntimeError('Multiple active feedback records')
        ledger = self.ledger()
        current = active[0] if active else None
        if ledger['active_feedback_id'] != current:
            _write(self._ledger, dict(ledger, active_feedback_id=current))

    def active_feedback(self):
        with _LOCK:
            key = self.ledger()['active_feedback_id']
            return self.get_feedback(key) if key else None

    def get_feedback(self, feedback_id):
        return _read(self._path('feedback', feedback_id))

    def save_feedback(self, row):
        with _LOCK:
            key = row['feedback_id']
            path = self._path('feedback', key)
            ledger = self.ledger()
            if row['status'] not in CLOSED:
                if ledger['active_feedback_id'] not in (None, key):
                    raise RuntimeError('FEEDBACK_ALREADY_ACTIVE')
                ledger['active_feedback_id'] = key
            elif ledger['active_feedback_id'] == key:
                ledger['active_feedback_id'] = None
            _write(path, row)
            _write(self._ledger, ledger)
            return row

    def create_feedback(self, **fields):
        with _LOCK:
            return self.save_feedback({'status': 'planning', **fields, 'feedback_id': self.next_feedback_id()})

    def update_feedback(self, feedback_id, **fields):
        with _LOCK:
            return self.save_feedback(dict(self.get_feedback(feedback_id), **fields))

    def delete_feedback(self, feedback_id):
        return self.update_feedback(feedback_id, status='discarded')

    def get_draft(self, change_id):
        return _read(self._path('drafts', change_id))

    def save_draft(self, row):
        with _LOCK:
            _write(self._path('drafts', row['change_id']), row)
            return row

    def update_draft(self, change_id, **fields):
        with _LOCK:
            return self.save_draft(dict(self.get_draft(change_id), **fields))

    def delete_draft(self, change_id):
        return self.update_draft(change_id, status='discarded')

    def find_by_idempotency_key(self, key):
        with _LOCK:
            return next((row for row in self._rows('transactions') if row['idempotency_key'] == key), None)

    def create_transaction(self, idempotency_key, change_id, **fields):
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise ValueError('Missing idempotency key')
        with _LOCK:
            existing = self.find_by_idempotency_key(idempotency_key)
            if existing:
                if existing['change_id'] != change_id:
                    raise ValueError('IDEMPOTENCY_KEY_CONFLICT')
                return existing
            row = dict(fields, txn_id='TXN-' + uuid4().hex, status='prepared',
                       idempotency_key=idempotency_key, change_id=change_id)
            _write(self._path('transactions', row['txn_id']), row)
            return row

    def update_transaction(self, txn_id, status, **fields):
        with _LOCK:
            path = self._path('transactions', txn_id)
            row = _read(path)
            previous = row['status']
            if fields.keys() & {'idempotency_key', 'change_id'}:
                raise ValueError('Immutable transaction identity')
            if status != previous and (previous == 'aborted' or
                    (status != 'aborted' and status not in STAGES[STAGES.index(previous)+1:STAGES.index(previous)+2])):
                raise ValueError('Invalid transaction transition')
            row.update(fields, status=status)
            _write(path, row)
            return row

    def list_incomplete_transactions(self):
        with _LOCK:
            return [row for row in self._rows('transactions') if row['status'] in STAGES and not row.get('closed')]

    def archive_delivery(self, delivery_dict):
        with _LOCK:
            key = delivery_dict['delivery_id']
            path = self._path('deliveries', key)
            if path.exists():
                raise FileExistsError(key)
            ledger = self.ledger()
            _write(self._ledger, dict(ledger, delivery_seq=max(ledger['delivery_seq'], int(key[4:]))))
            _write(path, delivery_dict)

    def archive_repairs(self, iteration_id, tasks, edges):
        with _LOCK:
            path = self._path('iterations', iteration_id)
            row = _read(path) if path.exists() else {'iteration_id': iteration_id}
            row.setdefault('repair_tasks', {}).update(tasks)
            row.setdefault('edges', []).extend(edges)
            _write(path, row)

    def archive_tacc_evidence(self, iteration_id, tacc_control_dir, final_review_meta=None):
        self._path('iterations', iteration_id)
        control = Path(tacc_control_dir)
        if control.is_symlink() or control.resolve() != control.absolute():
            raise ValueError('Redirected evidence directory')
        folder = _child(_child(self.root, 'archived_evidence'), iteration_id)
        if folder.exists():
            folder = _child(folder, uuid4().hex)
        folder.mkdir()
        hashes = {}

        def capture(source, relative, root):
            if not source.is_file():
                return
            if source.is_symlink() or not source.resolve().is_relative_to(root.resolve()):
                raise ValueError('Invalid evidence path')
            data = source.read_bytes()
            target = folder / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(target, data)
            hashes[relative.as_posix()] = sha256(data).hexdigest()

        for filename in ('acceptance_report.json', 'final_review.json', 'final_review.md'):
            for source in control.rglob(filename):
                capture(source, source.relative_to(control), control)
        review = final_review_meta or {}
        for field in ('report_path', 'report_json', 'report_md'):
            if review.get(field):
                source = self.workspace / review[field]
                if source.suffix.lower() not in {'.json', '.md'} or source.name.lower() == 'cli-config.local.json':
                    raise ValueError('Invalid review file')
                root = control if source.resolve().is_relative_to(control.resolve()) else self.workspace
                capture(source, Path('final_review') / source.name, root)
        result = dict(iteration_id=iteration_id, evidence_available=bool(hashes), sha256=hashes,
                      final_review=review, archive=folder.relative_to(self.root).as_posix())
        if not hashes:
            result['reason'] = 'rolled_back_before_verification'
        _write(folder / 'manifest.json', result)
        return result

    def append_audit(self, event_type, payload):
        event = dict(event_type=event_type, payload=payload, at=datetime.now(timezone.utc).isoformat())
        with _LOCK, _child(self.root, 'audit.jsonl').open('ab') as stream:
            stream.write((json.dumps(event, ensure_ascii=False) + '\n').encode('utf-8'))
            stream.flush()
            os.fsync(stream.fileno())

    def finish_rollback(self, checkpoint_id, evidence, delivery_seq, *, target_iteration_id=None):
        with _LOCK:
            for draft in self._rows('drafts'):
                if draft.get('status') not in CLOSED | {'applied', 'confirmed', 'consumed', 'rejected'}:
                    self.update_draft(draft['change_id'], status='stale')
            active = self.active_feedback()
            if active:
                self.update_feedback(active['feedback_id'], status='rolled_back')
            for row in self.list_incomplete_transactions():
                self.update_transaction(row['txn_id'], 'aborted', reason='rolled_back')
            ledger = self.ledger()
            _write(self._ledger, dict(ledger, active_feedback_id=None,
                                      delivery_seq=max(delivery_seq, ledger['delivery_seq'])))
            coordinator.reset_on_rollback(self.root, target_iteration_id=target_iteration_id)
            self.append_audit('rollback', dict(checkpoint_id=checkpoint_id, evidence=evidence))
