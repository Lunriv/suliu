"""按 T00 检查八个专业模块的直接依赖，应用用例负责跨模块组装。"""

import ast
from importlib.util import resolve_name
from pathlib import Path


def test_module_dependencies():
    allowed = {
        "model": set(),
        "ingestion": {"model", "storage"},
        "storage": {"model"},
        "computation": {"model", "storage"},
        "analysis": {"model", "computation"},
        "governance": {"model"},
        "service": {"model", "storage", "computation"},
        "runtime": set(),
    }
    root = Path(__file__).parents[1] / "suliu"
    for path in root.rglob("*.py"):
        parts = path.relative_to(root).with_suffix("").parts
        owner = "storage" if parts[0] == "objects" else parts[0]
        if owner not in allowed:
            continue
        package = ".".join(("suliu", *parts[:-1]))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf8"))):
            if isinstance(node, ast.ImportFrom):
                name = resolve_name("." * node.level + (node.module or ""), package)
                imports = [name + "." + alias.name for alias in node.names]
            elif isinstance(node, ast.Import):
                imports = [alias.name for alias in node.names]
            else:
                continue
            for name in imports:
                error = f"{path.name}:{node.lineno} -> {name}"
                assert name.split(".")[0] not in {"fastapi", "starlette"}, error
                if name.startswith("suliu."):
                    assert name.split(".")[1] in allowed[owner] | {
                        owner,
                        "context",
                        "database",
                        "config",
                    }, error
                    if owner == "service":
                        assert not name.startswith("suliu.computation.postgres"), error
