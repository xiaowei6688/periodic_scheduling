"""计划创建 Agent 装配入口。"""

from core.registry import AgentSpec

from .prompts import SYSTEM_PROMPT
from .tools import TOOLS


spec = AgentSpec(
    name="plan_creation",
    display_name="计划集助手",
    description="从用户自然语言中识别巡检计划字段，查询业务字典并组装供前端预填的计划集 JSON。",
    system_prompt=SYSTEM_PROMPT,
    tools=TOOLS,
    metadata={
        "connection_instruction": (
            "这是前端连接后的首次问候。请只回复这句欢迎语，不要调用工具、不要分析或创建计划，"
            "不要改写：你好，我是周期计划创建助手。可以先像下面这样直接对我说巡检需求，我来帮你直接创建巡检计划"
        ),
        "connection_data": {
            "examples": [
                {"question": "下个月黄新线通道巡检，每周巡检一次。"},
                {"question": "12月5日至12月10日，对黄新线1至12号杆塔开展本体巡检，每天1次，08:30至17:30。"},
                {"question": "黄新线通道巡检下个月黄新线巡检，每周巡检一次。"},
            ],
        },
    },
)
