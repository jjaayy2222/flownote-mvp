# backend/api/models/__init__.py

"""
API Models Package
"""

from enum import Enum
from typing import Annotated, Any, Dict, Iterable, List, Optional, cast

from pydantic import (  # type: ignore[import]
    BaseModel,
    Field,
    StringConstraints,
    field_validator,
)

from backend.api.models.shared import (  # type: ignore[import]
    API_MESSAGE_DESC,
    API_STATUS_DESC,
    FEEDBACK_RATING_DESC,
    FILE_PROCESSING_STATUS_DESC,
    SUCCESS_STATUS_DESC,
    ApiStatus,
    FeedbackRating,
    FileProcessingStatus,
    SuccessStatus,
)

# Core Models - Classification
from backend.models.classification import (  # type: ignore[import]
    ClassifyBatchRequest,
    ClassifyBatchResponse,
    ClassifyRequest,
    ClassifyResponse,
    FileMetadata,
    FileMetadataInput,
    SaveClassificationRequest,
    SearchRequest,
)

# Core Models - Conflict
from backend.models.conflict import ConflictDetail  # type: ignore[import]
from backend.models.conflict import (
    ConflictDetectResponse,
    ConflictRecord,
    ConflictReport,
    ConflictResolution,
    ConflictResolveResponse,
    ConflictType,
    DetectConflictRequest,
    ResolutionMethod,
    ResolutionStatus,
    ResolutionStrategy,
    ResolveConflictRequest,
)

# ---------------------------------------------------------
# API Layer Specific Response Models (Merged from models.py)
# ---------------------------------------------------------


class BaseResponse(BaseModel):
    """기본 응답 모델 (다국어 메시지 포함)"""

    status: ApiStatus = Field(..., description=API_STATUS_DESC)
    message: str = Field(..., description=API_MESSAGE_DESC)


class HealthCheckResponse(BaseResponse):
    """헬스체크 응답"""


class FileProcessingResponse(BaseModel):
    """파일 처리 응답"""

    status: FileProcessingStatus = Field(..., description=FILE_PROCESSING_STATUS_DESC)
    message: str = Field(..., description=API_MESSAGE_DESC)
    file: str


class SearchResponse(BaseResponse):
    """검색 응답"""

    query: str
    results: List[Dict[str, Any]] = Field(default_factory=list)
    count: int = 0


class MetadataUpdateRequest(BaseModel):
    """메타데이터 업데이트 요청 모델

    Attributes:
        updates: 갱신할 키-값 딕셔너리 (빈 객체 불가)
    """

    updates: Dict[str, Any] = Field(
        ...,
        description="갱신할 메타데이터 필드 딕셔너리",
    )

    @field_validator("updates")
    @classmethod
    def validate_updates(cls, v: Dict[str, Any]) -> Dict[str, Any]:
        """업데이트할 데이터가 비어있지 않은 딕셔너리인지 검증합니다."""
        if not isinstance(v, dict) or not v:
            raise ValueError("updates는 비어있지 않은 딕셔너리여야 합니다.")
        return v


class MetadataResponse(BaseResponse):
    """메타데이터 조회/업데이트 응답

    Attributes:
        status: 응답 상태 ("success", "error")
        message: 상태 메시지 (다국어 지원)
        file_id: 대상 파일 식별자
        metadata: 파일 메타데이터 상세 정보
    """

    file_id: Optional[str] = Field(None, description="파일 고유 식별자")
    metadata: Dict[str, Any] = Field(
        default_factory=dict, description="파일 메타데이터 상세 딕셔너리"
    )


# ---------------------------------------------------------
# Hybrid Search API Models (Step 6: RAG API Integration)
# ---------------------------------------------------------


class PARACategory(str, Enum):
    """PARA 방법론 카테고리 Enum.

    ``str`` 을 상속하므로 JSON 직렬화 시 문자열로 자동 변환되고,
    FastAPI/OpenAPI 스펙에 ``enum`` 배열로 노출되어 Swagger UI에서
    드롭다운 선택이 가능합니다.
    """

    PROJECTS = "Projects"
    AREAS = "Areas"
    RESOURCES = "Resources"
    ARCHIVES = "Archives"


# 하위 호환용 문자열 리스트 (기존 코드 참조 시 사용)
# [Pyre2 Workaround]: Enum 반복 시 cat.value가 속성(property)으로 잘못 추론되어 발생하는
# `list[property] is not assignable to list[str]` Type Error (False Positive)를 우회하기 위한 조치.
# (유사 이슈: https://github.com/facebook/pyre-check/issues/224).
# list(PARACategory)에 명시적인 Iterable 캐스팅을 적용합니다.
PARA_CATEGORIES: List[str] = [
    cat.value for cat in cast(Iterable[PARACategory], list(PARACategory))
]

NonEmptySearchQuery = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1),
]


class HybridSearchRequest(BaseModel):
    """하이브리드 검색 요청 스키마

    Attributes:
        query: 검색 질의 문자열
        k: 반환할 최종 결과 수 (1~50)
        alpha: Dense(FAISS) 검색 가중치 [0.0, 1.0] (기본값 0.5 = 균형)
        category: PARA 카테고리 필터 (선택). OpenAPI 스펙에 enum으로 노출.
        metadata_filter: 추가 메타데이터 필터 조건 (카테고리 외 필드 필터링)
    """

    query: NonEmptySearchQuery = Field(
        ..., description="검색 질의 (공백 제거 후 비어 있으면 거부)"
    )
    k: int = Field(default=5, ge=1, le=50, description="반환할 결과 수 (1~50)")
    alpha: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description="Dense 검색 가중치 (0.0=BM25 전용, 1.0=FAISS 전용, 0.5=균형)",
    )
    category: Optional[PARACategory] = Field(
        default=None,
        description="PARA 카테고리 필터 (Projects / Areas / Resources / Archives)",
    )
    metadata_filter: Optional[Dict[str, Any]] = Field(
        default=None,
        description='추가 메타데이터 필터 (예: {"source": "my_notes.md"})',
    )

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "query": "프로젝트 일정 관리",
                    "k": 5,
                    "alpha": 0.5,
                    "category": "Projects",
                },
                {
                    "query": "Python 비동기 처리",
                    "k": 3,
                    "alpha": 0.7,
                    "category": None,
                    "metadata_filter": {"source": "dev_notes.md"},
                },
            ]
        }
    }


class SearchResultItem(BaseModel):
    """개별 검색 결과 항목.

    API 응답 규격으로서, 프론트엔드 React key로 활용되는 `id`가 필수이며
    백엔드 하이브리드 검색 레이어에서 보장하는 고유 식별자가 포함됩니다.
    """

    id: str = Field(..., description="문서 고유 식별자 (파일명-청크인덱스 등)")
    content: str = Field(..., description="문서 내용")
    metadata: Dict[str, Any] = Field(
        default_factory=dict, description="문서 메타데이터"
    )
    score: float = Field(..., description="RRF 병합 점수")


class HybridSearchResponse(BaseModel):
    """하이브리드 검색 응답 스키마"""

    status: ApiStatus = Field(..., description=API_STATUS_DESC)
    query: str = Field(..., description="원본 검색 질의")
    results: List[SearchResultItem] = Field(
        default_factory=list, description="RRF 점수 기준 정렬된 검색 결과"
    )
    count: int = Field(..., description="반환된 결과 수")
    alpha: float = Field(..., description="사용된 Dense 검색 가중치")
    applied_filter: Optional[Dict[str, Any]] = Field(
        default=None, description="실제 적용된 메타데이터 필터"
    )


# ---------------------------------------------------------
# Chat Streaming API Models (Step 7: RAG API Integration)
# ---------------------------------------------------------


class ChatQueryRequest(BaseModel):
    """채팅 질의 요청 스키마"""

    query: str = Field(..., description="사용자 질의 텍스트")
    user_id: str = Field(..., description="사용자 ID (온보딩 및 세션 식별용)")
    session_id: Optional[str] = Field(
        default=None, description="세션 ID (대화 맥락 유지용)"
    )
    k: int = Field(
        default=5, ge=1, le=20, description="RAG 검색에 사용할 최대 컨텍스트(문서) 수"
    )
    alpha: float = Field(
        default=0.5, ge=0.0, le=1.0, description="하이브리드 검색 FAISS 가중치"
    )
    request_id: Optional[str] = Field(
        default=None,
        description="안정적인 요청 식별자 (재시도 시 멱등한 턴 저장을 위한 식별자)",
    )
    turn_id: Optional[str] = Field(
        default=None,
        description="대화 턴 식별자 (재시도 중복 방지 및 동시 스트림 격리용)",
    )

    @field_validator("query")
    @classmethod
    def validate_query(cls, v: str) -> str:
        stripped = v.strip() if v else ""
        if not stripped:
            raise ValueError("`query`는 비어 있을 수 없습니다.")
        return stripped


class ChatMessage(BaseModel):
    """채팅 메시지 개별 항목 모델"""

    role: str = Field(..., description="메시지 발신자 역할 (user, assistant, system)")
    content: str = Field(..., description="메시지 내용")
    timestamp: Optional[str] = Field(None, description="ISO 형식의 타임스탬프")
    message_id: Optional[str] = Field(None, description="메시지 식별자 (선택)")
    turn_id: Optional[str] = Field(None, description="대화 턴 식별자 (선택)")


class ChatHistoryResponse(BaseModel):
    """채팅 히스토리 응답 모델"""

    status: ApiStatus = Field(..., description=API_STATUS_DESC)
    session_id: str = Field(..., description="세션 ID")
    messages: List[ChatMessage] = Field(
        default_factory=list, description="대화 내역 리스트"
    )


class ChatSessionMeta(BaseModel):
    """세션 메타데이터 모델"""

    session_id: str = Field(..., description="세션 ID")
    user_id: str = Field(..., description="사용자 ID")
    name: Optional[str] = Field(None, description="세션 이름 (선택)")
    created_at: str = Field(..., description="생성 시각 (ISO 형식)")
    last_active_at: str = Field(..., description="마지막 활성 시각 (ISO 형식)")
    preview: Optional[str] = Field(None, description="마지막 메시지 미리보기")


class SessionListResponse(BaseModel):
    """세션 목록 응답 모델"""

    status: ApiStatus = Field(..., description=API_STATUS_DESC)
    user_id: str = Field(..., description="사용자 ID")
    sessions: List[ChatSessionMeta] = Field(
        default_factory=list, description="세션 목록"
    )
    count: int = Field(0, description="세션 수")


class RenameSessionRequest(BaseModel):
    """세션 이름 수정 요청 모델"""

    name: str = Field(..., min_length=1, max_length=100, description="새 세션 이름")


# ---------------------------------------------------------
# Feedback / Observability Models (Issue #777)
# ---------------------------------------------------------


class FeedbackRequest(BaseModel):
    """AI 응답 피드백(Thumbs) 요청 모델"""

    session_id: str = Field(..., description="현재 세션 ID")
    message_id: str = Field(..., description="피드백 대상 메시지 ID")
    rating: FeedbackRating = Field(..., description=FEEDBACK_RATING_DESC)
    feedback_text: Optional[str] = Field(
        None, max_length=1000, description="추가 코멘트 (선택사항, 최대 1000자)"
    )


class FeedbackResponse(BaseModel):
    """피드백 제출 응답 모델"""

    status: SuccessStatus = Field(..., description=SUCCESS_STATUS_DESC)
    message_id: str = Field(..., description="적용된 메시지 ID")
    rating: FeedbackRating = Field(..., description=FEEDBACK_RATING_DESC)


class FeedbackTrend(BaseModel):
    """일자별 긍정/부정 피드백 추이"""

    date: str = Field(..., description="날짜 (YYYY-MM-DD)")
    up: int = Field(0, description="해당 일자의 긍정(Up) 개수")
    down: int = Field(0, description="해당 일자의 부정(Down) 개수")


class FeedbackDetail(BaseModel):
    """상세 피드백 텍스트를 포함하는 피드 아이템"""

    session_id: str = Field(..., description="세션 ID")
    message_id: str = Field(..., description="메시지 ID")
    rating: FeedbackRating = Field(..., description=FEEDBACK_RATING_DESC)
    text: Optional[str] = Field(None, description="사용자가 남긴 상세 코멘트")
    timestamp: str = Field(..., description="피드백 남긴 일시 (ISO 8601)")


class ModelPerformanceComparison(BaseModel):
    """이전 모델과 현행 모델 간의 성능 비교 분석 결과"""

    status: ApiStatus = Field(..., description=API_STATUS_DESC)
    previous_model_id: Optional[str] = Field(None, description="이전 모델 ID")
    current_model_id: Optional[str] = Field(None, description="현재 활성 모델 ID")
    deployed_at: Optional[str] = Field(
        None, description="현재 모델 배포(Hot-swap) 일시"
    )

    previous_up: int = Field(0, description="이전 모델 긍정 피드백 수")
    previous_down: int = Field(0, description="이전 모델 부정 피드백 수")
    previous_score: float = Field(0.0, description="이전 모델 User Rating 점수 (0~100)")

    current_up: int = Field(0, description="현재 모델 긍정 피드백 수")
    current_down: int = Field(0, description="현재 모델 부정 피드백 수")
    current_score: float = Field(0.0, description="현재 모델 User Rating 점수 (0~100)")

    score_improvement: float = Field(0.0, description="점수 증감 (current - previous)")


class FeedbackStatsResponse(BaseModel):
    """어드민 대시보드용 AI 피드백 통계 응답"""

    status: ApiStatus = Field(..., description=API_STATUS_DESC)
    total_up: int = Field(0, description="누적 긍정(Up) 개수 총합")
    total_down: int = Field(0, description="누적 부정(Down) 개수 총합")
    trends: List[FeedbackTrend] = Field(
        default_factory=list, description="일자별 트렌드 데이터 리스트"
    )
    recent_feedbacks: List[FeedbackDetail] = Field(
        default_factory=list, description="가장 최근의 텍스트가 포함된 피드백 리스트"
    )
    is_monitoring_active: bool = Field(
        False, description="Discord 알림 파이프라인 활성화 여부"
    )


__all__ = [
    # Classification (Core)
    "ClassifyRequest",
    "ClassifyResponse",
    "FileMetadata",
    "FileMetadataInput",
    "ClassifyBatchRequest",
    "ClassifyBatchResponse",
    "SaveClassificationRequest",
    "SearchRequest",
    # Conflict (Core)
    "ConflictType",
    "ResolutionMethod",
    "ResolutionStatus",
    "ConflictDetail",
    "ConflictRecord",
    "ResolutionStrategy",
    "ConflictResolution",
    "ConflictReport",
    "DetectConflictRequest",
    "ResolveConflictRequest",
    "ConflictDetectResponse",
    "ConflictResolveResponse",
    # API Responses
    "ApiStatus",
    "FileProcessingStatus",
    "SuccessStatus",
    "FeedbackRating",
    "BaseResponse",
    "HealthCheckResponse",
    "FileProcessingResponse",
    "SearchResponse",
    "MetadataResponse",
    "MetadataUpdateRequest",
    # Hybrid Search (Step 6)
    "PARACategory",
    "PARA_CATEGORIES",
    "NonEmptySearchQuery",
    "HybridSearchRequest",
    "SearchResultItem",
    "HybridSearchResponse",
    # Chat (Step 7)
    "ChatQueryRequest",
    "ChatMessage",
    "ChatHistoryResponse",
    # Session Management (Issue #776)
    "ChatSessionMeta",
    "SessionListResponse",
    "RenameSessionRequest",
    # Observability (Issue #777)
    "FeedbackRequest",
    "FeedbackResponse",
    "FeedbackTrend",
    "FeedbackDetail",
    "FeedbackStatsResponse",
]
