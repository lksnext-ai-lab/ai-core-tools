from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File, Form, BackgroundTasks, Query
from fastapi.responses import JSONResponse
from typing import List, Optional, Annotated
import json
import logging
from lks_idprovider import AuthContext
from sqlalchemy.orm import Session

# Import services
from services.repository_service import RepositoryService
from services.resource_service import ResourceService
from services.media_service import MediaService
from services.repository_export_service import RepositoryExportService
from services.repository_import_service import RepositoryImportService

from schemas.repository_schemas import RepositoryListItemSchema, RepositoryDetailSchema, CreateUpdateRepositorySchema, CreateRepositorySchema, UpdateRepositorySchema, RepositorySearchSchema
from schemas.media_schemas import MediaResponse, MediaUploadResponse
from schemas.import_schemas import ConflictMode, ImportResponseSchema
from schemas.export_schemas import RepositoryExportFileSchema
from routers.internal.auth_utils import get_current_user_oauth
from routers.controls import enforce_file_size_limit
from routers.controls.role_authorization import require_min_role, AppRole
from routers.controls.upload_bulkhead import DELETE_SLOT, UPLOAD_SLOT
from utils.error_handlers import ValidationError
from utils.service_lifecycle import ServiceRetiredError

# Import database dependency
from db.database import get_db
from routers.controls.repository_scope import (
    require_repository_in_app,
    require_repository_in_app_or_new,
)

# Set up logging
logger = logging.getLogger(__name__)

repositories_router = APIRouter()

# Debug log when router is loaded
logger.info("Repositories router loaded successfully")


REPOSITORY_IN_APP = Depends(require_repository_in_app)
# Also listed ahead of a slot: who may not make the request must not wait for one.
_require_editor = require_min_role("editor")
EDITOR_BEFORE_SLOT = Depends(_require_editor)


# ==================== REPOSITORY MANAGEMENT ====================

@repositories_router.post(
    "/import",
    summary="Import Repository",
    tags=["Repositories", "Export/Import"],
    response_model=ImportResponseSchema,
    status_code=status.HTTP_201_CREATED,
)
async def import_repository(
    app_id: int,
    file: Annotated[UploadFile, File(...)],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    db: Annotated[Session, Depends(get_db)],
    role: Annotated[AppRole, Depends(require_min_role("administrator"))],
    conflict_mode: Annotated[ConflictMode, Query()] = ConflictMode.FAIL,
    new_name: Annotated[Optional[str], Query()] = None,
    selected_embedding_service_id: Annotated[Optional[int], Query()] = None,
):
    """Import Repository from JSON file.

    Note: Imports repository STRUCTURE only (no files).
    Upload documents after import.
    """
    try:
        content = await file.read()
        file_data = json.loads(content)
        export_data = RepositoryExportFileSchema(**file_data)

        import_service = RepositoryImportService(db)
        import_service.validate_import(export_data, app_id)

        summary = import_service.import_repository(
            export_data,
            app_id,
            conflict_mode,
            new_name,
            selected_embedding_service_id=(
                selected_embedding_service_id
            ),
        )

        return ImportResponseSchema(
            success=True,
            message=(
                f"Repository '{summary.component_name}' "
                f"imported successfully"
            ),
            summary=summary,
        )
    except HTTPException:
        raise
    except ValueError as e:
        if "already exists" in str(e):
            raise HTTPException(
                status.HTTP_409_CONFLICT, str(e)
            )
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, str(e)
        )
    except Exception as e:
        logger.error(
            f"Import error: {str(e)}", exc_info=True
        )
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "Import failed",
        )


@repositories_router.get("/", 
                         summary="List repositories",
                         tags=["Repositories"],
                         response_model=List[RepositoryListItemSchema])
async def list_repositories(
    app_id: int,
    db: Annotated[Session, Depends(get_db)],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
):
    """
    List all repositories for a specific app.
    """
    user_id = int(auth_context.identity.id)
    
    logger.info(f"List repositories called for app_id: {app_id}, user_id: {user_id}")
    
    # Use RepositoryService for business logic
    return RepositoryService.get_repositories_list(app_id, db)


@repositories_router.get("/{repository_id}", dependencies=[Depends(require_repository_in_app_or_new)],
                        summary="Get repository details",
                        tags=["Repositories"],
                        response_model=RepositoryDetailSchema)
async def get_repository(
    app_id: int,
    repository_id: int,
    db: Annotated[Session, Depends(get_db)],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
):
    """
    Get detailed information about a specific repository including its resources.
    """
    
    # Use RepositoryService for business logic
    return RepositoryService.get_repository_detail(app_id, repository_id, db)


@repositories_router.post("/",
                         summary="Create repository",
                         tags=["Repositories"],
                         response_model=RepositoryDetailSchema,
                         status_code=status.HTTP_201_CREATED)
async def create_repository(
    app_id: int,
    repo_data: CreateRepositorySchema,
    db: Annotated[Session, Depends(get_db)],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("editor"))],
):
    """
    Create a new repository.
    """
    try:
        repo = RepositoryService.create_repository_router(app_id, repo_data, db)
        return RepositoryService.get_repository_detail(app_id, repo.repository_id, db)
    except HTTPException:
        raise
    except ValidationError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))
    except Exception as e:
        logger.error(f"Error creating repository: {str(e)}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@repositories_router.put("/{repository_id}", dependencies=[REPOSITORY_IN_APP],
                         summary="Update repository",
                         tags=["Repositories"],
                         response_model=RepositoryDetailSchema)
async def update_repository(
    app_id: int,
    repository_id: int,
    repo_data: UpdateRepositorySchema,
    db: Annotated[Session, Depends(get_db)],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("editor"))],
):
    """
    Update an existing repository. Note: vector_db_type cannot be changed after creation.
    """
    try:
        repo = RepositoryService.update_repository_router(app_id, repository_id, repo_data, db)
        return RepositoryService.get_repository_detail(app_id, repo.repository_id, db)
    except HTTPException:
        raise
    except ValidationError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))
    except Exception as e:
        logger.error(f"Error updating repository: {str(e)}", exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))


@repositories_router.delete("/{repository_id}", dependencies=[REPOSITORY_IN_APP],
                           summary="Delete repository",
                           tags=["Repositories"])
def delete_repository(
    app_id: int,
    repository_id: int,
    db: Annotated[Session, Depends(get_db)],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("editor"))],
):
    """
    Delete a repository and all its resources.
    """

    if not RepositoryService.delete_repository_router(repository_id, db):
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to delete repository")
    
    return {"message": "Repository deleted successfully"}


@repositories_router.post(
    "/{repository_id}/export", dependencies=[REPOSITORY_IN_APP],
    summary="Export Repository",
    tags=["Repositories", "Export/Import"],
    status_code=status.HTTP_200_OK,
)
async def export_repository(
    app_id: int,
    repository_id: int,
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    db: Annotated[Session, Depends(get_db)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
    include_dependencies: Annotated[bool, Query(description="Bundle silo and its dependencies")] = True,
):
    """Export Repository configuration to JSON file.

    Note: Exports repository STRUCTURE only (no files).
    Files must be re-uploaded after import.
    """
    try:
        export_service = RepositoryExportService(db)
        export_data = export_service.export_repository(
            repository_id,
            app_id,
            getattr(auth_context, "user_id", None),
            include_dependencies,
        )

        filename = (
            f"{export_data.repository.name.replace(' ', '_')}"
            f"_repository.json"
        )

        return JSONResponse(
            content=export_data.model_dump(mode="json"),
            headers={
                "Content-Disposition": (
                    f'attachment; filename="{filename}"'
                )
            },
        )
    except ValueError as e:
        logger.warning(f"Export failed: {str(e)}")
        if "not found" in str(e):
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, str(e)
            )
        else:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, str(e)
            )
    except Exception as e:
        logger.error(
            f"Export error: {str(e)}", exc_info=True
        )
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "Export failed",
        )


# ==================== RESOURCE MANAGEMENT ====================

@repositories_router.post("/{repository_id}/resources",
                         dependencies=[REPOSITORY_IN_APP, EDITOR_BEFORE_SLOT, UPLOAD_SLOT],
                         summary="Upload resources",
                         tags=["Resources"])
def upload_resources(
    app_id: int,
    repository_id: int,
    files: Annotated[List[UploadFile], File(...)],
    db: Annotated[Session, Depends(get_db)],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(_require_editor)],
    folder_id: Annotated[Optional[int], Form()] = None,
):
    """
    Upload multiple resources to a repository.
    Optionally specify a folder_id to upload files to a specific folder.
    """
    user_id = int(auth_context.identity.id)
    
    logger.info(f"Upload resources endpoint called - app_id: {app_id}, repository_id: {repository_id}, files_count: {len(files)}, folder_id: {folder_id} (type: {type(folder_id)}), user_id: {user_id}")
    
    # Use ResourceService to handle the business logic
    result = ResourceService.upload_resources_to_repository(
        app_id=app_id,
        repository_id=repository_id,
        files=files,
        db=db,
        folder_id=folder_id
    )
    
    return result


@repositories_router.post("/{repository_id}/resources/{resource_id}/move", dependencies=[REPOSITORY_IN_APP],
                         summary="Move resource to different folder",
                         tags=["Resources"])
def move_resource(
    app_id: int,
    repository_id: int,
    resource_id: int,
    db: Annotated[Session, Depends(get_db)],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("editor"))],
    new_folder_id: Annotated[Optional[int], Form()] = None,
):
    """
    Move a resource to a different folder within the same repository.
    """
    user_id = int(auth_context.identity.id)
    
    logger.info(f"Move resource endpoint called - app_id: {app_id}, repository_id: {repository_id}, resource_id: {resource_id}, new_folder_id: {new_folder_id}, user_id: {user_id}")
    
    # Use ResourceService to handle the business logic
    result = ResourceService.move_resource_to_folder(
        resource_id=resource_id,
        repository_id=repository_id,
        new_folder_id=new_folder_id,
        db=db
    )
    
    return result


@repositories_router.delete("/{repository_id}/resources/{resource_id}",
                           dependencies=[REPOSITORY_IN_APP, EDITOR_BEFORE_SLOT, DELETE_SLOT],
                           summary="Delete resource",
                           tags=["Resources"])
def delete_resource(
    app_id: int,
    repository_id: int,
    resource_id: int,
    db: Annotated[Session, Depends(get_db)],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(_require_editor)],
):
    """
    Delete a specific resource from a repository.
    """
    user_id = int(auth_context.identity.id)
    
    logger.info(f"Delete resource endpoint called - app_id: {app_id}, repository_id: {repository_id}, resource_id: {resource_id}, user_id: {user_id}")
    
    # Use ResourceService to handle the business logic
    result = ResourceService.delete_resource_from_repository(
        app_id=app_id,
        repository_id=repository_id,
        resource_id=resource_id,
        db=db
    )
    
    return result


@repositories_router.get("/{repository_id}/resources/{resource_id}/download", dependencies=[REPOSITORY_IN_APP],
                        summary="Download resource",
                        tags=["Resources"])
async def download_resource(
    app_id: int,
    repository_id: int,
    resource_id: int,
    db: Annotated[Session, Depends(get_db)],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
):
    """
    Download a specific resource from a repository.
    """
    user_id = int(auth_context.identity.id)
    
    logger.info(f"Download resource endpoint called - app_id: {app_id}, repository_id: {repository_id}, resource_id: {resource_id}, user_id: {user_id}")
    
    # Use ResourceService to handle the business logic
    file_path, filename = ResourceService.download_resource_from_repository(
        app_id=app_id,
        repository_id=repository_id,
        resource_id=resource_id,
        user_id=user_id,
        db=db
    )
    
    # Return file for download
    from fastapi.responses import FileResponse
    return FileResponse(
        path=file_path,
        filename=filename,
        media_type='application/octet-stream'
    )


# ==================== MEDIA MANAGEMENT ====================
@repositories_router.post("/{repository_id}/media", dependencies=[REPOSITORY_IN_APP], response_model=MediaUploadResponse, responses={500: {"description": "Internal server error"}})
async def upload_media(
    app_id: int,
    repository_id: int,
    background_tasks: BackgroundTasks,
    files: Annotated[List[UploadFile], File(...)],
    db: Annotated[Session, Depends(get_db)],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("editor"))],
    folder_id: Annotated[Optional[int], Form()] = None,
    forced_language: Annotated[Optional[str], Form()] = None,
    chunk_min_duration: Annotated[Optional[int], Form()] = None,
    chunk_max_duration: Annotated[Optional[int], Form()] = None,
    chunk_overlap: Annotated[Optional[int], Form()] = None,
):
    """
    Upload video/audio files for transcription and indexing.
    AI services (transcription, video analysis) are configured at repository level.

    Supported formats:
    - Video: mp4, mov, avi, mkv, webm, flv, wmv, mpeg, mpg
    - Audio: mp3, wav, m4a, aac, ogg, flac, wma

    Configuration:
    - forced_language: Force transcription language (e.g., 'es', 'en', 'fr'). Leave empty for auto-detect.
    - chunk_min_duration: Minimum chunk duration in seconds (default: 30)
    - chunk_max_duration: Maximum chunk duration in seconds (default: 120)
    - chunk_overlap: Overlap between chunks in seconds (default: 0, recommended: 5-10)
    """
    user_id = auth_context.identity.id
    logger.info(f"Upload media - app_id: {app_id}, repository_id: {repository_id}, user_id: {user_id}, files: {len(files)}")
    
    try:
        created_media, failed_files = await MediaService.upload_media_files(
            repository_id=repository_id,
            files=files,
            folder_id=folder_id,
            db=db,
            background_tasks=background_tasks,
            user_context=auth_context,
            forced_language=forced_language,
            chunk_min_duration=chunk_min_duration,
            chunk_max_duration=chunk_max_duration,
            chunk_overlap=chunk_overlap,
        )

        return MediaUploadResponse(
            message=f"Uploaded {len(created_media)} media file(s)",
            created_media=[MediaResponse(**m.__dict__) for m in created_media],
            failed_files=failed_files
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error uploading media: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@repositories_router.post("/{repository_id}/media/youtube", dependencies=[REPOSITORY_IN_APP], response_model=MediaResponse, responses={400: {"description": "Validation error"}, 500: {"description": "Internal server error"}})
async def add_youtube_video(
    app_id: int,
    background_tasks: BackgroundTasks,
    repository_id: int,
    url: Annotated[str, Form(...)],
    db: Annotated[Session, Depends(get_db)],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("editor"))],
    folder_id: Annotated[Optional[int], Form()] = None,
    forced_language: Annotated[Optional[str], Form()] = None,
    chunk_min_duration: Annotated[Optional[int], Form()] = None,
    chunk_max_duration: Annotated[Optional[int], Form()] = None,
    chunk_overlap: Annotated[Optional[int], Form()] = None,
):
    """
    Add YouTube video for transcription and indexing.
    AI services (transcription, video analysis) are configured at repository level.

    The video will be:
    1. Downloaded from YouTube
    2. Audio extracted and normalized
    3. Transcribed using Whisper
    4. Chunked into segments
    5. Indexed for RAG queries
    6. (If multimodal) Video analyzed with Video-LLM and visual descriptions merged

    Configuration:
    - forced_language: Force transcription language (e.g., 'es', 'en', 'fr'). Leave empty for auto-detect.
    - chunk_min_duration: Minimum chunk duration in seconds (default: 30)
    - chunk_max_duration: Maximum chunk duration in seconds (default: 120)
    - chunk_overlap: Overlap between chunks in seconds (default: 0, recommended: 5-10)
    """
    user_id = auth_context.identity.id
    logger.info(f"Add YouTube video - app_id: {app_id}, repository_id: {repository_id}, user_id: {user_id}, url: {url}")

    try:
        media = await MediaService.create_media_from_youtube(
            url=url,
            repository_id=repository_id,
            folder_id=folder_id,
            db=db,
            background_tasks=background_tasks,
            forced_language=forced_language,
            chunk_min_duration=chunk_min_duration,
            chunk_max_duration=chunk_max_duration,
            chunk_overlap=chunk_overlap,
        )

        return MediaResponse(**media.__dict__)
    except HTTPException:
        raise
    except ValueError as e:
        # Handle validation errors (invalid URL, duplicate)
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Error adding YouTube video: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@repositories_router.get("/{repository_id}/media", dependencies=[REPOSITORY_IN_APP], response_model=List[MediaResponse])
async def list_media(
    app_id: int,
    repository_id: int,
    db: Annotated[Session, Depends(get_db)],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
    folder_id: Annotated[Optional[int], Query()] = None,
):
    """List all media in repository"""
    media_list = MediaService.list_media(
        repository_id=repository_id,
        folder_id=folder_id,
        db=db,
    )
    return [MediaResponse(**{k: v for k, v in m.__dict__.items() if not k.startswith('_')}) for m in media_list]

@repositories_router.post("/{repository_id}/media/{media_id}/move", dependencies=[REPOSITORY_IN_APP],
                         summary="Move media to different folder",
                         tags=["Media"])
def move_media(
    app_id: int,
    repository_id: int,
    media_id: int,
    db: Annotated[Session, Depends(get_db)],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("editor"))],
    new_folder_id: Annotated[Optional[int], Form()] = None,
):
    """
    Move a resource to a different folder within the same repository.
    """
    user_id = int(auth_context.identity.id)

    logger.info(f"Move media endpoint called - app_id: {app_id}, repository_id: {repository_id}, media_id: {media_id}, new_folder_id: {new_folder_id}, user_id: {user_id}")

    # Use MediaService to handle the business logic
    result = MediaService.move_media_to_folder(
        app_id=app_id,
        media_id=media_id,
        repository_id=repository_id,
        new_folder_id=new_folder_id,
        db=db
    )
    
    return result

@repositories_router.get("/{repository_id}/media/{media_id}", dependencies=[REPOSITORY_IN_APP], response_model=MediaResponse, responses={404: {"description": "Media not found"}})
async def get_media_status(
    app_id: int,
    repository_id: int,
    media_id: int,
    db: Annotated[Session, Depends(get_db)],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
):
    return MediaService.get_repository_media(repository_id, media_id, db)

@repositories_router.delete("/{repository_id}/media/{media_id}",
                           dependencies=[REPOSITORY_IN_APP, EDITOR_BEFORE_SLOT, DELETE_SLOT])
def delete_media(
    app_id: int,
    repository_id: int,
    media_id: int,
    db: Annotated[Session, Depends(get_db)],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(_require_editor)],
):
    """
    Delete a media file and all derived data (chunks, transcripts, embeddings).
    """
    user_id = int(auth_context.identity.id)

    logger.info(f"Delete media endpoint called - app_id={app_id}, repository_id={repository_id}, media_id={media_id}, user_id={user_id}")

    result = MediaService.delete_media(
        app_id=app_id,
        repository_id=repository_id,
        media_id=media_id,
        db=db
    )

    return result

# ==================== REPOSITORY SEARCH ====================

@repositories_router.post("/{repository_id}/search", dependencies=[REPOSITORY_IN_APP],
                         summary="Search documents in repository",
                         tags=["Repositories", "Search"],
                         responses={409: {"description": "A service used by this resource was retired"}})
async def search_repository_documents(
    app_id: int,
    repository_id: int,
    search_query: RepositorySearchSchema,
    db: Annotated[Session, Depends(get_db)],
    auth_context: Annotated[AuthContext, Depends(get_current_user_oauth)],
    role: Annotated[AppRole, Depends(require_min_role("viewer"))],
):
    """
    Search for documents in a repository using semantic search with optional metadata filtering.
    This leverages the repository's associated silo for searching.
    """
    user_id = int(auth_context.identity.id)
    
    logger.info(f"Repository search request - app_id: {app_id}, repository_id: {repository_id}, user_id: {user_id}")
    logger.info(f"Search query: {search_query.query}, limit: {search_query.limit}, filter_metadata: {search_query.filter_metadata}")
    
    try:
        # Use RepositoryService to handle the search
        result = RepositoryService.search_repository_documents_router(
            repository_id=repository_id,
            query=search_query.query,
            filter_metadata=search_query.filter_metadata,
            limit=search_query.limit or 10,
            db=db
        )
        
        logger.info(f"Repository search completed - found {len(result.get('results', []))} results")
        return result
        
    except (HTTPException, ServiceRetiredError):
        raise
    except Exception as e:
        logger.error(f"Error searching repository {repository_id}: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error searching repository: {str(e)}"
        ) 