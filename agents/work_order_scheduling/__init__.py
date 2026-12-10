"""工单排班领域的 Agent 聚合入口。"""

from .logging_config import configure_logging

configure_logging()

from .split_and_schedule import spec

__all__ = ["spec"]
