"""Shared pytest configuration for fast, pure-logic unit tests (no Playwright, no servers)."""

from pathlib import Path
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
ENGINE_DIR = REPO_ROOT / "sentinel-engine"

if str(ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(ENGINE_DIR))


@pytest.fixture(autouse=True)
def _isolated_pure_logic_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Prevent accidental GCS uploads, shared sandbox collisions, or Playwright browser launches."""
    monkeypatch.delenv("GCS_BUCKET", raising=False)
    monkeypatch.setenv("SANDBOX_ROOT", str(tmp_path / "sandbox"))

    import prover

    async def _forbid_playwright(*_args, **_kwargs):  # pragma: no cover
        raise AssertionError("Playwright must never be launched in the pure-logic unit suite.")

    monkeypatch.setattr(prover, "run_proof", _forbid_playwright)
