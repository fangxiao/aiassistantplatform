"""平台内置 skill/tool 资源(设计 002 §3.2,source=builtin)。

每个模块自描述 RESOURCE 元信息 + 可调用实现(run / build_prompt);
种子脚本与 M5 执行器按同一接口使用。

注:tool:workbench_todo 的实现位于 core/workbench/todo_tool.py(与待办服务同域),
此处仅登记其 RESOURCE 进 ALL——它经由 workbench 包导入。
"""

from agentplatform.core.agent.doc_view import RESOURCE as _doc_view_resource
from agentplatform.core.agent.acp_run import RESOURCE as _acp_run_resource
from agentplatform.core.agent.mcp_call import RESOURCE as _mcp_call_resource
from agentplatform.core.agent.decide_tool import RESOURCE as _decide_resource
from agentplatform.core.agent.file_doc import RESOURCE as _file_doc_resource
from agentplatform.core.agent.html_render import RESOURCE as _html_render_resource
from agentplatform.core.agent.http_action import RESOURCE as _http_action_resource
from agentplatform.core.agent.image_edit import RESOURCE as _image_edit_resource
from agentplatform.core.agent.image_gen import RESOURCE as _image_gen_resource
from agentplatform.core.agent.notify_tool import RESOURCE as _notify_tool_resource
from agentplatform.core.agent.team import RESOURCE as _team_dispatch_resource
from agentplatform.core.agent.web_search import RESOURCE as _web_search_resource
from agentplatform.core.memory.tool import RESOURCE as _memory_resource
from agentplatform.core.registry.builtin import (
    browser_action,
    browser_extract_dom,
    browser_list_tabs,
    browser_wechat_draft,
    cross_document_compare,
    geo_nearby,
    geo_smart_search,
    html_cleaner,
    kb_search,
    pdf_parse,
    structured_output,
    summarize,
)
from agentplatform.core.registry.builtin.meta import ResourceMeta
from agentplatform.core.workbench.todo_tool import RESOURCE as _workbench_todo_resource

__all__ = [
    "ALL",
    "ResourceMeta",
    "browser_action",
    "browser_extract_dom",
    "browser_list_tabs",
    "browser_wechat_draft",
    "cross_document_compare",
    "geo_nearby",
    "geo_smart_search",
    "html_cleaner",
    "kb_search",
    "pdf_parse",
    "structured_output",
    "summarize",
]

# 内置资源清单:元信息 + 实现随模块演进,种子/注册共用
ALL: tuple[ResourceMeta, ...] = (
    cross_document_compare.RESOURCE,
    html_cleaner.RESOURCE,
    pdf_parse.RESOURCE,
    summarize.RESOURCE,
    structured_output.RESOURCE,
    browser_wechat_draft.RESOURCE,
    browser_extract_dom.RESOURCE,
    browser_action.RESOURCE,
    browser_list_tabs.RESOURCE,
    kb_search.RESOURCE,
    _workbench_todo_resource,
    _web_search_resource,
    _image_gen_resource,
    _image_edit_resource,
    _html_render_resource,
    _memory_resource,
    _http_action_resource,
    _notify_tool_resource,
    _doc_view_resource,
    _team_dispatch_resource,
    _file_doc_resource,
    _acp_run_resource,
    _mcp_call_resource,
    _decide_resource,
    geo_nearby.RESOURCE,
    geo_smart_search.RESOURCE,
)
