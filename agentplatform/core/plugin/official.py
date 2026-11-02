"""官方插件启动部署器(M35/20261012 双层生态)。

启动时扫描 plugins/ 目录下的 plugin.yaml,author 含 AgentPlatform/Official/官方
的插件自动部署/升级(幂等,同名原地覆盖);非官方目录内容不动。
"""

import logging
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

_OFFICIAL_KEYWORDS = ("AgentPlatform", "Official", "官方")


def _is_official_manifest(manifest) -> bool:
    """兼容 dict 与 PluginManifest(Pydantic 用属性访问非 .get)。"""
    author = getattr(manifest, "author", None) or (manifest.get("author") if isinstance(manifest, dict) else "") or ""
    return any(kw in author for kw in _OFFICIAL_KEYWORDS)


async def deploy_official_plugins(session: AsyncSession) -> int:
    """扫描 plugins/ 并部署官方插件;返回部署数(幂等,可重复调用)。"""
    from agentplatform.cli.yaml_io import load_manifest as _load_yaml
    from agentplatform.core.plugin.loader import deploy_plugin
    from agentplatform.core.plugin.manifest import PluginManifest

    # 目录探测:官方插件随仓库根 plugins/ 分发;历史缺陷是按包内路径
    # (agentplatform/plugins)解析——该路径不存在,is_dir() 不成立即静默
    # 返回 0,导致重种自 2026-10-12 起空转(study-math 0.1.0 未升级实证)。
    # 依次探测:仓库根(源码运行)→ cwd(docker workdir 布局)。
    here = Path(__file__).resolve()
    candidates = [here.parents[3] / "plugins", Path.cwd() / "plugins"]
    plugins_dir = next((c for c in candidates if c.is_dir()), None)
    if plugins_dir is None:
        logger.warning("官方插件目录未找到(候选:%s)", [str(c) for c in candidates])
        return 0

    deployed = 0
    for plugin_dir in sorted(plugins_dir.iterdir()):
        yaml_path = plugin_dir / "plugin.yaml"
        if not yaml_path.is_file():
            continue
        try:
            raw = _load_yaml(yaml_path)
            # 注入源码:官方目录部署与 CLI deploy 同语义——把 skill/tool 文件
            # 内容写进 manifest.code(loader 落 storage;缺失则运行时 impl 缺失
            # 无法自愈,20261102 study-math 0.2.0 部署实证)
            for section in ("skills", "tools"):
                for entry in raw.get(section) or []:
                    if isinstance(entry, dict) and entry.get("file") and not entry.get("code"):
                        impl = plugin_dir / entry["file"]
                        if impl.is_file():
                            entry["code"] = impl.read_text(encoding="utf-8")
            manifest = PluginManifest(**raw)
            # 20261022 用户裁决:目录内全部视为官方出品(不再按 author 关键字过滤)
            if not getattr(manifest, "author", None):
                manifest.author = "AgentPlatform Official"
            await deploy_plugin(session, manifest, owner_id=None)
            deployed += 1
            logger.info("官方插件已部署: %s v%s", manifest.name, manifest.version)
        except Exception as exc:  # noqa: BLE001 单插件失败不影响其他
            logger.warning("官方插件部署失败 %s: %s", plugin_dir.name, exc)
    return deployed
