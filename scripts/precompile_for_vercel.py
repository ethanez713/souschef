"""Build step: compile the modules the app loads into ``bytecode/`` for ``vercel_app.py``."""

from __future__ import annotations

import py_compile
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
FUNCTION_ROOT = Path("/var/task")
VENDORED_AS = "_vendor"


def main() -> None:
    sys.path.insert(0, str(PROJECT))
    from vercel_app import BYTECODE

    from souschef.ingest.recipes.parsing import parse_line

    parse_line("1 onion")  # loads the parser, which the app itself defers

    compiled = 0
    for module in list(sys.modules.values()):
        source = getattr(module, "__file__", None)
        place = place_in_bundle(Path(source)) if source else None
        if source and place:
            py_compile.compile(
                source,
                cfile=str(BYTECODE / place.with_suffix(".pyc")),
                dfile=str(FUNCTION_ROOT / place),
                doraise=True,
                invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
            )
            compiled += 1
    print(f"Compiled {compiled} modules")


def place_in_bundle(source: Path) -> Path | None:
    if source.suffix != ".py":
        return None
    for folder in map(Path, sys.path):
        if folder.name == "site-packages" and source.is_relative_to(folder):
            return VENDORED_AS / source.relative_to(folder)
    if source.is_relative_to(PROJECT / "src"):
        return source.relative_to(PROJECT)
    return None


if __name__ == "__main__":
    main()
