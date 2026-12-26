"""周期工单共享请求层契约测试。"""

import json
import os
import time
import unittest
from unittest.mock import patch

from agents.work_order_scheduling.shared import ApiError, MainCycleClient, MainCycleSettings
from agents.work_order_scheduling.split_and_schedule.tools import rework_orders


class _Response:
    def __init__(self, value):
        self.value = value

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self):
        return json.dumps(self.value).encode("utf-8")


class TestSharedClient(unittest.TestCase):
    def test_settings_load_agent_env_and_allow_process_override(self):
        local = {
            "MAIN_CYCLE_BASE": "http://from-file.test/",
            "MAIN_CYCLE_BASIC": "file-basic",
            "MAIN_CYCLE_TOKEN": "file-token",
        }
        with patch("agents.work_order_scheduling.shared.config.dotenv_values", return_value=local):
            with patch.dict(os.environ, {"MAIN_CYCLE_BASE": "http://override.test/"}, clear=True):
                settings = MainCycleSettings.from_env()
        self.assertEqual(settings.base_url, "http://override.test")
        self.assertEqual(settings.basic_auth, "file-basic")
        self.assertEqual(settings.token, "file-token")

    def test_post_sends_gateway_headers_and_json(self):
        settings = MainCycleSettings("http://example.test", "abc", "zxhc-auth", "xyz")
        client = MainCycleClient(settings)
        with patch("agents.work_order_scheduling.shared.client.urlopen", return_value=_Response({"code": 200})) as send:
            result = client.post("/work-orders", {"current": 2})
        request = send.call_args.args[0]
        self.assertEqual(result, {"code": 200})
        self.assertEqual(request.full_url, "http://example.test/work-orders")
        self.assertEqual(request.get_header("Authorization"), "Basic abc")
        self.assertEqual(request.get_header("Zxhc-auth"), "bearer xyz")
        self.assertEqual(json.loads(request.data), {"current": 2})

    def test_missing_credentials_fail_before_network(self):
        client = MainCycleClient(MainCycleSettings("http://example.test", "", "zxhc-auth", ""))
        with patch("agents.work_order_scheduling.shared.client.urlopen") as send:
            with self.assertRaisesRegex(ApiError, "MAIN_CYCLE_BASIC, MAIN_CYCLE_TOKEN"):
                client.post("/work-orders", {})
        send.assert_not_called()

    def test_existing_order_pagination_uses_shared_client(self):
        class Client:
            def __init__(self):
                self.calls = []

            def post(self, path, body):
                self.calls.append((path, body))
                page = body["current"]
                return {"code": 200, "data": {"records": [{"workOrderGuid": str(page)}],
                                               "current": page, "size": 1, "total": 2}}

        client = Client()
        with patch.object(rework_orders, "get_shared_client", return_value=client):
            rows = rework_orders.fetch_existing_orders("2026-11-01", "2026-11-30")
        self.assertEqual([row["workOrderGuid"] for row in rows], ["1", "2"])
        self.assertEqual([body["current"] for _, body in client.calls], [1, 2])
        self.assertEqual(client.calls[0][1]["inspectionMethod"], "1")
        self.assertEqual(client.calls[0][1]["workOrderStatus"], "9")
        self.assertEqual(
            client.calls[0][0],
            "/api/main-cycle-server/workOrderInfo/getCycleOrderProjectPlanPage",
        )
        self.assertEqual(client.calls[0][0], rework_orders.API_PATH)

    def test_existing_order_pages_are_fetched_concurrently_and_returned_in_order(self):
        class Client:
            def post(self, _path, body):
                page = body["current"]
                if page == 2:
                    time.sleep(0.03)
                return {
                    "code": 200,
                    "data": {
                        "records": [{"workOrderGuid": str(page)}],
                        "current": page,
                        "size": 1,
                        "pages": 4,
                        "total": 4,
                    },
                }

        with patch.object(rework_orders, "get_shared_client", return_value=Client()):
            rows = rework_orders.fetch_existing_orders(
                "2026-11-01", "2026-11-30", page_size=1, max_workers=3)

        self.assertEqual(
            [row["workOrderGuid"] for row in rows], ["1", "2", "3", "4"])

    def test_existing_order_page_retries_three_times_with_exponential_backoff(self):
        class Client:
            def __init__(self):
                self.attempts = 0

            def post(self, _path, body):
                self.attempts += 1
                if self.attempts <= 3:
                    raise ApiError("timed out")
                return {
                    "code": 200,
                    "data": {
                        "records": [{"workOrderGuid": str(body["current"])}],
                        "current": body["current"],
                        "size": 1,
                        "pages": 1,
                        "total": 1,
                    },
                }

        client = Client()
        with patch.object(rework_orders, "get_shared_client", return_value=client):
            with patch.object(rework_orders.time, "sleep") as sleep:
                rows = rework_orders.fetch_existing_orders(
                    "2026-11-01", "2026-11-30", page_size=1)

        self.assertEqual(client.attempts, 4)
        self.assertEqual(rows[0]["workOrderGuid"], "1")
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1.0, 2.0, 4.0])

    def test_existing_order_page_raises_after_three_retries(self):
        class Client:
            def __init__(self):
                self.attempts = 0

            def post(self, _path, _body):
                self.attempts += 1
                raise ApiError("timed out")

        client = Client()
        with patch.object(rework_orders, "get_shared_client", return_value=client):
            with patch.object(rework_orders.time, "sleep") as sleep:
                with self.assertRaisesRegex(ApiError, "timed out"):
                    rework_orders.fetch_existing_orders(
                        "2026-11-01", "2026-11-30", page_size=1)

        self.assertEqual(client.attempts, 4)
        self.assertEqual(sleep.call_count, 3)

    def test_existing_order_page_limit_fails_instead_of_truncating(self):
        class Client:
            def post(self, _path, body):
                page = body["current"]
                return {
                    "code": 200,
                    "data": {
                        "records": [{"workOrderGuid": str(page)}],
                        "current": page,
                        "size": 1,
                        "pages": 3,
                        "total": 3,
                    },
                }

        with patch.object(rework_orders, "get_shared_client", return_value=Client()):
            with self.assertRaisesRegex(ApiError, "超过安全上限 2 页"):
                rework_orders.fetch_existing_orders(
                    "2026-11-01", "2026-11-30", page_size=1, max_pages=2)


if __name__ == "__main__":
    unittest.main()
