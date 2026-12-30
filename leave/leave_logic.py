import calendar
from datetime import date, datetime, timedelta

DATE_FORMAT = "%Y-%m-%d"
STAFF_ANNUAL_ENTITLEMENT = 21
AGENT_ANNUAL_CAP_DAYS = 18.0
STAFF_ANNUAL_CAP_DAYS = 21.0

FIXED_ENTITLEMENTS = {
    "unpaid": 30,
    "maternity": 30,
    "paternity": 15,
    "bereavement": 3,
    "birthday": 1,
    "compassionate": 3,
}

LEAVE_LABELS = {
    "annual": "Annual Leave",
    "unpaid": "Unpaid Leave",
    "maternity": "Maternity Leave",
    "paternity": "Paternity Leave",
    "bereavement": "Bereavement Leave",
    "birthday": "Birthday Leave",
    "compassionate": "Compassionate Leave",
}

NOTICE_DAYS = 14
NOTICE_EXEMPT = {"bereavement"}


def calculate_accrued_leave(hire_date_str, current_date_str=None):
    """Accrual rate: 1.5 days/month within the current 12-month cycle (18 days/year max)."""
    current_date = datetime.strptime(current_date_str, DATE_FORMAT) if current_date_str else datetime.now()
    hire_date = datetime.strptime(hire_date_str, DATE_FORMAT)
    if hire_date > current_date:
        raise ValueError("Hire date cannot be in the future.")

    total_months = (current_date.year - hire_date.year) * 12 + (current_date.month - hire_date.month)
    if current_date.day < hire_date.day and total_months > 0:
        total_months -= 1

    cycle_months = total_months % 12
    return round(cycle_months * 1.5, 2), cycle_months


def _role_obj_and_slug(profile):
    if not profile:
        return None, None
    role_obj = getattr(profile, "role_obj", None)
    if role_obj and getattr(role_obj, "is_active", True):
        return role_obj, getattr(role_obj, "slug", None) or getattr(profile, "role", None)
    slug = profile.effective_role_slug() if hasattr(profile, "effective_role_slug") else getattr(profile, "role", None)
    return role_obj, slug


def is_agent_profile(profile):
    role_obj, slug = _role_obj_and_slug(profile)
    tier = getattr(role_obj, "dashboard_tier", None)
    if tier == "agent":
        return True
    if tier in {"admin", "superuser"}:
        return False
    return not slug or slug == "agent"


def annual_cap_for_profile(profile) -> float:
    """Hard balance cap: 18d for agents, Role.annual_cap_days (default 21d) for staff/custom roles."""
    if is_agent_profile(profile):
        return float(AGENT_ANNUAL_CAP_DAYS)
    role_obj, _ = _role_obj_and_slug(profile)
    cap = getattr(role_obj, "annual_cap_days", None)
    return float(cap) if cap is not None else float(STAFF_ANNUAL_CAP_DAYS)


def apply_annual_balance_cap(profile, gross_annual_days: float) -> float:
    cap = annual_cap_for_profile(profile)
    return round(min(max(float(gross_annual_days), 0.0), cap), 2)


def annual_entitlement_for_profile(profile, current_date_str=None):
    if not profile or not getattr(profile, "hire_date", None):
        return 0.0
    accrued, _ = calculate_accrued_leave(
        profile.hire_date.strftime(DATE_FORMAT),
        current_date_str=current_date_str,
    )
    return apply_annual_balance_cap(profile, accrued)


def _add_months(d, months):
    index = d.year * 12 + (d.month - 1) + months
    year, month = divmod(index, 12)
    month += 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def current_cycle_start(hire_date, today=None):
    today = today or date.today()
    total_months = (today.year - hire_date.year) * 12 + (today.month - hire_date.month)
    if today.day < hire_date.day and total_months > 0:
        total_months -= 1
    return _add_months(hire_date, (total_months // 12) * 12)


def count_weekdays(start, end):
    days = 0
    current = start
    while current <= end:
        if current.weekday() < 5:
            days += 1
        current += timedelta(days=1)
    return days


def count_calendar_days(start, end):
    return 0 if end < start else (end - start).days + 1


def balances_for(profile, requests_qs):
    counted = requests_qs.filter(status__in=["pending", "ops_approved", "approved"])
    hire_date = getattr(profile, "hire_date", None)
    if not hire_date:
        accrued = 0.0
        annual_used = 0
        available_annual = 0.0
    else:
        accrued = annual_entitlement_for_profile(profile)
        cycle_start = current_cycle_start(hire_date)
        annual_qs = counted.filter(leave_type="annual")
        annual_used = sum(r.days for r in annual_qs.filter(start_date__gte=cycle_start))

        prior_used = sum(r.days for r in annual_qs.filter(start_date__lt=cycle_start))
        prior_cycles = max(0, (cycle_start.year - hire_date.year))
        cap = annual_cap_for_profile(profile)
        prior_gross = min(prior_cycles * AGENT_ANNUAL_CAP_DAYS, cap)
        carried_over = max(round(prior_gross - prior_used, 2), 0.0)

        available_annual = apply_annual_balance_cap(
            profile,
            round(accrued + carried_over - annual_used, 2),
        )

    result = {
        "annual": {
            "label": LEAVE_LABELS["annual"],
            "available": available_annual,
            "used": annual_used,
        }
    }
    for key, entitlement in FIXED_ENTITLEMENTS.items():
        used = sum(r.days for r in counted.filter(leave_type=key))
        result[key] = {
            "label": LEAVE_LABELS[key],
            "available": max(entitlement - used, 0),
            "used": used,
        }
    return result