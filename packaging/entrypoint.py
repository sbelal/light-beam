"""PyInstaller standalone entrypoint for light-beam."""

from __future__ import annotations

import multiprocessing
import sys


def _run() -> int:
    multiprocessing.freeze_support()
    from light_beam.cli import main

    return main()


if __name__ == "__main__":
    sys.exit(_run())
