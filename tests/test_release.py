"""从交付物重新导入平台，不能借用源码树中的迁移或前端。"""

import hashlib
import json
import re
import subprocess
import sys
import tomllib
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest

import release
from suliu import __version__, resources
from suliu.migrate import upgrade


def test_source_for_github_is_reproducible_and_excludes_local_state(tmp_path):
    archive = tmp_path / "first.zip"
    tree = tmp_path / "源码 tree"
    release.source_archive(archive)
    with ZipFile(archive) as bundle:
        assert {
            "README.md",
            "README.en.md",
            "docs/architecture.md",
            "LICENSE",
            "CONTRIBUTING.md",
            "CHANGELOG.md",
            ".github/workflows/ci.yml",
            ".gitattributes",
            ".gitignore",
            "release.py",
            "uv.lock",
            "suliu/ingress.py",
            "suliu/mcp.py",
            "suliu/client.py",
            "tests/test_mcp.py",
            "tests/heldout_p2.json",
            "docs/ingress.md",
            "workbench/index.html",
            "workbench/vite.config.js",
            "workbench/package-lock.json",
            f"migrations/{resources.SCHEMA_HEAD}",
        } <= set(bundle.namelist())
        images = {"suliu.svg", "data-flow.svg", "data-flow-portrait.svg"}
        for name in ("README.md", "README.en.md"):
            readme = bundle.read(name).decode("utf-8")
            assert set(re.findall(r"docs/assets/([\w-]+\.svg)", readme)) == images
        diagrams = {}
        for image in images:
            svg = ElementTree.fromstring(bundle.read(f"docs/assets/{image}"))
            assert svg.tag == "{http://www.w3.org/2000/svg}svg"
            if image.startswith("data-flow"):
                diagrams[image] = {
                    step.attrib["id"]: "".join(step.itertext()).strip()
                    for step in svg.findall(".//*[@id='steps']/*")
                }
        steps = diagrams["data-flow.svg"]
        assert steps == diagrams["data-flow-portrait.svg"]
        assert {
            "content",
            "adopt",
            "manifest",
            "supply",
            "record",
            "feedback",
            "revise",
        } <= steps.keys()
        assert "release.json" not in bundle.namelist()
        assert not any(
            path.startswith(
                ("workbench/dist/", "workbench/node_modules/", ".venv/", "work/")
            )
            for path in bundle.namelist()
        )
        bundle.extractall(tree)
    version = tomllib.loads((tree / "pyproject.toml").read_text("utf-8"))["project"][
        "version"
    ]
    lock = tomllib.loads((tree / "uv.lock").read_text("utf-8"))
    assert (
        version
        == __version__
        == next(p["version"] for p in lock["package"] if p["name"] == "suliu")
    )
    for name in (
        ".env",
        ".env.local",
        "debug.log",
        "install.py",
        "tests/answers.json",
        "docs/assets/draft.svg",
        ".venv/host.py",
        "workbench/dist/index.html",
        "workbench/node_modules/a.js",
    ):
        file = tree / name
        file.parent.mkdir(exist_ok=True, parents=True)
        file.write_bytes(b"local only")
    second = tmp_path / "second.zip"
    subprocess.run(
        [sys.executable, "-B", "-S", "release.py", "--source", str(second)],
        check=True,
        cwd=tree,
    )
    assert archive.read_bytes() == second.read_bytes()
    with pytest.raises(FileExistsError):
        release.source_archive(archive)


def test_incomplete_source_migrations_fail_before_connect(tmp_path, monkeypatch):
    root = tmp_path / "migrations"
    monkeypatch.setattr(resources, "MIGRATIONS", root)
    with pytest.raises(FileNotFoundError):
        upgrade("unused")
    root.mkdir()
    with pytest.raises(ValueError, match="迁移资源不完整"):
        upgrade("unused")
    (root / resources.SCHEMA_HEAD).touch()
    with pytest.raises(ValueError, match="迁移资源不完整"):
        upgrade("unused")


def test_incomplete_workbench_is_not_packaged(tmp_path, monkeypatch):
    root = tmp_path / "dist"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text('<script src="./assets/app.js"></script>')
    (root / "assets/app.js").touch()
    monkeypatch.setattr(resources, "WORKBENCH", root)
    archive = tmp_path / "release.zip"
    with pytest.raises(ValueError, match="文件为空"):
        release.assemble(archive, workbench=True)
    assert not archive.exists()


@pytest.mark.parametrize("with_ui", [False, True])
def test_portable_archive(tmp_path, with_ui, monkeypatch):
    if with_ui and not resources.WORKBENCH.exists():
        pytest.skip("需先构建工作台")
    archive = tmp_path / "release.zip"
    target = tmp_path / "独立目录 with spaces"
    release.assemble(archive, workbench=with_ui)
    with ZipFile(archive) as bundle:
        manifest = json.loads(bundle.read("release.json"))
        assert manifest["workbench"] == with_ui
        assert manifest["sha256"] == {
            path: hashlib.sha256(bundle.read(path)).hexdigest()
            for path in bundle.namelist()
            if path != "release.json"
        }
        assert "uv.lock" in manifest["sha256"]
        assert "LICENSE" in manifest["sha256"]
        assert ("workbench/package-lock.json" in manifest["sha256"]) == with_ui
        notices = "workbench/THIRD_PARTY_NOTICES.txt"
        assert (notices in manifest["sha256"]) == with_ui
        if with_ui:
            built = {
                item.relative_to(resources.ROOT).as_posix()
                for item in (resources.WORKBENCH / "assets").glob("*.js")
            }
            assert built <= set(manifest["sha256"])
            text = bundle.read(notices).decode()
            packages = json.loads(bundle.read("workbench/package-lock.json"))[
                "packages"
            ]
            for path, meta in packages.items():
                name = path.removeprefix("node_modules/")
                if name and (name == "vite" or not meta.get("dev")):
                    assert f"{name}@{meta['version']}" in text
        assert not any(
            name.startswith(("tests/", "work/", ".venv/"))
            or "node_modules" in name
            or name.endswith((".log", ".env", ".xml"))
            for name in bundle.namelist()
        )
        bundle.extractall(target)
    probe = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from suliu import resources
from suliu.api import create_app
from suliu.config import Settings
from fastapi.testclient import TestClient

assert resources.ROOT == Path(sys.argv[1])
assert resources.migration_files()[-1].name == resources.SCHEMA_HEAD
app = create_app(Settings(database_url="unused", max_request_bytes=256,
    max_response_bytes=256, max_members=1, statement_timeout_ms=100))
api = TestClient(app)
assert api.get("/api/v1/capabilities").status_code == 401
assert api.get("/workbench/").status_code == int(sys.argv[2])
if sys.argv[2] == "200":
    for asset in resources.workbench_files()[1:]:
        assert api.get("/workbench/assets/" + asset.name).content == asset.read_bytes()
"""
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            probe,
            str(target),
            "200" if with_ui else "404",
        ],
        cwd=tmp_path,
        check=True,
    )
    monkeypatch.setattr(resources, "ROOT", target)
    monkeypatch.setattr(resources, "MIGRATIONS", target / "migrations")
    monkeypatch.setattr(resources, "WORKBENCH", target / "workbench/dist")
    (resources.MIGRATIONS / resources.SCHEMA_HEAD).write_text("SELECT 1")
    with pytest.raises(ValueError, match="与清单不符"):
        upgrade("unused")
    if with_ui:
        asset = resources.workbench_files()[1]
        asset.write_bytes(b"truncated")
        with pytest.raises(ValueError, match="与清单不符"):
            resources.workbench_directory()
        asset.unlink()
        with pytest.raises(FileNotFoundError):
            resources.workbench_directory()
