#!/usr/bin/env python3
"""Build a single-file executable zipapp: dist/sev-trading-bot.pyz.

The .pyz is a zip archive with a ``#!/usr/bin/env python3`` shebang and the
executable bit set, so on Linux/macOS it runs directly:

    python3 scripts/build_zipapp.py
    ./dist/sev-trading-bot.pyz demo
    ./dist/sev-trading-bot.pyz --help

On Windows, run it with the Python launcher instead:

    py dist\\sev-trading-bot.pyz demo

Standard library only — the same code that ships in ``src/``, no build
dependencies. The built artifact lives in ``dist/`` (git-ignored); this
script is the tracked source of truth for rebuilding it.
"""

from __future__ import annotations

import argparse
import shutil
import stat
import sys
import tempfile
import zipapp
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGE_SRC = REPO_ROOT / "src" / "sev_trading_bot"
DEFAULT_OUTPUT = REPO_ROOT / "dist" / "sev-trading-bot.pyz"
SHEBANG = "/usr/bin/env python3"

MAIN_PY = '''\
"""Zipapp entry point for sev-trading-bot.pyz."""

from sev_trading_bot.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
'''


def build(output: Path) -> Path:
    if not PACKAGE_SRC.is_dir():
        raise SystemExit(f"Package source not found: {PACKAGE_SRC}")

    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="tlab-zipapp-") as tmp:
        staging = Path(tmp)
        # Copy the package, skipping bytecode caches.
        shutil.copytree(
            PACKAGE_SRC,
            staging / "sev_trading_bot",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
        (staging / "__main__.py").write_text(MAIN_PY, encoding="utf-8")

        if output.exists():
            output.unlink()
        zipapp.create_archive(staging, target=output, interpreter=SHEBANG)

    # Make it directly executable (./dist/sev-trading-bot.pyz demo).
    mode = output.stat().st_mode
    output.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build dist/sev-trading-bot.pyz (executable zipapp)."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"Output .pyz path (default: {DEFAULT_OUTPUT})",
    )
    args = parser.parse_args(argv)

    built = build(args.output)
    size_kb = built.stat().st_size / 1024
    print(f"Built {built} ({size_kb:.1f} KiB)")
    print(f"Try:  {built} demo")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
