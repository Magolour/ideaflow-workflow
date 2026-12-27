"""Single-writer protocol for durable generation, acceptance and repair transitions."""
from contextlib import contextmanager
from pathlib import Path
import hashlib
import json
import os
import sqlite3
from uuid import uuid4

from acceptance_report import validate_acceptance_report
from execution_contract import atomic_json, digest

OWNER = 'v2_coordinator'
BLOCKED = {'RECOVERY_REQUIRED', 'DB_RECOVERY_REQUIRED'}
FIELDS = ('recovery_state', 'recovery_reason', 'recovery_blocker', 'last_delivered_generation',
          'active_generation', 'pending_generation', 'repair_origin', 'feature_change_manifest',
          'authorization_diff')


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@contextmanager
def writer_lock(directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / 'writer.lock').open('a+b') as stream:
        stream.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError('WRITER_BUSY') from exc
        yield


def load_state(directory):
    path = Path(directory) / 'generation.json'
    if not path.exists():
        return dict(protocol_version=2, recovery_owner=OWNER, recovery_state='IDLE',
                    absorbed_attempts={}, repair_rounds=0)
    state = json.loads(path.read_bytes())
    if state.get('protocol_version') != 2 or state.get('recovery_owner') != OWNER:
        raise ValueError('RECOVERY_OWNER_CONFLICT')
    return state


@contextmanager
def transaction(directory):
    with writer_lock(directory):
        state = load_state(directory)
        if state['recovery_state'] in BLOCKED:
            raise ValueError(state['recovery_state'])
        yield state
        atomic_json(Path(directory) / 'generation.json', state)


def set_state(state, phase, reason=None):
    state.update(recovery_state=phase, recovery_reason=reason,
                 recovery_blocker=phase if phase in BLOCKED else None)


def reset_on_rollback(directory, *, target_iteration_id=None):
    """Clear discarded-iteration coordinator locks and attempt hashes after an audited checkpoint rollback."""
    with writer_lock(directory):
        path = Path(directory) / 'generation.json'
        if not path.exists():
            return None
        state = load_state(directory)
        state.update(
            absorbed_attempts={},
            repair_rounds=0,
            repair_origin=None,
            pending_generation=target_iteration_id,
            attempt_id=None,
            report_path=None,
            transition_pin=None,
            repair_path=None,
            repair_hash=None,
        )
        set_state(state, 'PENDING' if target_iteration_id else 'IDLE', None)
        atomic_json(path, state)
        return state


def absorb_attempt(state, report):
    attempt = state['attempt_id']
    if report is None:
        set_state(state, 'T_ACC_RETRY', 'MISSING_TERMINAL_REPORT')
        return
    try:
        if report.get('attempt_id') != attempt:
            raise ValueError('ATTEMPT_CONFLICT')
        validate_acceptance_report(report, policy_version=state.get("policy_version"),
                                   capability=state.get("capability"),
                                   report_path=state.get("report_path"))
        if (state.get("policy_version") == "v2" and report.get("status") == "passed"
                and state.get("baseline_hash") != report["baseline_ref"]["hash"]):
            raise ValueError("BASELINE_CONFLICT")
        fingerprint = digest(report)
        previous = state['absorbed_attempts'].get(attempt)
        if previous and previous != fingerprint:
            raise ValueError('REPORT_CONFLICT')
        code = report['exit_code']
        if code == 1 and not previous:
            state['repair_rounds'] += 1
        state['absorbed_attempts'][attempt] = fingerprint
        state['repair_origin'] = 't_acc_failed' if code == 1 else None
        set_state(state, ['T_ACC_PASSED', 'T_ACC_FAILED', 'T_ACC_INPUT_ERROR',
                          'T_ACC_INTERNAL_ERROR'][code])
    except (TypeError, AttributeError, ValueError, KeyError) as exc:
        set_state(state, 'RECOVERY_REQUIRED', str(exc))


def restore_database(record):
    from win_process import replace_with_retry
    db, backup = Path(record['database']), Path(record['backup'])
    if (record.get('quiesce_proof', {}).get('write_resumed') is not False
            or not backup.is_file() or sha(backup) != record.get('backup_sha256')
            or not db.is_file() or db.resolve() == backup.resolve()):
        raise ValueError('DB_RESTORE_UNSAFE')
    connection = sqlite3.connect(db, timeout=0)
    try:
        busy, log, flushed = connection.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        if busy != 0 or log != flushed:
            raise ValueError('DB_CHECKPOINT_BUSY')
    finally:
        connection.close()
    tmp = db.with_name(uuid4().hex + '.restore')
    try:
        tmp.write_bytes(backup.read_bytes())
        if sha(tmp) != record['backup_sha256']:
            raise ValueError('BACKUP_CHANGED')
        replace_with_retry(tmp, db)
    finally:
        tmp.unlink(missing_ok=True)


def recover_project_state(directory, workspace=None):
    with writer_lock(directory):
        path = Path(directory) / 'generation.json'
        state = load_state(directory)
        phase = state['recovery_state']
        try:
            if phase == 'T_ACC_RUNNING':
                report = Path(state['report_path'])
                body = json.loads(report.read_bytes()) if report.is_file() else None
                if body and state.get('baseline_hash') and body.get('status') in {'passed','failed'}:
                    if body.get('baseline_ref', {}).get('hash') != state['baseline_hash']:
                        raise ValueError('BASELINE_CONFLICT')
                absorb_attempt(state, body)
                if state['recovery_state'] == 'T_ACC_PASSED' and state.get('transition_pin'):
                    from delivery_files import recover_verification_transition
                    recover_verification_transition(workspace, state['transition_pin'])
            elif phase == 'REPAIR_INITIALIZED':
                set_state(state, 'REPAIR_RETRY')
            elif phase == 'REPAIR_PREPARED':
                from repair_commit import finish_repair
                finish_repair(workspace, state)
            elif phase in ('DB_MIGRATING', 'DB_VERIFIED'):
                restore_database(state['db'])
                set_state(state, 'ACTIVATION_ABORTED')
            elif phase == 'ACTIVATED':
                if not activated(state):
                    raise ValueError('INCOMPLETE_ACTIVATION')
            elif phase not in BLOCKED | {'IDLE','PENDING','DELIVERED','T_ACC_RETRY','T_ACC_FAILED',
                    'T_ACC_INPUT_ERROR','T_ACC_INTERNAL_ERROR','T_ACC_PASSED','REPAIR_RETRY',
                    'ACTIVATION_ABORTED','RETEST_REQUIRED'}:
                raise ValueError('UNKNOWN_RECOVERY_STATE')
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError) as exc:
            set_state(state, 'DB_RECOVERY_REQUIRED' if phase.startswith('DB_') else 'RECOVERY_REQUIRED',
                      str(exc))
        atomic_json(path, state)
        return state


def activated(state):
    gate = state.get('delivery_gate', {})
    generation = state.get('active_generation')
    return all((state['recovery_state'] in {'ACTIVATED', 'DELIVERED'},
                gate.get('can_confirm') is True, gate.get('technical_verified') is True,
                bool(gate.get('evidence_hash')), state.get('db_verified') is True,
                bool(generation), generation == state.get('last_delivered_generation'),
                state.get('pending_generation') is None))


def activate(directory, gate, *, database=None, migrate=None, verify=None, quiesce=None, resume=None):
    """Caller supplies the service-specific write barrier and schema verification."""
    with writer_lock(directory):
        path = Path(directory) / 'generation.json'
        state = load_state(directory)
        generation = state.get('pending_generation')
        if (not generation or state['recovery_state'] != 'T_ACC_PASSED'
                or gate.get('can_confirm') is not True or gate.get('technical_verified') is not True
                or not gate.get('evidence_hash') or sha(state['report_path']) != gate['evidence_hash']):
            raise ValueError('DELIVERY_NOT_AUTHORIZED')
        state.update(delivery_gate=gate, db_verified=False)
        if database is not None:
            db = Path(database).resolve(strict=True)
            proof = quiesce()
            if proof.get('write_resumed') is not False:
                raise ValueError('QUIESCE_REQUIRED')
            backup = Path(directory) / (uuid4().hex + '.sqlite')
            source, target = sqlite3.connect(db), sqlite3.connect(backup)
            try:
                source.backup(target)
                target.close()
                state['db'] = dict(database=str(db), backup=str(backup), backup_sha256=sha(backup),
                                   quiesce_proof=proof)
                set_state(state, 'DB_MIGRATING')
                atomic_json(path, state)
                with source:
                    migrate(source)
                    if verify(source) is not True:
                        raise ValueError('DB_VERIFY_FAILED')
            finally:
                source.close()
                target.close()
            set_state(state, 'DB_VERIFIED')
            atomic_json(path, state)
        state.update(active_generation=generation, last_delivered_generation=generation,
                     pending_generation=None, db_verified=True)
        set_state(state, 'ACTIVATED')
        if not activated(state):
            raise ValueError('ACTIVATION_CONFLICT')
        atomic_json(path, state)
        if database is not None:
            state['db']['quiesce_proof']['write_resumed'] = True
            atomic_json(path, state)
            resume()
        set_state(state, 'DELIVERED')
        atomic_json(path, state)
