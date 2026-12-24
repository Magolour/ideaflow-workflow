"""Repository-relative write scopes, shared by planning and execution."""
from collections import deque
from pathlib import Path
import re


def normalize(path, *, pattern=False):
    raw = str(path).replace('\\', '/')
    while raw.startswith('./'):
        raw = raw[2:]
    if not raw or raw != raw.strip() or raw.startswith('/'):
        raise ValueError('UNSAFE_PATH: expected a repository-relative path')
    parts = raw.rstrip('/').split('/')
    for part in parts:
        if (not part or part in {'.', '..'} or part.lower() == '.git'
                or part.endswith((' ', '.')) or any(ord(c) < 32 for c in part)
                or re.search(r'[<>:"|]', part)
                or (not pattern and re.search(r'[*?]', part))
                or re.match(r'^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)', part, re.I)):
            raise ValueError('UNSAFE_PATH: invalid path segment')
    return '/'.join(parts)


def resolve_inside(root, path):
    root = Path(root).resolve()
    candidate = root / normalize(path)
    if not candidate.resolve().is_relative_to(root):
        raise ValueError('UNSAFE_PATH: linked path leaves the workspace')
    return candidate


def validate_scopes(root, paths):
    result = []
    for raw in paths:
        scope = normalize(raw, pattern=True)
        prefix = re.split(r'[*?]', scope, maxsplit=1)[0].rstrip('/')
        if prefix:
            resolve_inside(root, prefix)
        result.append(scope)
    return result


def _tokens(pattern):
    tokens = []
    i = 0
    while i < len(pattern):
        if pattern.startswith('**/', i):
            tokens.append('DEEP_DIR'); i += 3
        elif pattern.startswith('**', i):
            tokens.append('DEEP'); i += 2
        elif pattern[i] == '*':
            tokens.append('STAR'); i += 1
        elif pattern[i] == '?':
            tokens.append('ONE'); i += 1
        else:
            tokens.append(('CHAR', pattern[i])); i += 1
    return tokens


def _automaton(pattern):
    # Each transition carries a literal, any character, or any non-slash character.
    edges, eps = [[]], [[]]
    at = 0
    def new():
        edges.append([]); eps.append([])
        return len(edges) - 1
    for token in _tokens(pattern):
        nxt = new()
        if token == 'DEEP_DIR':
            loop = new()
            eps[at].extend([nxt, loop])
            edges[loop].extend([('ANY', loop), ('/', nxt)])
        elif token in {'DEEP', 'STAR'}:
            eps[at].append(nxt)
            edges[at].append(('ANY' if token == 'DEEP' else 'SEG', at))
        else:
            edges[at].append(('SEG' if token == 'ONE' else token[1], nxt))
        at = nxt
    return edges, eps, at


def _intersects(left, right):
    le, lp, lf = _automaton(left)
    re_, rp, rf = _automaton(right)
    todo, seen = deque([(0, 0)]), set()
    while todo:
        a, b = todo.popleft()
        if (a, b) in seen:
            continue
        seen.add((a, b))
        if a == lf and b == rf:
            return True
        todo.extend((n, b) for n in lp[a])
        todo.extend((a, n) for n in rp[b])
        for x, na in le[a]:
            for y, nb in re_[b]:
                if (x == y or 'ANY' in {x, y}
                        or (x == 'SEG' and y != '/') or (y == 'SEG' and x != '/')):
                    todo.append((na, nb))
    return False


def overlaps(left, right, *, strict=False):
    if not left or not right:
        return True  # Unknown scope cannot establish independent ownership.
    for a in left:
        for b in right:
            a, b = normalize(a, pattern=True).casefold(), normalize(b, pattern=True).casefold()
            if a == b or (not strict and (a.startswith(b + '/') or b.startswith(a + '/'))):
                return True
            if _intersects(a, b):
                return True
    return False


def allows(path, scopes, *, strict=False):
    try:
        path = normalize(path).casefold()
        for raw in scopes:
            scope = normalize(raw, pattern=True).casefold()
            if not re.search(r'[*?]', scope):
                if path == scope or (not strict and path.startswith(scope + '/')):
                    return True
            elif _intersects(path, scope):
                return True
        return False
    except ValueError:
        return False


def check_fs_structural_conflict(root, paths):
    """Reject aliases, reparse points and file/ancestor collisions before any write."""
    import stat
    root = Path(root).absolute()
    names, files, directories = {}, set(), set()
    for raw in ([paths] if isinstance(paths, (str, Path)) else paths):
        if not isinstance(raw, (str, Path)):
            raise ValueError("UNSAFE_PATH")
        name = normalize(raw)
        if len(name.encode("utf-16-le")) // 2 > 240:
            raise ValueError("PATH_TOO_LONG: " + name)
        current = root
        parts = name.split("/")
        for index, part in enumerate([""] + parts):
            current = current / part
            relative = "/".join(parts[:index])
            key = relative.casefold()
            leaf = index == len(parts)
            if names.setdefault(key, relative) != relative:
                raise ValueError("PATH_ALIAS: " + relative)
            if key in files or (leaf and key in directories):
                raise ValueError("PATH_CONFLICT: " + relative)
            (files if leaf else directories).add(key)
            try:
                info = current.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError("LINKED_PATH: " + relative)
            if index and not any(child.name == part for child in current.parent.iterdir()):
                raise ValueError("PATH_ALIAS: " + relative)
            if leaf:
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("UNSAFE_FILE: " + relative)
            elif not stat.S_ISDIR(info.st_mode):
                raise ValueError("PATH_CONFLICT: " + relative)
