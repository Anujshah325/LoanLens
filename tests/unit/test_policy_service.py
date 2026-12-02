"""Unit tests for policy profile loading from disk (app/services/policy_service.py) — P1-03."""

import shutil
from pathlib import Path

import pytest

from app.engine.policy import PolicyValidationError
from app.services.policy_service import load_profile_file, load_profiles_from_dir

PROFILES_DIR = Path(__file__).resolve().parents[2] / "policies" / "profiles"
WC = PROFILES_DIR / "working_capital_small.yaml"


def test_loads_all_shipped_profiles():
    keys = {p.spec.profile_key for p in load_profiles_from_dir(PROFILES_DIR)}
    assert keys == {"working_capital_small", "term_loan_mid"}


def test_hash_ignores_comments_and_formatting_but_not_values(tmp_path: Path):
    original = load_profile_file(WC)

    reformatted = tmp_path / "wc.yaml"
    text = WC.read_text("utf-8")
    reformatted.write_text(
        "# extra comment\n"
        + text.replace("tenure_months: { min: 6, max: 36 }", "tenure_months:\n  min: 6\n  max: 36"),
        encoding="utf-8",
    )
    assert load_profile_file(reformatted).content_hash == original.content_hash

    changed = tmp_path / "wc2.yaml"
    changed.write_text(text.replace('foir_max: "0.50"', 'foir_max: "0.55"'), encoding="utf-8")
    assert load_profile_file(changed).content_hash != original.content_hash


def test_content_is_json_safe_with_decimal_strings():
    content = load_profile_file(WC).content
    assert content["limits"]["foir_max"] == "0.50"
    assert content["ticket_size"]["min"] == "200000.00"


def test_duplicate_profile_key_across_files_is_rejected(tmp_path: Path):
    shutil.copy(WC, tmp_path / "a.yaml")
    shutil.copy(WC, tmp_path / "b.yaml")
    with pytest.raises(PolicyValidationError, match="defined in both"):
        load_profiles_from_dir(tmp_path)


def test_invalid_yaml_and_non_mapping_are_rejected(tmp_path: Path):
    (tmp_path / "broken.yaml").write_text("profile_key: [unclosed", encoding="utf-8")
    with pytest.raises(PolicyValidationError, match="Invalid YAML"):
        load_profiles_from_dir(tmp_path)
    (tmp_path / "broken.yaml").write_text("- just\n- a list\n", encoding="utf-8")
    with pytest.raises(PolicyValidationError, match="must be a YAML mapping"):
        load_profiles_from_dir(tmp_path)


def test_missing_directory_is_rejected(tmp_path: Path):
    with pytest.raises(PolicyValidationError, match="does not exist"):
        load_profiles_from_dir(tmp_path / "nope")


def test_empty_directory_loads_nothing(tmp_path: Path):
    assert load_profiles_from_dir(tmp_path) == []


async def test_get_unknown_policy_returns_404_not_422():
    from unittest.mock import AsyncMock, patch

    from httpx import ASGITransport, AsyncClient

    from app.api.deps import get_current_reviewer
    from app.core.database import get_db
    from app.domain.enums import ReviewerRole
    from app.main import app

    class _R:
        role = str(ReviewerRole.INTAKE)

    app.dependency_overrides[get_current_reviewer] = lambda: _R()
    app.dependency_overrides[get_db] = lambda: None
    try:
        with patch(
            "app.services.policy_service.get_active_policy_profile", AsyncMock(return_value=None)
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
                resp = await c.get("/api/v1/policies/nope")
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "ERR_NOT_FOUND"
    finally:
        app.dependency_overrides.clear()
