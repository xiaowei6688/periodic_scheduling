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
)
