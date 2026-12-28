"""End-to-end fixture example combining database-operations-sentinel and certiflow-ai."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ADAPTER_PATH = Path(__file__).resolve().parent / "adapter.py"
FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "mssql_certiflow_fixture.json"

_SPEC = importlib.util.spec_from_file_location("certiflow_ai_adapter", ADAPTER_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_ADAPTER = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_ADAPTER)


if __name__ == "__main__":
    raise SystemExit(_ADAPTER.main(["--fixture", str(FIXTURE_PATH), *sys.argv[1:]]))
