#!/usr/bin/env python3
"""Verify build outputs, smoke each package in isolation and audit a release draft."""
import argparse
import asyncio
import configparser
from email.parser import BytesParser
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

SUMS = "SHA256SUMS.txt"
SCRIPTS = {"aiws": "aiws.cli:main", "aiws-mcp": "aiws.mcp_server:main"}


def require(ok, message):
    if not ok:
        raise SystemExit(message)


def verify_wheel(path, version):
    prefix = f"aiws-{version}.dist-info/"
    with zipfile.ZipFile(path) as wheel:
        bad = wheel.testzip()
        require(bad is None, f"wheel CRC failure: {bad}")
        metadata = BytesParser().parsebytes(wheel.read(prefix + "METADATA"))
        require(metadata["Name"] == "aiws" and metadata["Version"] == version,
                "wrong wheel METADATA name or version")
        entries = configparser.ConfigParser(interpolation=None)
        entries.optionxform = str
        entries.read_string(wheel.read(prefix + "entry_points.txt").decode())
        for name, target in SCRIPTS.items():
            require(entries.get("console_scripts", name, fallback=None) == target,
                    f"missing or invalid entry point: {name}")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_dist(directory, version, *, build=False):
    wheel = f"aiws-{version}-py3-none-any.whl"
    sdist = f"aiws-{version}.tar.gz"
    expected = {wheel, sdist} if build else {wheel, sdist, SUMS}
    # uv puts a .gitignore in its output directory. Never ship it.
    files = {p.name for p in directory.iterdir() if p.name != ".gitignore"}
    require(files == expected, f"expected {sorted(expected)}, found {sorted(files)}")
    for name in files:
        path = directory / name
        require(path.is_file() and not path.is_symlink(), f"invalid file: {name}")
    verify_wheel(directory / wheel, version)
    hashes = {name: digest(directory / name) for name in (wheel, sdist)}
    manifest = "".join(f"{sha}  {name}\n" for name, sha in hashes.items()).encode()
    if build:
        (directory / SUMS).write_bytes(manifest)
    require((directory / SUMS).read_bytes() == manifest, f"{SUMS} mismatch")
    return hashes


def verify_draft(draft, version, sha, hashes):
    require(draft["draft"] is True and draft["tag_name"] == f"v{version}"
            and draft["target_commitish"] == sha, "wrong draft, tag or target")
    assets = draft["assets"]
    require(sorted(a["name"] for a in assets) == sorted(hashes), "wrong draft assets")
    for asset in assets:
        name = asset["name"]
        require(asset["state"] == "uploaded" and asset["digest"] == "sha256:" + hashes[name],
                f"incomplete asset or digest mismatch: {name}")


async def probe(version):
    # This function runs under the installed package's interpreter with -I.
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    require(importlib.metadata.version("aiws") == version, "installed version mismatch")
    workspace = Path.cwd() / "Workspace"
    scripts = Path(sys.executable).parent
    for action in ("init", "doctor"):
        result = json.loads(subprocess.check_output(
            [scripts / "aiws", "--workspace", workspace, action], timeout=60))
        require(result["ok"] is True, result)
        if action == "doctor":
            require(result["result"]["healthy"] is True, result)
    params = StdioServerParameters(command=str(scripts / "aiws-mcp"), args=["--transport", "stdio"],
                                   env={"AIWS_WORKSPACE": str(workspace)})
    async with stdio_client(params) as streams:
        async with ClientSession(*streams) as session:
            await session.initialize()
            reply = await session.call_tool("workspace_context", {})
            require(not reply.isError, reply)
            payload = reply.structuredContent or json.loads(reply.content[0].text)
            require(payload["ok"] is True and workspace.samefile(payload["result"]["workspace"]), payload)


def smoke(package, version):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("AIWS_", "PYTHON")) and k not in {"VIRTUAL_ENV", "GH_TOKEN", "GITHUB_TOKEN"}}
    with tempfile.TemporaryDirectory(prefix="aiws-dist-") as tmp:
        root = Path(tmp).resolve()
        require(not root.is_relative_to(Path(__file__).resolve().parents[1]), "temp dir inside checkout")
        python = root / "venv/bin/python"
        for command in (["uv", "venv", "--python", "3.12", python.parents[1]],
                        ["uv", "pip", "install", "--python", python, package.resolve()],
                        [python, "-I", Path(__file__).resolve(), "probe", version]):
            subprocess.run(command, cwd=root, env=env, check=True, timeout=240)
        print(f"{package.name}: version, init, doctor and MCP stdio OK", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["build", "check", "draft", "probe"])
    parser.add_argument("version")
    parser.add_argument("--dist", type=Path, default=Path("dist"))
    parser.add_argument("--sha")
    args = parser.parse_args()
    if args.mode == "probe":
        asyncio.run(probe(args.version))
        return
    hashes = verify_dist(args.dist, args.version, build=args.mode == "build")
    if args.mode == "build":
        for name in hashes:
            smoke(args.dist / name, args.version)
    elif args.mode == "draft":
        require(args.sha, "--sha required")
        hashes[SUMS] = digest(args.dist / SUMS)
        verify_draft(json.load(sys.stdin), args.version, args.sha, hashes)


if __name__ == "__main__":
    main()
