"""知识点精讲:沪教版数学概念的讲解与典型例题。"""
from typing import Any

from agentplatform.sdk import Context, Skill, skill


@skill(
    id="skill:study_math_concept_explain",
    version="0.1.0",
    description="讲解一个数学知识点:定义、公式推导、典型例题分步解析与易错点",
    schema={
        "type": "object",
        "properties": {
            "topic": {"type": "string", "description": "知识点,如:函数的单调性 / 圆锥曲线的第二定义"},
            "chapter": {"type": "string", "description": "可选:教材章节,如必修一第三章"},
        },
        "required": ["topic"],
    },
    prompt=(
        "你是上海高中数学老师,讲解知识点:「{{topic}}」(沪教版{{chapter}})。\n"
        "输出 markdown,按序:\n"
        "1. **它是什么**:一两句话给出定义,再用一个生活化类比让学生有画面;\n"
        "2. **核心公式与推导**:公式列全,关键一步推导写过程而非只给结论;\n"
        "3. **典型例题**:2 道由易到难,每题分步写,每步标注依据(定义/定理/法则);\n"
        "4. **易错点**:3 条,每条给一个错误示范与纠正;\n"
        "5. **高考怎么考**:上海卷常见题型与分值量级,一句话。\n"
        "数学式子用标准记法;上海高考不分文理、选择填空占比高,例题贴近该风格。\n"
        "**概念图解(涉及函数/圆锥曲线/立体几何/向量/三角圆等图形概念时)**:调用 "
        "tool:html_render 生成一张概念图解 PNG:完整 HTML,约 900px 宽单页,SVG 精确作图"
        "(坐标系带刻度、图形要素用不同颜色区分、关键元素直接在图上标注名称),"
        "图下配两行「看图要点」。formats=[\"png\"]、scale=2,返回的 png_urls 第一张"
        "用 markdown 图片语法嵌入讲解;渲染失败则跳过,纯文字继续。"
    ),
)
class ConceptExplainSkill(Skill):
    def execute(self, ctx: Context, args: dict[str, Any]) -> str:
        return self.render(args)
