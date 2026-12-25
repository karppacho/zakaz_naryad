from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
from zipfile import ZipFile

import pytest

PACKER_PATH = Path(__file__).resolve().parents[1] / "tools/build_local_bot_test.py"
spec = importlib.util.spec_from_file_location("local_bot_packer", PACKER_PATH)
packer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(packer)

CMD_BYTES = b"@echo off\r\nsetlocal DisableDelayedExpansion\r\nexit /b 0\r\n"


@pytest.fixture
def source_tree(tmp_path, monkeypatch):
    root = tmp_path / "source"
    sources = {
        name: b"project configuration\n" for name in packer.PROJECT_FILES
    }
    sources.update({
        "src/zakaz/__init__.py": b'"""Package."""\n',
        "src/zakaz/nested/worker.py": b"ANSWER = 42\n",
        "src/zakaz/work_rules.csv": b"rules table\n",
        "migrations/env.py": b"# migration environment\n",
        "migrations/versions/0001_initial.py": b"# migration\n",
    })
    sources.update({
        f"tools/windows_1c/{name}": CMD_BYTES if name.endswith(".cmd") else b"kit source\n"
        for name in packer.KIT_FILES
    })
    for name, data in sources.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    monkeypatch.setattr(packer, "__file__", str(root / "tools/build_local_bot_test.py"))
    return root, sources


def test_archive_has_only_allowed_sources_and_integrity_manifest(source_tree, tmp_path):
    root, sources = source_tree
    sentinel = b"private runtime data must never reach the archive"
    excluded = (
        ".git/config", ".env", ".env.bot-local", ".private/chrome/Cookies",
        ".private/bot-test/zakaz.db", ".venv/python.exe", "data/photos/order.jpg",
        "reports/customer.json", "src/zakaz/customer.json", "src/zakaz/cache.pyd",
        "src/zakaz/__pycache__/cached.py", "migrations/__pycache__/cached.py",
        "src/zakaz/.private/secret.py", "migrations/.git/secret.py",
        "tools/windows_1c/.env.bot-local", "tools/windows_1c/.private/chrome/Cookies",
        "tools/windows_1c/reports/order.json", "tools/windows_1c/unlisted.py",
        "tools/windows_1c/proxy.pem", "tools/windows_1c/python.exe",
    )
    for name in excluded:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(sentinel)
    output = tmp_path / "nested" / "zakaz-bot-local-test-windows.zip"
    packer.build_archive(output)

    expected = {
        f"ZAKAZ-1C/{name}": sources[f"tools/windows_1c/{name}"]
        for name in packer.KIT_FILES
    }
    expected.update({
        f"ZAKAZ-1C/.bot-source/{name}": data
        for name, data in sources.items() if not name.startswith("tools/windows_1c/")
    })
    with ZipFile(output) as archive:
        assert set(archive.namelist()) == set(expected) | {"ZAKAZ-1C/BUILD_INFO.json"}
        for name, data in expected.items():
            assert archive.read(name) == data
        assert archive.read("ZAKAZ-1C/Start_Bot.cmd") == CMD_BYTES
        assert archive.read("ZAKAZ-1C/Start_1C.cmd") == CMD_BYTES
        manifest = json.loads(archive.read("ZAKAZ-1C/BUILD_INFO.json"))
        assert manifest == {
            "format": 1,
            "files": {name: hashlib.sha256(data).hexdigest() for name, data in expected.items()},
        }
        assert all(sentinel not in archive.read(name) for name in archive.namelist())


@pytest.mark.parametrize("name", [
    "uv.lock", "tools/windows_1c/Start_Bot.cmd", "src/zakaz/__init__.py",
])
def test_selected_symlink_is_rejected_without_replacing_archive(source_tree, tmp_path, name, create_symlink):
    root, _ = source_tree
    external = tmp_path / "external-secret"
    external.write_text("not source", encoding="utf-8")
    path = root / name
    path.unlink()
    create_symlink(path, external)
    output = tmp_path / "kit.zip"
    output.write_bytes(b"previous complete archive")
    with pytest.raises(ValueError, match="Symlink"):
        packer.build_archive(output)
    assert output.read_bytes() == b"previous complete archive"


def test_symlink_source_directory_is_rejected(source_tree, tmp_path, create_symlink):
    root, _ = source_tree
    linked = root / "src/zakaz/linked"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.py").write_text("private", encoding="utf-8")
    create_symlink(linked, outside, target_is_directory=True)
    with pytest.raises(ValueError, match="Symlink"):
        packer.build_archive(tmp_path / "kit.zip")


def test_missing_required_file_aborts_before_writing(source_tree, tmp_path):
    root, _ = source_tree
    (root / "tools/windows_1c/run_local_bot.py").unlink()
    output = tmp_path / "kit.zip"
    with pytest.raises(ValueError, match="Missing regular kit source"):
        packer.build_archive(output)
    assert not output.exists()


def test_browser_allowlist_stays_in_sync():
    browser_spec = importlib.util.spec_from_file_location(
        "browser_kit_packer", PACKER_PATH.with_name("build_windows_1c.py")
    )
    browser_packer = importlib.util.module_from_spec(browser_spec)
    browser_spec.loader.exec_module(browser_packer)
    assert packer.KIT_FILES[:len(browser_packer.KIT_FILES)] == browser_packer.KIT_FILES


def test_rules_table_ships_with_the_bot_source():
    # The bot reads src/zakaz/work_rules.csv at run time; a kit without it would not start.
    root = Path(__file__).resolve().parents[1]
    files = packer._source_files(root)
    assert files[".bot-source/src/zakaz/work_rules.csv"] == root / "src/zakaz/work_rules.csv"


def test_missing_rules_table_aborts_before_writing(source_tree, tmp_path):
    root, _ = source_tree
    (root / "src/zakaz/work_rules.csv").unlink()
    output = tmp_path / "kit.zip"
    with pytest.raises(ValueError, match="Missing regular kit source"):
        packer.build_archive(output)
    assert not output.exists()
