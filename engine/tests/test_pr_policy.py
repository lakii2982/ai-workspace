import sys

import pytest

from scripts import check_pr

MIGRATION = "engine/aiws/migration.py"
TEST = "engine/tests/test_migration.py"
TOKEN = "engine/upgrade-schema.txt"
DB = "engine/aiws/db.py"
SCHEMA = '''DB_USER_VERSION = 2
_SCHEMA_SQL = """
CREATE TABLE records (
    name TEXT
);
"""
conn.execute(f"PRAGMA user_version = {DB_USER_VERSION}")
'''


def policy(monkeypatch, *, title="ci: check policy", branch="feat/ci-policy", changes=None,
           before=SCHEMA, after=SCHEMA):
    diff = "\n".join(f"{status}\t{path}" for path, status in (changes or {}).items())
    calls = {
        ("diff", "--name-status", "--no-renames", "origin/main...HEAD"): diff,
        ("merge-base", "origin/main", "HEAD"): "ancestor",
        ("show", f"ancestor:{DB}"): before,
        ("show", f"HEAD:{DB}"): after,
        ("show", "ancestor:engine/pyproject.toml"): before,
        ("show", "HEAD:engine/pyproject.toml"): after,
    }
    monkeypatch.setattr(check_pr, "git", lambda *args: calls[args])
    monkeypatch.setattr(sys, "argv", [
        "check_pr.py", "--title", title, "--branch", branch, "--base", "origin/main",
    ])
    check_pr.main()


@pytest.mark.parametrize("branch,title", [
    ("feat/ci-code-and-contract-hardening", "feat(db)!: change schema"),
    ("dependabot/pip/engine/mcp-1.2", "build(deps): update mcp"),
    ("agent/cli/fix", "fix: 参数检查"),
])
def test_valid_pr(monkeypatch, branch, title):
    policy(monkeypatch, branch=branch, title=title)


@pytest.mark.parametrize("args,error", [
    ({"branch": "main"}, "分支名"),
    ({"branch": "feat/Mixed"}, "分支名"),
    ({"title": "update things"}, "标题"),
    ({"title": "feat:no space"}, "标题"),
])
def test_invalid_pr(monkeypatch, capsys, args, error):
    with pytest.raises(SystemExit, match="1"):
        policy(monkeypatch, **args)
    assert error in capsys.readouterr().out


@pytest.mark.parametrize("branch,new,allowed", [
    ("feat/version", "1.2.4", False),
    ("release/v1.2.5", "1.2.4", False),
    ("release/v1.2.4", "1.2.4", True),
    ("release/v1.2.04", "1.2.04", False),
    ("build/deps", "1.2.3", True),
])
def test_version_policy(monkeypatch, branch, new, allowed):
    args = dict(branch=branch, changes={"engine/pyproject.toml": "M"},
                before='[project]\nversion = "1.2.3"', after=f'[project]\nversion = "{new}"')
    if allowed:
        policy(monkeypatch, **args)
    else:
        with pytest.raises(SystemExit, match="1"):
            policy(monkeypatch, **args)


@pytest.mark.parametrize("source", [TOKEN, DB])
@pytest.mark.parametrize("support", [
    {}, {MIGRATION: "M"}, {TEST: "A"}, {MIGRATION: "D", TEST: "M"},
    {MIGRATION: "M", TEST: "D"}, {"other/migration.py": "A", "test_migration.md": "A"},
])
def test_requires_both_migration_and_tests(monkeypatch, capsys, source, support):
    with pytest.raises(SystemExit, match="1"):
        policy(monkeypatch, changes={source: "M", **support}, after=SCHEMA.replace("TEXT", "BLOB"))
    assert "migration.py" in capsys.readouterr().out


@pytest.mark.parametrize("after", [
    SCHEMA.replace("= 2", "= 3"),
    SCHEMA.replace("{DB_USER_VERSION}", "{other}"),
    SCHEMA + 'conn.execute("alter table records add column id integer")',
    SCHEMA + 'conn.execute("CREATE UNIQUE INDEX names ON records(name)")',
    SCHEMA + 'conn.execute("DROP TABLE records")',
    SCHEMA + 'conn.execute("PRAGMA user_version(3)")',
    "",
])
def test_schema_definitions(monkeypatch, after):
    with pytest.raises(SystemExit, match="1"):
        policy(monkeypatch, changes={DB: "M"}, after=after)
    policy(monkeypatch, changes={DB: "M", MIGRATION: "M", TEST: "M"}, after=after)


def test_contract_with_new_migration_test(monkeypatch):
    policy(monkeypatch, changes={TOKEN: "M", MIGRATION: "M", "engine/tests/test_migration_v3.py": "A"})


def test_database_changes_outside_schema(monkeypatch):
    policy(monkeypatch, changes={DB: "M"}, after=SCHEMA + '''
def example():
    """Create table records using the normal initialization path."""
# CREATE TABLE and DB_USER_VERSION mentioned in comments
conn.execute("PRAGMA user_version")
conn.execute("SELECT name FROM records")
''')
