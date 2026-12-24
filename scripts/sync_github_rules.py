#!/usr/bin/env python3
"""Reconcile ai-workspace GitHub settings. Default: read-only drift check."""
import argparse
import json
import subprocess
from typing import NamedTuple

REPO = "repos/lakii2982/ai-workspace"
ENVIRONMENT = "/environments/production"
POLICIES = ENVIRONMENT + "/deployment-branch-policies"
BRANCH_POLICY = {"protected_branches": False, "custom_branch_policies": True}
MERGE = {
    "allow_squash_merge": True,
    "allow_merge_commit": False,
    "allow_rebase_merge": False,
    "delete_branch_on_merge": True,
}


def ruleset(branch):
    rules = [{"type": "deletion"}, {"type": "non_fast_forward"}]
    if branch == "main":
        rules.extend([
            {"type": "pull_request", "parameters": {
                "allowed_merge_methods": ["squash"],
                "required_approving_review_count": 0,
                "dismiss_stale_reviews_on_push": False,
                "require_code_owner_review": False,
                "require_last_push_approval": False,
                "required_review_thread_resolution": False,
            }},
            {"type": "required_status_checks", "parameters": {
                "strict_required_status_checks_policy": True,
                "do_not_enforce_on_create": False,
                "required_status_checks": [{"context": "ci-gate", "integration_id": 15368}],
            }},
        ])
    return {
        "name": f"{branch}-protection", "target": "branch", "enforcement": "active",
        "bypass_actors": [],
        "conditions": {"ref_name": {"include": [f"refs/heads/{branch}"], "exclude": []}},
        "rules": rules,
    }


class Change(NamedTuple):
    method: str
    path: str
    body: dict | None = None


def api(method, path, body=None):
    command = ["gh", "api", "--method", method, REPO + path]
    if body is not None:
        command.extend(["--input", "-"])
    result = subprocess.run(command, capture_output=True, encoding="utf-8",
                            input=json.dumps(body) if body is not None else None, timeout=60)
    if result.returncode:
        # These two endpoints document 404 for absent/disabled resources.
        if (method == "GET" and path in (ENVIRONMENT, "/vulnerability-alerts")
                and "(HTTP 404)" in result.stderr):
            return None
        raise RuntimeError(f"{method} {path}: {result.stderr.strip()}")
    return json.loads(result.stdout) if result.stdout.strip() else {}


def pages(request, path, key=None):
    page = 1
    separator = "&" if "?" in path else "?"
    while True:
        result = request("GET", f"{path}{separator}per_page=100&page={page}")
        items = result[key] if key else result
        yield from items
        if len(items) < 100:
            return
        page += 1


def rules_match(current, expected):
    # Ignore server-generated metadata and ordering, never extra rules or bypasses.
    if any(current[k] != v for k, v in expected.items() if k != "rules"):
        return False
    actual = {r["type"]: r.get("parameters", {}) for r in current["rules"]}
    if len(current["rules"]) != len(expected["rules"]):
        return False
    for rule in expected["rules"]:
        params = actual.get(rule["type"])
        if params is None or params.get("required_reviewers"):
            return False
        for key, value in rule.get("parameters", {}).items():
            if params.get(key, False if key == "do_not_enforce_on_create" else None) != value:
                return False
    return True


def rule_changes(request):
    existing = list(pages(request, "/rulesets?includes_parents=false"))
    for branch in ("main", "stable"):
        desired = ruleset(branch)
        matches = [r for r in existing if r["name"] == desired["name"]]
        if len(matches) > 1:
            raise RuntimeError(f"ambiguous ruleset: {desired['name']}")
        if not matches:
            yield Change("POST", "/rulesets", desired)
            continue
        path = f"/rulesets/{matches[0]['id']}"
        if not rules_match(request("GET", path), desired):
            yield Change("PUT", path, desired)


def environment_changes(request):
    env = request("GET", ENVIRONMENT) or {}
    policy = env.get("deployment_branch_policy")
    reviewers = any(r["type"] == "required_reviewers" for r in env.get("protection_rules", []))
    if policy != BRANCH_POLICY or reviewers:
        yield Change("PUT", ENVIRONMENT, {"deployment_branch_policy": BRANCH_POLICY, "reviewers": []})
    # The list endpoint returns 404 until custom policies are enabled.
    existing = list(pages(request, POLICIES, "branch_policies")) if policy == BRANCH_POLICY else []
    main = {"name": "main", "type": "branch"}
    found = False
    for entry in existing:
        if not found and all(entry[k] == v for k, v in main.items()):
            found = True
        else:
            yield Change("DELETE", f"{POLICIES}/{entry['id']}")
    if not found:
        yield Change("POST", POLICIES, main)


def plan(request):
    repo = request("GET", "")
    if not repo["permissions"]["admin"]:
        raise RuntimeError("Repository admin access required to audit all settings")
    changes = []
    patch = {k: v for k, v in MERGE.items() if repo[k] != v}
    if patch:
        changes.append(Change("PATCH", "", patch))
    changes.extend(rule_changes(request))
    changes.extend(environment_changes(request))
    if request("GET", "/vulnerability-alerts") is None:
        changes.append(Change("PUT", "/vulnerability-alerts"))
    if not request("GET", "/automated-security-fixes")["enabled"]:
        changes.append(Change("PUT", "/automated-security-fixes"))
    return changes


def main(argv=None, request=api):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = parser.add_mutually_exclusive_group()
    for name in ("check", "plan", "apply"):
        modes.add_argument("--" + name, dest="mode", action="store_const", const=name)
    mode = parser.parse_args(argv).mode or "check"
    changes = plan(request)
    print(f"{REPO} ({mode}): {len(changes)} pending change(s)")
    for method, path, body in changes:
        print(method, REPO + path, json.dumps(body, sort_keys=True) if body else "")
    if mode == "apply" and changes:
        for change in changes:
            request(*change)
        changes = plan(request)
        print(f"Rechecked: {len(changes)} pending change(s)")
        for change in changes:
            print("Still pending:", change)
    return int(bool(changes) and mode != "plan")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, KeyError, ValueError, subprocess.SubprocessError) as error:
        raise SystemExit(f"GitHub settings audit failed: {error}")
