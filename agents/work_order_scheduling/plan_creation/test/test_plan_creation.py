"""计划创建字段组装与工具契约测试。"""

import json
import unittest
from datetime import date
from unittest.mock import patch

from core.artifacts import MemoryArtifactStore, bind_artifact_store, materialize_artifact_delivery
from core.registry import AgentRegistry
from agents.work_order_scheduling.plan_creation.prompts import SYSTEM_PROMPT
from agents.work_order_scheduling.plan_creation.service import assemble_plan, calculate_plan_date
from agents.work_order_scheduling.plan_creation.tools import (
    TOOLS,
    assemble_plan_creation,
    calculate_plan_calendar_date,
    get_plan_lines,
    get_plan_ownership_units,
    get_plan_projects,
    get_plan_voltage_levels,
    get_work_nature_tree,
    request_plan_fields,
    request_plan_area_selection,
    _request_plan_fields,
    _request_plan_area_selection,
    get_route_type_tree,
    get_selectable_route_types,
    _work_nature_remark,
    _TREE_LINE_CACHE,
    _VOLTAGE_LEVEL_CACHE,
    _LINE_AREA_CACHE,
    _AREA_CACHE,
    _plan_work_nature_tree,
    _plan_frequency_name,
    _work_nature_candidates,
    _work_nature_matches,
)


BASE_INPUT = {
    "plan_set_name": "示例计划",
    "professional": "输电",
    "work_nature": "1",
    "work_nature_sub": "d-example",
    "pre_start_date": "2027-01-01",
    "pre_end_date": "2027-01-31",
}

WORK_NATURE_TREE = [{
    "dictKey": "channel-parent",
    "children": [{
        "dictKey": "d-example",
        "dictValue": "通道巡检",
        "remark": "2",
        "children": [],
    }],
}]
LINE_TOOL_INPUT = {
    "voltage_level": "AC110kV",
    "voltage_parent_guid": "100112102106",
    "line_guids": ["4379ac443c28425898e0b73b95fabcf7"],
}
LINE_RESPONSE = [{
    "lineName": "b测试输电线路0709",
    "lineGuid": "4379ac443c28425898e0b73b95fabcf7",
}]
TREE_RESPONSE = [{
    "guid": "100112102106",
    "name": "测试单位",
    "parentGuid": "100",
    "nextNodeNum": "1",
    "children": [{
        "guid": "100112102106_AC35kV",
        "parentGuid": "100112102106",
        "nextNodeNum": "1",
        "name": "交流35kV",
        "cuGuid": "AC35kV",
        "nodeType": "level",
        "children": [{
            "guid": "tree-line-1",
            "parentGuid": "100112102106_AC35kV",
            "nextNodeNum": "0",
            "name": "测试线路",
            "cuGuid": "100112102106_AC35kV_tree-line-1",
            "nodeType": "line",
        }],
    }],
}, {
    "guid": "empty-dept",
    "nextNodeNum": "0",
    "name": "无线路单位",
    "children": [],
}]


def tree_response_for(lines, voltage_level="AC110kV", parent_guid="100112102106"):
    return [{
        "guid": parent_guid,
        "nextNodeNum": "1",
        "children": [{
            "guid": f"{parent_guid}_{voltage_level}",
            "parentGuid": parent_guid,
            "nextNodeNum": str(len(lines)),
            "name": voltage_level,
            "cuGuid": voltage_level,
            "nodeType": "level",
            "children": [
                {
                    "guid": item["lineGuid"],
                    "name": item["lineName"],
                    "nodeType": "line",
                }
                for item in lines
            ],
        }],
    }]


class TestPlanAssembly(unittest.TestCase):
    def setUp(self):
        _TREE_LINE_CACHE.clear()
        _VOLTAGE_LEVEL_CACHE.clear()
        _LINE_AREA_CACHE.clear()
        _AREA_CACHE.clear()

    def _cache_lines(self, lines, *, category="tms", area_code="100112102106", area_name="测试单位"):
        cached = [
            {
                **line,
                "voltageLevel": "AC110kV",
                "setAreaCode": area_code,
                "areaName": area_name,
            }
            for line in lines
        ]
        _TREE_LINE_CACHE[(category, "AC110kV", area_code)] = cached
        _AREA_CACHE[(category, "AC110kV", area_code)] = {
            "setAreaCode": area_code,
            "areaName": area_name,
        }
        for line in cached:
            _LINE_AREA_CACHE[(category, line["lineGuid"])] = line

    @patch(
        "agents.work_order_scheduling.plan_creation.service._business_today",
        return_value=date(2026, 12, 16),
    )
    def test_structured_calendar_calculation(self, _today):
        self.assertEqual(
            calculate_plan_date(boundary="月末")["date"], "2026-12-31"
        )
        self.assertEqual(
            calculate_plan_date(offset_months=1, boundary="月末")["date"],
            "2027-01-31",
        )
        self.assertEqual(
            calculate_plan_date(offset_years=1, boundary="季度末")["date"],
            "2027-12-31",
        )

    @patch(
        "agents.work_order_scheduling.plan_creation.service._business_today",
        return_value=date(2026, 12, 22),
    )
    def test_next_month_specific_day(self, _today):
        self.assertEqual(
            calculate_plan_date(offset_months=1, day_of_month=18)["date"],
            "2027-01-18",
        )

    @patch(
        "agents.work_order_scheduling.plan_creation.service._business_today",
        return_value=date(2026, 1, 22),
    )
    def test_invalid_day_of_month_is_rejected(self, _today):
        with self.assertRaisesRegex(ValueError, "没有30号"):
            calculate_plan_date(offset_months=1, day_of_month=30)

    def test_weekly_fixed_plan_uses_word_contract_fields(self):
        result = assemble_plan(
            **BASE_INPUT,
            inspection_frequency="周",
            execution_mode="固定天",
            weekly_days=[5, 1, 3, 3],
            daily_inspection_frequency=2,
            time_periods=["08:30-12:00", "13:30:00-17:30:00"],
            picture_type="红外",
        )

        self.assertEqual(result["speciality"], "tms")
        self.assertEqual(result["weeklyFrequency"], "1,3,5")
        self.assertEqual(result["dailyInspectionFrequency"], "2")
        self.assertEqual(
            result["timePeriod"],
            "08:30:00-12:00:00;13:30:00-17:30:00",
        )
        self.assertEqual(result["pictureType"], "0")
        self.assertEqual(result["lineList"], [])

    def test_picture_type_business_codes(self):
        cases = {
            "可见光": "1",
            "红外": "0",
            "可见光和红外": "2",
            "可见光、红外": "2",
            "可见光+红外": "2",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                result = assemble_plan(
                    **BASE_INPUT,
                    inspection_frequency="天",
                    picture_type=source,
                )
                self.assertEqual(result["pictureType"], expected)

    def test_picture_type_defaults_to_visible_light(self):
        result = assemble_plan(**BASE_INPUT, inspection_frequency="天")
        self.assertEqual(result["pictureType"], "1")

    def test_natural_time_period_separators_are_normalized(self):
        result = assemble_plan(
            **BASE_INPUT,
            inspection_frequency="天",
            time_periods=[
                "08：30 至 12：00；13:30~17:30",
                "18:30 — 20:00",
            ],
        )
        self.assertEqual(
            result["timePeriod"],
            "08:30:00-12:00:00;13:30:00-17:30:00;18:30:00-20:00:00",
        )
        self.assertEqual(result["dailyInspectionFrequency"], "3")

    def test_multiple_time_periods_override_daily_frequency_with_period_count(self):
        result = assemble_plan(
            **BASE_INPUT,
            inspection_frequency="天",
            daily_inspection_frequency=1,
            time_periods=["08:30-12:00", "13:30-17:30"],
        )
        self.assertEqual(result["dailyInspectionFrequency"], "2")

    def test_single_time_period_preserves_explicit_daily_frequency(self):
        result = assemble_plan(
            **BASE_INPUT,
            inspection_frequency="天",
            daily_inspection_frequency=2,
            time_periods=["08:30-17:30"],
        )
        self.assertEqual(result["dailyInspectionFrequency"], "2")

    def test_named_time_periods_are_normalized(self):
        cases = {
            "默认": "08:30:00-17:30:00",
            "全天": "08:30:00-17:30:00",
            "上午": "08:30:00-12:00:00",
            "下午": "12:00:00-17:30:00",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                result = assemble_plan(
                    **BASE_INPUT,
                    inspection_frequency="天",
                    time_periods=[source],
                )
                self.assertEqual(result["timePeriod"], expected)

    def test_invalid_time_period_is_still_rejected(self):
        with self.assertRaisesRegex(ValueError, "巡检时段"):
            assemble_plan(
                **BASE_INPUT,
                inspection_frequency="天",
                time_periods=["下午到晚上"],
            )

    def test_monthly_random_defaults_to_once(self):
        result = assemble_plan(**BASE_INPUT, inspection_frequency="月")
        self.assertEqual(result["executionMode"], "随机天")
        self.assertEqual(result["randomInspectionTimes"], "1")
        self.assertEqual(result["dailyInspectionFrequency"], "1")
        self.assertEqual(result["timePeriod"], "08:30:00-17:30:00")

    def test_weekly_without_weekdays_defaults_to_random_once(self):
        result = assemble_plan(**BASE_INPUT, inspection_frequency="每周")
        self.assertEqual(result["executionMode"], "随机天")
        self.assertEqual(result["randomInspectionTimes"], "1")
        self.assertNotIn("weeklyFrequency", result)

    def test_natural_frequency_phrases_are_normalized(self):
        cases = {
            "每周巡检一次": "周",
            "按周随机执行": "周",
            "每月随机两次": "月",
            "整个周期随机执行": "周期内",
            "weekly": "周",
            "monthly": "月",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                result = assemble_plan(
                    **BASE_INPUT,
                    inspection_frequency=source,
                )
                self.assertEqual(result["inspectionFrequency"], expected)

    def test_frequency_text_can_supply_fixed_execution_mode(self):
        result = assemble_plan(
            **BASE_INPUT,
            inspection_frequency="周固定",
            weekly_days=[2, 4],
        )
        self.assertEqual(result["executionMode"], "固定天")
        self.assertEqual(result["weeklyFrequency"], "2,4")

    def test_unsupported_quarter_frequency_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "巡检时间维度"):
            assemble_plan(**BASE_INPUT, inspection_frequency="每季度")

    def test_cycle_defaults_to_once(self):
        result = assemble_plan(**BASE_INPUT, inspection_frequency="周期内")
        self.assertEqual(result["withinCycleTimes"], "1")

    def test_assemble_tool_defaults_missing_frequency_to_once_per_cycle(self):
        schema = assemble_plan_creation.args_schema.model_json_schema()
        self.assertNotIn("inspection_frequency", schema.get("required", []))
        self.assertEqual(
            schema["properties"]["inspection_frequency"]["default"],
            "周期内",
        )

    def test_cycle_uses_explicit_execution_count(self):
        result = assemble_plan(
            **BASE_INPUT,
            inspection_frequency="周期内",
            within_cycle_times=4,
        )
        self.assertEqual(result["withinCycleTimes"], "4")

    @patch(
        "agents.work_order_scheduling.plan_creation.service._business_today",
        return_value=date(2026, 12, 16),
    )
    def test_today_is_resolved_by_business_timezone_in_assembler(self, _today):
        result = assemble_plan(
            **{
                **BASE_INPUT,
                "pre_start_date": "今天",
                "pre_end_date": "2026.12.31",
            },
            inspection_frequency="周",
        )
        self.assertEqual(result["preStartDate"], "2026-12-16 00:00:00")
        self.assertEqual(result["preEndDate"], "2026-12-31 23:59:59")
        self.assertEqual(result["executionMode"], "随机天")
        self.assertEqual(result["randomInspectionTimes"], "1")

    @patch(
        "agents.work_order_scheduling.plan_creation.service._business_today",
        return_value=date(2026, 12, 22),
    )
    def test_chinese_month_day_range_uses_current_business_year(self, _today):
        result = assemble_plan(
            **{
                **BASE_INPUT,
                "pre_start_date": "12月20日",
                "pre_end_date": "12月30日",
            },
            inspection_frequency="天",
        )
        self.assertEqual(result["preStartDate"], "2026-12-20 00:00:00")
        self.assertEqual(result["preEndDate"], "2026-12-30 23:59:59")

    @patch(
        "agents.work_order_scheduling.plan_creation.service._business_today",
        return_value=date(2026, 12, 22),
    )
    def test_yearless_chinese_date_range_rolls_end_into_next_year(self, _today):
        result = assemble_plan(
            **{
                **BASE_INPUT,
                "pre_start_date": "12月30日",
                "pre_end_date": "1月5日",
            },
            inspection_frequency="天",
        )
        self.assertEqual(result["preStartDate"], "2026-12-30 00:00:00")
        self.assertEqual(result["preEndDate"], "2027-01-05 23:59:59")

    def test_chinese_date_with_explicit_year_is_supported(self):
        result = assemble_plan(
            **{
                **BASE_INPUT,
                "pre_start_date": "2027年1月5日",
                "pre_end_date": "2027年1月6日",
            },
            inspection_frequency="天",
        )
        self.assertEqual(result["preStartDate"], "2027-01-05 00:00:00")
        self.assertEqual(result["preEndDate"], "2027-01-06 23:59:59")

    def test_custom_month_interval_is_supported(self):
        result = assemble_plan(
            **BASE_INPUT,
            inspection_frequency="自定义",
            custom_interval_value=3,
            custom_interval_unit="月",
        )
        self.assertEqual(result["customIntervalMonths"], 3)
        self.assertNotIn("customIntervalDays", result)

    def test_fixed_week_requires_weekdays(self):
        with self.assertRaisesRegex(ValueError, "周几"):
            assemble_plan(
                **BASE_INPUT,
                inspection_frequency="周",
                execution_mode="固定天",
            )

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_artifact_tool_delivers_full_plan_to_frontend(self, get_client):
        self._cache_lines(LINE_RESPONSE)
        get_client.return_value.get.return_value = {"code": 200, "data": WORK_NATURE_TREE}
        get_client.return_value.post.return_value = {"code": 200, "data": LINE_RESPONSE}
        store = MemoryArtifactStore()
        run_id = store.begin_run("test-thread")
        tool = bind_artifact_store(assemble_plan_creation, store, "plan_creation")
        response = json.loads(tool.invoke(
            {**BASE_INPUT, **LINE_TOOL_INPUT, "inspection_frequency": "天"},
            config={"configurable": {
                "thread_id": "test-thread",
                "artifact_run_id": run_id,
            }},
        ))
        delivered = materialize_artifact_delivery(store, "test-thread", run_id)

        self.assertEqual(response["artifact"]["type"], "plan_creation")
        self.assertEqual(delivered[0][1]["inspectionFrequency"], "天")
        self.assertEqual(delivered[0][1]["workNature"], "2")
        self.assertEqual(delivered[0][1]["workNatureSub"], "d-example")
        self.assertNotEqual(
            delivered[0][1]["workNature"], delivered[0][1]["workNatureSub"]
        )
        self.assertEqual(delivered[0][1]["lineList"], [{
            "jobObjectGuid": "4379ac443c28425898e0b73b95fabcf7",
            "voltageLevel": "AC110kV",
            "jobObject": "b测试输电线路0709",
        }])
        self.assertEqual(delivered[0][1]["setAreaCode"], "100112102106")
        self.assertNotIn("areaCode", delivered[0][1])
        self.assertEqual(
            delivered[0][1]["planSetName"],
            "2027年测试单位输电通道巡检每天1次增补",
        )
        self.assertEqual(delivered[0][0].producer, "plan_creation")
        self.assertNotIn(
            "/api/main-cycle-server/projectTree/getLineObjectListByLineGuids",
            [call.args[0] for call in get_client.return_value.post.call_args_list],
        )

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_sms_uses_tree_line_when_object_response_omits_it(self, get_client):
        cached_line = {
            "lineGuid": "tree-line-1",
            "lineName": "测试变电线路",
            "voltageLevel": "AC35kV",
            "setAreaCode": "100112102106",
            "areaName": "测试单位",
        }
        _TREE_LINE_CACHE[("sms", "AC35kV", "100112102106")] = [cached_line]
        _LINE_AREA_CACHE[("sms", "tree-line-1")] = cached_line
        get_client.return_value.get.return_value = {"code": 200, "data": WORK_NATURE_TREE}
        get_client.return_value.post.return_value = {
            "code": 200, "data": {"records": []},
        }
        store = MemoryArtifactStore()
        run_id = store.begin_run("sms-thread")
        tool = bind_artifact_store(assemble_plan_creation, store, "plan_creation")

        tool.invoke({
            **BASE_INPUT,
            "professional": "变电",
            "inspection_frequency": "天",
            "voltage_level": "AC35kV",
            "voltage_parent_guid": "100112102106",
            "line_guids": ["tree-line-1"],
        }, config={"configurable": {
            "thread_id": "sms-thread", "artifact_run_id": run_id,
        }})

        delivered = materialize_artifact_delivery(store, "sms-thread", run_id)
        self.assertEqual(delivered[0][1]["lineList"], [{
            "jobObjectGuid": "tree-line-1",
            "voltageLevel": "AC35kV",
            "jobObject": "测试变电线路",
        }])
        get_client.return_value.post.assert_not_called()

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_artifact_tool_rejects_unknown_line_guid(self, get_client):
        self._cache_lines(LINE_RESPONSE)
        get_client.return_value.get.return_value = {"code": 200, "data": WORK_NATURE_TREE}
        get_client.return_value.post.return_value = {
            "code": 200, "data": tree_response_for(LINE_RESPONSE),
        }
        store = MemoryArtifactStore()
        run_id = store.begin_run("test-thread")
        tool = bind_artifact_store(assemble_plan_creation, store, "plan_creation")
        with self.assertRaisesRegex(ValueError, "不属于已查询的单位和电压分组"):
            tool.invoke(
                {
                    **BASE_INPUT,
                    **LINE_TOOL_INPUT,
                    "line_guids": ["invented-line-guid"],
                    "inspection_frequency": "天",
                },
                config={"configurable": {
                    "thread_id": "test-thread",
                    "artifact_run_id": run_id,
                }},
            )

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_artifact_tool_can_select_line_beyond_candidate_limit(self, get_client):
        lines = [
            {"lineName": f"测试线路{index:02d}", "lineGuid": f"line-{index:02d}"}
            for index in range(25)
        ]
        self._cache_lines(lines)
        get_client.return_value.get.return_value = {"code": 200, "data": WORK_NATURE_TREE}
        get_client.return_value.post.return_value = {"code": 200, "data": lines}
        store = MemoryArtifactStore()
        run_id = store.begin_run("test-thread")
        tool = bind_artifact_store(assemble_plan_creation, store, "plan_creation")
        tool.invoke(
            {
                **BASE_INPUT,
                **LINE_TOOL_INPUT,
                "line_guids": ["line-24"],
                "inspection_frequency": "天",
            },
            config={"configurable": {
                "thread_id": "test-thread",
                "artifact_run_id": run_id,
            }},
        )
        delivered = materialize_artifact_delivery(store, "test-thread", run_id)
        self.assertEqual(delivered[0][1]["lineList"], [{
            "jobObjectGuid": "line-24",
            "voltageLevel": "AC110kV",
            "jobObject": "测试线路24",
        }])

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_artifact_tool_selects_all_lines_without_name(self, get_client):
        lines = [
            {"lineName": f"测试线路{index:02d}", "lineGuid": f"line-{index:02d}"}
            for index in range(25)
        ]
        self._cache_lines(lines)
        get_client.return_value.get.return_value = {
            "code": 200, "data": WORK_NATURE_TREE,
        }
        get_client.return_value.post.return_value = {"code": 200, "data": lines}
        store = MemoryArtifactStore()
        run_id = store.begin_run("all-lines-thread")
        tool = bind_artifact_store(assemble_plan_creation, store, "plan_creation")

        tool.invoke(
            {
                **BASE_INPUT,
                **LINE_TOOL_INPUT,
                "line_guids": [],
                "select_all_lines": True,
                "inspection_frequency": "天",
            },
            config={"configurable": {
                "thread_id": "all-lines-thread", "artifact_run_id": run_id,
            }},
        )

        delivered = materialize_artifact_delivery(
            store, "all-lines-thread", run_id,
        )
        self.assertEqual(len(delivered[0][1]["lineList"]), 25)
        self.assertEqual(
            [line["jobObjectGuid"] for line in delivered[0][1]["lineList"]],
            [f"line-{index:02d}" for index in range(25)],
        )
        self.assertNotIn(
            "/api/main-cycle-server/projectTree/getLineObjectListByLineGuids",
            [call.args[0] for call in get_client.return_value.post.call_args_list],
        )

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_transmission_builds_line_list_without_tower_lookup(self, get_client):
        lines = [
            {"lineName": "测试输电线路1021-6", "lineGuid": "sdcsxl1021006"},
            {"lineName": "测试输电线路1021-7", "lineGuid": "sdcsxl1021007"},
        ]
        self._cache_lines(lines)
        get_client.return_value.get.return_value = {
            "code": 200, "data": WORK_NATURE_TREE,
        }
        get_client.return_value.post.return_value = {"code": 200, "data": lines}
        store = MemoryArtifactStore()
        run_id = store.begin_run("partial-objects-thread")
        tool = bind_artifact_store(assemble_plan_creation, store, "plan_creation")

        tool.invoke({
            **BASE_INPUT,
            **LINE_TOOL_INPUT,
            "line_guids": [],
            "select_all_lines": True,
            "inspection_frequency": "周",
            "execution_mode": "固定天",
            "weekly_days": [3],
            "time_periods": ["上午"],
        }, config={"configurable": {
            "thread_id": "partial-objects-thread", "artifact_run_id": run_id,
        }})

        delivered = materialize_artifact_delivery(
            store, "partial-objects-thread", run_id,
        )
        self.assertEqual(
            [line["jobObjectGuid"] for line in delivered[0][1]["lineList"]],
            ["sdcsxl1021006", "sdcsxl1021007"],
        )
        self.assertEqual(
            [line["jobObject"] for line in delivered[0][1]["lineList"]],
            ["测试输电线路1021-6", "测试输电线路1021-7"],
        )
        get_client.return_value.post.assert_called_once_with(
            "/api/data-server/imageLib/getImageLibLineList",
            {
                "professionalCategory": "tms",
                "voltageLevel": "AC110kV",
                "parentGuid": "100112102106",
                "towerTag": "",
            },
        )

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_artifact_tool_rejects_lines_from_multiple_units(self, get_client):
        first = {
            "lineGuid": "line-1", "lineName": "线路一", "voltageLevel": "AC110kV",
            "setAreaCode": "unit-1", "areaName": "单位一",
        }
        second = {
            "lineGuid": "line-2", "lineName": "线路二", "voltageLevel": "AC110kV",
            "setAreaCode": "unit-2", "areaName": "单位二",
        }
        _TREE_LINE_CACHE[("dms", "AC110kV", "100112102106")] = [first, second]
        _LINE_AREA_CACHE[("dms", "line-1")] = first
        _LINE_AREA_CACHE[("dms", "line-2")] = second
        get_client.return_value.get.return_value = {"code": 200, "data": WORK_NATURE_TREE}
        store = MemoryArtifactStore()
        tool = bind_artifact_store(assemble_plan_creation, store, "plan_creation")

        with self.assertRaisesRegex(ValueError, "属于多个单位"):
            tool.invoke({
                **BASE_INPUT, **LINE_TOOL_INPUT, "professional": "配电",
                "line_guids": ["line-1", "line-2"],
                "inspection_frequency": "天",
            })

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_selected_unit_filters_out_other_unit_lines(self, get_client):
        first = {
            "lineGuid": "line-1", "lineName": "线路一", "voltageLevel": "AC110kV",
            "setAreaCode": "unit-1", "areaName": "单位一",
        }
        second = {
            "lineGuid": "line-2", "lineName": "线路二", "voltageLevel": "AC110kV",
            "setAreaCode": "unit-2", "areaName": "单位二",
        }
        _TREE_LINE_CACHE[("dms", "AC110kV", "100112102106")] = [first, second]
        _LINE_AREA_CACHE[("dms", "line-1")] = first
        _LINE_AREA_CACHE[("dms", "line-2")] = second
        get_client.return_value.get.return_value = {"code": 200, "data": WORK_NATURE_TREE}
        get_client.return_value.post.return_value = {"code": 200, "data": [
            {"lineGuid": "line-1", "lineName": "线路一"},
        ]}
        store = MemoryArtifactStore()
        run_id = store.begin_run("unit-thread")
        tool = bind_artifact_store(assemble_plan_creation, store, "plan_creation")

        tool.invoke({
            **BASE_INPUT, **LINE_TOOL_INPUT, "professional": "配电",
            "line_guids": ["line-1", "line-2"],
            "set_area_code": "unit-1",
            "inspection_frequency": "天",
        }, config={"configurable": {
            "thread_id": "unit-thread", "artifact_run_id": run_id,
        }})

        delivered = materialize_artifact_delivery(store, "unit-thread", run_id)
        self.assertEqual(delivered[0][1]["setAreaCode"], "unit-1")
        self.assertEqual([line["jobObjectGuid"] for line in delivered[0][1]["lineList"]], ["line-1"])
        self.assertEqual(
            delivered[0][1]["planSetName"],
            "2027年单位一配电通道巡检每天1次增补",
        )
        get_client.return_value.post.assert_not_called()

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_artifact_tool_maps_distribution_to_dms(self, get_client):
        self._cache_lines(LINE_RESPONSE, category="dms")
        get_client.return_value.get.return_value = {"code": 200, "data": WORK_NATURE_TREE}
        get_client.return_value.post.return_value = {"code": 200, "data": LINE_RESPONSE}
        store = MemoryArtifactStore()
        run_id = store.begin_run("test-thread")
        tool = bind_artifact_store(assemble_plan_creation, store, "plan_creation")
        tool.invoke(
            {
                **BASE_INPUT,
                **LINE_TOOL_INPUT,
                "professional": "配电",
                "inspection_frequency": "天",
            },
            config={"configurable": {
                "thread_id": "test-thread",
                "artifact_run_id": run_id,
            }},
        )
        delivered = materialize_artifact_delivery(store, "test-thread", run_id)
        self.assertEqual(delivered[0][1]["speciality"], "dms")
        self.assertEqual(
            delivered[0][1]["planSetName"],
            "2027年测试单位配电通道巡检每天1次增补",
        )

    def test_generated_plan_name_frequency_text_uses_normalized_counts(self):
        cases = [
            ({"inspectionFrequency": "天", "dailyInspectionFrequency": "2"}, "每天2次"),
            ({"inspectionFrequency": "周", "randomInspectionTimes": "1"}, "每周1次"),
            ({"inspectionFrequency": "周", "weeklyFrequency": "1,4"}, "每周2次"),
            ({"inspectionFrequency": "月", "randomInspectionTimes": "3"}, "每月3次"),
            ({"inspectionFrequency": "周期内", "withinCycleTimes": "4"}, "周期内4次"),
            ({"inspectionFrequency": "自定义", "customIntervalDays": 3}, "每3天1次"),
            ({"inspectionFrequency": "自定义", "customIntervalMonths": 2}, "每2个月1次"),
        ]
        for plan, expected in cases:
            with self.subTest(plan=plan):
                self.assertEqual(_plan_frequency_name(plan), expected)

    def test_artifact_tool_rejects_professional_code_from_model(self):
        store = MemoryArtifactStore()
        tool = bind_artifact_store(assemble_plan_creation, store, "plan_creation")
        with self.assertRaisesRegex(Exception, "输电.*配电.*变电"):
            tool.invoke(
                {
                    **BASE_INPUT,
                    **LINE_TOOL_INPUT,
                    "professional": "dms",
                    "inspection_frequency": "天",
                },
                config={"configurable": {"thread_id": "test-thread"}},
            )


class TestPlanLookupTools(unittest.TestCase):
    def setUp(self):
        _TREE_LINE_CACHE.clear()
        _VOLTAGE_LEVEL_CACHE.clear()
        _LINE_AREA_CACHE.clear()
        _AREA_CACHE.clear()

    def _cache_lines(self, lines, *, category="tms"):
        cached = [{
            **line,
            "voltageLevel": "AC110kV",
            "setAreaCode": "100112102106",
            "areaName": "测试单位",
        } for line in lines]
        _TREE_LINE_CACHE[(category, "AC110kV", "100112102106")] = cached
        _AREA_CACHE[(category, "AC110kV", "100112102106")] = {
            "setAreaCode": "100112102106",
            "areaName": "测试单位",
        }
        for line in cached:
            _LINE_AREA_CACHE[(category, line["lineGuid"])] = line

    def test_work_nature_comes_from_leaf_remark(self):
        self.assertEqual(_work_nature_remark(WORK_NATURE_TREE, "d-example"), "2")

    def test_work_nature_requires_leaf_remark(self):
        tree = [{"dictKey": "leaf", "remark": "", "children": []}]
        with self.assertRaisesRegex(ValueError, "缺少 remark"):
            _work_nature_remark(tree, "leaf")

    def test_work_nature_accepts_selectable_node_with_children(self):
        tree = [{
            "dictKey": "parent",
            "dictValue": "三跨巡视",
            "remark": "101",
            "children": [{"dictKey": "child", "dictValue": "子项"}],
        }]
        self.assertEqual(_work_nature_remark(tree, "parent"), "101")

    def test_work_nature_matches_name_within_professional(self):
        tree = [{
            "dictKey": "dms",
            "dictValue": "配电",
            "children": [{
                "dictKey": "d-special",
                "dictValue": "专项巡视",
                "children": [{
                    "dictKey": "d-skxs",
                    "dictValue": "三跨巡视",
                    "remark": "1",
                }],
            }],
        }, {
            "dictKey": "tms",
            "dictValue": "输电",
            "children": [{
                "dictKey": "t-skxs",
                "dictValue": "三跨巡视",
                "remark": "101",
            }],
        }]
        self.assertEqual(
            _work_nature_matches(tree, "配电", "三跨巡视"),
            [{
                "workNatureSub": "d-skxs",
                "name": "三跨巡视",
                "workNature": "1",
                "path": "配电 - 专项巡视 - 三跨巡视",
            }],
        )

    def test_work_nature_candidates_support_semantic_fallback(self):
        tree = [{
            "dictKey": "dms",
            "dictValue": "配电",
            "children": [{
                "dictKey": "d-skxs",
                "dictValue": "三跨巡视",
                "remark": "1",
            }],
        }]
        self.assertEqual(
            _work_nature_matches(tree, "配电", "检查重要跨越设施"),
            [],
        )
        self.assertEqual(
            _work_nature_candidates(tree, "配电"),
            [{
                "workNatureSub": "d-skxs",
                "name": "三跨巡视",
                "workNature": "1",
                "path": "配电 - 三跨巡视",
            }],
        )

    def test_work_nature_tree_keeps_only_supported_professional_roots(self):
        tree = [
            {"dictKey": "tms", "dictValue": "输电"},
            {"dictKey": "sms", "dictValue": "变电"},
            {"dictKey": "dms", "dictValue": "配电"},
            {"dictKey": "aj", "dictValue": "安监"},
            {"dictKey": "sb", "dictValue": "设备"},
            {"dictKey": "pw", "dictValue": "配网"},
        ]
        self.assertEqual(
            [item["dictKey"] for item in _plan_work_nature_tree(tree)],
            ["tms", "sms", "dms"],
        )

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_work_nature_tool_filters_unsupported_roots(self, get_client):
        get_client.return_value.get.return_value = {"code": 200, "data": [
            {"dictKey": "dms", "children": [{"dictKey": "d-example"}]},
            {"dictKey": "pw", "children": [{"dictKey": "pw-15"}]},
        ]}
        result = get_work_nature_tree.invoke({})
        self.assertEqual(result, [
            {"dictKey": "dms", "children": [{"dictKey": "d-example"}]},
        ])

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_work_nature_tool_resolves_user_name(self, get_client):
        get_client.return_value.get.return_value = {"code": 200, "data": [{
            "dictKey": "dms",
            "dictValue": "配电",
            "children": [{
                "dictKey": "d-skxs",
                "dictValue": "三跨巡视",
                "remark": "1",
            }],
        }]}
        result = get_work_nature_tree.invoke({
            "professional": "配电",
            "work_nature_name": "三跨",
        })
        self.assertEqual(result, {
            "matches": [{
                "workNatureSub": "d-skxs",
                "name": "三跨巡视",
                "workNature": "1",
                "path": "配电 - 三跨巡视",
            }],
            "totalMatches": 1,
        })

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_work_nature_tool_returns_candidates_when_text_does_not_match(self, get_client):
        get_client.return_value.get.return_value = {"code": 200, "data": [{
            "dictKey": "dms",
            "dictValue": "配电",
            "children": [{
                "dictKey": "d-skxs",
                "dictValue": "三跨巡视",
                "remark": "1",
            }],
        }]}
        result = get_work_nature_tree.invoke({
            "professional": "配电",
            "work_nature_name": "检查重要跨越设施",
        })
        self.assertEqual(result["matches"], [])
        self.assertEqual(result["totalMatches"], 0)
        self.assertEqual(result["candidates"][0]["workNatureSub"], "d-skxs")

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_voltage_levels_only_include_children_of_expandable_groups(self, get_client):
        get_client.return_value.post.return_value = {"code": 200, "data": [
            {
                "hasChildren": True,
                "children": [
                    {"name": "交流110kV", "cuGuid": "AC110kV", "parentGuid": "dept-1"},
                    {"name": "交流500kV", "cuGuid": "AC500kV", "parentGuid": "dept-1"},
                ],
            },
            {"hasChildren": False, "cuGuid": "ignored"},
        ]}
        result = get_plan_voltage_levels.invoke({
            "professional": "输电",
            "dept_code": "dept-1",
        })
        self.assertEqual(result["status"], "matched")
        self.assertFalse(result["retryAllowed"])
        self.assertEqual(result["levels"], [
            {"name": "交流110kV", "voltageLevel": "AC110kV", "parentGuid": "dept-1", "setAreaCode": "dept-1", "areaName": ""},
            {"name": "交流500kV", "voltageLevel": "AC500kV", "parentGuid": "dept-1", "setAreaCode": "dept-1", "areaName": ""},
        ])
        get_client.return_value.post.assert_called_once_with(
            "/api/data-server/imageLib/getTmsVoltageLevel",
            {"deptCode": "dept-1", "professionalCategory": "tms", "towerTag": ""},
        )

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_voltage_levels_match_plain_user_voltage_to_code_or_name(self, get_client):
        get_client.return_value.post.return_value = {"code": 200, "data": [{
            "hasChildren": True,
            "children": [
                {"name": "交流110kV", "cuGuid": "AC110kV", "parentGuid": "dept-1"},
                {"name": "交流500kV", "cuGuid": "AC500kV", "parentGuid": "dept-1"},
            ],
        }]}
        result = get_plan_voltage_levels.invoke({
            "professional": "输电",
            "dept_code": "dept-1",
            "user_voltage": "500kV",
        })
        self.assertEqual(
            [item["voltageLevel"] for item in result["levels"]], ["AC500kV"],
        )

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_project_collection_only_returns_unit_id_and_name(self, get_client):
        get_client.return_value.get.return_value = {"code": 200, "data": [{
            "projectId": "project-1",
            "children": [
                {
                    "areaCode": "100112102106",
                    "areaCodeZh": "SBGLB",
                    "extra": "ignored",
                },
                {"areaCode": "100112102106", "areaCodeZh": "SBGLB"},
            ],
        }]}
        result = get_plan_projects.invoke({"professional": "变电"})
        self.assertEqual(result, [{
            "areaCode": "100112102106",
            "areaCodeZh": "SBGLB",
        }])
        get_client.return_value.get.assert_called_once_with(
            "/api/main-cycle-server/projectTree/projectCollection",
            {"professionalCategory": "sms"},
        )

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_distribution_and_substation_voltage_trees_cache_lines(self, get_client):
        get_client.return_value.post.return_value = {"code": 200, "data": TREE_RESPONSE}
        cases = [
            ("配电", "/api/data-server/imageLib/getDmsTree", {
                "deptCode": "100112102106", "professionalCategory": "dms", "towerTag": "",
            }),
            ("变电", "/api/data-server/imageLib/getSmsTree", {
                "deptCode": "100112102106", "professionalCategory": "sms", "towerTag": "", "filter": 0,
            }),
        ]
        for professional, endpoint, payload in cases:
            with self.subTest(professional=professional):
                _TREE_LINE_CACHE.clear()
                get_client.return_value.post.reset_mock()
                levels = get_plan_voltage_levels.invoke({
                    "professional": professional,
                    "dept_code": "100112102106",
                })
                self.assertEqual(levels["levels"], [{
                    "name": "交流35kV",
                    "voltageLevel": "AC35kV",
                    "parentGuid": "100112102106",
                    "setAreaCode": "100112102106",
                    "areaName": "测试单位",
                }])
                get_client.return_value.post.assert_called_once_with(endpoint, payload)

                get_client.return_value.post.reset_mock()
                lines = get_plan_lines.invoke({
                    "professional": professional,
                    "voltage_level": "AC35kV",
                    "parent_guid": "100112102106",
                })
                self.assertEqual(lines["lines"], [{
                    "lineGuid": "tree-line-1",
                    "lineName": "测试线路",
                    "voltageLevel": "AC35kV",
                    "setAreaCode": "100112102106",
                    "areaName": "测试单位",
                }])
                get_client.return_value.post.assert_not_called()

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_line_lookup_normalizes_real_response(self, get_client):
        get_client.return_value.post.return_value = {"code": 200, "data": LINE_RESPONSE}
        result = get_plan_lines.invoke({
            "professional": "输电",
            "voltage_level": "AC110kV",
            "parent_guid": "100112102106",
        })
        self.assertEqual(result, {
            "lines": [{
                "lineGuid": "4379ac443c28425898e0b73b95fabcf7",
                "lineName": "b测试输电线路0709",
                "voltageLevel": "AC110kV",
                "setAreaCode": "100112102106",
                "areaName": "",
            }],
            "totalMatches": 1,
            "hasMore": False,
        })
        get_client.return_value.post.assert_called_once_with(
            "/api/data-server/imageLib/getImageLibLineList",
            {
                "professionalCategory": "tms",
                "voltageLevel": "AC110kV",
                "parentGuid": "100112102106",
                "towerTag": "",
            },
        )

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_line_lookup_limits_candidates_sent_to_model(self, get_client):
        response = [
            {"lineName": f"测试线路{index:02d}", "lineGuid": f"line-{index:02d}"}
            for index in range(25)
        ]
        get_client.return_value.post.return_value = {"code": 200, "data": response}
        result = get_plan_lines.invoke({
            "professional": "输电",
            "voltage_level": "AC110kV",
            "parent_guid": "dept-1",
        })
        self.assertEqual(len(result["lines"]), 20)
        self.assertEqual(result["totalMatches"], 25)
        self.assertTrue(result["hasMore"])

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_line_lookup_filters_by_user_line_name(self, get_client):
        get_client.return_value.post.return_value = {"code": 200, "data": [
            {"lineName": "城南一线", "lineGuid": "line-1"},
            {"lineName": "城南二线", "lineGuid": "line-2"},
            {"lineName": "城北一线", "lineGuid": "line-3"},
        ]}
        result = get_plan_lines.invoke({
            "professional": "输电",
            "voltage_level": "AC110kV",
            "parent_guid": "dept-1",
            "line_name": "城南二",
        })
        self.assertEqual(result, {
            "lines": [{
                "lineGuid": "line-2",
                "lineName": "城南二线",
                "voltageLevel": "AC110kV",
                "setAreaCode": "dept-1",
                "areaName": "",
            }],
            "totalMatches": 1,
            "hasMore": False,
        })
    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_unit_lookup_returns_voltage_tree_area_code(self, get_client):
        get_client.return_value.get.return_value = {"code": 200, "data": [{
            "id": "2041333045106511874",
            "dictKey": "100112102106",
            "dictValue": "设备管理部",
        }]}
        for professional, code in [("输电", "tms_area"), ("配电", "dms_area"), ("变电", "sms_area")]:
            with self.subTest(professional=professional):
                get_client.return_value.get.reset_mock()
                result = get_plan_ownership_units.invoke({"professional": professional})
                self.assertEqual(result, [{
                    "areaCode": "100112102106",
                    "areaCodeZh": "设备管理部",
                }])
                get_client.return_value.get.assert_called_once_with(
                    "/api/zxhc-system/dict-biz/dictionary",
                    {"code": code},
                )

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_unit_dictionary_ignores_record_ids_and_incomplete_entries(self, get_client):
        get_client.return_value.get.return_value = {"code": 200, "data": [
            {"id": "record-only", "dictValue": "缺少单位编码"},
            {"dictKey": "unit-1", "dictValue": "单位一"},
            {"dictKey": "unit-1", "dictValue": "单位一"},
            {"dictKey": "unit-2", "dictValue": ""},
        ]}
        self.assertEqual(get_plan_ownership_units.invoke({"professional": "输电"}), [
            {"areaCode": "unit-1", "areaCodeZh": "单位一"},
        ])

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_unit_dictionary_empty_result(self, get_client):
        get_client.return_value.get.return_value = {"code": 200, "data": []}
        self.assertEqual(get_plan_ownership_units.invoke({"professional": "变电"}), [])

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_route_lookup_uses_route_device_type(self, get_client):
        get_client.return_value.get.return_value = {"code": 200, "data": []}
        get_route_type_tree.invoke({"professional": "配电"})
        get_client.return_value.get.assert_called_once_with(
            "/api/main-server/route/common/getRouteTypeTree",
            {"deviceType": "dms"},
        )

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_selectable_route_types_resolve_keys_against_tree(self, get_client):
        get_client.return_value.get.side_effect = [
            {"code": 200, "data": [{
                "key": "parent",
                "title": "航线类型",
                "children": [
                    {"key": "5", "title": "可见光航线"},
                    {"key": "6", "title": "红外航线"},
                ],
            }]},
            {"code": 200, "data": ["5", "6"]},
        ]

        result = get_selectable_route_types.invoke({
            "professional": "配电",
            "work_nature_sub": "d-channel",
        })

        self.assertEqual(result, {
            "keys": ["5", "6"],
            "routeTypes": [
                {"key": "5", "name": "可见光航线"},
                {"key": "6", "name": "红外航线"},
            ],
            "defaultRouteType": {"key": "5", "name": "可见光航线"},
            "unmatchedKeys": [],
        })
        self.assertEqual(get_client.return_value.get.call_count, 2)
        get_client.return_value.get.assert_any_call(
            "/api/main-server/route/common/getRouteTypeTree",
            {"deviceType": "dms"},
        )

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_selectable_route_types_support_real_guid_name_schema(self, get_client):
        get_client.return_value.get.side_effect = [
            {"code": 200, "data": [
                {"guid": "5", "name": "可见光"},
                {"guid": "6", "name": "红外"},
            ]},
            {"code": 200, "data": ["5", "6"]},
        ]
        result = get_selectable_route_types.invoke({
            "professional": "配电",
            "work_nature_sub": "d-channel",
        })
        self.assertEqual(result["routeTypes"], [
            {"key": "5", "name": "可见光"},
            {"key": "6", "name": "红外"},
        ])
        self.assertEqual(
            result["defaultRouteType"],
            {"key": "5", "name": "可见光"},
        )
        get_client.return_value.get.assert_any_call(
            "/api/main-server/route/natureTrackType/tree-keys",
            {"workNatureSub": "d-channel"},
        )

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_selectable_route_types_report_unmatched_keys(self, get_client):
        get_client.return_value.get.side_effect = [
            {"code": 200, "data": [{"key": "5", "title": "可见光航线"}]},
            {"code": 200, "data": ["5", "6"]},
        ]
        result = get_selectable_route_types.invoke({
            "professional": "配电",
            "work_nature_sub": "d-channel",
        })
        self.assertEqual(result["unmatchedKeys"], ["6"])

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_selectable_route_types_has_no_default_when_visible_light_is_unavailable(
        self, get_client,
    ):
        get_client.return_value.get.side_effect = [
            {"code": 200, "data": [{"key": "6", "title": "红外航线"}]},
            {"code": 200, "data": ["6"]},
        ]

        result = get_selectable_route_types.invoke({
            "professional": "配电",
            "work_nature_sub": "d-channel",
        })

        self.assertIsNone(result["defaultRouteType"])

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_assembler_defaults_track_type_only_when_work_nature_has_routes(
        self, get_client,
    ):
        self._cache_lines(LINE_RESPONSE)
        route_work_nature_tree = [{
            "dictKey": "t-example",
            "dictValue": "本体日常巡视",
            "remark": "2",
            "children": [],
        }]
        get_client.return_value.get.side_effect = [
            {"code": 200, "data": route_work_nature_tree},
            {"code": 200, "data": [
                {"guid": "5", "name": "可见光"},
                {"guid": "6", "name": "红外"},
            ]},
            {"code": 200, "data": ["5", "6"]},
        ]
        get_client.return_value.post.return_value = {
            "code": 200, "data": LINE_RESPONSE,
        }
        store = MemoryArtifactStore()
        run_id = store.begin_run("route-default-thread")
        tool = bind_artifact_store(assemble_plan_creation, store, "plan_creation")

        tool.invoke(
            {
                **BASE_INPUT,
                **LINE_TOOL_INPUT,
                "work_nature_sub": "t-example",
            },
            config={"configurable": {
                "thread_id": "route-default-thread", "artifact_run_id": run_id,
            }},
        )

        delivered = materialize_artifact_delivery(
            store, "route-default-thread", run_id,
        )
        self.assertEqual(delivered[0][1]["trackType"], "5")

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_distribution_three_cross_skips_route_apis_and_clears_track_type(
        self, get_client,
    ):
        self._cache_lines(LINE_RESPONSE, category="dms")
        three_cross_tree = [{
            "dictKey": "d-three-cross",
            "dictValue": "三跨巡视",
            "remark": "2",
            "children": [],
        }]
        get_client.return_value.get.return_value = {
            "code": 200, "data": three_cross_tree,
        }
        get_client.return_value.post.return_value = {
            "code": 200, "data": LINE_RESPONSE,
        }
        store = MemoryArtifactStore()
        run_id = store.begin_run("route-empty-thread")
        tool = bind_artifact_store(assemble_plan_creation, store, "plan_creation")

        tool.invoke(
            {
                **BASE_INPUT,
                **LINE_TOOL_INPUT,
                "professional": "配电",
                "work_nature_sub": "d-three-cross",
                "track_type": "5",
            },
            config={"configurable": {
                "thread_id": "route-empty-thread", "artifact_run_id": run_id,
            }},
        )

        delivered = materialize_artifact_delivery(store, "route-empty-thread", run_id)
        self.assertEqual(delivered[0][1]["trackType"], "")
        self.assertEqual(get_client.return_value.get.call_count, 1)

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_assembler_preserves_explicit_allowed_track_type(
        self, get_client,
    ):
        self._cache_lines(LINE_RESPONSE)
        route_work_nature_tree = [{
            "dictKey": "t-example",
            "dictValue": "本体日常巡视",
            "remark": "2",
            "children": [],
        }]
        get_client.return_value.get.side_effect = [
            {"code": 200, "data": route_work_nature_tree},
            {"code": 200, "data": [
                {"guid": "5", "name": "可见光"},
                {"guid": "6", "name": "红外"},
            ]},
            {"code": 200, "data": ["5", "6"]},
        ]
        get_client.return_value.post.return_value = {
            "code": 200, "data": LINE_RESPONSE,
        }
        store = MemoryArtifactStore()
        run_id = store.begin_run("route-explicit-thread")
        tool = bind_artifact_store(assemble_plan_creation, store, "plan_creation")

        tool.invoke(
            {
                **BASE_INPUT,
                **LINE_TOOL_INPUT,
                "work_nature_sub": "t-example",
                "track_type": "6",
            },
            config={"configurable": {
                "thread_id": "route-explicit-thread", "artifact_run_id": run_id,
            }},
        )

        delivered = materialize_artifact_delivery(
            store, "route-explicit-thread", run_id,
        )
        self.assertEqual(delivered[0][1]["trackType"], "6")
        self.assertEqual(get_client.return_value.get.call_count, 3)

    def test_agent_is_discoverable(self):
        registry = AgentRegistry().discover_package("agents")
        spec = registry.get("plan_creation")
        self.assertEqual(spec.display_name, "计划集助手")
        self.assertEqual(
            [item.name for item in spec.tools],
            [
                "calculate_plan_calendar_date",
                "get_plan_ownership_units",
                "get_plan_projects",
                "get_plan_voltage_levels",
                "get_plan_lines",
                "get_work_nature_tree",
                "get_selectable_route_types",
                "request_plan_fields",
                "request_plan_area_selection",
                "assemble_plan_creation",
            ],
        )

    def test_user_facing_tool_step_titles_are_chinese(self):
        titles = {
            tool.name: (tool.metadata or {}).get("axis_display_title")
            for tool in TOOLS
        }
        self.assertEqual(titles["calculate_plan_calendar_date"], "计算计划日期")
        self.assertEqual(titles["get_plan_voltage_levels"], "查询电压等级")
        self.assertEqual(titles["get_plan_lines"], "查询线路")
        self.assertEqual(titles["get_selectable_route_types"], "查询可选航线类型")

    def test_calendar_progress_distinguishes_month_start_and_end(self):
        summary = (calculate_plan_calendar_date.metadata or {})[
            "axis_progress_summary"
        ]
        self.assertEqual(
            summary({"offset_months": 1, "boundary": "月初"}),
            "下个月月初",
        )
        self.assertEqual(
            summary({"offset_months": 1, "boundary": "月末"}),
            "下个月月末",
        )
        self.assertEqual(
            summary({"offset_months": 1, "day_of_month": 18}),
            "下个月18号",
        )

    def test_plan_field_request_normalizes_select_and_date_fields(self):
        result = _request_plan_fields.invoke({
            "fields": ["workNature", "startAndEndTime"],
            "work_nature_lookup_attempted": True,
            "professional": "配电",
        })
        self.assertEqual(result, [
            {"type": "workNature", "display": True, "professionalCategory": "dms"},
            {"type": "startAndEndTime", "display": True},
        ])

    def test_plan_field_request_delivers_frontend_artifact(self):
        store = MemoryArtifactStore()
        run_id = store.begin_run("missing-fields-thread")
        tool = bind_artifact_store(request_plan_fields, store, "plan_creation")

        tool.invoke({
            "fields": ["workNature", "startAndEndTime"],
            "work_nature_lookup_attempted": True,
            "professional": "输电",
        }, config={"configurable": {
            "thread_id": "missing-fields-thread",
            "artifact_run_id": run_id,
        }})

        delivered = materialize_artifact_delivery(
            store, "missing-fields-thread", run_id,
        )
        self.assertEqual(delivered[0][0].type, "plan_creation_fields")
        self.assertEqual(delivered[0][1], [
            {"type": "workNature", "display": True, "professionalCategory": "tms"},
            {"type": "startAndEndTime", "display": True},
        ])

    def test_prompt_requires_field_artifact_before_text_clarification(self):
        self.assertIn("禁止只用聊天文字要求用户补充", SYSTEM_PROMPT)
        self.assertIn(
            "fields 必须同时包含 workNature 和 startAndEndTime",
            SYSTEM_PROMPT,
        )

    def test_empty_plan_field_request_is_safe(self):
        self.assertEqual(_request_plan_fields.invoke({"fields": []}), [])
        self.assertEqual(
            _request_plan_fields.invoke({"fields": ["unknown"]}), [],
        )

    def test_work_nature_field_requires_lookup_attempt(self):
        self.assertEqual(
            _request_plan_fields.invoke({"fields": ["workNature"]}),
            [],
        )
        self.assertEqual(
            _request_plan_fields.invoke({
                "fields": ["workNature"],
                "work_nature_lookup_attempted": True,
                "professional": "变电",
            }),
            [{"type": "workNature", "display": True, "professionalCategory": "sms"}],
        )

    def test_work_nature_field_requires_known_professional(self):
        with self.assertRaisesRegex(ValueError, "professional"):
            _request_plan_fields.invoke({
                "fields": ["workNature"],
                "work_nature_lookup_attempted": True,
            })

    def test_plan_area_selection_normalizes_units(self):
        units = [
            {"setAreaCode": "unit-1", "name": "单位一"},
            {"guid": "unit-2", "areaName": "单位二"},
            {"setAreaCode": "unit-1", "name": "单位一"},
        ]
        result = _request_plan_area_selection.invoke({"units": units})
        self.assertEqual(result, [{
            "type": "setAreaCode", "display": True, "units": [
            {"setAreaCode": "unit-1", "name": "单位一"},
            {"setAreaCode": "unit-2", "name": "单位二"},
        ]}])

        store = MemoryArtifactStore()
        run_id = store.begin_run("area-thread")
        tool = bind_artifact_store(request_plan_area_selection, store, "plan_creation")
        tool.invoke(
            {"units": units},
            config={"configurable": {
                "thread_id": "area-thread", "artifact_run_id": run_id,
            }},
        )
        delivered = materialize_artifact_delivery(store, "area-thread", run_id)
        self.assertEqual(delivered[0][0].type, "plan_creation_fields")
        self.assertEqual(delivered[0][1], result)

    def test_plan_area_selection_accepts_project_collection_units(self):
        result = _request_plan_area_selection.invoke({"units": [{
            "areaCode": "100112102106",
            "areaCodeZh": "HLFWZX",
        }]})
        self.assertEqual(result, [{
            "type": "setAreaCode",
            "display": True,
            "units": [{"setAreaCode": "100112102106", "name": "HLFWZX"}],
        }])

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_voltage_lookup_allows_missing_unit(self, get_client):
        get_client.return_value.post.return_value = {"code": 200, "data": []}
        result = get_plan_voltage_levels.invoke({
            "professional": "输电",
            "user_voltage": "220kV",
        })
        self.assertEqual(result["status"], "no_match")
        self.assertEqual(result["reason"], "empty_response")
        self.assertEqual(result["queryKey"], "tms|*|220kv")
        self.assertEqual(result["levels"], [])
        self.assertFalse(result["retryAllowed"])
        self.assertIn("不能据此断言", result["message"])
        get_client.return_value.post.assert_called_once_with(
            "/api/data-server/imageLib/getTmsVoltageLevel",
            {"deptCode": "", "professionalCategory": "tms", "towerTag": ""},
        )

    def test_voltage_progress_identifies_query_conditions(self):
        summary = (get_plan_voltage_levels.metadata or {})[
            "axis_progress_summary"
        ]
        self.assertEqual(summary({
            "professional": "输电",
            "dept_code": "100112102106",
            "user_voltage": "220kV",
        }), "输电 / 100112102106 / 220kV")

    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_identical_voltage_lookup_reuses_short_lived_result(self, get_client):
        get_client.return_value.post.return_value = {"code": 200, "data": [{
            "hasChildren": True,
            "guid": "100112102106",
            "name": "HLFWZX",
            "children": [{
                "name": "交流220kV",
                "cuGuid": "AC220kV",
                "parentGuid": "100112102106",
            }],
        }]}
        args = {
            "professional": "输电",
            "user_voltage": "220kV",
        }
        first = get_plan_voltage_levels.invoke(args)
        second = get_plan_voltage_levels.invoke(args)
        self.assertEqual(second, first)
        self.assertEqual(first["status"], "matched")
        self.assertEqual(first["queryKey"], "tms|*|220kv")
        self.assertFalse(first["retryAllowed"])
        get_client.return_value.post.assert_called_once()

    @patch("agents.work_order_scheduling.plan_creation.tools.time.monotonic")
    @patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client")
    def test_slow_voltage_lookup_cache_ttl_starts_after_response(
        self, get_client, monotonic,
    ):
        monotonic.side_effect = [0.0, 140.0, 150.0]
        get_client.return_value.post.return_value = {"code": 200, "data": []}
        args = {"professional": "配电", "user_voltage": "35kV"}

        first = get_plan_voltage_levels.invoke(args)
        second = get_plan_voltage_levels.invoke(args)

        self.assertEqual(second, first)
        get_client.return_value.post.assert_called_once()


class TestVoltageLookupRobustness(unittest.TestCase):
    def _lookup(self, data, professional="输电", user_voltage="110kV"):
        _VOLTAGE_LEVEL_CACHE.clear()
        _TREE_LINE_CACHE.clear()
        _AREA_CACHE.clear()
        _LINE_AREA_CACHE.clear()
        with patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client") as client:
            client.return_value.post.return_value = {"code": 200, "data": data}
            result = get_plan_voltage_levels.invoke({
                "professional": professional,
                "dept_code": "100112102106",
                "user_voltage": user_voltage,
            })
            self.assertEqual(client.return_value.post.call_args.args[1]["deptCode"], "100112102106")
            return result

    def _group(self):
        return {
            "guid": "100112102106",
            "name": "设备管理部",
            "children": [{
                "cuGuid": "AC110kV",
                "name": "交流110kV",
                "parentGuid": "100112102106",
            }],
        }

    def test_transmission_uses_actual_children_despite_has_children_metadata(self):
        for flag in (None, True, False, 1, "true", "1"):
            with self.subTest(hasChildren=flag):
                group = self._group()
                if flag is not None:
                    group["hasChildren"] = flag
                result = self._lookup([group])
                self.assertEqual(result["status"], "matched")
                self.assertEqual(result["levels"][0]["voltageLevel"], "AC110kV")
                self.assertEqual(result["diagnostics"]["parsedLevelCount"], 1)

    def test_voltage_aliases_decimal_units_and_fullwidth_match_same_code(self):
        for query in ("110kV", "AC110kV", "交流110kV", "110 kV", "110.0kV", "１１０ｋＶ", "110千伏", "110"):
            with self.subTest(query=query):
                result = self._lookup([self._group()], user_voltage=query)
                self.assertEqual(result["status"], "matched")
                self.assertEqual(result["levels"][0]["voltageLevel"], "AC110kV")

    def test_voltage_query_keeps_ac_dc_and_numeric_levels_distinct(self):
        group = self._group()
        group["children"] += [
            {"cuGuid": "DC110kV", "name": "直流110kV", "parentGuid": "100112102106"},
            {"cuGuid": "AC1100kV", "name": "交流1100kV", "parentGuid": "100112102106"},
        ]
        for query, expected in (
            ("110kV", ["AC110kV", "DC110kV"]),
            ("交流110kV", ["AC110kV"]),
            ("直流110kV", ["DC110kV"]),
        ):
            with self.subTest(query=query):
                result = self._lookup([group], user_voltage=query)
                self.assertEqual([item["voltageLevel"] for item in result["levels"]], expected)

    def test_voltage_supports_wrappers_and_single_unit_object(self):
        group = self._group()
        for data in (group, {"records": [group]}, {"list": [group]}, {"data": {"rows": [group]}}):
            with self.subTest(data=data):
                self.assertEqual(self._lookup(data)["status"], "matched")

    def test_voltage_field_and_parent_fallback_preserve_real_identifiers(self):
        for professional in ("输电", "配电", "变电"):
            for has_group_guid in (True, False):
                with self.subTest(professional=professional, has_group_guid=has_group_guid):
                    group = self._group()
                    group["children"][0] = {"voltageLevel": "AC110kV", "name": "交流110kV"}
                    if not has_group_guid:
                        group.pop("guid")
                    result = self._lookup([group], professional=professional)
                    self.assertEqual(result["status"], "matched")
                    self.assertEqual(result["levels"][0]["parentGuid"], "100112102106")
                    self.assertEqual(result["levels"][0]["voltageLevel"], "AC110kV")

    def test_distribution_voltage_without_lines_is_not_reported_missing(self):
        for professional in ("配电", "变电"):
            for count in (None, 0, "1", "invalid"):
                with self.subTest(professional=professional, nextNodeNum=count):
                    group = self._group()
                    if count is not None:
                        group["nextNodeNum"] = count
                    result = self._lookup([group], professional=professional)
                    self.assertEqual(result["status"], "matched")
                    self.assertEqual(result["reason"], "matched_no_lines")
                    with patch("agents.work_order_scheduling.plan_creation.tools.get_shared_client") as client:
                        lines = get_plan_lines.invoke({
                            "professional": professional,
                            "voltage_level": "AC110kV",
                            "parent_guid": "100112102106",
                        })
                        self.assertEqual(lines["totalMatches"], 0)
                        client.return_value.post.assert_not_called()

    def test_diagnostics_distinguish_empty_response_structure_and_no_match(self):
        for data, query, reason, parsed in (
            ([], "110kV", "empty_response", 0),
            ({"records": []}, "110kV", "empty_response", 0),
            ({"unknown": "shape"}, "110kV", "unrecognized_structure", 0),
            ([{"children": [{"name": "交流110kV"}]}], "110kV", "unrecognized_structure", 0),
            ([self._group()], "220kV", "no_voltage_match", 1),
        ):
            with self.subTest(reason=reason, data=data):
                result = self._lookup(data, user_voltage=query)
                self.assertEqual(result["status"], "no_match")
                self.assertEqual(result["reason"], reason)
                self.assertEqual(result["diagnostics"]["parsedLevelCount"], parsed)
                self.assertEqual(result["diagnostics"]["deptCode"], "100112102106")
                self.assertFalse(result["retryAllowed"])
                if parsed:
                    self.assertEqual(result["availableLevels"][0]["voltageLevel"], "AC110kV")


if __name__ == "__main__":
    unittest.main()
