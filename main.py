from __future__ import annotations

import multiprocessing
import os
import sys
from pathlib import Path


def main() -> int:
    if os.name != "nt":
        print("UxPlay Python Host only supports Windows named pipes.", file=sys.stderr)
        return 1

    from imfw.diagnostics import (
        init_diagnostics,
        shutdown_diagnostics,
        trace,
        trace_exception,
    )

    project_root = Path(__file__).resolve().parent
    init_diagnostics(project_root)
    trace("main", "starting Qt application")
    try:
        from imfw.ui import run_app

        return run_app(project_root)
    except BaseException as exc:
        trace_exception("main", exc)
        raise
    finally:
        shutdown_diagnostics()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
