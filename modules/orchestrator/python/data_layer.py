"""DDL checks for execution on an isolated SQLite database."""
import ast
from contextlib import contextmanager
import re
import sqlite3


def ddl_violations(source):
    tree = ast.parse(source)
    return [n.lineno for n in ast.walk(tree) if isinstance(n, ast.Constant)
            and isinstance(n.value, str) and re.search(
                r'\b(?:create|alter|drop)\s+(?:(?:temp(?:orary)?|unique|virtual)\s+)?'
                r'(?:table|index|view|trigger)\b', n.value, re.I)]


DDL = {getattr(sqlite3, k) for k in dir(sqlite3)
       if k.startswith(('SQLITE_CREATE_', 'SQLITE_DROP_', 'SQLITE_ALTER_'))}
DDL.update({sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH, sqlite3.SQLITE_REINDEX})


class GuardedConnection(sqlite3.Connection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        super().set_authorizer(self._check)

    @staticmethod
    def _check(action, arg, value, database, trigger):
        if action in DDL or action == sqlite3.SQLITE_PRAGMA and arg.lower() in {
                'writable_schema', 'schema_version'}:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def set_authorizer(self, callback):
        raise sqlite3.DatabaseError('DDL_GUARD_LOCKED')


def schema_snapshot(db):
    return tuple(db.execute('SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name'))


@contextmanager
def guarded_database(path, *, owner=False):
    factory = sqlite3.Connection if owner else GuardedConnection
    db = sqlite3.connect(path, factory=factory)
    try:
        before = schema_snapshot(db)
        with db:
            yield db
            if not owner and before != schema_snapshot(db):
                raise sqlite3.DatabaseError('SCHEMA_DRIFT')
    finally:
        db.close()
