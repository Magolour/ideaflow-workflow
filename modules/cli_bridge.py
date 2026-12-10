"""The flow protocol for one authorized role workspace."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

from jsonschema import Draft202012Validator
from referencing import Registry
from referencing.exceptions import Unresolvable


def atomic_json(path: Path, value) -> None:
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                     delete=False) as stream:
        temp = Path(stream.name)
        try:
            json.dump(value, stream, ensure_ascii=False, allow_nan=False)
            stream.write("\n")
            stream.flush()
        except BaseException:
            stream.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def parse_json(text: str):
    def reject_constant(value):
        raise ValueError(f"Non-JSON number: {value}")

    def unique_fields(pairs):
        data = {}
        for field, value in pairs:
            if field in data:
                raise ValueError(f"Duplicate JSON field: {field}")
            data[field] = value
        return data

    return json.loads(text, object_pairs_hook=unique_fields, parse_constant=reject_constant)


def schema_errors(payload, schema) -> list[dict]:
    """JSON pointers and schema keywords stay machine-readable across languages."""
    if not isinstance(payload, dict):
        return [{"path": "", "keyword": "type", "message": "Submission must be an object"}]
    validator = Draft202012Validator(schema, registry=Registry())
    errors = []
    for issue in validator.iter_errors(payload):
        path = list(issue.absolute_path)
        if issue.validator == "required" and isinstance(issue.instance, dict):
            # jsonschema emits one error per missing property; name that field explicitly.
            missing = next((key for key in issue.validator_value
                            if issue.message == f"{key!r} is a required property"), None)
            if missing is not None:
                path.append(missing)
        pointer = "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in path)
        errors.append({"path": pointer, "keyword": issue.validator, "message": issue.message})
    return sorted(errors, key=lambda issue: (issue["path"], issue["keyword"]))


def _workspace(path: str) -> Path:
    bound = os.getenv("FLOW_WORKSPACE")
    if bound:
        # The host already resolved this directory. Resolving it again inside
        # AppContainer can require reading private ancestor directories.
        workspace = Path(bound)
        if Path(os.path.abspath(path)) != workspace:
            raise ValueError("--workspace does not match the assigned role workspace")
        return workspace
    return Path(path).resolve(strict=True)


def _file_in(workspace: Path, name: str) -> Path:
    path = Path(os.path.abspath(workspace / name))
    if not path.is_relative_to(workspace) or path == workspace:
        raise ValueError("--file must be a file inside --workspace")
    # Walk only the role's directory entries. A symlink or Windows junction
    # can otherwise redirect a lexically valid path outside the workspace.
    current = workspace
    for part in path.relative_to(workspace).parts:
        current /= part
        metadata = current.lstat()
        if (stat.S_ISLNK(metadata.st_mode)
                or getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("--file must not use symbolic links or reparse points")
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError("--file must be a file inside --workspace")
    return path


def _status(workspace: Path) -> dict:
    return parse_json(_file_in(workspace, "status.json").read_text(encoding="utf-8"))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="flow", description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    context = commands.add_parser("context", help="Print the authorized prompt and context")
    context.add_argument("--json", action="store_true", help="Print both as a JSON object")
    schema = commands.add_parser("schema", help="Print the required JSON Schema")
    submit = commands.add_parser("submit", help="Validate then atomically publish JSON")
    source = submit.add_mutually_exclusive_group(required=True)
    source.add_argument("--file", help="JSON file inside the workspace")
    source.add_argument("--stdin", action="store_true", help="Read JSON from standard input")
    status = commands.add_parser("status", help="Print the status and process retry count")
    for command in (context, schema, submit, status):
        command.add_argument("--workspace", required=True, help="Assigned work directory")
    args = parser.parse_args(argv)
    try:
        workspace = _workspace(args.workspace)
        _file_in(workspace, "status.json")
        if args.action == "status":
            output = _status(workspace)
            if output["status"] == "pending" and (workspace / "submission.json").is_file():
                output["status"] = "submitted"
        elif args.action == "context":
            prompt = _file_in(workspace, "prompt.md").read_text(encoding="utf-8")
            context_value = parse_json(_file_in(workspace, "context.json").read_text(encoding="utf-8"))
            output = {"prompt": prompt, "context": context_value}
            if not args.json:
                print(prompt)
                output = context_value
        else:
            output = parse_json(_file_in(workspace, "schema.json").read_text(encoding="utf-8"))
            if args.action == "submit":
                if args.stdin and sys.stdin is None:
                    raise ValueError("--stdin requires an open standard input stream")
                raw = sys.stdin.read() if args.stdin else _file_in(workspace, args.file).read_text(encoding="utf-8")
                payload = parse_json(raw)
                errors = schema_errors(payload, output)
                if errors:
                    print(json.dumps({"error": "INVALID_SUBMISSION", "errors": errors}),
                          file=sys.stderr)
                    return 2
                atomic_json(workspace / "submission.json", payload)
                output = {"status": "submitted"}
        print(json.dumps(output, ensure_ascii=False))
        return 0
    except (KeyError, OSError, ValueError, RecursionError, Unresolvable) as error:
        print(json.dumps({"error": "FLOW_ERROR", "message": str(error)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if stream is not None:
            stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())
