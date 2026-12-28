"""结构化排班请求经多 Agent 运行时进入工具并交付 Artifact。"""

import json
import re
import unittest
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from agents.work_order_scheduling.split_and_schedule.tools import (
    REQUEST_NAMESPACE,
    schedule_work_orders_from_request,
)
from core.api import (
    ChatRequest,
    WorkOrderScheduleRequest,
    _approval_responses,
    create_app,
)
from core.approval import ApprovalRequest, PendingApproval
from core.artifacts import MemoryArtifactStore, bind_artifact_store, materialize_artifact_delivery
from core.steps import StepEvent
from core.workflow_state import MemoryWorkflowStateStore, bind_workflow_state_store


ROOT_DIR = Path(__file__).resolve().parents[4]
DATA_FILE = ROOT_DIR / "mock_data" / "split_input.json"
CHAT_HTML_FILE = ROOT_DIR / "core" / "static" / "chat.html"
APPROVAL_DATA_FILE = (
    ROOT_DIR
    / "mock_data" / "approval_scenarios" / "reworked_full.json"
)
PLAN_CREATION_WELCOME = "你好，我是周期计划创建助手。可以先像下面这样直接对我说巡检需求，我来帮你直接创建巡检计划"
PLAN_CREATION_EXAMPLES = [
    {"question": "下个月黄新线通道巡检，每周巡检一次。"},
    {"question": "12月5日至12月10日，对黄新线1至12号杆塔开展本体巡检，每天1次，08:30至17:30。"},
    {"question": "黄新线通道巡检下个月黄新线巡检，每周巡检一次。"},
]


class _Runtime:
    def __init__(self):
        self.settings = SimpleNamespace(api_keys={})
        self.artifact_store = MemoryArtifactStore()
        self.workflow_state_store = MemoryWorkflowStateStore()
        self.agent_display_names = {"split_and_schedule": "工单拆分与排班"}
        self.graph_messages = []
        self.direct_agent_requests = []
        self.direct_agents = {
            "plan_creation": object(),
            "split_and_schedule": object(),
        }
        self.agent_metadata = {"plan_creation": {
            "connection_instruction": "只欢迎，不调用工具",
            "connection_data": {"examples": PLAN_CREATION_EXAMPLES},
        }}

    @asynccontextmanager
    async def thread_lock(self, thread_id):
        yield

    @contextmanager
    def execution_turn(self, turn_id):
        yield

    def begin_artifact_run(self, *, thread_id):
        return self.artifact_store.begin_run(thread_id)

    def take_artifacts(self, *, thread_id):
        run_id = self.artifact_store.active_run(thread_id)
        entries = materialize_artifact_delivery(self.artifact_store, thread_id, run_id)
        artifacts = [
            {"id": item.id, "producer": item.producer, "type": item.type, "data": data}
            for item, data in entries
        ]
        self.artifact_store.delete_run(thread_id, run_id)
        return artifacts

    def get_artifacts(self, *, thread_id):
        run_id = self.artifact_store.active_run(thread_id)
        entries = materialize_artifact_delivery(self.artifact_store, thread_id, run_id)
        return [
            {"id": item.id, "producer": item.producer, "type": item.type, "data": data}
            for item, data in entries
        ]

    def discard_artifact_run(self, *, thread_id):
        run_id = self.artifact_store.active_run(thread_id)
        if run_id:
            self.artifact_store.delete_run(thread_id, run_id)

    async def arecord_conversation_message(self, message):
        pass

    async def apending_approvals(self, *, thread_id):
        return []

    async def astream_steps(self, message, *, thread_id):
        self.graph_messages.append(message)
        match = re.search(r"请求编号 ([0-9a-f]+)", message)
        assert match is not None
        step_id = uuid4().hex
        yield StepEvent(
            id=step_id, agent="split_and_schedule",
            title="工单排班", status="in_progress",
        )
        bound = bind_artifact_store(
            bind_workflow_state_store(
                schedule_work_orders_from_request, self.workflow_state_store,
            ),
            self.artifact_store, "split_and_schedule",
        )
        summary = json.loads(bound.invoke(
            {"request_id": match.group(1)},
            config={"configurable": {
                "thread_id": thread_id,
                "artifact_run_id": self.artifact_store.active_run(thread_id),
            }},
        ))["summary"]
        yield StepEvent(
            id=step_id, agent="split_and_schedule",
            title="工单排班", status="completed",
        )
        yield AIMessage(content=summary, name="split_and_schedule"), {}

    async def astream_direct_agent(self, agent_name, message, *, thread_id):
        self.direct_agent_requests.append((agent_name, message, thread_id))
        yield AIMessage(content=PLAN_CREATION_WELCOME, name=agent_name), {
            "langgraph_node": agent_name,
        }

    async def astream_direct_agent_steps(self, agent_name, message, *, thread_id):
        self.direct_agent_requests.append((agent_name, message, thread_id))
        async for item in self.astream_steps(message, thread_id=thread_id):
            yield item

    async def aclose(self):
        pass


class TestScheduleWebSocket(unittest.TestCase):
    def test_approval_response_injects_full_result_without_consuming_artifact(self):
        runtime = _Runtime()
        run_id = runtime.begin_artifact_run(thread_id="approval-artifacts")
        full_result = {
            "planSetInfo": {"workOrderCount": 1},
            "planStrategyList": [{"planList": [{"workOrders": [{"id": "new-1"}]}]}],
            "oldWorkOrders": [{"id": "old-1"}],
        }
        runtime.artifact_store.put(
            "approval-artifacts",
            "scheduled_work_orders",
            full_result,
            run_id=run_id,
            producer="split_and_schedule",
        )
        pending = [PendingApproval(
            approval_id="approval-1",
            request=ApprovalRequest(
                tool_name="confirm_work_order_submission",
                description="确认排班结果",
                arguments={"schedule_artifact_id": "artifact-1"},
            ),
            agent="split_and_schedule",
        )]

        response = _approval_responses(
            pending,
            "approval-artifacts",
            "turn-1",
            artifacts=runtime.get_artifacts(thread_id="approval-artifacts"),
        )

        self.assertNotIn("artifacts", response.model_dump())
        self.assertEqual(
            response.approvals[0].display_arguments["scheduleResult"],
            full_result,
        )
        self.assertEqual(
            runtime.take_artifacts(thread_id="approval-artifacts")[0]["data"],
            full_result,
        )

    def test_agent_requests_share_common_request_contract(self):
        common = {
            "type": "plan_creation",
            "thread_id": "thread-1",
            "payload": {"field": "value"},
            "message": "请准备计划",
        }
        request = ChatRequest.model_validate(common)
        self.assertEqual(request.message, "请准备计划")
        self.assertEqual(request.payload["field"], "value")
        schedule = WorkOrderScheduleRequest.model_validate({
            **common,
            "type": "work_order_schedule",
        })
        self.assertEqual(schedule.type, "work_order_schedule")
        direct_schedule = WorkOrderScheduleRequest.model_validate({
            **common,
            "type": "split_and_schedule",
        })
        self.assertEqual(direct_schedule.type, "split_and_schedule")
        with self.assertRaises(ValueError):
            WorkOrderScheduleRequest.model_validate({**common, "type": "plan_creation"})

    def test_plan_creation_welcome_calls_agent_directly_and_returns_examples_in_data(self):
        runtime = _Runtime()
        with TestClient(create_app(runtime)) as client:
            with client.websocket_connect("/v1/chat/ws") as ws:
                ws.send_json({
                    "type": "plan_creation",
                    "thread_id": "plan-welcome-1",
                    "payload": {},
                })
                events = []
                while True:
                    event = ws.receive_json()
                    events.append(event)
                    if event["type"] in {"done", "error"}:
                        break

        self.assertEqual(events[0]["type"], "start")
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual(events[-1]["answer"], PLAN_CREATION_WELCOME)
        self.assertNotIn("data", events[-1])
        self.assertEqual(events[-1]["artifacts"][0]["type"], "plan_creation_examples")
        self.assertEqual(events[-1]["artifacts"][0]["data"], {"examples": PLAN_CREATION_EXAMPLES})
        self.assertEqual(len(runtime.direct_agent_requests), 1)
        self.assertEqual(runtime.direct_agent_requests[0][0], "plan_creation")
        self.assertIn("只欢迎", runtime.direct_agent_requests[0][1])
        self.assertEqual(runtime.graph_messages, [])

    def test_plan_creation_welcome_request_rejects_unknown_fields(self):
        runtime = _Runtime()
        with TestClient(create_app(runtime)) as client:
            with client.websocket_connect("/v1/chat/ws") as ws:
                ws.send_json({
                    "type": "plan_creation",
                    "thread_id": "plan-welcome-2",
                    "agent": "supervisor",
                })
                event = ws.receive_json()
        self.assertEqual(event["type"], "error")
        self.assertEqual(runtime.direct_agent_requests, [])

    def test_direct_agent_payload_stays_on_selected_agent(self):
        runtime = _Runtime()
        with TestClient(create_app(runtime)) as client:
            with client.websocket_connect("/v1/chat/ws") as ws:
                ws.send_json({
                    "type": "plan_creation",
                    "thread_id": "plan-direct-1",
                    "payload": {"message": "创建计划，配电，通道巡检"},
                })
                events = []
                while True:
                    event = ws.receive_json()
                    events.append(event)
                    if event["type"] in {"done", "error"}:
                        break

        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual(events[-1]["data"], {})
        self.assertEqual(runtime.direct_agent_requests[0][0], "plan_creation")
        self.assertIn("创建计划，配电，通道巡检", runtime.direct_agent_requests[0][1])
        self.assertEqual(runtime.graph_messages, [])

    def test_schedule_message_may_be_omitted_or_null(self):
        payload = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        for message_value in ("omitted", None, ""):
            with self.subTest(message_value=message_value):
                runtime = _Runtime()
                request = {
                    "type": "work_order_schedule",
                    "thread_id": f"schedule-message-{message_value}",
                    "payload": payload,
                }
                if message_value != "omitted":
                    request["message"] = message_value
                with patch(
                    "agents.work_order_scheduling.split_and_schedule.tools."
                    "rework_orders.fetch_existing_orders",
                    return_value=[],
                ):
                    with TestClient(create_app(runtime)) as client:
                        with client.websocket_connect("/v1/chat/ws") as ws:
                            ws.send_json(request)
                            while True:
                                event = ws.receive_json()
                                if event["type"] in {"done", "error"}:
                                    break

                self.assertEqual(event["type"], "done")
                self.assertNotIn(
                    "用户补充的业务上下文", runtime.graph_messages[0])

    def test_schedule_approval_buttons_use_structured_actions(self):
        html = CHAT_HTML_FILE.read_text(encoding="utf-8")
        self.assertIn("displayArguments?.confirmation", html)
        self.assertIn("displayArguments?.schedulePreview", html)
        self.assertNotIn("displayArguments?.scheduleResult", html)
        self.assertIn("confirmationView?.actions", html)
        self.assertIn("decide(spec.action, spec.comment || '')", html)
        self.assertNotIn("displayArguments?.['确认视图']", html)
        self.assertNotIn("displayArguments?.['完整组装结果']", html)

    def test_plan_creation_field_artifact_renders_supported_controls(self):
        html = CHAT_HTML_FILE.read_text(encoding="utf-8")
        self.assertIn("item?.display === true", html)
        self.assertIn("fieldType === 'workNature'", html)
        self.assertIn("fieldType === 'startTime'", html)
        self.assertIn("fieldType === 'endTime'", html)
        self.assertIn("fieldType === 'startAndEndTime'", html)
        self.assertIn("fieldTypes.includes('startAndEndTime')", html)
        self.assertIn("control.type = 'date'", html)
        self.assertIn("placeholder.textContent = '请选择作业性质'", html)
        self.assertIn("action.textContent = '填入对话框'", html)
        self.assertIn("input.value = [input.value.trim(), parts.join('，')]", html)

    def test_plan_creation_area_artifact_renders_unit_selector(self):
        html = CHAT_HTML_FILE.read_text(encoding="utf-8")
        self.assertIn("function renderPlanAreaOptions(units)", html)
        self.assertIn("unit?.setAreaCode && unit?.name", html)
        self.assertIn("select.name = 'setAreaCode'", html)
        self.assertIn("item?.display === true && item.type === 'setAreaCode'", html)
        self.assertIn("renderPlanAreaOptions(areaField.units)", html)
        self.assertNotIn("item.type === 'plan_creation_area_options'", html)

    def test_plan_creation_page_exposes_plan_creation_test_button(self):
        html = CHAT_HTML_FILE.read_text(encoding="utf-8")
        self.assertIn("id=\"planCreationTest\"", html)
        self.assertIn("type: directAgent, thread_id: threadId, payload: {}", html)
        self.assertIn("planCreationTest.onclick", html)
        self.assertIn("socket.onopen = () => { status.textContent = '已连接'; setBusy(busy); };", html)
        self.assertIn("socket.send(JSON.stringify({message: text, thread_id: threadId}))", html)
        self.assertIn("renderExamples(exampleArtifact?.data?.examples)", html)
        self.assertIn("item?.question", html)

    def test_page_debug_payload_can_embed_mock_existing_rows(self):
        runtime = _Runtime()
        payload = json.loads(APPROVAL_DATA_FILE.read_text(encoding="utf-8"))
        with patch(
            "agents.work_order_scheduling.split_and_schedule.tools.rework_orders.fetch_existing_orders",
        ) as fetch:
            with TestClient(create_app(runtime)) as client:
                with client.websocket_connect("/v1/chat/ws") as ws:
                    ws.send_json({
                        "type": "work_order_schedule",
                        "thread_id": "schedule-mock-reworked",
                        "payload": payload,
                        "enforce_quota": False,
                    })
                    while True:
                        event = ws.receive_json()
                        if event["type"] in {"done", "error"}:
                            break

        fetch.assert_not_called()
        self.assertEqual(event["type"], "done")
        result = event["artifacts"][0]["data"]
        self.assertEqual(result["entry"], "insertRework")
        self.assertEqual(result["impactChains"]["stats"]["roundCounts"], [2])

    def test_payload_enters_agent_runtime_and_delivers_artifact(self):
        runtime = _Runtime()
        payload = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        with patch(
            "agents.work_order_scheduling.split_and_schedule.tools.rework_orders.fetch_existing_orders",
            return_value=[],
        ) as fetch:
            with TestClient(create_app(runtime)) as client:
                with client.websocket_connect("/v1/chat/ws") as ws:
                    ws.send_json({
                        "type": "work_order_schedule",
                        "thread_id": "schedule-1",
                        "payload": payload,
                        "message": "优先关注本次窗口内的机场作业冲突",
                    })
                    events = []
                    while True:
                        event = ws.receive_json()
                        events.append(event)
                        if event["type"] in {"done", "error"}:
                            break
        fetch.assert_called_once()
        self.assertEqual(events[0]["type"], "start")
        self.assertEqual(events[-1]["type"], "done")
        self.assertEqual(
            [e["status"] for e in events if e["type"] == "step"],
            ["in_progress", "completed"],
        )
        self.assertTrue(any(e["type"] == "delta" for e in events))
        self.assertIn("新工单 16 张", events[-1]["answer"])
        artifact = events[-1]["artifacts"][0]
        self.assertEqual(artifact["type"], "scheduled_work_orders")
        self.assertEqual(artifact["data"]["planSetInfo"]["workOrderCount"], 16)
        self.assertEqual(len(artifact["data"]["planStrategyList"]), 2)
        self.assertEqual(runtime.artifact_store.list("schedule-1"), [])
        self.assertEqual(len(runtime.graph_messages), 1)
        self.assertEqual(runtime.direct_agent_requests[0][0], "split_and_schedule")
        self.assertNotIn("planStrategyList", runtime.graph_messages[0])
        self.assertNotIn("请将排班任务交给", runtime.graph_messages[0])
        self.assertIn("用户补充的业务上下文", runtime.graph_messages[0])
        self.assertIn("优先关注本次窗口内的机场作业冲突", runtime.graph_messages[0])
        request_id = re.search(r"请求编号 ([0-9a-f]+)", runtime.graph_messages[0]).group(1)
        self.assertEqual(
            runtime.workflow_state_store.load("schedule-1", REQUEST_NAMESPACE, request_id)["payload"],
            payload,
        )

    def test_split_and_schedule_type_calls_agent_directly(self):
        runtime = _Runtime()
        payload = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        with patch(
            "agents.work_order_scheduling.split_and_schedule.tools."
            "rework_orders.fetch_existing_orders",
            return_value=[],
        ):
            with TestClient(create_app(runtime)) as client:
                with client.websocket_connect("/v1/chat/ws") as ws:
                    ws.send_json({
                        "type": "split_and_schedule",
                        "thread_id": "schedule-direct-1",
                        "payload": payload,
                    })
                    while True:
                        event = ws.receive_json()
                        if event["type"] in {"done", "error"}:
                            break

        self.assertEqual(event["type"], "done")
        self.assertEqual(runtime.direct_agent_requests[0][0], "split_and_schedule")
        self.assertEqual(event["artifacts"][0]["type"], "scheduled_work_orders")

    def test_invalid_payload_returns_error_without_graph_dispatch(self):
        runtime = _Runtime()
        with TestClient(create_app(runtime)) as client:
            with client.websocket_connect("/v1/chat/ws") as ws:
                ws.send_json({
                    "type": "work_order_schedule",
                    "thread_id": "schedule-2",
                    "payload": {},
                })
                error = ws.receive_json()
        self.assertEqual(error["type"], "error")
        self.assertIn("planSetInfo", error["message"])
        self.assertEqual(runtime.graph_messages, [])

    def test_existing_rows_is_rejected(self):
        runtime = _Runtime()
        with TestClient(create_app(runtime)) as client:
            with client.websocket_connect("/v1/chat/ws") as ws:
                ws.send_json({
                    "type": "work_order_schedule",
                    "payload": {},
                    "existing_rows": [],
                })
                event = ws.receive_json()
        self.assertEqual(event["type"], "error")
        self.assertIn("existing_rows", event["message"])


if __name__ == "__main__":
    unittest.main()
