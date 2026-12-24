"""Resolve a package's static public API without importing project code."""
import ast
from importlib.util import resolve_name
from pathlib import Path

from file_scope import check_fs_structural_conflict


def resolve_export(root, module, name):
    prefix = module['import_path']
    files = {}
    check_fs_structural_conflict(root, module['owned_paths'])
    for rel in module['owned_paths']:
        parts = Path(rel).relative_to(module['package_root']).with_suffix('').parts
        package = parts[-1] == '__init__'
        dotted = '.'.join((prefix, *(parts[:-1] if package else parts)))
        if dotted in files:
            raise ValueError('AMBIGUOUS_MODULE')
        files[dotted] = Path(root) / rel, package
    current = prefix
    visited = set()
    while True:
        if (current, name) in visited or current not in files:
            raise ValueError('REEXPORT_CYCLE_OR_ESCAPE')
        visited.add((current, name))
        path, package = files[current]
        tree = ast.parse(path.read_text(encoding='utf-8-sig'))
        matches = []
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name == name:
                    matches.append(node)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name == '*':
                        raise ValueError('AMBIGUOUS_EXPORT')
                    if (alias.asname or alias.name) == name:
                        matches.append((node, alias.name))
            elif any((isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, (ast.Store, ast.Del)))
                     or (isinstance(n, ast.alias) and (n.asname or n.name.split('.')[0]) == name)
                     or (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == name)
                     for n in ast.walk(node)):
                raise ValueError('SHADOWED_EXPORT')
        if len(matches) != 1:
            raise ValueError('AMBIGUOUS_OR_MISSING_EXPORT')
        binding = matches[0]
        if isinstance(binding, tuple):
            node, name = binding
            try:
                current = resolve_name('.' * node.level + (node.module or ''),
                                       current if package else current.rpartition('.')[0])
            except ImportError as exc:
                raise ValueError('RELATIVE_ESCAPE') from exc
            continue
        for item in binding.body:
            if isinstance(item, (ast.Pass, ast.Expr)) and (
                    isinstance(item, ast.Pass) or isinstance(item.value, ast.Constant)):
                continue
            if isinstance(item, ast.If) and isinstance(item.test, ast.Constant) and not item.test.value:
                continue
            if isinstance(item, ast.Return) and (item.value is None or
                    isinstance(item.value, ast.Constant) and item.value.value in (None, Ellipsis)):
                break
            if isinstance(item, ast.Raise) and 'NotImplementedError' in ast.unparse(item):
                break
            return binding
        raise ValueError('EMPTY_EXPORT')
