"""End-to-end fixture example combining surface-karya verification output with FailoverEvaluator."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

ADAPTER_PATH = Path(__file__).resolve().parent / "adapter.py"
FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "verify_fixture.json"

spec = importlib.util.spec_from_file_location("surface_karya_adapter", ADAPTER_PATH)
assert spec is not None and spec.loader is not None
adapter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(adapter)

if __name__ == "__main__":
    raise SystemExit(adapter.main(["--fixture", str(FIXTURE_PATH)]))
