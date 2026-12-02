"""Keeps the React dashboard (frontend/) in line with the backend contract and the repo rules.

The frontend has its own Vitest suite (`cd frontend && npm test`); these checks run in the Python CI job and catch
drift between `backend/organizer/models.py` and `frontend/src/api/types.ts`, plus rules that matter for a public,
LAN-only app: no external CDNs and only synthetic, PII-free demo data.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from organizer.config import ClassificationCfg
from organizer.llm.redaction import redact
from organizer.models import Decision, SharingStatus, VerificationStatus

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"
TYPES = FRONTEND / "src" / "api" / "types.ts"

pytestmark = pytest.mark.skipif(not TYPES.is_file(), reason="frontend not present")


def _ts_const_tuple(name: str) -> set[str]:
    """Values of `export const NAME = ["a", "b"] as const;` in types.ts."""
    m = re.search(rf"export const {name} = \[(.*?)\] as const;", TYPES.read_text(), re.DOTALL)
    assert m, f"{name} not found in types.ts"
    return set(re.findall(r'"([^"]+)"', m.group(1)))


@pytest.mark.parametrize(
    ("ts_name", "enum"),
    [("DECISIONS", Decision), ("VERIFICATION_STATUSES", VerificationStatus), ("SHARING_STATUSES", SharingStatus)],
)
def test_enums_match_backend(ts_name, enum):
    assert _ts_const_tuple(ts_name) == {e.value for e in enum}


def test_languages_match_detector_contract():
    # indexing.normalize.detect_language -> "he" | "en" | "mixed" | "unknown" (docs/ARCHITECTURE.md)
    assert _ts_const_tuple("LANGUAGES") == {"he", "en", "mixed", "unknown"}


def test_pipeline_stages_match_api_contract():
    api_md = (ROOT / "docs" / "API.md").read_text()
    m = re.search(r'stages\?: \[(.*?)\]', api_md)
    assert m
    assert _ts_const_tuple("PIPELINE_STAGES") == set(re.findall(r'"([^"]+)"', m.group(1)))


def test_auto_move_hard_minimum_matches_config_default():
    m = re.search(r"export const AUTO_MOVE_HARD_MINIMUM = ([0-9.]+);", TYPES.read_text())
    assert m and float(m.group(1)) == ClassificationCfg().auto_move_threshold == 0.90


def test_package_scripts_and_lockfile():
    pkg = json.loads((FRONTEND / "package.json").read_text())
    for script in ("dev", "dev:mock", "build", "typecheck", "lint", "test"):
        assert script in pkg["scripts"], script
    assert (FRONTEND / "package-lock.json").is_file()


def _source_files() -> list[Path]:
    files = [FRONTEND / "index.html", *(FRONTEND / "public").rglob("*")]
    files += [p for p in (FRONTEND / "src").rglob("*") if p.suffix in {".ts", ".tsx", ".css", ".html"}]
    return [p for p in files if p.is_file()]


def test_no_external_cdns():
    """LAN-only app: fonts and scripts are bundled, never fetched from a CDN."""
    pattern = re.compile(r"(?:src|href)\s*=\s*[\"']https?://|@import\s+(?:url\()?[\"']?https?://|fonts\.googleapis|cdn\.jsdelivr|unpkg\.com")
    offenders = [str(p.relative_to(ROOT)) for p in _source_files() if pattern.search(p.read_text(errors="ignore"))]
    assert offenders == []


_SYNTHETIC_IDS = re.compile(r"\b(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|g-p-[0-9a-f]{32})\b")


def test_mock_data_is_synthetic_and_pii_free():
    """The demo/mock data ships in a public repo: nothing the redactor would mask may appear in it.

    Synthetic UUID / project ids are removed first: random hex can look like a card number to the Luhn check.
    """
    for name in ("mock-data.ts",):
        text = (FRONTEND / "src" / "api" / name).read_text()
        for line in text.splitlines():
            stripped = _SYNTHETIC_IDS.sub("ID", line)
            assert redact(stripped) == stripped, f"{name}: redactor would change: {line.strip()[:120]}"
