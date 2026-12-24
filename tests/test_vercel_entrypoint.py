"""Vercel ships no compiled Python, so the build compiles the app and the entrypoint loads that."""

from __future__ import annotations

import os
import py_compile
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from souschef.config import REPO_ROOT


@pytest.fixture
def bundle(tmp_path: Path) -> Path:
    """A function whose source says "source" and whose compiled copy says "compiled"."""
    shutil.copy(REPO_ROOT / "vercel_app.py", tmp_path)
    web = tmp_path / "src" / "souschef" / "web"
    web.mkdir(parents=True)
    for package in (web.parent, web):
        (package / "__init__.py").touch()
    (web / "app.py").write_text("app = 'source'\n")
    compiled_from = tmp_path / "compiled.py"
    compiled_from.write_text("app = 'compiled'\n")
    py_compile.compile(
        str(compiled_from), cfile=str(tmp_path / "bytecode/src/souschef/web/app.pyc"), doraise=True
    )
    return tmp_path


def _loaded_app(bundle: Path) -> str:
    return subprocess.run(
        [sys.executable, "-c", "import vercel_app; print(vercel_app.app)"],
        cwd=bundle,
        env=os.environ | {"PYTHONDONTWRITEBYTECODE": "1"},
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_the_app_loads_from_the_compiled_copy(bundle: Path) -> None:
    assert _loaded_app(bundle) == "compiled"


@pytest.mark.parametrize("compiled", [b"", b"another Python's bytecode", None])
def test_an_unusable_compiled_copy_falls_back_to_source(
    bundle: Path, compiled: bytes | None
) -> None:
    file = bundle / "bytecode/src/souschef/web/app.pyc"
    file.unlink() if compiled is None else file.write_bytes(compiled)
    assert _loaded_app(bundle) == "source"
