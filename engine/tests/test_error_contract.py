"""Public Service errors and direct CLI/MCP error envelopes must be documented."""
import ast
from pathlib import Path
import re

ENGINE = Path(__file__).resolve().parents[1]


def public_codes(path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and (
            isinstance(node.func, ast.Name) and node.func.id == "Error"
            or isinstance(node.func, ast.Attribute) and node.func.attr == "Error"
        ):
            code = node.args[0] if node.args else next(k.value for k in node.keywords if k.arg == "code")
            assert isinstance(code, ast.Constant), f"Unresolved error code at {path}:{node.lineno}"
            yield code.value
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value == "code":
                    if isinstance(value, ast.Attribute) and value.attr == "code":
                        continue  # Forwarded from the caught Service error.
                    assert isinstance(value, ast.Constant), f"Unresolved code at {path}:{node.lineno}"
                    yield value.value


def test_public_errors_in_interface_spec():
    spec = (ENGINE / "INTERFACE_SPEC.md").read_text(encoding="utf-8")
    section = spec.split("## 3. 错误码\n", 1)[1].split("\n## ", 1)[0]
    documented = set(re.findall(r"`([A-Z][A-Z0-9_]*)`", section))
    emitted = {code for path in (ENGINE / "aiws").rglob("*.py") for code in public_codes(path)}
    assert emitted == documented
