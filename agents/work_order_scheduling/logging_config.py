"""工单排班 Agent 的容器标准输出日志配置。"""

from __future__ import annotations

import logging
import os
import sys


LOGGER_NAME = "agents.work_order_scheduling"


def configure_logging() -> logging.Logger:
    """让业务日志稳定输出到容器 stdout，不修改 core 的日志配置。"""
    logger = logging.getLogger(LOGGER_NAME)
    level_name = os.getenv("WORKORDER_LOG_LEVEL", "INFO").strip().upper()
    level = getattr(logging, level_name, logging.INFO)
    logger.setLevel(level)

    if not any(getattr(handler, "_workorder_stdout", False)
               for handler in logger.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler._workorder_stdout = True  # type: ignore[attr-defined]
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s - %(message)s"
        ))
        logger.addHandler(handler)

    for handler in logger.handlers:
        if getattr(handler, "_workorder_stdout", False):
            handler.setLevel(level)
    logger.propagate = False
    return logger

