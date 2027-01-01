from pydantic import BaseModel, ConfigDict, Field
from typing import List, Literal, Optional, Dict, Any, Union
from datetime import datetime

from schemas.hitl_approval_schemas import PendingApprovalSchema

# ==================== BASE SCHEMAS ====================

class MessageResponseSchema(BaseModel):
    """Standard message response"""
    message: str

class CountResponseSchema(BaseModel):
    """Count response"""
    count: int

# ==================== AGENT CHAT SCHEMAS ====================

# Note: Chat endpoint now uses Form data instead of JSON body for multipart/form-data support
# Parameters: message, files, file_references, search_params, conversation_id

class AgentResponseSchema(BaseModel):
    """Agent response - supports both string responses and structured JSON from output parsers.

    ``status="requires_approval"`` means the agent paused before running a tool that needs
    human approval: ``response`` is empty and ``pending_approval`` says what to answer via
    ``POST /approvals/{approval_id}/decisions`` before ``expires_at``.
    """
    status: Literal["completed", "requires_approval"] = "completed"
    response: Union[str, Dict[str, Any]]
    conversation_id: Optional[int] = None
    usage: Optional[Dict[str, Any]] = None
    pending_approval: Optional[PendingApprovalSchema] = None

# ==================== FILE OPERATION SCHEMAS ====================

class FileAttachmentSchema(BaseModel):
    """File attachment info with visual feedback data"""
    file_id: str
    filename: str
    file_type: str
    uploaded_at: Optional[str] = None
    # Visual feedback fields
    file_size_bytes: Optional[int] = None
    file_size_display: Optional[str] = None  # Human readable size (e.g., "2.5 MB")
    processing_status: Optional[str] = None  # "uploaded", "processing", "ready", "error"
    content_preview: Optional[str] = None  # First 200 chars of extracted content
    has_extractable_content: Optional[bool] = None  # True if text was extracted
    mime_type: Optional[str] = None
    conversation_id: Optional[str] = None  # Associated conversation if any

class AttachFileResponseSchema(BaseModel):
    """File attachment response with visual feedback data"""
    success: bool
    file_id: str
    filename: str
    file_type: str
    message: str
    # Conversation context (for memory-enabled agents)
    conversation_id: Optional[str] = None  # ID of the conversation the file is attached to
    # Visual feedback fields
    file_size_bytes: Optional[int] = None
    file_size_display: Optional[str] = None  # Human readable size (e.g., "2.5 MB")
    processing_status: str = "ready"  # "uploaded", "processing", "ready", "error"
    content_preview: Optional[str] = None  # First 200 chars of extracted content
    has_extractable_content: bool = False  # True if text was extracted
    mime_type: Optional[str] = None

class ListFilesResponseSchema(BaseModel):
    """List of attached files"""
    files: List[FileAttachmentSchema]
    total_size_bytes: Optional[int] = None
    total_size_display: Optional[str] = None

class DetachFileResponseSchema(BaseModel):
    """File detachment response"""
    success: bool
    message: str

# ==================== CONVERSATION SCHEMAS ====================

class PublicConversationSchema(BaseModel):
    """Public conversation metadata"""
    model_config = ConfigDict(from_attributes=True)

    conversation_id: int
    agent_id: int
    title: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

class PublicConversationListResponseSchema(BaseModel):
    """Paginated list of conversations"""
    conversations: List[PublicConversationSchema]
    total: int

class PublicConversationWithHistorySchema(BaseModel):
    """Conversation with message history"""
    conversation_id: int
    agent_id: int
    title: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    messages: List[Dict[str, Any]] = []

class CreateConversationRequestSchema(BaseModel):
    """Request to create a new conversation"""
    title: Optional[str] = None

# ==================== FILE DOWNLOAD SCHEMAS ====================

class FileDownloadResponseSchema(BaseModel):
    """File download response with signed URL"""
    download_url: str
    filename: str

# ==================== OCR SCHEMAS ====================

class OCRResponseSchema(BaseModel):
    """OCR processing response"""
    text: str
    pages: int
    confidence: Optional[float] = None

# ==================== SILO SCHEMAS ====================

class PublicSiloSchema(BaseModel):
    """Public silo schema - excludes internal form data (output_parsers, embedding_services, etc.)"""
    model_config = ConfigDict(from_attributes=True)

    silo_id: int
    name: str
    description: Optional[str] = None
    type: Optional[str] = None
    created_at: Optional[datetime] = None
    docs_count: int = 0
    vector_db_type: Optional[str] = None
    embedding_service_id: Optional[int] = None
    # Media (video/audio) indexing: transcription is required, video analysis optional
    transcription_service_id: Optional[int] = None
    video_ai_service_id: Optional[int] = None
    # Indexing settings (set them on create/update; reindex to apply them to existing content)
    chunk_size: Optional[int] = None
    chunk_overlap: Optional[int] = None
    pdf_loader: Optional[str] = None
    pdf_loader_options: Optional[Dict[str, Any]] = None


class PublicSiloResponseSchema(BaseModel):
    """Single silo response wrapper"""
    silo: PublicSiloSchema


class PublicSilosResponseSchema(BaseModel):
    """Multiple silos response wrapper"""
    silos: List[PublicSiloSchema]


class PublicSiloSearchResultSchema(BaseModel):
    """Single search result from a silo"""
    page_content: str
    metadata: Dict[str, Any]
    score: Optional[float] = None


class PublicSiloSearchResponseSchema(BaseModel):
    """Silo search response wrapper"""
    query: str
    results: List[PublicSiloSearchResultSchema]
    total_results: int


class SingleDocumentIndexSchema(BaseModel):
    """Schema for indexing a single document"""
    content: str
    metadata: Optional[Dict[str, Any]] = None

class MultipleDocumentIndexSchema(BaseModel):
    """Schema for indexing multiple documents"""
    documents: List[Dict[str, Any]]

class DeleteDocsRequestSchema(BaseModel):
    """Schema for deleting documents"""
    ids: List[str]

class DeleteByMetadataRequestSchema(BaseModel):
    """Schema for deleting documents by metadata filter"""
    filter_metadata: Dict[str, Any]

class CountByMetadataRequestSchema(BaseModel):
    """Schema for counting documents by metadata filter"""
    filter_metadata: Dict[str, Any]

class UpdateMetadataRequestSchema(BaseModel):
    """Schema for updating the metadata of documents matching a filter"""
    filter_metadata: Dict[str, Any]
    metadata_updates: Dict[str, Any]
    replace: bool = False

class UpdatedCountResponseSchema(BaseModel):
    """Number of documents whose metadata was updated"""
    updated: int

class MetadataValuesRequestSchema(BaseModel):
    """Schema for listing the distinct values of a metadata field"""
    field: str
    filter_metadata: Optional[Dict[str, Any]] = None
    prefix: Optional[str] = None
    limit: Optional[int] = None
    # Keyset cursor: pass the last value of the previous page to get the next one.
    after: Optional[str] = None

class MetadataValuesResponseSchema(BaseModel):
    """Distinct values of a metadata field"""
    values: List[str]

class DocumentSchema(BaseModel):
    """Document schema"""
    page_content: str
    metadata: Dict[str, Any]

class DocsResponseSchema(BaseModel):
    """Documents response"""
    docs: List[DocumentSchema]

class FileIndexResponseSchema(BaseModel):
    """File indexing response.

    Video/audio files are transcribed and indexed asynchronously: the response is 202 with
    ``num_documents=0`` and the ``media_id`` to poll at ``GET /silos/{silo_id}/media/{media_id}``.
    """
    message: str
    num_documents: int
    media_id: Optional[int] = None
    status: Optional[str] = None


class SiloMediaSchema(BaseModel):
    """Video/audio indexed in a silo, with its processing status."""
    model_config = ConfigDict(from_attributes=True)

    media_id: int
    silo_id: int
    repository_id: Optional[int] = None
    name: str
    source_type: str
    source_url: Optional[str] = None
    status: str  # pending | downloading | processing | transcribing | analyzing_video | indexing | ready | error
    error_message: Optional[str] = None
    duration: Optional[float] = None
    language: Optional[str] = None
    processing_mode: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = Field(default=None, validation_alias="custom_metadata")
    create_date: Optional[datetime] = None
    processed_at: Optional[datetime] = None


class SiloMediaListResponseSchema(BaseModel):
    media: List[SiloMediaSchema]


class SiloYouTubeIndexRequestSchema(BaseModel):
    """Index a YouTube video into a silo."""
    url: str
    metadata: Optional[Dict[str, Any]] = None
    forced_language: Optional[str] = None
    chunk_min_duration: Optional[int] = None
    chunk_max_duration: Optional[int] = None
    chunk_overlap: Optional[int] = None

# ==================== REPOSITORY SCHEMAS ====================

class RepositorySchema(BaseModel):
    """Repository schema"""
    model_config = ConfigDict(from_attributes=True)

    repository_id: int
    name: str
    app_id: int
    type: Optional[str] = None
    status: Optional[str] = None
    create_date: Optional[datetime] = None

class CreateRepositoryRequestSchema(BaseModel):
    """Create repository request"""
    name: str

class UpdateRepositoryRequestSchema(BaseModel):
    """Update repository request"""
    name: Optional[str] = None

class RepositoryResponseSchema(BaseModel):
    """Single repository response"""
    repository: RepositorySchema

class RepositoriesResponseSchema(BaseModel):
    """Multiple repositories response"""
    repositories: List[RepositorySchema]

# ==================== RESOURCE SCHEMAS ====================

class ResourceSchema(BaseModel):
    """Resource schema"""
    model_config = ConfigDict(from_attributes=True)

    resource_id: int
    name: Optional[str] = None
    uri: Optional[str] = None
    type: Optional[str] = None
    # indexed | error | not_indexed (stored but not searchable by design, without error_message).
    # NULL for documents indexed before it was tracked.
    status: Optional[str] = None
    error_message: Optional[str] = None  # why the last indexing failed
    repository_id: int
    folder_id: Optional[int] = None
    create_date: Optional[datetime] = None

class ResourceListResponseSchema(BaseModel):
    """List of resources"""
    resources: List[ResourceSchema]

class MultipleResourceResponseSchema(BaseModel):
    """Multiple resource creation response"""
    message: str
    created_resources: List[Dict[str, Any]]
    # Files rejected before upload: {filename, error}
    failed_files: List[Dict[str, Any]]
    # Uploaded files that could not be indexed (kept; reindex once the cause is fixed): {resource_id, filename, error}
    indexing_failures: List[Dict[str, Any]] = []

# ==================== COMMON PATH SCHEMAS ====================

class AppPathSchema(BaseModel):
    """App path parameter"""
    app_id: int

class AgentPathSchema(BaseModel):
    """Agent path parameters"""
    app_id: int
    agent_id: int

class SiloPathSchema(BaseModel):
    """Silo path parameters"""
    app_id: int
    silo_id: int

class RepoPathSchema(BaseModel):
    """Repository path parameters"""
    app_id: int
    repo_id: int

class ResourcePathSchema(BaseModel):
    """Resource path parameters"""
    app_id: int
    repo_id: int
    resource_id: int

class DetachFilePathSchema(BaseModel):
    """Detach file path parameters"""
    app_id: int
    agent_id: int
    file_reference: str

# ==================== MEDIA SCHEMAS ====================

class MediaSchema(BaseModel):
    """Public media schema — excludes internal fields like file_path, error_message"""
    model_config = ConfigDict(from_attributes=True)

    media_id: int
    name: str
    source_type: str
    source_url: Optional[str] = None
    duration: Optional[float] = None
    language: Optional[str] = None
    status: str
    create_date: Optional[datetime] = None
    processed_at: Optional[datetime] = None
    folder_id: Optional[int] = None
    repository_id: Optional[int] = None

class MediaListResponseSchema(BaseModel):
    """List of media"""
    media: List[MediaSchema]

class MediaUploadResponseSchema(BaseModel):
    """Media upload response"""
    message: str
    created_media: List[MediaSchema]
    failed_files: List[Dict[str, Any]]

class YouTubeRequestSchema(BaseModel):
    """YouTube video add request"""
    url: str
    folder_id: Optional[int] = None
    forced_language: Optional[str] = None
    chunk_min_duration: Optional[int] = None
    chunk_max_duration: Optional[int] = None
    chunk_overlap: Optional[int] = None

class MediaResponseSchema(BaseModel):
    """Single media response"""
    media: MediaSchema
