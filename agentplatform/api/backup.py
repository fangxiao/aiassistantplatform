"""备份管理 API(M51-5,仅 admin)。"""

from fastapi import APIRouter, Depends, HTTPException

from agentplatform.core.auth.dependencies import require_admin
from agentplatform.core.auth.model import User
from agentplatform.core.backup import service as backup_service

router = APIRouter(prefix="/admin/backup", tags=["backup"])


@router.get("")
async def list_backups(user: User = Depends(require_admin)) -> dict:
    return {"backups": backup_service.list_backups()}


@router.post("")
async def create_backup(user: User = Depends(require_admin)) -> dict:
    """触发备份(pg_dump+uploads→tar.gz);耗时 5-60s 视数据量。"""
    try:
        return await backup_service.create_backup()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"备份失败: {exc}") from exc
