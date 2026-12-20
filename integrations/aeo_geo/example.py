"""End-to-end fixture example combining aeo_geo crawl output with sentinel.rag_retrieval_gate."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from integrations.aeo_geo.adapter import main  # noqa: E402

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "crawl_fixture.json"


if __name__ == "__main__":
    raise SystemExit(main(["--fixture", str(FIXTURE_PATH)]))
