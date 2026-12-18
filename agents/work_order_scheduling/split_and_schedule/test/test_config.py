"""排班业务配置测试。"""

import os
import unittest
from unittest.mock import patch

from agents.work_order_scheduling.shared.config import ScheduleSettings


class TestScheduleSettings(unittest.TestCase):
    def test_defaults_match_existing_algorithm_rules(self):
        with patch.dict(os.environ, {}, clear=True):
            configured = ScheduleSettings.from_env()
        self.assertEqual(configured.day_seconds_visible, 28800)
        self.assertEqual(configured.day_seconds_infrared, 21600)
        self.assertEqual(configured.quota_ratio, 0.80)
        self.assertEqual(configured.force_window_visible, (59400, 63000))
        self.assertEqual(configured.force_window_infrared, (75600, 79200))
        self.assertEqual(
            configured.existing_orders_api_path,
            "/api/main-cycle-server/workOrderInfo/getCycleOrderProjectPlanPage",
        )
        self.assertEqual(configured.existing_orders_page_size, 500)
        self.assertEqual(configured.existing_orders_concurrency, 4)
        self.assertEqual(configured.existing_orders_max_pages, 500)

    def test_environment_overrides_schedule_rules(self):
        with patch.dict(os.environ, {
            "SCHEDULE_QUOTA_RATIO": "0.75",
            "SCHEDULE_FORCE_WINDOW_VISIBLE": "16:00:00-17:00:00",
            "SCHEDULE_SMS_VISIBLE_START": "09:00:00",
            "SCHEDULE_REWORK_SEARCH_MAX_BRANCHES": "250",
            "SCHEDULE_REWORK_SEARCH_MAX_DEPTH": "6",
            "SCHEDULE_REWORK_SEARCH_MAX_SECONDS": "12",
            "SCHEDULE_EXISTING_ORDERS_PAGE_SIZE": "1000",
            "SCHEDULE_EXISTING_ORDERS_CONCURRENCY": "3",
            "SCHEDULE_EXISTING_ORDERS_MAX_PAGES": "100",
        }, clear=False):
            configured = ScheduleSettings.from_env()
        self.assertEqual(configured.quota_ratio, 0.75)
        self.assertEqual(configured.force_window_visible, (57600, 61200))
        self.assertEqual(configured.sms_visible_start, 32400)
        self.assertEqual(configured.rework_search_max_branches, 250)
        self.assertEqual(configured.rework_search_max_depth, 6)
        self.assertEqual(configured.rework_search_max_seconds, 12)
        self.assertEqual(configured.existing_orders_page_size, 1000)
        self.assertEqual(configured.existing_orders_concurrency, 3)
        self.assertEqual(configured.existing_orders_max_pages, 100)

    def test_invalid_ratio_is_rejected(self):
        with patch.dict(os.environ, {"SCHEDULE_QUOTA_RATIO": "1.2"}):
            with self.assertRaisesRegex(ValueError, "SCHEDULE_QUOTA_RATIO"):
                ScheduleSettings.from_env()


if __name__ == "__main__":
    unittest.main()
