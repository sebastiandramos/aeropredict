"""Verify that CI validates both storage backends."""

from pathlib import Path


def read_ci_workflow():
    return Path(".github/workflows/ci.yml").read_text(encoding="utf-8")


def test_ci_has_free_mode_matrix():
    text = read_ci_workflow()
    assert "DATA_BACKEND=free" in text
    assert "pytest tests/" in text
    assert "ruff check scripts/ src/ tests/" in text


def test_ci_free_leg_runs_full_suite():
    """La waiver de paridad está cerrada: la pierna free ejecuta la suite completa."""
    text = read_ci_workflow()
    assert "DATA_BACKEND=free ATLAS_TIER=m0 pytest tests/ --tb=short -q" in text
    # Sin gate de cobertura en la pierna free (el gate >=55% vive en medallion).
    assert "DATA_BACKEND=free ATLAS_TIER=m0 pytest tests/ --cov" not in text
