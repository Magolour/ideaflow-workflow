"""Optimistic package batches. Workers only see immutable bytes through a tracked view."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import stat
import tempfile

import file_scope
from delivery_files import excluded
from execution_contract import CONTROL
from win_process import replace_with_retry


def _snapshot(root):
    tree = {}
    def visit(folder):
        for path in folder.iterdir():
            rel = path.relative_to(root)
            if (excluded(rel) or rel.parts[0] in CONTROL or path.name.endswith('.tmp')
                    or path.name == '.env' or path.name.startswith('.env.')):
                continue
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError('LINKED_PATH: ' + str(rel))
            if stat.S_ISDIR(info.st_mode):
                tree[rel.as_posix()] = None
                visit(path)
            elif stat.S_ISREG(info.st_mode):
                tree[rel.as_posix()] = path.read_bytes()
            else:
                raise ValueError('UNSAFE_FILE: ' + str(rel))
    visit(root)
    return tree


def _members(tree, name):
    if name != '.' and tree.get(name, False) is not None:
        return None
    return tuple(sorted((Path(p).name, 'dir' if data is None else 'file')
                        for p, data in tree.items() if Path(p).parent.as_posix() == name))


class View:
    def __init__(self, tree, task):
        self._tree = tree
        self.read_set = {}
        self.dir_membership = {}
        self.write_set = {file_scope.normalize(p): tree.get(file_scope.normalize(p), False)
                          for p in task['owned_paths']}
        for path in task.get('read_paths', []):
            self.read(path)

    def read(self, path):
        name = file_scope.normalize(path)
        value = self.read_set[name] = self._tree.get(name, False)
        if value is None:
            self.listdir(name)
        return None if value is False else value

    def listdir(self, path='.'):
        name = '.' if path == '.' else file_scope.normalize(path)
        self.dir_membership[name] = _members(self._tree, name)
        return self.dir_membership[name]

    def conflicts(self, tree):
        return {p for group in (self.read_set, self.write_set) for p, value in group.items()
                if tree.get(p, False) != value} | {
                    p for p, value in self.dir_membership.items() if _members(tree, p) != value}


def _overlay(tree, patch):
    out = tree.copy()
    for name, data in patch.items():
        if data is None:
            out.pop(name, None)
        else:
            for parent in Path(name).parents:
                if parent != Path('.'):
                    if out.setdefault(parent.as_posix(), None) is not None:
                        raise ValueError('PATH_CONFLICT: ' + name)
            out[name] = data
    return out


def _replace(root, name, data):
    target = root / name
    if data is None:
        target.unlink(missing_ok=True)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        tmp = Path(stream.name)
        stream.write(data)
    try:
        replace_with_retry(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def run_batch(root, tasks, worker, verify, *, max_parallel=2):
    """Run a ready frontier. verify(stage) must explicitly accept the merged product."""
    from agentic_executor import _workspace_lock
    root = Path(root).resolve()
    ids = {t['task_id'] for t in tasks}
    if not tasks or len(ids) != len(tasks) or any(ids.intersection(t.get('depends_on', [])) for t in tasks):
        raise ValueError('OCC_INVALID_FRONTIER')
    scopes = []
    for task in tasks:
        paths = task['owned_paths']
        scope = [task['package_root']] if task.get('package_root') else paths
        if not paths or any(file_scope.overlaps(scope, prev) for prev in scopes):
            raise ValueError('OCC_SCOPE_OVERLAP')
        scopes.append(scope)
    names = [file_scope.normalize(p) for t in tasks for p in t['owned_paths']]
    if len(set(p.casefold() for p in names)) != len(names):
        raise ValueError('OCC_SCOPE_OVERLAP')
    if any(excluded(Path(p)) or Path(p).parts[0] in CONTROL or Path(p).name.startswith('.env')
           or p.endswith('.tmp') for p in names):
        raise ValueError('OCC_SCOPE_ESCAPE')
    file_scope.check_fs_structural_conflict(root, names)
    base = _snapshot(root)
    results = {}
    retries = {t['task_id']: [] for t in tasks}

    def execute(task, tree):
        view = View(tree, task)
        patch, result = worker(task, view)
        if set(patch) != set(view.write_set) or any(
                v is not None and not isinstance(v, bytes) for v in patch.values()):
            raise ValueError('OCC_SCOPE_ESCAPE')
        return view, patch, result

    def others(key):
        return _overlay(base, {p: v for k, (_, patch, _) in results.items()
                               if k != key for p, v in patch.items()})

    with ThreadPoolExecutor(max_workers=max_parallel) as pool:
        pending = list(tasks)
        for _ in range(len(tasks) + 1):
            futures = {t['task_id']: pool.submit(execute, t, others(t['task_id'])) for t in pending}
            results.update({k: f.result() for k, f in futures.items()})
            pending = []
            for task in tasks:
                key = task['task_id']
                stale = results[key][0].conflicts(others(key))
                if stale:
                    retries[key].append(sorted(stale))
                    pending.append(task)
            if not pending:
                break
        else:
            raise ValueError('OCC_UNSTABLE_READS')

    merged = others(None)
    with tempfile.TemporaryDirectory() as folder:
        stage = Path(folder)
        for name, data in merged.items():
            path = stage / name
            if data is None:
                path.mkdir(parents=True, exist_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        if verify(stage) is not True:
            raise ValueError('OCC_VERIFICATION_FAILED')
        final = _snapshot(stage)
        if any(final.get(p, False) != merged.get(p, False) for p in names):
            raise ValueError('OCC_VERIFIER_CHANGED_SOURCE')
    changed = sorted(p for p in base.keys() | final.keys()
                     if base.get(p, False) != final.get(p, False)
                     and (isinstance(base.get(p), bytes) or isinstance(final.get(p), bytes)))
    with _workspace_lock(root):
        current = _snapshot(root)
        if current != base:
            stale = {key: sorted(view.conflicts(current)) for key, (view, _, _) in results.items()}
            raise ValueError('OCC_WORKSPACE_CHANGED: ' + str(stale))
        file_scope.check_fs_structural_conflict(root, changed)
        applied = []
        try:
            for name in changed:
                _replace(root, name, final.get(name))
                applied.append(name)
        except BaseException:
            for name in reversed(applied):
                _replace(root, name, base.get(name))
            raise
    return {key: dict(result=result, conflicts=retries[key], read_set=sorted(view.read_set),
                      write_set=sorted(view.write_set), dir_membership=sorted(view.dir_membership))
            for key, (view, _, result) in results.items()}
