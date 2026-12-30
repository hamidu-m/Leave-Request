import csv
import io
import logging
import mimetypes
import os
import re
import threading
from datetime import date, datetime, timedelta
from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import update_session_auth_hash, views as auth_views
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.views import PasswordChangeView
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.core.mail import EmailMultiAlternatives, get_connection
from django.core.validators import EmailValidator
from django.db import close_old_connections, transaction
from django.db.models import Q
from django.db.utils import OperationalError, ProgrammingError
from django.http import FileResponse, HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.http import require_POST

from .auth_throttle import (
    clear_failed_password,
    is_password_locked,
    record_failed_password,
)
from .forms import (
    BulkAgentUploadForm,
    FirstTimePasswordSetupForm,
    LeaveRequestForm,
    LowercaseAlphaLoginForm,
    ManualLeaveForm,
    ManualStaffCreateForm,
    RegisterForm,
    SecurityQuestionPasswordChangeForm,
    SelfLeaveRequestForm,
    SingleAgentUploadForm,
    TeamLeaderBookLeaveForm,
    TeamLeaderSelfLeaveForm,
)
from .leave_logic import (
    DATE_FORMAT,
    FIXED_ENTITLEMENTS,
    LEAVE_LABELS,
    annual_entitlement_for_profile,
    balances_for,
    calculate_accrued_leave,
)
from .models import (
    DismissedLeaveHistory,
    HRAuditLog,
    LeaveRequest,
    LeaveRequestAttachment,
    LeaveSupervisor,
    Notification,
    Permission,
    Profile,
    Program,
    Role,
    RolePermission,
    UserSecurityQuestions,
)
from .permissions import (
    invalidate_role_permissions_cache,
    user_can_attach_leave_files,
    user_has_permission,
)

try:
    from .email_templates import render_leave_email as _render_template_email
except ImportError:
    _render_template_email = None

OPS_READ_ONLY_ROLES = {"senior_operations_manager", "senior_ops_manager"}
SUPPORT_STAFF_ROLES = {"real_time_analyst", "quality_analyst", "trainer"}
SELF_BOOK_ROLES = {"team_leader", *SUPPORT_STAFF_ROLES}
EXCLUDED_CANCEL_ROLES = {"ops_manager", *OPS_READ_ONLY_ROLES, "scheduler"}
BASE_CANCEL_ROLES = {"agent", "team_leader", *SUPPORT_STAFF_ROLES}
STAFF_EDITABLE_ROLES = [
    "ops_manager",
    *sorted(OPS_READ_ONLY_ROLES),
    "scheduler",
    "team_leader",
    "hr",
    *SUPPORT_STAFF_ROLES,
]
DELETABLE_LEAVE_STATUSES = {"pending", "rejected", "cancelled", "approved"}
HISTORY_CLEARABLE_STATUSES = ["pending", "ops_approved", "approved", "rejected"]
MANUAL_ENTRY_EXCLUDE_Q = (
    Q(ops_note__istartswith="[Manual OM Entry]")
    | Q(ops_note__istartswith="[Manual TL Entry]")
)
PROTECTED_ROLE_SLUGS = {
    "agent",
    "team_leader",
    "ops_manager",
    "scheduler",
    "hr",
    "hr_head",
    "admin",
}

HR_AUDIT_ACTOR_ROLES = {"hr", "hr_head"}
HR_AUDIT_ACTOR_Q = (
    Q(actor__profile__role__in=HR_AUDIT_ACTOR_ROLES)
    | Q(actor__profile__role_obj__slug__in=HR_AUDIT_ACTOR_ROLES)
)

HR_HISTORY_SCOPE = getattr(DismissedLeaveHistory, "SCOPE_HR", "hr")
HR_HISTORY_RANGE_DAYS = {
    "last_month": 30,
    "last_4_months": 120,
    "last_year": 365,
}
OPS_HISTORY_RANGE_DAYS = {
    "last_month": 30,
    "last_4_months": 120,
    "last_year": 365,
}

DUPLICATE_SUBMIT_WINDOW_SECONDS = 5
FORM_DRAFT_SESSION_KEY = "leave_form_drafts"

AUDIT_RANGE_DAYS = {
    "today": 1,
    "week": 7,
    "month": 30,
    "quarter": 90,
}

ROLE_DASHBOARDS = {
    "agent": "agent_dashboard",
    "team_leader": "tl_dashboard",
    "real_time_analyst": "staff_dashboard",
    "quality_analyst": "staff_dashboard",
    "trainer": "staff_dashboard",
    "ops_manager": "ops_dashboard",
    "senior_operations_manager": "ops_dashboard",
    "senior_ops_manager": "ops_dashboard",
    "scheduler": "scheduler_dashboard",
    "hr": "hr_dashboard",
    "hr_head": "hr_dashboard",
}

DASHBOARD_TABS = {
    "dashboard": {"home", "booking", "history"},
    "agent_dashboard": {"home", "booking", "history"},
    "hr_dashboard": {"onboarding", "assign-programs", "agent-list", "history"},
    "ops_dashboard": {
        "pending",
        "agents",
        "supervised",
        "manual",
        "history",
        "leave-history",
        "rejected-leaves",
    },
    "tl_dashboard": {
        "pending",
        "approved",
        "agents",
        "booking",
        "supervised",
        "history",
        "request-leave",
        "my-leave",
        "pending-request",
        "leave-history",
        "agent-list",
    },
    "scheduler_dashboard": {
        "pending",
        "approved",
        "history",
        "pending-final",
        "confirmed-leaves",
        "rejected-leaves",
        "leave-history",
    },
    "staff_dashboard": {"request", "history", "supervised"},
    "admin_dashboard": {"overview", "approvals", "users"},
    "superuser_dashboard": {"roles", "permissions", "audit"},
}

_email_validator = EmailValidator()
_MANUAL_TAG_RE = re.compile(r"^\[Manual\s+(OM|TL)\s+Entry\]\s*:?\s*", re.IGNORECASE)
_TL_BOOKED_TAG_RE = re.compile(r"^\[Booked\s+by\s+TL:\s*([^\]]+)\]\s*:?\s*", re.IGNORECASE)


def _draft_scope_key(draft_key: str, user_id: int | None = None) -> str:
    uid = user_id if user_id is not None else "anon"
    return f"{uid}:{draft_key}"


def _stash_form_draft(request, draft_key: str, post_data=None) -> None:
    src = post_data if post_data is not None else request.POST
    payload = {}
    for key in src.keys():
        if key in {"csrfmiddlewaretoken", "return_tab", "next_tab"}:
            continue
        vals = src.getlist(key)
        if vals:
            payload[key] = vals[-1] if len(vals) == 1 else vals
    drafts = dict(request.session.get(FORM_DRAFT_SESSION_KEY) or {})
    drafts[_draft_scope_key(draft_key, getattr(request.user, "id", None))] = payload
    request.session[FORM_DRAFT_SESSION_KEY] = drafts
    request.session.modified = True


def _pop_form_draft(request, draft_key: str):
    drafts = dict(request.session.get(FORM_DRAFT_SESSION_KEY) or {})
    scoped = _draft_scope_key(draft_key, getattr(request.user, "id", None))
    payload = drafts.pop(scoped, None)
    if payload is not None:
        request.session[FORM_DRAFT_SESSION_KEY] = drafts
        request.session.modified = True
        qd = request.POST.copy()
        qd.clear()
        for k, v in payload.items():
            if isinstance(v, list):
                qd.setlist(k, v)
            else:
                qd[k] = v
        return qd
    return None


def _clear_form_draft(request, draft_key: str) -> None:
    drafts = dict(request.session.get(FORM_DRAFT_SESSION_KEY) or {})
    scoped = _draft_scope_key(draft_key, getattr(request.user, "id", None))
    if scoped in drafts:
        drafts.pop(scoped, None)
        request.session[FORM_DRAFT_SESSION_KEY] = drafts
        request.session.modified = True


def _split_manual_entry_note(raw_note: str) -> tuple[str, str]:
    text = (raw_note or "").strip()
    match = _MANUAL_TAG_RE.match(text)
    if not match:
        return "", text
    actor = match.group(1).upper()
    cleaned_note = text[match.end() :].strip()
    return f"Manual {actor} Entry", cleaned_note


def _split_tl_booked_comment(raw_comment: str) -> tuple[str, str]:
    text = (raw_comment or "").strip()
    match = _TL_BOOKED_TAG_RE.match(text)
    if not match:
        return "", text
    tl_username = match.group(1).strip()
    cleaned_comment = text[match.end() :].strip()
    label = f"Booked by TL ({tl_username})" if tl_username else "Booked by TL"
    return label, cleaned_comment


def _format_user_display_name(user: User | None, fallback_username: str = "") -> str:
    if user:
        profile = getattr(user, "profile", None)
        full_name = (getattr(profile, "full_name", "") or "").strip() if profile else ""
        if full_name:
            return full_name
        django_full = (user.get_full_name() or "").strip()
        if django_full:
            return django_full
        return user.username
    return (fallback_username or "").strip()


def _build_tl_user_map(leave_requests) -> dict[str, User]:
    usernames = set()
    for req in leave_requests:
        match = _TL_BOOKED_TAG_RE.match((req.agent_comment or "").strip())
        if match:
            uname = (match.group(1) or "").strip().lower()
            if uname:
                usernames.add(uname)
    if not usernames:
        return {}
    q = Q()
    for uname in usernames:
        q |= Q(username__iexact=uname)
    return {
        u.username.lower(): u
        for u in User.objects.filter(q).select_related("profile")
    }


def _prepare_history_row(
    leave_req: LeaveRequest,
    *,
    tl_user_map: dict[str, User] | None = None,
) -> LeaveRequest:
    manual_tag, cleaned_ops_note = _split_manual_entry_note(leave_req.ops_note)
    tl_tag, cleaned_agent_comment = _split_tl_booked_comment(leave_req.agent_comment)

    if manual_tag:
        leave_req.booked_by_label = (
            _format_user_display_name(leave_req.ops_reviewer)
            or _format_user_display_name(leave_req.user)
            or manual_tag
        )
    elif tl_tag:
        match = _TL_BOOKED_TAG_RE.match((leave_req.agent_comment or "").strip())
        tl_username = (match.group(1) if match else "").strip().lower()
        tl_user = (tl_user_map or {}).get(tl_username)
        leave_req.booked_by_label = (
            _format_user_display_name(tl_user, fallback_username=tl_username)
            or tl_tag
        )
    else:
        leave_req.booked_by_label = _format_user_display_name(leave_req.user) or "—"

    leave_req.ops_note_editable = cleaned_ops_note

    comments = []
    if cleaned_agent_comment:
        comments.append(cleaned_agent_comment)
    if cleaned_ops_note:
        comments.append(cleaned_ops_note)
    if (leave_req.scheduler_note or "").strip():
        comments.append(leave_req.scheduler_note.strip())
    leave_req.history_comments = comments
    return leave_req


def _is_protected_admin_account(target_user) -> bool:
    return bool(getattr(target_user, "is_superuser", False))


def _is_json_request(request) -> bool:
    accept = request.headers.get("Accept", "")
    requested_with = request.headers.get("X-Requested-With", "")
    return requested_with == "XMLHttpRequest" or "application/json" in accept


def _acquire_submission_lock(
    *,
    actor_id: int,
    action: str,
    target_user_id: int,
    leave_type: str,
    start_date,
    end_date,
    days,
    ttl_seconds: int = DUPLICATE_SUBMIT_WINDOW_SECONDS,
) -> bool:
    norm_type = str(leave_type or "").strip().lower()
    norm_start = str(start_date or "").strip()
    norm_end = str(end_date or "").strip()
    norm_days = str(days or "").strip()
    key = (
        f"leave_submit_lock:{actor_id}:{action}:{target_user_id}:"
        f"{norm_type}:{norm_start}:{norm_end}:{norm_days}"
    )
    try:
        return bool(cache.add(key, "1", timeout=ttl_seconds))
    except Exception:
        return True


def _format_lockout_message(remaining_seconds: int) -> str:
    minutes, seconds = divmod(max(int(remaining_seconds), 1), 60)
    if minutes:
        return f"Too many failed password attempts. Try again in {minutes}m {seconds}s."
    return f"Too many failed password attempts. Try again in {seconds}s."


def _parse_iso_date(raw_val: str):
    cleaned = (raw_val or "").strip()
    if not cleaned:
        return None
    try:
        return datetime.strptime(cleaned, "%Y-%m-%d").date()
    except ValueError:
        return None


def _filter_audit_logs_queryset(request, base_qs=None):
    qs = (
        base_qs
        if base_qs is not None
        else HRAuditLog.objects.filter(HR_AUDIT_ACTOR_Q)
        .select_related("actor", "actor__profile", "actor__profile__role_obj")
        .order_by("-created_at")
    )

    log_range = (request.GET.get("log_range") or "all").strip().lower()
    if log_range not in {"all", *AUDIT_RANGE_DAYS.keys()}:
        log_range = "all"

    start_raw = (request.GET.get("start_date") or "").strip()
    end_raw = (request.GET.get("end_date") or "").strip()

    has_custom_dates = bool(start_raw or end_raw)
    if not has_custom_dates and log_range in AUDIT_RANGE_DAYS:
        qs = qs.filter(created_at__gte=timezone.now() - timedelta(days=AUDIT_RANGE_DAYS[log_range]))

    if start_raw:
        try:
            start_dt = datetime.strptime(start_raw, "%Y-%m-%d").date()
            qs = qs.filter(created_at__date__gte=start_dt)
        except ValueError:
            start_raw = ""

    if end_raw:
        try:
            end_dt = datetime.strptime(end_raw, "%Y-%m-%d").date()
            qs = qs.filter(created_at__date__lte=end_dt)
        except ValueError:
            end_raw = ""

    return qs, log_range, start_raw, end_raw


def _parse_history_range(request, range_days_map) -> str:
    raw = (
        (request.POST.get("range") if request.method == "POST" else None)
        or request.GET.get("range")
        or request.GET.get("history_range")
        or "all"
    ).strip().lower()
    return raw if raw in {"all", *range_days_map.keys()} else "all"


def _filter_leave_history_queryset(request, base_qs, range_days_map):
    range_key = _parse_history_range(request, range_days_map)
    start_raw = (
        (request.POST.get("start_date") if request.method == "POST" else None)
        or request.GET.get("start_date")
        or ""
    ).strip()
    end_raw = (
        (request.POST.get("end_date") if request.method == "POST" else None)
        or request.GET.get("end_date")
        or ""
    ).strip()

    start_date = _parse_iso_date(start_raw)
    end_date = _parse_iso_date(end_raw)

    qs = base_qs
    if start_date or end_date:
        if start_date and end_date:
            qs = qs.filter(start_date__lte=end_date, end_date__gte=start_date)
        elif start_date:
            qs = qs.filter(end_date__gte=start_date)
        else:
            qs = qs.filter(start_date__lte=end_date)
    elif range_key in range_days_map:
        cutoff = timezone.now() - timedelta(days=range_days_map[range_key])
        qs = qs.filter(created_at__gte=cutoff)

    return (
        qs,
        range_key,
        start_date.isoformat() if start_date else "",
        end_date.isoformat() if end_date else "",
    )


def _parse_hr_history_range(request) -> str:
    return _parse_history_range(request, HR_HISTORY_RANGE_DAYS)


def _filter_hr_leave_history_queryset(request, base_qs):
    return _filter_leave_history_queryset(request, base_qs, HR_HISTORY_RANGE_DAYS)


def _filter_ops_leave_history_queryset(request, base_qs):
    return _filter_leave_history_queryset(request, base_qs, OPS_HISTORY_RANGE_DAYS)


def _format_history_status_label(leave_req: LeaveRequest) -> str:
    if leave_req.status == "ops_approved":
        return "Forwarded to Scheduler"
    return leave_req.get_status_display()


def _build_history_csv_filename(prefix: str, range_key: str, start_date: str, end_date: str) -> str:
    if start_date and end_date:
        return f"{prefix}_{start_date}_to_{end_date}.csv"
    if start_date:
        return f"{prefix}_from_{start_date}.csv"
    if end_date:
        return f"{prefix}_to_{end_date}.csv"
    if range_key and range_key != "all":
        return f"{prefix}_{range_key}.csv"
    return f"{prefix}.csv"


def redirect_to_dashboard_tab(request, url_name: str, default_tab: str | None = None):
    allowed = DASHBOARD_TABS.get(url_name, set())
    raw_tab = (
        request.POST.get("return_tab")
        or request.POST.get("next_tab")
        or request.GET.get("tab")
        or ""
    ).strip().lstrip("#")

    if raw_tab in allowed:
        return redirect(f"{reverse(url_name)}#{raw_tab}")
    if default_tab and default_tab in allowed:
        return redirect(f"{reverse(url_name)}#{default_tab}")
    return redirect(url_name)


def _redirect_errors(request, form, target_url_name, default_tab: str | None = None, *, draft_key: str | None = None):
    if draft_key:
        _stash_form_draft(request, draft_key, request.POST)
    for err in form.non_field_errors():
        messages.error(request, err)
    for field, errors in form.errors.items():
        if field != "__all__":
            for err in errors:
                messages.error(request, f"{field.replace('_', ' ').title()}: {err}")
    return redirect_to_dashboard_tab(request, target_url_name, default_tab=default_tab)


def _get_or_create_profile(user):
    profile, _ = Profile.objects.get_or_create(
        user=user, defaults={"hire_date": timezone.localdate()}
    )
    return profile


def _balance_cards(profile, requests_qs):
    raw = balances_for(profile, requests_qs)
    cards = [
        {"key": k, "label": LEAVE_LABELS[k], "available": v["available"], "used": v["used"]}
        for k, v in raw.items()
        if k in LEAVE_LABELS
    ]
    return raw, cards


def _delete_attachment_safely(attachment):
    if not attachment:
        return
    file_field = getattr(attachment, "file", None)
    storage = getattr(file_field, "storage", None) or default_storage
    file_name = getattr(file_field, "name", "") or ""
    attachment.delete()
    if file_name:
        transaction.on_commit(lambda name=file_name, st=storage: st.delete(name))


def _dismissed_leave_ids(user, scope: str) -> set[int]:
    if not user or not getattr(user, "is_authenticated", False):
        return set()
    return set(
        DismissedLeaveHistory.objects.filter(user=user, scope=scope).values_list(
            "leave_request_id", flat=True
        )
    )


def _dismiss_leaves_for_dashboard(user, leave_ids, scope: str) -> int:
    ids = list({int(pk) for pk in leave_ids if pk})
    if not ids:
        return 0
    rows = [
        DismissedLeaveHistory(user=user, leave_request_id=pk, scope=scope)
        for pk in ids
    ]
    DismissedLeaveHistory.objects.bulk_create(rows, ignore_conflicts=True)
    return len(ids)


def _save_leave_attachment(request, leave_req, uploaded_file, *, actor=None):
    if not uploaded_file:
        return None
    uploader = actor or request.user
    if not user_can_attach_leave_files(uploader):
        return None

    original_name = os.path.basename(getattr(uploaded_file, "name", "") or "")
    content_type = (getattr(uploaded_file, "content_type", "") or "").lower().strip()
    size = int(getattr(uploaded_file, "size", 0) or 0)

    existing = LeaveRequestAttachment.objects.filter(leave_request=leave_req).first()
    if existing:
        _delete_attachment_safely(existing)

    return LeaveRequestAttachment.objects.create(
        leave_request=leave_req,
        uploaded_by=uploader,
        file=uploaded_file,
        original_name=original_name,
        content_type=content_type,
        file_size=size,
    )


PRIVILEGED_ATTACHMENT_ROLES = {
    "hr",
    "hr_head",
    "ops_manager",
    *OPS_READ_ONLY_ROLES,
    "scheduler",
    "team_leader",
}


def _can_view_leave_attachment(user, leave_req: LeaveRequest) -> bool:
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True

    role = get_user_role(user)
    if role not in PRIVILEGED_ATTACHMENT_ROLES:
        return False

    if role in {"hr", "hr_head"}:
        return True

    return user_can_manage_agent(user, leave_req.user)


class ThrottledLoginView(auth_views.LoginView):
    template_name = "leave/login.html"
    authentication_form = LowercaseAlphaLoginForm
    redirect_authenticated_user = True

    def _lock_response(self, request, remaining_seconds: int):
        return self.render_to_response(
            self.get_context_data(
                form=self.get_form(),
                error_message=_format_lockout_message(remaining_seconds),
            ),
            status=429,
        )

    def post(self, request, *args, **kwargs):
        username = request.POST.get("username", "")
        locked, remaining = is_password_locked(request, username, scope="login")
        if locked:
            return self._lock_response(request, remaining)

        response = super().post(request, *args, **kwargs)
        if request.user.is_authenticated:
            clear_failed_password(request, username, scope="login")
        else:
            locked_now, remaining_now = record_failed_password(request, username, scope="login")
            if locked_now:
                return self._lock_response(request, remaining_now)
        return response


def get_user_role(user):
    profile = getattr(user, "profile", None)
    if not profile:
        return None
    return profile.effective_role_slug() if hasattr(profile, "effective_role_slug") else profile.role


def _user_can_view_ops_dashboard(user) -> bool:
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    role = (get_user_role(user) or "").strip().lower()
    if role == "ops_manager" or role in OPS_READ_ONLY_ROLES:
        return True
    profile = getattr(user, "profile", None)
    role_obj = getattr(profile, "role_obj", None) if profile else None
    if role_obj and role_obj.is_active and role_obj.dashboard_url_name == "ops_dashboard":
        return True
    return user_has_permission(user, "view_ops_dashboard") or user_has_permission(user, "view_admin_dashboard")


def _is_read_only_ops_user(user) -> bool:
    if not user or not user.is_authenticated or user.is_superuser:
        return False
    role = (get_user_role(user) or "").strip().lower()
    if role != "ops_manager":
        return True
    return get_assigned_programs(user) is None


def _can_cancel_own_leave(user) -> bool:
    if not user.is_authenticated:
        return False
    role = get_user_role(user)
    if role in EXCLUDED_CANCEL_ROLES:
        return False
    if role in BASE_CANCEL_ROLES:
        return True
    return (
        user_has_permission(user, "cancel_own_leave")
        or user_has_permission(user, "book_own_leave")
    )


def _build_leave_caps(user) -> dict[str, bool]:
    role = get_user_role(user)
    is_super = bool(getattr(user, "is_superuser", False))
    can_book = is_super or role in {"agent", *SELF_BOOK_ROLES} or user_has_permission(user, "book_own_leave")
    return {
        "book_own_leave": can_book,
        "cancel_own_leave": _can_cancel_own_leave(user) and role not in EXCLUDED_CANCEL_ROLES,
        "attach_leave_files": user_can_attach_leave_files(user),
        "view_own_balances": is_super or can_book or user_has_permission(user, "view_own_balances"),
        "export_approved_leaves": is_super or user_has_permission(user, "export_approved_leaves"),
        "view_admin_dashboard": is_super or user_has_permission(user, "view_admin_dashboard"),
    }


def _role_dashboard_url_name(user) -> str:
    if getattr(user, "is_superuser", False):
        return "superuser_dashboard"
    profile = getattr(user, "profile", None)
    slug = get_user_role(user)
    if slug in ROLE_DASHBOARDS:
        return ROLE_DASHBOARDS[slug]

    role_obj = getattr(profile, "role_obj", None) if profile else None
    if role_obj and role_obj.is_active:
        if role_obj.dashboard_tier == Role.DashboardTier.SUPERUSER:
            return "superuser_dashboard"
        if role_obj.dashboard_tier == Role.DashboardTier.AGENT:
            return "agent_dashboard"
        if role_obj.dashboard_url_name:
            return role_obj.dashboard_url_name
    return "agent_dashboard"


def _get_role_obj(slug: str):
    return Role.objects.filter(slug__iexact=slug, is_active=True).first() if slug else None


def _guard_access(request, allowed_check, redirect_to_own=True):
    if allowed_check():
        return None
    if _is_json_request(request):
        return JsonResponse(
            {"detail": "You do not have permission to access this page."},
            status=403,
        )
    if redirect_to_own and getattr(request.user, "is_authenticated", False):
        target = _role_dashboard_url_name(request.user)
        current = request.resolver_match.url_name if request.resolver_match else None
        if current and target and current != target and target != "dashboard_router":
            messages.warning(
                request,
                "You do not have permission to access that dashboard. You were redirected to your dashboard.",
            )
            return redirect(target)
    return HttpResponseForbidden("You do not have permission to access this page.")


def superuser_required(view_func):
    @login_required
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        blocked = _guard_access(request, lambda: request.user.is_superuser, redirect_to_own=True)
        return blocked or view_func(request, *args, **kwargs)
    return _wrapped


def role_required(*allowed_roles, allow_superuser=False, redirect_to_own=True):
    allowed = set(allowed_roles)

    def decorator(view_func):
        @login_required
        @wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            blocked = _guard_access(
                request,
                lambda: (allow_superuser and request.user.is_superuser)
                or (get_user_role(request.user) in allowed),
                redirect_to_own=redirect_to_own,
            )
            return blocked or view_func(request, *args, **kwargs)
        return _wrapped
    return decorator


def capability_required(*codenames, allow_superuser=True, redirect_to_own=True):
    required = list(codenames)

    def decorator(view_func):
        @login_required
        @wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            blocked = _guard_access(
                request,
                lambda: (allow_superuser and request.user.is_superuser)
                or all(user_has_permission(request.user, code) for code in required),
                redirect_to_own=redirect_to_own,
            )
            return blocked or view_func(request, *args, **kwargs)
        return _wrapped
    return decorator


# --- 3-Dashboard Entrypoints & Superuser RBAC ---

@login_required
def dashboard_router(request):
    return redirect(_role_dashboard_url_name(request.user))


@superuser_required
def superuser_dashboard(request):
    roles = Role.objects.prefetch_related("role_permissions__permission").all()
    permissions = Permission.objects.all()
    selected_role_id = request.GET.get("role_id")
    selected_role = roles.filter(id=selected_role_id).first() if selected_role_id else roles.first()
    existing_map = (
        {
            rp.permission_id: rp.program_scoped
            for rp in selected_role.role_permissions.all()
        }
        if selected_role
        else {}
    )
    audit_qs, log_range, log_start_date, log_end_date = _filter_audit_logs_queryset(request)
    return render(
        request,
        "leave/superuser_dashboard.html",
        {
            "roles": roles,
            "permissions": permissions,
            "selected_role": selected_role,
            "existing_perm_map": existing_map,
            "dashboard_tiers": Role.DashboardTier.choices,
            "audit_logs": audit_qs[:100],
            "log_range": log_range,
            "log_start_date": log_start_date,
            "log_end_date": log_end_date,
        },
    )


@superuser_required
@require_POST
def superuser_create_role(request):
    name = " ".join((request.POST.get("name") or "").strip().split())
    slug = slugify(request.POST.get("slug") or name).replace("-", "_")
    tier = (request.POST.get("dashboard_tier") or Role.DashboardTier.ADMIN).strip()
    description = (request.POST.get("description") or "").strip()
    cap_raw = (request.POST.get("annual_cap_days") or "21.0").strip()

    if not name or not slug:
        messages.error(request, "Role name and slug are required.")
        return redirect_to_dashboard_tab(request, "superuser_dashboard", "roles")
    if Role.objects.filter(Q(name__iexact=name) | Q(slug__iexact=slug)).exists():
        messages.error(request, "A role with that name or slug already exists.")
        return redirect_to_dashboard_tab(request, "superuser_dashboard", "roles")

    tier_defaults = {
        Role.DashboardTier.AGENT: ("agent_dashboard", "18.0"),
        Role.DashboardTier.SUPERUSER: ("superuser_dashboard", "21.0"),
        Role.DashboardTier.ADMIN: ("admin_dashboard", "21.0"),
    }
    url_name, default_cap = tier_defaults.get(tier, ("admin_dashboard", "21.0"))
    if slug in OPS_READ_ONLY_ROLES:
        url_name = "ops_dashboard"
    try:
        cap_days = float(cap_raw)
    except ValueError:
        cap_days = float(default_cap)

    role = Role.objects.create(
        name=name,
        slug=slug,
        dashboard_tier=tier if tier in dict(Role.DashboardTier.choices) else Role.DashboardTier.ADMIN,
        dashboard_url_name=url_name,
        description=description,
        annual_cap_days=cap_days,
        is_active=True,
    )
    cache.delete("rbac:all_permission_codenames:v1")
    log_hr_action(
        request,
        action="create_role",
        target_username=role.slug,
        target_role=role.slug,
        details=f"Created role '{role.name}' ({role.dashboard_tier}, cap={role.annual_cap_days}).",
    )
    messages.success(request, f"Created role '{role.name}'.")
    return redirect(f"{reverse('superuser_dashboard')}?role_id={role.id}#roles")


@superuser_required
@require_POST
def superuser_update_role_permissions(request, role_id):
    role = get_object_or_404(Role, id=role_id)
    selected_ids = {int(x) for x in request.POST.getlist("permissions") if x.isdigit()}
    scoped_ids = {int(x) for x in request.POST.getlist("program_scoped") if x.isdigit()}

    with transaction.atomic():
        RolePermission.objects.filter(role=role).exclude(permission_id__in=selected_ids).delete()
        for perm in Permission.objects.filter(id__in=selected_ids):
            RolePermission.objects.update_or_create(
                role=role,
                permission=perm,
                defaults={"program_scoped": perm.id in scoped_ids},
            )

    invalidate_role_permissions_cache(role.slug)
    cache.delete("rbac:all_permission_codenames:v1")

    log_hr_action(
        request,
        action="update_role_permissions",
        target_username=role.slug,
        target_role=role.slug,
        details=f"Updated {len(selected_ids)} permission(s) for role '{role.name}'.",
    )
    messages.success(request, f"Updated permissions for '{role.name}'.")
    return redirect(f"{reverse('superuser_dashboard')}?role_id={role.id}#permissions")


@superuser_required
@require_POST
def superuser_delete_role(request, role_id):
    role = get_object_or_404(Role, id=role_id)

    if role.slug in PROTECTED_ROLE_SLUGS:
        messages.error(request, f"System role '{role.name}' cannot be deleted.")
        return redirect(f"{reverse('superuser_dashboard')}?role_id={role.id}#roles")

    in_use_count = Profile.objects.filter(
        Q(role_obj=role) | Q(role__iexact=role.slug)
    ).count()
    if in_use_count:
        messages.error(
            request,
            f"Cannot delete '{role.name}' while {in_use_count} user profile(s) still reference it.",
        )
        return redirect(f"{reverse('superuser_dashboard')}?role_id={role.id}#roles")

    slug = role.slug
    name = role.name
    with transaction.atomic():
        RolePermission.objects.filter(role=role).delete()
        role.delete()

    invalidate_role_permissions_cache(slug)
    cache.delete("rbac:all_permission_codenames:v1")
    log_hr_action(
        request,
        action="delete_role",
        target_username=slug,
        target_role=slug,
        details=f"Deleted role '{name}' ({slug}).",
    )
    messages.success(request, f"Deleted role '{name}' ({slug}).")
    return redirect_to_dashboard_tab(request, "superuser_dashboard", "roles")


@superuser_required
@require_POST
def superuser_create_hr_head(request):
    raw_username = (request.POST.get("username") or "").strip().lower()
    raw_full_name = (request.POST.get("full_name") or "").strip()
    raw_email = (request.POST.get("email") or "").strip().lower()
    hire_date_raw = (request.POST.get("hire_date") or "").strip()

    try:
        username = _normalize_and_validate_username(raw_username)
        full_name = _normalize_and_validate_full_name(raw_full_name)
        email = _validate_csv_email(raw_email)
        if hire_date_raw:
            hire_date = _parse_flexible_date(hire_date_raw)
            if hire_date > date.today():
                raise ValueError("Hire date cannot be in the future.")
        else:
            hire_date = timezone.localdate()
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect_to_dashboard_tab(request, "superuser_dashboard", "roles")

    if User.objects.filter(username__iexact=username).exists():
        messages.error(request, f"Username '{username}' already exists.")
        return redirect_to_dashboard_tab(request, "superuser_dashboard", "roles")
    if User.objects.filter(email__iexact=email).exists():
        messages.error(request, f"Email '{email}' is already in use.")
        return redirect_to_dashboard_tab(request, "superuser_dashboard", "roles")

    name_parts = full_name.split(None, 1)
    role_obj = _get_role_obj("hr_head")

    with transaction.atomic():
        user = User(
            username=username,
            first_name=name_parts[0] if name_parts else "",
            last_name=name_parts[1] if len(name_parts) > 1 else "",
            email=email,
        )
        user.set_password("Ubiquity2027")
        user.save()
        Profile.objects.create(
            user=user,
            full_name=full_name,
            hire_date=hire_date,
            role="hr_head",
            role_obj=role_obj,
            must_change_password=True,
        )
        log_hr_action(
            request,
            action="add_staff",
            target_username=username,
            target_role="hr_head",
            details=f"Provisioned HR Head '{full_name}' ({email}) from Superuser dashboard.",
        )

    messages.success(
        request,
        f"Created HR Head '{full_name}' (@{username}, temp password: 'Ubiquity2027').",
    )
    return redirect_to_dashboard_tab(request, "superuser_dashboard", "roles")


@capability_required("view_admin_dashboard", redirect_to_own=True)
def admin_dashboard(request):
    profile = _get_or_create_profile(request.user)
    role_obj = profile.role_obj if (profile.role_obj_id and profile.role_obj.is_active) else None
    perm_codes = set(
        role_obj.role_permissions.values_list("permission__codename", flat=True)
    ) if role_obj else set()

    def has(code):
        return request.user.is_superuser or code in perm_codes or user_has_permission(request.user, code)

    return render(
        request,
        "leave/admin_dashboard.html",
        {
            "profile": profile,
            "perm_codes": perm_codes,
            "caps": _build_leave_caps(request.user),
            "can_approve_team_leave": has("approve_team_leave"),
            "can_approve_ops_leave": has("approve_ops_leave"),
            "can_approve_scheduler_leave": has("approve_scheduler_leave"),
            "can_manage_agents": has("manage_agents"),
            "can_manage_staff": has("manage_staff"),
            "can_manage_hr_accounts": has("manage_hr_accounts"),
            "can_reset_security_qa": has("reset_security_qa"),
            "can_view_audit_log": has("view_audit_log"),
            "can_export_reports": has("export_reports"),
        },
    )


@role_required("agent", redirect_to_own=True)
def agent_dashboard(request):
    return dashboard(request)


# --- Password & Security Q&A ---

@login_required
def change_password_with_questions(request):
    user = request.user
    profile = _get_or_create_profile(user)
    sq = UserSecurityQuestions.objects.filter(user=user).first()
    is_forced_setup = bool(profile.must_change_password or sq is None)

    if is_forced_setup:
        form = FirstTimePasswordSetupForm(request.POST or None, user=user)
        if request.method == "POST" and form.is_valid():
            with transaction.atomic():
                user.set_password(form.cleaned_data["new_password1"])
                user.save(update_fields=["password"])
                sq_obj = sq or UserSecurityQuestions(user=user)
                sq_obj.question_1 = form.cleaned_data["question_1"]
                sq_obj.question_2 = form.cleaned_data["question_2"]
                sq_obj.question_3 = form.cleaned_data["question_3"]
                sq_obj.set_answers(
                    form.cleaned_data["answer_1"],
                    form.cleaned_data["answer_2"],
                    form.cleaned_data["answer_3"],
                )
                sq_obj.save()
                profile.must_change_password = False
                profile.save(update_fields=["must_change_password"])
            clear_failed_password(request, user.username, scope="pw_change")
            update_session_auth_hash(request, user)
            messages.success(request, "Password and security questions saved.")
            return redirect(_role_dashboard_url_name(user))
        return render(request, "leave/password_setup_questions.html", {"form": form, "is_forced_setup": True, "profile": profile})

    form = SecurityQuestionPasswordChangeForm(request.POST or None, user=user)
    if request.method == "POST":
        locked, remaining = is_password_locked(request, user.username, scope="pw_change")
        if locked:
            messages.error(request, _format_lockout_message(remaining))
            return render(request, "leave/password_change_questions.html", {"form": form, "security_questions": sq, "profile": profile}, status=429)
        if form.is_valid():
            if not sq.verify_answers(form.cleaned_data["answer_1"], form.cleaned_data["answer_2"], form.cleaned_data["answer_3"]):
                locked_now, remaining_now = record_failed_password(request, user.username, scope="pw_change")
                msg = _format_lockout_message(remaining_now) if locked_now else "One or more security question answers are incorrect."
                messages.error(request, msg)
                return render(request, "leave/password_change_questions.html", {"form": form, "security_questions": sq, "profile": profile}, status=429 if locked_now else 200)
            with transaction.atomic():
                user.set_password(form.cleaned_data["new_password1"])
                user.save(update_fields=["password"])
            clear_failed_password(request, user.username, scope="pw_change")
            update_session_auth_hash(request, user)
            messages.success(request, "Your password has been updated.")
            return redirect(_role_dashboard_url_name(user))

    return render(request, "leave/password_change_questions.html", {"form": form, "security_questions": sq, "profile": profile})


request_password_change_otp = change_password_with_questions
verify_password_change_otp = change_password_with_questions


def forgot_password_view(request):
    username = (
        (request.POST.get("username") if request.method == "POST" else request.GET.get("username"))
        or ""
    ).strip().lower()
    step = (request.POST.get("step") or "lookup").strip().lower()

    user = User.objects.filter(username__iexact=username).first() if username else None
    sq = UserSecurityQuestions.objects.filter(user=user).first() if user else None

    context = {
        "username": username,
        "security_questions": sq,
        "questions_loaded": bool(user and sq),
    }

    if request.method == "POST":
        locked, remaining = is_password_locked(request, username, scope="pw_reset")
        if locked:
            messages.error(request, _format_lockout_message(remaining))
            return render(request, "leave/forgot_password.html", context, status=429)

        if not username:
            messages.error(request, "Please enter your username.")
            return render(request, "leave/forgot_password.html", context)

        if step == "lookup":
            if not user or not sq:
                if user:
                    record_failed_password(request, user.username, scope="pw_reset")
                messages.error(
                    request,
                    "Unable to start security-question recovery for that account. Contact HR or an administrator if you need a reset.",
                )
                return render(request, "leave/forgot_password.html", context)

            context["questions_loaded"] = True
            return render(request, "leave/forgot_password.html", context)

        ans1 = request.POST.get("answer_1", "")
        ans2 = request.POST.get("answer_2", "")
        ans3 = request.POST.get("answer_3", "")
        pw1 = request.POST.get("new_password1", "")
        pw2 = request.POST.get("new_password2", "")

        if not all([ans1.strip(), ans2.strip(), ans3.strip()]):
            messages.error(request, "Please answer all three security questions.")
            return render(request, "leave/forgot_password.html", context)

        if not user or not sq or not sq.verify_answers(ans1, ans2, ans3):
            locked_now, remaining_now = record_failed_password(
                request, user.username if user else username, scope="pw_reset"
            )
            msg = (
                _format_lockout_message(remaining_now)
                if locked_now
                else "Security answers could not be verified."
            )
            messages.error(request, msg)
            return render(
                request,
                "leave/forgot_password.html",
                context,
                status=429 if locked_now else 200,
            )

        if pw1 != pw2:
            messages.error(request, "The two password fields didn't match.")
            return render(request, "leave/forgot_password.html", context)

        try:
            validate_password(pw1, user=user)
        except ValidationError as exc:
            for err in exc.messages:
                messages.error(request, err)
            return render(request, "leave/forgot_password.html", context)

        with transaction.atomic():
            user.set_password(pw1)
            user.save(update_fields=["password"])
            profile = getattr(user, "profile", None)
            if profile and profile.must_change_password:
                profile.must_change_password = False
                profile.save(update_fields=["must_change_password"])

        clear_failed_password(request, user.username, scope="pw_reset")
        messages.success(request, "Your password has been updated. You can now sign in.")
        return redirect("login")

    return render(request, "leave/forgot_password.html", context)


class ForcedPasswordChangeView(PasswordChangeView):
    success_url = reverse_lazy("agent_dashboard")

    def form_valid(self, form):
        response = super().form_valid(form)
        profile = getattr(self.request.user, "profile", None)
        if profile and profile.must_change_password:
            profile.must_change_password = False
            profile.save(update_fields=["must_change_password"])
        return response


# --- Scoping & Balance Helpers ---

def is_hr_user(user):
    return bool(user.is_authenticated and (user.is_superuser or user_has_permission(user, "view_hr_dashboard") or get_user_role(user) in {"hr", "hr_head"}))


def can_manage_hr_accounts(user):
    return bool(user.is_authenticated and (user.is_superuser or user_has_permission(user, "manage_hr_accounts") or get_user_role(user) == "hr_head"))


def get_assigned_programs(user):
    if user.is_superuser or not hasattr(user, "profile"):
        return None
    assigned = user.profile.assigned_program_names()
    return assigned or None


def _program_q(assigned_programs, field_prefix="user__profile__program"):
    q = Q()
    for prog in assigned_programs:
        q |= Q(**{f"{field_prefix}__iexact": prog})
    return q


def _user_program_scopes(target_user) -> list[str]:
    profile = getattr(target_user, "profile", None)
    if not profile:
        return []
    scopes = [profile.program.strip().lower()] if profile.program else []
    for prog in profile.assigned_program_names():
        low = prog.strip().lower()
        if low and low not in scopes:
            scopes.append(low)
    return [s for s in scopes if s]


def _sync_profile_programs(profile: Profile, program_names: list[str], program_ids=None) -> list[str]:
    programs_qs = Program.objects.none()
    if program_ids:
        programs_qs = Program.objects.filter(id__in=program_ids, is_active=True)
    merged = _merge_programs(",".join(program_names))
    if merged:
        existing_by_lower = {
            p.name.lower(): p
            for p in Program.objects.filter(name__in=merged)
        }
        objs = list(programs_qs)
        seen_ids = {p.id for p in objs}
        for name in merged:
            prog = existing_by_lower.get(name.lower())
            if prog is None:
                prog, _ = Program.objects.get_or_create(name=name, defaults={"is_active": True})
            if prog.id not in seen_ids:
                objs.append(prog)
                seen_ids.add(prog.id)
        profile.assigned_programs.set(objs)
        final_names = [p.name for p in objs]
    else:
        profile.assigned_programs.set(programs_qs)
        final_names = list(programs_qs.values_list("name", flat=True))

    profile.sync_programs_text()
    return final_names


def filter_agent_profiles_for_user(user):
    qs = Profile.objects.filter(Q(role="agent") | Q(role_obj__slug="agent")).select_related("user", "role_obj").order_by("user__username")
    assigned = get_assigned_programs(user)
    return qs.filter(_program_q(assigned, field_prefix="program")) if assigned is not None else qs


def user_can_manage_agent(user, target_user):
    if user.is_superuser:
        return True
    assigned = get_assigned_programs(user)
    if assigned is None:
        return True
    target_scopes = _user_program_scopes(target_user)
    return bool(target_scopes and (set(target_scopes) & {p.lower() for p in assigned}))


def _order_pending_chronologically(qs):
    return qs.order_by("created_at", "start_date", "id")


def build_greeting_name(request, profile):
    raw = (getattr(profile, "full_name", "") or "").strip() or (request.user.first_name or "").strip() or request.user.username
    return raw.split()[0].capitalize() if raw else "there"


def _attach_shared_comments(leave_req: LeaveRequest) -> LeaveRequest:
    entries = []
    for raw in (leave_req.agent_comment, leave_req.ops_note, leave_req.scheduler_note):
        text = (raw or "").strip()
        if text:
            entries.append({"author": "", "text": text})
    leave_req.shared_comments = entries
    return leave_req


def build_agent_leave_summary(profile):
    accrued_annual = annual_entitlement_for_profile(profile)
    approved_qs = list(
        LeaveRequest.objects.filter(user=profile.user, status="approved")
        .select_related("ops_reviewer", "scheduler_reviewer", "attachment")
        .order_by("-start_date")
    )
    for leave in approved_qs:
        _attach_shared_comments(leave)

    in_flight_annual = sum(r.days for r in LeaveRequest.objects.filter(user=profile.user, status="ops_approved", leave_type="annual"))
    used_by_type = {k: 0 for k in LEAVE_LABELS}
    for req in approved_qs:
        used_by_type[req.leave_type] = used_by_type.get(req.leave_type, 0) + req.days

    return {
        "user": profile.user,
        "hire_date": profile.hire_date,
        "balances": {
            "annual_accrued": accrued_annual,
            "annual_used": used_by_type["annual"],
            "annual_remaining": round(accrued_annual - used_by_type["annual"], 1),
            "annual_in_flight": in_flight_annual,
            "other_balances": {LEAVE_LABELS[k]: FIXED_ENTITLEMENTS[k] - used_by_type.get(k, 0) for k in FIXED_ENTITLEMENTS},
        },
        "approved_leaves": approved_qs,
        "approved_count": len(approved_qs),
    }


# --- Agent & Staff Leave Workflows ---

@role_required("agent", redirect_to_own=True)
def dashboard(request):
    profile = _get_or_create_profile(request.user)
    user_requests = list(
        LeaveRequest.objects.filter(user=request.user)
        .select_related("ops_reviewer", "scheduler_reviewer", "attachment")
        .order_by("-created_at")
    )
    for req in user_requests:
        _attach_shared_comments(req)

    notifications = list(Notification.objects.filter(recipient=request.user, is_read=False)[:15])

    if request.method == "POST":
        form = LeaveRequestForm(request.POST, request.FILES, user=request.user, profile=profile)
        if form.is_valid():
            leave_type = form.cleaned_data["leave_type"]
            start_date = form.cleaned_data["start_date"]
            end_date = form.cleaned_data["end_date"]
            days = form.cleaned_data["days"]

            current_name = request.resolver_match.url_name if request.resolver_match else None
            target_url = (
                current_name
                if current_name in {"agent_dashboard", "dashboard"}
                else _role_dashboard_url_name(request.user)
            )

            if not _acquire_submission_lock(
                actor_id=request.user.id,
                action="book_agent_leave",
                target_user_id=request.user.id,
                leave_type=leave_type,
                start_date=start_date,
                end_date=end_date,
                days=days,
            ):
                messages.warning(request, "Duplicate leave submission ignored. Please wait a moment before retrying.")
                return redirect_to_dashboard_tab(request, target_url, default_tab="booking")

            with transaction.atomic():
                new_req = LeaveRequest.objects.create(
                    user=request.user,
                    leave_type=leave_type,
                    start_date=start_date,
                    end_date=end_date,
                    days=days,
                    agent_comment=form.cleaned_data.get("agent_comment", "").strip(),
                    status="pending",
                )
                _save_leave_attachment(request, new_req, form.cleaned_data.get("attachment"))
            _clear_form_draft(request, "agent_leave")
            msg = f"New {new_req.get_leave_type_display()} request from {request.user.username} ({new_req.start_date} – {new_req.end_date}, {new_req.days}d)."
            notify_ops_managers_for_agent(request.user, f"{msg} Awaiting Ops review.")
            notify_team_leaders_for_agent(request.user, msg)
            notify_leave_booked_emails(request, new_req)
            messages.success(request, "Leave request submitted and sent to the Operations Manager for review.")
            return redirect_to_dashboard_tab(request, target_url, default_tab="booking")
    else:
        draft = _pop_form_draft(request, "agent_leave")
        form = LeaveRequestForm(draft, user=request.user, profile=profile) if draft is not None else LeaveRequestForm(user=request.user, profile=profile)

    active_requests_qs = LeaveRequest.objects.filter(user=request.user).exclude(status="cancelled")
    _, balance_cards = _balance_cards(profile, active_requests_qs)
    return render(
        request,
        "leave/dashboard.html",
        {
            "form": form,
            "balances": balance_cards,
            "history": user_requests,
            "profile": profile,
            "caps": _build_leave_caps(request.user),
            "notifications": notifications,
            "unread_notifications_count": len(notifications),
            "greeting_name": build_greeting_name(request, profile),
        },
    )


@role_required(*SUPPORT_STAFF_ROLES, allow_superuser=True, redirect_to_own=True)
def staff_dashboard(request):
    profile = _get_or_create_profile(request.user)
    dismissed_ids = _dismissed_leave_ids(request.user, DismissedLeaveHistory.SCOPE_STAFF)
    my_requests = [
        req
        for req in LeaveRequest.objects.filter(user=request.user)
        .exclude(status="cancelled")
        .select_related("ops_reviewer", "scheduler_reviewer", "attachment")
        .order_by("-created_at")
        if req.id not in dismissed_ids
    ]
    for req in my_requests:
        _attach_shared_comments(req)

    raw_balances, balance_cards = _balance_cards(profile, LeaveRequest.objects.filter(user=request.user).exclude(status="cancelled"))
    pending_supervised = list(
        _order_pending_chronologically(
            LeaveRequest.objects.filter(status="pending", user__profile__leave_supervisor=request.user)
            .select_related("user", "user__profile", "ops_reviewer", "scheduler_reviewer", "attachment")
        )
    )
    for req in pending_supervised:
        _attach_shared_comments(req)

    notifications = list(Notification.objects.filter(recipient=request.user, is_read=False)[:15])
    role_slug = get_user_role(request.user) or "staff"

    self_draft = _pop_form_draft(request, "staff_self_leave")
    self_form = (
        SelfLeaveRequestForm(self_draft, user=request.user, profile=profile)
        if self_draft is not None
        else SelfLeaveRequestForm(user=request.user, profile=profile)
    )

    return render(
        request,
        "leave/staff_dashboard.html",
        {
            "profile": profile,
            "greeting_name": build_greeting_name(request, profile),
            "role_label": profile.role_obj.name if profile.role_obj else role_slug.replace("_", " ").title(),
            "supervisor": profile.leave_supervisor,
            "self_form": self_form,
            "balances": balance_cards,
            "annual_available": max(0, raw_balances.get("annual", {}).get("available", 0)),
            "history": my_requests,
            "pending_supervised": pending_supervised,
            "caps": _build_leave_caps(request.user),
            "can_export_leaves": user_has_permission(request.user, "export_approved_leaves"),
            "notifications": notifications,
            "unread_notifications_count": len(notifications),
        },
    )


@role_required(*SUPPORT_STAFF_ROLES, allow_superuser=True, redirect_to_own=True)
@require_POST
def staff_delete_leave_history(request, leave_id):
    leave_req = get_object_or_404(LeaveRequest, id=leave_id, user=request.user)
    _dismiss_leaves_for_dashboard(request.user, [leave_req.id], DismissedLeaveHistory.SCOPE_STAFF)
    messages.success(request, "Cleared leave request from your dashboard history.")
    return redirect_to_dashboard_tab(request, "staff_dashboard", "history")


@role_required(*SUPPORT_STAFF_ROLES, allow_superuser=True, redirect_to_own=True)
@require_POST
def staff_clear_leave_history(request):
    dismissed_ids = _dismissed_leave_ids(request.user, DismissedLeaveHistory.SCOPE_STAFF)
    candidate_ids = list(
        LeaveRequest.objects.filter(user=request.user)
        .exclude(status="cancelled")
        .exclude(id__in=dismissed_ids)
        .values_list("id", flat=True)
    )
    cleared_count = _dismiss_leaves_for_dashboard(
        request.user, candidate_ids, DismissedLeaveHistory.SCOPE_STAFF
    )
    messages.success(request, f"Cleared {cleared_count} leave history record(s) from your dashboard.")
    return redirect_to_dashboard_tab(request, "staff_dashboard", "history")


@login_required
@require_POST
def book_own_leave(request):
    role = get_user_role(request.user)
    if role not in SELF_BOOK_ROLES and not user_has_permission(request.user, "book_own_leave"):
        return HttpResponseForbidden("You do not have permission to book personal leave.")

    profile = _get_or_create_profile(request.user)
    redirect_name = "tl_dashboard" if role == "team_leader" else _role_dashboard_url_name(request.user)
    default_tab = "my-leave" if redirect_name == "tl_dashboard" else "request"
    draft_key = "tl_self_leave" if role == "team_leader" else "staff_self_leave"

    form = SelfLeaveRequestForm(request.POST, request.FILES, user=request.user, profile=profile)
    if not form.is_valid():
        return _redirect_errors(request, form, redirect_name, default_tab=default_tab, draft_key=draft_key)

    leave_type = form.cleaned_data["leave_type"]
    start_date = form.cleaned_data["start_date"]
    end_date = form.cleaned_data["end_date"]
    days = form.cleaned_data["days"]

    if not _acquire_submission_lock(
        actor_id=request.user.id,
        action="book_own_leave",
        target_user_id=request.user.id,
        leave_type=leave_type,
        start_date=start_date,
        end_date=end_date,
        days=days,
    ):
        _stash_form_draft(request, draft_key, request.POST)
        messages.warning(request, "Duplicate leave submission ignored. Please wait a moment before retrying.")
        return redirect_to_dashboard_tab(request, redirect_name, default_tab=default_tab)

    with transaction.atomic():
        new_req = LeaveRequest.objects.create(
            user=request.user,
            leave_type=leave_type,
            start_date=start_date,
            end_date=end_date,
            days=days,
            agent_comment=form.cleaned_data.get("agent_comment", "").strip(),
            status="pending",
        )
        _save_leave_attachment(request, new_req, form.cleaned_data.get("attachment"))
    _clear_form_draft(request, draft_key)
    summary = f"{request.user.username} requested {new_req.get_leave_type_display()} ({new_req.start_date} – {new_req.end_date}, {new_req.days}d)"
    if profile.leave_supervisor:
        prefix = "TL " if role == "team_leader" else ""
        notify_user(profile.leave_supervisor, f"{prefix}{summary} awaiting your approval.")
        notify_leave_booked_emails(request, new_req, booked_by=request.user)
        messages.success(request, f"Your leave request has been submitted to your assigned supervisor ({profile.leave_supervisor.username}).")
    elif role in SUPPORT_STAFF_ROLES:
        notify_leave_booked_emails(request, new_req, booked_by=request.user)
        messages.warning(request, "Leave request saved as pending, but no supervisor is assigned to your profile yet.")
    else:
        notify_ops_managers_for_agent(request.user, f"TL {summary} awaiting final Ops approval.")
        notify_leave_booked_emails(request, new_req, booked_by=request.user)
        messages.success(request, "Your leave request has been submitted to your assigned Operations Manager for final approval.")
    return redirect_to_dashboard_tab(request, redirect_name, default_tab=default_tab)


@login_required
@require_POST
def supervisor_review_leave(request, leave_id):
    leave_req = get_object_or_404(LeaveRequest, id=leave_id, status="pending")
    assigned_supervisor = getattr(getattr(leave_req.user, "profile", None), "leave_supervisor", None)
    if not assigned_supervisor:
        return HttpResponseForbidden("No supervisor is assigned to this leave request.")
    if assigned_supervisor != request.user and not request.user.is_superuser:
        return HttpResponseForbidden("Only the assigned supervisor can review this leave request.")
    if (get_user_role(request.user) or "").strip().lower() in OPS_READ_ONLY_ROLES and not request.user.is_superuser:
        return HttpResponseForbidden("Read-only role cannot approve or reject leave requests.")

    action = (request.POST.get("action") or "").strip().lower()
    leave_req.ops_reviewer = request.user
    leave_req.ops_reviewed_at = timezone.now()
    leave_req.ops_note = (request.POST.get("note") or "").strip()

    if action == "approve":
        leave_req.status = "approved"
        msg = f"Your assigned supervisor ({request.user.username}) approved your {leave_req.get_leave_type_display()} ({leave_req.start_date} – {leave_req.end_date})."
        subj, body = _build_template_payload(
            "scheduler_approved",
            request,
            leave_req,
            recipient_name=_user_display_name(leave_req.user),
            note=leave_req.ops_note,
            fallback_subject="Leave Request Approved",
            fallback_body=msg + (f"\nNote: {leave_req.ops_note}" if leave_req.ops_note else ""),
        )
        notify_user(leave_req.user, msg, email_subject=subj, email_body=body)
        notify_final_decision_emails(
            request,
            leave_req,
            approved=True,
            reviewer=request.user,
            reviewer_role="Supervisor",
            note=leave_req.ops_note,
        )
        messages.success(request, f"Approved {leave_req.user.username}'s leave request.")
    elif action == "reject":
        leave_req.status = "rejected"
        msg = f"Your assigned supervisor ({request.user.username}) rejected your {leave_req.get_leave_type_display()} ({leave_req.start_date} – {leave_req.end_date})."
        subj, body = _build_template_payload(
            "rejected",
            request,
            leave_req,
            recipient_name=_user_display_name(leave_req.user),
            reviewer=request.user,
            reviewer_role="Supervisor",
            note=leave_req.ops_note,
            fallback_subject="Leave Request Rejected",
            fallback_body=msg + (f"\nNote: {leave_req.ops_note}" if leave_req.ops_note else ""),
        )
        notify_user(leave_req.user, msg, email_subject=subj, email_body=body)
        notify_final_decision_emails(
            request,
            leave_req,
            approved=False,
            reviewer=request.user,
            reviewer_role="Supervisor",
            note=leave_req.ops_note,
            include_stakeholders=False,
        )
        messages.warning(request, f"Rejected {leave_req.user.username}'s leave request.")
    else:
        messages.error(request, "Invalid review action.")
        return redirect_to_dashboard_tab(request, _role_dashboard_url_name(request.user), "supervised")

    leave_req.save()
    return redirect_to_dashboard_tab(request, _role_dashboard_url_name(request.user), "supervised")


@login_required
@require_POST
def cancel_request(request, pk):
    if not _can_cancel_own_leave(request.user):
        return HttpResponseForbidden("You do not have permission to cancel leave requests.")

    dashboard_name = _role_dashboard_url_name(request.user)
    default_tab = "my-leave" if dashboard_name == "tl_dashboard" else "history"

    leave_req = get_object_or_404(LeaveRequest, pk=pk, user=request.user)
    if leave_req.status not in DELETABLE_LEAVE_STATUSES:
        messages.warning(
            request,
            "Requests forwarded to the Scheduler (Ops Approved) cannot be deleted here.",
        )
        return redirect_to_dashboard_tab(request, dashboard_name, default_tab)

    previous_status = leave_req.status
    with transaction.atomic():
        attachment = getattr(leave_req, "attachment", None)
        if attachment:
            _delete_attachment_safely(attachment)
        leave_req.delete()

    if previous_status == "pending":
        messages.success(request, "Pending leave request cancelled and removed.")
    else:
        messages.success(request, "Leave request removed from your history.")
    return redirect_to_dashboard_tab(request, dashboard_name, default_tab)


@login_required
def download_leave_attachment(request, leave_id):
    leave_req = get_object_or_404(LeaveRequest.objects.select_related("user", "user__profile", "attachment"), id=leave_id)
    if not _can_view_leave_attachment(request.user, leave_req):
        return HttpResponseForbidden("You do not have permission to view this attachment.")

    attachment = getattr(leave_req, "attachment", None)
    if not attachment or not attachment.file:
        return HttpResponse(status=404)

    storage = getattr(attachment.file, "storage", None) or default_storage
    if not storage.exists(attachment.file.name):
        return HttpResponse(status=404)

    filename = attachment.original_name or os.path.basename(attachment.file.name)
    content_type = (
        attachment.content_type
        or mimetypes.guess_type(filename)[0]
        or "application/octet-stream"
    )
    try:
        file_handle = attachment.file.open("rb")
    except (FileNotFoundError, OSError):
        return HttpResponse(status=404)

    response = FileResponse(file_handle, content_type=content_type)
    disposition = "inline" if content_type == "application/pdf" or content_type.startswith("image/") else "attachment"
    response["Content-Disposition"] = f'{disposition}; filename="{filename}"'
    return response


@login_required
def ops_manager_dashboard(request):
    blocked = _guard_access(
        request,
        lambda: _user_can_view_ops_dashboard(request.user),
        redirect_to_own=True,
    )
    if blocked:
        return blocked

    is_read_only_ops = _is_read_only_ops_user(request.user)
    agent_profiles = filter_agent_profiles_for_user(request.user)
    agents_summary = [build_agent_leave_summary(p) for p in agent_profiles]
    balance_lookup = {item["user"].id: item["balances"] for item in agents_summary}
    dismissed_ids = _dismissed_leave_ids(request.user, DismissedLeaveHistory.SCOPE_OPS)

    pending_qs = _order_pending_chronologically(
        LeaveRequest.objects.filter(status__in=["pending", "ops_approved"]).select_related(
            "user",
            "user__profile",
            "user__profile__leave_supervisor",
            "ops_reviewer",
            "scheduler_reviewer",
            "attachment",
        )
    )
    pending_requests = [
        req
        for req in pending_qs
        if req.id not in dismissed_ids
        and getattr(getattr(req.user, "profile", None), "leave_supervisor_id", None) is None
        and user_can_manage_agent(request.user, req.user)
    ]
    for req in pending_requests:
        _attach_shared_comments(req)
        bal = balance_lookup.get(req.user_id)
        if not bal and hasattr(req.user, "profile"):
            bal = balance_lookup[req.user_id] = build_agent_leave_summary(req.user.profile)["balances"]
        req.current_balance = "—" if not bal else (bal["annual_remaining"] if req.leave_type == "annual" else bal["other_balances"].get(LEAVE_LABELS.get(req.leave_type), 0))

    awaiting_scheduler_count = sum(
        1 for req in LeaveRequest.objects.filter(status="ops_approved").select_related("user", "user__profile")
        if user_can_manage_agent(request.user, req.user)
    )
    pending_supervised = list(
        _order_pending_chronologically(
            LeaveRequest.objects.filter(status="pending", user__profile__leave_supervisor=request.user)
            .select_related("user", "user__profile", "ops_reviewer", "scheduler_reviewer", "attachment")
        )
    )
    for req in pending_supervised:
        _attach_shared_comments(req)

    base_history_qs = (
        LeaveRequest.objects.filter(status__in=HISTORY_CLEARABLE_STATUSES)
        .exclude(id__in=dismissed_ids)
        .select_related(
            "user",
            "user__profile",
            "ops_reviewer",
            "ops_reviewer__profile",
            "scheduler_reviewer",
            "attachment",
        )
        .order_by("-created_at", "-id")
    )
    filtered_history_qs, ops_history_range, ops_history_start_date, ops_history_end_date = (
        _filter_ops_leave_history_queryset(request, base_history_qs)
    )
    history_rows = [
        req
        for req in filtered_history_qs
        if user_can_manage_agent(request.user, req.user)
    ]
    tl_user_map = _build_tl_user_map(history_rows)
    leave_history = [
        _prepare_history_row(_attach_shared_comments(req), tl_user_map=tl_user_map)
        for req in history_rows
    ]

    scoped_agents_qs = User.objects.filter(id__in=agent_profiles.values_list("user_id", flat=True)).order_by("username")
    manual_draft = _pop_form_draft(request, "ops_manual_leave")
    manual_form = (
        ManualLeaveForm(manual_draft, agent_queryset=scoped_agents_qs)
        if manual_draft is not None
        else ManualLeaveForm(agent_queryset=scoped_agents_qs)
    )
    notifications = list(Notification.objects.filter(recipient=request.user, is_read=False)[:15])

    return render(
        request,
        "leave/ops_dashboard.html",
        {
            "agents_summary": agents_summary,
            "pending_requests": pending_requests,
            "leave_history": leave_history,
            "ops_history_range": ops_history_range,
            "ops_history_start_date": ops_history_start_date,
            "ops_history_end_date": ops_history_end_date,
            "total_agents": len(agents_summary),
            "pending_count": len(pending_requests),
            "awaiting_scheduler_count": awaiting_scheduler_count,
            "manual_form": manual_form,
            "assigned_programs": get_assigned_programs(request.user),
            "is_read_only_ops": is_read_only_ops,
            "profile": _get_or_create_profile(request.user),
            "notifications": notifications,
            "unread_notifications_count": len(notifications),
            "pending_supervised": pending_supervised,
        },
    )


@role_required("ops_manager")
@require_POST
def ops_review_leave(request, leave_id):
    leave_req = get_object_or_404(LeaveRequest, id=leave_id)
    if leave_req.status != "pending":
        messages.info(
            request,
            f"Leave request for {leave_req.user.username} is already at stage '{leave_req.get_status_display()}'.",
        )
        return redirect_to_dashboard_tab(request, "ops_dashboard", "pending")
    assigned_supervisor = getattr(getattr(leave_req.user, "profile", None), "leave_supervisor", None)
    if assigned_supervisor and assigned_supervisor != request.user and not request.user.is_superuser:
        return HttpResponseForbidden("Only the assigned supervisor can review this leave request.")
    if not user_can_manage_agent(request.user, leave_req.user):
        return HttpResponseForbidden("You are not assigned to this agent's program.")
    if _is_read_only_ops_user(request.user):
        if _is_json_request(request):
            return JsonResponse({"detail": "Read-only mode for All Programs."}, status=403)
        messages.error(request, "Read-only mode: cannot approve or reject requests while assigned to All Programs.")
        return redirect_to_dashboard_tab(request, "ops_dashboard", "pending")

    action = request.POST.get("action")
    is_tl_request = get_user_role(leave_req.user) == "team_leader"
    leave_req.ops_reviewer = request.user
    leave_req.ops_reviewed_at = timezone.now()
    leave_req.ops_note = request.POST.get("note", "").strip()

    if action == "approve":
        if is_tl_request:
            leave_req.status = "approved"
            approve_msg = f"Ops Manager approved your {leave_req.get_leave_type_display()} ({leave_req.start_date} – {leave_req.end_date})."
            subj, body = _build_template_payload(
                "scheduler_approved",
                request,
                leave_req,
                recipient_name=_user_display_name(leave_req.user),
                note=leave_req.ops_note,
                fallback_subject="Leave Request Approved by Operations Manager",
                fallback_body=approve_msg + (f"\nNote: {leave_req.ops_note}" if leave_req.ops_note else ""),
            )
            notify_user(leave_req.user, approve_msg, email_subject=subj, email_body=body)
            notify_final_decision_emails(
                request,
                leave_req,
                approved=True,
                reviewer=request.user,
                reviewer_role="Operations Manager",
                note=leave_req.ops_note,
            )
            messages.success(request, f"Approved {leave_req.user.username}'s leave request (final approval).")
        else:
            leave_req.status = "ops_approved"
            notify_user(leave_req.user, f"Ops Manager approved your {leave_req.get_leave_type_display()} ({leave_req.start_date} – {leave_req.end_date}) and forwarded it to Scheduler.")
            notify_schedulers_for_agent(leave_req.user, f"Ops approved {leave_req.user.username}'s {leave_req.get_leave_type_display()} ({leave_req.start_date} – {leave_req.end_date}, {leave_req.days}d) — ready for final Scheduler review.")
            notify_team_leaders_for_agent(leave_req.user, f"Ops Manager approved {leave_req.user.username}'s {leave_req.get_leave_type_display()} ({leave_req.start_date} – {leave_req.end_date}).")
            notify_ops_forwarded_emails(request, leave_req)
            messages.success(request, f"Approved {leave_req.user.username}'s leave and forwarded to Scheduler.")
    elif action == "reject":
        leave_req.status = "rejected"
        reject_msg = f"Ops Manager rejected your {leave_req.get_leave_type_display()} ({leave_req.start_date} – {leave_req.end_date})."
        subj, body = _build_template_payload(
            "rejected",
            request,
            leave_req,
            recipient_name=_user_display_name(leave_req.user),
            reviewer=request.user,
            reviewer_role="Operations Manager",
            note=leave_req.ops_note,
            fallback_subject="Leave Request Rejected by Operations Manager",
            fallback_body=reject_msg + (f"\nNote: {leave_req.ops_note}" if leave_req.ops_note else ""),
        )
        notify_user(leave_req.user, reject_msg, email_subject=subj, email_body=body)
        notify_final_decision_emails(
            request,
            leave_req,
            approved=False,
            reviewer=request.user,
            reviewer_role="Operations Manager",
            note=leave_req.ops_note,
            include_stakeholders=False,
        )
        if not is_tl_request:
            notify_team_leaders_for_agent(leave_req.user, f"Ops Manager rejected {leave_req.user.username}'s {leave_req.get_leave_type_display()} ({leave_req.start_date} – {leave_req.end_date}).")
        messages.warning(request, f"Rejected {leave_req.user.username}'s leave request.")

    leave_req.save()
    return redirect_to_dashboard_tab(request, "ops_dashboard", "pending")


@role_required("ops_manager", allow_superuser=True)
@require_POST
def ops_delete_rejected_leave(request, leave_id):
    if _is_read_only_ops_user(request.user):
        return HttpResponseForbidden("Read-only mode: cannot clear records while assigned to All Programs.")

    leave_req = get_object_or_404(
        LeaveRequest.objects.select_related("user", "user__profile"),
        id=leave_id,
        status__in=HISTORY_CLEARABLE_STATUSES,
    )
    if not user_can_manage_agent(request.user, leave_req.user):
        return HttpResponseForbidden("You are not assigned to this agent's program.")

    target_username = leave_req.user.username
    prev_status = leave_req.status
    _dismiss_leaves_for_dashboard(request.user, [leave_req.id], DismissedLeaveHistory.SCOPE_OPS)

    log_hr_action(
        request,
        action="dismiss_leave_history",
        target_username=target_username,
        target_role="leave_request",
        details=f"Ops Manager cleared {prev_status} leave #{leave_id} from Ops dashboard view.",
    )
    messages.success(request, f"Cleared {prev_status} leave request for {target_username} from your dashboard.")
    return redirect_to_dashboard_tab(request, "ops_dashboard", "history")


@role_required("ops_manager", allow_superuser=True)
@require_POST
def ops_clear_rejected_history(request):
    if _is_read_only_ops_user(request.user):
        return HttpResponseForbidden("Read-only mode: cannot clear records while assigned to All Programs.")

    dismissed_ids = _dismissed_leave_ids(request.user, DismissedLeaveHistory.SCOPE_OPS)
    base_qs = (
        LeaveRequest.objects.filter(status__in=HISTORY_CLEARABLE_STATUSES)
        .exclude(id__in=dismissed_ids)
        .select_related("user", "user__profile")
    )
    filtered_qs, ops_history_range, ops_history_start_date, ops_history_end_date = (
        _filter_ops_leave_history_queryset(request, base_qs)
    )
    candidate_ids = [
        req.id
        for req in filtered_qs
        if user_can_manage_agent(request.user, req.user)
    ]
    cleared_count = _dismiss_leaves_for_dashboard(request.user, candidate_ids, DismissedLeaveHistory.SCOPE_OPS)

    log_hr_action(
        request,
        action="clear_leave_history",
        target_username="",
        target_role="ops_manager",
        details=(
            f"Ops Manager cleared {cleared_count} leave history record(s) from Ops dashboard view "
            f"(range={ops_history_range}, start={ops_history_start_date or '-'}, "
            f"end={ops_history_end_date or '-'}, database records kept)."
        ),
    )
    messages.success(
        request,
        f"Cleared {cleared_count} leave history record(s) from your dashboard. Database records were kept.",
    )
    return redirect_to_dashboard_tab(request, "ops_dashboard", "history")


@role_required("ops_manager", allow_superuser=True)
@require_POST
def ops_update_leave_comment(request, leave_id):
    leave_req = get_object_or_404(
        LeaveRequest.objects.select_related("user", "user__profile"),
        id=leave_id,
    )
    if not user_can_manage_agent(request.user, leave_req.user):
        if _is_json_request(request):
            return JsonResponse({"detail": "You are not assigned to this agent's program."}, status=403)
        return HttpResponseForbidden("You are not assigned to this agent's program.")
    if _is_read_only_ops_user(request.user):
        if _is_json_request(request):
            return JsonResponse({"detail": "Read-only mode for All Programs."}, status=403)
        messages.error(request, "Read-only mode: cannot save comments while assigned to All Programs.")
        return redirect_to_dashboard_tab(request, "ops_dashboard", default_tab="history")

    prefix_match = _MANUAL_TAG_RE.match((leave_req.ops_note or "").strip())
    prefix = prefix_match.group(0).strip() if prefix_match else ""
    note = (request.POST.get("note") or "").strip()
    update_fields = ["ops_note"]
    leave_req.ops_note = f"{prefix} {note}".strip() if prefix else note
    if not leave_req.ops_reviewer_id:
        leave_req.ops_reviewer = request.user
        update_fields.append("ops_reviewer")
    leave_req.save(update_fields=update_fields)

    log_hr_action(
        request,
        action="update_leave_comment",
        target_username=leave_req.user.username,
        target_role="leave_request",
        details=f"Ops updated comment on leave #{leave_req.id} (status={leave_req.status}).",
    )

    if _is_json_request(request):
        return JsonResponse(
            {
                "ok": True,
                "leave_id": leave_req.id,
                "ops_note": leave_req.ops_note,
                "status": leave_req.status,
            }
        )

    messages.success(request, f"Updated Ops comment for {leave_req.user.username}.")
    return redirect_to_dashboard_tab(request, "ops_dashboard", default_tab="agents")


@login_required
def export_ops_leave_history_csv(request):
    blocked = _guard_access(
        request,
        lambda: _user_can_view_ops_dashboard(request.user),
        redirect_to_own=True,
    )
    if blocked:
        return blocked

    status_filter = (request.GET.get("status") or "all").strip().lower()
    search_query = (request.GET.get("q") or "").strip().lower()
    assigned_programs = get_assigned_programs(request.user)
    dismissed_ids = _dismissed_leave_ids(request.user, DismissedLeaveHistory.SCOPE_OPS)

    allowed_statuses = ["pending", "ops_approved", "approved", "rejected"]
    base_qs = (
        LeaveRequest.objects.filter(status__in=allowed_statuses)
        .exclude(id__in=dismissed_ids)
        .select_related("user", "user__profile", "ops_reviewer", "ops_reviewer__profile", "scheduler_reviewer")
        .order_by("-created_at", "-id")
    )
    filtered_qs, ops_history_range, ops_history_start_date, ops_history_end_date = (
        _filter_ops_leave_history_queryset(request, base_qs)
    )
    qs = list(filtered_qs)
    if status_filter in allowed_statuses:
        qs = [r for r in qs if r.status == status_filter]
    if assigned_programs is not None:
        assigned_set = {p.lower() for p in assigned_programs}
        qs = [
            r for r in qs
            if set(_user_program_scopes(r.user)) & assigned_set
        ]

    tl_user_map = _build_tl_user_map(qs)

    filename = _build_history_csv_filename(
        "ops_leave_history",
        ops_history_range,
        ops_history_start_date,
        ops_history_end_date,
    )
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)
    writer.writerow([
        "agent",
        "username",
        "program",
        "leave_type",
        "start_date",
        "end_date",
        "calendar_days",
        "booked_by",
        "status",
        "ops_reviewer",
        "scheduler_reviewer",
        "comments",
    ])

    for leave in qs:
        profile = getattr(leave.user, "profile", None)
        agent_name = (
            (profile.full_name if profile and profile.full_name else "")
            or leave.user.get_full_name()
            or leave.user.username
        )
        program = profile.program if profile and profile.program else ""
        prepared = _prepare_history_row(leave, tl_user_map=tl_user_map)
        comments = " | ".join(prepared.history_comments)
        status_label = _format_history_status_label(leave)

        if search_query:
            haystack = " ".join([
                agent_name,
                leave.user.username,
                program,
                leave.get_leave_type_display(),
                prepared.booked_by_label,
                status_label,
                leave.get_status_display(),
                comments,
            ]).lower()
            if search_query not in haystack:
                continue

        writer.writerow([
            agent_name,
            leave.user.username,
            program,
            leave.get_leave_type_display(),
            leave.start_date.isoformat(),
            leave.end_date.isoformat(),
            leave.days,
            prepared.booked_by_label,
            status_label,
            leave.ops_reviewer.username if leave.ops_reviewer else "",
            leave.scheduler_reviewer.username if leave.scheduler_reviewer else "",
            comments,
        ])

    return response


@role_required("scheduler")
def scheduler_dashboard(request):
    assigned = get_assigned_programs(request.user)
    dismissed_ids = _dismissed_leave_ids(request.user, DismissedLeaveHistory.SCOPE_SCHEDULER)

    pending_qs = _order_pending_chronologically(
        LeaveRequest.objects.filter(status="ops_approved")
        .exclude(MANUAL_ENTRY_EXCLUDE_Q)
        .select_related("user", "ops_reviewer", "scheduler_reviewer", "attachment")
    )
    approved_qs = (
        LeaveRequest.objects.filter(status="approved")
        .exclude(MANUAL_ENTRY_EXCLUDE_Q)
        .select_related("user", "ops_reviewer", "scheduler_reviewer", "attachment")
        .order_by("-start_date")
    )
    rejected_qs = (
        LeaveRequest.objects.filter(status="rejected")
        .exclude(MANUAL_ENTRY_EXCLUDE_Q)
        .select_related("user", "ops_reviewer", "scheduler_reviewer", "attachment")
        .order_by("-start_date")
    )
    leave_history_qs = (
        LeaveRequest.objects.filter(status__in=["approved", "rejected"])
        .exclude(MANUAL_ENTRY_EXCLUDE_Q)
        .select_related("user", "ops_reviewer", "scheduler_reviewer", "attachment")
        .order_by("-start_date", "-id")
    )
    if assigned is not None:
        pending_qs = pending_qs.filter(_program_q(assigned))
        approved_qs = approved_qs.filter(_program_q(assigned))
        rejected_qs = rejected_qs.filter(_program_q(assigned))
        leave_history_qs = leave_history_qs.filter(_program_q(assigned))

    pending_final = [_attach_shared_comments(r) for r in pending_qs if r.id not in dismissed_ids]
    approved_leaves = [_attach_shared_comments(r) for r in approved_qs if r.id not in dismissed_ids]
    rejected_leaves = [_attach_shared_comments(r) for r in rejected_qs if r.id not in dismissed_ids]
    leave_history = [_attach_shared_comments(r) for r in leave_history_qs if r.id not in dismissed_ids]

    notifications = list(Notification.objects.filter(recipient=request.user, is_read=False)[:15])
    return render(
        request,
        "leave/scheduler_dashboard.html",
        {
            "pending_final": pending_final,
            "approved_leaves": approved_leaves,
            "rejected_leaves": rejected_leaves,
            "leave_history": leave_history,
            "assigned_programs": assigned,
            "profile": _get_or_create_profile(request.user),
            "notifications": notifications,
            "unread_notifications_count": len(notifications),
        },
    )


@role_required("scheduler")
@require_POST
def scheduler_review_leave(request, leave_id):
    leave_req = get_object_or_404(LeaveRequest, id=leave_id, status="ops_approved")
    if not user_can_manage_agent(request.user, leave_req.user):
        return HttpResponseForbidden("You are not assigned to this agent's program.")

    action = request.POST.get("action")
    leave_req.scheduler_reviewer = request.user
    leave_req.scheduler_reviewed_at = timezone.now()
    leave_req.scheduler_note = request.POST.get("note", "").strip()

    if action in ("approve", "reject"):
        approved = action == "approve"
        leave_req.status = "approved" if approved else "rejected"
        verb = "approved" if approved else "rejected"
        decision = "Approved" if approved else "Rejected"
        msg = f"Scheduler {verb} your {leave_req.get_leave_type_display()} ({leave_req.start_date} – {leave_req.end_date})."
        template_key = "scheduler_approved" if approved else "rejected"
        subj, body = _build_template_payload(
            template_key,
            request,
            leave_req,
            recipient_name=_user_display_name(leave_req.user),
            reviewer=request.user,
            reviewer_role="Scheduler",
            note=leave_req.scheduler_note,
            fallback_subject=f"Leave Request {decision} by Scheduler",
            fallback_body=msg + (f"\nNote: {leave_req.scheduler_note}" if leave_req.scheduler_note else ""),
        )
        notify_user(leave_req.user, msg, email_subject=subj, email_body=body)
        notify_final_decision_emails(
            request,
            leave_req,
            approved=approved,
            reviewer=request.user,
            reviewer_role="Scheduler",
            note=leave_req.scheduler_note,
            include_stakeholders=approved,
        )
        if leave_req.ops_reviewer:
            notify_user(leave_req.ops_reviewer, f"Scheduler {verb} {leave_req.user.username}'s {leave_req.get_leave_type_display()} ({leave_req.start_date} – {leave_req.end_date}).")
        notify_team_leaders_for_agent(leave_req.user, f"Scheduler {verb} {leave_req.user.username}'s {leave_req.get_leave_type_display()} ({leave_req.start_date} – {leave_req.end_date}).")
        (messages.success if approved else messages.warning)(request, "Final approval complete. Agent leave balance updated." if approved else "Leave request rejected by Scheduler.")
    leave_req.save()
    return redirect_to_dashboard_tab(request, "scheduler_dashboard", "pending")


@role_required("scheduler", allow_superuser=True)
@require_POST
def scheduler_delete_rejected_leave(request, leave_id):
    leave_req = get_object_or_404(
        LeaveRequest.objects.select_related("user", "user__profile"),
        id=leave_id,
        status__in=HISTORY_CLEARABLE_STATUSES,
    )
    if not user_can_manage_agent(request.user, leave_req.user):
        return HttpResponseForbidden("You are not assigned to this agent's program.")

    target_username = leave_req.user.username
    prev_status = leave_req.status
    _dismiss_leaves_for_dashboard(request.user, [leave_req.id], DismissedLeaveHistory.SCOPE_SCHEDULER)

    log_hr_action(
        request,
        action="dismiss_leave_history",
        target_username=target_username,
        target_role="leave_request",
        details=f"Scheduler cleared {prev_status} leave #{leave_id} from Scheduler dashboard view.",
    )
    messages.success(request, f"Cleared {prev_status} leave request for {target_username} from your dashboard.")
    return redirect_to_dashboard_tab(request, "scheduler_dashboard", "history")


@role_required("scheduler", allow_superuser=True)
@require_POST
def scheduler_clear_rejected_history(request):
    assigned = get_assigned_programs(request.user)
    dismissed_ids = _dismissed_leave_ids(request.user, DismissedLeaveHistory.SCOPE_SCHEDULER)
    qs = LeaveRequest.objects.filter(status__in=["approved", "rejected"]).exclude(MANUAL_ENTRY_EXCLUDE_Q)
    if assigned is not None:
        qs = qs.filter(_program_q(assigned))
    candidate_ids = [pk for pk in qs.values_list("id", flat=True) if pk not in dismissed_ids]
    cleared_count = _dismiss_leaves_for_dashboard(request.user, candidate_ids, DismissedLeaveHistory.SCOPE_SCHEDULER)

    log_hr_action(
        request,
        action="clear_leave_history",
        target_username="",
        target_role="scheduler",
        details=f"Scheduler cleared {cleared_count} leave history record(s) from Scheduler dashboard view.",
    )
    messages.success(request, f"Cleared {cleared_count} leave history record(s) from your dashboard.")
    return redirect_to_dashboard_tab(request, "scheduler_dashboard", "history")


@role_required("scheduler", allow_superuser=True)
@require_POST
def scheduler_update_leave_comment(request, leave_id):
    leave_req = get_object_or_404(
        LeaveRequest.objects.select_related("user", "user__profile"),
        id=leave_id,
    )
    if not user_can_manage_agent(request.user, leave_req.user):
        if _is_json_request(request):
            return JsonResponse({"detail": "You are not assigned to this agent's program."}, status=403)
        return HttpResponseForbidden("You are not assigned to this agent's program.")

    note = (request.POST.get("note") or "").strip()
    update_fields = ["scheduler_note"]
    leave_req.scheduler_note = note
    if not leave_req.scheduler_reviewer_id:
        leave_req.scheduler_reviewer = request.user
        update_fields.append("scheduler_reviewer")
    leave_req.save(update_fields=update_fields)

    log_hr_action(
        request,
        action="update_leave_comment",
        target_username=leave_req.user.username,
        target_role="leave_request",
        details=f"Scheduler updated comment on leave #{leave_req.id} (status={leave_req.status}).",
    )

    if _is_json_request(request):
        return JsonResponse(
            {
                "ok": True,
                "leave_id": leave_req.id,
                "scheduler_note": leave_req.scheduler_note,
                "status": leave_req.status,
            }
        )

    messages.success(request, f"Updated Scheduler comment for {leave_req.user.username}.")
    return redirect_to_dashboard_tab(request, "scheduler_dashboard", default_tab="approved")


def register(request):
    if request.user.is_authenticated:
        return redirect(_role_dashboard_url_name(request.user))
    form = RegisterForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Account created. You can now log in.")
        return redirect("login")
    return render(request, "leave/register.html", {"form": form})


@role_required("team_leader")
def team_leader_dashboard(request):
    agent_profiles = filter_agent_profiles_for_user(request.user)
    agents_summary = [build_agent_leave_summary(p) for p in agent_profiles]
    assigned = get_assigned_programs(request.user)
    pending_qs = _order_pending_chronologically(
        LeaveRequest.objects.filter(user__profile__role="agent", status__in=["pending", "ops_approved"]).select_related("user", "ops_reviewer", "scheduler_reviewer", "attachment")
    )
    approved_qs = LeaveRequest.objects.filter(user__profile__role="agent", status="approved").select_related("user", "ops_reviewer", "scheduler_reviewer", "attachment").order_by("-start_date")
    history_qs = LeaveRequest.objects.filter(user__profile__role="agent", status__in=["approved", "rejected"]).select_related("user", "ops_reviewer", "scheduler_reviewer", "attachment").order_by("-start_date", "-id")
    if assigned is not None:
        pending_qs = pending_qs.filter(_program_q(assigned))
        approved_qs = approved_qs.filter(_program_q(assigned))
        history_qs = history_qs.filter(_program_q(assigned))

    pending_requests = [_attach_shared_comments(r) for r in pending_qs]
    approved_requests = [_attach_shared_comments(r) for r in approved_qs]
    leave_history = [_attach_shared_comments(r) for r in history_qs]

    scoped_agents_qs = User.objects.filter(id__in=agent_profiles.values_list("user_id", flat=True)).order_by("username")
    manual_draft = _pop_form_draft(request, "tl_manual_leave")
    manual_form = (
        ManualLeaveForm(manual_draft, agent_queryset=scoped_agents_qs)
        if manual_draft is not None
        else ManualLeaveForm(agent_queryset=scoped_agents_qs)
    )

    profile = _get_or_create_profile(request.user)
    my_leave_requests = list(
        LeaveRequest.objects.filter(user=request.user)
        .exclude(status="cancelled")
        .select_related("ops_reviewer", "scheduler_reviewer", "attachment")
        .order_by("-created_at")
    )
    for req in my_leave_requests:
        _attach_shared_comments(req)

    _, my_balances = _balance_cards(profile, LeaveRequest.objects.filter(user=request.user).exclude(status="cancelled"))
    pending_supervised = list(
        _order_pending_chronologically(
            LeaveRequest.objects.filter(status="pending", user__profile__leave_supervisor=request.user)
            .select_related("user", "user__profile", "ops_reviewer", "scheduler_reviewer", "attachment")
        )
    )
    for req in pending_supervised:
        _attach_shared_comments(req)

    notifications = list(Notification.objects.filter(recipient=request.user, is_read=False)[:15])

    tl_booking_draft = _pop_form_draft(request, "tl_booking")
    tl_booking_form = (
        TeamLeaderBookLeaveForm(tl_booking_draft, agent_queryset=scoped_agents_qs, actor=request.user)
        if tl_booking_draft is not None
        else TeamLeaderBookLeaveForm(agent_queryset=scoped_agents_qs, actor=request.user)
    )
    tl_self_draft = _pop_form_draft(request, "tl_self_leave")
    tl_self_form = (
        TeamLeaderSelfLeaveForm(tl_self_draft, user=request.user, profile=profile)
        if tl_self_draft is not None
        else TeamLeaderSelfLeaveForm(user=request.user, profile=profile)
    )

    return render(
        request,
        "leave/tl_dashboard.html",
        {
            "manual_form": manual_form,
            "agents_summary": agents_summary,
            "pending_requests": pending_requests,
            "approved_requests": approved_requests,
            "leave_history": leave_history,
            "assigned_programs": assigned,
            "profile": profile,
            "caps": _build_leave_caps(request.user),
            "tl_booking_form": tl_booking_form,
            "tl_self_form": tl_self_form,
            "my_leave_requests": my_leave_requests,
            "my_balances": my_balances,
            "pending_supervised": pending_supervised,
            "notifications": notifications,
            "unread_notifications_count": len(notifications),
        },
    )


@role_required("team_leader")
@require_POST
def tl_book_own_leave(request):
    return book_own_leave(request)


@role_required("team_leader", "ops_manager")
@require_POST
def add_manual_leave(request):
    role = get_user_role(request.user)
    draft_key = "tl_manual_leave" if role == "team_leader" else "ops_manual_leave"
    if role == "ops_manager" and _is_read_only_ops_user(request.user):
        _stash_form_draft(request, draft_key, request.POST)
        messages.error(request, "Read-only mode: cannot manually add leave while assigned to All Programs.")
        return redirect_to_dashboard_tab(request, "ops_dashboard", "pending")
    redirect_target = "tl_dashboard" if role == "team_leader" else "ops_dashboard"
    role_label = "TL" if role == "team_leader" else "OM"
    scoped_profiles = filter_agent_profiles_for_user(request.user)
    scoped_agents_qs = User.objects.filter(id__in=scoped_profiles.values_list("user_id", flat=True)).order_by("username")

    form = ManualLeaveForm(request.POST, agent_queryset=scoped_agents_qs)
    if not form.is_valid():
        return _redirect_errors(request, form, redirect_target, default_tab="manual", draft_key=draft_key)

    agent = form.cleaned_data["agent"]
    if not user_can_manage_agent(request.user, agent):
        _stash_form_draft(request, draft_key, request.POST)
        messages.error(request, f"You are not assigned to {agent.username}'s program.")
        return redirect_to_dashboard_tab(request, redirect_target, "manual")

    leave_type = form.cleaned_data["leave_type"]
    start_date = form.cleaned_data["start_date"]
    end_date = form.cleaned_data["end_date"]
    days = form.cleaned_data["days"]

    if not _acquire_submission_lock(
        actor_id=request.user.id,
        action="add_manual_leave",
        target_user_id=agent.id,
        leave_type=leave_type,
        start_date=start_date,
        end_date=end_date,
        days=days,
    ):
        _stash_form_draft(request, draft_key, request.POST)
        messages.warning(request, "Duplicate manual leave submission ignored. Please wait a moment before retrying.")
        return redirect_to_dashboard_tab(request, redirect_target, "manual")

    raw_note = form.cleaned_data["note"].strip()
    with transaction.atomic():
        manual_req = LeaveRequest.objects.create(
            user=agent,
            leave_type=leave_type,
            start_date=start_date,
            end_date=end_date,
            days=days,
            status="approved",
            ops_reviewer=request.user,
            ops_reviewed_at=timezone.now(),
            ops_note=f"[Manual {role_label} Entry] {raw_note}" if raw_note else f"[Manual {role_label} Entry]",
        )
    _clear_form_draft(request, draft_key)
    notify_user(agent, f"A {days}-day {dict(LeaveRequest.LEAVE_TYPE_CHOICES).get(leave_type, leave_type)} ({start_date} – {end_date}) was manually added and approved by {request.user.username}.")
    notify_manual_leave_emails(request, manual_req, added_by=request.user, actor_role=role_label, note=raw_note)
    messages.success(request, f"Added {days} approved leave day(s) for {agent.username}.")
    return redirect_to_dashboard_tab(request, redirect_target, "manual")


@role_required("team_leader")
@require_POST
def tl_book_agent_leave(request):
    scoped_profiles = filter_agent_profiles_for_user(request.user)
    scoped_agents_qs = User.objects.filter(id__in=scoped_profiles.values_list("user_id", flat=True)).order_by("username")
    form = TeamLeaderBookLeaveForm(request.POST, request.FILES, agent_queryset=scoped_agents_qs, actor=request.user)
    if not form.is_valid():
        return _redirect_errors(request, form, "tl_dashboard", default_tab="booking", draft_key="tl_booking")

    agent = form.cleaned_data["agent"]
    if not user_can_manage_agent(request.user, agent):
        _stash_form_draft(request, "tl_booking", request.POST)
        messages.error(request, f"You are not assigned to {agent.username}'s program.")
        return redirect_to_dashboard_tab(request, "tl_dashboard", "booking")

    leave_type = form.cleaned_data["leave_type"]
    start_date = form.cleaned_data["start_date"]
    end_date = form.cleaned_data["end_date"]
    days = form.cleaned_data["days"]

    if not _acquire_submission_lock(
        actor_id=request.user.id,
        action="tl_book_agent_leave",
        target_user_id=agent.id,
        leave_type=leave_type,
        start_date=start_date,
        end_date=end_date,
        days=days,
    ):
        _stash_form_draft(request, "tl_booking", request.POST)
        messages.warning(request, "Duplicate leave submission ignored. Please wait a moment before retrying.")
        return redirect_to_dashboard_tab(request, "tl_dashboard", "booking")

    tl_tag = f"[Booked by TL: {request.user.username}]"
    raw_comment = (form.cleaned_data.get("agent_comment") or "").strip()
    with transaction.atomic():
        booked_req = LeaveRequest.objects.create(
            user=agent,
            leave_type=leave_type,
            start_date=start_date,
            end_date=end_date,
            days=days,
            agent_comment=f"{tl_tag} {raw_comment}".strip() if raw_comment else tl_tag,
            status="pending",
        )
        _save_leave_attachment(request, booked_req, form.cleaned_data.get("attachment"), actor=request.user)
    _clear_form_draft(request, "tl_booking")
    notify_ops_managers_for_agent(agent, f"TL {request.user.username} booked {booked_req.get_leave_type_display()} for {agent.username} ({booked_req.start_date} – {booked_req.end_date}, {booked_req.days}d) awaiting Ops review.")
    notify_leave_booked_emails(request, booked_req, booked_by=request.user)
    messages.success(request, f"Submitted leave request for {agent.username}. Sent to Operations Manager for approval.")
    return redirect_to_dashboard_tab(request, "tl_dashboard", "booking")


# --- HR & Validation Helpers ---

def _create_agent_record(username, agent_id, agent_name, program, hire_date, site="", email=""):
    name_parts = agent_name.strip().split(None, 1)
    with transaction.atomic():
        user = User(username=username.strip().lower(), first_name=name_parts[0] if name_parts else "", last_name=name_parts[1] if len(name_parts) > 1 else "", email=(email or "").strip().lower())
        user.set_password("Ubiquity2027")
        user.save()
        Profile.objects.create(
            user=user,
            agent_id=agent_id.strip(),
            full_name=agent_name.strip(),
            program=program.strip(),
            site=site.strip(),
            hire_date=hire_date,
            role="agent",
            role_obj=_get_role_obj("agent"),
            must_change_password=True,
        )
    return user


def _parse_flexible_date(date_str):
    cleaned = date_str.strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unrecognized date '{date_str}' (use YYYY-MM-DD or DD/MM/YYYY).")


def _normalize_and_validate_username(raw_username, row_prefix=""):
    username = (raw_username or "").strip().lower()
    if not username or " " in username or re.search(r"\d", username):
        raise ValueError(f"{row_prefix}Invalid username '{username}'.")
    return username


def _normalize_and_validate_full_name(raw_name, row_prefix=""):
    collapsed = " ".join((raw_name or "").strip().split())
    if not collapsed or re.search(r"\d", collapsed):
        raise ValueError(f"{row_prefix}Invalid full name '{collapsed}'.")
    return re.sub(r"(^|[\s\-'])([a-z])", lambda m: m.group(1) + m.group(2).upper(), collapsed.lower())


def _normalize_and_validate_program(raw_program, row_prefix=""):
    program = " ".join((raw_program or "").strip().split())
    if not program or not re.search(r"[A-Za-z]", program):
        raise ValueError(f"{row_prefix}Invalid program '{program}'.")
    return program


def _validate_csv_email(raw_email, row_prefix=""):
    email = (raw_email or "").strip().lower()
    if not email:
        raise ValueError(f"{row_prefix}Email is required.")
    try:
        _email_validator(email)
    except ValidationError:
        raise ValueError(f"{row_prefix}Invalid email '{email}'.")
    return email


def _merge_programs(raw_programs):
    seen, merged = set(), []
    for prog in [p.strip() for p in (raw_programs or "").split(",") if p.strip()]:
        if prog.lower() not in seen:
            seen.add(prog.lower())
            merged.append(prog)
    return merged


@role_required("hr", "hr_head")
def hr_dashboard(request):
    agents = (
        Profile.objects.filter(Q(role="agent") | Q(role_obj__slug="agent"))
        .exclude(user__is_superuser=True)
        .select_related("user", "role_obj")
        .order_by("-id")
    )
    available_programs = list(agents.exclude(program__isnull=True).exclude(program="").values_list("program", flat=True).distinct().order_by("program"))
    available_sites = list(agents.exclude(site__isnull=True).exclude(site="").values_list("site", flat=True).distinct().order_by("site"))
    try:
        available_program_objects = list(Program.objects.filter(is_active=True).order_by("name"))
    except (OperationalError, ProgrammingError):
        available_program_objects = []

    can_manage_hr = can_manage_hr_accounts(request.user)
    staff_roles = [r for r in STAFF_EDITABLE_ROLES if r != "hr" or can_manage_hr]
    managers_and_leads = (
        Profile.objects.filter(Q(role__in=staff_roles) | Q(role_obj__slug__in=staff_roles))
        .exclude(user__is_superuser=True)
        .select_related("user", "role_obj", "leave_supervisor")
        .prefetch_related("assigned_programs")
        .distinct()
        .order_by("role", "user__username")
    )

    try:
        active_supervisors = list(LeaveSupervisor.objects.filter(is_active=True, user__is_active=True).select_related("user", "user__profile").order_by("user__username"))
        supervisor_choices = [e.user for e in active_supervisors]
        eligible_supervisor_users = (
            User.objects.filter(is_active=True)
            .filter(Q(profile__role__in=staff_roles) | Q(profile__role_obj__slug__in=staff_roles))
            .exclude(profile__role="agent")
            .exclude(profile__role_obj__slug="agent")
            .exclude(id__in=[e.user_id for e in active_supervisors])
            .select_related("profile", "profile__role_obj")
            .order_by("username")
        )
    except (OperationalError, ProgrammingError):
        active_supervisors = []
        supervisor_choices = list(User.objects.filter(is_active=True).order_by("username"))
        eligible_supervisor_users = User.objects.none()

    dismissed_hr_ids = _dismissed_leave_ids(request.user, HR_HISTORY_SCOPE)
    base_history_qs = (
        LeaveRequest.objects.filter(status__in=["pending", "ops_approved", "approved", "rejected"])
        .exclude(id__in=dismissed_hr_ids)
        .select_related(
            "user",
            "user__profile",
            "ops_reviewer",
            "ops_reviewer__profile",
            "scheduler_reviewer",
            "attachment",
        )
        .order_by("-created_at", "-id")
    )
    filtered_history_qs, history_range, history_start_date, history_end_date = (
        _filter_hr_leave_history_queryset(request, base_history_qs)
    )
    leave_history_rows = list(filtered_history_qs)
    tl_user_map = _build_tl_user_map(leave_history_rows)
    leave_history = [
        _prepare_history_row(_attach_shared_comments(r), tl_user_map=tl_user_map)
        for r in leave_history_rows
    ]

    audit_qs, log_range, log_start_date, log_end_date = _filter_audit_logs_queryset(request)
    hr_audit_logs = audit_qs[:100] if can_manage_hr else HRAuditLog.objects.none()

    return render(
        request,
        "leave/hr_dashboard.html",
        {
            "single_form": SingleAgentUploadForm(),
            "bulk_form": BulkAgentUploadForm(),
            "agents": agents,
            "total_agents": agents.count(),
            "programs_count": len(available_program_objects) or len(available_programs),
            "available_programs": available_programs,
            "available_program_objects": available_program_objects,
            "available_sites": available_sites,
            "managers_and_leads": managers_and_leads,
            "leave_history": leave_history,
            "history_range": history_range,
            "history_start_date": history_start_date,
            "history_end_date": history_end_date,
            "can_manage_hr_accounts": can_manage_hr,
            "staff_form": ManualStaffCreateForm(),
            "profile": _get_or_create_profile(request.user),
            "hr_audit_logs": hr_audit_logs,
            "audit_log_range": log_range,
            "audit_start_date": log_start_date,
            "audit_end_date": log_end_date,
            "active_supervisors": active_supervisors,
            "supervisor_choices": supervisor_choices,
            "eligible_supervisor_users": eligible_supervisor_users,
        },
    )


@role_required("hr", "hr_head")
@require_POST
def hr_clear_leave_history(request):
    dismissed_hr_ids = _dismissed_leave_ids(request.user, HR_HISTORY_SCOPE)
    base_qs = LeaveRequest.objects.filter(
        status__in=["pending", "ops_approved", "approved", "rejected"]
    ).exclude(id__in=dismissed_hr_ids)
    filtered_qs, history_range, history_start_date, history_end_date = (
        _filter_hr_leave_history_queryset(request, base_qs)
    )
    candidate_ids = list(filtered_qs.values_list("id", flat=True))
    cleared_count = _dismiss_leaves_for_dashboard(request.user, candidate_ids, HR_HISTORY_SCOPE)

    log_hr_action(
        request,
        action="clear_leave_history",
        target_username="",
        target_role="hr",
        details=(
            f"HR cleared {cleared_count} leave history record(s) from HR dashboard view "
            f"(range={history_range}, start={history_start_date or '-'}, "
            f"end={history_end_date or '-'}, database records kept)."
        ),
    )
    messages.success(
        request,
        f"Cleared {cleared_count} leave history record(s) from your dashboard. Database records were kept.",
    )
    return redirect_to_dashboard_tab(request, "hr_dashboard", "history")


@role_required("hr_head")
def export_hr_audit_logs_csv(request):
    audit_qs, _, _, _ = _filter_audit_logs_queryset(request)
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="hr_audit_logs.csv"'
    writer = csv.writer(response)
    writer.writerow(["timestamp", "actor", "action", "target_username", "target_role", "details"])
    for log in audit_qs:
        writer.writerow([
            log.created_at.isoformat() if log.created_at else "",
            log.actor_display or (log.actor.username if log.actor else ""),
            log.action,
            log.target_username,
            log.target_role,
            log.details,
        ])
    return response


@role_required("hr_head")
@require_POST
def clear_hr_audit_logs(request):
    deleted_count, _ = HRAuditLog.objects.all().delete()
    log_hr_action(
        request,
        action="clear_audit_logs",
        target_username="",
        target_role="hr_head",
        details=f"Cleared {deleted_count} HR audit log entry/entries.",
    )
    messages.success(request, f"Cleared {deleted_count} HR audit log entry/entries.")
    return redirect_to_dashboard_tab(request, "hr_dashboard", "onboarding")


@role_required("hr", "hr_head")
@require_POST
def hr_add_program(request):
    raw_name = " ".join((request.POST.get("name") or "").strip().split())
    if not raw_name or not re.search(r"[A-Za-z]", raw_name):
        messages.error(request, "Program name is required and must contain letters.")
        return redirect_to_dashboard_tab(request, "hr_dashboard", "onboarding")

    existing = Program.objects.filter(name__iexact=raw_name).first()
    if existing:
        if not existing.is_active:
            existing.is_active = True
            existing.save(update_fields=["is_active"])
            log_hr_action(request, "add_program", existing.name, "program", f"Reactivated program '{existing.name}'.")
            messages.success(request, f"Reactivated program '{existing.name}'.")
        else:
            messages.info(request, f"Program '{existing.name}' already exists.")
        return redirect_to_dashboard_tab(request, "hr_dashboard", "onboarding")

    prog = Program.objects.create(name=raw_name, is_active=True)
    log_hr_action(request, "add_program", prog.name, "program", f"Added new program '{prog.name}'.")
    messages.success(request, f"Added program '{prog.name}'.")
    return redirect_to_dashboard_tab(request, "hr_dashboard", "onboarding")


@role_required("hr", "hr_head")
@require_POST
def hr_delete_program(request, program_id):
    prog = get_object_or_404(Program, id=program_id)
    prog_name = prog.name

    with transaction.atomic():
        prog.assigned_profiles.clear()
        prog.is_active = False
        prog.save(update_fields=["is_active"])

    log_hr_action(
        request,
        action="delete_program",
        target_username=prog_name,
        target_role="program",
        details=f"Removed/deactivated program '{prog_name}'.",
    )
    messages.success(request, f"Removed program '{prog_name}'.")
    return redirect_to_dashboard_tab(request, "hr_dashboard", "onboarding")


@role_required("hr", "hr_head")
@require_POST
def hr_assign_programs(request):
    staff_profile = get_object_or_404(
        Profile,
        Q(role__in=STAFF_EDITABLE_ROLES) | Q(role_obj__slug__in=STAFF_EDITABLE_ROLES),
        id=request.POST.get("profile_id"),
    )
    if get_user_role(staff_profile.user) == "hr" and not can_manage_hr_accounts(request.user):
        return HttpResponseForbidden("Only the HR Head can modify HR accounts.")

    selected_ids = [int(x) for x in request.POST.getlist("assigned_programs") if x.isdigit()]
    selected_names = list(
        Program.objects.filter(id__in=selected_ids, is_active=True).values_list("name", flat=True)
    )
    extra_names = _merge_programs(
        ",".join(
            [p.strip() for p in request.POST.getlist("program_checks") if p.strip()]
            + [request.POST.get("selected_program") or "", request.POST.get("custom_programs") or ""]
        )
    )
    merged = _merge_programs(",".join(selected_names + extra_names))
    final_names = _sync_profile_programs(staff_profile, merged, program_ids=selected_ids)
    log_hr_action(
        request,
        "assign_programs",
        staff_profile.user.username,
        get_user_role(staff_profile.user) or staff_profile.role,
        f"Assigned programs: {', '.join(final_names) if final_names else 'All Programs'}.",
    )
    messages.success(request, f"Updated {staff_profile.user.username} programs.")
    return redirect_to_dashboard_tab(request, "hr_dashboard", "assign-programs")


@role_required("hr", "hr_head")
@require_POST
def hr_add_single_agent(request):
    form = SingleAgentUploadForm(request.POST)
    if form.is_valid():
        _create_agent_record(**form.cleaned_data)
        log_hr_action(request, "onboard_agent", form.cleaned_data["username"].strip().lower(), "agent", f"Agent ID: {form.cleaned_data['agent_id']}, Program: {form.cleaned_data['program']}")
        messages.success(request, f"Agent '{form.cleaned_data['agent_name']}' added (temp password: 'Ubiquity2027').")
        return redirect_to_dashboard_tab(request, "hr_dashboard", "onboarding")
    return _redirect_errors(request, form, "hr_dashboard", default_tab="onboarding")


@role_required("hr", "hr_head")
def hr_bulk_upload_agents(request):
    form = BulkAgentUploadForm(request.POST, request.FILES)
    if not form.is_valid():
        return _redirect_errors(request, form, "hr_dashboard", default_tab="onboarding")

    selected_program = (form.cleaned_data.get("program") or "").strip()
    csv_file = form.cleaned_data["csv_file"]
    try:
        decoded = csv_file.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        decoded = csv_file.read().decode("latin-1")

    reader = csv.DictReader(io.StringIO(decoded))
    if not reader.fieldnames:
        messages.error(request, "The uploaded CSV file is empty.")
        return redirect_to_dashboard_tab(request, "hr_dashboard", "onboarding")

    header_map = {h.strip().lower().replace(" ", "_"): h for h in reader.fieldnames if h}
    required_cols = {"username", "agent_id", "agent_name", "email", "hire_date"}
    if missing := (required_cols - set(header_map.keys())):
        messages.error(request, f"CSV is missing required columns: {', '.join(sorted(missing))}.")
        return redirect_to_dashboard_tab(request, "hr_dashboard", "onboarding")

    seen_usernames = set()
    seen_agent_ids = set()
    seen_emails = set()

    created_count, row_errors = 0, []
    for idx, row in enumerate(reader, start=2):
        vals = {k: (row.get(header_map[k]) or "").strip() for k in required_cols}
        site = (row.get(header_map["site"]) or "").strip() if "site" in header_map else ""
        if not any(vals.values()) and not site:
            continue
        if not all(vals.values()):
            row_errors.append(f"Row {idx}: Missing one or more required fields.")
            continue

        prefix = f"Row {idx}: "
        try:
            username = _normalize_and_validate_username(vals["username"], prefix)
            agent_name = _normalize_and_validate_full_name(vals["agent_name"], prefix)
            program = _normalize_and_validate_program(selected_program, prefix)
            email = _validate_csv_email(vals["email"], prefix)
            parsed_date = _parse_flexible_date(vals["hire_date"])
            if parsed_date > date.today():
                raise ValueError("Hire date cannot be in the future.")
        except ValueError as exc:
            row_errors.append(str(exc))
            continue

        agent_id_norm = vals["agent_id"].strip().lower()
        duplicates = []
        if User.objects.filter(username__iexact=username).exists() or username in seen_usernames:
            duplicates.append(f"username '{username}'")
        if Profile.objects.filter(agent_id__iexact=vals["agent_id"]).exists() or agent_id_norm in seen_agent_ids:
            duplicates.append(f"agent ID '{vals['agent_id'].strip()}'")
        if User.objects.filter(email__iexact=email).exists() or email in seen_emails:
            duplicates.append(f"email '{email}'")

        if duplicates:
            row_errors.append(f"Row {idx}: Duplicate {', '.join(duplicates)} (skipped).")
            continue

        _create_agent_record(username, vals["agent_id"], agent_name, program, parsed_date, site, email)
        seen_usernames.add(username)
        seen_agent_ids.add(agent_id_norm)
        seen_emails.add(email)
        created_count += 1

    if created_count:
        log_hr_action(request, "bulk_upload", csv_file.name, "agent", f"Imported {created_count} agent record(s) under program '{selected_program}'.")
        messages.success(request, f"Successfully uploaded {created_count} agent(s).")
    for err in row_errors[:8]:
        messages.error(request, err)
    if len(row_errors) > 8:
        messages.error(request, f"...and {len(row_errors) - 8} additional row issues.")
    return redirect_to_dashboard_tab(request, "hr_dashboard", "onboarding")


@role_required("hr", "hr_head")
def hr_download_csv_template(request):
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="agent_bulk_upload_template.csv"'
    writer = csv.writer(response)
    writer.writerow(["username", "agent_id", "agent_name", "email", "site", "hire_date"])
    writer.writerow(["kwame.boateng", "UBQ-1001", "Kwame Boateng", "kwame.boateng@example.com", "Accra", "2026-06-15"])
    return response


@capability_required("export_approved_leaves", allow_superuser=True, redirect_to_own=False)
def export_approved_leaves_csv(request):
    role = get_user_role(request.user)
    qs = LeaveRequest.objects.filter(status="approved").select_related("user", "user__profile", "ops_reviewer", "scheduler_reviewer").order_by("-start_date", "user__username")
    if role not in {"hr", "hr_head"} and not user_has_permission(request.user, "view_hr_dashboard"):
        if (assigned := get_assigned_programs(request.user)) is not None:
            qs = qs.filter(_program_q(assigned))

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="approved_agent_leaves.csv"'
    writer = csv.writer(response)
    writer.writerow(["agent_id", "username", "agent_name", "program", "leave_type", "start_date", "end_date", "days", "ops_reviewer", "scheduler_reviewer", "ops_note", "scheduler_note"])
    for leave in qs:
        p = getattr(leave.user, "profile", None)
        writer.writerow([p.agent_id if p else "", leave.user.username, (p.full_name if p and p.full_name else "") or leave.user.get_full_name() or leave.user.username, p.program if p else "", leave.get_leave_type_display(), leave.start_date.isoformat(), leave.end_date.isoformat(), leave.days, leave.ops_reviewer.username if leave.ops_reviewer else "", leave.scheduler_reviewer.username if leave.scheduler_reviewer else "", leave.ops_note or "", leave.scheduler_note or ""])
    return response


@role_required("hr", "hr_head")
@require_POST
def hr_edit_agent(request, profile_id):
    agent_profile = get_object_or_404(
        Profile,
        Q(role="agent") | Q(role_obj__slug="agent"),
        id=profile_id,
    )
    agent_name = (request.POST.get("agent_name") or "").strip()
    agent_id = (request.POST.get("agent_id") or "").strip()
    email = (request.POST.get("email") or "").strip().lower()
    program = (request.POST.get("program") or "").strip()
    hire_date_raw = (request.POST.get("hire_date") or "").strip()

    if not all([agent_name, agent_id, email, program, hire_date_raw]):
        messages.error(request, "All agent fields are required.")
        return redirect_to_dashboard_tab(request, "hr_dashboard", "agent-list")
    try:
        _email_validator(email)
        parsed_date = _parse_flexible_date(hire_date_raw)
        if parsed_date > date.today():
            raise ValueError("Hire date cannot be in the future.")
    except (ValidationError, ValueError) as exc:
        messages.error(request, str(exc))
        return redirect_to_dashboard_tab(request, "hr_dashboard", "agent-list")

    if User.objects.filter(email__iexact=email).exclude(id=agent_profile.user_id).exists() or Profile.objects.filter(agent_id__iexact=agent_id).exclude(id=agent_profile.id).exists():
        messages.error(request, "Email or Agent ID is already used by another account.")
        return redirect_to_dashboard_tab(request, "hr_dashboard", "agent-list")

    name_parts = agent_name.split(None, 1)
    with transaction.atomic():
        agent_profile.user.first_name = name_parts[0] if name_parts else ""
        agent_profile.user.last_name = name_parts[1] if len(name_parts) > 1 else ""
        agent_profile.user.email = email
        agent_profile.user.save(update_fields=["first_name", "last_name", "email"])
        agent_profile.full_name, agent_profile.agent_id, agent_profile.program, agent_profile.hire_date = agent_name, agent_id, program, parsed_date
        agent_profile.save(update_fields=["full_name", "agent_id", "program", "hire_date"])
        log_hr_action(request, "edit_agent", agent_profile.user.username, "agent", f"Name: {agent_name}, ID: {agent_id}, Email: {email}, Program: {program}, Hire Date: {parsed_date}")

    messages.success(request, f"Updated details for '{agent_name}' ({agent_id}).")
    return redirect_to_dashboard_tab(request, "hr_dashboard", "agent-list")


@role_required("hr", "hr_head")
@require_POST
def hr_add_staff(request):
    form = ManualStaffCreateForm(request.POST)
    if not form.is_valid():
        return _redirect_errors(request, form, "hr_dashboard", default_tab="onboarding")

    role = form.cleaned_data["role"]
    if role in {"hr", "hr_head"} and not can_manage_hr_accounts(request.user):
        messages.error(request, "Only the HR Head can create HR or HR Head accounts.")
        return redirect_to_dashboard_tab(request, "hr_dashboard", "onboarding")

    username = form.cleaned_data["username"].strip().lower()
    full_name = form.cleaned_data["full_name"].strip()
    email = form.cleaned_data["email"].strip().lower()
    hire_date = form.cleaned_data.get("hire_date") or timezone.localdate()
    supervisor = form.cleaned_data.get("leave_supervisor")
    selected_program_objs = list(form.cleaned_data.get("assigned_programs") or [])
    merged_programs = _merge_programs(
        ",".join([p.name for p in selected_program_objs] + [form.cleaned_data.get("programs") or ""])
    )
    name_parts = full_name.split(None, 1)
    role_obj = _get_role_obj(role)

    with transaction.atomic():
        user = User(username=username, first_name=name_parts[0] if name_parts else "", last_name=name_parts[1] if len(name_parts) > 1 else "", email=email)
        user.set_password("Ubiquity2027")
        user.save()
        profile = Profile.objects.create(
            user=user,
            full_name=full_name,
            hire_date=hire_date,
            role=role,
            role_obj=role_obj,
            programs=", ".join(merged_programs),
            leave_supervisor=supervisor,
            must_change_password=True,
        )
        _sync_profile_programs(profile, merged_programs, program_ids=[p.id for p in selected_program_objs])
        log_hr_action(request, "add_staff", username, role, f"Name: {full_name}, Email: {email}, Supervisor: {supervisor.username if supervisor else 'None'}.")

    role_label = role_obj.name if role_obj else dict(ManualStaffCreateForm._get_role_choices()).get(role, role)
    messages.success(request, f"Created {role_label} '{full_name}' (temp password: 'Ubiquity2027').")
    return redirect_to_dashboard_tab(request, "hr_dashboard", "onboarding")


@role_required("hr", "hr_head")
@require_POST
def hr_delete_user(request, user_id):
    target_user = get_object_or_404(User, id=user_id)
    if _is_protected_admin_account(target_user):
        messages.error(request, "Superuser accounts cannot be deleted by HR.")
        return redirect_to_dashboard_tab(request, "hr_dashboard", "agent-list")
    if target_user.id == request.user.id:
        messages.error(request, "You cannot delete your own account.")
        return redirect_to_dashboard_tab(request, "hr_dashboard", "agent-list")
    target_role = get_user_role(target_user)
    allowed = (
        {"agent", *STAFF_EDITABLE_ROLES}
        if can_manage_hr_accounts(request.user)
        else {"agent", "ops_manager", *OPS_READ_ONLY_ROLES, "scheduler", "team_leader", *SUPPORT_STAFF_ROLES}
    )
    if target_role not in allowed:
        messages.error(request, "You do not have permission to delete this account.")
        return redirect_to_dashboard_tab(request, "hr_dashboard", "agent-list")
    username = target_user.username
    with transaction.atomic():
        target_user.delete()
    log_hr_action(request, "delete_user", username, target_role or "unknown", f"Deleted account '{username}'.")
    messages.success(request, f"Deleted account '{username}'.")
    return redirect_to_dashboard_tab(request, "hr_dashboard", "agent-list")


@role_required("hr", "hr_head")
@require_POST
def hr_manage_user_status(request, user_id):
    target_user = get_object_or_404(User, id=user_id)
    if _is_protected_admin_account(target_user):
        messages.error(request, "Superuser accounts cannot be modified or deleted by HR.")
        return redirect_to_dashboard_tab(request, "hr_dashboard", "agent-list")
    if target_user.id == request.user.id:
        messages.error(request, "You cannot modify or delete your own account.")
        return redirect_to_dashboard_tab(request, "hr_dashboard", "agent-list")
    target_role = get_user_role(target_user)
    allowed = (
        {"agent", *STAFF_EDITABLE_ROLES}
        if can_manage_hr_accounts(request.user)
        else {"agent", "ops_manager", *OPS_READ_ONLY_ROLES, "scheduler", "team_leader", *SUPPORT_STAFF_ROLES}
    )
    if target_role not in allowed:
        messages.error(request, "You do not have permission to manage this account.")
        return redirect_to_dashboard_tab(request, "hr_dashboard", "agent-list")

    action = (request.POST.get("action") or "").strip().lower()
    username = target_user.username
    if action in ("deactivate", "activate"):
        target_user.is_active = action == "activate"
        target_user.save(update_fields=["is_active"])
        messages.success(request, f"{'Reactivated' if target_user.is_active else 'Deactivated'} '{username}'.")
    elif action == "delete":
        with transaction.atomic():
            target_user.delete()
        messages.success(request, f"Permanently deleted '{username}'.")
    else:
        messages.error(request, "Invalid account action selected.")
        return redirect_to_dashboard_tab(request, "hr_dashboard", "agent-list")

    log_hr_action(request, "manage_user_status", username, target_role or "unknown", f"Action: {action}.")
    return redirect_to_dashboard_tab(request, "hr_dashboard", "agent-list")


@role_required("hr", "hr_head")
@require_POST
def hr_assign_supervisor(request):
    staff_profile = get_object_or_404(
        Profile,
        Q(role__in=STAFF_EDITABLE_ROLES) | Q(role_obj__slug__in=STAFF_EDITABLE_ROLES),
        id=request.POST.get("profile_id"),
    )
    if get_user_role(staff_profile.user) == "hr" and not can_manage_hr_accounts(request.user):
        return HttpResponseForbidden("Only the HR Head can modify HR accounts.")
    supervisor_id = (request.POST.get("leave_supervisor_id") or "").strip()
    supervisor = get_object_or_404(User, id=supervisor_id, is_active=True) if supervisor_id else None
    if supervisor and supervisor.id == staff_profile.user_id:
        messages.error(request, "A user cannot be assigned as their own leave supervisor.")
        return redirect_to_dashboard_tab(request, "hr_dashboard", "assign-programs")
    staff_profile.leave_supervisor = supervisor
    staff_profile.save(update_fields=["leave_supervisor"])
    log_hr_action(request, "manage_supervisors", staff_profile.user.username, get_user_role(staff_profile.user) or staff_profile.role, f"Assigned leave supervisor: {supervisor.username if supervisor else 'None'}.")
    messages.success(request, f"Updated leave supervisor for {staff_profile.user.username}.")
    return redirect_to_dashboard_tab(request, "hr_dashboard", "assign-programs")


@role_required("hr", "hr_head")
@require_POST
def hr_add_supervisor(request):
    target_user = get_object_or_404(User, id=(request.POST.get("user_id") or "").strip(), is_active=True)
    notes = (request.POST.get("notes") or "").strip()
    entry, created = LeaveSupervisor.objects.get_or_create(user=target_user, defaults={"notes": notes, "is_active": True, "added_by": request.user})
    if not created:
        entry.is_active, entry.added_by = True, request.user
        if notes:
            entry.notes = notes
        entry.save(update_fields=["is_active", "notes", "added_by"])
    log_hr_action(request, "manage_supervisors", target_user.username, get_user_role(target_user) or "supervisor", f"Added @{target_user.username} to supervisor list.")
    messages.success(request, f"Added @{target_user.username} to the leave supervisor list.")
    return redirect_to_dashboard_tab(request, "hr_dashboard", "assign-programs")


@role_required("hr", "hr_head")
@require_POST
def hr_remove_supervisor(request, supervisor_id):
    entry = get_object_or_404(LeaveSupervisor, id=supervisor_id)
    username = entry.user.username
    entry.is_active = False
    entry.save(update_fields=["is_active"])
    Profile.objects.filter(leave_supervisor=entry.user).update(leave_supervisor=None)
    log_hr_action(request, "manage_supervisors", username, "supervisor", f"Removed @{username} from active supervisor list.")
    messages.info(request, f"Removed @{username} from the active supervisor list.")
    return redirect_to_dashboard_tab(request, "hr_dashboard", "assign-programs")


@role_required("hr", "hr_head")
@require_POST
def hr_reset_security_questions(request, user_id):
    target_user = get_object_or_404(User, id=user_id)
    if _is_protected_admin_account(target_user):
        messages.error(request, "Superuser accounts cannot be modified or reset by HR.")
        return redirect_to_dashboard_tab(request, "hr_dashboard", "agent-list")
    if target_user.id == request.user.id:
        messages.error(request, "You cannot reset your own security questions here.")
        return redirect_to_dashboard_tab(request, "hr_dashboard", "agent-list")
    target_role = get_user_role(target_user)
    allowed = (
        {"agent", *STAFF_EDITABLE_ROLES, "hr_head"}
        if can_manage_hr_accounts(request.user)
        else {"agent", "ops_manager", *OPS_READ_ONLY_ROLES, "scheduler", "team_leader", *SUPPORT_STAFF_ROLES}
    )
    if target_role not in allowed:
        return HttpResponseForbidden("You do not have permission to reset this account.")

    with transaction.atomic():
        target_user.set_password("Ubiquity2027")
        target_user.save(update_fields=["password"])
        UserSecurityQuestions.objects.filter(user=target_user).delete()
        profile = _get_or_create_profile(target_user)
        profile.must_change_password = True
        profile.save(update_fields=["must_change_password"])
        log_hr_action(request, "reset_security_questions", target_user.username, target_role or "unknown", "Cleared security Q&A and reset password to 'Ubiquity2027'.")

    messages.success(request, f"Reset security Q&A and temp password for {target_user.username}.")
    return redirect_to_dashboard_tab(request, "hr_dashboard", "agent-list")


@role_required("hr", "hr_head")
@require_POST
def hr_edit_staff(request, profile_id):
    staff_profile = get_object_or_404(
        Profile,
        Q(role__in=STAFF_EDITABLE_ROLES) | Q(role_obj__slug__in=STAFF_EDITABLE_ROLES),
        id=profile_id,
    )
    if get_user_role(staff_profile.user) == "hr" and not can_manage_hr_accounts(request.user):
        return HttpResponseForbidden("Only the HR Head can modify HR accounts.")

    full_name = _normalize_and_validate_full_name(request.POST.get("full_name") or "")
    email = (request.POST.get("email") or "").strip().lower()
    role = (request.POST.get("role") or staff_profile.role).strip()
    allowed_roles = (
        set(STAFF_EDITABLE_ROLES)
        if can_manage_hr_accounts(request.user)
        else {"ops_manager", *OPS_READ_ONLY_ROLES, "scheduler", "team_leader", *SUPPORT_STAFF_ROLES}
    )
    if not email or role not in allowed_roles:
        messages.error(request, "Invalid email or unauthorized role.")
        return redirect_to_dashboard_tab(request, "hr_dashboard", "assign-programs")
    try:
        _email_validator(email)
    except ValidationError:
        messages.error(request, f"Invalid email address '{email}'.")
        return redirect_to_dashboard_tab(request, "hr_dashboard", "assign-programs")
    if User.objects.filter(email__iexact=email).exclude(id=staff_profile.user_id).exists():
        messages.error(request, f"Email '{email}' is already used by another account.")
        return redirect_to_dashboard_tab(request, "hr_dashboard", "assign-programs")

    parsed_hire_date = staff_profile.hire_date
    if hire_date_raw := (request.POST.get("hire_date") or "").strip():
        try:
            parsed_hire_date = _parse_flexible_date(hire_date_raw)
            if parsed_hire_date > date.today():
                raise ValueError("Hire date cannot be in the future.")
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect_to_dashboard_tab(request, "hr_dashboard", "assign-programs")

    supervisor_id = (request.POST.get("leave_supervisor_id") or "").strip()
    supervisor = get_object_or_404(User, id=supervisor_id, is_active=True) if supervisor_id else None
    if supervisor and supervisor.id == staff_profile.user_id:
        messages.error(request, "A user cannot be assigned as their own leave supervisor.")
        return redirect_to_dashboard_tab(request, "hr_dashboard", "assign-programs")

    selected_ids = [int(x) for x in request.POST.getlist("assigned_programs") if x.isdigit()]
    selected_names = list(
        Program.objects.filter(id__in=selected_ids, is_active=True).values_list("name", flat=True)
    )
    merged_programs = _merge_programs(",".join(selected_names + [request.POST.get("programs") or ""]))
    name_parts = full_name.split(None, 1)
    role_obj = _get_role_obj(role)

    with transaction.atomic():
        staff_profile.user.first_name = name_parts[0] if name_parts else ""
        staff_profile.user.last_name = name_parts[1] if len(name_parts) > 1 else ""
        staff_profile.user.email = email
        staff_profile.user.save(update_fields=["first_name", "last_name", "email"])
        staff_profile.full_name, staff_profile.role, staff_profile.role_obj = full_name, role, role_obj
        staff_profile.programs = ", ".join(merged_programs)
        staff_profile.hire_date, staff_profile.leave_supervisor = parsed_hire_date, supervisor
        staff_profile.save(update_fields=["full_name", "role", "role_obj", "programs", "hire_date", "leave_supervisor"])
        _sync_profile_programs(staff_profile, merged_programs, program_ids=selected_ids)
        log_hr_action(request, "edit_staff", staff_profile.user.username, role, f"Name: {full_name}, Email: {email}, Role: {role}, Supervisor: {supervisor.username if supervisor else 'None'}.")

    messages.success(request, f"Updated staff account '{staff_profile.user.username}'.")
    return redirect_to_dashboard_tab(request, "hr_dashboard", "assign-programs")


# --- Audit & Notifications ---

logger = logging.getLogger(__name__)
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
HR_EMAIL_ROLES = ("hr", "hr_head")
_EMAIL_SLOTS = threading.Semaphore(3)


def _is_hr_audit_actor(user) -> bool:
    if not user or not getattr(user, "is_authenticated", False):
        return False
    role = (get_user_role(user) or "").strip().lower()
    return role in HR_AUDIT_ACTOR_ROLES


def log_hr_action(request, action, target_username="", target_role="", details=""):
    actor = getattr(request, "user", None)
    if not _is_hr_audit_actor(actor):
        return
    profile = getattr(actor, "profile", None)
    actor_name = (profile.full_name if profile and profile.full_name else "") or actor.get_full_name() or actor.username
    actor_label = f"{actor_name} (@{actor.username})" if actor_name != actor.username else f"@{actor.username}"
    HRAuditLog.objects.create(
        actor=actor,
        actor_display=actor_label,
        action=action,
        target_username=target_username,
        target_role=target_role,
        details=details,
    )


def _user_display_name(user) -> str:
    if not user:
        return "User"
    profile = getattr(user, "profile", None)
    full_name = (getattr(profile, "full_name", "") or "").strip() if profile else ""
    return full_name or user.get_full_name().strip() or user.username


def _portal_url(request) -> str:
    if request is None:
        return "/dashboard/"
    try:
        return request.build_absolute_uri(reverse("dashboard_router"))
    except Exception:
        return "/dashboard/"


def _valid_emails(users) -> list[str]:
    emails, seen = [], set()
    for user in users:
        if not user or not getattr(user, "is_active", True):
            continue
        addr = (getattr(user, "email", "") or "").strip().lower()
        if addr and _EMAIL_RE.match(addr) and addr not in seen:
            seen.add(addr)
            emails.append(addr)
    return emails


def _send_email_safe(subject: str, body: str, recipients: list[str]) -> None:
    clean_recipients = [
        r.strip().lower()
        for r in recipients
        if r and _EMAIL_RE.match(r.strip().lower())
    ]
    if not clean_recipients:
        return
    from_email = (getattr(settings, "DEFAULT_FROM_EMAIL", "") or "").strip()
    if not from_email:
        return

    def _deliver():
        def _worker():
            with _EMAIL_SLOTS:
                close_old_connections()
                try:
                    conn = get_connection(fail_silently=False)
                    msg = EmailMultiAlternatives(
                        subject=subject,
                        body=body,
                        from_email=from_email,
                        to=clean_recipients,
                        connection=conn,
                    )
                    conn.open()
                    try:
                        conn.send_messages([msg])
                    finally:
                        conn.close()
                except Exception as exc:
                    logger.warning("Leave email failed (%s -> %s): %s", subject, clean_recipients, exc)
                finally:
                    close_old_connections()

        if "locmem" in (getattr(settings, "EMAIL_BACKEND", "") or "").lower():
            _worker()
        else:
            threading.Thread(target=_worker, daemon=True).start()

    try:
        transaction.on_commit(_deliver)
    except Exception as exc:
        logger.warning("Could not schedule leave email on_commit: %s", exc)


def _role_users_for_agent(role_slug, target_user):
    target_scopes = set(_user_program_scopes(target_user))
    users = []
    for p in Profile.objects.filter(Q(role=role_slug) | Q(role_obj__slug=role_slug), user__is_active=True).select_related("user", "role_obj").prefetch_related("assigned_programs"):
        assigned = {x.strip().lower() for x in p.assigned_program_names() if x.strip()}
        if not assigned or (target_scopes & assigned):
            users.append(p.user)
    return users


def _hr_users_for_agent(target_user):
    users = []
    seen_ids = set()
    for slug in HR_EMAIL_ROLES:
        for u in _role_users_for_agent(slug, target_user):
            if u.id not in seen_ids:
                seen_ids.add(u.id)
                users.append(u)
    return users


def _build_template_payload(
    template_key: str,
    request,
    leave_req: LeaveRequest,
    *,
    recipient_name: str = "Team Member",
    reviewer=None,
    reviewer_role: str = "",
    booked_by=None,
    added_by=None,
    actor_role: str = "",
    note: str = "",
    fallback_subject: str = "",
    fallback_body: str = "",
) -> tuple[str, str]:
    employee = leave_req.user
    profile = getattr(employee, "profile", None)
    context = {
        "recipient_name": recipient_name,
        "employee_name": _user_display_name(employee),
        "username": employee.username,
        "program": (getattr(profile, "program", "") or "").strip() or "Unassigned",
        "leave_type": leave_req.get_leave_type_display(),
        "start_date": str(leave_req.start_date),
        "end_date": str(leave_req.end_date),
        "days": leave_req.days,
        "booked_by": _user_display_name(booked_by) if booked_by else _user_display_name(employee),
        "added_by": _user_display_name(added_by) if added_by else "Staff",
        "actor_role": actor_role or "Staff",
        "comment": (leave_req.agent_comment or "").strip() or "None",
        "ops_reviewer": _user_display_name(leave_req.ops_reviewer) if leave_req.ops_reviewer else "—",
        "scheduler_reviewer": _user_display_name(leave_req.scheduler_reviewer) if leave_req.scheduler_reviewer else "—",
        "reviewer_name": _user_display_name(reviewer) if reviewer else "Reviewer",
        "reviewer_role": reviewer_role or "Reviewer",
        "note": (note or "").strip() or "No additional note provided.",
        "portal_url": _portal_url(request),
    }

    if _render_template_email is not None:
        try:
            subject, body = _render_template_email(template_key, context)
            if (subject or "").strip() and (body or "").strip():
                return subject.strip(), body.strip()
        except Exception as exc:
            logger.warning("Email template render failed for '%s': %s", template_key, exc)

    return fallback_subject, fallback_body


def notify_user(user, message, *, email_subject=None, email_body=None):
    if user:
        Notification.objects.create(recipient=user, message=message)
        if email_subject:
            _send_email_safe(email_subject, email_body or message, _valid_emails([user]))


def _notify_role_for_agent(role_slug, target_user, message, *, email_subject=None, email_body=None):
    users = _role_users_for_agent(role_slug, target_user)
    for u in users:
        Notification.objects.create(recipient=u, message=message)
    if email_subject:
        _send_email_safe(email_subject, email_body or message, _valid_emails(users))


def notify_ops_managers_for_agent(target_user, message, *, email_subject=None, email_body=None):
    _notify_role_for_agent("ops_manager", target_user, message, email_subject=email_subject, email_body=email_body)


def notify_schedulers_for_agent(target_user, message, *, email_subject=None, email_body=None):
    _notify_role_for_agent("scheduler", target_user, message, email_subject=email_subject, email_body=email_body)


def notify_team_leaders_for_agent(target_user, message, *, email_subject=None, email_body=None):
    _notify_role_for_agent("team_leader", target_user, message, email_subject=email_subject, email_body=email_body)


def _send_per_recipient_template_emails(template_key: str, request, leave_req: LeaveRequest, users, *, fallback_subject: str, fallback_body: str, **extra_ctx):
    seen_emails = set()
    for user in users:
        if not user or not getattr(user, "is_active", True):
            continue
        addr = (getattr(user, "email", "") or "").strip().lower()
        if not addr or not _EMAIL_RE.match(addr) or addr in seen_emails:
            continue
        seen_emails.add(addr)
        subj, body = _build_template_payload(
            template_key,
            request,
            leave_req,
            recipient_name=_user_display_name(user),
            fallback_subject=fallback_subject,
            fallback_body=fallback_body,
            **extra_ctx,
        )
        _send_email_safe(subj, body, [addr])


def notify_leave_booked_emails(request, leave_req: LeaveRequest, *, booked_by=None):
    requester = leave_req.user
    fallback_subject = f"New Leave Request: {requester.username} ({leave_req.start_date} – {leave_req.end_date})"
    fallback_body = (
        f"Employee: {requester.username}\n"
        f"Type: {leave_req.get_leave_type_display()}\n"
        f"Dates: {leave_req.start_date} to {leave_req.end_date} ({leave_req.days}d)"
    )

    supervisor = getattr(getattr(requester, "profile", None), "leave_supervisor", None)
    if supervisor:
        reviewers = [supervisor]
    else:
        reviewers = _role_users_for_agent("ops_manager", requester) + _role_users_for_agent("team_leader", requester)

    _send_per_recipient_template_emails(
        "booked",
        request,
        leave_req,
        reviewers,
        booked_by=booked_by,
        fallback_subject=fallback_subject,
        fallback_body=fallback_body,
    )

    _send_per_recipient_template_emails(
        "booked",
        request,
        leave_req,
        _hr_users_for_agent(requester),
        booked_by=booked_by,
        fallback_subject=fallback_subject,
        fallback_body=fallback_body,
    )


def notify_ops_forwarded_emails(request, leave_req: LeaveRequest):
    requester = leave_req.user
    fallback_subject = f"Action Required — Ready for Scheduler Review: {requester.username}"
    fallback_body = (
        f"Ops approved {requester.username}'s {leave_req.get_leave_type_display()} "
        f"({leave_req.start_date} – {leave_req.end_date}, {leave_req.days}d)."
    )
    recipients = (
        _role_users_for_agent("scheduler", requester)
        + _role_users_for_agent("team_leader", requester)
    )
    _send_per_recipient_template_emails(
        "ops_forwarded_to_scheduler",
        request,
        leave_req,
        recipients,
        note=leave_req.ops_note,
        fallback_subject=fallback_subject,
        fallback_body=fallback_body,
    )


def notify_final_decision_emails(
    request,
    leave_req: LeaveRequest,
    *,
    approved: bool,
    reviewer=None,
    reviewer_role: str = "",
    note: str = "",
    include_stakeholders: bool = True,
):
    decision = "Approved" if approved else "Rejected"
    fallback_subject = f"Leave Request {decision}: {leave_req.user.username} ({leave_req.start_date} – {leave_req.end_date})"
    fallback_body = (
        f"Employee: {leave_req.user.username}\n"
        f"Decision: {decision}\n"
        f"Dates: {leave_req.start_date} to {leave_req.end_date} ({leave_req.days}d)"
    )

    if approved and include_stakeholders:
        recipients = (
            _role_users_for_agent("ops_manager", leave_req.user)
            + _role_users_for_agent("team_leader", leave_req.user)
            + _hr_users_for_agent(leave_req.user)
        )
        _send_per_recipient_template_emails(
            "scheduler_approved",
            request,
            leave_req,
            recipients,
            reviewer=reviewer,
            reviewer_role=reviewer_role,
            note=note,
            fallback_subject=fallback_subject,
            fallback_body=fallback_body,
        )
    elif include_stakeholders:
        _send_per_recipient_template_emails(
            "rejected",
            request,
            leave_req,
            _hr_users_for_agent(leave_req.user),
            reviewer=reviewer,
            reviewer_role=reviewer_role,
            note=note,
            fallback_subject=fallback_subject,
            fallback_body=fallback_body,
        )


def notify_manual_leave_emails(request, leave_req: LeaveRequest, *, added_by=None, actor_role: str = "", note: str = ""):
    fallback_subject = f"Manual Leave Added: {leave_req.user.username} ({leave_req.start_date} – {leave_req.end_date})"
    fallback_body = (
        f"Employee: {leave_req.user.username}\n"
        f"Type: {leave_req.get_leave_type_display()}\n"
        f"Dates: {leave_req.start_date} to {leave_req.end_date} ({leave_req.days}d)"
    )
    recipients = [leave_req.user] + (
        _role_users_for_agent("ops_manager", leave_req.user)
        + _role_users_for_agent("team_leader", leave_req.user)
        + _hr_users_for_agent(leave_req.user)
    )
    _send_per_recipient_template_emails(
        "manual_added",
        request,
        leave_req,
        recipients,
        added_by=added_by,
        actor_role=actor_role,
        note=note,
        fallback_subject=fallback_subject,
        fallback_body=fallback_body,
    )


@login_required
@require_POST
def mark_notification_read(request, pk=None):
    qs = Notification.objects.filter(recipient=request.user, is_read=False)
    if pk is not None:
        qs = qs.filter(pk=pk)
    qs.update(is_read=True)
    next_url = request.POST.get("next")
    return redirect(next_url) if (next_url and next_url.startswith("/")) else redirect(_role_dashboard_url_name(request.user))


@role_required("hr", "hr_head")
@require_POST
def hr_remove_staff_program(request, profile_id):
    staff_profile = get_object_or_404(
        Profile,
        Q(role__in=STAFF_EDITABLE_ROLES) | Q(role_obj__slug__in=STAFF_EDITABLE_ROLES),
        id=profile_id,
    )
    if get_user_role(staff_profile.user) == "hr" and not can_manage_hr_accounts(request.user):
        return HttpResponseForbidden("Only the HR Head can modify HR accounts.")

    program_name = (request.POST.get("program_name") or "").strip()
    if not program_name:
        messages.error(request, "Program name is required.")
        return redirect_to_dashboard_tab(request, "hr_dashboard", "assign-programs")

    remaining = [
        p for p in staff_profile.assigned_program_names()
        if p.lower() != program_name.lower()
    ]
    _sync_profile_programs(staff_profile, remaining)

    log_hr_action(
        request,
        "assign_programs",
        staff_profile.user.username,
        get_user_role(staff_profile.user) or staff_profile.role,
        f"Removed program '{program_name}'. Remaining: {', '.join(remaining) if remaining else 'All Programs'}.",
    )
    messages.success(request, f"Removed '{program_name}' from {staff_profile.user.username}.")
    return redirect_to_dashboard_tab(request, "hr_dashboard", "assign-programs")


@role_required("hr", "hr_head")
def export_hr_leave_history_csv(request):
    status_filter = (request.GET.get("status") or "all").strip().lower()
    search_query = (request.GET.get("q") or "").strip().lower()
    dismissed_hr_ids = _dismissed_leave_ids(request.user, HR_HISTORY_SCOPE)

    allowed_statuses = ["pending", "ops_approved", "approved", "rejected"]
    base_qs = (
        LeaveRequest.objects.filter(status__in=allowed_statuses)
        .exclude(id__in=dismissed_hr_ids)
        .select_related(
            "user",
            "user__profile",
            "ops_reviewer",
            "ops_reviewer__profile",
            "scheduler_reviewer",
        )
        .order_by("-created_at", "-id")
    )
    filtered_qs, history_range, history_start_date, history_end_date = (
        _filter_hr_leave_history_queryset(request, base_qs)
    )
    qs = list(filtered_qs)
    if status_filter in allowed_statuses:
        qs = [r for r in qs if r.status == status_filter]

    tl_user_map = _build_tl_user_map(qs)

    filename = _build_history_csv_filename(
        "hr_leave_history",
        history_range,
        history_start_date,
        history_end_date,
    )
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)
    writer.writerow([
        "agent_id",
        "username",
        "agent_name",
        "program",
        "leave_type",
        "start_date",
        "end_date",
        "calendar_days",
        "booked_by",
        "status",
        "ops_reviewer",
        "scheduler_reviewer",
        "comments",
    ])

    for leave in qs:
        profile = getattr(leave.user, "profile", None)
        agent_name = (
            (profile.full_name if profile and profile.full_name else "")
            or leave.user.get_full_name()
            or leave.user.username
        )
        program = profile.program if profile and profile.program else ""
        prepared = _prepare_history_row(leave, tl_user_map=tl_user_map)
        comments = " | ".join(prepared.history_comments)
        status_label = _format_history_status_label(leave)

        if search_query:
            haystack = " ".join([
                profile.agent_id if profile and profile.agent_id else "",
                leave.user.username,
                agent_name,
                program,
                leave.get_leave_type_display(),
                prepared.booked_by_label,
                status_label,
                leave.get_status_display(),
                comments,
            ]).lower()
            if search_query not in haystack:
                continue

        writer.writerow([
            profile.agent_id if profile else "",
            leave.user.username,
            agent_name,
            program,
            leave.get_leave_type_display(),
            leave.start_date.isoformat(),
            leave.end_date.isoformat(),
            leave.days,
            prepared.booked_by_label,
            status_label,
            leave.ops_reviewer.username if leave.ops_reviewer else "",
            leave.scheduler_reviewer.username if leave.scheduler_reviewer else "",
            comments,
        ])

    return response