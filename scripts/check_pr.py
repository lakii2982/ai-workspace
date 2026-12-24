#!/usr/bin/env python3
"""Validate PR title, branch name and compatibility-sensitive changes."""
import argparse
import ast
import re
import subprocess
import tomllib

TYPES = "feat|fix|refactor|perf|test|docs|chore|build|ci|release"
TITLE = re.compile(rf"^({TYPES})(\([a-z0-9./-]+\))?!?: .+")
BRANCH = re.compile(
    rf"^({TYPES}|hotfix|agent)/[a-z0-9._-]+(/[a-z0-9._-]+)*$"
    r"|^(dependabot|renovate)/[a-z0-9._/-]+$"
)


def git(*args):
    return subprocess.check_output(["git", *args], encoding="utf-8").strip()


def check_version(branch, base):
    ancestor = git("merge-base", base, "HEAD")

    def version(ref):
        return tomllib.loads(git("show", f"{ref}:engine/pyproject.toml"))["project"]["version"]

    old, new = version(ancestor), version("HEAD")
    if new != old and (not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", new)
                       or branch != f"release/v{new}"):
        return f"版本号只能由对应的 release/v{new} 版本准备 PR 修改。"


DB = "engine/aiws/db.py"
DDL = re.compile(
    r"\b(?:CREATE\s+(?:(?:UNIQUE|TEMP(?:ORARY)?|VIRTUAL)\s+)?|ALTER\s+|DROP\s+)"
    r"(?:TABLE|INDEX|VIEW|TRIGGER)\b|\bPRAGMA\s+(?:\w+\.)?user_version\s*[=(]", re.I,
)


def schema_signature(source):
    """Compare definitions, including multiline SQL, independently of diff context."""
    definitions = []
    tree = ast.parse(source)
    # A docstring such as "Create table ..." is not a SQL statement.
    standalone = {n.value for n in ast.walk(tree) if isinstance(n, ast.Expr)}
    for node in ast.walk(tree):
        if node in standalone:
            continue
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id in {"_SCHEMA_SQL", "DB_USER_VERSION"}
                   for t in targets):
                definitions.append(ast.dump(node))
        elif isinstance(node, (ast.Constant, ast.JoinedStr)):
            # Include substitutions, e.g. f'PRAGMA user_version = {version}'.
            parts = node.values if isinstance(node, ast.JoinedStr) else [node]
            if any(isinstance(v, ast.Constant) and isinstance(v.value, str)
                   and DDL.search(v.value) for v in parts):
                definitions.append(ast.dump(node))
    return definitions


def check_schema(base, changes):
    if "engine/upgrade-schema.txt" not in changes:
        if DB not in changes:
            return
        if changes[DB] == "M":
            ancestor = git("merge-base", base, "HEAD")
            before = schema_signature(git("show", f"{ancestor}:{DB}"))
            after = schema_signature(git("show", f"HEAD:{DB}"))
            if before == after:
                return
    updated = {path for path, status in changes.items() if status in {"A", "M"}}
    if "engine/aiws/migration.py" not in updated or not any(
        re.fullmatch(r"engine/tests/test_migration(?:_\w+)?\.py", path) for path in updated
    ):
        return "修改了数据契约或数据库结构，必须同时更新 engine/aiws/migration.py 和迁移测试 test_migration*.py。"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--title", required=True, help="pull request title")
    parser.add_argument("--branch", required=True, help="head branch name")
    parser.add_argument("--base", required=True, help="base ref, e.g. origin/main")
    args = parser.parse_args()

    errors = []
    if not TITLE.match(args.title):
        errors.append("PR 标题必须符合 Conventional Commits，例如 `fix(upgrade): 回滚后清理状态`。")
    if not BRANCH.match(args.branch):
        errors.append(f"分支名 `{args.branch}` 必须形如 `feat/<说明>`、`fix/<说明>` 或 `agent/<名称>/<说明>`。")

    diff = git("diff", "--name-status", "--no-renames", f"{args.base}...HEAD")
    changes = {path: status for status, path in (line.split("\t", 1) for line in diff.splitlines())}
    files = changes.keys()
    if error := check_schema(args.base, changes):
        errors.append(error)
    if "engine/pyproject.toml" in files:
        if error := check_version(args.branch, args.base):
            errors.append(error)
    forbidden = [
        path for path in files
        if path.startswith(("Workspace/", ".aiws-releases/"))
        or path.rsplit("/", 1)[-1].startswith(".env")
        or path.endswith((".pem", ".key"))
    ]
    if forbidden:
        errors.append("PR 包含不应入库的文件：" + "、".join(sorted(forbidden)))

    if errors:
        for error in errors:
            print(f"::error::{error}")
        raise SystemExit(1)
    print("policy: ok")


if __name__ == "__main__":
    main()
