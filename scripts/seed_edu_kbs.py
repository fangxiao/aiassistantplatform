"""幂等初始化首批合规教育公共知识库 (edu-{stage}-{subject}-{edition}) 并回写 student 热配置 edition_kb_map。

合规边界:
- 仅包含结构化知识目录、国家课程标准能力边界、公开通用公式/词表/文言虚实词速查;
- 严禁包含任何盗版教材扫描件或整本教材正文。

用法 (在 api 容器或本地环境执行):
    python scripts/seed_edu_kbs.py
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass

from agentplatform.core.auth.model import User, UserRole
from agentplatform.core.db.engine import SessionLocal
from agentplatform.core.kb.model import KbDocument, KbDocumentStatus, KbVisibility, KnowledgeBase
from agentplatform.core.kb.pipeline import process_document
from agentplatform.core.kb.service import add_document_from_text, create_kb, soft_delete_document
from agentplatform.core.ops.service import get_app_config, upsert_app_config
from sqlalchemy import select


@dataclass(frozen=True)
class EduKbSpec:
    map_key: str  # student edition_kb_map key: edu-{stage}-{subject}-{edition}
    slug: str  # knowledge_bases.slug: [a-z][a-z0-9_]{1,63}
    name: str
    description: str
    docs: list[tuple[str, str]]  # [(title, markdown_content), ...]


EDU_KBS: list[EduKbSpec] = [
    EduKbSpec(
        map_key="edu-middle-math-renjiao",
        slug="edu_middle_math_renjiao",
        name="初中数学·人教版（目录与课标边界）",
        description="七至九年级人教版数学结构化知识目录、2022新课标考查边界与核心公式/二级结论速查。",
        docs=[
            (
                "01_结构化章节目录与课标边界",
                """# 初中数学（人教版）结构化知识目录与课标边界

## 七年级上册
- 第1章 有理数：正负数、数轴、相反数、绝对值、有理数四则运算与科学记数法。
- 第2章 整式的加减：单项式、多项式、同类项合并、去括号法则。
- 第3章 一元一次方程：等式性质、去分母/去括号/移项求解、行程/工程/利润应用题。
- 第4章 几何图形初步：直线/射线/线段、角与角平分线、余角补角。

## 七年级下册
- 第5章 相交线与平行线：对顶角、邻补角、同位角/内错角/同旁内角、平行线判定与性质、命题与平移。
- 第6章 实数：平方根、算术平方根、立方根、无理数与实数运算。
- 第7章 平面直角坐标系：象限符号、点坐标平移规律。
- 第8章 二元一次方程组：代入/加减消元法；三元一次方程组仅作选学了解。
- 第9章 不等式与不等式组：不等式性质（乘除负数变号）、数轴表示解集。
- 第10章 数据的收集、整理与描述：抽样调查、直方图。

## 八年级上册
- 第11章 三角形：三边关系、内角和180°、外角性质、多边形内角和 (n-2)×180°。
- 第12章 全等三角形：SSS/SAS/ASA/AAS/HL 判定，角平分线性质与判定。
- 第13章 轴对称：垂直平分线性质、等腰/等边三角形性质与判定、最短路径（将军饮马模型）。
- 第14章 整式的乘法与因式分解：同底数幂运算、平方差与完全平方公式、提公因式与公式法因式分解。
- 第15章 分式：分式有意义条件、通分约分、分式方程（必须验根）。

## 八年级下册
- 第16章 二次根式：√a (a≥0) 性质、最简二次根式与化简运算。
- 第17章 勾股定理：a²+b²=c² 及逆定理。
- 第18章 平行四边形：平行四边形、矩形、菱形、正方形判定与性质、三角形中位线。
- 第19章 一次函数：y=kx+b 图象与增减性、待定系数法、与方程不等式关系。
- 第20章 数据的分析：平均数、中位数、众数、方差（衡量波动大小）。

## 九年级上册
- 第21章 一元二次方程：配方法、公式法、因式分解法、判别式 Δ=b²-4ac、韦达定理（课标选学但中考常考）。
- 第22章 二次函数：顶点式/一般式/交点式、对称轴 x=-b/(2a)、最值与平移规律。
- 第23章 旋转：中心对称图形、关于原点对称坐标 (-x,-y)。
- 第24章 圆：垂径定理、圆心角与圆周角定理、切线判定与性质、弧长与扇形面积。
- 第25章 概率初步：列表法与树状图求古典概型概率、频率估计概率。

## 九年级下册
- 第26章 反比例函数：y=k/x 图象与 |k| 几何面积意义。
- 第27章 相似：平行线分线段成比例、相似三角形判定（AA/SAS/SSS）与面积比等于相似比平方。
- 第28章 锐角三角函数：sin/cos/tan 定义与 30°/45°/60° 特殊角数值、解直角三角形。
- 第29章 投影与视图：三视图（长对正、高平齐、宽相等）。

## 2022新课标红线边界（出题不得超纲）
- 不得考查：十字相乘法复杂高次分解、射影定理直接引用（需用相似推导）、弦切角定理/切割线定理直接套用、高阶三角恒等变换。
- 七年级出题严禁引入勾股定理、全等三角形或一元二次方程；八年级上册严禁提前使用相似三角形或三角函数。
""",
            ),
            (
                "02_核心公式与二级结论速查",
                """# 初中数学核心公式与高频二级结论

## 代数公式
1. 乘法公式：(a+b)(a-b)=a²-b²；(a±b)²=a²±2ab+b²。
2. 一元二次方程 ax²+bx+c=0 (a≠0)：
   - 判别式 Δ=b²-4ac（Δ>0两不等实根，Δ=0两相等实根，Δ<0无实根）
   - 求根公式 x=(-b±√Δ)/(2a)
   - 根与系数关系：x₁+x₂=-b/a，x₁x₂=c/a
3. 二次函数 y=ax²+bx+c=a(x+b/(2a))²+(4ac-b²)/(4a)：
   - 对称轴 x=-b/(2a)，顶点 (-b/(2a), (4ac-b²)/(4a))
   - 平移口诀：左加右减（对x），上加下减（对常数项）。
4. 反比例函数 y=k/x：过图象上任一点向两坐标轴作垂线，围成矩形面积恒为 |k|，直角三角形面积为 |k|/2。

## 几何公式
1. 弧长 l=nπR/180；扇形面积 S=nπR²/360=lR/2。
2. 圆锥侧面积 S_侧=πrl（r为底面半径，l为母线长）。
3. 特殊角三角函数：
   - 30°: sin=1/2, cos=√3/2, tan=√3/3
   - 45°: sin=√2/2, cos=√2/2, tan=1
   - 60°: sin=√3/2, cos=1/2, tan=√3
4. 常用勾股数：(3,4,5)、(5,12,13)、(7,24,25)、(8,15,17)。
""",
            ),
        ],
    ),
    EduKbSpec(
        map_key="edu-middle-english-renjiao",
        slug="edu_middle_english_renjiao",
        name="初中英语·人教版（单元目录与课标语法词表）",
        description="七至九年级人教版英语单元话题目录、2022新课标语法边界与核心高频短语词表。",
        docs=[
            (
                "01_单元主题目录与课标语法边界",
                """# 初中英语（人教版）单元主题与语法进度边界

## 七年级（入门与基础时态）
- 话题：自我介绍、家庭成员、校园物品、健康饮食、购物价格、日期与科目、社团活动、日常作息、交通方式、动物保护、天气与街区、外貌与点餐、学校郊游。
- 语法边界：be动词、一般现在时（三单）、名词单复数与所有格、there be句型、祈使句、现在进行时、一般过去时、情态动词 can/must/have to。
- 红线：七年级严禁考查现在完成时、被动语态、定语从句、虚拟语气。

## 八年级（复合句与核心时态拓展）
- 话题：假期与生活频率、人物性格比较、影视与媒体、职业理想、食物制作、邀请与聚会、条件假设、健康与急救、志愿服务、家务与沟通、过去经历、传说故事、地理与自然、阅读与成长。
- 语法边界：形容词/副词比较级与最高级、一般将来时（will / be going to）、if引导条件状语从句（主将从现）、过去进行时（when/while）、现在完成时（for/since/already/yet/ever/never）、动词不定式作宾语/目的状语。

## 九年级（中考综合语法）
- 话题：学习方法、传统节日、问路礼貌表达、个人变化、中国制造、发明历史、规则与允许、推测判断、音乐电影偏好、社交礼仪、情绪影响、意外事件、环境保护、毕业回顾。
- 语法边界：宾语从句（陈述语序+时态呼应）、被动语态（一般现在/一般过去/一般将来/含情态动词）、定语从句（that/which/who 引导，限基本限制性定语从句）、情态动词表推测（must/might/could/can't）、used to 句型。
- 红线：初中阶段不考查非限制性定语从句、独立主格、倒装句与高阶虚拟语气。
""",
            ),
            (
                "02_中考核心高频短语与易错辨析",
                """# 初中英语高频固定搭配与易错辨析

## 高频动词短语
- look 系列：look for（寻找）、look after（照顾）、look up（查阅）、look forward to doing（期待）、look through（浏览）
- put 系列：put on（穿上/增重）、put off（推迟）、put up（张贴/搭建）、put out（扑灭）、put away（收好）
- turn 系列：turn on/off（开关）、turn up/down（调大/调小音量）、turn out（结果是）
- give 系列：give up（放弃）、give out/away（分发/捐赠）、give back（归还）
- take 系列：take off（脱下/起飞）、take up（开始从事/占据）、take care of（照顾）、take part in（参加）

## 高频易错语法点
1. spend / pay / cost / take：人 spend 时间/钱 on sth / (in) doing sth；人 pay 钱 for sth；物 cost 人 钱；It takes sb 时间 to do sth。
2. used to do（过去常常）vs be used to doing（习惯于）vs be used to do（被用来做）。
3. few / a few（可数复数）vs little / a little（不可数）。
4. since + 过去时间点/一般过去时从句；for + 一段时间（均搭配延续性动词用于现在完成时）。
""",
            ),
        ],
    ),
    EduKbSpec(
        map_key="edu-middle-chinese-tongbian",
        slug="edu_middle_chinese_tongbian",
        name="初中语文·统编版（古诗文课标篇目与文言实虚词）",
        description="七至九年级全国统编版语文单元体裁目录、课标必背古诗文清单与高频文言实词虚词速查。",
        docs=[
            (
                "01_课标必背古诗文与名著目录",
                """# 初中语文（统编版）必背古诗文与名著导读目录

## 七年级核心古诗文
- 古诗：《观沧海》《闻王昌龄左迁龙标遥有此寄》《次北固山下》《天净沙·秋思》《夜雨寄北》《木兰诗》《登幽州台歌》《望岳》《登飞来峰》《游山西村》《己亥杂诗（其五）》《泊秦淮》。
- 文言文：《世说新语》二则（《咏雪》《陈太丘与友期行》）、《〈论语〉十二章》《诫子书》《狼》《孙权劝学》《卖油翁》《陋室铭》《爱莲说》《河中石兽》。
- 名著：《朝花夕拾》《西游记》《骆驼祥子》《海底两万里》。

## 八年级核心古诗文
- 古诗：《黄鹤楼》《使至塞上》《渡荆门送别》《钱塘湖春行》《饮酒（其五）》《春望》《雁门太守行》《赤壁》《渔家傲（天接云涛连晓雾）》《关雎》《蒹葭》《送杜少府之任蜀州》《茅屋为秋风所破歌》《卖炭翁》。
- 文言文：《三峡》《答谢中书书》《记承天寺夜游》《得道多助，失道寡助》《富贵不能淫》《生于忧患，死于安乐》《愚公移山》《桃花源记》《小石潭记》《北冥有鱼》《马说》。
- 名著：《红星照耀中国》《昆虫记》《经典常谈》《钢铁是怎样炼成的》。

## 九年级核心古诗文
- 古诗：《行路难（其一）》《酬乐天扬州初逢席上见赠》《水调歌头（明月几时有）》《无题》《渔家傲·秋思》《江城子·密州出猎》《破阵子·为陈同甫赋壮词以寄之》《满江红（小住京华）》《过零丁洋》《山坡羊·潼关怀古》。
- 文言文：《岳阳楼记》《醉翁亭记》《湖心亭看雪》《鱼我所欲也》《送东阳马生序》《曹刿论战》《邹忌讽齐王纳谏》《出师表》。
- 名著：《艾青诗选》《水浒传》《儒林外史》《简·爱》。
""",
            ),
            (
                "02_高频文言实词虚词速查",
                """# 初中文言文高频实词与虚词速查

## 高频文言虚词
- 之：①代词（他/它/他们）；②结构助词“的”；③主谓之间取消句子独立性（无义）；④动词“去、往”（辍耕之垄上）；⑤宾语前置标志（何陋之有）。
- 其：①代词（他的/它的/其中）；②语气副词（表反问“难道”/推测“大概”/祈使“一定”）。
- 以：①介词“用、拿、凭借、因为、按照”；②连词“来、用来（表目的）/而”。
- 而：①表并列；②表顺承；③表转折（却、但是）；④表修饰（连接状语与中心语）。
- 于：①在、到；②向、对；③比（苛政猛于虎）；④被（表被动）。

## 高频通假字与一词多义示例
- 说（yuè，同“悦”，愉快）；反（fǎn，同“返”，返回）；惠（同“慧”，聪明）；亡（wú，同“无”，没有）；属（zhǔ，同“嘱”，嘱托）。
- 策：马鞭（执策而临之）/ 鞭打（策之不以其道）/ 计谋。
- 绝：隔绝（率妻子邑人来此绝境）/ 极、非常（佛印绝类弥勒）/ 消失（哀转久绝）。
""",
            ),
        ],
    ),
    EduKbSpec(
        map_key="edu-middle-physics-renjiao",
        slug="edu_middle_physics_renjiao",
        name="初中物理·人教版（章节目录与核心公式）",
        description="八至九年级人教版物理章节目录、2022新课标边界与力学/电学/热学/光学核心公式单位表。",
        docs=[
            (
                "01_章节目录与课标边界",
                """# 初中物理（人教版）章节目录与课标边界

## 八年级上册（声、光、热、质量与密度）
- 第1章 机械运动：长度与时间测量、参照物、匀速直线运动速度 v=s/t。
- 第2章 声现象：声音产生与传播、音调/响度/音色区分、噪声控制。
- 第3章 物态变化：熔化凝固、汽化液化、升华凝华及吸放热判断。
- 第4章 光现象：直线传播、光的反射与平面镜成像、光的折射与色散。
- 第5章 透镜及其应用：凸透镜成像规律（u>2f, u=2f, f<u<2f, u<f）、近视/远视眼矫正。
- 第6章 质量与密度：天平与量筒测量、ρ=m/V。

## 八年级下册（核心力学）
- 第7章 力：力的三要素、弹力、重力 G=mg。
- 第8章 运动和力：牛顿第一定律、惯性、二力平衡、滑动摩擦力影响因素。
- 第9章 压强：固体压强 p=F/S、液体压强 p=ρgh、大气压强与流体压强流速关系。
- 第10章 浮力：阿基米德原理 F_浮=ρ_液gV_排、浮沉条件（漂浮 F_浮=G）。
- 第11章 功和机械能：功 W=Fs、功率 P=W/t=Fv、动能与势能转化。
- 第12章 简单机械：杠杆平衡条件 F₁l₁=F₂l₂、定/动滑轮与滑轮组机械效率 η=W_有用/W_总。

## 九年级全一册（内能与核心电学）
- 第13-14章 内能与利用：分子热运动、改变内能方式、比热容 Q=cmΔt、热值 Q=mq、热机效率。
- 第15-17章 电流电路、电压电阻、欧姆定律：串并联电流电压规律、I=U/R、伏安法测电阻。
- 第18-19章 电功率与生活用电：电功 W=UIt、电功率 P=UI=U²/R=I²R、焦耳定律 Q=I²Rt、安全用电。
- 第20-22章 电与磁、信息与能源：奥斯特实验、安培定则、电动机与电磁感应（发电机）。

## 课标红线（不得超纲）
- 严禁引入高中矢量正交分解、匀变速直线运动公式（v=v₀+at 等）、闭合电路欧姆定律（电源内阻 r）、楞次定律定量计算。
- 重力常数默认 g=10 N/kg（若题干注明 g=9.8 N/kg 则按题干计算）。
""",
            ),
            (
                "02_核心公式与单位换算速查",
                """# 初中物理核心公式与单位换算

## 常用单位换算
- 速度：1 m/s = 3.6 km/h
- 密度：1 g/cm³ = 1×10³ kg/m³（水 ρ=1.0×10³ kg/m³）
- 面积：1 m² = 10⁴ cm²；体积：1 m³ = 10⁶ cm³ = 10³ L
- 电能：1 kW·h = 3.6×10⁶ J

## 力学与热学核心公式
- 速度 v=s/t；密度 ρ=m/V；重力 G=mg
- 压强 p=F/S（通用）；液体压强 p=ρgh
- 浮力 F_浮=G-F_拉（称重法）=ρ_液gV_排（阿基米德）=G_物（漂浮/悬浮）
- 功 W=Fs；功率 P=W/t=Fv；机械效率 η=W_有用/W_总×100%
- 吸放热 Q=cmΔt（水 c=4.2×10³ J/(kg·℃)）；燃料放热 Q=mq 或 Vq

## 电学核心公式（纯电阻电路）
- 欧姆定律：I=U/R；串联 R_总=R₁+R₂；并联 1/R_总=1/R₁+1/R₂
- 电功：W=UIt=Pt=U²t/R=I²Rt
- 电功率：P=W/t=UI=U²/R=I²R
- 焦耳定律：Q=I²Rt（一切电路适用）
""",
            ),
        ],
    ),
    EduKbSpec(
        map_key="edu-middle-chemistry-renjiao",
        slug="edu_middle_chemistry_renjiao",
        name="初中化学·人教版（单元目录与方程式速查）",
        description="九年级人教版化学单元目录、课标边界与常见化合价/化学方程式/实验现象速查。",
        docs=[
            (
                "01_单元目录与高频化学方程式",
                """# 初中化学（人教版）知识目录与核心方程式

## 九年级上册
- 第1-2单元：物理/化学变化区分、空气组成（O₂占21%、N₂占78%）、氧气性质与实验室制法。
- 第3-4单元：分子原子离子、元素符号、水的净化与电解（正氧负氢，体积比1:2）、化合价与化学式。
- 第5单元：质量守恒定律与化学方程式配平计算。
- 第6-7单元：碳单质、CO₂实验室制法与性质、CO还原性、燃烧条件与灭火原理。

## 九年级下册
- 第8单元：金属活动性顺序（K Ca Na Mg Al Zn Fe Sn Pb (H) Cu Hg Ag Pt Au）、金属冶炼与防锈。
- 第9单元：溶液、饱和与不饱和、溶解度曲线、溶质质量分数计算与配制。
- 第10-11单元：常见酸（HCl、H₂SO₄）、常见碱（NaOH、Ca(OH)₂）、中和反应、pH、复分解反应条件（沉淀/气体/水）、常见盐与化肥。

## 核心必背化学方程式
- 制氧气：2H₂O₂ ==(MnO₂)== 2H₂O + O₂↑；2KMnO₄ ==(△)== K₂MnO₄ + MnO₂ + O₂↑
- 制二氧化碳：CaCO₃ + 2HCl == CaCl₂ + H₂O + CO₂↑
- 验二氧化碳：CO₂ + Ca(OH)₂ == CaCO₃↓ + H₂O
- 炼铁：3CO + Fe₂O₃ ==(高温)== 2Fe + 3CO₂
- 酸碱中和：HCl + NaOH == NaCl + H₂O；H₂SO₄ + 2NaOH == Na₂SO₄ + 2H₂O
- 课标边界：初中不考查氧化还原电子转移配平、离子方程式、物质的量（mol）计算。
""",
            ),
        ],
    ),
    EduKbSpec(
        map_key="edu-primary-math-renjiao",
        slug="edu_primary_math_renjiao",
        name="小学数学·人教版（一至六年级模块与公式表）",
        description="小学一至六年级人教版数学知识模块目录、新课标边界与核心运算法则/图形公式速查。",
        docs=[
            (
                "01_一至六年级模块目录与公式表",
                """# 小学数学（人教版）知识模块目录与核心公式

## 分年级核心模块
- 一年级：20以内加减法、100以内认识与加减、人民币与钟表初步、认识平面与立体图形。
- 二年级：表内乘除法、万以内数的认识、长度单位（cm/m）、克与千克、数据收集。
- 三年级：多位数乘一位数、两位数乘两位数、除数是一位数的除法、长方形正方形周长与面积、分数与小数初步。
- 四年级：大数的认识、三位数乘两位数、除数是两位数的除法、运算律（交换/结合/分配律）、三角形与平行四边形梯形、小数的意义与加减。
- 五年级：小数乘除法、简易方程（用字母表示数、等式性质解方程）、多边形面积（平行四边形/三角形/梯形）、因数与倍数（质数合数、最大公因数/最小公倍数）、分数加减、长方体正方体表面积与体积。
- 六年级：分数乘除法、比和比例（正反比例）、百分数、圆的周长与面积、圆柱与圆锥表面积体积、负数初步。

## 核心图形与行程公式
- 长方形：周长 C=2(a+b)，面积 S=ab；正方形：C=4a，S=a²
- 平行四边形：S=ah；三角形：S=ah÷2；梯形：S=(a+b)h÷2
- 圆：C=πd=2πr，S=πr²（小学默认 π≈3.14）
- 长方体：V=abh；正方体：V=a³；圆柱：V=πr²h；圆锥：V=1/3πr²h
- 课标边界：小学阶段严禁使用负数四则运算、二元一次方程组或无理数解题（五六年级可用一元简易方程）。
""",
            ),
        ],
    ),
    EduKbSpec(
        map_key="edu-primary-english-renjiao",
        slug="edu_primary_english_renjiao",
        name="小学英语·人教PEP版（主题目录与课标句型）",
        description="小学三至六年级人教PEP版英语单元主题、基础句型与2022新课标高频词边界。",
        docs=[
            (
                "01_三至六年级主题目录与核心句型",
                """# 小学英语（人教PEP版）主题与句型边界

## 三年级（启蒙与基础词汇）
- 主题：打招呼、文具、颜色、身体部位、动物、食物、数字1-20、家庭成员、水果。
- 核心句型：Hello/I'm...; This is...; How many...? Do you like...?

## 四年级（校园与日常生活）
- 主题：教室、书包、朋友外貌、房间、晚餐、天气、时间、农场、衣物、购物。
- 核心句型：What's in...? Where is/are...? What time is it? How much is it?

## 五年级（作息、喜好与方位）
- 主题：老师性格、一周课程、食物喜好、才艺（can）、房间摆设（there be）、自然公园、季节、节日、物品归属（物主代词）、正在做的事（现在进行时）。

## 六年级（出行、计划与过去时）
- 主题：问路与交通方式、周末计划（be going to）、爱好与职业、情绪与建议、身高体重比较（比较级）、周末与假期活动（一般过去时）。
- 课标边界：小学阶段仅掌握一般现在时、现在进行时、一般将来时（be going to）、一般过去时四大基础时态；不考查现在完成时、被动语态及定语/宾语从句。
""",
            ),
        ],
    ),
    EduKbSpec(
        map_key="edu-high-math-renjiao",
        slug="edu_high_math_renjiao",
        name="高中数学·人教A版（必修选必目录与核心公式）",
        description="高中人教A版数学必修一二与选择性必修一二三知识目录、新高考课标边界与核心公式表。",
        docs=[
            (
                "01_人教A版目录与核心公式速查",
                """# 高中数学（人教A版）知识目录与核心公式

## 必修第一册
- 集合与常用逻辑用语（充分/必要条件、全称/存在量词）
- 一元二次函数、方程与不等式（基本不等式 a+b≥2√(ab)）
- 函数的概念与性质（单调性、奇偶性、幂指对函数）
- 三角函数（诱导公式、同角关系、和差倍角公式、辅助角公式、y=Asin(ωx+φ)）

## 必修第二册
- 平面向量（数量积 a·b=|a||b|cosθ、正弦定理 a/sinA=2R、余弦定理 c²=a²+b²-2abcosC）
- 复数（a+bi 四则运算与模）
- 立体几何初步（空间点线面平行与垂直判定、球/柱/锥/台体积表面积）
- 统计与概率（百分位数、古典概型、事件独立性）

## 选择性必修第一册
- 空间向量与立体几何（法向量求线面角/二面角/点面距）
- 直线和圆的方程（点到直线距离 d=|Ax₀+By₀+C|/√(A²+B²)）
- 圆锥曲线（椭圆 x²/a²+y²/b²=1, c²=a²-b²；双曲线 c²=a²+b²；抛物线 y²=2px 焦点 (p/2,0)）

## 选择性必修第二册
- 数列（等差 a_n=a₁+(n-1)d，S_n=n(a₁+a_n)/2；等比 a_n=a₁q^(n-1)，S_n=a₁(1-q^n)/(1-q)）
- 一元函数的导数及其应用（基本求导公式、极值与最值、切线方程）

## 选择性必修第三册
- 计数原理（排列 A_n^m、组合 C_n^m、二项式定理）
- 随机变量及其分布（条件概率、全概率公式、二项分布、超几何分布、正态分布）
- 成对数据的统计分析（经验回归方程、独立性检验 χ²）
""",
            ),
        ],
    ),
]


async def seed_all() -> dict[str, str]:
    edition_kb_map: dict[str, str] = {}
    async with SessionLocal() as db:
        # 选用首个 admin 账号作为公共官方库创建者
        admin = await db.scalar(
            select(User).where(User.role == UserRole.admin).order_by(User.created_at.asc())
        )
        if admin is None:
            admin = await db.scalar(select(User).order_by(User.created_at.asc()))
        if admin is None:
            raise RuntimeError("数据库中无可用用户，请先初始化管理员账号")

        for spec in EDU_KBS:
            kb = await db.scalar(select(KnowledgeBase).where(KnowledgeBase.slug == spec.slug))
            if kb is None:
                kb = await create_kb(
                    db,
                    name=spec.name,
                    slug=spec.slug,
                    owner=admin,
                    visibility=KbVisibility.public,
                    description=spec.description,
                )
                kb.is_official = True
                kb.version = "1.0.0"
                await db.flush()
                print(f"[CREATED KB] {spec.map_key} -> slug={kb.slug} id={kb.id}")
            else:
                kb.name = spec.name
                kb.description = spec.description
                kb.visibility = KbVisibility.public
                kb.is_official = True
                kb.status = "active"
                await db.flush()
                print(f"[REUSED  KB] {spec.map_key} -> slug={kb.slug} id={kb.id}")

            edition_kb_map[spec.map_key] = str(kb.id)

            for title, content in spec.docs:
                filename = f"{title}.md"
                existing_doc = await db.scalar(
                    select(KbDocument).where(
                        KbDocument.kb_id == kb.id,
                        KbDocument.filename == filename,
                        KbDocument.status != KbDocumentStatus.deleted,
                    )
                )
                if existing_doc is not None and existing_doc.status == KbDocumentStatus.ready:
                    print(f"  [SKIP DOC] {filename} (already ready)")
                    continue
                if existing_doc is not None:
                    await soft_delete_document(db, kb, existing_doc, admin)
                    await db.flush()

                doc = await add_document_from_text(
                    db,
                    kb,
                    admin,
                    title=title,
                    content=content.strip() + "\n",
                    mime="text/markdown",
                    source={"app": "platform_edu_seed"},
                )
                await db.commit()
                await process_document(db, doc.id)
                await db.commit()
                await db.refresh(doc)
                await db.refresh(kb)
                print(
                    f"  [INDEXED ] {filename} status={doc.status.value} kb_chunks={kb.chunk_count}"
                )

        # 合并写入 student 热配置 edition_kb_map（保留既有 model_overrides 等字段）
        cur_cfg = await get_app_config(db, "student", use_cache=False)
        merged_config = dict(cur_cfg.get("config") or {})
        existing_map = dict(merged_config.get("edition_kb_map") or {})
        existing_map.update(edition_kb_map)
        merged_config["edition_kb_map"] = existing_map
        updated = await upsert_app_config(
            db,
            app_id="student",
            config=merged_config,
            updated_by="platform-edu-seed",
        )
        await db.commit()
        print("UPDATED_STUDENT_CONFIG:", json.dumps(updated, ensure_ascii=False))
    return edition_kb_map


if __name__ == "__main__":
    asyncio.run(seed_all())
