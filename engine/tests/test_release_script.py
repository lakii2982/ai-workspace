import datetime as dt
import importlib.util
import json
from pathlib import Path
import sys

import pytest

import install_workspace
from install_workspace import (
    RULES_FINGERPRINT, managed_rules_digest, rules_digest, sync_rules,
)

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("release_script", ROOT / "scripts" / "release.py")
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)

CHANGELOG = """# 变更记录

## [未发布]

### 变更

- 新功能。
"""

DEFAULT = "# AI Workspace\n\nnew managed rules\n"
CUSTOM = "# AI Workspace\n\nuser changed this\n"


def write_changelog(tmp_path, text=CHANGELOG):
    path = tmp_path / "CHANGELOG.md"
    path.write_text(text, encoding="utf-8")
    return path


def test_changelog_archives_unreleased_section(tmp_path):
    path = write_changelog(tmp_path)
    assert release.archive_changelog("0.3.0", changelog=path, today=dt.date(2026, 12, 2)) is True
    assert path.read_text(encoding="utf-8") == """# 变更记录

## [未发布]

## [0.3.0] - 2026-12-02

### 变更

- 新功能。
"""


def test_changelog_second_call_is_idempotent(tmp_path, capsys):
    path = write_changelog(tmp_path)
    release.archive_changelog("0.3.0", changelog=path, today=dt.date(2026, 12, 2))
    before = path.read_bytes()
    assert release.archive_changelog("0.3.0", changelog=path, today=dt.date(2026, 12, 3)) is False
    assert path.read_bytes() == before
    assert "already archived" in capsys.readouterr().out


def test_changelog_rejects_version_older_than_archive(tmp_path):
    path = write_changelog(tmp_path)
    release.archive_changelog("0.3.0", changelog=path, today=dt.date(2026, 12, 2))
    with pytest.raises(SystemExit) as error:
        release.archive_changelog("0.2.9", changelog=path)
    assert error.value.code != 0
    assert "not newer" in str(error.value)


def test_changelog_dry_run_leaves_file_untouched(tmp_path, capsys):
    path = write_changelog(tmp_path)
    before = path.read_bytes()
    assert release.archive_changelog(
        "0.3.0", changelog=path, today=dt.date(2026, 12, 2), dry_run=True,
    ) is True
    assert path.read_bytes() == before
    assert "## [0.3.0] - 2026-12-02" in capsys.readouterr().out


def test_changelog_cli_writes_the_module_changelog(tmp_path, monkeypatch):
    path = write_changelog(tmp_path)
    monkeypatch.setattr(release, "CHANGELOG", path)
    monkeypatch.setattr(sys, "argv", ["release.py", "--changelog", "0.3.0"])
    release.main()
    assert "## [0.3.0] - " in path.read_text(encoding="utf-8")


def make_state(tmp_path, record=None):
    state = tmp_path / ".workspace"
    state.mkdir()
    marker = state / "config.json"
    marker.write_text(
        json.dumps(record or {"schema_version": 1}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return state


def test_legacy_rules_hash_is_still_recognized(tmp_path, monkeypatch):
    path = tmp_path / "AGENTS.md"
    path.write_text(CUSTOM, encoding="utf-8")
    state = make_state(tmp_path)
    monkeypatch.setattr(install_workspace, "PREVIOUS_RULES", {rules_digest(CUSTOM.encode("utf-8"))})
    assert sync_rules(path, DEFAULT, state) is False
    assert path.read_text(encoding="utf-8") == DEFAULT
    assert managed_rules_digest(state) == rules_digest(DEFAULT.encode("utf-8"))


def test_recorded_fingerprint_identifies_managed_rules(tmp_path, monkeypatch):
    path = tmp_path / "AGENTS.md"
    path.write_text(CUSTOM, encoding="utf-8")
    state = make_state(tmp_path, {
        "schema_version": 1,
        RULES_FINGERPRINT: rules_digest(CUSTOM.encode("utf-8")),
    })
    monkeypatch.setattr(install_workspace, "PREVIOUS_RULES", set())
    assert sync_rules(path, DEFAULT, state) is False
    assert path.read_text(encoding="utf-8") == DEFAULT
    assert managed_rules_digest(state) == rules_digest(DEFAULT.encode("utf-8"))


def test_customized_rules_are_not_overwritten(tmp_path, monkeypatch):
    path = tmp_path / "AGENTS.md"
    path.write_text(CUSTOM, encoding="utf-8")
    state = make_state(tmp_path, {
        "schema_version": 1,
        RULES_FINGERPRINT: rules_digest(b"older managed rules\n"),
    })
    monkeypatch.setattr(install_workspace, "PREVIOUS_RULES", set())
    assert sync_rules(path, DEFAULT, state) is True
    assert path.read_text(encoding="utf-8") == CUSTOM
    assert managed_rules_digest(state) == rules_digest(b"older managed rules\n")


def test_untouched_default_records_fingerprint(tmp_path):
    path = tmp_path / "AGENTS.md"
    path.write_text(DEFAULT, encoding="utf-8")
    state = make_state(tmp_path)
    assert sync_rules(path, DEFAULT, state) is False
    assert managed_rules_digest(state) == rules_digest(DEFAULT.encode("utf-8"))


def test_fingerprint_normalizes_crlf(tmp_path):
    path = tmp_path / "AGENTS.md"
    path.write_bytes(DEFAULT.replace("\n", "\r\n").encode("utf-8"))
    state = make_state(tmp_path)
    assert sync_rules(path, DEFAULT, state) is False
    assert managed_rules_digest(state) == rules_digest(DEFAULT.encode("utf-8"))


@pytest.mark.parametrize("subjects,expected", [
    (["fix: bug", "feat(db)!: break"], (2, 0, 0)),
    (["refactor!: break"], (2, 0, 0)),
    (["fix: bug", "feat: add"], (1, 3, 0)),
    (["perf(sql): speed up"], (1, 3, 0)),
    (["fix(cli): bug"], (1, 2, 4)),
    (["refactor: simplify"], (1, 2, 4)),
    (["chore: cleanup"], None),
    ([], None),
])
def test_next_version(subjects, expected):
    assert release.next_version((1, 2, 3), subjects) == expected


def test_next_ignores_unmerged_tag(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(release, "ROOT", tmp_path)
    git = release.git
    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    git("config", "commit.gpgSign", "false")
    git("config", "tag.gpgSign", "false")
    git("commit", "--allow-empty", "-m", "chore: initial")
    git("tag", "v1.2.3")
    git("switch", "-c", "other")
    git("commit", "--allow-empty", "-m", "feat!: unrelated")
    git("tag", "v99.0.0")
    git("switch", "main")
    git("commit", "--allow-empty", "-m", "fix: on main")
    monkeypatch.setattr(sys, "argv", ["release.py", "--next"])
    release.main()
    assert capsys.readouterr().out.strip() == "1.2.4"


def test_apply_targets_project_only(tmp_path, monkeypatch, capsys):
    path = tmp_path / "pyproject.toml"
    original = '[tool.example]\nversion = "9"\n[project]\nversion = "1.2.3"\n'
    path.write_text(original, encoding="utf-8")
    monkeypatch.setattr(release, "PYPROJECT", path)
    monkeypatch.setattr(sys, "argv", ["release.py", "--apply", "1.3.0", "--dry-run"])
    release.main()
    assert capsys.readouterr().out.strip() == "1.3.0"
    assert path.read_text(encoding="utf-8") == original
    monkeypatch.setattr(sys, "argv", ["release.py", "--apply", "1.3.0"])
    release.main()
    assert path.read_text(encoding="utf-8") == original.replace("1.2.3", "1.3.0")


@pytest.mark.parametrize("version,source", [
    ("1.2.03", '[project]\nversion = "1.2.0"'),
    ("1.2.3", '[project]\nname = "test"\n[tool.example]\nversion = "9"'),
])
def test_bad_apply_never_writes(tmp_path, monkeypatch, version, source):
    path = tmp_path / "pyproject.toml"
    path.write_text(source, encoding="utf-8")
    monkeypatch.setattr(release, "PYPROJECT", path)
    monkeypatch.setattr(sys, "argv", ["release.py", "--apply", version])
    with pytest.raises(SystemExit):
        release.main()
    assert path.read_text(encoding="utf-8") == source
