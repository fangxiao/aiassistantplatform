"""ContentBlock 控件 data 契约(运行时派生,hub 20261102-1612 治本项)。

背景:output_block 的 data 契约只存在于 widgets 文档,模型运行时看不到,
弱模型对控件语义"常识想象"自创结构(waterfall 用 items/steps、metric_stat
用 metrics 数组)。本模块从 CONTENT_BLOCKS_CATALOG 的官方 python_snippet
派生每个控件的顶层 data 键集与样例,供 loop 在 output_block 执行时校验:
结构不符 → 不渲染,回填官方模板让模型下一轮照抄。

判宽松原则:只要 data 命中任一官方键即放行(容忍创造性扩展字段);
仅当全部官方键都缺席时才判"自创结构"。
"""

import json
from functools import lru_cache


@lru_cache(maxsize=1)
def widget_contracts() -> dict[str, tuple[frozenset, str]]:
    """{控件类型: (官方顶层 data 键集, 官方样例 JSON 串)}。"""
    from agentplatform.core.registry.capabilities import CONTENT_BLOCKS_CATALOG

    contracts: dict[str, tuple[frozenset, str]] = {}
    for entry in CONTENT_BLOCKS_CATALOG:
        wtype = entry.get("type")
        snippet = entry.get("python_snippet")
        if not wtype or not snippet:
            continue
        try:
            data = json.loads(snippet).get("data")
        except (ValueError, AttributeError):
            continue
        if not isinstance(data, dict) or not data:
            continue
        contracts[wtype] = (frozenset(data.keys()), snippet)
    return contracts


def contract_violation(block: dict) -> str | None:
    """校验 output_block 载荷;返回违规提示(含官方模板)或 None(放行)。

    放行情形:未知控件类型(平台目录外,可能是插件自定义)、data 非对象、
    data 命中任一官方键。仅"已知类型 + 官方键全缺席"判违规。
    """
    wtype = block.get("type")
    data = block.get("data")
    contract = widget_contracts().get(wtype)
    if contract is None or not isinstance(data, dict):
        return None
    keys, snippet = contract
    if keys & frozenset(data.keys()):
        return None
    return (
        f"⚠️ {wtype} 的 data 结构不符:缺官方字段 {sorted(keys)[:4]} 等,"
        f"检测到自创结构 {sorted(data.keys())[:4]}。请严格按官方模板的 data "
        f"字段名重发本组件(值换成你的真实数据):{snippet}"
    )
