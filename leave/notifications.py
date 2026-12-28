import logging
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction

logger = logging.getLogger(__name__)


def _collect_emails(*users_or_addresses) -> list[str]:
    emails: list[str] = []
    seen: set[str] = set()

    for item in users_or_addresses:
        if not item:
            continue
        if isinstance(item, (list, tuple, set)):
            candidates = item
        else:
            candidates = [item]

        for candidate in candidates:
            addr = (
                getattr(candidate, "email", None)
                if not isinstance(candidate, str)
                else candidate
            )
            addr = (addr or "").strip()
            key = addr.lower()
            if addr and key not in seen:
                seen.add(key)
                emails.append(addr)

    return emails


def _send_after_commit(subject: str, body: str, recipients: list[str]) -> None:
    if not recipients:
        return

    from_email = settings.DEFAULT_FROM_EMAIL

    def _deliver() -> None:
        try:
            msg = EmailMultiAlternatives(
                subject=subject,
                body=body,
                from_email=from_email,
                to=recipients,
            )
            msg.send(fail_silently=False)
        except Exception:
            logger.exception("Failed to send leave email '%s' to %s", subject, recipients)

    transaction.on_commit(_deliver)


def _leave_summary(leave_obj) -> str:
    employee = getattr(leave_obj, "user", None) or getattr(leave_obj, "employee", None)
    employee_name = (
        getattr(employee, "get_full_name", lambda: "")()
        or getattr(employee, "username", "")
        or "Employee"
    )
    leave_type = getattr(leave_obj, "leave_type", None) or getattr(leave_obj, "category", "Leave")
    start_date = getattr(leave_obj, "start_date", "")
    end_date = getattr(leave_obj, "end_date", "")
    status = getattr(leave_obj, "status", "")
    return (
        f"Employee: {employee_name}\n"
        f"Type: {leave_type}\n"
        f"Dates: {start_date} to {end_date}\n"
        f"Status: {status}"
    )


def notify_leave_booked(leave_obj, ops_managers=None) -> None:
    """
    Notify assigned supervisor (if set), or team leader + operations manager(s).
    Works for agents, TLs, RTA, QA, etc.
    """
    requester = getattr(leave_obj, "user", None) or getattr(leave_obj, "employee", None)
    supervisor = getattr(leave_obj, "supervisor", None) or getattr(requester, "supervisor", None)
    team_leader = getattr(leave_obj, "team_leader", None) or getattr(requester, "team_leader", None)
    ops_manager = getattr(leave_obj, "operations_manager", None) or getattr(requester, "ops_manager", None)

    if supervisor:
        recipients = _collect_emails(supervisor)
    else:
        recipients = _collect_emails(team_leader, ops_manager, ops_managers)

    # Avoid emailing the requester about their own booking unless explicitly needed
    requester_email = (getattr(requester, "email", "") or "").strip().lower()
    recipients = [r for r in recipients if r.lower() != requester_email]

    subject = f"New Leave Request: {_display_name(requester)}"
    body = (
        "A leave request has been submitted and requires review.\n\n"
        f"{_leave_summary(leave_obj)}\n"
    )
    _send_after_commit(subject, body, recipients)


def notify_ops_rejected_leave(leave_obj, reason: str = "") -> None:
    """Notify the requesting user when Operations Manager rejects."""
    requester = getattr(leave_obj, "user", None) or getattr(leave_obj, "employee", None)
    recipients = _collect_emails(requester)

    subject = "Leave Request Rejected by Operations Manager"
    body = (
        "Your leave request was rejected by Operations Management.\n\n"
        f"{_leave_summary(leave_obj)}\n"
    )
    if reason.strip():
        body += f"Reason: {reason.strip()}\n"
    _send_after_commit(subject, body, recipients)


def notify_scheduler_decision(leave_obj, approved: bool, reason: str = "") -> None:
    """Notify the requesting user when Scheduler approves or rejects."""
    requester = getattr(leave_obj, "user", None) or getattr(leave_obj, "employee", None)
    recipients = _collect_emails(requester)

    decision = "Approved" if approved else "Rejected"
    subject = f"Leave Request {decision} by Scheduler"
    body = (
        f"Your leave request has been {decision.lower()} by the Scheduler.\n\n"
        f"{_leave_summary(leave_obj)}\n"
    )
    if reason.strip():
        body += f"Notes: {reason.strip()}\n"
    _send_after_commit(subject, body, recipients)


def _display_name(user) -> str:
    if not user:
        return "User"
    return user.get_full_name() or getattr(user, "username", "User")