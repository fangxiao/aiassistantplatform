"""邮件触发定时任务(M51-9/Octop agently 吸收·骨架)。

用户配置 IMAP 邮箱(凭证 Fernet 加密存 preferences)→ 调度器周期轮询 →
新邮件触发助手会话(prompt 携带邮件摘要)。「never poll mail with the LLM」:
轮询是纯 IMAP,LLM 只在触发时介入。

骨架范围:轮询器(可 mock)+ 触发链(新邮件→agent 会话);真实 IMAP
联调待用户提供测试邮箱。与 scheduled_tasks 集成:kind=email_trigger 的
任务由 EmailPoller 驱动而非 cron 表达式。
"""

import asyncio
import email
import email.header
import imaplib
import logging
from datetime import UTC, datetime

from agentplatform.core.llm.crypto import decrypt as fernet_decrypt
from agentplatform.core.llm.crypto import encrypt as fernet_encrypt

log = logging.getLogger(__name__)

POLL_INTERVAL_S = 120  # 轮询周期(骨架默认;真实部署走 scheduler tick)
MAX_TRIGGER_PER_POLL = 3  # 单轮最多触发数(防邮件轰炸)


def store_imap_credential(preferences: dict, host: str, user: str, password: str) -> dict:
    """IMAP 凭证加密入 preferences(返回更新后的 preferences,调用方落库)。"""
    prefs = dict(preferences or {})
    prefs["email_trigger"] = {
        "host": host,
        "user": user,
        "password_enc": fernet_encrypt(password),
        "enabled": True,
    }
    return prefs


def load_credential(preferences: dict | None) -> dict | None:
    cfg = (preferences or {}).get("email_trigger") or {}
    if not cfg.get("host") or not cfg.get("password_enc"):
        return None
    try:
        return {"host": cfg["host"], "user": cfg.get("user", ""), "password": fernet_decrypt(cfg["password_enc"])}
    except Exception:  # noqa: BLE001 解密失败视为未配置
        return None


def decode_header(raw) -> str:
    parts = email.header.decode_header(raw or "")
    return "".join(
        (s.decode(enc or "utf-8") if isinstance(s, bytes) else s) for s, enc in parts
    )


def fetch_new_emails(cred: dict, since_uid: int) -> list[dict]:
    """拉取 uid > since_uid 的邮件(阻塞 IMAP;调用方 to_thread 包装)。

    返回 [{uid, subject, from, body_head}];异常上抛由调用方记日志。
    """
    conn = imaplib.IMAP4_SSL(cred["host"])
    try:
        conn.login(cred["user"], cred["password"])
        conn.select("INBOX")
        _, data = conn.uid("SEARCH", None, f"UID {since_uid + 1}:*")
        uids = [int(u) for u in (data[0] or b"").split() if int(u) > since_uid]
        out = []
        for uid in uids[:MAX_TRIGGER_PER_POLL]:
            _, msg_data = conn.uid("FETCH", str(uid), "(RFC822.HEADER)")
            raw = msg_data[0][1] if msg_data and msg_data[0] else b""
            msg = email.message_from_bytes(raw)
            out.append({
                "uid": uid,
                "subject": decode_header(msg.get("Subject")),
                "from": decode_header(msg.get("From")),
                "body_head": "",  # 骨架:仅头部;正文 FETCH 留真实联调
            })
        return out
    finally:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001
            pass


async def poll_and_trigger(db, user, plugin_id=None) -> int:
    """一轮轮询:新邮件→agent 会话触发。返回触发数(供测试断言)。"""
    cred = load_credential(user.preferences)
    if cred is None:
        return 0
    prefs = user.preferences or {}
    last_uid = int(prefs.get("email_trigger", {}).get("last_uid") or 0)
    try:
        mails = await asyncio.to_thread(fetch_new_emails, cred, last_uid)
    except Exception as exc:  # noqa: BLE001 IMAP 网络失败仅日志
        log.warning("email_trigger 轮询失败 user=%s: %s", user.id, exc)
        return 0
    if not mails:
        return 0

    from agentplatform.core.chat.service import agent_stream_for_session
    from agentplatform.core.session.model import Session

    triggered = 0
    for m in mails:
        sess = Session(user_id=user.id, plugin_id=plugin_id, title=f"📧 {m['subject'][:30]}")
        db.add(sess)
        await db.commit()
        prompt = (
            f"你收到一封新邮件,请按用户偏好处理(摘要/提取行动项/回复草稿):\n"
            f"主题:{m['subject']}\n发件人:{m['from']}\n正文:(骨架仅头部,真实联调补 FETCH body)"
        )
        parts = []
        try:
            async for ev in agent_stream_for_session(db, sess.id, prompt):
                if ev.type == "delta" and ev.text:
                    parts.append(ev.text)
        except Exception as exc:  # noqa: BLE001 单邮件失败不阻断
            log.warning("email_trigger 会话失败 uid=%s: %s", m["uid"], exc)
        triggered += 1

    # 记水位
    new_prefs = dict(user.preferences or {})
    et = dict(new_prefs.get("email_trigger") or {})
    et["last_uid"] = mails[-1]["uid"]
    new_prefs["email_trigger"] = et
    user.preferences = new_prefs
    await db.commit()
    return triggered
