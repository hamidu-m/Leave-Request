import os

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from .leave_logic import LEAVE_LABELS

MAX_LEAVE_ATTACHMENT_BYTES = 10 * 1024 * 1024
ALLOWED_LEAVE_ATTACHMENT_EXTENSIONS = {".jpg", ".jpeg", ".png", ".pdf"}
ALLOWED_LEAVE_ATTACHMENT_CONTENT_TYPES = {
    "image/jpeg",
    "image/png",
    "application/pdf",
}

SECURITY_QUESTION_CHOICES = [
    ("first_school", "What was the name of your first school?"),
    ("birth_city", "In what city were you born?"),
    ("first_pet", "What was the name of your first pet?"),
    ("mothers_maiden", "What is your mother's maiden name?"),
    ("favorite_teacher", "Who was your favorite teacher?"),
    ("first_job", "What was your first job or internship title?"),
]


def validate_leave_attachment_file(file_obj) -> None:
    if not file_obj:
        return

    original_name = getattr(file_obj, "name", "") or ""
    ext = os.path.splitext(original_name)[1].lower()
    if ext not in ALLOWED_LEAVE_ATTACHMENT_EXTENSIONS:
        raise ValidationError(
            "Unsupported file type. Only .jpg, .jpeg, .png, and .pdf files are allowed."
        )

    size = getattr(file_obj, "size", None)
    if size is not None and size > MAX_LEAVE_ATTACHMENT_BYTES:
        raise ValidationError("Attachment size must not exceed 10 MB.")

    content_type = (getattr(file_obj, "content_type", "") or "").lower().strip()
    if content_type and content_type not in ALLOWED_LEAVE_ATTACHMENT_CONTENT_TYPES:
        raise ValidationError(
            "Invalid file content type. Only JPEG, PNG, and PDF files are allowed."
        )


def leave_attachment_upload_to(instance, filename: str) -> str:
    ext = os.path.splitext(filename or "")[1].lower()
    if ext not in ALLOWED_LEAVE_ATTACHMENT_EXTENSIONS:
        ext = ""
    owner_id = instance.uploaded_by_id or getattr(instance.leave_request, "user_id", "anon")
    stamp = timezone.now().strftime("%Y/%m/%d")
    return f"leave_attachments/{stamp}/user_{owner_id}/leave_{instance.leave_request_id}{ext}"


class Program(models.Model):
    name = models.CharField(max_length=120, unique=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class Role(models.Model):
    class DashboardTier(models.TextChoices):
        AGENT = "agent", "Agent Dashboard"
        ADMIN = "admin", "Admin Dashboard"
        SUPERUSER = "superuser", "Superuser Dashboard"

    slug = models.SlugField(max_length=50, unique=True)
    name = models.CharField(max_length=100)
    dashboard_tier = models.CharField(
        max_length=20,
        choices=DashboardTier.choices,
        default=DashboardTier.ADMIN,
    )
    dashboard_url_name = models.CharField(max_length=100, default="admin_dashboard")
    description = models.TextField(blank=True, default="")
    annual_cap_days = models.DecimalField(
        max_digits=4,
        decimal_places=1,
        default=21.0,
    )
    is_system = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class Permission(models.Model):
    codename = models.CharField(max_length=100, unique=True)
    label = models.CharField(max_length=150)
    category = models.CharField(max_length=50, default="general")
    description = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["category", "codename"]

    def __str__(self) -> str:
        return f"{self.label} ({self.codename})"


class RolePermission(models.Model):
    role = models.ForeignKey(
        Role, on_delete=models.CASCADE, related_name="role_permissions"
    )
    permission = models.ForeignKey(
        Permission, on_delete=models.CASCADE, related_name="role_permissions"
    )
    program_scoped = models.BooleanField(
        default=False,
        help_text="When checked, enforce program filtering on users with this role for this permission.",
    )

    class Meta:
        unique_together = ("role", "permission")
        ordering = ["role__name", "permission__codename"]

    def __str__(self) -> str:
        return f"{self.role.slug} -> {self.permission.codename}"


class Profile(models.Model):
    ROLE_CHOICES = [
        ("agent", "Agent"),
        ("team_leader", "Team Leader"),
        ("real_time_analyst", "Real-Time Analyst"),
        ("quality_analyst", "Quality Analyst"),
        ("trainer", "Trainer"),
        ("ops_manager", "Operations Manager"),
        ("senior_operations_manager", "Senior Operations Manager"),
        ("scheduler", "Scheduler"),
        ("hr", "HR"),
        ("hr_head", "HR Head"),
    ]
    MULTI_PROGRAM_ROLES = (
        "ops_manager",
        "senior_operations_manager",
        "team_leader",
        "scheduler",
    )

    def is_hr_head(self):
        if self.role_obj_id and self.role_obj.slug == "hr_head":
            return True
        return self.role == "hr_head"

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    agent_id = models.CharField(max_length=20, unique=True, null=True, blank=True)
    full_name = models.CharField(max_length=100, null=True, blank=True)
    program = models.CharField(max_length=80, null=True, blank=True)
    site = models.CharField(max_length=100, blank=True, default="")
    programs = models.CharField(
        max_length=255,
        blank=True,
        help_text="Comma-separated program(s) assigned to OM, Scheduler, or TL (leave blank for all programs).",
    )
    assigned_programs = models.ManyToManyField(
        "Program",
        blank=True,
        related_name="assigned_profiles",
        help_text="Programs assigned to OM, TL, or Scheduler (empty for all programs).",
    )
    leave_supervisor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="supervised_leave_profiles",
        help_text="Assigned supervisor who approves this user's personal leave requests.",
    )
    hire_date = models.DateField(default=timezone.now)
    role = models.CharField(max_length=50, choices=ROLE_CHOICES, default="agent")
    role_obj = models.ForeignKey(
        Role,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="profiles",
    )
    must_change_password = models.BooleanField(default=False)

    def effective_role_slug(self) -> str:
        if self.role_obj_id and self.role_obj.is_active:
            return self.role_obj.slug
        return self.role

    def is_agent_profile(self) -> bool:
        if self.role_obj_id and self.role_obj.is_active:
            return self.role_obj.dashboard_tier == Role.DashboardTier.AGENT
        return self.role == "agent"

    def _role_perm_map(self) -> dict[str, bool]:
        cache = getattr(self, "_role_perm_cache", None)
        if cache is not None:
            return cache
        if not self.role_obj_id or not self.role_obj.is_active:
            cache = {}
        else:
            cache = dict(
                self.role_obj.role_permissions.values_list(
                    "permission__codename", "program_scoped"
                )
            )
        self._role_perm_cache = cache
        return cache

    def has_perm_codename(self, codename: str) -> bool:
        return codename in self._role_perm_map()

    def is_program_scoped(self, codename: str) -> bool:
        return bool(self._role_perm_map().get(codename, False))

    def assigned_program_names(self) -> list[str]:
        if self.pk:
            m2m_names = list(
                self.assigned_programs.filter(is_active=True).values_list(
                    "name", flat=True
                )
            )
            if m2m_names:
                return m2m_names
        if not self.programs:
            return []
        return [p.strip() for p in self.programs.split(",") if p.strip()]

    def sync_programs_text(self) -> None:
        if not self.pk:
            return
        names = list(
            self.assigned_programs.filter(is_active=True).values_list("name", flat=True)
        )
        new_programs = ", ".join(names)
        if self.programs != new_programs:
            self.programs = new_programs
            Profile.objects.filter(pk=self.pk).update(programs=new_programs)

    def clean(self):
        super().clean()
        if self.leave_supervisor_id and self.leave_supervisor_id == self.user_id:
            raise ValidationError(
                {"leave_supervisor": "A user cannot be their own leave supervisor."}
            )

    def save(self, *args, **kwargs):
        if self.role_obj_id and self.role_obj.slug:
            self.role = self.role_obj.slug
        super().save(*args, **kwargs)

    def __str__(self):
        label = self.full_name or self.user.get_full_name() or self.user.username
        id_str = f" [{self.agent_id}]" if self.agent_id else ""
        role_label = self.role_obj.name if self.role_obj_id else self.get_role_display()
        return f"{label}{id_str} ({role_label})"


class LeaveRequest(models.Model):
    LEAVE_TYPE_CHOICES = list(LEAVE_LABELS.items())
    STATUS_CHOICES = [
        ("pending", "Pending (Ops Manager)"),
        ("ops_approved", "Approved by Ops (Awaiting Scheduler)"),
        ("approved", "Approved"),
        ("rejected", "Rejected"),
        ("cancelled", "Cancelled"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="leave_requests"
    )
    leave_type = models.CharField(max_length=20, choices=LEAVE_TYPE_CHOICES)
    start_date = models.DateField()
    end_date = models.DateField()
    days = models.PositiveIntegerField(help_text="Days included in the leave range")
    agent_comment = models.TextField(blank=True, default="")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending")
    created_at = models.DateTimeField(auto_now_add=True)

    # Layer 1: Operations Manager Audit
    ops_reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="ops_reviewed_leaves",
    )
    ops_reviewed_at = models.DateTimeField(null=True, blank=True)
    ops_note = models.CharField(max_length=255, blank=True)

    # Layer 2: Scheduler Final Audit
    scheduler_reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="scheduler_reviewed_leaves",
    )
    scheduler_reviewed_at = models.DateTimeField(null=True, blank=True)
    scheduler_note = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.user.username}: {self.get_leave_type_display()} {self.start_date} to {self.end_date}"


class DismissedLeaveHistory(models.Model):
    SCOPE_OPS = "ops"
    SCOPE_SCHEDULER = "scheduler"
    SCOPE_STAFF = "staff"
    SCOPE_HR = "hr"
    SCOPE_CHOICES = [
        (SCOPE_OPS, "Operations Dashboard"),
        (SCOPE_SCHEDULER, "Scheduler Dashboard"),
        (SCOPE_STAFF, "Staff Dashboard"),
        (SCOPE_HR, "HR Dashboard"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="dismissed_leave_history",
    )
    leave_request = models.ForeignKey(
        LeaveRequest,
        on_delete=models.CASCADE,
        related_name="dismissals",
    )
    scope = models.CharField(max_length=20, choices=SCOPE_CHOICES)
    dismissed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("user", "leave_request", "scope")
        ordering = ["-dismissed_at"]

    def __str__(self) -> str:
        return f"Dismissed({self.scope}) user={self.user_id} leave={self.leave_request_id}"


class LeaveRequestAttachment(models.Model):
    leave_request = models.OneToOneField(
        LeaveRequest,
        on_delete=models.CASCADE,
        related_name="attachment",
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="uploaded_leave_attachments",
    )
    file = models.FileField(
        upload_to=leave_attachment_upload_to,
        validators=[validate_leave_attachment_file],
    )
    original_name = models.CharField(max_length=255, blank=True, default="")
    content_type = models.CharField(max_length=100, blank=True, default="")
    file_size = models.PositiveIntegerField(default=0)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-uploaded_at"]

    def clean(self):
        super().clean()
        if self.file:
            validate_leave_attachment_file(self.file)

    def save(self, *args, **kwargs):
        if self.file:
            if not self.original_name:
                self.original_name = os.path.basename(getattr(self.file, "name", "") or "")
            if not self.content_type:
                self.content_type = (
                    getattr(getattr(self.file, "file", None), "content_type", "") or ""
                )[:100]
            size = getattr(self.file, "size", None)
            if size is not None:
                self.file_size = int(size)
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        storage = self.file.storage if self.file else None
        name = self.file.name if self.file else ""
        super().delete(*args, **kwargs)
        if storage and name and storage.exists(name):
            storage.delete(name)

    def __str__(self) -> str:
        label = self.original_name or os.path.basename(self.file.name or "")
        return f"Attachment({label}) for LeaveRequest#{self.leave_request_id}"


class HRAuditLog(models.Model):
    ACTION_CHOICES = [
        ("onboard_agent", "Onboarded Agent"),
        ("bulk_upload", "Bulk Uploaded Agents"),
        ("edit_agent", "Edited Agent"),
        ("add_staff", "Added Staff Account"),
        ("edit_staff", "Edited Staff Account"),
        ("add_program", "Added Program"),
        ("delete_program", "Removed Program"),
        ("assign_programs", "Updated Assigned Programs"),
        ("manage_supervisors", "Updated Leave Supervisors"),
        ("manage_user_status", "Updated User Status"),
        ("update_leave_comment", "Updated Leave Comment"),
        ("dismiss_leave_history", "Dismissed Leave History Record"),
        ("clear_leave_history", "Cleared Leave History View"),
        ("create_role", "Created Role"),
        ("delete_role", "Deleted Role"),
        ("update_role_permissions", "Updated Role Permissions"),
        ("reset_security_questions", "Reset Security Q&A"),
        ("delete_user", "Deleted User"),
        ("clear_audit_logs", "Cleared Audit Logs"),
    ]

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="hr_audit_logs",
    )
    actor_display = models.CharField(max_length=150)
    action = models.CharField(max_length=40, choices=ACTION_CHOICES)
    target_username = models.CharField(max_length=150, blank=True)
    target_role = models.CharField(max_length=50, blank=True)
    details = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.actor_display} — {self.get_action_display()} ({self.target_username or 'N/A'})"


class Notification(models.Model):
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notifications",
    )
    message = models.CharField(max_length=255)
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"To {self.recipient.username}: {self.message}"


class UserSecurityQuestions(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="security_questions",
    )
    question_1 = models.CharField(max_length=64, choices=SECURITY_QUESTION_CHOICES)
    answer_1_hash = models.CharField(max_length=128)

    question_2 = models.CharField(max_length=64, choices=SECURITY_QUESTION_CHOICES)
    answer_2_hash = models.CharField(max_length=128)

    question_3 = models.CharField(max_length=64, choices=SECURITY_QUESTION_CHOICES)
    answer_3_hash = models.CharField(max_length=128)

    updated_at = models.DateTimeField(auto_now=True)

    @staticmethod
    def normalize_answer(raw: str) -> str:
        return " ".join((raw or "").strip().lower().split())

    def set_answers(self, a1: str, a2: str, a3: str) -> None:
        self.answer_1_hash = make_password(self.normalize_answer(a1))
        self.answer_2_hash = make_password(self.normalize_answer(a2))
        self.answer_3_hash = make_password(self.normalize_answer(a3))

    def verify_answers(self, a1: str, a2: str, a3: str) -> bool:
        return (
            check_password(self.normalize_answer(a1), self.answer_1_hash)
            and check_password(self.normalize_answer(a2), self.answer_2_hash)
            and check_password(self.normalize_answer(a3), self.answer_3_hash)
        )

    def __str__(self) -> str:
        return f"UserSecurityQuestions(user={self.user_id})"


class LeaveSupervisor(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="leave_supervisor_entry",
    )
    notes = models.CharField(max_length=200, blank=True, default="")
    is_active = models.BooleanField(default=True)
    added_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="added_leave_supervisors",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["user__username"]

    def __str__(self) -> str:
        return self.user.username