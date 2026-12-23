from datetime import date, timedelta

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from .forms import LeaveRequestForm
from .leave_logic import balances_for, count_calendar_days
from .models import (
    HRAuditLog,
    LeaveRequest,
    Notification,
    Profile,
    Role,
    UserSecurityQuestions,
)


def _next_weekend_range():
    """Returns (saturday, sunday) strictly in the future."""
    today = date.today()
    days_until_sat = (5 - today.weekday()) % 7
    if days_until_sat == 0:
        days_until_sat = 7
    sat = today + timedelta(days=days_until_sat)
    return sat, sat + timedelta(days=1)


class BaseDeskEscapeTestCase(TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()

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
        agent, profile = self.make_user("agent.setup", must_change_password=True)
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

        # Valid credentials should still be blocked during the 5-minute lockout
        blocked_resp = self.client.post(
            login_url,
            {"username": "agent.throttle", "password": "Password!2027"},
        )
        self.assertEqual(blocked_resp.status_code, 429)

       # After lockout expires/clears, valid login succeeds and resets failures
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
                "leave_type": "bereavement",  # NOTICE_EXEMPT
                "start_date": sat.isoformat(),
                "end_date": sun.isoformat(),
                "agent_comment": "Weekend bereavement",
            },
        )
        self.assertRedirects(resp, reverse("agent_dashboard"))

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
        tl, _ = self.make_user("tl.booking", role="team_leader", programs="Customer Care")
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
        self.assertRedirects(resp, reverse("tl_dashboard"))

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
        self.assertRedirects(cancel_resp, reverse("agent_dashboard"))
        req.refresh_from_db()
        self.assertEqual(req.status, "cancelled")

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
        self.assertRedirects(ops_resp, reverse("ops_dashboard"))
        req2.refresh_from_db()
        self.assertEqual(req2.status, "ops_approved")
        self.assertEqual(req2.ops_reviewer, ops)

        self.client.login(username="sched.flow", password="Password!2027")
        sched_resp = self.client.post(
            reverse("scheduler_review_leave", args=[req2.pk]),
            {"action": "approve", "note": "Roster updated"},
        )
        self.assertRedirects(sched_resp, reverse("scheduler_dashboard"))
        req2.refresh_from_db()
        self.assertEqual(req2.status, "approved")
        self.assertEqual(req2.scheduler_reviewer, sched)


class RBACAndDashboardIsolationTests(BaseDeskEscapeTestCase):
    def test_agent_cannot_access_other_dashboards_or_actions(self):
        agent, _ = self.make_user("agent.rbac", role="agent")
        self.client.login(username="agent.rbac", password="Password!2027")

        for url_name in ("hr_dashboard", "ops_dashboard", "tl_dashboard", "scheduler_dashboard"):
            resp = self.client.get(reverse(url_name))
            self.assertEqual(resp.status_code, 403)

        self.assertEqual(
            self.client.post(reverse("export_hr_audit_logs_csv")).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(reverse("add_manual_leave"), {}).status_code,
            403,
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

        # Protected system role cannot be deleted
        agent_role, _ = Role.objects.get_or_create(
            slug="agent",
            defaults={
                "name": "Agent",
                "dashboard_tier": Role.DashboardTier.AGENT,
                "dashboard_url_name": "agent_dashboard",
                "annual_cap_days": 18.0,
                "is_active": True,
            },
        )
        protected_resp = self.client.post(reverse("superuser_delete_role", args=[agent_role.pk]))
        self.assertRedirects(
            protected_resp,
            f"{reverse('superuser_dashboard')}?role_id={agent_role.pk}",
        )
        self.assertTrue(Role.objects.filter(pk=agent_role.pk).exists())

        # Role in use by a profile cannot be deleted
        assigned_user, _ = self.make_user("analyst.one", role="agent")
        assigned_user.profile.role_obj = custom_role
        assigned_user.profile.role = custom_role.slug
        assigned_user.profile.save(update_fields=["role_obj", "role"])

        in_use_resp = self.client.post(reverse("superuser_delete_role", args=[custom_role.pk]))
        self.assertRedirects(
            in_use_resp,
            f"{reverse('superuser_dashboard')}?role_id={custom_role.pk}",
        )
        self.assertTrue(Role.objects.filter(pk=custom_role.pk).exists())

        # Unused custom role can be deleted
        assigned_user.profile.role_obj = agent_role
        assigned_user.profile.role = "agent"
        assigned_user.profile.save(update_fields=["role_obj", "role"])

        del_resp = self.client.post(reverse("superuser_delete_role", args=[custom_role.pk]))
        self.assertRedirects(del_resp, reverse("superuser_dashboard"))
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
        self.assertRedirects(dup_resp, reverse("hr_dashboard"))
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
        self.assertRedirects(ok_resp, reverse("hr_dashboard"))
        target_user.refresh_from_db()
        self.assertEqual(target_user.email, "new.target@ubiquity.example")
        self.assertTrue(
            HRAuditLog.objects.filter(action="edit_agent", target_username="agent.target").exists()
        )

    def test_hr_head_only_audit_csv_export(self):
        self.make_user("hr.staff", role="hr")
        self.make_user("hr.head", role="hr_head")

        self.client.login(username="hr.staff", password="Password!2027")
        self.assertEqual(self.client.get(reverse("export_hr_audit_logs_csv")).status_code, 403)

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