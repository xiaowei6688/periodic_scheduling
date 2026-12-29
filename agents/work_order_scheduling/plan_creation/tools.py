"""计划创建 Agent 的业务查询和 JSON 组装工具。"""

from __future__ import annotations

import re
import time
import unicodedata
from decimal import Decimal
from typing import Any, Literal

from langchain_core.tools import tool

from core.artifacts import make_artifact_result_tool
from core.steps import with_progress
from agents.work_order_scheduling.shared.auth import ApiError
from agents.work_order_scheduling.shared.client import get_shared_client
from .service import (
    assemble_plan, calculate_plan_date, professional_area_code, professional_code,
)


_ROUTE_KEY_FIELDS = (
    "key", "value", "id", "guid", "dictKey", "routeType", "trackType",
)
_ROUTE_NAME_FIELDS = (
    "title", "label", "name", "dictValue", "routeTypeName", "trackTypeName",
)
_ROUTE_DEVICE_TYPES = {"输电": "tms", "配电": "dms", "变电": "sms"}
_ROUTE_WORK_NATURES = {
    "输电": {"本体日常巡视", "红外巡视", "鸟害巡视", "三跨巡视", "导线巡视", "光缆检测"},
    "配电": {"自主化巡检", "故障巡视", "红外巡视"},
    "变电": set(),
}
_WORK_NATURE_KEY_FIELDS = (
    "dictKey", "code", "key", "value", "id", "guid", "workNatureSub",
)
_TREE_CHILD_FIELDS = ("children", "childList", "nodes")
_PLAN_PROFESSIONAL_KEYS = {"dms", "tms", "sms"}
_TREE_LINE_CACHE: dict[tuple[str, str, str], list[dict[str, str]]] = {}
_AREA_CACHE: dict[tuple[str, str, str], dict[str, str]] = {}
_LINE_AREA_CACHE: dict[tuple[str, str], dict[str, str]] = {}
_VOLTAGE_LEVEL_CACHE: dict[
    tuple[str, str, str], tuple[float, dict[str, Any]]
] = {}
_VOLTAGE_LEVEL_CACHE_SECONDS = 30.0


def _response_data(result: dict[str, Any]) -> Any:
    code = result.get("code")
    if code not in (None, 200, "200"):
        raise ApiError(f"业务接口失败 code={code} msg={result.get('msg')!r}")
    return result.get("data", result)


def _plan_work_nature_tree(value: Any) -> list[dict[str, Any]]:
    """只保留计划创建支持的三个专业作业性质分支。"""
    return [
        item for item in value if isinstance(item, dict)
        and str(item.get("dictKey") or "").strip() in _PLAN_PROFESSIONAL_KEYS
    ] if isinstance(value, list) else []


def _project_units(value: Any) -> list[dict[str, str]]:
    """Extract the unit identity fields needed from the project collection tree."""
    units: list[dict[str, str]] = []
    seen: set[str] = set()

    def visit(item: Any) -> None:
        if isinstance(item, list):
            for child in item:
                visit(child)
            return
        if not isinstance(item, dict):
            return
        area_code = str(item.get("areaCode") or "").strip()
        area_name = str(item.get("areaCodeZh") or "").strip()
        if area_code and area_name and area_code not in seen:
            seen.add(area_code)
            units.append({"areaCode": area_code, "areaCodeZh": area_name})
        for child in item.values():
            if isinstance(child, (dict, list)):
                visit(child)

    visit(value)
    return units


def _voltage_signature(value: Any) -> tuple[set[Decimal], str]:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    text = re.sub(r"\s+", "", text).replace("千伏", "kv")
    current = (
        "dc" if "直流" in text or "dc" in text
        else "ac" if "交流" in text or "ac" in text
        else ""
    )
    numbers = re.findall(r"(\d+(?:\.\d+)?)kv", text)
    if not numbers:
        match = re.fullmatch(r"(?:ac|dc|交流|直流)?(\d+(?:\.\d+)?)", text)
        numbers = [match.group(1)] if match else []
    return {Decimal(number) for number in numbers}, current


def _filter_voltage_levels(
    levels: list[dict[str, str]], user_voltage: str,
) -> list[dict[str, str]]:
    query = re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(user_voltage or ""))).casefold()
    if not query:
        return levels
    query_numbers, query_current = _voltage_signature(query)
    matches: list[dict[str, str]] = []
    for level in levels:
        code = re.sub(r"\s+", "", level["voltageLevel"]).casefold()
        name = re.sub(r"\s+", "", level["name"]).casefold()
        if query in (code, name):
            matches.append(level)
            continue
        code_numbers, code_current = _voltage_signature(code)
        name_numbers, name_current = _voltage_signature(name)
        candidate_numbers = code_numbers | name_numbers
        candidate_current = code_current or name_current
        if (
            query_numbers
            and bool(query_numbers & candidate_numbers)
            and (
                not query_current
                or not candidate_current
                or query_current == candidate_current
            )
        ):
            matches.append(level)
    return matches


def _selectable_keys(value: Any) -> list[str]:
    keys: list[str] = []

    def add(item: Any) -> None:
        if isinstance(item, (str, int)) and not isinstance(item, bool):
            key = str(item).strip()
            if key and key not in keys:
                keys.append(key)

    def visit(item: Any) -> None:
        if isinstance(item, list):
            for child in item:
                visit(child)
            return
        if not isinstance(item, dict):
            add(item)
            return
        for container in ("keys", "data", "records", "list"):
            if container in item:
                visit(item[container])
                return
        for field in _ROUTE_KEY_FIELDS:
            if field in item:
                add(item[field])
                return

    visit(value)
    return keys


def _route_type_index(value: Any) -> dict[str, str]:
    index: dict[str, str] = {}

    def visit(item: Any) -> None:
        if isinstance(item, list):
            for child in item:
                visit(child)
            return
        if not isinstance(item, dict):
            return
        key = next(
            (str(item[field]).strip() for field in _ROUTE_KEY_FIELDS
             if field in item and item[field] not in (None, "")),
            "",
        )
        name = next(
            (str(item[field]).strip() for field in _ROUTE_NAME_FIELDS
             if field in item and item[field] not in (None, "")),
            "",
        )
        if key and name:
            index.setdefault(key, name)
        for child in item.values():
            if isinstance(child, (dict, list)):
                visit(child)

    visit(value)
    return index


def _work_nature_leaf(value: Any, work_nature_sub: str) -> dict[str, str]:
    target = str(work_nature_sub).strip()

    def find(item: Any) -> dict[str, str] | None:
        if isinstance(item, list):
            for child in item:
                result = find(child)
                if result is not None:
                    return result
            return None
        if not isinstance(item, dict):
            return None
        children = next(
            (item[field] for field in _TREE_CHILD_FIELDS
             if isinstance(item.get(field), list)),
            [],
        )
        node_key = next(
            (str(item[field]).strip() for field in _WORK_NATURE_KEY_FIELDS
             if item.get(field) not in (None, "")),
            "",
        )
        if node_key == target:
            remark = str(item.get("remark") or "").strip()
            if not remark:
                raise ValueError(f"作业性质 {target!r} 缺少 remark")
            name = str(item.get("dictValue") or item.get("name") or "").strip()
            if not name:
                raise ValueError(f"作业性质 {target!r} 缺少名称")
            return {"remark": remark, "name": name}
        return find(children)

    result = find(value)
    if result is None:
        raise ValueError(f"作业性质树中未找到可选节点 {target!r}")
    return result


def _work_nature_remark(value: Any, work_nature_sub: str) -> str:
    return _work_nature_leaf(value, work_nature_sub)["remark"]


def _work_nature_matches(
    value: Any,
    professional: str,
    work_nature_name: str,
) -> list[dict[str, str]]:
    query = re.sub(r"\s+", "", str(work_nature_name or "")).casefold()
    candidates = _work_nature_candidates(value, professional)
    exact = [
        item for item in candidates
        if re.sub(r"\s+", "", item["name"]).casefold() == query
    ]
    partial = [
        item for item in candidates
        if query in re.sub(r"\s+", "", item["name"]).casefold()
        or re.sub(r"\s+", "", item["name"]).casefold() in query
    ]
    return exact or partial


def _work_nature_candidates(
    value: Any,
    professional: str,
) -> list[dict[str, str]]:
    category = professional_code(professional)
    roots = [
        item for item in _plan_work_nature_tree(value)
        if str(item.get("dictKey") or "").strip() == category
    ]
    candidates: list[dict[str, str]] = []

    def visit(item: Any, path: list[str]) -> None:
        if not isinstance(item, dict):
            return
        name = str(item.get("dictValue") or item.get("name") or "").strip()
        key = str(item.get("dictKey") or "").strip()
        remark = str(item.get("remark") or "").strip()
        current_path = [*path, name] if name else path
        if key and name and remark:
            candidates.append({
                "workNatureSub": key,
                "name": name,
                "workNature": remark,
                "path": " - ".join(current_path),
            })
        for field in _TREE_CHILD_FIELDS:
            children = item.get(field)
            if isinstance(children, list):
                for child in children:
                    visit(child, current_path)
                break

    for root in roots:
        visit(root, [])
    return candidates


def _plan_frequency_name(result: dict[str, Any]) -> str:
    frequency = result["inspectionFrequency"]
    if frequency == "天":
        return f"每天{result['dailyInspectionFrequency']}次"
    if frequency == "周":
        times = (
            len(result["weeklyFrequency"].split(","))
            if result.get("weeklyFrequency") else int(result["randomInspectionTimes"])
        )
        return f"每周{times}次"
    if frequency == "月":
        times = (
            len(result["monthlyFrequency"].split(","))
            if result.get("monthlyFrequency") else int(result["randomInspectionTimes"])
        )
        return f"每月{times}次"
    if frequency == "周期内":
        return f"周期内{result['withinCycleTimes']}次"
    if "customIntervalDays" in result:
        return f"每{result['customIntervalDays']}天1次"
    return f"每{result['customIntervalMonths']}个月1次"


def _generated_plan_set_name(
    result: dict[str, Any], *, area_name: str, professional: str, work_nature_name: str,
) -> str:
    year = result["preStartDate"][:4]
    return (
        f"{year}年{area_name}{professional}{work_nature_name}"
        f"{_plan_frequency_name(result)}增补"
    )


def _voltage_groups(value: Any) -> list[Any]:
    """接受单位数组、单个单位对象和常见分页包装。"""
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        for key in ("records", "list", "rows", "data"):
            if key in value:
                return _voltage_groups(value[key])
        if "children" in value:
            return [value]
    return []


def _voltage_levels(
    value: Any, professional_category: str, dept_code: str = "",
) -> list[dict[str, str]]:
    levels: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for group in _voltage_groups(value):
        if not isinstance(group, dict):
            continue
        children = group.get("children")
        if not isinstance(children, list):
            continue
        area_code = str(group.get("guid") or group.get("cuGuid") or dept_code or "").strip()
        area_name = str(group.get("name") or "").strip()
        for child in children:
            if not isinstance(child, dict):
                continue
            voltage_level = str(child.get("voltageLevel") or child.get("cuGuid") or "").strip()
            parent_guid = str(child.get("parentGuid") or area_code).strip()
            resolved_area_code = area_code or parent_guid
            if not voltage_level or not parent_guid:
                continue
            identity = (voltage_level, parent_guid)
            if identity in seen:
                continue
            seen.add(identity)
            levels.append({
                "name": str(child.get("name") or voltage_level).strip(),
                "voltageLevel": voltage_level,
                "parentGuid": parent_guid,
                "setAreaCode": resolved_area_code,
                "areaName": area_name,
            })
            _AREA_CACHE[(professional_category, voltage_level, parent_guid)] = {
                "setAreaCode": resolved_area_code,
                "areaName": area_name,
            }
    return levels


def _tree_voltage_levels(
    value: Any,
    professional_category: str,
    dept_code: str = "",
) -> list[dict[str, str]]:
    levels: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for department in _voltage_groups(value):
        if not isinstance(department, dict):
            continue
        department_guid = str(department.get("guid") or dept_code or "").strip()
        department_name = str(department.get("name") or "").strip()
        children = department.get("children")
        for level in children if isinstance(children, list) else []:
            if not isinstance(level, dict):
                continue
            voltage_level = str(level.get("voltageLevel") or level.get("cuGuid") or "").strip()
            parent_guid = str(level.get("parentGuid") or department_guid).strip()
            line_items = level.get("children")
            line_items = line_items if isinstance(line_items, list) else []
            lines = [
                {
                    "lineGuid": str(item.get("guid") or "").strip(),
                    "lineName": str(item.get("name") or "").strip(),
                    "voltageLevel": voltage_level,
                    "setAreaCode": department_guid,
                    "areaName": department_name,
                }
                for item in line_items
                if isinstance(item, dict)
                and str(item.get("guid") or "").strip()
                and str(item.get("name") or "").strip()
            ]
            if not voltage_level or not parent_guid:
                continue
            _TREE_LINE_CACHE[(professional_category, voltage_level, parent_guid)] = lines
            _AREA_CACHE[(professional_category, voltage_level, parent_guid)] = {
                "setAreaCode": department_guid,
                "areaName": department_name,
            }
            for line in lines:
                _LINE_AREA_CACHE[(professional_category, line["lineGuid"])] = line
            identity = (voltage_level, parent_guid)
            if identity not in seen:
                seen.add(identity)
                levels.append({
                    "name": str(level.get("name") or voltage_level).strip(),
                    "voltageLevel": voltage_level,
                    "parentGuid": parent_guid,
                    "setAreaCode": department_guid,
                    "areaName": department_name,
                })
    return levels


def _lines(
    value: Any,
    voltage_level: str,
    professional_category: str,
    parent_guid: str,
) -> list[dict[str, str]]:
    lines: list[dict[str, str]] = []
    area = _AREA_CACHE.get((professional_category, voltage_level, parent_guid), {
        "setAreaCode": parent_guid, "areaName": "",
    })
    for item in value if isinstance(value, list) else []:
        if not isinstance(item, dict):
            continue
        line_guid = str(item.get("lineGuid") or "").strip()
        line_name = str(item.get("lineName") or "").strip()
        if line_guid and line_name:
            lines.append({
                "lineGuid": line_guid,
                "lineName": line_name,
                "voltageLevel": voltage_level,
                **area,
            })
            _LINE_AREA_CACHE[(professional_category, line_guid)] = lines[-1]
    return lines


def _fetch_plan_lines(
    professional: Literal["输电", "配电", "变电"],
    voltage_level: str,
    parent_guid: str,
) -> list[dict[str, str]]:
    normalized_voltage = str(voltage_level).strip()
    result = get_shared_client().post(
        "/api/data-server/imageLib/getImageLibLineList",
        {
            "professionalCategory": professional_code(professional),
            "voltageLevel": normalized_voltage,
            "parentGuid": str(parent_guid).strip(),
            "towerTag": "",
        },
    )
    return _lines(
        _response_data(result), normalized_voltage,
        professional_code(professional), str(parent_guid).strip(),
    )


def _fetch_tree_lines(
    professional: Literal["配电", "变电"],
    voltage_level: str,
    parent_guid: str,
) -> list[dict[str, str]]:
    category = professional_code(professional)
    cache_key = (category, str(voltage_level).strip(), str(parent_guid).strip())
    cached = _TREE_LINE_CACHE.get(cache_key)
    if cached is not None:
        return cached
    endpoint = {
        "dms": "/api/data-server/imageLib/getDmsTree",
        "sms": "/api/data-server/imageLib/getSmsTree",
    }[category]
    payload = {
        "deptCode": str(parent_guid).strip(),
        "professionalCategory": category,
        "towerTag": "",
    }
    if category == "sms":
        payload["filter"] = 0
    result = get_shared_client().post(endpoint, payload)
    _tree_voltage_levels(_response_data(result), category)
    return _TREE_LINE_CACHE.get(cache_key, [])


def _available_plan_lines(
    professional: Literal["输电", "配电", "变电"],
    voltage_level: str,
    parent_guid: str,
) -> list[dict[str, str]]:
    if professional == "输电":
        return _fetch_plan_lines(professional, voltage_level, parent_guid)
    return _fetch_tree_lines(professional, voltage_level, parent_guid)


@tool("get_plan_ownership_units")
def get_plan_ownership_units(
    professional: Literal["输电", "配电", "变电"],
) -> Any:
    """查询专业单位字典，将 dictKey/ dictValue 转为 areaCode/areaCodeZh；不得使用记录 id。"""
    result = get_shared_client().get(
        "/api/zxhc-system/dict-biz/dictionary",
        {"code": professional_area_code(professional)},
    )
    data = _response_data(result)
    units: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict):
            continue
        code = str(item.get("dictKey") or "").strip()
        name = str(item.get("dictValue") or "").strip()
        if code and name and code not in seen:
            units.append({"areaCode": code, "areaCodeZh": name})
            seen.add(code)
    return units


@tool("calculate_plan_calendar_date")
def calculate_plan_calendar_date(
    base_date: str = "今天",
    offset_years: int = 0,
    offset_months: int = 0,
    offset_weeks: int = 0,
    offset_days: int = 0,
    day_of_month: int = 0,
    boundary: Literal[
        "无", "周初", "周末", "月初", "月末", "季度初", "季度末", "年初", "年末"
    ] = "无",
    weekday: int = 0,
    weekday_direction: Literal["本周", "下一个", "上一个"] = "本周",
) -> dict[str, str]:
    """执行自然语言时间对应的结构化日历计算；基准默认是上海时区的今天。"""
    return calculate_plan_date(
        base_date=base_date, offset_years=offset_years, offset_months=offset_months,
        offset_weeks=offset_weeks, offset_days=offset_days,
        day_of_month=day_of_month, boundary=boundary,
        weekday=weekday, weekday_direction=weekday_direction,
    )


def _calendar_progress_summary(args: dict[str, Any]) -> str:
    base_date = str(args.get("base_date") or "今天").strip()
    offset_months = int(args.get("offset_months") or 0)
    if base_date in {"今天", "今日"}:
        period = {
            -1: "上个月",
            0: "本月",
            1: "下个月",
        }.get(offset_months)
        if period is None:
            direction = "后" if offset_months > 0 else "前"
            period = f"{abs(offset_months)}个月{direction}"
    else:
        period = base_date
        if offset_months:
            direction = "后" if offset_months > 0 else "前"
            period += f"{abs(offset_months)}个月{direction}"
    boundary = str(args.get("boundary") or "无").strip()
    day_of_month = int(args.get("day_of_month") or 0)
    if day_of_month:
        period += f"{day_of_month}号"
    return period if boundary == "无" else f"{period}{boundary}"


@tool("get_plan_projects")
def get_plan_projects(professional: Literal["输电", "配电", "变电"]) -> Any:
    """查询指定专业的项目集合，提取项目中的 areaCode 和 areaCodeZh。"""
    result = get_shared_client().get(
        "/api/main-cycle-server/projectTree/projectCollection",
        {"professionalCategory": professional_code(professional)},
    )
    return _project_units(_response_data(result))


@tool("get_plan_voltage_levels")
def get_plan_voltage_levels(
    professional: Literal["输电", "配电", "变电"],
    dept_code: str = "",
    user_voltage: str = "",
) -> dict[str, Any]:
    """查询电压分组。status=no_match 表示本查询已完成且相同参数不得重试。"""
    normalized_dept_code = str(dept_code or "").strip()
    category = professional_code(professional)
    normalized_voltage = str(user_voltage or "").strip().casefold()
    cache_key = (category, normalized_dept_code, normalized_voltage)
    cached = _VOLTAGE_LEVEL_CACHE.get(cache_key)
    now = time.monotonic()
    if cached is not None and now - cached[0] <= _VOLTAGE_LEVEL_CACHE_SECONDS:
        return {
            **cached[1],
            "levels": [dict(item) for item in cached[1]["levels"]],
        }
    endpoint = {
        "tms": "/api/data-server/imageLib/getTmsVoltageLevel",
        "dms": "/api/data-server/imageLib/getDmsTree",
        "sms": "/api/data-server/imageLib/getSmsTree",
    }[category]
    payload = {
        "deptCode": normalized_dept_code,
        "professionalCategory": category,
        "towerTag": "",
    }
    if category == "sms":
        payload["filter"] = 0
    result = get_shared_client().post(endpoint, payload)
    data = _response_data(result)
    levels = (
        _voltage_levels(data, category, normalized_dept_code)
        if professional == "输电"
        else _tree_voltage_levels(data, category, normalized_dept_code)
    )
    filtered = _filter_voltage_levels(levels, user_voltage)
    query_key = "|".join((category, normalized_dept_code or "*", normalized_voltage or "*"))
    status = "matched" if filtered else "no_match"
    if filtered:
        reason = "matched"
        if category in {"dms", "sms"} and not any(
            _TREE_LINE_CACHE.get((category, item["voltageLevel"], item["parentGuid"]))
            for item in filtered
        ):
            reason = "matched_no_lines"
        message = (
            f"查询已完成，找到 {len(filtered)} 个匹配电压等级；请从 levels 继续处理。"
            if reason == "matched"
            else "已匹配电压等级，但本次返回中没有该电压下的可用线路；不得表述为电压不存在。"
        )
    elif levels:
        reason = "no_voltage_match"
        message = "本次已解析出电压等级，但未匹配用户指定电压；可参考 availableLevels，不能声称电压树未配置。"
    else:
        empty = not data or (
            isinstance(data, dict)
            and any(key in data and not data[key] for key in ("records", "list", "rows", "data"))
        )
        reason = "empty_response" if empty else "unrecognized_structure"
        message = (
            "当前专业、单位条件下接口返回为空；不能据此断言系统未配置电压树。"
            if empty else "接口返回了数据，但未解析到有效电压节点；需核对返回结构和电压编码、归属单位字段，不能断言系统未配置电压树。"
        )
    if not filtered:
        message += " 不得改写为 AC/交流 等同义表达或清空单位条件重复查询。"
    result = {
        "status": status,
        "reason": reason,
        "queryKey": query_key,
        "levels": [dict(item) for item in filtered],
        "availableLevels": [dict(item) for item in levels] if not filtered else [],
        "retryAllowed": False,
        "diagnostics": {
            "endpoint": endpoint,
            "deptCode": normalized_dept_code,
            "rawGroupCount": len(_voltage_groups(data)),
            "parsedLevelCount": len(levels),
            "matchedLevelCount": len(filtered),
        },
        "message": message,
    }
    _VOLTAGE_LEVEL_CACHE[cache_key] = (time.monotonic(), result)
    return result


@tool("get_plan_lines")
def get_plan_lines(
    professional: Literal["输电", "配电", "变电"],
    voltage_level: str,
    parent_guid: str,
    line_name: str = "",
) -> dict[str, Any]:
    """查询线路；可按名称过滤，最多向模型返回 20 条候选及匹配总数。"""
    lines = _available_plan_lines(professional, voltage_level, parent_guid)
    query = str(line_name or "").strip().casefold()
    matches = [
        line for line in lines
        if not query or query in line["lineName"].casefold()
    ]
    return {
        "lines": matches[:20],
        "totalMatches": len(matches),
        "hasMore": len(matches) > 20,
    }


@tool("get_work_nature_tree")
def get_work_nature_tree(
    professional: Literal["输电", "配电", "变电"] | None = None,
    work_nature_name: str = "",
) -> Any:
    """查询作业性质；提供专业和用户原始名称时，返回可直接选择的匹配节点。"""
    result = get_shared_client().get(
        "/api/zxhc-system/dict-biz/dictionary-tree",
        {"code": "work_nature_tree"},
    )
    data = _response_data(result)
    if professional and str(work_nature_name or "").strip():
        matches = _work_nature_matches(data, professional, work_nature_name)
        response: dict[str, Any] = {
            "matches": matches,
            "totalMatches": len(matches),
        }
        if not matches:
            response["candidates"] = _work_nature_candidates(data, professional)
        return response
    return _plan_work_nature_tree(data)


@tool("get_route_type_tree")
def get_route_type_tree(professional: Literal["输电", "配电", "变电"]) -> Any:
    """查询指定专业的航线类型树。professional 必须传用户表达的中文专业。"""
    result = get_shared_client().get(
        "/api/main-server/route/common/getRouteTypeTree",
        {"deviceType": _ROUTE_DEVICE_TYPES[professional]},
    )
    return _response_data(result)


@tool("get_selectable_route_keys")
def get_selectable_route_keys(work_nature_sub: str) -> Any:
    """查询指定二级作业性质当前允许选择的航线类型 key。"""
    result = get_shared_client().get(
        "/api/main-server/route/natureTrackType/tree-keys",
        {"workNatureSub": str(work_nature_sub).strip()},
    )
    return _response_data(result)


@tool("get_selectable_route_types")
def get_selectable_route_types(
    professional: Literal["输电", "配电", "变电"],
    work_nature_sub: str,
) -> dict[str, Any]:
    """同时查询航线类型树和作业性质可选 key，返回 key 对应的明确航线名称。"""
    return _selectable_route_types(get_shared_client(), professional, work_nature_sub)


def _selectable_route_types(
    client: Any,
    professional: Literal["输电", "配电", "变电"],
    work_nature_sub: str,
) -> dict[str, Any]:
    """查询作业性质可用航线，并标记可见光默认项。"""
    tree = _response_data(client.get(
        "/api/main-server/route/common/getRouteTypeTree",
        {"deviceType": _ROUTE_DEVICE_TYPES[professional]},
    ))
    key_data = _response_data(client.get(
        "/api/main-server/route/natureTrackType/tree-keys",
        {"workNatureSub": str(work_nature_sub).strip()},
    ))
    keys = _selectable_keys(key_data)
    route_index = _route_type_index(tree)
    route_types = [
        {"key": key, "name": route_index[key]}
        for key in keys if key in route_index
    ]
    default_route_type = next(
        (
            route_type for route_type in route_types
            if "可见光" in str(route_type.get("name") or "")
        ),
        None,
    )
    return {
        "keys": keys,
        "routeTypes": route_types,
        "defaultRouteType": default_route_type,
        "unmatchedKeys": [key for key in keys if key not in route_index],
    }


def _resolve_track_type(
    client: Any,
    professional: Literal["输电", "配电", "变电"],
    work_nature_name: str,
    work_nature_sub: str,
    track_type: str,
) -> str:
    """仅白名单作业性质查询航线；其他作业性质始终不设置 trackType。"""
    if str(work_nature_name or "").strip() not in _ROUTE_WORK_NATURES[professional]:
        return ""
    requested = str(track_type or "").strip()
    selectable = _selectable_route_types(client, professional, work_nature_sub)
    route_types = selectable["routeTypes"]
    if not route_types:
        return ""
    available_keys = {str(item.get("key") or "").strip() for item in route_types}
    if requested:
        return requested if requested in available_keys else ""
    default_route = selectable.get("defaultRouteType")
    return str((default_route or {}).get("key") or "").strip()


@tool("request_plan_fields")
def _request_plan_fields(
    fields: list[str],
    work_nature_lookup_attempted: bool = False,
    professional: Literal["输电", "配电", "变电"] | None = None,
) -> list[dict[str, Any]]:
    """生成补充组件；追问作业性质时必须传上下文中的中文 professional，工具生成 professionalCategory。"""
    allowed = {"workNature", "startTime", "endTime", "startAndEndTime"}
    result = []
    for field in fields:
        name = str(field or "").strip()
        if name == "workNature" and not work_nature_lookup_attempted:
            continue
        if name in allowed:
            item = {"type": name, "display": True}
            if name == "workNature":
                if professional is None:
                    raise ValueError("补充作业性质时必须传入上下文中已确定的 professional（输电、配电或变电）")
                item["professionalCategory"] = professional_code(professional)
            if item not in result:
                result.append(item)
    return result


request_plan_fields = with_progress(
    make_artifact_result_tool(
        _request_plan_fields,
        artifact_type="plan_creation_fields",
        summary=lambda result: (
            f"需要补充 {len(result)} 个计划字段"
            if result else "无需补充计划字段"
        ),
    ),
    title="生成计划字段选择项",
)


@tool("request_plan_area_selection")
def _request_plan_area_selection(units: list[dict[str, str]]) -> list[dict[str, Any]]:
    """返回跨单位线路选择时供前端展示的单位候选。"""
    result: list[dict[str, str]] = []
    for unit in units:
        code = str(
            unit.get("setAreaCode") or unit.get("areaCode")
            or unit.get("guid") or ""
        ).strip()
        name = str(
            unit.get("name") or unit.get("areaName")
            or unit.get("areaCodeZh") or ""
        ).strip()
        candidate = {"setAreaCode": code, "name": name}
        if code and name and candidate not in result:
            result.append(candidate)
    if not result:
        raise ValueError("至少需要一个有效的单位候选")
    return [{"type": "setAreaCode", "display": True, "units": result}]


request_plan_area_selection = with_progress(
    make_artifact_result_tool(
        _request_plan_area_selection,
        artifact_type="plan_creation_fields",
        summary=lambda result: f"需要从 {len(result[0]['units'])} 个单位中选择",
    ),
    title="生成单位选择项",
)


@tool("assemble_plan_creation")
def _assemble_plan_creation(
    plan_set_name: str,
    professional: Literal["输电", "配电", "变电"],
    work_nature_sub: str,
    pre_start_date: str,
    pre_end_date: str,
    voltage_level: str,
    voltage_parent_guid: str,
    line_guids: list[str],
    inspection_frequency: str = "周期内",
    select_all_lines: bool = False,
    set_area_code: str = "",
    project_id: str = "",
    inspection_method: str = "1",
    track_type: str = "",
    is_validate: str = "1",
    execution_mode: str = "",
    weekly_days: list[int] | None = None,
    monthly_days: list[int] | None = None,
    random_inspection_times: int | None = None,
    within_cycle_times: int | None = None,
    custom_interval_value: int | None = None,
    custom_interval_unit: str = "",
    daily_inspection_frequency: int = 1,
    time_periods: list[str] | None = None,
    picture_type: str = "可见光",
    tower_labels: str = "",
) -> dict[str, Any]:
    """校验并组装前端计划集预填 JSON；线路会重新查询后端并生成 lineList。"""
    client = get_shared_client()
    tree = _response_data(client.get(
        "/api/zxhc-system/dict-biz/dictionary-tree",
        {"code": "work_nature_tree"},
    ))
    work_nature_leaf = _work_nature_leaf(tree, work_nature_sub)
    resolved_track_type = _resolve_track_type(
        client, professional, work_nature_leaf["name"], work_nature_sub, track_type,
    )
    category = professional_code(professional)
    available_lines = _available_plan_lines(
        professional=professional,
        voltage_level=voltage_level,
        parent_guid=voltage_parent_guid,
    )
    selected_guids = (
        [line["lineGuid"] for line in available_lines]
        if select_all_lines
        else list(dict.fromkeys(
            str(value).strip() for value in line_guids if str(value).strip()
        ))
    )
    if not selected_guids:
        message = (
            "当前单位和电压等级下没有可用线路"
            if select_all_lines
            else "至少选择一条线路后才能组装 lineList"
        )
        raise ValueError(message)
    selected_lines = {
        guid: _LINE_AREA_CACHE.get((category, guid)) for guid in selected_guids
    }
    unknown_lines = [guid for guid, line in selected_lines.items() if line is None]
    if unknown_lines:
        raise ValueError("所选线路不属于已查询的单位和电压分组：" + ", ".join(unknown_lines))
    selected_area_code = str(set_area_code or "").strip()
    units = {
        line["setAreaCode"]: line.get("areaName", "")
        for line in selected_lines.values() if line and line.get("setAreaCode")
    }
    if selected_area_code:
        if selected_area_code not in units:
            raise ValueError("所选单位不包含任何已选线路")
        selected_guids = [
            guid for guid in selected_guids
            if selected_lines[guid]["setAreaCode"] == selected_area_code
        ]
    elif len(units) == 1:
        selected_area_code = next(iter(units))
    elif len(units) > 1:
        choices = "、".join(
            f"{name or code}({code})" for code, name in units.items()
        )
        raise ValueError(
            "所选线路属于多个单位，请先调用 request_plan_area_selection 让用户选择一个单位：" + choices
        )
    else:
        raise ValueError("无法从所选线路确定归属单位")
    selected_area_name = str(units.get(selected_area_code) or "").strip()
    if not selected_area_name:
        raise ValueError("无法从所选线路确定归属单位名称")
    if professional == "输电":
        available_guids = {line["lineGuid"] for line in available_lines}
        missing = [guid for guid in selected_guids if guid not in available_guids]
        if missing:
            raise ValueError("所选线路不属于当前电压分组：" + ", ".join(missing))
    line_objects = {
        line["lineGuid"]: line
        for line in available_lines if line["lineGuid"] in selected_guids
    }
    line_list = [
        {
            "jobObjectGuid": line_objects[guid]["lineGuid"],
            "voltageLevel": str(voltage_level).strip(),
            "jobObject": line_objects[guid]["lineName"],
        }
        for guid in selected_guids
    ]
    result = assemble_plan(
        plan_set_name=plan_set_name or "自动生成",
        professional=professional,
        work_nature=work_nature_leaf["remark"],
        work_nature_sub=work_nature_sub,
        pre_start_date=pre_start_date,
        pre_end_date=pre_end_date,
        inspection_frequency=inspection_frequency,
        set_area_code=selected_area_code,
        project_id=project_id,
        inspection_method=inspection_method,
        track_type=resolved_track_type,
        is_validate=is_validate,
        execution_mode=execution_mode,
        weekly_days=weekly_days,
        monthly_days=monthly_days,
        random_inspection_times=random_inspection_times,
        within_cycle_times=within_cycle_times,
        custom_interval_value=custom_interval_value,
        custom_interval_unit=custom_interval_unit,
        daily_inspection_frequency=daily_inspection_frequency,
        time_periods=time_periods,
        picture_type=picture_type,
        tower_labels=tower_labels,
        line_list=line_list,
    )
    result["planSetName"] = _generated_plan_set_name(
        result,
        area_name=selected_area_name,
        professional=professional,
        work_nature_name=work_nature_leaf["name"],
    )
    return result


def _plan_summary(result: dict[str, Any]) -> str:
    return (
        f"已生成计划集“{result['planSetName']}”的前端预填数据；"
        f"专业 {result['speciality']}，作业性质 {result['workNatureSub']}，"
        f"时间维度 {result['inspectionFrequency']}。"
    )


assemble_plan_creation = with_progress(
    make_artifact_result_tool(
        _assemble_plan_creation,
        artifact_type="plan_creation",
        summary=_plan_summary,
    ),
    title="组装计划集预填数据",
)

calculate_plan_calendar_date = with_progress(
    calculate_plan_calendar_date,
    title="计算计划日期",
    summary=_calendar_progress_summary,
)
get_plan_voltage_levels = with_progress(
    get_plan_voltage_levels,
    title="查询电压等级",
    summary=lambda args: " / ".join(filter(None, [
        str(args.get("professional") or "").strip(),
        str(args.get("dept_code") or "").strip(),
        str(args.get("user_voltage") or "").strip(),
    ])),
)
get_plan_lines = with_progress(
    get_plan_lines,
    title="查询线路",
)
get_selectable_route_types = with_progress(
    get_selectable_route_types,
    title="查询可选航线类型",
)

get_plan_ownership_units = with_progress(
    get_plan_ownership_units,
    title="分析归属单位",
)

get_plan_projects = with_progress(
    get_plan_projects,
    title="分析归属项目",
)

get_work_nature_tree = with_progress(
    get_work_nature_tree,
    title="解析作业性质",
)

TOOLS = [
    calculate_plan_calendar_date,
    get_plan_ownership_units,
    get_plan_projects,
    get_plan_voltage_levels,
    get_plan_lines,
    get_work_nature_tree,
    get_selectable_route_types,
    request_plan_fields,
    request_plan_area_selection,
    assemble_plan_creation,
]

__all__ = ["TOOLS", "assemble_plan_creation", "get_selectable_route_types"]
