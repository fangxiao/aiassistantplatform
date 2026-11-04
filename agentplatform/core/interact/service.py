"""交互服务(设计 003 v2.0 §9 / 004 §interact_events)。

处理 WebUI 提交的交互操作与轻反馈事件,记录审计日志并分发到对应 handler。
"""

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.interact.errors import InteractError
from agentplatform.core.interact.model import InteractEvent, InteractKind
from agentplatform.core.message.service import save_assistant_message, save_user_message


async def handle_interaction(
    session: AsyncSession,
    *,
    session_id: uuid.UUID,
    block_id: str,
    action: str,
    args: dict[str, Any] | None = None,
    value: Any = None,
) -> list[dict[str, Any]]:
    """处理用户在 ContentBlock 上的交互提交。

    1. 记录 interact_events 审计表
    2. 执行 action 逻辑 (内置/插件分发)
    3. 若产生续接 blocks,保存落库并返回给前端
    """
    if not action:
        raise InteractError("action 不能为空", code="invalid_action", status_code=400)

    # 1. 记录审计事件
    event = InteractEvent(
        session_id=session_id,
        block_id=block_id,
        kind=InteractKind.interact,
        action=action,
        value={"args": args, "value": value} if args is not None else value,
    )
    session.add(event)

    # 2. Action 分发处理
    # 对于通用确认/表单提交等动作生成响应 ContentBlock
    response_blocks: list[dict[str, Any]] = []
    # H2-2:guard/http_action 分支的回填消息文本(含工具产出);非 HITL 分支为 None
    _hitl_feedback: str | None = None

    # M17 P1:写操作确认回填(http_action:<confirm_id> → 执行/取消挂起的请求)
    if action.startswith("guard:"):
        # M46/设计 031:通用守卫审批回填(与 http_action 同形,任意工具 approval)
        # H2-2(设计 042):工具真实产出注入回填消息,模型基于结果续跑
        from agentplatform.core.agent import tool_guard

        confirm_id = action.split(":", 1)[1]
        approved = bool(value.get("confirmed") if isinstance(value, dict) else value)
        outcome = await tool_guard.confirm_and_run(confirm_id, approved, db=session)
        import json as _json

        try:
            data = _json.loads(outcome)
        except Exception:  # noqa: BLE001
            data = {"ok": False, "error": outcome[:200]}
        if data.get("cancelled"):
            text = "🚫 **工具调用已取消(安全审批)**"
            feedback = f"【工具审批】{action}: 取消(用户拒绝了该工具调用,请勿继续执行该操作并向用户说明)"
        elif data.get("ok") is False:
            text = f"⚠️ **工具执行失败**: {data.get('error', '未知')}"
            feedback = f"【工具审批】{action}: 确认执行,但工具执行失败: {data.get('error', '未知')}"
        else:
            body = str(outcome)[:600]
            text = f"✅ **工具已确认执行**(结果已注入会话)\n\n```\n{body}\n```"
            feedback = (
                f"【工具审批】{action}: 确认执行成功,工具返回结果如下,请基于该结果继续完成回答:\n"
                f"{str(outcome)[:4000]}"
            )
        response_blocks.append({"type": "markdown", "data": {"text": text}})
        _hitl_feedback = feedback

    elif action.startswith("http_action:"):
        from agentplatform.core.agent.http_action import confirm_and_run

        confirm_id = action.split(":", 1)[1]
        approved = bool(value.get("confirmed") if isinstance(value, dict) else value)
        outcome = await confirm_and_run(confirm_id, approved)
        import json as _json

        try:
            data = _json.loads(outcome)
        except Exception:  # noqa: BLE001
            data = {"ok": False, "error": outcome[:200]}
        if data.get("cancelled"):
            text = f"🚫 **写操作已取消**"
            feedback = f"【工具审批】{action}: 取消(用户取消了该写操作,请勿继续执行并向用户说明)"
        elif data.get("ok"):
            body = str(data.get("body") or "")[:600]
            text = f"✅ **写操作已执行**(HTTP {data.get('status')})\n\n```\n{body}\n```"
            feedback = (
                f"【工具审批】{action}: 确认执行成功(HTTP {data.get('status')}),返回内容如下,请基于该结果继续完成回答:\n"
                f"{str(data.get('body') or '')[:4000]}"
            )
        else:
            text = f"⚠️ **写操作执行失败**: {data.get('error', '未知错误')}"
            feedback = f"【工具审批】{action}: 确认执行,但写操作失败: {data.get('error', '未知错误')}"
        response_blocks.append({"type": "markdown", "data": {"text": text}})
        _hitl_feedback = feedback

    elif action.endswith("confirm") or action == "input.confirm":
        confirmed = bool(value.get("confirmed") if isinstance(value, dict) else value)
        status_text = "已确认操作" if confirmed else "已取消操作"
        # 打磨(控件发挥):确认结果落为用户消息,agent 下一轮可见并据此续跑
        await save_user_message(
            session, session_id, f"【交互确认】{action}: {'确认' if confirmed else '取消'}"
        )
        response_blocks.append({
            "type": "markdown",
            "data": {"text": f"✅ **{status_text}**(已告知助手,可继续对话)**"},
        })
    elif (
        action.endswith("form_submit")
        or action == "input.form"
        # 表单提交以 value 结构为准(fields 数组),自定义 action 名(如
        # "study_intake_submit")同样走表单分支——此前仅按命名约定匹配,
        # 不命中时落 fallback:表单值被静默丢弃且前端不触发续跑,表现为"提交后无响应"
        or (isinstance(value, dict) and isinstance(value.get("fields"), list))
    ):
        # 打磨(控件发挥):表单提交值渲染为表格回执 + 落用户消息,agent 基于值续跑
        fields = value.get("fields") if isinstance(value, dict) else None
        if isinstance(fields, list) and fields:
            lines = ["| 字段 | 值 |", "|---|---|"]
            for f in fields:
                if isinstance(f, dict):
                    lines.append(f"| {f.get('label') or f.get('id') or '?'} | {f.get('value', '')} |")
            rows_md = "\n".join(lines)
            kv = "; ".join(
                f"{f.get('id') or f.get('label')}={f.get('value')}"
                for f in fields if isinstance(f, dict)
            )
        else:
            kv = str(value)[:500]
            rows_md = f"`{kv}`"
        await save_user_message(session, session_id, f"【表单提交】{action}: {kv}")
        response_blocks.append({
            "type": "markdown",
            "data": {"text": f"✅ **表单已提交**(已传给助手,可继续对话)\n\n{rows_md}"},
        })
    else:
        # 通用 fallback 响应
        response_blocks.append({
            "type": "markdown",
            "data": {"text": f"已接收交互指令: `{action}`"},
        })

    # 3. 持久化回执与回填(H2-2 顺序修正):HITL 类先落 assistant 回执卡片,
    # 再落含工具产出的 user 回填消息(created_at 后移 1ms 保证位居历史最末,
    # /continue 取最后一条 user 即本轮输入);其余分支维持原顺序(user 先落)。
    if response_blocks:
        await save_assistant_message(session, session_id, response_blocks)
    if _hitl_feedback is not None:
        from datetime import UTC, datetime, timedelta

        u_msg = await save_user_message(session, session_id, _hitl_feedback)
        u_msg.created_at = datetime.now(UTC) + timedelta(milliseconds=1)

    await session.commit()
    return response_blocks


async def record_event(
    session: AsyncSession,
    *,
    session_id: uuid.UUID,
    kind_str: str,
    block_id: str | None = None,
    value: Any = None,
) -> None:
    """记录轻反馈事件(如 thumbs, regenerate)。"""
    try:
        kind = InteractKind(kind_str)
    except ValueError:
        kind = InteractKind.interact

    event = InteractEvent(
        session_id=session_id,
        block_id=block_id or "global",
        kind=kind,
        action=None,
        value=value,
    )
    session.add(event)
    await session.commit()
