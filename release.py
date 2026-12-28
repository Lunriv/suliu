"""交付平台源码、独立 MCP 入口、纯后端或带工作台的运行包。"""

import argparse
import hashlib
import json
import sys
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from suliu.resources import ROOT, WORKBENCH, migration_files, workbench_files


def _platform_files() -> list[Path]:
    files = [
        ROOT / "LICENSE",
        ROOT / "pyproject.toml",
        ROOT / "uv.lock",
        *migration_files(),
    ]
    files.extend((ROOT / "suliu").rglob("*.py"))
    return files


def _write(destination: Path, contents: dict[str, bytes]) -> None:
    with ZipFile(destination, "x") as archive:
        for name, data in sorted(contents.items()):
            archive.writestr(ZipInfo(name), data, compress_type=ZIP_DEFLATED)


def _contents(files: list[Path]) -> dict[str, bytes]:
    contents = {}
    for path in sorted(files):
        if path.resolve() != path:
            raise ValueError(f"交付文件不可重定向：{path.name}")
        contents[path.relative_to(ROOT).as_posix()] = path.read_bytes()
    return contents


def mcp_archive(destination: Path) -> None:
    modules = ("__init__.py", "client.py", "mcp_tools.py", "mcp.py")
    contents = _contents([ROOT / "suliu" / name for name in modules])
    contents["LICENSE"] = (ROOT / "LICENSE").read_bytes()
    contents["__main__.py"] = b"from suliu.mcp import main\nmain()\n"
    _write(destination, contents)


def source_archive(destination: Path) -> None:
    """源码走明确的收集范围，实例数据、依赖、日志和本地构建不入包。"""
    files = _platform_files()
    for name in (
        ".gitattributes",
        ".gitignore",
        "README.md",
        "README.en.md",
        "docs/assets/suliu.svg",
        "docs/assets/data-flow.svg",
        "docs/assets/data-flow-portrait.svg",
        "CONTRIBUTING.md",
        "CHANGELOG.md",
        ".github/workflows/ci.yml",
        "release.py",
        "migrations/.gitkeep",
        "tests/heldout.json",
        "tests/heldout_d.json",
        "tests/heldout_e.json",
        "tests/heldout_p2.json",
        "workbench/index.html",
        "workbench/package.json",
        "workbench/package-lock.json",
        "workbench/THIRD_PARTY_NOTICES.txt",
        "workbench/tsconfig.json",
        "workbench/vite.config.js",
    ):
        files.append(ROOT / name)
    for pattern in (
        "docs/*.md",
        "tests/*.py",
        "workbench/src/*.ts",
        "workbench/src/*.tsx",
        "workbench/src/*.css",
        "workbench/tests/*.cjs",
    ):
        files.extend(ROOT.glob(pattern))
    _write(destination, _contents(files))


def assemble(destination: Path, *, workbench: bool) -> None:
    files = _platform_files()
    if workbench:
        files.extend(workbench_files())
        files.extend(
            WORKBENCH.parent / name
            for name in ("package-lock.json", "THIRD_PARTY_NOTICES.txt")
        )
    contents = _contents(files)
    manifest = {
        "workbench": workbench,
        "sha256": {
            name: hashlib.sha256(data).hexdigest() for name, data in contents.items()
        },
    }
    contents["release.json"] = (json.dumps(manifest, indent=2) + "\n").encode()
    _write(destination, contents)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, help="新建的 ZIP 路径")
    variants = parser.add_mutually_exclusive_group()
    variants.add_argument(
        "--source", action="store_true", help="生成可直接用作仓库根目录的源码包"
    )
    variants.add_argument("--workbench", action="store_true", help="包含已构建的工作台")
    variants.add_argument("--mcp", action="store_true", help="生成独立的 MCP 入口 .pyz")
    args = parser.parse_args()
    if args.source:
        source_archive(args.destination)
    elif args.mcp:
        mcp_archive(args.destination)
    else:
        assemble(args.destination, workbench=args.workbench)
