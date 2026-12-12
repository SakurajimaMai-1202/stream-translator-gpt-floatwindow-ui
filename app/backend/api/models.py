import asyncio

from fastapi import APIRouter, HTTPException
from typing import Literal
from pydantic import BaseModel, Field, field_validator
from pathlib import Path
import os

from backend.core.model_download_manager import LegacyDownloadActiveError, get_model_download_manager
from backend.core.runtime_profiles import get_asr_capabilities
from backend.api.config import get_config_manager
from backend.core.portable_paths import get_app_root
from backend.models.model_download import (
    DownloadedModelListResponse,
    ModelActionResponse,
    ModelDownloadTask,
    ModelDownloadTaskListResponse,
    ModelStorageInfo,
    ModelStorageInfoResponse,
    StartModelDownloadRequest,
    StartModelDownloadResponse,
)

router = APIRouter(prefix="/models", tags=["models"])


class ModelStorageValidateRequest(BaseModel):
    storage_path: str


@router.post("/download", response_model=StartModelDownloadResponse)
async def start_model_download(request: StartModelDownloadRequest):
    """啟動模型下載任務"""
    try:
        manager = get_model_download_manager()
        config = await asyncio.to_thread(lambda: get_config_manager().get_config())
        runtime_profile = config.get('runtime', {}).get('profile')
        capabilities = await asyncio.to_thread(get_asr_capabilities, runtime_profile, request.compute_backend)
        if request.engine not in capabilities.local_asr_engines:
            raise HTTPException(
                status_code=400,
                detail=f'{request.engine} is not supported by {request.compute_backend.upper()} ASR '
                       f'in the {capabilities.profile} runtime.',
            )

        task_id = await manager.start_download(request.engine, request.model_id, request.compute_backend)
        return StartModelDownloadResponse(
            success=True,
            task_id=task_id,
            message="模型下載任務已啟動",
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/tasks", response_model=ModelDownloadTaskListResponse)
async def list_model_download_tasks():
    """取得模型下載任務列表"""
    manager = get_model_download_manager()
    return ModelDownloadTaskListResponse(success=True, tasks=manager.list_tasks())


@router.get("/tasks/{task_id}", response_model=ModelDownloadTask)
async def get_model_download_task(task_id: str):
    """取得單一模型下載任務"""
    manager = get_model_download_manager()
    task = manager.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


@router.post("/tasks/{task_id}/cancel", response_model=ModelDownloadTask)
async def cancel_model_download_task(task_id: str):
    try:
        return get_model_download_manager().cancel(task_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Task not found") from exc


@router.get("/list", response_model=DownloadedModelListResponse)
async def list_downloaded_models():
    """列出已下載模型"""
    manager = get_model_download_manager()
    models = await asyncio.to_thread(manager.list_downloaded_models)
    return DownloadedModelListResponse(success=True, models=models)


class LegacyDeleteRequest(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=50)

    @field_validator("ids")
    @classmethod
    def unique_ids(cls, ids: list[str]) -> list[str]:
        if len(set(ids)) != len(ids):
            raise ValueError("模型 ID 不可重複")
        return ids


class LegacyModel(BaseModel):
    id: str
    label: str
    kind: Literal["hf", "sherpa", "archive", "retry"]
    size_bytes: int | None
    manual_only: bool


class LegacyListResponse(BaseModel):
    models: list[LegacyModel]


class LegacyDeleteResult(BaseModel):
    id: str
    status: Literal["deleted", "not_found", "error"]
    message: str | None = None


class LegacyDeleteResponse(BaseModel):
    results: list[LegacyDeleteResult]


@router.get("/legacy", response_model=LegacyListResponse)
async def list_legacy_models():
    models = await asyncio.to_thread(get_model_download_manager().list_legacy_models)
    return {"models": models}


@router.post("/legacy/delete", response_model=LegacyDeleteResponse, response_model_exclude_none=True)
async def delete_legacy_models(request: LegacyDeleteRequest):
    try:
        results = await asyncio.to_thread(get_model_download_manager().delete_legacy_models, request.ids)
    except LegacyDownloadActiveError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"results": results}


@router.get("/storage", response_model=ModelStorageInfoResponse)
async def get_model_storage():
    manager = get_model_download_manager()
    storage = await asyncio.to_thread(manager.get_storage_info)
    return ModelStorageInfoResponse(storage=ModelStorageInfo(**storage))


@router.post("/storage/validate")
async def validate_model_storage(request: ModelStorageValidateRequest):
    return await asyncio.to_thread(_validate_model_storage, request.storage_path)


def _validate_model_storage(storage_path: str):
    raw = str(storage_path or "").strip()
    path = Path(os.path.expandvars(os.path.expanduser(raw)))
    if not path.is_absolute():
        path = get_app_root() / path
    path = path.resolve()
    if not path.is_dir():
        raise HTTPException(status_code=400, detail=f"ASR 模型根目錄不存在: {path}")
    recognized = [name for name in ("hub", "modelscope", "sherpa-onnx") if (path / name).is_dir()]
    if not recognized:
        raise HTTPException(
            status_code=400,
            detail="ASR 模型根目錄中找不到 hub、modelscope 或 sherpa-onnx 子目錄",
        )
    return {"success": True, "path": str(path), "recognized": recognized}


@router.post("/storage/open", response_model=ModelActionResponse)
async def open_model_storage():
    try:
        path = await asyncio.to_thread(get_model_download_manager().open_storage_folder)
        return ModelActionResponse(message=f"已開啟模型資料夾: {path}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/{engine}/{model_id:path}", response_model=ModelActionResponse)
async def delete_model(engine: str, model_id: str, compute_backend: str = "gpu"):
    try:
        if compute_backend not in {"gpu", "cpu"}:
            raise ValueError(f"不支援的 compute backend: {compute_backend}")
        await asyncio.to_thread(get_model_download_manager().delete_model, engine, model_id, compute_backend)  # type: ignore[arg-type]
        return ModelActionResponse(message=f"已刪除模型: {model_id}")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
