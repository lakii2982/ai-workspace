#!/usr/bin/env python3
"""Prepare a version PR or check the exact commit selected for release."""
import argparse
import datetime as dt
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = ROOT / "engine/pyproject.toml"
CHANGELOG = ROOT / "engine/CHANGELOG.md"
TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
BREAKING = re.compile(r"^[a-z]+(\([^)]*\))?!:")
UNRELEASED = "## [未发布]"
RELEASED = re.compile(r"^## \[(\d+)\.(\d+)\.(\d+)\] - ", re.M)


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, encoding="utf-8").strip()


def latest():
    tags = [tag for tag in git("tag", "--merged", "HEAD", "--list", "v*").splitlines() if TAG.match(tag)]
    if not tags:
        return None, (0, 0, 0)
    tag = max(tags, key=lambda item: tuple(int(part) for part in TAG.match(item).groups()))
    return tag, tuple(int(part) for part in TAG.match(tag).groups())


def subjects(tag):
    range_spec = f"{tag}..HEAD" if tag else "HEAD"
    return git("log", "--format=%s", range_spec).splitlines()


def next_version(version, messages):
    if any(BREAKING.match(message) for message in messages):
        return (version[0] + 1, 0, 0)
    kinds = {message.split(":", 1)[0].split("(")[0] for message in messages if ":" in message}
    if kinds & {"feat", "perf"}:
        return (version[0], version[1] + 1, 0)
    if kinds & {"fix", "refactor"}:
        return (version[0], version[1], version[2] + 1)
    return None


def parse_version(value):
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", value)
    if not match or not value.isascii() or any(str(int(n)) != n for n in match.groups()):
        raise SystemExit(f"Invalid version: {value}")
    return tuple(int(part) for part in match.groups())


def write(version):
    text = PYPROJECT.read_text(encoding="utf-8")
    target = ".".join(map(str, version))
    expected = tomllib.loads(text)
    if "version" not in expected.get("project", {}):
        raise SystemExit("engine/pyproject.toml has no project version")
    expected["project"]["version"] = target
    lines = text.splitlines(keepends=True)
    in_project = False
    for index, line in enumerate(lines):
        if line.lstrip().startswith("["):
            in_project = line.strip() == "[project]"
        elif in_project and re.fullmatch(r'version = "[^"]*"', line.rstrip()):
            lines[index] = line.replace(line.rstrip(), f'version = "{target}"')
            break
    else:
        raise SystemExit("Missing version line in [project]")
    updated = "".join(lines)
    if tomllib.loads(updated) != expected:
        raise SystemExit("Cannot safely update [project].version")
    PYPROJECT.write_text(updated, encoding="utf-8")


def archive_changelog(version, changelog=None, today=None, dry_run=False):
    """Move the unreleased section under a dated version heading.

    Returns True when a section was archived, False when the version was
    already archived. Re-running with the same version is therefore a no-op.
    """
    target = parse_version(version)
    path = Path(changelog or CHANGELOG)
    text = path.read_text(encoding="utf-8")
    archived = [tuple(int(part) for part in match.groups()) for match in RELEASED.finditer(text)]
    if target in archived:
        print(f"CHANGELOG already archived {version}; nothing to do")
        return False
    if archived and target <= max(archived):
        current = ".".join(map(str, max(archived)))
        raise SystemExit(f"Version {version} is not newer than archived {current}")
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.strip() == UNRELEASED:
            break
    else:
        raise SystemExit(f"CHANGELOG has no '{UNRELEASED}' section")
    date = (today or dt.date.today()).isoformat()
    heading = f"{UNRELEASED}\n\n## [{version}] - {date}\n"
    updated = "".join(lines[:index] + [heading] + lines[index + 1:])
    if dry_run:
        print(updated, end="")
        return True
    path.write_text(updated, encoding="utf-8")
    print(f"Archived CHANGELOG section as {version} ({date})")
    return True


def check_gate(sha, response):
    runs = response["check_runs"]
    if response["total_count"] != 1 or len(runs) != 1:
        raise SystemExit(f"{sha}: missing or ambiguous ci-gate")
    run = runs[0]
    if (run["head_sha"] != sha or run["name"] != "ci-gate" or run["app"]["id"] != 15368
            or run["status"] != "completed" or run["conclusion"] != "success"):
        raise SystemExit(f"{sha}: GitHub Actions ci-gate must be completed/success: "
                         f"{run['status']}/{run['conclusion']}")


def check_refs(sha, version):
    parse_version(version)
    tag = f"refs/tags/v{version}"
    refs = git("ls-remote", "--refs", "origin", tag, "refs/heads/stable")
    for line in refs.splitlines():
        oid, ref = line.split()
        if ref == tag:
            raise SystemExit(f"v{version} already exists. Merge a new release/vX.Y.Z version PR first.")
        if ref == "refs/heads/stable" and git("merge-base", oid, sha) != oid:
            raise SystemExit(f"stable cannot fast-forward to {sha}")


def verify_release_ready(ref, target):
    if ref != "refs/heads/main":
        raise SystemExit("Dispatch release from main only")
    head = git("rev-parse", "HEAD")
    sha = target or head
    if not re.fullmatch("[0-9a-f]{40}", sha) or git("merge-base", head, sha) != sha:
        raise SystemExit("target_sha must be a full commit SHA on main")
    endpoint = f"repos/{{owner}}/{{repo}}/commits/{sha}/check-runs?check_name=ci-gate&filter=latest"
    check_gate(sha, json.loads(subprocess.check_output(["gh", "api", endpoint])))
    version = tomllib.loads(git("show", f"{sha}:engine/pyproject.toml"))["project"]["version"]
    parse_version(version)
    changelog = git("show", f"{sha}:engine/CHANGELOG.md")
    if version not in {".".join(m.groups()) for m in RELEASED.finditer(changelog)}:
        raise SystemExit(f"Missing CHANGELOG.md entry for {version}. Merge release/v{version} PR first.")
    check_refs(sha, version)
    return sha, version


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--next", action="store_true", help="print the next version, or nothing")
    parser.add_argument("--apply", metavar="X.Y.Z", help="write the version into pyproject.toml")
    parser.add_argument("--changelog", metavar="X.Y.Z", help="archive the CHANGELOG [未发布] section as X.Y.Z")
    parser.add_argument("--dry-run", action="store_true", help="print changes without writing files")
    parser.add_argument("--verify-ready", action="store_true", help="check dispatch and emit job outputs")
    parser.add_argument("--check-refs", nargs=2, metavar=("SHA", "VERSION"))
    args = parser.parse_args()

    if args.verify_ready:
        sha, version = verify_release_ready(os.environ["GITHUB_REF"], os.environ.get("TARGET_SHA"))
        print(f"sha={sha}")
        print(f"version={version}")
        return
    if args.check_refs:
        check_refs(*args.check_refs)
        return
    if args.next:
        tag, version = latest()
        target = next_version(version, subjects(tag))
        if target:
            print(".".join(map(str, target)))
        return
    if args.changelog:
        archive_changelog(args.changelog, dry_run=args.dry_run)
        return
    if args.apply:
        target = parse_version(args.apply)
        if args.dry_run:
            print(".".join(map(str, target)))
            return
        write(target)
        return
    parser.error("pass --next, --changelog X.Y.Z or --apply X.Y.Z")


if __name__ == "__main__":
    main()
