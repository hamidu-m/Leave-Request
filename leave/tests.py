import csv
import io
import tempfile
from datetime import date, timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from .forms import LeaveRequestForm
from .leave_logic import balances_for, count_calendar_days
from .models import (
    DismissedLeaveHistory,
    HRAuditLog,
    LeaveRequest,
    LeaveRequestAttachment,
    Notification,
    Permission,
    Profile,
    Program,
    Role,
    RolePermission,
    UserSecurityQuestions,
)
from .permissions import ATTACH_LEAVE_FILES_PERMISSION, invalidate_role_permissions_cache


def _next_weekend_range():
    """Returns (saturday, sunday) strictly in the future."""
    today = date.today()
    days_until_sat = (5 - today.weekday()) % 7
    if days_until_sat == 0:
        days_until_sat = 7
    sat = today + timedelta(days=days_until_sat)
    return sat, sat + timedelta(days=1)


def _ensure_role(role_slug: str) -> Role:
    role = Role.objects.filter(slug__iexact=role_slug).first()
    if not role:
        if role_slug == "agent":
            url_name = "agent_dashboard"
        elif role_slug in {"senior_operations_manager", "senior_ops_manager", "ops_manager"}:
            url_name = "ops_dashboard"
        else:
            url_name = "admin_dashboard"
        role = Role.objects.create(
            name=role_slug.replace("_", " ").title(),
            slug=role_slug,
            dashboard_tier=Role.DashboardTier.AGENT if role_slug == "agent" else Role.DashboardTier.ADMIN,
            dashboard_url_name=url_name,
            is_active=True,
        )
    return role


def _grant_permission(role_slug: str, codename: str, label: str | None = None):
    role = _ensure_role(role_slug)
    perm, _ = Permission.objects.get_or_create(
        codename=codename,
        defaults={"label": label or codename.replace("_", " ").title(), "category": "leave"},
    )
    RolePermission.objects.get_or_create(role=role, permission=perm, defaults={"program_scoped": False})
    invalidate_role_permissions_cache(role.slug)
    cache.clear()
    return role


class BaseDeskEscapeTestCase(TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()

    def assertRedirectsToTab(self, response, url_name, tab=None, query=""):
        self.assertIn(response.status_code, (301, 302))
        expected = reverse(url_name)
        if query:
            expected = f"{expected}?{query.lstrip('?')}"
        if tab:
            expected = f"{expected}#{tab.lstrip('#')}"
        self.assertEqual(response["Location"], expected)

    def make_user(
        self,
        username,
        role="agent",
        password="Password!2027",
        email=None,
        program="Customer Care",
        programs="",
        hire_days_ago=240,
        must_change_password=False,
        agent_id=None,
    ):
        user = User.objects.create_user(
            username=username,
            password=password,
            email=email or f"{username}@ubiquity.example",
            first_name=username.split(".")[0].capitalize(),
        )
        role_obj = Role.objects.filter(slug__iexact=role, is_active=True).first()
        profile = Profile.objects.create(
            user=user,
            role=role,
            role_obj=role_obj,
            full_name=username.replace(".", " ").title(),
            program=program if role == "agent" else None,
            programs=programs,
            hire_date=date.today() - timedelta(days=hire_days_ago),
            must_change_password=must_change_password,
            agent_id=agent_id,
        )
        if programs:
            prog_objs = []
            for name in [p.strip() for p in programs.split(",") if p.strip()]:
                prog_obj, _ = Program.objects.get_or_create(name=name, defaults={"is_active": True})
                prog_objs.append(prog_obj)
            profile.assigned_programs.set(prog_objs)
            profile.sync_programs_text()
        return user, profile

    def attach_security_questions(self, user, answers=("Maple Grove", "Accra", "Rex")):
        sq = UserSecurityQuestions(
            user=user,
            question_1="first_school",
            question_2="birth_city",
            question_3="first_pet",
        )
        sq.set_answers(*answers)
        sq.save()
        return sq


class SecurityQuestionsAuthTests(BaseDeskEscapeTestCase):
    def test_middleware_forces_setup_and_blocks_other_pages(self):
        _, profile = self.make_user("agent.setup", must_change_password=True)
        self.client.login(username="agent.setup", password="Password!2027")

        resp = self.client.get(reverse("agent_dashboard"))
        self.assertRedirects(resp, reverse("change_password_with_questions"))

        setup_resp = self.client.get(reverse("change_password_with_questions"))
        self.assertEqual(setup_resp.status_code, 200)

        profile.refresh_from_db()
        self.assertTrue(profile.must_change_password)

    def test_first_time_setup_rejects_duplicate_questions(self):
        agent, _ = self.make_user("agent.dupq", must_change_password=True)
        self.client.login(username="agent.dupq", password="Password!2027")

        resp = self.client.post(
            reverse("change_password_with_questions"),
            {
                "new_password1": "NewStrongPass!2027",
                "new_password2": "NewStrongPass!2027",
                "question_1": "first_school",
                "answer_1": "School A",
                "question_2": "first_school",
                "answer_2": "School B",
                "question_3": "first_pet",
                "answer_3": "Rex",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(UserSecurityQuestions.objects.filter(user=agent).exists())

    def test_first_time_setup_hashes_normalized_answers_and_clears_flag(self):
        agent, profile = self.make_user("agent.onboard", must_change_password=True)
        self.client.login(username="agent.onboard", password="Password!2027")

        resp = self.client.post(
            reverse("change_password_with_questions"),
            {
                "new_password1": "NewStrongPass!2027",
                "new_password2": "NewStrongPass!2027",
                "question_1": "first_school",
                "answer_1": "  Maple   Grove ",
                "question_2": "birth_city",
                "answer_2": "Accra",
                "question_3": "first_pet",
                "answer_3": "Rex",
            },
        )
        self.assertRedirects(resp, reverse("agent_dashboard"))

        profile.refresh_from_db()
        self.assertFalse(profile.must_change_password)

        agent.refresh_from_db()
        self.assertTrue(agent.check_password("NewStrongPass!2027"))

        sq = UserSecurityQuestions.objects.get(user=agent)
        self.assertNotEqual(sq.answer_1_hash, "maple grove")
        self.assertTrue(sq.verify_answers("MAPLE GROVE", "  accra ", "REX"))
        self.assertFalse(sq.verify_answers("wrong", "accra", "rex"))

    def test_repeat_password_change_rejects_wrong_answers(self):
        agent, _ = self.make_user("agent.repeat", password="OldPassword!2027")
        self.attach_security_questions(agent, ("Maple Grove", "Accra", "Rex"))
        self.client.login(username="agent.repeat", password="OldPassword!2027")

        resp = self.client.post(
            reverse("change_password_with_questions"),
            {
                "current_password": "OldPassword!2027",
                "answer_1": "Wrong",
                "answer_2": "Accra",
                "answer_3": "Rex",
                "new_password1": "NewPassword!2027",
                "new_password2": "NewPassword!2027",
            },
        )
        self.assertEqual(resp.status_code, 200)

        agent.refresh_from_db()
        self.assertTrue(agent.check_password("OldPassword!2027"))

    def test_repeat_password_change_succeeds_with_normalized_answers(self):
        agent, _ = self.make_user("agent.rotate", password="OldPassword!2027")
        self.attach_security_questions(agent, ("Maple Grove", "Accra", "Rex"))
        self.client.login(username="agent.rotate", password="OldPassword!2027")

        resp = self.client.post(
            reverse("change_password_with_questions"),
            {
                "current_password": "OldPassword!2027",
                "answer_1": "maple grove",
                "answer_2": "ACCRA",
                "answer_3": "  rex  ",
                "new_password1": "NewPassword!2027",
                "new_password2": "NewPassword!2027",
            },
        )
        self.assertRedirects(resp, reverse("agent_dashboard"))

        agent.refresh_from_db()
        self.assertTrue(agent.check_password("NewPassword!2027"))

    def test_login_locks_out_after_five_failed_attempts_and_clears_on_success(self):
        self.make_user("agent.throttle", password="Password!2027")
        login_url = reverse("login")

        for _ in range(5):
            resp = self.client.post(
                login_url,
                {"username": "agent.throttle", "password": "WrongPassword!2027"},
            )

        self.assertEqual(resp.status_code, 429)
        self.assertIn("Too many failed password attempts", resp.content.decode("utf-8"))

        blocked_resp = self.client.post(
            login_url,
            {"username": "agent.throttle", "password": "Password!2027"},
        )
        self.assertEqual(blocked_resp.status_code, 429)

        cache.clear()
        ok_resp = self.client.post(
            f"{login_url}?next={reverse('agent_dashboard')}",
            {"username": "agent.throttle", "password": "Password!2027"},
        )
        self.assertRedirects(ok_resp, reverse("agent_dashboard"))


class WeekendLeaveAndBalanceTests(BaseDeskEscapeTestCase):
    def test_weekend_leave_allowed_in_agent_form_and_view(self):
        agent, profile = self.make_user("agent.weekend", hire_days_ago=30)
        ops, _ = self.make_user("ops.one", role="ops_manager", programs="Customer Care")
        tl, _ = self.make_user("tl.one", role="team_leader", programs="Customer Care")
        self.client.login(username="agent.weekend", password="Password!2027")

        sat, sun = _next_weekend_range()
        self.assertEqual(count_calendar_days(sat, sun), 2)

        resp = self.client.post(
            reverse("agent_dashboard"),
            {
                "leave_type": "bereavement",
                "start_date": sat.isoformat(),
                "end_date": sun.isoformat(),
                "agent_comment": "Weekend bereavement",
            },
        )
        self.assertRedirectsToTab(resp, "agent_dashboard", tab="booking")

        req = LeaveRequest.objects.get(user=agent)
        self.assertEqual(req.days, 2)
        self.assertEqual(req.status, "pending")
        self.assertTrue(Notification.objects.filter(recipient=ops).exists())
        self.assertTrue(Notification.objects.filter(recipient=tl).exists())

        balances = balances_for(profile, agent.leave_requests.all())
        self.assertEqual(balances["bereavement"]["used"], 2)
        self.assertEqual(balances["bereavement"]["available"], 1)

    def test_team_leader_can_book_weekend_leave(self):
        agent, _ = self.make_user("agent.tlwknd", program="Customer Care")
        self.make_user("tl.booking", role="team_leader", programs="Customer Care")
        self.client.login(username="tl.booking", password="Password!2027")

        sat, sun = _next_weekend_range()
        resp = self.client.post(
            reverse("tl_book_agent_leave"),
            {
                "agent": agent.pk,
                "leave_type": "bereavement",
                "start_date": sat.isoformat(),
                "end_date": sun.isoformat(),
                "agent_comment": "Booked on weekend",
            },
        )
        self.assertRedirectsToTab(resp, "tl_dashboard", tab="booking")

        req = LeaveRequest.objects.get(user=agent)
        self.assertEqual(req.days, 2)
        self.assertIn("[Booked by TL: tl.booking]", req.agent_comment)

    def test_balances_include_pending_ops_approved_and_approved(self):
        agent, profile = self.make_user("agent.bal", hire_days_ago=180)
        LeaveRequest.objects.create(
            user=agent,
            leave_type="annual",
            start_date=date.today() + timedelta(days=20),
            end_date=date.today() + timedelta(days=21),
            days=2,
            status="pending",
        )
        LeaveRequest.objects.create(
            user=agent,
            leave_type="annual",
            start_date=date.today() + timedelta(days=30),
            end_date=date.today() + timedelta(days=31),
            days=2,
            status="ops_approved",
        )
        LeaveRequest.objects.create(
            user=agent,
            leave_type="annual",
            start_date=date.today() + timedelta(days=40),
            end_date=date.today() + timedelta(days=41),
            days=2,
            status="approved",
        )
        LeaveRequest.objects.create(
            user=agent,
            leave_type="annual",
            start_date=date.today() + timedelta(days=50),
            end_date=date.today() + timedelta(days=54),
            days=5,
            status="rejected",
        )

        bal = balances_for(profile, agent.leave_requests.all())["annual"]
        self.assertEqual(bal["used"], 6)

    def test_leave_request_form_rejects_overlap(self):
        agent, profile = self.make_user("agent.overlap", hire_days_ago=240)
        start = date.today() + timedelta(days=20)
        end = start + timedelta(days=2)
        LeaveRequest.objects.create(
            user=agent,
            leave_type="annual",
            start_date=start,
            end_date=end,
            days=3,
            status="pending",
        )

        form = LeaveRequestForm(
            data={
                "leave_type": "annual",
                "start_date": (start + timedelta(days=1)).isoformat(),
                "end_date": (end + timedelta(days=1)).isoformat(),
                "agent_comment": "",
            },
            user=agent,
            profile=profile,
        )
        self.assertFalse(form.is_valid())


class TwoStageApprovalWorkflowTests(BaseDeskEscapeTestCase):
    def test_ops_then_scheduler_approval_and_agent_cancel(self):
        agent, _ = self.make_user("agent.flow", program="Customer Care")
        ops, _ = self.make_user("ops.flow", role="ops_manager", programs="Customer Care")
        sched, _ = self.make_user("sched.flow", role="scheduler", programs="Customer Care")

        start = date.today() + timedelta(days=20)
        req = LeaveRequest.objects.create(
            user=agent,
            leave_type="annual",
            start_date=start,
            end_date=start + timedelta(days=1),
            days=2,
            status="pending",
        )

        self.client.login(username="agent.flow", password="Password!2027")
        cancel_resp = self.client.post(reverse("cancel_request", args=[req.pk]))
        self.assertRedirectsToTab(cancel_resp, "agent_dashboard", tab="history")
        self.assertFalse(LeaveRequest.objects.filter(pk=req.pk).exists())

        req2 = LeaveRequest.objects.create(
            user=agent,
            leave_type="annual",
            start_date=start + timedelta(days=10),
            end_date=start + timedelta(days=11),
            days=2,
            status="pending",
        )

        self.client.login(username="ops.flow", password="Password!2027")
        ops_resp = self.client.post(
            reverse("ops_review_leave", args=[req2.pk]),
            {"action": "approve", "note": "Coverage OK"},
        )
        self.assertRedirectsToTab(ops_resp, "ops_dashboard", tab="pending")
        req2.refresh_from_db()
        self.assertEqual(req2.status, "ops_approved")
        self.assertEqual(req2.ops_reviewer, ops)

        self.client.login(username="agent.flow", password="Password!2027")
        blocked_cancel = self.client.post(reverse("cancel_request", args=[req2.pk]))
        self.assertRedirectsToTab(blocked_cancel, "agent_dashboard", tab="history")
        req2.refresh_from_db()
        self.assertEqual(req2.status, "ops_approved")

        self.client.login(username="sched.flow", password="Password!2027")
        sched_resp = self.client.post(
            reverse("scheduler_review_leave", args=[req2.pk]),
            {"action": "approve", "note": "Roster updated"},
        )
        self.assertRedirectsToTab(sched_resp, "scheduler_dashboard", tab="pending")
        req2.refresh_from_db()
        self.assertEqual(req2.status, "approved")
        self.assertEqual(req2.scheduler_reviewer, sched)

    def test_ops_manager_and_scheduler_cannot_cancel_own_leave_request(self):
        start = date.today() + timedelta(days=20)
        for username, role in (("ops.cancel", "ops_manager"), ("sched.cancel", "scheduler")):
            user, _ = self.make_user(username, role=role)
            req = LeaveRequest.objects.create(
                user=user,
                leave_type="annual",
                start_date=start,
                end_date=start + timedelta(days=1),
                days=2,
                status="pending",
            )
            self.client.login(username=username, password="Password!2027")
            resp = self.client.post(reverse("cancel_request", args=[req.pk]))
            self.assertEqual(resp.status_code, 403)
            self.assertTrue(LeaveRequest.objects.filter(pk=req.pk).exists())
            self.client.logout()

    def test_custom_rbac_user_with_book_permission_can_cancel_pending_only(self):
        custom_role = Role.objects.create(
            name="Field Lead",
            slug="field_lead",
            dashboard_tier=Role.DashboardTier.ADMIN,
            dashboard_url_name="admin_dashboard",
            annual_cap_days=21.0,
            is_active=True,
        )
        for codename, label in (
            ("book_own_leave", "Book own leave"),
            ("view_admin_dashboard", "View admin dashboard"),
        ):
            perm, _ = Permission.objects.get_or_create(
                codename=codename,
                defaults={"label": label, "description": label},
            )
            RolePermission.objects.get_or_create(role=custom_role, permission=perm)

        user, _ = self.make_user("field.lead", role="field_lead")
        start = date.today() + timedelta(days=20)
        pending_req = LeaveRequest.objects.create(
            user=user,
            leave_type="annual",
            start_date=start,
            end_date=start + timedelta(days=1),
            days=2,
            status="pending",
        )
        approved_req = LeaveRequest.objects.create(
            user=user,
            leave_type="annual",
            start_date=start + timedelta(days=10),
            end_date=start + timedelta(days=11),
            days=2,
            status="ops_approved",
        )

        self.client.login(username="field.lead", password="Password!2027")
        cancel_resp = self.client.post(reverse("cancel_request", args=[pending_req.pk]))
        self.assertRedirects(cancel_resp, reverse("admin_dashboard"))
        self.assertFalse(LeaveRequest.objects.filter(pk=pending_req.pk).exists())

        blocked_resp = self.client.post(reverse("cancel_request", args=[approved_req.pk]))
        self.assertRedirects(blocked_resp, reverse("admin_dashboard"))
        approved_req.refresh_from_db()
        self.assertEqual(approved_req.status, "ops_approved")


class RBACAndDashboardIsolationTests(BaseDeskEscapeTestCase):
    def test_agent_cannot_access_other_dashboards_or_actions(self):
        self.make_user("agent.rbac", role="agent")
        self.client.login(username="agent.rbac", password="Password!2027")

        for url_name in ("hr_dashboard", "ops_dashboard", "tl_dashboard", "scheduler_dashboard"):
            resp = self.client.get(reverse(url_name))
            self.assertRedirects(resp, reverse("agent_dashboard"))

        self.assertRedirects(
            self.client.post(reverse("export_hr_audit_logs_csv")),
            reverse("agent_dashboard"),
        )
        self.assertRedirects(
            self.client.post(reverse("add_manual_leave"), {}),
            reverse("agent_dashboard"),
        )

    def test_non_agent_redirected_from_agent_dashboard_to_own_dashboard(self):
        cases = [
            ("tl.home", "team_leader", "tl_dashboard"),
            ("ops.home", "ops_manager", "ops_dashboard"),
            ("sched.home", "scheduler", "scheduler_dashboard"),
            ("hr.home", "hr", "hr_dashboard"),
        ]
        for username, role, expected_url in cases:
            self.make_user(username, role=role)
            self.client.login(username=username, password="Password!2027")
            resp = self.client.get(reverse("agent_dashboard"))
            self.assertRedirects(resp, reverse(expected_url))
            self.client.logout()

    def test_senior_operations_manager_read_only_ops_access_and_blocked_mutations(self):
        _grant_permission("senior_operations_manager", "view_ops_dashboard", "View Ops Dashboard")
        viewer, _ = self.make_user("sr.ops", role="senior_operations_manager", programs="Customer Care")
        agent, _ = self.make_user("agent.sr", program="Customer Care")
        start = date.today() + timedelta(days=20)
        req = LeaveRequest.objects.create(
            user=agent,
            leave_type="annual",
            start_date=start,
            end_date=start + timedelta(days=1),
            days=2,
            status="pending",
        )

        self.client.login(username="sr.ops", password="Password!2027")
        dash_resp = self.client.get(reverse("ops_dashboard"))
        self.assertEqual(dash_resp.status_code, 200)
        self.assertNotContains(dash_resp, 'id="tab-manual-leave"')
        self.assertNotContains(dash_resp, 'data-tab="manual-leave"')
        self.assertContains(dash_resp, "Download Leave History (CSV)")

        export_resp = self.client.get(reverse("export_ops_leave_history_csv"))
        self.assertEqual(export_resp.status_code, 200)
        self.assertIn("text/csv", export_resp["Content-Type"])

        review_resp = self.client.post(
            reverse("ops_review_leave", args=[req.pk]),
            {"action": "approve", "note": "Should fail"},
        )
        self.assertIn(review_resp.status_code, (302, 403))
        req.refresh_from_db()
        self.assertEqual(req.status, "pending")

        comment_resp = self.client.post(
            reverse("ops_update_leave_comment", args=[req.pk]),
            {"note": "Should fail"},
        )
        self.assertIn(comment_resp.status_code, (302, 403))
        req.refresh_from_db()
        self.assertEqual(req.ops_note, "")

        manual_resp = self.client.post(
            reverse("add_manual_leave"),
            {
                "agent": agent.pk,
                "leave_type": "annual",
                "start_date": (start + timedelta(days=10)).isoformat(),
                "end_date": (start + timedelta(days=11)).isoformat(),
                "days": "2",
                "note": "Should fail",
            },
        )
        self.assertIn(manual_resp.status_code, (302, 403))
        self.assertEqual(LeaveRequest.objects.filter(user=agent).count(), 1)
        self.assertIsNotNone(viewer)

    def test_superuser_can_delete_unused_custom_role_but_not_protected_or_in_use_role(self):
        User.objects.create_superuser(
            username="root.admin",
            email="root@ubiquity.example",
            password="Password!2027",
        )
        self.client.login(username="root.admin", password="Password!2027")

        custom_role = Role.objects.create(
            name="Workforce Analyst",
            slug="workforce_analyst",
            dashboard_tier=Role.DashboardTier.ADMIN,
            dashboard_url_name="admin_dashboard",
            annual_cap_days=21.0,
            is_active=True,
        )

        agent_role = _ensure_role("agent")
        protected_resp = self.client.post(reverse("superuser_delete_role", args=[agent_role.pk]))
        self.assertRedirectsToTab(
            protected_resp,
            "superuser_dashboard",
            tab="roles",
            query=f"role_id={agent_role.pk}",
        )
        self.assertTrue(Role.objects.filter(pk=agent_role.pk).exists())

        assigned_user, _ = self.make_user("analyst.one", role="agent")
        assigned_user.profile.role_obj = custom_role
        assigned_user.profile.role = custom_role.slug
        assigned_user.profile.save(update_fields=["role_obj", "role"])

        in_use_resp = self.client.post(reverse("superuser_delete_role", args=[custom_role.pk]))
        self.assertRedirectsToTab(
            in_use_resp,
            "superuser_dashboard",
            tab="roles",
            query=f"role_id={custom_role.pk}",
        )
        self.assertTrue(Role.objects.filter(pk=custom_role.pk).exists())

        assigned_user.profile.role_obj = agent_role
        assigned_user.profile.role = "agent"
        assigned_user.profile.save(update_fields=["role_obj", "role"])

        del_resp = self.client.post(reverse("superuser_delete_role", args=[custom_role.pk]))
        self.assertRedirectsToTab(del_resp, "superuser_dashboard", tab="roles")
        self.assertFalse(Role.objects.filter(pk=custom_role.pk).exists())


class HRActionsAndNotificationsTests(BaseDeskEscapeTestCase):
    def test_hr_edit_agent_rejects_duplicate_email_and_saves_valid_email(self):
        other_user, _ = self.make_user("agent.other", email="taken@ubiquity.example")
        target_user, target_profile = self.make_user(
            "agent.target",
            email="old@ubiquity.example",
            agent_id="UBQ-9001",
        )
        self.make_user("hr.admin", role="hr")
        self.client.login(username="hr.admin", password="Password!2027")

        dup_resp = self.client.post(
            reverse("hr_edit_agent", args=[target_profile.pk]),
            {
                "agent_name": "Agent Target",
                "agent_id": "UBQ-9001",
                "email": other_user.email,
                "program": "Customer Care",
                "hire_date": date.today().isoformat(),
            },
        )
        self.assertRedirectsToTab(dup_resp, "hr_dashboard", tab="agent-list")
        target_user.refresh_from_db()
        self.assertEqual(target_user.email, "old@ubiquity.example")

        ok_resp = self.client.post(
            reverse("hr_edit_agent", args=[target_profile.pk]),
            {
                "agent_name": "Agent Target",
                "agent_id": "UBQ-9001",
                "email": "new.target@ubiquity.example",
                "program": "Customer Care",
                "hire_date": date.today().isoformat(),
            },
        )
        self.assertRedirectsToTab(ok_resp, "hr_dashboard", tab="agent-list")
        target_user.refresh_from_db()
        self.assertEqual(target_user.email, "new.target@ubiquity.example")
        self.assertTrue(
            HRAuditLog.objects.filter(action="edit_agent", target_username="agent.target").exists()
        )

    def test_hr_head_only_audit_csv_export(self):
        self.make_user("hr.staff", role="hr")
        self.make_user("hr.head", role="hr_head")

        self.client.login(username="hr.staff", password="Password!2027")
        self.assertRedirects(
            self.client.get(reverse("export_hr_audit_logs_csv")),
            reverse("hr_dashboard"),
        )

        self.client.logout()
        self.client.login(username="hr.head", password="Password!2027")
        resp = self.client.get(reverse("export_hr_audit_logs_csv"))
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp["Content-Type"])

    def test_mark_single_and_all_notifications_read(self):
        agent, _ = self.make_user("agent.notif")
        n1 = Notification.objects.create(recipient=agent, message="Alert 1")
        n2 = Notification.objects.create(recipient=agent, message="Alert 2")

        self.client.login(username="agent.notif", password="Password!2027")

        resp1 = self.client.post(reverse("mark_notification_read", args=[n1.pk]))
        self.assertRedirects(resp1, reverse("agent_dashboard"))
        n1.refresh_from_db()
        n2.refresh_from_db()
        self.assertTrue(n1.is_read)
        self.assertFalse(n2.is_read)

        resp2 = self.client.post(reverse("mark_all_notifications_read"))
        self.assertRedirects(resp2, reverse("agent_dashboard"))
        n2.refresh_from_db()
        self.assertTrue(n2.is_read)


class LeaveRequestAttachmentTests(BaseDeskEscapeTestCase):
    def setUp(self):
        super().setUp()
        self._media_dir = tempfile.TemporaryDirectory()
        self._media_override = override_settings(MEDIA_ROOT=self._media_dir.name)
        self._media_override.enable()

    def tearDown(self):
        self._media_override.disable()
        self._media_dir.cleanup()
        super().tearDown()

    def _weekend_payload(self, **overrides):
        sat, sun = _next_weekend_range()
        payload = {
            "leave_type": "bereavement",
            "start_date": sat.isoformat(),
            "end_date": sun.isoformat(),
            "agent_comment": "Supporting doc test",
        }
        payload.update(overrides)
        return payload

    def test_valid_single_attachment_uploads_and_shows_in_history(self):
        _grant_permission("agent", ATTACH_LEAVE_FILES_PERMISSION, "Attach leave files")
        agent, _ = self.make_user("agent.attach.ok", hire_days_ago=30)
        self.client.login(username="agent.attach.ok", password="Password!2027")

        upload = SimpleUploadedFile(
            "doctor_note.pdf", b"%PDF-1.4 test content", content_type="application/pdf"
        )
        resp = self.client.post(
            reverse("agent_dashboard"),
            self._weekend_payload(attachment=upload),
        )
        self.assertRedirectsToTab(resp, "agent_dashboard", tab="booking")

        req = LeaveRequest.objects.get(user=agent)
        att = LeaveRequestAttachment.objects.get(leave_request=req)
        self.assertEqual(att.original_name, "doctor_note.pdf")
        self.assertEqual(att.content_type, "application/pdf")
        self.assertEqual(att.file_size, len(b"%PDF-1.4 test content"))

        history_resp = self.client.get(reverse("agent_dashboard"))
        self.assertContains(history_resp, reverse("download_leave_attachment", args=[req.pk]))

    def test_optional_booking_without_attachment_still_succeeds(self):
        _grant_permission("agent", ATTACH_LEAVE_FILES_PERMISSION, "Attach leave files")
        agent, _ = self.make_user("agent.nofile", hire_days_ago=30)
        self.client.login(username="agent.nofile", password="Password!2027")

        resp = self.client.post(reverse("agent_dashboard"), self._weekend_payload())
        self.assertRedirectsToTab(resp, "agent_dashboard", tab="booking")

        req = LeaveRequest.objects.get(user=agent)
        self.assertFalse(LeaveRequestAttachment.objects.filter(leave_request=req).exists())

    def test_rejects_disallowed_extension_and_oversized_file(self):
        _grant_permission("agent", ATTACH_LEAVE_FILES_PERMISSION, "Attach leave files")
        agent, _ = self.make_user("agent.badfile", hire_days_ago=30)
        self.client.login(username="agent.badfile", password="Password!2027")

        bad_ext = SimpleUploadedFile("script.txt", b"hello", content_type="text/plain")
        resp_ext = self.client.post(
            reverse("agent_dashboard"), self._weekend_payload(attachment=bad_ext)
        )
        self.assertEqual(resp_ext.status_code, 200)
        self.assertFalse(LeaveRequest.objects.filter(user=agent).exists())

        oversized = SimpleUploadedFile(
            "huge.png",
            b"x" * (10 * 1024 * 1024 + 1),
            content_type="image/png",
        )
        resp_size = self.client.post(
            reverse("agent_dashboard"), self._weekend_payload(attachment=oversized)
        )
        self.assertEqual(resp_size.status_code, 200)
        self.assertFalse(LeaveRequest.objects.filter(user=agent).exists())

    def test_user_without_permission_cannot_attach_file(self):
        agent_role = _ensure_role("agent")
        RolePermission.objects.filter(
            role=agent_role, permission__codename=ATTACH_LEAVE_FILES_PERMISSION
        ).delete()
        invalidate_role_permissions_cache("agent")
        cache.clear()

        agent, profile = self.make_user("agent.noperm", role="agent", hire_days_ago=30)
        if profile.role_obj_id != agent_role.id:
            profile.role_obj = agent_role
            profile.save(update_fields=["role_obj"])

        self.assertFalse(
            RolePermission.objects.filter(
                role=agent_role, permission__codename=ATTACH_LEAVE_FILES_PERMISSION
            ).exists()
        )
        self.client.login(username="agent.noperm", password="Password!2027")

        upload = SimpleUploadedFile("scan.jpg", b"\xff\xd8\xff\xd9", content_type="image/jpeg")
        resp = self.client.post(
            reverse("agent_dashboard"), self._weekend_payload(attachment=upload)
        )
        self.assertIn(resp.status_code, (200, 302))
        if resp.status_code == 302:
            self.assertRedirectsToTab(resp, "agent_dashboard", tab="booking")
        self.assertFalse(
            LeaveRequestAttachment.objects.filter(leave_request__user=agent).exists()
        )

    def test_download_permissions_and_cancel_cleanup(self):
        _grant_permission("agent", ATTACH_LEAVE_FILES_PERMISSION, "Attach leave files")
        owner, _ = self.make_user("agent.owner", program="Customer Care", hire_days_ago=30)
        self.make_user("agent.other", program="Customer Care", hire_days_ago=30)
        self.make_user("ops.viewer", role="ops_manager", programs="Customer Care")

        sat, sun = _next_weekend_range()
        req = LeaveRequest.objects.create(
            user=owner,
            leave_type="bereavement",
            start_date=sat,
            end_date=sun,
            days=2,
            status="pending",
        )
        upload = SimpleUploadedFile("note.png", b"\x89PNG\r\n\x1a\n", content_type="image/png")
        att = LeaveRequestAttachment.objects.create(
            leave_request=req, uploaded_by=owner, file=upload
        )
        stored_name = att.file.name

        url = reverse("download_leave_attachment", args=[req.pk])

        self.client.login(username="agent.other", password="Password!2027")
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.logout()

        self.client.login(username="ops.viewer", password="Password!2027")
        dl_resp = self.client.get(url)
        self.assertEqual(dl_resp.status_code, 200)
        dl_resp.close()
        self.client.logout()

        self.client.login(username="agent.owner", password="Password!2027")
        cancel_resp = self.client.post(reverse("cancel_request", args=[req.pk]))
        self.assertRedirectsToTab(cancel_resp, "agent_dashboard", tab="history")
        self.assertFalse(LeaveRequestAttachment.objects.filter(pk=att.pk).exists())
        self.assertFalse(att.file.storage.exists(stored_name))


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    DEFAULT_FROM_EMAIL="kwamewaters25@gmail.com",
)
class LeaveEmailNotificationTests(BaseDeskEscapeTestCase):
    def _all_recipients(self):
        addrs = set()
        for msg in mail.outbox:
            for r in msg.to:
                addrs.add(r.lower())
        return addrs

    def test_booking_emails_route_to_ops_tl_and_hr_and_ops_approval_forwards_to_scheduler(self):
        agent, _ = self.make_user("agent.mail", program="Customer Care", hire_days_ago=30)
        ops, _ = self.make_user("ops.mail", role="ops_manager", programs="Customer Care")
        tl, _ = self.make_user("tl.mail", role="team_leader", programs="Customer Care")
        sched, _ = self.make_user("sched.mail", role="scheduler", programs="Customer Care")
        hr, _ = self.make_user("hr.mail", role="hr", programs="Customer Care")

        sat, sun = _next_weekend_range()
        self.client.login(username="agent.mail", password="Password!2027")

        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(
                reverse("agent_dashboard"),
                {
                    "leave_type": "bereavement",
                    "start_date": sat.isoformat(),
                    "end_date": sun.isoformat(),
                    "agent_comment": "Booking email check",
                },
            )
        self.assertRedirectsToTab(resp, "agent_dashboard", tab="booking")

        recipients = self._all_recipients()
        self.assertIn(ops.email.lower(), recipients)
        self.assertIn(tl.email.lower(), recipients)
        self.assertIn(hr.email.lower(), recipients)
        self.assertNotIn(sched.email.lower(), recipients)

        mail.outbox.clear()
        leave_req = LeaveRequest.objects.get(user=agent)

        self.client.logout()
        self.client.login(username="ops.mail", password="Password!2027")
        with self.captureOnCommitCallbacks(execute=True):
            ops_resp = self.client.post(
                reverse("ops_review_leave", args=[leave_req.pk]),
                {"action": "approve", "note": "Forwarding to scheduler"},
            )
        self.assertRedirectsToTab(ops_resp, "ops_dashboard", tab="pending")

        forwarded_recipients = self._all_recipients()
        self.assertIn(sched.email.lower(), forwarded_recipients)
        self.assertIn(tl.email.lower(), forwarded_recipients)
        self.assertNotIn(hr.email.lower(), forwarded_recipients)
        self.assertNotIn(ops.email.lower(), forwarded_recipients)

    def test_ops_rejection_emails_user_and_scheduler_approval_emails_stakeholders(self):
        agent, _ = self.make_user("agent.dec", program="Customer Care", hire_days_ago=30)
        ops, _ = self.make_user("ops.dec", role="ops_manager", programs="Customer Care")
        tl, _ = self.make_user("tl.dec", role="team_leader", programs="Customer Care")
        sched, _ = self.make_user("sched.dec", role="scheduler", programs="Customer Care")
        hr, _ = self.make_user("hr.dec", role="hr", programs="Customer Care")

        start = date.today() + timedelta(days=20)
        req_reject = LeaveRequest.objects.create(
            user=agent,
            leave_type="annual",
            start_date=start,
            end_date=start + timedelta(days=1),
            days=2,
            status="pending",
        )

        self.client.login(username="ops.dec", password="Password!2027")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                reverse("ops_review_leave", args=[req_reject.pk]),
                {"action": "reject", "note": "Peak coverage"},
            )
        self.assertIn(agent.email.lower(), self._all_recipients())

        mail.outbox.clear()
        req_approve = LeaveRequest.objects.create(
            user=agent,
            leave_type="annual",
            start_date=start + timedelta(days=10),
            end_date=start + timedelta(days=11),
            days=2,
            status="ops_approved",
            ops_reviewer=ops,
        )

        self.client.logout()
        self.client.login(username="sched.dec", password="Password!2027")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                reverse("scheduler_review_leave", args=[req_approve.pk]),
                {"action": "approve", "note": "Approved"},
            )

        recipients = self._all_recipients()
        for expected in (agent.email, ops.email, tl.email, hr.email):
            self.assertIn(expected.lower(), recipients)

    def test_manual_leave_emails_agent_ops_tl_and_hr(self):
        agent, _ = self.make_user("agent.man", program="Customer Care", hire_days_ago=240)
        ops, _ = self.make_user("ops.man", role="ops_manager", programs="Customer Care")
        tl, _ = self.make_user("tl.man", role="team_leader", programs="Customer Care")
        hr, _ = self.make_user("hr.man", role="hr", programs="Customer Care")

        start = date.today() + timedelta(days=20)
        self.client.login(username="ops.man", password="Password!2027")

        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(
                reverse("add_manual_leave"),
                {
                    "agent": agent.pk,
                    "leave_type": "annual",
                    "start_date": start.isoformat(),
                    "end_date": (start + timedelta(days=1)).isoformat(),
                    "note": "Manual entry test",
                },
            )
        self.assertRedirectsToTab(resp, "ops_dashboard", tab="manual")
        msgs = [m.message for m in getattr(resp.wsgi_request, "_messages", [])]
        self.assertTrue(
            LeaveRequest.objects.filter(user=agent, status="approved").exists(),
            msg=f"No LeaveRequest created. messages={msgs}",
        )

        recipients = self._all_recipients()
        for expected in (agent.email, ops.email, tl.email, hr.email):
            self.assertIn(expected.lower(), recipients)

    def test_invalid_email_and_smtp_failure_do_not_block_leave_flow(self):
        agent, _ = self.make_user(
            "agent.badmail", email="not-an-email", program="Customer Care", hire_days_ago=30
        )
        ops, _ = self.make_user("ops.badmail", role="ops_manager", programs="Customer Care")
        self.make_user("tl.badmail", role="team_leader", programs="Customer Care")
        self.make_user("hr.badmail", role="hr", programs="Customer Care")

        sat, sun = _next_weekend_range()
        self.client.login(username="agent.badmail", password="Password!2027")

        with patch("django.core.mail.EmailMultiAlternatives.send", side_effect=RuntimeError("SMTP down")):
            with self.captureOnCommitCallbacks(execute=True):
                resp = self.client.post(
                    reverse("agent_dashboard"),
                    {
                        "leave_type": "bereavement",
                        "start_date": sat.isoformat(),
                        "end_date": sun.isoformat(),
                        "agent_comment": "Should still save",
                    },
                )

        self.assertRedirectsToTab(resp, "agent_dashboard", tab="booking")
        self.assertTrue(LeaveRequest.objects.filter(user=agent, status="pending").exists())
        self.assertTrue(Notification.objects.filter(recipient=ops).exists())


class LeaveFormDraftPreservationTests(BaseDeskEscapeTestCase):
    def test_staff_self_booking_preserves_draft_on_error_and_clears_on_success(self):
        rta, _ = self.make_user("rta.draft", role="real_time_analyst", programs="Customer Care")
        supervisor, _ = self.make_user("sup.draft", role="ops_manager", programs="Customer Care")
        rta.profile.leave_supervisor = supervisor
        rta.profile.save(update_fields=["leave_supervisor"])

        self.client.login(username="rta.draft", password="Password!2027")

        start = date.today() + timedelta(days=20)
        end = start + timedelta(days=1)

        bad_resp = self.client.post(
            reverse("book_own_leave"),
            {
                "leave_type": "annual",
                "start_date": end.isoformat(),
                "end_date": start.isoformat(),
                "agent_comment": "Keep my draft comment",
                "return_tab": "request",
            },
        )
        self.assertRedirectsToTab(bad_resp, "staff_dashboard", tab="request")

        dash_after_error = self.client.get(reverse("staff_dashboard"))
        self.assertEqual(dash_after_error.status_code, 200)
        self.assertContains(dash_after_error, "Keep my draft comment")
        self.assertEqual(
            dash_after_error.context["self_form"].data.get("agent_comment"),
            "Keep my draft comment",
        )

        dash_clean = self.client.get(reverse("staff_dashboard"))
        self.assertIsNone(dash_clean.context["self_form"].data.get("agent_comment"))

        ok_resp = self.client.post(
            reverse("book_own_leave"),
            {
                "leave_type": "annual",
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "agent_comment": "Valid request",
                "return_tab": "request",
            },
        )
        self.assertRedirectsToTab(ok_resp, "staff_dashboard", tab="request")
        self.assertTrue(LeaveRequest.objects.filter(user=rta, status="pending").exists())

        dash_after_ok = self.client.get(reverse("staff_dashboard"))
        self.assertIsNone(dash_after_ok.context["self_form"].data.get("agent_comment"))

    def test_ops_manual_leave_preserves_draft_on_error_and_clears_on_success(self):
        agent, _ = self.make_user("agent.man.draft", program="Customer Care", hire_days_ago=240)
        self.make_user("ops.man.draft", role="ops_manager", programs="Customer Care")
        self.client.login(username="ops.man.draft", password="Password!2027")

        start = date.today() + timedelta(days=20)
        end = start + timedelta(days=1)

        bad_resp = self.client.post(
            reverse("add_manual_leave"),
            {
                "agent": agent.pk,
                "leave_type": "annual",
                "start_date": end.isoformat(),
                "end_date": start.isoformat(),
                "days": "5",
                "note": "Emergency PTOUP note",
                "return_tab": "manual",
            },
        )
        self.assertRedirectsToTab(bad_resp, "ops_dashboard", tab="manual")

        dash_error = self.client.get(reverse("ops_dashboard"))
        self.assertEqual(dash_error.status_code, 200)
        self.assertEqual(dash_error.context["manual_form"].data.get("note"), "Emergency PTOUP note")

        ok_resp = self.client.post(
            reverse("add_manual_leave"),
            {
                "agent": agent.pk,
                "leave_type": "annual",
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "days": "2",
                "note": "Approved manual PTOUP",
                "return_tab": "manual",
            },
        )
        self.assertRedirectsToTab(ok_resp, "ops_dashboard", tab="manual")
        self.assertTrue(LeaveRequest.objects.filter(user=agent, status="approved").exists())

        dash_after_ok = self.client.get(reverse("ops_dashboard"))
        self.assertIsNone(dash_after_ok.context["manual_form"].data.get("note"))


class SeniorOpsLeaveHistoryAndExportTests(BaseDeskEscapeTestCase):
    def test_senior_ops_sees_all_stages_and_can_export_filtered_csv(self):
        agent_in_scope, _ = self.make_user("agent.sc", program="ConverseNow", hire_days_ago=365)
        agent_out_scope, _ = self.make_user("agent.out", program="OtherProgram", hire_days_ago=365)
        self.make_user(
            "sr.ops.hist",
            role="senior_operations_manager",
            programs="ConverseNow",
        )

        base_start = date.today() + timedelta(days=30)
        for offset, status in [
            (0, "pending"),
            (5, "ops_approved"),
            (10, "approved"),
            (15, "rejected"),
        ]:
            LeaveRequest.objects.create(
                user=agent_in_scope,
                leave_type="annual",
                start_date=base_start + timedelta(days=offset),
                end_date=base_start + timedelta(days=offset + 1),
                days=2,
                status=status,
            )

        LeaveRequest.objects.create(
            user=agent_out_scope,
            leave_type="annual",
            start_date=base_start + timedelta(days=20),
            end_date=base_start + timedelta(days=21),
            days=2,
            status="approved",
        )

        self.client.login(username="sr.ops.hist", password="Password!2027")
        dash_resp = self.client.get(reverse("ops_dashboard"))
        self.assertEqual(dash_resp.status_code, 200)
        self.assertContains(dash_resp, "Download Leave History (CSV)")
        self.assertContains(dash_resp, "ConverseNow")
        self.assertEqual(len(dash_resp.context["leave_history"]), 4)

        csv_resp = self.client.get(
            reverse("export_ops_leave_history_csv"),
            {"status": "ops_approved"},
        )
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn("text/csv", csv_resp["Content-Type"])

        rows = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8"))))
        self.assertGreaterEqual(len(rows), 2)
        header = rows[0]
        status_idx = header.index("status")
        username_idx = header.index("username")
        for row in rows[1:]:
            self.assertEqual(row[username_idx], "agent.sc")
            self.assertEqual(row[status_idx], "Forwarded to Scheduler")


class LeaveHistoryRangeAndClearTests(BaseDeskEscapeTestCase):
    def test_hr_csv_overlap_filter_and_status_label(self):
        hr_user, _ = self.make_user("hr.range", role="hr_head")
        agent_a, _ = self.make_user("agent.range.a", program="Alpha")
        agent_b, _ = self.make_user("agent.range.b", program="Beta")

        today = date.today()
        LeaveRequest.objects.create(
            user=agent_a,
            leave_type="annual",
            start_date=today - timedelta(days=10),
            end_date=today + timedelta(days=5),
            days=5,
            status="ops_approved",
        )
        LeaveRequest.objects.create(
            user=agent_b,
            leave_type="annual",
            start_date=today + timedelta(days=60),
            end_date=today + timedelta(days=65),
            days=6,
            status="rejected",
        )

        self.client.login(username="hr.range", password="Password!2027")
        start = (today - timedelta(days=20)).isoformat()
        end = (today - timedelta(days=5)).isoformat()

        resp = self.client.get(
            reverse("export_hr_leave_history_csv"),
            {"start_date": start, "end_date": end},
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode("utf-8")
        self.assertIn("agent.range.a", body)
        self.assertNotIn("agent.range.b", body)
        self.assertIn(f"hr_leave_history_{start}_to_{end}.csv", resp["Content-Disposition"])

        resp_ops_status = self.client.get(
            reverse("export_hr_leave_history_csv"),
            {"status": "ops_approved"},
        )
        self.assertIn("Forwarded to Scheduler", resp_ops_status.content.decode("utf-8"))

    def test_hr_and_ops_clear_history_are_non_destructive_and_scoped(self):
        hr_user, _ = self.make_user("hr.clear", role="hr_head")
        ops_user, _ = self.make_user("ops.clear", role="ops_manager", programs="Alpha")
        agent_a, _ = self.make_user("agent.clear.a", program="Alpha")
        agent_b, _ = self.make_user("agent.clear.b", program="Beta")

        today = date.today()
        LeaveRequest.objects.create(
            user=agent_a,
            leave_type="annual",
            start_date=today + timedelta(days=5),
            end_date=today + timedelta(days=7),
            days=3,
            status="approved",
        )
        LeaveRequest.objects.create(
            user=agent_b,
            leave_type="annual",
            start_date=today + timedelta(days=10),
            end_date=today + timedelta(days=12),
            days=3,
            status="rejected",
        )

        initial_leave_count = LeaveRequest.objects.count()
        initial_audit_count = HRAuditLog.objects.count()

        self.client.login(username="hr.clear", password="Password!2027")
        hr_resp = self.client.post(
            reverse("hr_clear_leave_history"),
            {"range": "all", "return_tab": "history"},
        )
        self.assertRedirectsToTab(hr_resp, "hr_dashboard", tab="history")
        self.assertEqual(LeaveRequest.objects.count(), initial_leave_count)
        self.assertEqual(
            DismissedLeaveHistory.objects.filter(
                user=hr_user, scope=DismissedLeaveHistory.SCOPE_HR
            ).count(),
            initial_leave_count,
        )
        self.assertGreater(HRAuditLog.objects.count(), initial_audit_count)
        self.client.logout()

        audit_before_ops = HRAuditLog.objects.count()
        self.client.login(username="ops.clear", password="Password!2027")
        ops_resp = self.client.post(
            reverse("ops_clear_rejected_history"),
            {"range": "all", "return_tab": "leave-history"},
        )
        self.assertRedirectsToTab(ops_resp, "ops_dashboard", tab="leave-history")
        self.assertEqual(LeaveRequest.objects.count(), initial_leave_count)
        self.assertEqual(
            DismissedLeaveHistory.objects.filter(
                user=ops_user, scope=DismissedLeaveHistory.SCOPE_OPS
            ).count(),
            1,
        )
        self.assertEqual(HRAuditLog.objects.count(), audit_before_ops)


class RejectedLeaveDeletionTests(BaseDeskEscapeTestCase):
    def setUp(self):
        super().setUp()
        self._media_dir = tempfile.TemporaryDirectory()
        self._media_override = override_settings(MEDIA_ROOT=self._media_dir.name)
        self._media_override.enable()

    def tearDown(self):
        self._media_override.disable()
        self._media_dir.cleanup()
        super().tearDown()

    def _create_leave(self, user, status, day_offset=20, with_attachment=False, ops_note=""):
        start = date.today() + timedelta(days=day_offset)
        req = LeaveRequest.objects.create(
            user=user,
            leave_type="annual",
            start_date=start,
            end_date=start + timedelta(days=1),
            days=2,
            status=status,
            ops_note=ops_note,
        )
        if with_attachment:
            upload = SimpleUploadedFile("proof.pdf", b"%PDF-1.4 data", content_type="application/pdf")
            LeaveRequestAttachment.objects.create(leave_request=req, uploaded_by=user, file=upload)
        return req

    def test_scheduler_dismisses_history_across_statuses_and_excludes_manual_entries(self):
        agent_in, _ = self.make_user("agent.sched.in", program="Customer Care")
        agent_out, _ = self.make_user("agent.sched.out", program="OtherProgram")
        sched, _ = self.make_user("sched.del", role="scheduler", programs="Customer Care")

        rej_in_1 = self._create_leave(agent_in, "rejected", 20, with_attachment=True)
        rej_in_2 = self._create_leave(agent_in, "rejected", 30)
        approved_in = self._create_leave(agent_in, "approved", 40)
        manual_om = self._create_leave(agent_in, "approved", 45, ops_note="[Manual OM Entry] Walk-in")
        manual_tl = self._create_leave(agent_in, "approved", 48, ops_note="[Manual TL Entry] Coverage")
        rej_out = self._create_leave(agent_out, "rejected", 50)

        self.client.login(username="sched.del", password="Password!2027")

        dash_resp = self.client.get(reverse("scheduler_dashboard"))
        self.assertEqual(dash_resp.status_code, 200)
        visible_ids = {r.id for r in dash_resp.context["leave_history"]}
        self.assertNotIn(manual_om.id, visible_ids)
        self.assertNotIn(manual_tl.id, visible_ids)
        self.assertIn(approved_in.id, visible_ids)

        forbidden_resp = self.client.post(
            reverse("scheduler_delete_rejected_leave", args=[rej_out.pk]),
            {"return_tab": "leave-history"},
        )
        self.assertEqual(forbidden_resp.status_code, 403)
        self.assertFalse(
            DismissedLeaveHistory.objects.filter(
                user=sched,
                leave_request=rej_out,
                scope=DismissedLeaveHistory.SCOPE_SCHEDULER,
            ).exists()
        )

        del_resp = self.client.post(
            reverse("scheduler_delete_rejected_leave", args=[rej_in_1.pk]),
            {"return_tab": "rejected-leaves"},
        )
        self.assertRedirectsToTab(del_resp, "scheduler_dashboard", tab="rejected-leaves")
        self.assertTrue(LeaveRequest.objects.filter(pk=rej_in_1.pk).exists())
        self.assertTrue(LeaveRequestAttachment.objects.filter(leave_request=rej_in_1).exists())
        self.assertTrue(
            DismissedLeaveHistory.objects.filter(
                user=sched,
                leave_request=rej_in_1,
                scope=DismissedLeaveHistory.SCOPE_SCHEDULER,
            ).exists()
        )

        del_approved_resp = self.client.post(
            reverse("scheduler_delete_rejected_leave", args=[approved_in.pk]),
            {"return_tab": "confirmed-leaves"},
        )
        self.assertRedirectsToTab(del_approved_resp, "scheduler_dashboard", tab="confirmed-leaves")
        self.assertTrue(LeaveRequest.objects.filter(pk=approved_in.pk).exists())

        clear_resp = self.client.post(
            reverse("scheduler_clear_rejected_history"),
            {"return_tab": "leave-history"},
        )
        self.assertRedirectsToTab(clear_resp, "scheduler_dashboard", tab="leave-history")
        self.assertTrue(
            DismissedLeaveHistory.objects.filter(
                user=sched,
                leave_request=rej_in_2,
                scope=DismissedLeaveHistory.SCOPE_SCHEDULER,
            ).exists()
        )
        self.assertFalse(
            DismissedLeaveHistory.objects.filter(
                user=sched,
                leave_request=manual_om,
                scope=DismissedLeaveHistory.SCOPE_SCHEDULER,
            ).exists()
        )
        self.assertFalse(
            DismissedLeaveHistory.objects.filter(
                user=sched,
                leave_request=manual_tl,
                scope=DismissedLeaveHistory.SCOPE_SCHEDULER,
            ).exists()
        )
        self.assertTrue(LeaveRequest.objects.filter(pk=rej_out.pk).exists())

    def test_ops_dismisses_history_across_statuses_and_read_only_is_blocked(self):
        agent_in, _ = self.make_user("agent.ops.in", program="Customer Care")
        agent_out, _ = self.make_user("agent.ops.out", program="OtherProgram")
        ops, _ = self.make_user("ops.del", role="ops_manager", programs="Customer Care")
        self.make_user("ops.all", role="ops_manager", programs="")

        rej_in_1 = self._create_leave(agent_in, "rejected", 20, with_attachment=True)
        rej_in_2 = self._create_leave(agent_in, "rejected", 30)
        pending_in = self._create_leave(agent_in, "pending", 40)
        rej_out = self._create_leave(agent_out, "rejected", 50)

        self.client.login(username="ops.all", password="Password!2027")
        self.assertEqual(
            self.client.post(reverse("ops_delete_rejected_leave", args=[rej_in_1.pk])).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(reverse("ops_clear_rejected_history")).status_code,
            403,
        )
        self.client.logout()

        self.client.login(username="ops.del", password="Password!2027")
        self.assertEqual(
            self.client.post(reverse("ops_delete_rejected_leave", args=[rej_out.pk])).status_code,
            403,
        )

        del_resp = self.client.post(
            reverse("ops_delete_rejected_leave", args=[rej_in_1.pk]),
            {"return_tab": "leave-history"},
        )
        self.assertRedirectsToTab(del_resp, "ops_dashboard", tab="leave-history")
        self.assertTrue(LeaveRequest.objects.filter(pk=rej_in_1.pk).exists())
        self.assertTrue(LeaveRequestAttachment.objects.filter(leave_request=rej_in_1).exists())
        self.assertTrue(
            DismissedLeaveHistory.objects.filter(
                user=ops,
                leave_request=rej_in_1,
                scope=DismissedLeaveHistory.SCOPE_OPS,
            ).exists()
        )

        clear_resp = self.client.post(
            reverse("ops_clear_rejected_history"),
            {"return_tab": "leave-history"},
        )
        self.assertRedirectsToTab(clear_resp, "ops_dashboard", tab="leave-history")
        for req in (rej_in_2, pending_in):
            self.assertTrue(LeaveRequest.objects.filter(pk=req.pk).exists())
            self.assertTrue(
                DismissedLeaveHistory.objects.filter(
                    user=ops,
                    leave_request=req,
                    scope=DismissedLeaveHistory.SCOPE_OPS,
                ).exists()
            )
        self.assertFalse(
            DismissedLeaveHistory.objects.filter(
                user=ops,
                leave_request=rej_out,
                scope=DismissedLeaveHistory.SCOPE_OPS,
            ).exists()
        )


class StaffHistoryDismissalTests(BaseDeskEscapeTestCase):
    def setUp(self):
        super().setUp()
        self._media_dir = tempfile.TemporaryDirectory()
        self._media_override = override_settings(MEDIA_ROOT=self._media_dir.name)
        self._media_override.enable()

    def tearDown(self):
        self._media_override.disable()
        self._media_dir.cleanup()
        super().tearDown()

    def _create_leave(self, user, status, day_offset=20, with_attachment=False):
        start = date.today() + timedelta(days=day_offset)
        req = LeaveRequest.objects.create(
            user=user,
            leave_type="annual",
            start_date=start,
            end_date=start + timedelta(days=1),
            days=2,
            status=status,
        )
        if with_attachment:
            upload = SimpleUploadedFile("staff_note.pdf", b"%PDF-1.4 data", content_type="application/pdf")
            LeaveRequestAttachment.objects.create(leave_request=req, uploaded_by=user, file=upload)
        return req

    def test_support_staff_roles_can_dismiss_and_clear_own_history_without_db_delete(self):
        for role_slug in ("real_time_analyst", "quality_analyst", "trainer"):
            staff, _ = self.make_user(f"{role_slug}.user", role=role_slug)
            other, _ = self.make_user(f"{role_slug}.other", role=role_slug)

            own_approved = self._create_leave(staff, "approved", 20, with_attachment=True)
            own_rejected = self._create_leave(staff, "rejected", 30)
            other_leave = self._create_leave(other, "approved", 40)

            self.client.login(username=staff.username, password="Password!2027")

            other_resp = self.client.post(
                reverse("staff_delete_leave_history", args=[other_leave.pk]),
                {"return_tab": "history"},
            )
            self.assertEqual(other_resp.status_code, 404)
            self.assertFalse(
                DismissedLeaveHistory.objects.filter(
                    user=staff,
                    leave_request=other_leave,
                    scope=DismissedLeaveHistory.SCOPE_STAFF,
                ).exists()
            )

            del_resp = self.client.post(
                reverse("staff_delete_leave_history", args=[own_approved.pk]),
                {"return_tab": "history"},
            )
            self.assertRedirectsToTab(del_resp, "staff_dashboard", tab="history")
            self.assertTrue(LeaveRequest.objects.filter(pk=own_approved.pk).exists())
            self.assertTrue(LeaveRequestAttachment.objects.filter(leave_request=own_approved).exists())
            self.assertTrue(
                DismissedLeaveHistory.objects.filter(
                    user=staff,
                    leave_request=own_approved,
                    scope=DismissedLeaveHistory.SCOPE_STAFF,
                ).exists()
            )

            dash_after_del = self.client.get(reverse("staff_dashboard"))
            self.assertEqual(dash_after_del.status_code, 200)
            visible_ids = {r.id for r in dash_after_del.context["history"]}
            self.assertNotIn(own_approved.id, visible_ids)
            self.assertIn(own_rejected.id, visible_ids)

            clear_resp = self.client.post(
                reverse("staff_clear_leave_history"),
                {"return_tab": "history"},
            )
            self.assertRedirectsToTab(clear_resp, "staff_dashboard", tab="history")
            self.assertTrue(LeaveRequest.objects.filter(pk=own_rejected.pk).exists())
            self.assertTrue(
                DismissedLeaveHistory.objects.filter(
                    user=staff,
                    leave_request=own_rejected,
                    scope=DismissedLeaveHistory.SCOPE_STAFF,
                ).exists()
            )

            dash_after_clear = self.client.get(reverse("staff_dashboard"))
            self.assertEqual(dash_after_clear.context["history"], [])
            self.client.logout()