from backend.models import db, AttendanceForm, AttendanceRecord, BaseContract
from backend.services.billing_engine import BillingEngine
from datetime import datetime, date
from copy import deepcopy
import calendar
from decimal import Decimal, ROUND_HALF_UP
from flask import current_app

EXPLICIT_STATUTORY_HOLIDAYS = {
    2025: {
        (1, 1),
        (1, 28),
        (1, 29),
        (1, 30),
        (1, 31),
        (4, 4),
        (5, 1),
        (5, 2),
        (5, 31),
        (10, 1),
        (10, 2),
        (10, 3),
        (10, 6),
    },
    2026: {
        (1, 1),
        (2, 16),
        (2, 17),
        (2, 18),
        (2, 19),
        (4, 5),
        (5, 1),
        (5, 2),
        (6, 19),
        (9, 25),
        (10, 1),
        (10, 2),
        (10, 3),
    },
}
FIXED_STATUTORY_HOLIDAYS = {(1, 1), (5, 1), (5, 2), (5, 3), (10, 1), (10, 2), (10, 3)}
AUTO_OVERTIME_PROJECTION_KEY = "_auto_overtime_projection"


def _parse_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.fromisoformat(str(value)).date()


def _attendance_contract_end_date(contract):
    if not contract:
        return None
    is_monthly = bool(getattr(contract, 'is_monthly_auto_renew', False))
    if is_monthly and contract.status in ('active', 'pending'):
        return None
    if contract.status == 'terminated' and getattr(contract, 'termination_date', None):
        return _parse_date(contract.termination_date)
    return _parse_date(contract.end_date) if getattr(contract, 'end_date', None) else None


def _record_hours(record):
    hours = record.get("hours", 0) or 0
    minutes = record.get("minutes", 0) or 0
    total_hours = Decimal(str(hours)) + Decimal(str(minutes)) / Decimal(60)
    if total_hours == 0 and int(record.get("daysOffset") or 0) > 0:
        return Decimal(int(record.get("daysOffset") or 0) + 1) * Decimal(24)
    return total_hours


def _time_to_minutes(time_value):
    if not time_value:
        return None
    try:
        hour, minute = map(int, str(time_value).split(":"))
    except (TypeError, ValueError):
        return None
    total = hour * 60 + minute
    if total < 0 or total > 24 * 60:
        return None
    return total


def is_valid_attendance_time(time_value, allow_empty=True):
    """Return whether an attendance time uses the supported half-hour precision."""
    if time_value is None or str(time_value).strip() == "":
        return allow_empty

    parts = str(time_value).strip().split(":")
    if len(parts) != 2 or not all(part.isdigit() for part in parts):
        return False
    hour, minute = (int(part) for part in parts)
    if hour < 0 or hour > 24 or minute not in (0, 30):
        return False
    return not (hour == 24 and minute != 0)


def validate_attendance_time_precision(form_data):
    """Return user-facing errors for record times outside the half-hour grid."""
    errors = []
    for key, records in (form_data or {}).items():
        if not key.endswith("_records") or not isinstance(records, list):
            continue
        for index, record in enumerate(records):
            if not isinstance(record, dict):
                continue
            date_label = record.get("date") or f"第{index + 1}条"
            for field, label in (("startTime", "开始时间"), ("endTime", "结束时间")):
                value = record.get(field)
                if value and not is_valid_attendance_time(value):
                    errors.append(f"{date_label}的{label}必须使用半小时刻度（00或30分钟）")
    return errors


def _onboarding_time_from_data(data):
    for record in data.get("onboarding_records") or []:
        onboarding_time = record.get("startTime")
        if onboarding_time:
            return onboarding_time
    return None


def _contract_start_day_to_exclude(contract, cycle_start, cycle_end):
    if not contract:
        return None
    if _is_continuous_service_start(contract):
        return None

    raw_start = getattr(contract, "actual_onboarding_date", None) or getattr(contract, "start_date", None)
    if not raw_start:
        return None

    contract_start = _parse_date(raw_start)
    if cycle_start <= contract_start <= cycle_end:
        return contract_start
    return None


def _onboarding_days_to_exclude(data, cycle_start, cycle_end, contract=None):
    """首月不把合同开始/上户当天计入基础出勤天数。"""
    dates = set()
    contract_start = _contract_start_day_to_exclude(contract, cycle_start, cycle_end)
    if contract_start:
        dates.add(contract_start)

    for record in data.get("onboarding_records") or []:
        raw_date = record.get("date")
        if not raw_date:
            continue
        try:
            onboarding_date = _parse_date(raw_date)
        except (TypeError, ValueError):
            continue
        if cycle_start <= onboarding_date <= cycle_end:
            dates.add(onboarding_date)
    return Decimal(len(dates))


def _contract_actual_start(contract):
    raw_start = getattr(contract, "actual_onboarding_date", None) or getattr(contract, "start_date", None)
    return _parse_date(raw_start) if raw_start else None


def _is_continuous_service_start(contract):
    if not contract or not getattr(contract, "service_personnel_id", None):
        return False

    contract_start = _contract_actual_start(contract)
    if not contract_start:
        return False

    query = BaseContract.query.filter(
        BaseContract.service_personnel_id == contract.service_personnel_id,
        BaseContract.id != contract.id,
        BaseContract.status.in_(['active', 'pending', 'terminated', 'finished', 'completed']),
    )
    if contract.family_id:
        query = query.filter(BaseContract.family_id == contract.family_id)
    elif contract.customer_name:
        query = query.filter(BaseContract.customer_name == contract.customer_name)
    elif contract.customer_id:
        query = query.filter(BaseContract.customer_id == contract.customer_id)
    else:
        return False

    for previous_contract in query.all():
        previous_end = _attendance_contract_end_date(previous_contract)
        if not previous_end:
            continue
        gap_days = (contract_start - previous_end).days
        if 0 <= gap_days <= 1:
            return True
    return False


def _contract_overlaps_cycle(contract, cycle_start, cycle_end):
    actual_start = _contract_actual_start(contract)
    if not actual_start or actual_start > cycle_end:
        return False

    is_monthly = bool(getattr(contract, 'is_monthly_auto_renew', False) and contract.status in ('active', 'pending'))
    if is_monthly:
        return True

    actual_end = _attendance_contract_end_date(contract)
    return bool(actual_end and actual_end >= cycle_start)


def _same_attendance_family(left, right):
    if not left or not right:
        return False
    if left.family_id:
        return right.family_id == left.family_id
    if left.customer_name:
        return right.customer_name == left.customer_name
    if left.customer_id:
        return right.customer_id == left.customer_id
    return right.id == left.id


def _related_contracts_for_cycle(form, cycle_start, cycle_end):
    contract = getattr(form, "contract", None)
    if not contract:
        return []

    contracts = BaseContract.query.filter(
        BaseContract.service_personnel_id == form.employee_id,
        BaseContract.status.in_(['active', 'pending', 'terminated', 'finished', 'completed']),
        BaseContract.start_date <= cycle_end,
    ).all()
    related = [
        item
        for item in contracts
        if _same_attendance_family(contract, item) and _contract_overlaps_cycle(item, cycle_start, cycle_end)
    ]
    if not any(item.id == contract.id for item in related):
        related.append(contract)
    return related


def _effective_service_window_for_cycle(form, cycle_start, cycle_end):
    related_contracts = _related_contracts_for_cycle(form, cycle_start, cycle_end)
    if not related_contracts:
        return cycle_start, cycle_end

    starts = [_contract_actual_start(contract) for contract in related_contracts]
    starts = [item for item in starts if item]
    ends = [_attendance_contract_end_date(contract) for contract in related_contracts]

    effective_start = max(cycle_start, min(starts)) if starts else cycle_start
    effective_end = cycle_end if any(end is None for end in ends) else min(cycle_end, max(end for end in ends if end))
    return effective_start, effective_end


def _valid_days_for_cycle(form, cycle_start, cycle_end):
    effective_start, effective_end = _effective_service_window_for_cycle(form, cycle_start, cycle_end)
    if effective_end < effective_start:
        return []
    return [
        date.fromordinal(day_ordinal)
        for day_ordinal in range(effective_start.toordinal(), effective_end.toordinal() + 1)
    ]


def _contract_valid_days_for_cycle(form, cycle_start, cycle_end):
    return Decimal(len(_valid_days_for_cycle(form, cycle_start, cycle_end)))


def _offboarding_adjustment_days(data, onboarding_time):
    offboarding_time = None
    for record in data.get("offboarding_records") or []:
        if record.get("endTime"):
            offboarding_time = record.get("endTime")
            break

    onboarding_minutes = _time_to_minutes(onboarding_time)
    offboarding_minutes = _time_to_minutes(offboarding_time)
    if onboarding_minutes is None or offboarding_minutes is None:
        return Decimal(0)

    combined_minutes = Decimal(24 * 60 - onboarding_minutes + offboarding_minutes)
    return combined_minutes / Decimal(24 * 60) - Decimal("1")


def _is_full_day_overtime(record):
    return (
        record.get("type") == "overtime"
        and (record.get("daysOffset") or 0) == 0
        and record.get("startTime") == "00:00"
        and record.get("endTime") == "24:00"
        and _record_hours(record) >= Decimal("23.99")
    )


def _is_statutory_holiday(target_date):
    if not target_date:
        return False
    holidays = EXPLICIT_STATUTORY_HOLIDAYS.get(target_date.year, FIXED_STATUTORY_HOLIDAYS)
    return (target_date.month, target_date.day) in holidays


def _record_date_range(record):
    record_date = record.get("date")
    if not record_date:
        return None, None
    try:
        start = _parse_date(record_date)
    except (TypeError, ValueError):
        return None, None
    days_offset = int(record.get("daysOffset") or 0)
    return start, date.fromordinal(start.toordinal() + days_offset)


def project_auto_overtime_for_editing(form_data):
    """Expose system overtime as editable daily records without mutating stored data."""
    data = deepcopy(form_data or {})
    projected_overtime = []

    for record in data.get("overtime_records") or []:
        if not record.get("is_auto"):
            projected_overtime.append(record)
            continue

        start, end = _record_date_range(record)
        if not start or not end:
            continue

        span_days = (end - start).days + 1
        total_minutes = int(
            (_record_hours(record) * Decimal(60)).to_integral_value(rounding=ROUND_HALF_UP)
        )
        for index in range(span_days):
            remaining_capacity = (span_days - index - 1) * 24 * 60
            day_minutes = max(0, min(24 * 60, total_minutes - remaining_capacity))
            if day_minutes <= 0:
                continue
            missing_minutes = 24 * 60 - day_minutes
            projected_overtime.append({
                "date": date.fromordinal(start.toordinal() + index).isoformat(),
                "type": "overtime",
                "startTime": f"{missing_minutes // 60:02d}:{missing_minutes % 60:02d}",
                "endTime": "24:00",
                "hours": day_minutes // 60,
                "minutes": day_minutes % 60,
                "daysOffset": 0,
                AUTO_OVERTIME_PROJECTION_KEY: True,
            })

    projected_overtime.sort(key=lambda item: item.get("date", ""))
    data["overtime_records"] = projected_overtime
    return data


def strip_client_derived_auto_overtime(form_data):
    """Discard response projections and client-calculated auto overtime before recalculation."""
    data = deepcopy(form_data or {})
    data["overtime_records"] = [
        record
        for record in data.get("overtime_records") or []
        if not record.get("is_auto") and not record.get(AUTO_OVERTIME_PROJECTION_KEY)
    ]
    return data


def _auto_overtime_capacity_minutes(data, target_date):
    unavailable_hours = Decimal(0)
    for key in ("rest_records", "leave_records"):
        for record in data.get(key) or []:
            unavailable_hours += _record_hours_in_cycle(record, target_date, target_date)
    unavailable_minutes = int(
        (unavailable_hours * Decimal(60)).to_integral_value(rounding=ROUND_HALF_UP)
    )
    return max(0, 24 * 60 - min(24 * 60, unavailable_minutes))


def _build_auto_overtime_records(auto_dates, auto_minutes, data=None):
    parsed_dates = [_parse_date(value) for value in sorted(set(auto_dates))]
    if not parsed_dates or auto_minutes <= 0:
        return []

    capacities = [
        _auto_overtime_capacity_minutes(data or {}, target_date)
        for target_date in parsed_dates
    ]
    total_capacity = sum(capacities)
    remaining_minutes = min(auto_minutes, total_capacity)
    minutes_to_remove = max(0, total_capacity - remaining_minutes)
    allocations = []
    for target_date, capacity in zip(parsed_dates, capacities):
        removed = min(capacity, minutes_to_remove)
        allocations.append((target_date, capacity - removed))
        minutes_to_remove -= removed

    groups = []
    current_group = []
    for target_date, allocated_minutes in allocations:
        if allocated_minutes <= 0:
            if current_group:
                groups.append(current_group)
                current_group = []
            continue
        if (
            current_group
            and target_date.toordinal() == current_group[-1][0].toordinal() + 1
            and allocated_minutes == 24 * 60
        ):
            current_group.append((target_date, allocated_minutes))
        else:
            if current_group:
                groups.append(current_group)
            current_group = [(target_date, allocated_minutes)]
    if current_group:
        groups.append(current_group)

    records = []
    for group in groups:
        group_minutes = sum(item[1] for item in group)
        missing_on_first_day = 24 * 60 - group[0][1]
        records.append({
            "date": group[0][0].isoformat(),
            "type": "overtime",
            "startTime": f"{missing_on_first_day // 60:02d}:{missing_on_first_day % 60:02d}",
            "endTime": "24:00",
            "hours": group_minutes // 60,
            "minutes": group_minutes % 60,
            "daysOffset": len(group) - 1,
            "is_auto": True,
        })
    return records


def _record_covers_day(record, target_date):
    start, end = _record_date_range(record)
    return bool(start and end and start <= target_date <= end)


def _record_hours_in_cycle(record, cycle_start, cycle_end):
    start, end = _record_date_range(record)
    if not start or not end or start > cycle_end or end < cycle_start:
        return Decimal(0)

    actual_start = max(start, cycle_start)
    actual_end = min(end, cycle_end)
    total_hours = _record_hours(record)
    # 有效时间与填报时长一致时，按每天实际交集分配。历史缺失/不一致
    # 的时间字段仍以填报时长为准，并保留整段时长不增不减。
    try:
        sh, sm = map(int, record.get("startTime", "").split(":"))
        eh, em = map(int, record.get("endTime", "").split(":"))
        if not (0 <= sh < 24 and 0 <= sm < 60 and 0 <= eh <= 24 and 0 <= em < 60 and (eh < 24 or em == 0)):
            raise ValueError("invalid time")
        start_minutes = sh * 60 + sm
        end_minutes = (end - start).days * 1440 + eh * 60 + em
        if abs(Decimal(end_minutes - start_minutes) / 60 - total_hours) <= Decimal("0.001"):
            lower = (actual_start - start).days * 1440
            upper = ((actual_end - start).days + 1) * 1440
            return Decimal(max(0, min(end_minutes, upper) - max(start_minutes, lower))) / 60
    except (ValueError, TypeError, AttributeError):
        pass
    days_in_cycle = Decimal((actual_end - actual_start).days + 1)
    total_span = Decimal(max(1, (end - start).days + 1))
    return total_hours * days_in_cycle / total_span


def _record_is_holiday_like(record, data, target_date):
    if _is_statutory_holiday(target_date):
        return True
    if record.get("is_auto"):
        return False
    for key in ("rest_records", "leave_records"):
        for other_record in data.get(key) or []:
            if other_record is record:
                continue
            if _record_covers_day(other_record, target_date):
                return True
    return False


def _occupied_record_dates(data, legacy_auto_date_set, ignored_record_keys=None):
    ignored_record_keys = set(ignored_record_keys or ())
    occupied_dates = set()
    for key, records in data.items():
        if key in ignored_record_keys or not key.endswith("_records") or not isinstance(records, list):
            continue
        for record in records:
            if key == "overtime_records" and (record.get("is_auto") or record.get("date") in legacy_auto_date_set):
                continue
            start, end = _record_date_range(record)
            if not start or not end:
                continue
            for day_ordinal in range(start.toordinal(), end.toordinal() + 1):
                occupied_dates.add(date.fromordinal(day_ordinal))
    return occupied_dates


def _calculate_records_days(records):
    total_days = Decimal(0)
    for record in records or []:
        total_days += _record_hours(record) / Decimal(24)
    return total_days


def _calculate_records_days_in_cycle(records, cycle_start, cycle_end):
    if not cycle_start or not cycle_end or cycle_end < cycle_start:
        return Decimal(0)

    total_days = Decimal(0)
    for record in records or []:
        total_days += _record_hours_in_cycle(record, cycle_start, cycle_end) / Decimal(24)
    return total_days


def _split_overtime_days_by_holiday(data, cycle_start, cycle_end):
    normal_days = Decimal(0)
    holiday_days = Decimal(0)

    for record in data.get('overtime_records') or []:
        record_start, record_end = _record_date_range(record)
        if not record_start or not record_end or record_start > cycle_end or record_end < cycle_start:
            continue

        actual_start = max(record_start, cycle_start)
        actual_end = min(record_end, cycle_end)
        days_in_span = Decimal((actual_end - actual_start).days + 1)
        if days_in_span <= 0:
            continue

        current = actual_start
        while current <= actual_end:
            daily_overtime_days = _record_hours_in_cycle(record, current, current) / Decimal(24)
            if _record_is_holiday_like(record, data, current):
                holiday_days += daily_overtime_days
            else:
                normal_days += daily_overtime_days
            current = date.fromordinal(current.toordinal() + 1)

    return normal_days, holiday_days


def normalize_auto_overtime_form_data(form, allow_create_missing_auto=False):
    """
    规范化自动补齐加班数据，避免历史表把月末补齐块按整天入库导致工资多算。
    返回 (normalized_data, changed)。

    月嫂合同为 26 天结算周期，不进行「超过 26 天自动补齐加班」。
    """
    data = deepcopy(form.form_data or {})
    overtime_records = data.get("overtime_records") or []
    if not allow_create_missing_auto and not overtime_records:
        return data, False

    # 月嫂：清除历史遗留的 is_auto 加班块，且不创建新的自动补齐
    contract = getattr(form, "contract", None)
    contract_type = getattr(contract, "type", None) if contract else None
    if contract_type in ("maternity_nurse", "月嫂合同", "月嫂正式合同"):
        cleaned = [r for r in overtime_records if not r.get("is_auto")]
        if cleaned != overtime_records:
            data["overtime_records"] = cleaned
            return data, True
        return data, False

    cycle_start = _parse_date(form.cycle_start_date)
    cycle_end = _parse_date(form.cycle_end_date)
    month_days = [
        date.fromordinal(day_ordinal)
        for day_ordinal in range(cycle_start.toordinal(), cycle_end.toordinal() + 1)
    ]
    valid_days = _valid_days_for_cycle(form, cycle_start, cycle_end)

    overtime_by_date = {}
    for record in overtime_records:
        record_date = record.get("date")
        if record_date and _is_full_day_overtime(record):
            overtime_by_date[record_date] = record

    legacy_auto_dates = []
    for day in reversed(month_days):
        day_str = day.isoformat()
        if day_str in overtime_by_date and not _is_statutory_holiday(day):
            legacy_auto_dates.append(day_str)
        else:
            break

    existing_auto_records = [r for r in overtime_records if r.get("is_auto")]
    if not allow_create_missing_auto and not legacy_auto_dates and not existing_auto_records:
        return data, False

    # 已确认表单中的自动加班记录是历史计算结果的权威明细。不要在每次读取/同步
    # 时再次用“超过 26 天”反推整天数，否则 96h + 19h 会被改写成 120h。
    # 员工重新提交时，接口会先剥离这些记录，再走下面的缺失记录生成逻辑。
    if allow_create_missing_auto and existing_auto_records and not legacy_auto_dates:
        auto_dates = set()
        exceeds_capacity = False
        for record in existing_auto_records:
            first, last = _record_date_range(record)
            if not first or not last:
                continue
            for ordinal in range(max(first, cycle_start).toordinal(), min(last, cycle_end).toordinal() + 1):
                day = date.fromordinal(ordinal)
                auto_dates.add(day.isoformat())
        for value in auto_dates:
            day = _parse_date(value)
            allocated_minutes = sum((_record_hours_in_cycle(record, day, day) * Decimal(60)
                                     for record in existing_auto_records), Decimal(0))
            if allocated_minutes > _auto_overtime_capacity_minutes(data, day):
                exceeds_capacity = True
                break
        if not exceeds_capacity:
            return data, False
        # 只纠正落在整日休假上的分配，不重新反推历史自动加班总时长。
        auto_minutes = int(sum((_record_hours_in_cycle(record, cycle_start, cycle_end) * Decimal(60)
                                for record in existing_auto_records), Decimal(0)).to_integral_value(rounding=ROUND_HALF_UP))
        capacity = sum(_auto_overtime_capacity_minutes(data, _parse_date(value)) for value in auto_dates)
        if auto_minutes > capacity:
            # 无法只在原日期内重分配时，留给重新提交考勤核定，避免默默减少工资。
            return data, False
        repaired = _build_auto_overtime_records(auto_dates, auto_minutes, data)
        data["overtime_records"] = [r for r in overtime_records if not r.get("is_auto")] + repaired
        return data, data != (form.form_data or {})

    rest_days = _calculate_records_days(data.get("rest_records", []))
    leave_days = _calculate_records_days(data.get("leave_records", []))
    total_leave_days = rest_days + leave_days

    manual_normal_overtime_days = Decimal(0)
    legacy_auto_date_set = set(legacy_auto_dates)
    for record in overtime_records:
        if record.get("is_auto") or record.get("date") in legacy_auto_date_set:
            continue
        record_start, record_end = _record_date_range(record)
        if not record_start or not record_end:
            continue
        current = max(record_start, cycle_start)
        actual_end = min(record_end, cycle_end)
        while current <= actual_end:
            daily_overtime_days = _record_hours_in_cycle(record, current, current) / Decimal(24)
            if not _record_is_holiday_like(record, data, current):
                manual_normal_overtime_days += daily_overtime_days
            current = date.fromordinal(current.toordinal() + 1)

    valid_days_count = Decimal(len(valid_days))
    onboarding_days = _onboarding_days_to_exclude(data, cycle_start, cycle_end, form.contract)
    onboarding_time = _onboarding_time_from_data(data)
    if not onboarding_time:
        onboarding_info = get_onboarding_time_for_contract(form.employee_id, form.contract_id, form.cycle_start_date)
        if onboarding_info.get("has_onboarding"):
            onboarding_time = onboarding_info.get("onboarding_time")
    offboarding_adjustment = _offboarding_adjustment_days(data, onboarding_time)
    total_work_days_before_cap = valid_days_count - onboarding_days + offboarding_adjustment - total_leave_days
    auto_overtime_days = total_work_days_before_cap - Decimal("26") - manual_normal_overtime_days
    if auto_overtime_days <= 0:
        auto_overtime_days = Decimal(0)

    # 默认只规范化已有自动补齐/历史月末块；确认态和签署同步可显式补上历史漏生成的自动补齐。
    legacy_auto_days = Decimal(len(legacy_auto_dates))
    if not allow_create_missing_auto and legacy_auto_dates and not existing_auto_records and auto_overtime_days > legacy_auto_days:
        return data, False

    auto_minutes = int((auto_overtime_days * Decimal(24) * Decimal(60)).to_integral_value(rounding=ROUND_HALF_UP))
    normalized_overtime = [
        r for r in overtime_records
        if not r.get("is_auto") and r.get("date") not in legacy_auto_date_set
    ]

    if auto_minutes > 0:
        auto_dates = []
        if allow_create_missing_auto:
            original_auto_slot_days = auto_overtime_days + total_leave_days + manual_normal_overtime_days
            days_to_convert = int(original_auto_slot_days.to_integral_value(rounding=ROUND_HALF_UP))
            if Decimal(days_to_convert) < original_auto_slot_days:
                days_to_convert += 1
            occupied_dates = _occupied_record_dates(
                data,
                legacy_auto_date_set,
                ignored_record_keys={"rest_records", "leave_records"},
            )
            auto_dates = [
                item.isoformat()
                for item in valid_days
                if item not in occupied_dates
            ][-days_to_convert:]
        elif legacy_auto_dates:
            auto_dates = sorted(legacy_auto_dates)
        elif existing_auto_records:
            existing_auto_dates = set()
            for existing_auto in existing_auto_records:
                first_date, last_date = _record_date_range(existing_auto)
                if not first_date or not last_date:
                    continue
                existing_auto_dates.update(
                    date.fromordinal(day_ordinal).isoformat()
                    for day_ordinal in range(first_date.toordinal(), last_date.toordinal() + 1)
                )
            auto_dates = sorted(existing_auto_dates)
        normalized_overtime.extend(_build_auto_overtime_records(auto_dates, auto_minutes, data))

    normalized_overtime.sort(key=lambda r: r.get("date", ""))
    data["overtime_records"] = normalized_overtime
    return data, data != (form.form_data or {})

def get_onboarding_time_for_contract(employee_id, contract_id, current_cycle_start=None, *, allowed_contract_ids=None):
    """查找真实填写的上户时刻；缺失时只返回可用于补录的日期和合同。"""
    missing_info = {
        'has_onboarding': False,
        'onboarding_date': None,
        'onboarding_time': None,
        'contract_id': None,
        'form_id': None,
        'customer_signature_token': None,
    }
    if allowed_contract_ids is not None and contract_id not in allowed_contract_ids:
        return missing_info
    try:
        contract = BaseContract.query.get(contract_id)
        contract_ids = [contract_id]
        related_contracts = [contract] if contract else []
        if contract:
            query = BaseContract.query.filter(
                BaseContract.service_personnel_id == employee_id,
                BaseContract.status.in_(['active', 'pending', 'terminated', 'finished', 'completed'])
            )
            if allowed_contract_ids is not None:
                query = query.filter(BaseContract.id.in_(allowed_contract_ids))
                if contract.customer_id is not None:
                    query = query.filter(BaseContract.customer_id == contract.customer_id)
                else:
                    query = query.filter(BaseContract.id == contract_id)
            elif contract.family_id:
                query = query.filter(BaseContract.family_id == contract.family_id)
            elif contract.customer_name:
                query = query.filter(BaseContract.customer_name == contract.customer_name)
            elif contract.customer_id:
                query = query.filter(BaseContract.customer_id == contract.customer_id)
            else:
                query = query.filter(BaseContract.id == contract_id)
            related_contracts = query.all()
            if not any(str(item.id) == str(contract.id) for item in related_contracts):
                related_contracts.append(contract)
            contract_ids = [c.id for c in related_contracts] or [contract_id]

        cycle_start = _parse_date(current_cycle_start) if current_cycle_start else None
        cycle_end = (
            date(cycle_start.year, cycle_start.month, calendar.monthrange(cycle_start.year, cycle_start.month)[1])
            if cycle_start else None
        )
        known_starts = [
            (item, _contract_actual_start(item)) for item in related_contracts
            if _contract_actual_start(item)
            and (not cycle_end or _contract_actual_start(item) <= cycle_end)
        ]
        if known_starts:
            first_contract, first_start = min(known_starts, key=lambda item: item[1])
            missing_info.update(
                onboarding_date=first_start.isoformat(),
                contract_id=str(first_contract.id),
            )

        # 展示与同步共用同一来源，不能借用未来月份的上户记录。
        forms_query = AttendanceForm.query.filter(
            AttendanceForm.employee_id == employee_id,
            AttendanceForm.contract_id.in_(contract_ids)
        )
        if cycle_start:
            forms_query = forms_query.filter(AttendanceForm.cycle_start_date <= cycle_start)
        forms = forms_query.order_by(AttendanceForm.cycle_start_date.asc()).all()

        for form in forms:
            onboarding_records = (form.form_data or {}).get('onboarding_records') or []
            # 自动生成的空占位记录不能遮住后面已填写的记录。
            for record in sorted(onboarding_records, key=lambda item: item.get('date') or ''):
                onboarding_date = record.get('date')
                onboarding_time = record.get('startTime')
                if onboarding_date and is_valid_attendance_time(onboarding_time, allow_empty=False):
                    try:
                        record_date = _parse_date(onboarding_date)
                    except (TypeError, ValueError):
                        continue
                    if cycle_end and record_date > cycle_end:
                        continue
                    return {
                        'has_onboarding': True,
                        'onboarding_date': record_date.isoformat(),
                        'onboarding_time': str(onboarding_time).strip(),
                        'contract_id': str(form.contract_id),
                        'form_id': str(form.id),
                        'customer_signature_token': form.customer_signature_token
                    }
        return missing_info
    except Exception as e:
        current_app.logger.error(f"获取上户时间信息失败: {e}", exc_info=True)
        return missing_info


def validate_offboarding_onboarding_reference(form):
    """育儿嫂下户结算必须有真实上户时刻；草稿仍可先保存。"""
    contract = getattr(form, 'contract', None)
    if getattr(contract, 'type', None) in ('maternity_nurse', '月嫂合同', '月嫂正式合同'):
        return []
    data = form.form_data or {}
    if not any(record.get('endTime') for record in data.get('offboarding_records') or []):
        return []
    info = get_onboarding_time_for_contract(form.employee_id, form.contract_id, form.cycle_start_date)
    if info.get('has_onboarding'):
        return []
    date_label = f"（{info['onboarding_date']}）" if info.get('onboarding_date') else ''
    return [f"历史上户时间{date_label}未填写，请先补填上户时间后再确认下户考勤"]


def calculate_offboarding_work_days(onboarding_time, offboarding_date, offboarding_time):
    """
    计算下户月需要额外加上的出勤天数（上户日补回 + 下户日出勤）
    
    计算逻辑：
    - 上户当月：上户日被扣除整天，但实际有出勤（上户时间~24:00）
    - 下户当月：下户日有出勤（00:00~下户时间）
    - 这两部分需要合并计算，加到下户月的出勤中
    
    例如：上户时间 09:00，下户时间 10:00
    - 上户日实际出勤 = 24 - 9 = 15小时
    - 下户日实际出勤 = 10小时
    - 合计 = 15 + 10 = 25小时 = 25/24 ≈ 1.042天
    
    返回: Decimal 类型的额外天数（保留3位小数）
    """
    onboarding_minutes = _time_to_minutes(onboarding_time)
    offboarding_minutes = _time_to_minutes(offboarding_time)
    if onboarding_minutes is None or offboarding_minutes is None:
        raise ValueError('上户或下户时间未填写，无法计算下户合并出勤')
    combined_minutes = Decimal(24 * 60 - onboarding_minutes + offboarding_minutes)
    return (combined_minutes / Decimal(24 * 60)).quantize(Decimal('0.001'), rounding=ROUND_HALF_UP)

def sync_attendance_to_record(attendance_form_id):
    """
    将考勤表数据同步到 AttendanceRecord
    并触发工资单重算
    """
    current_app.logger.info(f"[ATTENDANCE_SYNC] 开始同步考勤表 ID: {attendance_form_id}")
    
    form = AttendanceForm.query.get(attendance_form_id)
    if not form:
        current_app.logger.error(f"[ATTENDANCE_SYNC] AttendanceForm {attendance_form_id} not found")
        raise ValueError(f"AttendanceForm {attendance_form_id} not found")

    reference_errors = validate_offboarding_onboarding_reference(form)
    if reference_errors:
        raise ValueError('；'.join(reference_errors))
        
    data, normalized = normalize_auto_overtime_form_data(form, allow_create_missing_auto=True)
    if normalized:
        form.form_data = data
        current_app.logger.info(f"[ATTENDANCE_SYNC] 已规范化自动补齐加班数据: form_id={form.id}")
    current_app.logger.debug(f"[ATTENDANCE_SYNC] 表单数据: {data}")
    
    cycle_start = _parse_date(form.cycle_start_date)
    cycle_end = _parse_date(form.cycle_end_date)

    # 【新增】上户/下户特殊处理
    onboarding_records = data.get('onboarding_records', [])
    offboarding_records = data.get('offboarding_records', [])
    
    onboarding_days = Decimal(0)
    
    # 下户月需要把首月上户日剩余小时与下户日已工作小时合并计算。
    offboarding_days = Decimal(0)
    offboarding_day_work = Decimal(0)  # 上户日剩余小时 + 下户日已工作小时折算出的天数
    onboarding_time_info = None
    offboarding_time_info = None
    
    # 【统一逻辑】始终使用 get_onboarding_time_for_contract 查找合同的第一条上户记录
    # 不管是上户月还是下户月，都显示合同的上户时间信息
    onboarding_info = get_onboarding_time_for_contract(form.employee_id, form.contract_id, form.cycle_start_date)
    
    if onboarding_info['has_onboarding']:
        onboarding_time_info = {
            'date': onboarding_info['onboarding_date'],
            'time': onboarding_info['onboarding_time']
        }
        current_app.logger.info(f"[ATTENDANCE_SYNC] 设置上户时间信息: {onboarding_time_info}")
    
    if offboarding_records:
        # 获取下户记录信息
        offboarding_record = offboarding_records[0]
        offboarding_date = offboarding_record.get('date')
        offboarding_time = offboarding_record.get('endTime')  # 下户时间存储在 endTime 中
        
        if offboarding_date and offboarding_time:
            offboarding_time_info = {
                'date': offboarding_date,
                'time': offboarding_time
            }
        
        if onboarding_info['has_onboarding'] and offboarding_time:
            # 计算上户日剩余小时 + 下户日已工作小时折算出的天数
            offboarding_day_work = calculate_offboarding_work_days(
                onboarding_info['onboarding_time'],
                offboarding_date,
                offboarding_time
            )
            
            current_app.logger.info(f"[ATTENDANCE_SYNC] 下户月计算 - 上户时间:{onboarding_info['onboarding_time']}, 下户时间:{offboarding_time}, 合并出勤:{offboarding_day_work}天")
        else:
            if getattr(form.contract, 'type', None) in ('maternity_nurse', '月嫂合同', '月嫂正式合同'):
                offboarding_day_work = Decimal('1')
            else:
                raise ValueError('上户或下户时间未填写，无法计算下户合并出勤')
    
    # 展示接口和工资单都按同一客户/家庭的合并服务窗口工作。同步层也必须使用
    # 同一窗口，否则同月续签时员工/客户看到的记录和 AttendanceRecord 会再次分叉。
    contract = form.contract
    if contract:
        effective_start, effective_end = _effective_service_window_for_cycle(
            form,
            cycle_start,
            cycle_end,
        )
        base_work_days = (effective_end - effective_start).days + 1
        current_app.logger.info(
            f"[ATTENDANCE_SYNC] 合并服务窗口: {effective_start} 到 {effective_end}, "
            f"基础劳务天数: {base_work_days}"
        )
    else:
        # 如果没有合同信息，回退到使用考勤周期
        effective_start = cycle_start
        effective_end = cycle_end
        base_work_days = (cycle_end - cycle_start).days + 1
        current_app.logger.warning(f"[ATTENDANCE_SYNC] 未找到合同信息，使用考勤周期天数: {base_work_days}")

    # 2. 计算各项天数。已签署考勤在合同终止后重算时，历史表单仍可能保留整月数据；
    # 汇总和账单只统计合同/账单实际有效周期内的数据，避免合同外休息把出勤扣成负数。
    rest_days = _calculate_records_days_in_cycle(data.get('rest_records', []), effective_start, effective_end)
    leave_days = _calculate_records_days_in_cycle(data.get('leave_records', []), effective_start, effective_end)
    normal_overtime_days, statutory_holiday_days = _split_overtime_days_by_holiday(data, effective_start, effective_end)
    overtime_days = normal_overtime_days + statutory_holiday_days
    out_of_beijing_days = _calculate_records_days_in_cycle(data.get('out_of_beijing_records', []), effective_start, effective_end)
    out_of_country_days = _calculate_records_days_in_cycle(data.get('out_of_country_records', []), effective_start, effective_end)
    paid_leave_days = _calculate_records_days_in_cycle(data.get('paid_leave_records', []), effective_start, effective_end)

    # 3. 计算总出勤天数
    # 逻辑: 合同有效天数 - 休息天数 - 请假天数
    # 注意: 带薪休假算做出勤?
    # 需求文档: "total_days_worked: 出勤天数(含带薪休假、出京、出境)"
    # 所以: Total = ValidDays - Rest - Leave

    # 上户月不把上户当天计入基础出勤；该日剩余小时留到下户月合并计算。
    # 合并试工/正式考勤时，试工上户日可能早于当前正式合同账单周期，
    # 只在当前合同实际计薪窗口内扣减，避免正式账单基础劳务天数被多扣一天。
    onboarding_days = _onboarding_days_to_exclude(data, effective_start, effective_end, form.contract)

    current_app.logger.info(f"[ATTENDANCE_SYNC] 计算结果 - 休息:{rest_days}, 请假:{leave_days}, 带薪休假:{paid_leave_days}, 加班:{overtime_days}, 出京:{out_of_beijing_days}, 出境:{out_of_country_days}, 上户扣除:{onboarding_days}, 合并出勤:{offboarding_day_work}")
    
    # 出勤天数 = 基础劳务天数 - 休息天数 - 请假天数 - 上户日 + 末月小时合并调整
    if offboarding_records:
        # offboarding_day_work = (上户日 24:00-上户时间) + (下户日 00:00-下户时间)
        # 基础天数已包含下户日 1 天，因此先减 1 天再加回合并小时。
        total_days_worked = Decimal(base_work_days) - rest_days - leave_days - onboarding_days - Decimal('1') + offboarding_day_work
        current_app.logger.info(f"[ATTENDANCE_SYNC] 下户月调整 - 基础:{base_work_days}, 上户日+下户日出勤:{offboarding_day_work}, 调整后出勤:{total_days_worked}")
    else:
        total_days_worked = Decimal(base_work_days) - rest_days - leave_days - onboarding_days
    
    is_maternity = bool(
        contract
        and getattr(contract, "type", None) in ("maternity_nurse", "月嫂合同", "月嫂正式合同")
    )

    # 育儿嫂：单月最高不超过26天（超出部分前端自动转加班）。月嫂按真实 26 天周期计，不强制截断为自然月逻辑。
    if not is_maternity and total_days_worked > Decimal('26'):
        total_days_worked = Decimal('26')
    if total_days_worked < Decimal('0'):
        current_app.logger.warning(
            f"[ATTENDANCE_SYNC] 出勤天数小于0，已按0处理: form_id={form.id}, "
            f"base={base_work_days}, rest={rest_days}, leave={leave_days}, onboarding={onboarding_days}"
        )
        total_days_worked = Decimal('0')

    
    # 保留3位小数
    total_days_worked = total_days_worked.quantize(Decimal('0.001'), rounding=ROUND_HALF_UP)
    
    current_app.logger.info(f"[ATTENDANCE_SYNC] 基础劳务天数:{base_work_days}, 休息:{rest_days}, 请假:{leave_days}, 上户:{onboarding_days}, 总出勤天数:{total_days_worked}")
    
    # 4. 创建或更新 AttendanceRecord
    attendance = AttendanceRecord.query.filter_by(
        contract_id=form.contract_id,
        cycle_start_date=form.cycle_start_date
    ).first()
    
    if not attendance:
        current_app.logger.info(f"[ATTENDANCE_SYNC] 创建新的 AttendanceRecord")
        attendance = AttendanceRecord(
            employee_id=form.employee_id,
            contract_id=form.contract_id,
            cycle_start_date=form.cycle_start_date,
            cycle_end_date=form.cycle_end_date
        )
        db.session.add(attendance)
    else:
        current_app.logger.info(f"[ATTENDANCE_SYNC] 更新现有 AttendanceRecord ID: {attendance.id}")
    
    # 更新字段
    attendance.total_days_worked = total_days_worked
    attendance.overtime_days = overtime_days
    attendance.statutory_holiday_days = 0
    attendance.out_of_beijing_days = out_of_beijing_days
    attendance.out_of_country_days = out_of_country_days
    attendance.attendance_form_id = form.id
    
    # 构造 attendance_details 用于显示
    details = {
        "rest_days": float(rest_days),
        "leave_days": float(leave_days),
        "paid_leave_days": float(paid_leave_days),
        "leave_total_days": float(rest_days + leave_days + paid_leave_days),
        "overtime_days": float(overtime_days),
        "normal_overtime_days": float(normal_overtime_days),
        "statutory_holiday_days": float(statutory_holiday_days),
        "out_of_beijing_days": float(out_of_beijing_days),
        "out_of_country_days": float(out_of_country_days),
        "onboarding_days": float(onboarding_days),
        "offboarding_day_work": float(offboarding_day_work),  # 下户日实际出勤天数
        "is_maternity_cycle": is_maternity,
        "raw_data": data
    }
    
    # 【新增】如果有上户/下户时间信息，添加到details中用于显示
    if onboarding_time_info:
        details["onboarding_time_info"] = onboarding_time_info
    if offboarding_time_info:
        details["offboarding_time_info"] = offboarding_time_info
    
    attendance.attendance_details = details
    
    db.session.commit()
    current_app.logger.info(f"[ATTENDANCE_SYNC] AttendanceRecord 已保存")
    
    # 5. 更新 AttendanceForm 状态
    form.synced_to_attendance = True
    form.attendance_record_id = attendance.id
    form.status = 'synced'
    db.session.commit()
    current_app.logger.info(f"[ATTENDANCE_SYNC] AttendanceForm 状态已更新为 synced")
    
    # 6. 触发工资单重算
    # 育儿嫂：按自然月（cycle_start 所在月）
    # 月嫂：账单结算月按周期结束日所在月，并传入 cycle_start 精确定位账单
    settlement_date = cycle_end if is_maternity else cycle_start
    year = settlement_date.year
    month = settlement_date.month
    
    current_app.logger.info(
        f"[ATTENDANCE_SYNC] 准备触发账单重算: contract_id={form.contract_id}, "
        f"year={year}, month={month}, is_maternity={is_maternity}, 出勤天数={total_days_worked}天"
    )
    
    try:
        engine = BillingEngine()
        # 【关键修复】传入出勤天数（合同有效天数 - 休息 - 请假 - 上户 + 下户调整）
        # billing_engine 中的 actual_work_days_override 用于设置 base_work_days（基本劳务天数）
        # 基本劳务天数 = 出勤天数（不含加班），加班天数通过 AttendanceRecord.overtime_days 单独计算
        end_date_override = None
        if contract and contract.status == 'terminated' and getattr(contract, 'termination_date', None):
            termination_date = _parse_date(contract.termination_date)
            if cycle_start <= termination_date <= cycle_end:
                end_date_override = termination_date

        calc_kwargs = {
            "year": year,
            "month": month,
            "contract_id": form.contract_id,
            "force_recalculate": True,
            "actual_work_days_override": float(total_days_worked),
            "end_date_override": end_date_override,
        }
        if is_maternity:
            calc_kwargs["cycle_start_date_override"] = cycle_start

        engine.calculate_for_month(**calc_kwargs)
        # 【关键修复】显式提交事务，确保账单更新保存到数据库
        db.session.commit()
        current_app.logger.info(f"[ATTENDANCE_SYNC] 账单重算完成并已提交，使用出勤天数: {total_days_worked}天")

        try:
            from backend.services.renewal_sync_service import sync_renewal_after_attendance_confirmation

            sync_renewal_after_attendance_confirmation(form.id)
            db.session.commit()
        except Exception as renewal_sync_error:
            db.session.rollback()
            current_app.logger.error(
                f"[ATTENDANCE_SYNC] 续签考勤/工资转移同步失败: {renewal_sync_error}",
                exc_info=True,
            )
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"[ATTENDANCE_SYNC] 账单重算失败: {str(e)}", exc_info=True)
        # 不抛出异常，因为考勤数据已经保存成功
        # 用户可以手动触发重算
