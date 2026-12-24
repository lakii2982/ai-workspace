"""Offline only. Exercise the reconciliation loop with a stateful fake GitHub API."""
import json
import subprocess

import pytest

from scripts import sync_github_rules as sync


class GitHub:
    def __init__(self):
        self.repo = {**sync.MERGE, "permissions": {"admin": True}, "allow_merge_commit": True}
        self.rules = {}
        self.environment = None
        self.policies = []
        self.alerts = None
        self.fixes = {"enabled": False}
        self.writes = []

    def __call__(self, method, path, body=None):
        path = path.split("?")[0]
        if method == "GET":
            return {
                "": self.repo, "/rulesets": list(self.rules.values()),
                **{f"/rulesets/{k}": v for k, v in self.rules.items()},
                sync.ENVIRONMENT: self.environment,
                sync.POLICIES: {"branch_policies": self.policies},
                "/vulnerability-alerts": self.alerts,
                "/automated-security-fixes": self.fixes,
            }[path]
        self.writes.append((method, path))
        if method == "PATCH" and path == "":
            self.repo.update(body)
        elif method == "POST" and path == "/rulesets":
            key = len(self.rules) + 1
            self.rules[key] = dict(body, id=key, source="example")
        elif method == "PUT" and path.startswith("/rulesets/"):
            key = int(path.rsplit("/", 1)[1])
            self.rules[key] = dict(body, id=key)
        elif method == "PUT" and path == sync.ENVIRONMENT:
            assert body["reviewers"] == []
            self.environment = dict(body, protection_rules=[])
        elif method == "POST" and path == sync.POLICIES:
            self.policies.append(dict(body, id=1))
        elif method == "DELETE" and path.startswith(sync.POLICIES + "/"):
            self.policies = [p for p in self.policies if path != f"{sync.POLICIES}/{p['id']}"]
        elif method == "PUT" and path == "/vulnerability-alerts":
            self.alerts = {}
        elif method == "PUT" and path == "/automated-security-fixes":
            assert self.alerts is not None
            self.fixes["enabled"] = True
        else:
            pytest.fail(f"unexpected write: {method} {path}")


def test_read_only_modes(capsys):
    fake = GitHub()
    assert sync.main([], fake) == sync.main(["--check"], fake) == 1
    assert sync.main(["--plan"], fake) == 0
    report = capsys.readouterr().out
    for name in ("ci-gate", "main-protection", "stable-protection", "production", "vulnerability-alerts",
                 "automated-security-fixes", "allow_merge_commit"):
        assert name in report
    for args in (["--app"], ["--apply", "--check"]):
        with pytest.raises(SystemExit):
            sync.main(args, fake)
    assert not fake.writes


@pytest.fixture
def synced():
    fake = GitHub()
    assert sync.main(["--apply"], fake) == 0
    assert len(fake.writes) == 7
    fake.writes.clear()
    return fake


def test_converged_and_idempotent(synced):
    main, stable = synced.rules.values()
    for branch, rule in (("main", main), ("stable", stable)):
        assert rule["enforcement"] == "active" and rule["bypass_actors"] == []
        assert rule["conditions"]["ref_name"] == {"include": [f"refs/heads/{branch}"], "exclude": []}
    assert {r["type"] for r in stable["rules"]} == {"deletion", "non_fast_forward"}
    params = {r["type"]: r.get("parameters") for r in main["rules"]}
    assert {"deletion", "non_fast_forward"} <= set(params)
    assert params["pull_request"]["required_approving_review_count"] == 0
    assert params["pull_request"]["allowed_merge_methods"] == ["squash"]
    checks = params["required_status_checks"]
    assert checks["strict_required_status_checks_policy"]
    assert checks["required_status_checks"] == [{"context": "ci-gate", "integration_id": 15368}]
    assert synced.policies == [{"id": 1, "name": "main", "type": "branch"}]
    main["rules"].reverse()
    assert sync.main([], synced) == sync.main(["--apply"], synced) == 0
    assert not synced.writes


def test_repair_existing_settings(synced):
    synced.rules[1]["bypass_actors"].append({"actor_type": "RepositoryRole"})
    synced.rules[2]["rules"].append({"type": "pull_request"})
    synced.environment["protection_rules"] = [{"type": "required_reviewers"}]
    synced.policies.extend([dict(id=2, type="tag", name="main"), dict(id=3, type="branch", name="*")])
    assert sync.main(["--apply"], synced) == 0
    assert synced.writes == [
        ("PUT", "/rulesets/1"), ("PUT", "/rulesets/2"), ("PUT", sync.ENVIRONMENT),
        ("DELETE", sync.POLICIES + "/2"), ("DELETE", sync.POLICIES + "/3"),
    ]


def test_failed_recheck_and_api_failure(synced):
    synced.repo["allow_merge_commit"] = True

    def ignores_patch(method, path, body=None):
        if method == "GET":
            return synced(method, path)

    assert sync.main(["--apply"], ignores_patch) == 1
    synced.repo["permissions"]["admin"] = False
    with pytest.raises(RuntimeError, match="admin"):
        sync.main(["--apply"], synced)
    assert not synced.writes


def test_pages_and_ambiguous_name(synced):
    def request(method, path):
        assert method == "GET"
        return list(range(100)) if path.endswith("page=1") else [100]

    assert list(sync.pages(request, "/items")) == list(range(101))
    synced.rules[3] = synced.rules[1]
    with pytest.raises(RuntimeError, match="ambiguous"):
        sync.main(["--apply"], synced)
    assert not synced.writes


def test_gh_transport(monkeypatch):
    def run(cmd, **kwargs):
        assert cmd[:3] == ["gh", "api", "--method"]
        if cmd[3] == "PATCH":
            assert cmd[-2:] == ["--input", "-"] and json.loads(kwargs["input"]) == sync.MERGE
            return subprocess.CompletedProcess(cmd, 0, stdout="{}")
        if cmd[3] == "PUT":
            return subprocess.CompletedProcess(cmd, 0, stdout="")
        code = 403 if cmd[4].endswith("production") else 404
        return subprocess.CompletedProcess(cmd, 1, stderr=f"gh: failed (HTTP {code})")

    monkeypatch.setattr(sync.subprocess, "run", run)
    assert sync.api("PATCH", "", sync.MERGE) == {}
    assert sync.api("PUT", "/vulnerability-alerts") == {}
    assert sync.api("GET", "/vulnerability-alerts") is None
    for path in (sync.ENVIRONMENT, "/rulesets"):
        with pytest.raises(RuntimeError, match="HTTP"):
            sync.api("GET", path)
