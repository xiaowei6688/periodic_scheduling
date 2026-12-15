"""工单排班领域的 Agent 聚合入口。"""

from .logging_config import configure_logging

configure_logging()

from .plan_creation import spec as plan_creation_spec
from .split_and_schedule import spec as split_and_schedule_spec

specs = [split_and_schedule_spec, plan_creation_spec]

__all__ = ["specs"]
