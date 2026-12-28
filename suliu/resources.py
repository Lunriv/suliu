"""平台目录的两类运行资源。打包和运行使用同一份布局，不查找当前工作目录。"""

import hashlib
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = ROOT / "migrations"
WORKBENCH = ROOT / "workbench" / "dist"
SCHEMA_HEAD = "0041_delivery_destination.sql"


def _manifest() -> dict | None:
    path = ROOT / "release.json"
    return json.loads(path.read_bytes()) if path.is_file() else None


def _check_files(files: list[Path], manifest: dict | None):
    for path in files:
        content = path.read_bytes()
        if not content.strip():
            raise ValueError(f"交付文件为空：{path.name}")
        if manifest is not None:
            expected = manifest["sha256"].get(path.relative_to(ROOT).as_posix())
            if hashlib.sha256(content).hexdigest() != expected:
                raise ValueError(f"交付文件与清单不符：{path.name}")


def migration_files(directory: Path | None = None) -> list[Path]:
    root = MIGRATIONS if directory is None else directory
    scripts = sorted(p for p in root.iterdir() if p.suffix == ".sql" and p.is_file())
    if directory is None and (
        not scripts
        or scripts[-1].name != SCHEMA_HEAD
        or any(not p.name.startswith(f"{i:04d}_") for i, p in enumerate(scripts, 1))
    ):
        raise ValueError(f"平台迁移资源不完整，应连续至 {SCHEMA_HEAD}")
    _check_files(scripts, _manifest() if directory is None else None)
    return scripts


def workbench_files(manifest: dict | None = None) -> list[Path]:
    index = WORKBENCH / "index.html"
    assets = re.findall(r'(?:src|href)="\./(assets/[\w.-]+)"', index.read_text("utf-8"))
    if not any(name.endswith(".js") for name in assets):
        raise ValueError("请按工作台依赖锁重新构建使用相对路径的前端")
    files = [index, *(WORKBENCH / name for name in assets)]
    _check_files(files, manifest)
    return files


def workbench_directory() -> Path | None:
    manifest = _manifest()
    enabled = manifest["workbench"] if manifest is not None else WORKBENCH.exists()
    if not enabled:
        return None
    workbench_files(manifest)
    return WORKBENCH
