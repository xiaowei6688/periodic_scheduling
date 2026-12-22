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
                {"question": "下个月对输电500kV的所有线路进行通道日常巡视，尽量安排在每周三上午巡视。"},
                {"question": "1今天开始到下个月18号，对HLFWZX单位配电35kV的B测试线路0709-1线路进行三跨巡视。"},
            ],
        },
    },
)
