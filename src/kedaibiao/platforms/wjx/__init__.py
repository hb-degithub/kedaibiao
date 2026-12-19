"""问卷星（Wenjuanxing / wjx）解析、智能作答与人工接管模块。

能力边界：
- 只读读取任意问卷星公开链接的题目结构（HTTP 优先，JS 动态页回退 Playwright）；
- 按题型（单选/多选/量表/下拉/填空/简答/多项填空/矩阵/滑块/排序）生成并校验作答计划；
- 个人隐私题（姓名/学号/手机等）、文件上传、手写签名、定位、未知题型及低置信度题
  一律标记 ``needs_human=True`` 交给用户手动处理；
- 填表默认干跑（只填不交），遇到人工题或智能验证暂停并交由用户通过实时画面完成。
"""

from __future__ import annotations

from kedaibiao.platforms.wjx.parser import (
    WjxMatrixRow,
    WjxOption,
    WjxQuestion,
    WjxSurvey,
    WjxUrlError,
    parse_survey_html,
    validate_wjx_url,
)
from kedaibiao.platforms.wjx.solver import (
    WjxAnswerItem,
    WjxPlan,
    merge_human_answers,
    plan_answers,
)

__all__ = [
    "WjxAnswerItem",
    "WjxMatrixRow",
    "WjxOption",
    "WjxPlan",
    "WjxQuestion",
    "WjxSurvey",
    "WjxUrlError",
    "merge_human_answers",
    "parse_survey_html",
    "plan_answers",
    "validate_wjx_url",
]
