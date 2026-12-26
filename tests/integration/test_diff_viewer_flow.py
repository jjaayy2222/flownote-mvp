# tests/intergration/test_diff_viewer_flown.py

import pytest
from fastapi.testclient import TestClient

from backend.main import app
from backend.services.i18n_service import get_message
from tests.validation_helpers import validate_pydantic_error_structure

client = TestClient(app)

# Shared Constant
MOCK_CONFLICT_ID = "mock-conflict-123"


def test_get_diff_not_found():
    """
    GET /diff with a non-existent conflict_id returns 404.

    The JSONL store has no record for this ID, so the endpoint
    must return 404 — not 200 with empty content.
    This verifies Fail-Fast behaviour introduced in the 1차 개선 commit.
    """
    response = client.get(f"/api/sync/conflicts/{MOCK_CONFLICT_ID}/diff")
    assert response.status_code == 404
    data = response.json()
    assert data == {
        "status": "error",
        "message": get_message("not_found"),
        "status_code": 404,
    }
    assert MOCK_CONFLICT_ID not in data["message"]


@pytest.mark.parametrize("method", ["keep_local", "keep_remote", "keep_both"])
def test_resolve_conflict_not_found(method):
    """
    Verify POST /resolve returns 404 for valid methods when conflict_id is missing.
    Uses ``params`` for safe query-parameter encoding.
    """
    response = client.post(
        f"/api/sync/conflicts/{MOCK_CONFLICT_ID}/resolve",
        params={"resolution_method": method},
    )

    assert response.status_code == 404


def test_resolve_conflict_invalid_method():
    """
    Verify POST /resolve returns 422 for an invalid resolution method before lookup.
    """
    response = client.post(
        f"/api/sync/conflicts/{MOCK_CONFLICT_ID}/resolve",
        params={"resolution_method": "invalid_method"},
    )

    assert response.status_code == 422
    validate_pydantic_error_structure(response.json(), ("query", "resolution_method"))
