import io
import tarfile
from pathlib import Path

from fastapi import APIRouter, Depends
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from agentplatform.core.db.session import get_session

router = APIRouter(prefix="/specs", tags=["specs"])


class SpecsResponse(BaseModel):
    version: str
    template_agents_md: str


@router.get("/capabilities")
async def get_capabilities(db: AsyncSession = Depends(get_session)) -> dict:
    """获取平台共享能力全景清单 (Skill / Tool + 22 种 ContentBlock 控件)。

    M26:注入 use_count 热度(web 注册表徽标 + CLI registry 表格同源);
    计数为聚合读,不涉敏感数据(端点开放供远程 CLI)。
    """
    from agentplatform.core.registry.capabilities import (
        get_capabilities_manifest,
        usage_by_id,
    )

    return get_capabilities_manifest(await usage_by_id(db))


@router.get("/agents-md", response_model=SpecsResponse)
async def get_latest_specs() -> SpecsResponse:
    """获取平台最新版本的 AGENTS.md / CLAUDE.md 规范模版。"""
    from agentplatform.cli.main import TEMPLATE_AGENTS_MD

    return SpecsResponse(
        version="0.3.0",
        template_agents_md=TEMPLATE_AGENTS_MD,
    )


@router.get("/package.tar.gz")
async def download_package() -> Response:
    """直接将当前平台服务端的最新代码打包为 tar.gz 提供下载安装(支持本地/测试阶段零 GitHub 依赖拉取)。"""
    root = Path(__file__).resolve().parent.parent.parent
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for p in root.rglob("*"):
            if any(
                part.startswith(".")
                or part in ("__pycache__", "node_modules", "dist", "build", "web", "docs")
                for part in p.parts
            ):
                continue
            if p.is_file():
                rel = p.relative_to(root)
                tar.add(p, arcname=str(rel))
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/gzip",
        headers={
            "Content-Disposition": "attachment; filename=agentplatform.tar.gz",
            # CF 按扩展名缓存 .gz(max-age=14400)导致远程 update 拿到旧包
            # (20261003 实证同 URL 多体积变体)——origin 明示禁缓存
            "Cache-Control": "no-store",
            # 部署水位(T18.21):CLI 比对此值判断本地包是否落后,避免
            # "平台热更已生效但本地 CLI 未同步"被误判为缺陷未修(今日三次)
            "X-Agentplatform-Rev": _deployed_rev(),
        },
    )


def _deployed_rev() -> str:
    """当前部署水位:REVISION 文件(镜像构建/热更时写入)> 环境变量 > 'unknown'。"""
    import os

    rev_file = Path(__file__).resolve().parent.parent.parent / "REVISION"
    if rev_file.exists():
        return rev_file.read_text(encoding="utf-8").strip()[:12]
    return os.environ.get("AGENTPLATFORM_REV", "unknown")[:12]


@router.get("/revision")
async def deployed_revision() -> dict:
    """部署水位查询(轻量):CLI 启动时 HEAD 比对,不一致提示 agentplatform update。"""
    return {"rev": _deployed_rev()}


def _markdown_to_html(md_text: str) -> str:
    """零依赖服务端 Markdown -> HTML 渲染器（标题、引用、列表、表格、代码块、分割线、行内语法）。"""
    import html
    import re

    def inline(s: str) -> str:
        t = html.escape(s)
        t = re.sub(r"`([^`]+)`", r"<code>\1</code>", t)
        t = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", t)
        t = re.sub(
            r"\[([^\]]+)\]\((https?://[^)]+)\)",
            r'<a href="\2" target="_blank" rel="noopener">\1</a>',
            t,
        )
        return t

    lines = md_text.splitlines()
    out: list[str] = []
    in_code = False
    code_buf: list[str] = []
    in_ul = False
    in_ol = False
    in_table = False
    table_rows: list[str] = []

    def flush_lists() -> None:
        nonlocal in_ul, in_ol
        if in_ul:
            out.append("</ul>")
            in_ul = False
        if in_ol:
            out.append("</ol>")
            in_ol = False

    def flush_table() -> None:
        nonlocal in_table, table_rows
        if not in_table:
            return
        rows_html: list[str] = []
        for idx, r in enumerate(table_rows):
            cells = [c.strip() for c in r.strip().strip("|").split("|")]
            if idx == 1 and all(re.match(r"^:?-{3,}:?$", c) for c in cells):
                continue
            tag = "th" if idx == 0 else "td"
            rows_html.append("<tr>" + "".join(f"<{tag}>{inline(c)}</{tag}>" for c in cells) + "</tr>")
        out.append("<table>" + "".join(rows_html) + "</table>")
        in_table = False
        table_rows = []

    for line in lines:
        if line.startswith("```"):
            flush_lists()
            flush_table()
            if not in_code:
                in_code = True
                code_buf = []
            else:
                out.append('<pre class="code"><code>' + html.escape("\n".join(code_buf)) + "</code></pre>")
                in_code = False
            continue
        if in_code:
            code_buf.append(line)
            continue

        stripped = line.strip()
        if stripped.startswith("|") and stripped.endswith("|"):
            flush_lists()
            in_table = True
            table_rows.append(stripped)
            continue
        flush_table()

        if not stripped:
            flush_lists()
            continue
        if re.match(r"^---+$", stripped):
            flush_lists()
            out.append("<hr />")
            continue
        m_h = re.match(r"^(#{1,4})\s+(.*)$", line)
        if m_h:
            flush_lists()
            lv = len(m_h.group(1))
            out.append(f"<h{lv}>{inline(m_h.group(2))}</h{lv}>")
            continue
        if re.match(r"^>\s?", line):
            flush_lists()
            out.append(f"<blockquote>{inline(re.sub(r'^>\s?', '', line))}</blockquote>")
            continue
        m_ul = re.match(r"^\s*[-*]\s+(.*)$", line)
        if m_ul:
            if in_ol:
                out.append("</ol>")
                in_ol = False
            if not in_ul:
                out.append("<ul>")
                in_ul = True
            out.append(f"<li>{inline(m_ul.group(1))}</li>")
            continue
        m_ol = re.match(r"^\s*\d+\.\s+(.*)$", line)
        if m_ol:
            if in_ul:
                out.append("</ul>")
                in_ul = False
            if not in_ol:
                out.append("<ol>")
                in_ol = True
            out.append(f"<li>{inline(m_ol.group(1))}</li>")
            continue
        flush_lists()
        out.append(f"<p>{inline(line)}</p>")

    if in_code:
        out.append('<pre class="code"><code>' + html.escape("\n".join(code_buf)) + "</code></pre>")
    flush_lists()
    flush_table()
    return "\n".join(out)


def _render_guide_html(md_text: str, rev: str) -> str:
    """将 Markdown 接入文档在服务端直接渲染为清爽的零依赖 HTML 页面。"""
    import html

    body_html = _markdown_to_html(md_text)
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>墨枢 AgentPlatform 开放平台接入指南</title>
<style>
  :root {{ --bg: #f8fafc; --card: #ffffff; --ink: #0f172a; --muted: #475569; --line: #e2e8f0; --accent: #2563eb; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; background: var(--bg); color: var(--ink); font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; line-height: 1.7; }}
  .topbar {{ position: sticky; top: 0; background: rgba(255,255,255,0.92); backdrop-filter: blur(8px); border-bottom: 1px solid var(--line); padding: 12px 20px; display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }}
  .brand {{ font-weight: 700; font-size: 15px; }}
  .meta {{ display: flex; align-items: center; gap: 10px; font-size: 13px; color: var(--muted); }}
  .btn {{ display: inline-block; padding: 5px 11px; border: 1px solid var(--line); border-radius: 6px; color: var(--ink); text-decoration: none; background: #fff; font-size: 12px; }}
  .btn:hover {{ border-color: var(--accent); color: var(--accent); }}
  main {{ max-width: 920px; margin: 24px auto 48px; padding: 0 16px; }}
  article {{ background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 28px 32px; box-shadow: 0 1px 2px rgba(15,23,42,0.04); }}
  h1, h2, h3, h4 {{ color: #0f172a; line-height: 1.35; margin: 1.4em 0 0.5em; }}
  h1 {{ margin-top: 0; font-size: 24px; border-bottom: 1px solid var(--line); padding-bottom: 12px; }}
  h2 {{ font-size: 18px; border-bottom: 1px solid #f1f5f9; padding-bottom: 6px; }}
  h3 {{ font-size: 15px; }}
  p {{ margin: 0.6em 0; color: #1e293b; }}
  ul, ol {{ margin: 0.5em 0 0.5em 1.4em; padding: 0; }}
  li {{ margin: 0.25em 0; }}
  blockquote {{ margin: 0.8em 0; padding: 10px 14px; border-left: 3px solid var(--accent); background: #eff6ff; color: #1e3a8a; border-radius: 0 6px 6px 0; }}
  code {{ background: #f1f5f9; padding: 1px 5px; border-radius: 4px; font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 0.9em; }}
  pre.code {{ background: #0f172a; color: #e2e8f0; padding: 14px 16px; border-radius: 8px; overflow-x: auto; font-size: 12.5px; line-height: 1.6; }}
  pre.code code {{ background: none; padding: 0; color: inherit; }}
  table {{ width: 100%; border-collapse: collapse; margin: 1em 0; font-size: 13px; }}
  th, td {{ border: 1px solid var(--line); padding: 8px 10px; text-align: left; vertical-align: top; }}
  th {{ background: #f8fafc; font-weight: 600; }}
  hr {{ border: none; border-top: 1px solid var(--line); margin: 1.6em 0; }}
  a {{ color: var(--accent); text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
  @media (max-width: 640px) {{ article {{ padding: 18px 16px; }} }}
</style>
</head>
<body>
  <div class="topbar">
    <div class="brand">墨枢 AgentPlatform · 开放平台接入指南</div>
    <div class="meta">
      <span>rev: <code>{html.escape(rev)}</code></span>
      <a class="btn" href="?format=md" target="_blank">纯 Markdown</a>
      <a class="btn" href="/docs" target="_blank">OpenAPI Swagger</a>
    </div>
  </div>
  <main>
    <article id="content">
{body_html}
    </article>
  </main>
</body>
</html>"""


@router.get("/integration-guide")
async def get_integration_guide(format: str = "html") -> Response:
    """开放平台接入指南(免登录):默认返回清爽 HTML 阅读页,format=md 返回纯 Markdown。"""
    guide_file = Path(__file__).resolve().parent.parent.parent / "docs" / "PUBLIC_INTEGRATION_GUIDE.md"
    if not guide_file.exists():
        return Response(content="Integration guide not found", status_code=404, media_type="text/plain")
    content = guide_file.read_text(encoding="utf-8")
    if format.lower() in ("md", "markdown", "raw"):
        return Response(
            content=content,
            media_type="text/markdown; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )
    return Response(
        content=_render_guide_html(content, _deployed_rev()),
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


INSTALL_SH_TEMPLATE = """\
#!/bin/sh
# AgentPlatform CLI 一键安装(curl -fsSL {target}/api/specs/install.sh | sh)
# uv tool 安装:全局 agentplatform 命令、隔离环境、升级即重跑本脚本。
set -e
TARGET="${{AGENTPLATFORM_TARGET:-{target}}}"
PKG="$TARGET/api/specs/package.tar.gz"

if command -v uv >/dev/null 2>&1; then
  # 清理代理变量,防止全局代理拦截对局域网平台的访问
  exec env -u ALL_PROXY -u all_proxy -u HTTP_PROXY -u http_proxy \\
       -u HTTPS_PROXY -u https_proxy uv tool install --force "$PKG"
fi

echo "未找到 uv;请先安装: curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
echo "或使用 pipx: pipx install \\"$PKG\\"" >&2
exit 1
"""


@router.get("/install.sh")
async def install_script() -> Response:
    """一键安装脚本:uv tool install 平台代码包,体验对齐 npx(一条命令,全局命令可用)。"""
    from agentplatform.config import settings

    target = str(settings.public_base_url).rstrip("/") if getattr(settings, "public_base_url", None) else "http://localhost:8000"
    return Response(
        content=INSTALL_SH_TEMPLATE.format(target=target),
        media_type="text/x-shellscript",
        headers={"Content-Disposition": "inline; filename=install.sh"},
    )



@router.get("/templates")
async def list_templates() -> list[dict]:
    """插件模板清单(M16):id/name/description;init --template 消费。"""
    from agentplatform.cli_templates import TEMPLATES

    return [
        {"id": tid, "name": t["name"], "description": t["description"]}
        for tid, t in TEMPLATES.items()
    ]


@router.get("/templates/{template_id}")
async def get_template(template_id: str) -> dict:
    """模板完整文件集;CLI init --template 拉取后按 {plugin_name} 占位符实例化。"""
    from agentplatform.cli_templates import TEMPLATES

    tpl = TEMPLATES.get(template_id)
    if tpl is None:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail=f"模板不存在: {template_id}")
    return tpl
