"""The plugin's entry point: `python run.py <command> [--option value ...]`."""

from __future__ import annotations

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main() -> int:
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    from tools.gwoscrm.cli import main as cli

    if os.environ.get("BOB_DATA_DIR"):
        os.chdir(os.environ["BOB_DATA_DIR"])
    return cli(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
