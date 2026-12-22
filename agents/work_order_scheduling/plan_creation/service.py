"""计划创建字段归一化与 JSON 组装。"""

from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta
import re
from typing import Any
from zoneinfo import ZoneInfo


PROFESSIONAL_CODES = {
    "输电": "tms",
    "配电": "dms",
    "变电": "sms",
    "dms": "dms",
    "tms": "tms",
    "sms": "sms",
}
DEFAULT_TIME_PERIOD = "08:30:00-17:30:00"
_TIME_PERIOD_PATTERN = re.compile(
    r"^(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?-"
    r"(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?$"
)
_CHINESE_DATE_PATTERN = re.compile(
    r"^(?:(?P<year>\d{4})年)?(?P<month>\d{1,2})月(?P<day>\d{1,2})日$"
)


def professional_code(value: str) -> str:
    code = PROFESSIONAL_CODES.get(str(value).strip().lower())
    if code is None:
        raise ValueError("专业必须是输电、配电、变电、dms、tms 或 sms")
    return code


def professional_area_code(value: str) -> str:
    return f"{professional_code(value)}_area"


def _required_text(value: Any, name: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{name}不能为空")
    return text


def _business_today() -> date:
    return datetime.now(ZoneInfo("Asia/Shanghai")).date()


def calculate_plan_date(
    *,
    base_date: str = "今天",
    offset_years: int = 0,
    offset_months: int = 0,
    offset_weeks: int = 0,
    offset_days: int = 0,
    day_of_month: int = 0,
    boundary: str = "无",
    weekday: int = 0,
    weekday_direction: str = "本周",
) -> dict[str, str]:
    """Execute a model-produced calendar instruction in the business timezone."""
    if base_date in {"今天", "今日"}:
        current = _business_today()
    else:
        current = datetime.strptime(
            _date_time(base_date, end=False), "%Y-%m-%d %H:%M:%S"
        ).date()

    month_index = current.year * 12 + current.month - 1 + offset_years * 12 + offset_months
    year, month_zero = divmod(month_index, 12)
    month = month_zero + 1
    day = min(current.day, calendar.monthrange(year, month)[1])
    current = date(year, month, day) + timedelta(weeks=offset_weeks, days=offset_days)

    if day_of_month:
        last_day = calendar.monthrange(current.year, current.month)[1]
        if day_of_month < 1 or day_of_month > last_day:
            raise ValueError(f"{current.year}年{current.month}月没有{day_of_month}号")
        current = current.replace(day=day_of_month)

    if boundary == "周初":
        current -= timedelta(days=current.weekday())
    elif boundary == "周末":
        current += timedelta(days=6 - current.weekday())
    elif boundary == "月初":
        current = current.replace(day=1)
    elif boundary == "月末":
        current = current.replace(day=calendar.monthrange(current.year, current.month)[1])
    elif boundary in {"季度初", "季度末"}:
        quarter_month = ((current.month - 1) // 3) * 3 + 1
        if boundary == "季度初":
            current = date(current.year, quarter_month, 1)
        else:
            end_month = quarter_month + 2
            current = date(
                current.year, end_month,
                calendar.monthrange(current.year, end_month)[1],
            )
    elif boundary == "年初":
        current = date(current.year, 1, 1)
    elif boundary == "年末":
        current = date(current.year, 12, 31)
    elif boundary != "无":
        raise ValueError("日期边界必须是无、周初、周末、月初、月末、季度初、季度末、年初或年末")

    if weekday:
        if weekday not in range(1, 8):
            raise ValueError("星期必须在1到7之间")
        delta = weekday - 1 - current.weekday()
        if weekday_direction == "下一个":
            delta = delta % 7 or 7
        elif weekday_direction == "上一个":
            delta = -((-delta) % 7 or 7)
        elif weekday_direction != "本周":
            raise ValueError("星期方向必须是本周、下一个或上一个")
        current += timedelta(days=delta)

    text = current.isoformat()
    return {
        "date": text,
        "startDateTime": f"{text} 00:00:00",
        "endDateTime": f"{text} 23:59:59",
    }


def _date_time(value: str, *, end: bool, default_year: int | None = None) -> str:
    text = _required_text(value, "巡检日期")
    relative_dates = {
        "今天": _business_today,
        "今日": _business_today,
        "明天": lambda: _business_today() + timedelta(days=1),
    }
    if text in relative_dates:
        parsed = datetime.combine(relative_dates[text](), datetime.min.time())
        date_only = True
    else:
        chinese_date = _CHINESE_DATE_PATTERN.fullmatch(text)
        if chinese_date:
            try:
                parsed = datetime(
                    int(chinese_date.group("year") or default_year or _business_today().year),
                    int(chinese_date.group("month")),
                    int(chinese_date.group("day")),
                )
            except ValueError as exc:
                raise ValueError("巡检日期不是有效的公历日期") from exc
            date_only = True
        else:
            normalized = text.replace(".", "-").replace("/", "-")
            try:
                parsed = datetime.fromisoformat(normalized)
            except ValueError as exc:
                raise ValueError(
                    "巡检日期必须是今天、明天、M月D日、YYYY年M月D日、"
                    "YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS"
                ) from exc
            date_only = "T" not in text and " " not in text
    if date_only:
        parsed = parsed.replace(hour=23, minute=59, second=59) if end else parsed.replace(
            hour=0, minute=0, second=0
        )
    return parsed.strftime("%Y-%m-%d %H:%M:%S")


def _date_range(start_value: str, end_value: str) -> tuple[str, str]:
    start = _date_time(start_value, end=False)
    start_date = datetime.strptime(start, "%Y-%m-%d %H:%M:%S")
    end_text = _required_text(end_value, "巡检日期")
    chinese_end = _CHINESE_DATE_PATTERN.fullmatch(end_text)
    end = _date_time(
        end_text,
        end=True,
        default_year=start_date.year if chinese_end and not chinese_end.group("year") else None,
    )
    end_date = datetime.strptime(end, "%Y-%m-%d %H:%M:%S")
    if chinese_end and not chinese_end.group("year") and end_date < start_date:
        try:
            end_date = end_date.replace(year=end_date.year + 1)
        except ValueError as exc:
            raise ValueError("巡检日期不是有效的公历日期") from exc
        end = end_date.strftime("%Y-%m-%d %H:%M:%S")
    return start, end


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name}必须是正整数")
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name}必须是正整数") from exc
    if result <= 0:
        raise ValueError(f"{name}必须是正整数")
    return result


def _time_period(periods: list[str] | None) -> str:
    values = periods or [DEFAULT_TIME_PERIOD]
    normalized: list[str] = []
    for value in values:
        for segment in re.split(r"[;；]", str(value)):
            text = segment.strip()
            if not text:
                continue
            period_aliases = {
                "默认": DEFAULT_TIME_PERIOD,
                "全天": DEFAULT_TIME_PERIOD,
                "白天": DEFAULT_TIME_PERIOD,
                "工作时间": DEFAULT_TIME_PERIOD,
                "上午": "08:30:00-12:00:00",
                "早上": "08:30:00-12:00:00",
                "下午": "12:00:00-17:30:00",
            }
            text = period_aliases.get(text, text)
            text = text.replace("：", ":")
            text = re.sub(r"\s*(?:至|到|~|～|—|–|－)\s*", "-", text)
            text = re.sub(r"\s+", "", text)
            if not _TIME_PERIOD_PATTERN.fullmatch(text):
                raise ValueError(
                    "巡检时段必须是 HH:MM-HH:MM 或 HH:MM:SS-HH:MM:SS"
                )
            start, end = text.split("-", 1)
            if len(start) == 5:
                start += ":00"
            if len(end) == 5:
                end += ":00"
            if start >= end:
                raise ValueError("巡检时段结束时间必须晚于开始时间")
            normalized.append(f"{start}-{end}")
    if not normalized:
        raise ValueError("巡检时段不能为空")
    return ";".join(normalized)


def _fixed_days(values: list[int] | None, *, maximum: int, name: str) -> str:
    if not values:
        raise ValueError(f"固定天执行必须提供{name}")
    days = sorted({_positive_int(value, name) for value in values})
    if any(value > maximum for value in days):
        raise ValueError(f"{name}必须在1到{maximum}之间")
    return ",".join(str(value) for value in days)


def _inspection_frequency(value: str) -> str:
    text = re.sub(r"\s+", "", str(value or "").strip().lower())
    exact = {
        "天": "天", "日": "天", "每天": "天", "daily": "天", "day": "天",
        "周": "周", "每周": "周", "weekly": "周", "week": "周",
        "月": "月", "每月": "月", "monthly": "月", "month": "月",
        "周期内": "周期内", "周期": "周期内", "cycle": "周期内",
        "自定义": "自定义", "custom": "自定义",
    }
    if text in exact:
        return exact[text]
    if "自定义" in text or "每隔" in text or "custom" in text:
        return "自定义"
    if "周期内" in text or "整个周期" in text or "cycle" in text:
        return "周期内"
    if "周" in text or "weekly" in text or "week" in text:
        return "周"
    if "月" in text or "monthly" in text or "month" in text:
        return "月"
    if "每天" in text or "每日" in text or text.startswith("按天") or text.startswith("按日"):
        return "天"
    raise ValueError("巡检时间维度必须是天、周、月、周期内或自定义")


def _execution_mode(value: str) -> str:
    text = re.sub(r"\s+", "", str(value or "").strip().lower())
    if "固定" in text or "fixed" in text:
        return "固定天"
    if "随机" in text or "random" in text:
        return "随机天"
    return ""


def _picture_type_code(value: str) -> str:
    text = re.sub(r"\s+", "", str(value or "").strip().lower())
    if text in {"0", "1", "2"}:
        return text
    if "可见光" in text and "红外" in text:
        return "2"
    if "红外" in text:
        return "0"
    if "可见光" in text:
        return "1"
    raise ValueError("拍摄类别必须是可见光、红外或可见光和红外")


def assemble_plan(
    *,
    plan_set_name: str,
    professional: str,
    work_nature: str,
    work_nature_sub: str,
    pre_start_date: str,
    pre_end_date: str,
    inspection_frequency: str,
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
    line_list: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    frequency = _inspection_frequency(inspection_frequency)

    start, end = _date_range(pre_start_date, pre_end_date)
    if start > end:
        raise ValueError("巡检结束日期不能早于开始日期")
    picture_code = _picture_type_code(picture_type)

    time_period = _time_period(time_periods)
    time_period_count = len(time_period.split(";"))
    daily_frequency = (
        time_period_count
        if time_period_count > 1
        else _positive_int(daily_inspection_frequency, "每天巡检次数")
    )

    result: dict[str, Any] = {
        "planSetName": _required_text(plan_set_name, "计划集名称"),
        "setAreaCode": str(set_area_code or "").strip(),
        "projectId": str(project_id or "").strip(),
        "speciality": professional_code(professional),
        "workNature": _required_text(work_nature, "一级作业性质"),
        "workNatureSub": _required_text(work_nature_sub, "二级作业性质"),
        "inspectionMethod": str(inspection_method or "1").strip(),
        "trackType": str(track_type or "").strip(),
        "isValidate": str(is_validate or "1").strip(),
        "inspectionFrequency": frequency,
        "dailyInspectionFrequency": str(daily_frequency),
        "timePeriod": time_period,
        "pictureType": picture_code,
        "towerLabels": str(tower_labels or "").strip(),
        "preStartDate": start,
        "preEndDate": end,
        "lineList": list(line_list or []),
    }

    mode = _execution_mode(execution_mode) or _execution_mode(inspection_frequency)
    if frequency == "天":
        result["executionMode"] = "固定天"
    elif frequency in {"周", "月"}:
        if mode not in {"固定天", "随机天"}:
            mode = "随机天"
        result["executionMode"] = mode
        if mode == "固定天":
            key = "weeklyFrequency" if frequency == "周" else "monthlyFrequency"
            result[key] = _fixed_days(
                weekly_days if frequency == "周" else monthly_days,
                maximum=7 if frequency == "周" else 31,
                name="周几" if frequency == "周" else "日号",
            )
        else:
            result["randomInspectionTimes"] = str(
                _positive_int(random_inspection_times or 1, "随机执行次数")
            )
    elif frequency == "周期内":
        result["executionMode"] = "周期内"
        result["withinCycleTimes"] = str(
            _positive_int(within_cycle_times or 1, "周期内执行次数")
        )
    else:
        result["executionMode"] = "自定义"
        interval = _positive_int(custom_interval_value, "自定义周期")
        unit = str(custom_interval_unit or "").strip()
        if unit == "天":
            result["customIntervalDays"] = interval
        elif unit == "月":
            result["customIntervalMonths"] = interval
        else:
            raise ValueError("自定义时间维度必须提供单位“天”或“月”")
    return result
