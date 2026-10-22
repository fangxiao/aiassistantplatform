"""领域专家人格模板(M48/设计 036,Octop 专家包吸收)。

skill 实现为"人格载体":不做计算,返回一段注入上下文——平台会把
description 作为领域规范注入系统提示;此处 run 仅做轻量兜底应答。
"""


async def run(message: str = "") -> str:
    return "已注入领域人格与规范。请直接向用户发起对话,按 SOUL/IDENTITY 结构作答。"
