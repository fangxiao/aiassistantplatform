"""工具守卫规则管理 API(M46/设计 031;仅 admin)。"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.agent import tool_guard
from agentplatform.core.auth.dependencies import require_admin
from agentplatform.core.auth.model import User
from agentplatform.core.db.session import get_session as get_db_session

router = APIRouter(prefix="/tool-guard", tags=["tool-guard"])


class RulesIn(BaseModel):
    yaml_text: str


@router.get("/rules")
async def get_rules(user: User = Depends(require_admin)) -> dict:
    """当前规则原文(前端/CLI 编辑用)。"""
    if not tool_guard.RULES_PATH.exists():
        tool_guard._load_rules()  # 首访播种默认
    return {"yaml_text": tool_guard.RULES_PATH.read_text(encoding="utf-8")}


@router.put("/rules")
async def put_rules(
    payload: RulesIn,
    user: User = Depends(require_admin),
) -> dict:
    """保存规则(校验失败 400 不落盘)。"""
    errors = tool_guard.save_rules(payload.yaml_text)
    if errors:
        raise HTTPException(status_code=400, detail={"code": "invalid_rules", "errors": errors})
    return {"ok": True}


@router.post("/rules/reset")
async def reset_rules(user: User = Depends(require_admin)) -> dict:
    tool_guard.reset_rules()
    return {"ok": True}
