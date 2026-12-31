"""Agent 流程的冒烟测试：拆单 → 合并 → 重排 一条链路跑通。

    python -m unittest agents.work_order_scheduling.split_and_schedule.test.test_pipeline -v
"""

from __future__ import annotations

import json
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agents.work_order_scheduling.split_and_schedule.output import _impact_chains, _scheduled_guid
from agents.work_order_scheduling.split_and_schedule.tools.rework_algorithm import ReworkStep
from agents.work_order_scheduling.split_and_schedule.service import run_pipeline
from agents.work_order_scheduling.split_and_schedule.tools import _confirmation_view
from agents.work_order_scheduling.split_and_schedule.tools.split_work_orders import split_all

ROOT_DIR = Path(__file__).resolve().parents[4]
DATA_DIR = ROOT_DIR / "mock_data"
APPROVAL_SCENARIOS_DIR = DATA_DIR / "approval_scenarios"


def load_payload() -> dict:
    return json.loads((DATA_DIR / "split_input.json").read_text(encoding="utf-8"))


def raw_order(guid: str) -> dict:
    """一条可参与重排的旧机场工单（归一化前形态）。"""
    return {
        "workOrderGuid": guid, "workOrderNo": f"ZQ-{guid}", "planGuid": "p-old",
        "inspectionMethod": "1", "cycleAirportGuid": "ap-a",
        "startDate": "2026-11-01 08:30:00", "endDate": "2026-11-01 09:30:00",
        "secondNum": 3600, "workOrderStatus": "9",
        "airportModel": "M350H", "professionalCategory": "tms",
        "workNature": "1", "workNatureSub": "t-rcxs",
        "cycleVoltageLevel": "AC110kV", "oneDay": 1,
    }


class TestPipeline(unittest.TestCase):
    def test_past_plan_set_stops_before_splitting_or_fetching_orders(self):
        for start, end, reference in (
            ("2026-10-01", "2026-10-31 23:59:59", "2026-11-15"),
            ("2026-12-01", "2026-12-31", "2027-01-01"),
            ("2025-08-01", "2025-08-15T08:00:00", "2026-11-15"),
        ):
            with self.subTest(end=end):
                payload = load_payload()
                payload["planSetInfo"]["preStartDate"] = start
                payload["planSetInfo"]["preEndDate"] = end
                with patch(
                    "agents.work_order_scheduling.split_and_schedule.tools."
                    "split_work_orders.Ledgers.from_payload"
                ) as ledgers, patch(
                    "agents.work_order_scheduling.split_and_schedule.service."
                    "rework_orders.fetch_existing_orders"
                ) as fetch:
                    with self.assertRaises(ValueError) as error:
                        run_pipeline(payload, reference_date=reference)
                self.assertEqual(str(error.exception), (
                    f"该计划已于 {end[:10]} 结束，超出本月排班范围。\n"
                    "当前周期排班仅安排本月的任务，之前月份已结束的计划不进行排班。"
                ))
                ledgers.assert_not_called()
                fetch.assert_not_called()

    def test_current_month_first_day_end_is_allowed(self):
        payload = load_payload()
        payload["planSetInfo"]["preStartDate"] = "2026-10-01"
        payload["planSetInfo"]["preEndDate"] = "2026-11-01 00:00:00"
        result = run_pipeline(payload, [], reference_date="2026-11-01")
        self.assertIn(result["entry"], {"normal", "insertRework", "forceInsert"})

    def test_future_plan_set_stops_before_splitting_or_fetching_orders(self):
        for start, reference in (
            ("2026-12-01 00:00:00", "2026-11-15"),
            ("2027-01-01", "2026-12-31"),
            ("2027-08-15T08:00:00", "2026-11-15"),
        ):
            with self.subTest(start=start):
                payload = load_payload()
                payload["planSetInfo"]["preStartDate"] = start
                expected = (
                    f"该计划将于 {start[:10]} 开始，超出本月排班范围。\n"
                    "当前周期排班仅安排本月的任务，次月及以后开始的计划将由全业务平台统一调度。"
                    "您可以直接创建计划集，无需在此进行排班。"
                )
                with patch(
                    "agents.work_order_scheduling.split_and_schedule.tools."
                    "split_work_orders.Ledgers.from_payload"
                ) as ledgers, patch(
                    "agents.work_order_scheduling.split_and_schedule.service."
                    "rework_orders.fetch_existing_orders"
                ) as fetch:
                    with self.assertRaises(ValueError) as error:
                        run_pipeline(payload, reference_date=reference)
                self.assertEqual(str(error.exception), expected)
                ledgers.assert_not_called()
                fetch.assert_not_called()

    def test_current_month_last_day_is_allowed(self):
        payload = load_payload()
        payload["planSetInfo"]["preStartDate"] = "2026-11-30 23:59:59"
        result = run_pipeline(payload, [], reference_date="2026-11-01")
        self.assertIn(result["entry"], {"normal", "insertRework", "forceInsert"})

    def test_scheduled_guid_uses_actual_start_year(self):
        self.assertEqual(
            _scheduled_guid({
                "work_order_guid": "tms_2026_abc123",
                "start_date": "2027-01-03 08:30:00",
            }),
            "tms_2027_abc123",
        )
        self.assertEqual(
            _scheduled_guid({
                "work_order_guid": "tms_2026_abc123",
                "start_date": None,
            }),
            "tms_2026_abc123",
        )

    @staticmethod
    def _current_month_payload() -> dict:
        payload = load_payload()
        strategy = deepcopy(payload["planStrategyList"][0])
        template = strategy["planList"][0]
        plans = []
        for suffix, start, end in (
            ("past", "2026-11-01 00:00:00", "2026-11-10 23:59:59"),
            ("spanning-today", "2026-11-01 00:00:00", "2026-11-30 23:59:59"),
            ("inside", "2026-11-20 00:00:00", "2026-11-30 23:59:59"),
            ("cross", "2026-11-20 00:00:00", "2026-12-15 23:59:59"),
            ("future", "2026-12-01 00:00:00", "2026-12-15 23:59:59"),
        ):
            plan = deepcopy(template)
            plan["planGuid"] = f"month-plan-{suffix}"
            plan["planNo"] = f"MONTH-{suffix.upper()}"
            plan["preStartDate"] = start
            plan["preEndDate"] = end
            plans.append(plan)
        strategy["planList"] = plans
        payload["planStrategyList"] = [strategy]
        payload["_scheduleReferenceDate"] = "2026-11-15"
        return payload

    def test_only_current_month_plans_are_split_and_cross_month_is_clipped(self):
        payload = self._current_month_payload()

        orders, _, _ = split_all(payload)

        self.assertEqual(
            {order["plan_guid"] for order in orders},
            {"month-plan-spanning-today", "month-plan-inside", "month-plan-cross"},
        )
        spanning_orders = [
            order for order in orders
            if order["plan_guid"] == "month-plan-spanning-today"
        ]
        self.assertTrue(spanning_orders)
        self.assertTrue(all(
            order["pre_start_date"] == "2026-11-15 00:00:00"
            for order in spanning_orders
        ))
        cross_orders = [
            order for order in orders if order["plan_guid"] == "month-plan-cross"
        ]
        self.assertTrue(cross_orders)
        self.assertTrue(all(
            order["pre_end_date"] == "2026-11-30 23:59:59"
            for order in cross_orders
        ))

    def test_future_plan_is_preserved_without_orders(self):
        payload = self._current_month_payload()

        result = run_pipeline(payload, [], enforce_quota=False)

        plans = {
            plan["planGuid"]: plan
            for plan in result["planStrategyList"][0]["planList"]
        }
        self.assertEqual(plans["month-plan-future"]["workOrders"], [])
        self.assertEqual(plans["month-plan-future"]["workOrderCount"], 0)
        self.assertEqual(
            plans["month-plan-future"]["preStartDate"],
            "2026-12-01 00:00:00",
        )
        self.assertTrue(plans["month-plan-cross"]["workOrders"])
        self.assertEqual(
            plans["month-plan-cross"]["preEndDate"],
            "2026-12-15 23:59:59",
        )
        self.assertTrue(all(
            order["preEndDate"] == "2026-11-30 23:59:59"
            for order in plans["month-plan-cross"]["workOrders"]
        ))

    def test_existing_orders_are_queried_for_the_whole_current_month(self):
        payload = self._current_month_payload()

        with patch(
            "agents.work_order_scheduling.split_and_schedule.service."
            "rework_orders.fetch_existing_orders",
            return_value=[],
        ) as fetch:
            run_pipeline(payload, enforce_quota=False)

        fetch.assert_called_once_with(
            "2026-11-01 00:00:00", "2026-11-30 23:59:59")

    def test_approval_scenario_mocks_cover_all_three_outcomes(self):
        scenarios = {
            "normal_full.json": {
                "entry": "normal",
                "variant": "ready",
                "approveLabel": "确认创建机场与人工工单",
            },
            "reworked_full.json": {
                "entry": "insertRework",
                "variant": "reworked",
                "approveLabel": "确认创建并更新旧单",
            },
            "force_insert_full.json": {
                "entry": "forceInsert",
                "variant": "force_insert",
                "approveLabel": "确认强插",
            },
        }

        for filename, expected in scenarios.items():
            with self.subTest(filename=filename):
                payload = json.loads(
                    (APPROVAL_SCENARIOS_DIR / filename).read_text(encoding="utf-8"))
                result = run_pipeline(
                    payload, payload["mockExistingRows"], enforce_quota=False)
                view = _confirmation_view(result)

                self.assertEqual(result["entry"], expected["entry"])
                self.assertEqual(view["variant"], expected["variant"])
                self.assertEqual(view["approveLabel"], expected["approveLabel"])
                self.assertEqual(view["rejectLabel"], "取消")

                work_orders = [
                    order
                    for strategy in result["planStrategyList"]
                    for plan in strategy["planList"]
                    for order in plan["workOrders"]
                ]
                self.assertTrue(work_orders)
                for order in work_orders:
                    if order["inspectionMethod"] == "2":
                        self.assertEqual(order["arrangeStatus"], "人工排期")
                    elif expected["entry"] == "forceInsert" and (
                        order["forceInserted"]
                        or not order["startDate"]
                        or not order["endDate"]
                    ):
                        self.assertEqual(order["arrangeStatus"], "待强插")
                    else:
                        self.assertEqual(order["arrangeStatus"], "可安排")

                if expected["entry"] == "insertRework":
                    self.assertEqual(result["impactChains"]["stats"]["roundCounts"], [2])
                    self.assertEqual(result["impactChains"]["stats"]["updatedOldCount"], 2)
                    self.assertTrue(result["impactChains"]["stats"]["allChainsCompleted"])
                elif expected["entry"] == "forceInsert":
                    self.assertEqual(len(result["forceProposals"]), 1)

    def test_impact_chains_keep_complete_rounds_and_window_checks(self):
        pending = SimpleNamespace(old_orders=[
            {
                "work_order_guid": "B",
                "start_date": "2026-11-21 08:30:00",
                "end_date": "2026-11-21 09:30:00",
                "pre_start_date": "2026-11-21 00:00:00",
                "pre_end_date": "2026-11-22 23:59:59",
                "raw": {
                    "workOrderGuid": "B", "workOrderNo": "ZQ-B",
                    "planGuid": "old-plan-b", "planNo": "OLD-PLAN-B",
                    "planSetName": "旧计划集B", "cycleParentDeviceName": "黄新线",
                    "professionalCategory": "tms", "workNature": "2",
                    "workNatureSub": "t-rcxs", "equipName": "昔岭机场",
                    "cycleAirportGuid": "ap-a", "secondNum": 3600,
                    "workOrderStatus": "9", "timePeriod": "08:30:00-17:30:00",
                },
            },
            {
                "work_order_guid": "D",
                "start_date": "2026-11-21 09:30:00",
                "end_date": "2026-11-21 10:30:00",
                "pre_start_date": "2026-11-21 00:00:00",
                "pre_end_date": "2026-11-22 23:59:59",
                "raw": {"workOrderGuid": "D", "workOrderNo": "ZQ-D"},
            },
        ])
        result = SimpleNamespace(
            new_orders_out=[{
                "work_order_guid": "C",
                "plan": {"planGuid": "plan-c", "planNo": "PLAN-C"},
            }],
            rework_steps=[
                ReworkStep("C", "B", "2026-11-21 08:30:00",
                           "2026-11-21 09:30:00", "2026-11-22 08:30:00",
                           "2026-11-22 09:30:00"),
                ReworkStep("B", "D", "2026-11-21 09:30:00",
                           "2026-11-21 10:30:00", "2026-11-22 09:30:00",
                           "2026-11-22 10:30:00"),
            ],
            entry="insert_rework",
        )

        chains = _impact_chains({"planSetInfo": {}}, pending, result)

        self.assertEqual(chains["stats"]["chainCount"], 1)
        self.assertEqual(chains["stats"]["roundCounts"], [2])
        self.assertEqual(chains["stats"]["updatedOldCount"], 2)
        self.assertTrue(chains["stats"]["allChainsCompleted"])
        self.assertTrue(chains["stats"]["allPlacedWithinWindow"])
        self.assertEqual(len(chains["list"][0]["nodes"]), 2)
        self.assertEqual(chains["list"][0]["nodes"][1]["round"], 2)
        self.assertEqual(chains["list"][0]["nodes"][1]["relation"], "indirect")
        chain = chains["list"][0]
        self.assertEqual(chain["planStartDate"], None)
        self.assertEqual(chain["nodes"][0]["jobObject"], "黄新线")
        self.assertEqual(chain["nodes"][0]["professionalCategoryZh"], "输电")
        self.assertEqual(chain["nodes"][0]["workNatureZh"], "通道")
        self.assertEqual(chain["nodes"][0]["resultDesc"], "继续影响下一张旧单")

    def test_full_flow_offline(self):
        out = run_pipeline(load_payload(), [raw_order("old-1")])
        self.assertEqual(set(out), {"planSetInfo", "planStrategyList", "oldWorkOrders",
                                    "impactChains", "entry", "forceProposals", "warnings"})
        # 计划包 2（planStrategyList 条数）/ 计划 7（planList 总数）/ 新工单 16 / 明细 78
        ps = out["planSetInfo"]
        self.assertEqual((ps["planPackageCount"], ps["planCount"], ps["workOrderCount"]), (2, 7, 16))
        new_orders = [o for s in out["planStrategyList"] for p in s["planList"]
                      for o in p.get("workOrders", [])]
        self.assertEqual(len(new_orders), 16)
        self.assertEqual(sum(len(o.get("details", [])) for o in new_orders), 78)
        self.assertEqual(out["oldWorkOrders"], [])
        self.assertIn(out["entry"], {"normal", "insert_rework", "force_insert"})

    def test_new_orders_use_plan_set_profession_and_work_nature(self):
        payload = load_payload()
        payload["_scheduleReferenceDate"] = "2026-11-01"
        payload["planSetInfo"].update({
            "speciality": "dms",
            "workNature": "101",
            "workNatureSub": "d-rcxs",
        })

        out = run_pipeline(payload, [], enforce_quota=False)

        new_orders = [
            order
            for strategy in out["planStrategyList"]
            for plan in strategy["planList"]
            for order in plan["workOrders"]
        ]
        plans = [
            plan
            for strategy in out["planStrategyList"]
            for plan in strategy["planList"]
        ]
        self.assertTrue(plans)
        self.assertTrue(all(
            plan["speciality"] == "dms"
            and plan["workNature"] == "101"
            and plan["workNatureSub"] == "d-rcxs"
            for plan in plans
        ))
        self.assertTrue(new_orders)
        self.assertTrue(all(
            order["professionalCategory"] == "dms"
            and order["sortType"] == "3"
            and order["workNature"] == "101"
            and order["workNatureSub"] == "d-rcxs"
            for order in new_orders
        ))

    def test_old_order_output_preserves_non_time_fields(self):
        payload = json.loads(
            (APPROVAL_SCENARIOS_DIR / "reworked_full.json").read_text(encoding="utf-8"))
        payload["mockExistingRows"][0]["cycleParentDeviceName"] = "黄新线"
        result = run_pipeline(payload, payload["mockExistingRows"], enforce_quota=False)

        old = result["oldWorkOrders"][0]
        self.assertEqual(old["jobObject"], "黄新线")
        self.assertEqual(old["workObjName"], "黄新线")
        self.assertEqual(old["cycleAirportGuid"], "mock-airport-001")
        self.assertEqual(old["preStartDate"], "2026-12-01 00:00:00")
        self.assertEqual(old["preEndDate"], "2026-12-02 23:59:59")
        self.assertEqual(old["timePeriod"], "08:30:00-09:30:00")
        self.assertNotEqual(old["oldStartDate"], old["startDate"])

        chain = result["impactChains"]["list"][0]
        self.assertEqual(chain["planStartDate"], "2026-12-01 00:00:00")
        self.assertEqual(chain["planEndDate"], "2026-12-01 23:59:59")
        self.assertEqual(chain["timePeriod"], "08:30:00-09:30:00")
        self.assertEqual(chain["preStartDate"], chain["planStartDate"])
        self.assertEqual(chain["preEndDate"], chain["planEndDate"])
        self.assertEqual(chain["rootWorkOrderGuid"], chain["nodes"][0]["preemptedBy"])
        self.assertEqual(chain["nodes"][0]["jobObject"], "黄新线")
        self.assertEqual(chain["nodes"][0]["resultDesc"], "继续影响下一张旧单")
        self.assertEqual(chain["nodes"][1]["resultDesc"], "已排妥")

    def test_old_order_output_only_contains_time_changes(self):
        payload = json.loads(
            (APPROVAL_SCENARIOS_DIR / "normal_full.json").read_text(encoding="utf-8"))
        unchanged = raw_order("unchanged-old")
        unchanged["startDate"] = "2026-12-31 08:30:00"
        unchanged["endDate"] = "2026-12-31 09:30:00"
        result = run_pipeline(payload, [unchanged], enforce_quota=False)

        self.assertEqual(result["entry"], "normal")
        self.assertEqual(result["oldWorkOrders"], [])

    def test_duplicate_strategy_devices_are_deduplicated_with_warning(self):
        payload = load_payload()
        payload["_scheduleReferenceDate"] = "2026-11-01"
        payload["planStrategyList"][0]["deviceList"] = (
            payload["planStrategyList"][0]["deviceList"] * 2)

        result = run_pipeline(payload, [], enforce_quota=False)

        affected_plans = result["planStrategyList"][0]["planList"]
        self.assertTrue(affected_plans)
        for plan in affected_plans:
            device_guids = [
                detail["deviceGuid"]
                for order in plan["workOrders"]
                for detail in order["details"]
            ]
            self.assertEqual(len(device_guids), len(set(device_guids)))
        reasons = [
            order["scheduleReason"]
            for plan in affected_plans
            for order in plan["workOrders"]
            if order.get("scheduleReason")
        ]
        self.assertTrue(any(
            "策略设备清单存在重复设备，已按设备GUID保留第一条" in reason
            for reason in reasons
        ))


if __name__ == "__main__":
    unittest.main(verbosity=2)
