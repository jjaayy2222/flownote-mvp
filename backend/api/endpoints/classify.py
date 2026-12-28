# backend/api/endpoints/classify.py

"""Classification Endpoint"""

import math
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, File, UploadFile

from ...api.deps import get_locale
from ...api.exceptions import localized_http_exception
from ...api.models import FileProcessingResponse
from ...core.config import settings
from ...services.i18n_service import get_message

router = APIRouter(prefix="/classify", tags=["classify"])


def _sanitize_filename(raw_filename: Optional[str]) -> str:
    """클라이언트 파일명에서 경로 성분을 제거하고 유효한 파일명만 반환한다."""
    if not raw_filename:
        return ""
    candidate = Path(raw_filename.replace("\\", "/")).name.strip()
    if candidate in {"", ".", ".."}:
        return ""
    return candidate


@router.post("/file", response_model=FileProcessingResponse)
async def classify_file(
    file: UploadFile = File(...), locale: str = Depends(get_locale)
) -> FileProcessingResponse:
    """파일 분류 엔드포인트 (다국어 지원)"""
    safe_filename = _sanitize_filename(file.filename)
    if not safe_filename:
        raise localized_http_exception(
            status_code=400,
            message_key="bad_request",
            locale=locale,
        )

    # Validation: Check file size against global limit
    max_file_size = settings.MAX_UPLOAD_SIZE

    # Read file content to check size
    content = await file.read()
    if len(content) > max_file_size:
        max_size_mb = math.ceil(max_file_size / (1024 * 1024))
        raise localized_http_exception(
            status_code=413,
            message_key="payload_too_large",
            locale=locale,
            max_size=max_size_mb,
        )

    # Reset file pointer
    await file.seek(0)

    return FileProcessingResponse(
        status="processing",
        message=get_message("file_processing", locale, filename=safe_filename),
        file=safe_filename,
    )
