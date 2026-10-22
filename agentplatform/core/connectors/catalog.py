"""Connector 目录(M49/设计 038-15,Octop 三模式吸收·骨架)。

catalog.json 为单一事实源:连接器 id/鉴权类型/模式(remote MCP 直连 |
gateway 适配器桥 | internal 自托管)。v1 落 remote 模式的通用调用工具
(tool:mcp_call),catalog 增一条即扩一个远端能力域;OAuth 栈与
gateway 适配器注册表化留 v2(设计 038)。
"""

import json
from pathlib import Path

CATALOG_PATH = Path(__file__).parent / "catalog.json"

DEFAULT_CATALOG = {
    "connectors": [
        {
            "id": "context7",
            "label": "Context7 文档检索",
            "mode": "remote",
            "transport": "streamable_http",
            "url": "https://mcp.context7.com/mcp",
            "auth": "none",
            "description": "拉取主流库/框架的最新官方文档片段,供编码类助手引用",
        }
    ]
}


def load_catalog() -> list[dict]:
    """加载并校验 catalog(缺文件播种默认;条目须含 id/mode/url)。"""
    if not CATALOG_PATH.exists():
        CATALOG_PATH.write_text(json.dumps(DEFAULT_CATALOG, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        data = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
        items = data.get("connectors") or []
    except Exception:  # noqa: BLE001 损坏回默认
        items = DEFAULT_CATALOG["connectors"]
    return [c for c in items if isinstance(c, dict) and c.get("id") and c.get("mode") and c.get("url")]


def get_connector(connector_id: str) -> dict | None:
    return next((c for c in load_catalog() if c["id"] == connector_id), None)
