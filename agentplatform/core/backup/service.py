"""平台备份子系统(M51-5/Octop backup 吸收)。

pg_dump 自定义格式(-Fc)+ uploads/kb 数据目录 → 单 tar 归档,
带版本化 manifest(JSON)描述引擎/时间/内容清单;保留策略修剪旧份。
恢复为人工 SOP(docs/deployment.md 备份节),不做在线恢复。
"""

import asyncio
import json
import logging
import subprocess
import tarfile
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from agentplatform.config import settings

log = logging.getLogger(__name__)

BACKUP_DIR = Path.home() / ".agentplatform" / "backups"


def _manifest_path(backup_id: str) -> Path:
    return BACKUP_DIR / f"{backup_id}.manifest.json"


def _archive_path(backup_id: str) -> Path:
    return BACKUP_DIR / f"{backup_id}.tar.gz"


def list_backups() -> list[dict]:
    """已存在的备份清单(按时间倒序)。"""
    if not BACKUP_DIR.exists():
        return []
    out = []
    for mf in sorted(BACKUP_DIR.glob("*.manifest.json"), reverse=True):
        try:
            out.append(json.loads(mf.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001 损坏清单跳过
            continue
    return out


async def create_backup(*, include_uploads: bool = True) -> dict:
    """创建备份:pg_dump(-Fc) + 可选数据目录 → tar.gz + manifest。"""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    backup_id = f"bk-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}-{int(time.time()) % 10000:04d}"

    from sqlalchemy.engine.url import make_url

    url = make_url(settings.database_url)
    db_file = BACKUP_DIR / f"{backup_id}.dump"

    dump_cmd = [
        "pg_dump",
        f"--host={url.host}",
        f"--port={url.port or 5432}",
        f"--username={url.username}",
        "--format=custom",
        f"--file={db_file}",
        url.database,
    ]
    env = {"PGPASSWORD": url.password or "", "PATH": "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"}
    try:
        proc = await asyncio.create_subprocess_exec(
            *dump_cmd,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        _, out = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"pg_dump 失败: {out.decode()[:300]}")
    except FileNotFoundError:
        # pg_dump 客户端不在(api 容器精简镜像):降级 SQLAlchemy 逻辑转储
        await _sql_dump_fallback(db_file)

    # 数据目录(uploads 含 kb 原始文档)
    data_root = Path.home() / ".agentplatform"
    archive = _archive_path(backup_id)
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(db_file, arcname=f"{backup_id}/database.dump")
        if include_uploads:
            uploads = data_root / "uploads"
            if uploads.exists():
                tar.add(uploads, arcname=f"{backup_id}/uploads")
    db_file.unlink(missing_ok=True)

    manifest = {
        "backup_id": backup_id,
        "created_at": datetime.now(UTC).isoformat(),
        "database_driver": "postgresql",
        "database_dump_format": "custom",
        "includes_uploads": include_uploads,
        "size_bytes": archive.stat().st_size,
        "platform_revision": _platform_revision(),
    }
    _manifest_path(backup_id).write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    _prune_old()
    return manifest


async def _sql_dump_fallback(target: Path) -> None:
    """pg_dump 缺失时的降级:逐表 SELECT→INSERT 语句(SQL 文本,.dump 后缀仍用)。

    适用小规模数据(<100MB);大规模建议宿主机/DB 容器直跑 pg_dump(SOP 见
    docs/deployment.md)。仅备份业务表(排除 alembic_version 之外的系统对象)。
    """
    from sqlalchemy import text

    from agentplatform.core.db.engine import SessionLocal

    lines = ["-- agentplatform fallback SQL dump (pg_dump unavailable)", "BEGIN;"]
    async with SessionLocal() as db:
        tables = [
            r[0]
            for r in (
                await db.execute(
                    text("SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename")
                )
            )
        ]
        for t in tables:
            rows = (await db.execute(text(f'SELECT * FROM "{t}"'))).mappings().all()
            for row in rows:
                cols = ", ".join(f'"{c}"' for c in row.keys())
                vals = ", ".join(_sql_literal(v) for v in row.values())
                lines.append(f'INSERT INTO "{t}" ({cols}) VALUES ({vals});')
    lines.append("COMMIT;")
    target.write_text("\n".join(lines), encoding="utf-8")


def _sql_literal(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    s = str(v)
    return "'" + s.replace("'", "''").replace("\\", "\\\\") + "'"


def _platform_revision() -> str:
    rev_file = Path(__file__).resolve().parent.parent.parent / "REVISION"
    return rev_file.read_text(encoding="utf-8").strip()[:12] if rev_file.exists() else "unknown"


def _prune_old(keep: int | None = None) -> int:
    """保留策略:仅留最近 N 份(默认 settings.backup_retention)。"""
    keep = keep or getattr(settings, "backup_retention", 5)
    manifests = sorted(BACKUP_DIR.glob("*.manifest.json"), reverse=True)
    removed = 0
    for mf in manifests[keep:]:
        bid = mf.stem.removesuffix(".manifest")
        try:
            mf.unlink()
            _archive_path(bid).unlink(missing_ok=True)
            removed += 1
        except Exception:  # noqa: BLE001
            pass
    return removed
