"""Vercel's entrypoint: it looks for a module at the repo root, and the package is in src/.

Vercel drops every ``__pycache__`` from the bundle, so a cold start would compile everything it
imports. ``scripts/precompile_for_vercel.py`` leaves that work done in ``bytecode/`` during the
build. Python's own ``sys.pycache_prefix`` could read it, but would also stop the standard
library from using its compiled files.
"""

from __future__ import annotations

import marshal
import sys
from importlib.machinery import (
    EXTENSION_SUFFIXES,
    SOURCE_SUFFIXES,
    ExtensionFileLoader,
    FileFinder,
    SourceFileLoader,
)
from importlib.util import MAGIC_NUMBER
from pathlib import Path
from types import CodeType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from importlib.abc import PathEntryFinder

ROOT = Path(__file__).resolve().parent
BYTECODE = ROOT / "bytecode"
HEADER_BYTES = 16


class PrecompiledLoader(SourceFileLoader):
    def get_code(self, fullname: str) -> CodeType | None:
        compiled = BYTECODE / Path(self.path).relative_to(ROOT).with_suffix(".pyc")
        try:
            data = compiled.read_bytes()
        except OSError:
            data = b""
        if data.startswith(MAGIC_NUMBER):
            return marshal.loads(data[HEADER_BYTES:])
        return super().get_code(fullname)


_find_in = FileFinder.path_hook(
    (ExtensionFileLoader, EXTENSION_SUFFIXES), (PrecompiledLoader, SOURCE_SUFFIXES)
)


def _bundled_files_only(folder: str) -> PathEntryFinder:
    if not Path(folder).is_relative_to(ROOT):
        raise ImportError(folder)
    return _find_in(folder)


if BYTECODE.is_dir():
    sys.path_hooks.insert(0, _bundled_files_only)
    sys.path_importer_cache.clear()
sys.path.insert(0, str(ROOT / "src"))

from souschef.web.app import app  # noqa: E402

__all__ = ["app"]
