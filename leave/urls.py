from django.conf import settings
from django.conf.urls.static import static
from django.contrib.auth import views as auth_views
from django.urls import path, reverse_lazy

from . import permissions as role_perms
from . import views

# Note: If this is a nested app urls.py, also export/set handler403 in your
# root project urls.py so Django uses it when DEBUG=False.
handler403 = role_perms.permission_denied_redirect_handler

urlpatterns = [
    # Core dashboards & router
    path("", views.dashboard_router, name="dashboard_router"),
    path("dashboard/", views.dashboard, name="dashboard"),
    path("agent/dashboard/", views.agent_dashboard, name="agent_dashboard"),
    path("staff/dashboard/", views.staff_dashboard, name="staff_dashboard"),
    path("admin-portal/", views.admin_dashboard, name="admin_dashboard"),
    path("team-leader/", views.team_leader_dashboard, name="tl_dashboard"),
    path("ops/", views.ops_manager_dashboard, name="ops_dashboard"),
    path("scheduler/", views.scheduler_dashboard, name="scheduler_dashboard"),

    # Superuser RBAC
    path("superuser/dashboard/", views.superuser_dashboard, name="superuser_dashboard"),
    path("superuser/roles/create/", views.superuser_create_role, name="superuser_create_role"),
    path(
        "superuser/roles/<int:role_id>/permissions/",
        views.superuser_update_role_permissions,
        name="superuser_update_role_permissions",
    ),
    path(
        "superuser/roles/<int:role_id>/delete/",
        views.superuser_delete_role,
        name="superuser_delete_role",
    ),
    path(
        "superuser/hr-head/create/",
        views.superuser_create_hr_head,
        name="superuser_create_hr_head",
    ),

    # Leave requests, reviews & comments
    path("cancel/<int:pk>/", views.cancel_request, name="cancel_request"),
    path(
        "staff/history/<int:leave_id>/delete/",
        views.staff_delete_leave_history,
        name="staff_delete_leave_history",
    ),
    path(
        "staff/history/clear/",
        views.staff_clear_leave_history,
        name="staff_clear_leave_history",
    ),
    path("manual-leave/add/", views.add_manual_leave, name="add_manual_leave"),
    path("leave/book-own/", views.book_own_leave, name="book_own_leave"),
    path("tl/book-own-leave/", views.tl_book_own_leave, name="tl_book_own_leave"),
    path("team-leader/book-leave/", views.tl_book_agent_leave, name="tl_book_agent_leave"),
    path("leave/supervisor-review/<int:leave_id>/", views.supervisor_review_leave, name="supervisor_review_leave"),
    path("ops/leave/<int:leave_id>/review/", views.ops_review_leave, name="ops_review_leave"),
    path(
        "ops/leaves/<int:leave_id>/delete-rejected/",
        views.ops_delete_rejected_leave,
        name="ops_delete_rejected_leave",
    ),
    path(
        "ops/leaves/clear-rejected/",
        views.ops_clear_rejected_history,
        name="ops_clear_rejected_history",
    ),
    path("ops/leave/<int:leave_id>/comment/", views.ops_update_leave_comment, name="ops_update_leave_comment"),
    path("scheduler/leave/<int:leave_id>/review/", views.scheduler_review_leave, name="scheduler_review_leave"),
    path(
        "scheduler/leaves/<int:leave_id>/delete-rejected/",
        views.scheduler_delete_rejected_leave,
        name="scheduler_delete_rejected_leave",
    ),
    path(
        "scheduler/leaves/clear-rejected/",
        views.scheduler_clear_rejected_history,
        name="scheduler_clear_rejected_history",
    ),
    path("scheduler/leave/<int:leave_id>/comment/", views.scheduler_update_leave_comment, name="scheduler_update_leave_comment"),

    # HR management & exports
    path("hr/", views.hr_dashboard, name="hr_dashboard"),
    path("hr/add-agent/", views.hr_add_single_agent, name="hr_add_single_agent"),
    path("hr/bulk-upload/", views.hr_bulk_upload_agents, name="hr_bulk_upload_agents"),
    path("hr/csv-template/", views.hr_download_csv_template, name="hr_download_csv_template"),
    path("hr/agent/<int:profile_id>/edit/", views.hr_edit_agent, name="hr_edit_agent"),
    path("hr/staff/add/", views.hr_add_staff, name="hr_add_staff"),
    path("hr/staff/<int:profile_id>/edit/", views.hr_edit_staff, name="hr_edit_staff"),
    path("hr/staff/<int:profile_id>/programs/remove/", views.hr_remove_staff_program, name="hr_remove_staff_program"),
    path("hr/programs/add/", views.hr_add_program, name="hr_add_program"),
    path("hr/programs/<int:program_id>/delete/", views.hr_delete_program, name="hr_delete_program"),
    path("hr/user/<int:user_id>/status/", views.hr_manage_user_status, name="hr_manage_user_status"),
    path("hr/user/<int:user_id>/delete/", views.hr_delete_user, name="hr_delete_user"),
    path(
        "hr/users/<int:user_id>/reset-security-questions/",
        views.hr_reset_security_questions,
        name="hr_reset_security_questions",
    ),
    path("hr/assign-programs/", views.hr_assign_programs, name="hr_assign_programs"),
    path("hr/assign-supervisor/", views.hr_assign_supervisor, name="hr_assign_supervisor"),
    path("hr/supervisors/add/", views.hr_add_supervisor, name="hr_add_supervisor"),
    path("hr/supervisors/<int:supervisor_id>/remove/", views.hr_remove_supervisor, name="hr_remove_supervisor"),
    path("hr/audit-logs/export/", views.export_hr_audit_logs_csv, name="export_hr_audit_logs_csv"),
    path("hr/audit-logs/clear/", views.clear_hr_audit_logs, name="clear_hr_audit_logs"),
    path("approved-leaves/export/", views.export_approved_leaves_csv, name="export_approved_leaves_csv"),
    path("hr/leave-history/export.csv", views.export_hr_leave_history_csv, name="export_hr_leave_history_csv"),
    path("ops/leave-history/export.csv", views.export_ops_leave_history_csv, name="export_ops_leave_history_csv"),

    # Notifications & attachments
    path("notifications/<int:pk>/read/", views.mark_notification_read, name="mark_notification_read"),
    path("notifications/read-all/", views.mark_notification_read, name="mark_all_notifications_read"),
    path("requests/<int:leave_id>/attachment/", views.download_leave_attachment, name="download_leave_attachment"),

    # Auth & password recovery
    path("login/", views.ThrottledLoginView.as_view(), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("register/", views.register, name="register"),
    path("forgot-password/", views.forgot_password_view, name="forgot_password"),
    path(
        "password-change/",
        views.ForcedPasswordChangeView.as_view(
            template_name="leave/password_change_form.html",
            success_url=reverse_lazy("password_change_done"),
        ),
        name="password_change",
    ),
    path(
        "password-change/done/",
        auth_views.PasswordChangeDoneView.as_view(template_name="leave/password_change_done.html"),
        name="password_change_done",
    ),
    path("password-change/questions/", views.change_password_with_questions, name="change_password_with_questions"),
    path("hr/leave-history/clear/", views.hr_clear_leave_history, name="hr_clear_leave_history"),

]

if settings.DEBUG and settings.STATIC_ROOT:
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)