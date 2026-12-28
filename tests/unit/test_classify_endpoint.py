# tests/unit/test_classify_endpoint.py

"""POST /api/classify/file 응답 스키마 및 파일명 검증 회귀 테스트"""

import io
from unittest.mock import patch

import pytest
from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.testclient import TestClient

from backend.api.endpoints.classify import classify_file
from backend.api.endpoints.classify import router as classify_router
from backend.api.exceptions import http_exception_handler
from backend.api.models import FileProcessingResponse
from backend.services.i18n_service import get_message


def _create_test_client() -> TestClient:
    """classify_router만 격리 마운트한 테스트 클라이언트를 생성한다."""
    test_app = FastAPI()
    test_app.add_exception_handler(HTTPException, http_exception_handler)  # type: ignore[arg-type]
    test_app.include_router(classify_router, prefix="/api")
    return TestClient(test_app)


client = _create_test_client()


@pytest.mark.parametrize(
    "locale",
    ["ko", "en"],
)
def test_classify_file_returns_processing_schema(locale: str):
    """유효한 파일 업로드 시 status='processing' 스키마 검증을 통과하고 다국어 메시지를 반환한다."""
    filename = "sample_note.txt"
    response = client.post(
        "/api/classify/file",
        files={"file": (filename, io.BytesIO(b"hello"), "text/plain")},
        headers={"Accept-Language": locale},
    )

    assert response.status_code == 200
    payload = response.json()
    validated = FileProcessingResponse.model_validate(payload)
    assert validated.status == "processing"
    assert validated.file == filename
    assert validated.message == get_message(
        "file_processing", locale, filename=filename
    )


@pytest.mark.parametrize(
    "raw_filename, expected_name",
    [
        ("/Users/private_user/docs/note.md", "note.md"),
        ("..\\..\\private_dir\\report.txt", "report.txt"),
    ],
)
def test_classify_file_strips_directory_path(raw_filename: str, expected_name: str):
    """클라이언트 파일명에 포함된 로컬 디렉토리 경로를 응답에 노출하지 않는다."""
    response = client.post(
        "/api/classify/file",
        files={"file": (raw_filename, io.BytesIO(b"content"), "text/plain")},
        headers={"Accept-Language": "en"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "processing"
    assert payload["file"] == expected_name
    assert "private_" not in payload["file"]
    assert "private_" not in payload["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid_filename",
    [None, "", "   ", ".", "..", "/"],
)
async def test_classify_file_rejects_missing_or_invalid_filename(
    invalid_filename: str | None,
):
    """파일명이 None/공백/경로 마커인 경우 400 예외로 조기 차단한다."""
    upload = UploadFile(file=io.BytesIO(b"data"), filename=invalid_filename)

    with pytest.raises(HTTPException) as exc_info:
        await classify_file(file=upload, locale="ko")

    assert exc_info.value.status_code == 400


def test_classify_file_rejects_oversized_upload():
    """최대 업로드 크기를 초과한 파일은 413 응답을 반환한다."""
    with patch("backend.api.endpoints.classify.settings.MAX_UPLOAD_SIZE", 4):
        response = client.post(
            "/api/classify/file",
            files={"file": ("big.txt", io.BytesIO(b"12345"), "text/plain")},
            headers={"Accept-Language": "en"},
        )

    assert response.status_code == 413
    payload = response.json()
    assert payload["status"] == "error"
    assert payload["status_code"] == 413
