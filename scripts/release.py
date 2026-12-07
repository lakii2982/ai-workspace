#!/usr/bin/env python3
"""Derive the next release version from tags and Conventional Commits."""
import argparse
import datetime as dt
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = ROOT / "engine/pyproject.toml"
CHANGELOG = ROOT / "engine/CHANGELOG.md"
TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
BREAKING = re.compile(r"^[a-z]+(\([^)]*\))?!:")
UNRELEASED = "## [未发布]"
RELEASED = re.compile(r"^## \[(\d+)\.(\d+)\.(\d+)\] - ", re.M)


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def latest():
    tags = [tag for tag in git("tag", "--list", "v*").splitlines() if TAG.match(tag)]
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
    if not match:
        raise SystemExit(f"Invalid version: {value}")
    return tuple(int(part) for part in match.groups())


def write(version):
    text = PYPROJECT.read_text()
    updated, count = re.subn(
        r'^version = ".*"$', f'version = "{".".join(map(str, version))}"',
        text, count=1, flags=re.M,
    )
    if count != 1:
        raise SystemExit("engine/pyproject.toml has no version line")
    PYPROJECT.write_text(updated)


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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--next", action="store_true", help="print the next version, or nothing")
    parser.add_argument("--apply", metavar="X.Y.Z", help="write the version into pyproject.toml")
    parser.add_argument("--changelog", metavar="X.Y.Z", help="archive the CHANGELOG [未发布] section as X.Y.Z")
    parser.add_argument("--dry-run", action="store_true", help="print changes without writing files")
    args = parser.parse_args()

    tag, version = latest()
    if args.next:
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
