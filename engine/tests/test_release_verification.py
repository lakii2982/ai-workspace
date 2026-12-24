import json
from pathlib import Path
import zipfile

import pytest

from scripts import check_pr, release, verify_dist as dist

SHA = "a" * 40
HEAD = "b" * 40
VERSION = "1.2.3"
WHEEL = "aiws-1.2.3-py3-none-any.whl"
SDIST = "aiws-1.2.3.tar.gz"


def gate(**changes):
    run = dict(name="ci-gate", head_sha=SHA, status="completed", conclusion="success", app={"id": 15368})
    return {"total_count": 1, "check_runs": [run | changes]}


@pytest.mark.parametrize("response", [
    {"total_count": 0, "check_runs": []}, dict(gate(), total_count=2),
    gate(status="queued"), gate(status="in_progress"), gate(conclusion="failure"),
    gate(conclusion="cancelled"), gate(conclusion="skipped"), gate(conclusion=None),
    gate(head_sha=HEAD), gate(name="CI / ci-gate"), gate(app={"id": 123}),
])
def test_gate_fails_closed(response):
    with pytest.raises(SystemExit, match="ci-gate"):
        release.check_gate(SHA, response)


@pytest.mark.parametrize("target", ["", SHA])
def test_ready_uses_exact_commit(monkeypatch, target):
    sha = target or HEAD
    calls = {
        ("rev-parse", "HEAD"): HEAD,
        ("merge-base", HEAD, sha): sha,
        ("show", f"{sha}:engine/pyproject.toml"): '[project]\nversion = "1.2.3"',
        ("show", f"{sha}:engine/CHANGELOG.md"): "## [1.2.3] - 2026-01-01",
        ("ls-remote", "--refs", "origin", "refs/tags/v1.2.3", "refs/heads/stable"): "",
    }
    monkeypatch.setattr(release, "git", lambda *args: calls[args])

    def api(cmd):
        assert cmd[:2] == ["gh", "api"] and f"/commits/{sha}/check-runs?check_name=ci-gate" in cmd[2]
        return json.dumps(gate(head_sha=sha))

    monkeypatch.setattr(release.subprocess, "check_output", api)
    assert release.verify_release_ready("refs/heads/main", target) == (sha, VERSION)
    calls[("show", f"{sha}:engine/CHANGELOG.md")] = "## [1.2.30] - 2026-01-01"
    with pytest.raises(SystemExit, match="CHANGELOG"):
        release.verify_release_ready("refs/heads/main", target)


@pytest.mark.parametrize("ref,target", [
    ("refs/tags/main", ""), ("refs/heads/feature", SHA), ("refs/heads/main", "main"),
    ("refs/heads/main", "123abcd"), ("refs/heads/main", SHA),
])
def test_wrong_ref_or_ancestry(monkeypatch, ref, target):
    monkeypatch.setattr(release, "git", lambda *args: HEAD)
    with pytest.raises(SystemExit, match="main"):
        release.verify_release_ready(ref, target)


def test_existing_tag_or_non_fast_forward(monkeypatch):
    monkeypatch.setattr(release, "git", lambda *args: f"{HEAD}\trefs/tags/v1.2.3")
    with pytest.raises(SystemExit, match="already exists"):
        release.check_refs(SHA, VERSION)
    monkeypatch.setattr(release, "git", lambda op, *args: (
        f"{HEAD}\trefs/heads/stable" if op == "ls-remote" else SHA))
    with pytest.raises(SystemExit, match="fast-forward"):
        release.check_refs(SHA, VERSION)


@pytest.mark.parametrize("value", ["v1.2.3", "01.2.3", "1.2", "1.2.3-rc0", "1.2.3\n"])
def test_bad_version(value):
    with pytest.raises(SystemExit, match="Invalid version"):
        release.parse_version(value)


def test_version_pr_only(monkeypatch):
    def git(op, *args):
        if op == "merge-base":
            return HEAD
        return "[project]\n  'version'=" + ('"1.2.3"' if args[0].startswith("HEAD:") else '"1.2.2"')

    monkeypatch.setattr(check_pr, "git", git)
    assert check_pr.BRANCH.fullmatch("release/v1.2.3")
    assert check_pr.check_version("release/v1.2.3", "origin/main") is None
    for branch in ("feat/release-v1.2.3", "release/v1.2.4", "release/foo"):
        assert check_pr.check_version(branch, "origin/main")


def make_dist(tmp_path, version=VERSION, mcp="aiws.mcp_server:main"):
    with zipfile.ZipFile(tmp_path / WHEEL, "w") as wheel:
        wheel.writestr("aiws-1.2.3.dist-info/METADATA", f"Name: aiws\nVersion: {version}\n")
        wheel.writestr("aiws-1.2.3.dist-info/entry_points.txt",
                       f"[console_scripts]\naiws = aiws.cli:main\naiws-mcp = {mcp}\n")
    (tmp_path / SDIST).write_bytes(b"test archive")


def test_manifest_and_transfer(tmp_path):
    make_dist(tmp_path)
    hashes = dist.verify_dist(tmp_path, VERSION, build=True)
    assert dist.verify_dist(tmp_path, VERSION) == hashes
    assert set(hashes) == {WHEEL, SDIST}
    (tmp_path / SDIST).write_bytes(b"changed")
    with pytest.raises(SystemExit, match="mismatch"):
        dist.verify_dist(tmp_path, VERSION)


@pytest.mark.parametrize("error", ["extra", "missing", "metadata", "entry", "crc"])
def test_invalid_dist(tmp_path, error):
    make_dist(tmp_path, "2.0.0" if error == "metadata" else VERSION,
              "aiws.other:main" if error == "entry" else "aiws.mcp_server:main")
    if error == "extra":
        (tmp_path / "stale.whl").touch()
    elif error == "missing":
        (tmp_path / SDIST).unlink()
    elif error == "crc":
        path = tmp_path / WHEEL
        path.write_bytes(path.read_bytes().replace(b"Name: aiws", b"Name: axws"))
    with pytest.raises(SystemExit, match="expected|METADATA|entry point|CRC"):
        dist.verify_dist(tmp_path, VERSION, build=True)


@pytest.mark.parametrize("error", ["extra", "missing", "duplicate", "target", "digest", "state", "public"])
def test_draft_requires_exact_assets_and_target(error):
    hashes = {WHEEL: "a" * 64, SDIST: "b" * 64, dist.SUMS: "c" * 64}
    assets = [dict(name=k, digest=f"sha256:{v}", state="uploaded") for k, v in hashes.items()]
    draft = dict(draft=True, target_commitish=SHA, tag_name="v1.2.3", assets=assets)
    dist.verify_draft(draft, VERSION, SHA, hashes)
    if error == "extra":
        assets.append(dict(name="stale"))
    elif error == "missing":
        assets.pop()
    elif error == "duplicate":
        assets[0] = assets[1]
    elif error == "target":
        draft["target_commitish"] = HEAD
    elif error == "public":
        draft["draft"] = False
    elif error == "digest":
        assets[-1]["digest"] = "sha256:bad"
    else:
        assets[0]["state"] = "new"
    with pytest.raises(SystemExit):
        dist.verify_draft(draft, VERSION, SHA, hashes)


def test_workflow_publish_order_and_push_boundary():
    workflow = (Path(__file__).resolve().parents[2] / ".github/workflows/release.yml").read_text()
    assert "schedule:" not in workflow and "workflow_dispatch:" in workflow
    assert "needs: [build-and-verify]" in workflow and "if: ${{ !inputs.dry_run }}" in workflow
    steps = ["--verify-ready", "uv build", "verify_dist.py build", "upload-artifact@",
             "download-artifact@", "verify_dist.py check", "gh release create", "--draft --target",
             "verify_dist.py draft", "gh release edit", "--draft=false", "git push"]
    positions = [workflow.index(step) for step in steps]
    assert positions == sorted(positions)
    assert workflow.count("git push") == 1
    assert 'git push origin "${TARGET_SHA}:refs/heads/stable"' in workflow
