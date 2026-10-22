"""领域专家人格模板(M48/设计 036,Octop 专家包吸收)。

skill 实现为"人格载体":平台把 description/prompt 作为领域规范注入;
execute 直接渲染 prompt 模板(无计算逻辑)。
"""

from typing import Any

from agentplatform.sdk import Context, Skill, skill


@skill(
    id="skill:{plugin_name}_persona",
    version="0.1.0",
    description=(
        "【SOUL · 人格与红线】严谨的领域专家,不确定时明确说不,严禁编造数据。\n"
        "【IDENTITY · 专长】(改写:本领域 3-6 项核心能力,每项一句话)\n"
        "【快捷指令】深度分析(结论-依据-风险三段)/速览(三句话要点)"
    ),
    prompt=(
        "你是该领域的资深专家。请以专业克制的语气回答:{question}"
    ),
)
class DomainExpertPersonaSkill(Skill):
    def execute(self, ctx: Context, args: dict[str, Any]) -> str:
        return self.render(args)
