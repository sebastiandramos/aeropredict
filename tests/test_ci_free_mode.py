"""Verify that CI validates both storage backends."""

from pathlib import Path


def read_ci_workflow():
    return Path(".github/workflows/ci.yml").read_text(encoding="utf-8")


def test_ci_has_free_mode_matrix():
    text = read_ci_workflow()
    assert "DATA_BACKEND=free" in text
    assert "pytest tests/" in text
    assert "ruff check scripts/ src/ tests/" in text


def test_ci_free_leg_runs_credential_free_subset():
    text = read_ci_workflow()
    assert "DATA_BACKEND=free ATLAS_TIER=m0 pytest tests/test_ci_free_mode.py" in text
    assert (
        "tests/test_free_backup_restore.py tests/test_app_persistence_routes.py --tb=short -q"
        in text
    )
    assert "DATA_BACKEND=free ATLAS_TIER=m0 pytest tests/ --cov" not in text
