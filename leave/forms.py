from datetime import date, timedelta
import re
from django import forms
from django.contrib.auth.forms import AuthenticationForm, UserCreationForm
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.db.models import Q
from django.db.utils import OperationalError, ProgrammingError

from .leave_logic import LEAVE_LABELS, NOTICE_DAYS, NOTICE_EXEMPT, balances_for
from .models import (
    LeaveRequest,
    LeaveSupervisor,
    MAX_LEAVE_ATTACHMENT_BYTES,
    Profile,
    Program,
    Role,
    SECURITY_QUESTION_CHOICES,
    validate_leave_attachment_file,
)
from .permissions import user_can_attach_leave_files

MAX_LEAVE_COMMENT_LENGTH = 300


def _calendar_days(start_date, end_date):
    return (end_date - start_date).days + 1


def _supervisor_queryset():
    try:
        supervisor_user_ids = LeaveSupervisor.objects.filter(
            is_active=True,
            user__is_active=True,
        ).values_list("user_id", flat=True)
        return User.objects.filter(id__in=supervisor_user_ids).order_by("username")
    except (OperationalError, ProgrammingError):
        return User.objects.filter(is_active=True).order_by("username")


def _program_queryset():
    try:
        return Program.objects.filter(is_active=True).order_by("name")
    except (OperationalError, ProgrammingError):
        return Program.objects.none()


def _validate_leave_attachment(user, cleaned_data):
    attachment = cleaned_data.get("attachment")
    if not attachment:
        return

    if not user_can_attach_leave_files(user):
        raise forms.ValidationError(
            "You do not have permission to attach files to leave requests."
        )

    validate_leave_attachment_file(attachment)


def _validate_leave_window(user, profile, data, *, require_profile=False):
    leave_type = data.get("leave_type")
    start = data.get("start_date")
    end = data.get("end_date")
    if not (leave_type and start and end):
        return data

    if end < start:
        raise forms.ValidationError("The end date cannot be before the start date.")

    if leave_type not in NOTICE_EXEMPT and start < date.today() + timedelta(days=NOTICE_DAYS):
        raise forms.ValidationError(
            f"Leave requests must be submitted at least {NOTICE_DAYS // 7} weeks in advance."
        )

    days = _calendar_days(start, end)
    overlap = LeaveRequest.objects.filter(
        user=user,
        status__in=["pending", "ops_approved", "approved"],
        start_date__lte=end,
        end_date__gte=start,
    ).exists()
    if overlap:
        raise forms.ValidationError("These dates overlap with an existing leave request.")

    if not profile:
        if require_profile:
            raise forms.ValidationError("Profile not found for your account.")
        data["days"] = days
        return data

    balances = balances_for(profile, user.leave_requests.all())
    available = balances[leave_type]["available"]
    if leave_type == "annual" and days > available:
        max_days = max(0, int(available))
        raise forms.ValidationError(
            f"Annual leave cannot exceed your accrued balance ({max_days} day(s) from {start})."
        )
    if days > available:
        raise forms.ValidationError(
            f"You requested {days} day(s) but only have {available:g} available "
            f"for {LEAVE_LABELS[leave_type]}."
        )

    data["days"] = days
    return data


class RegisterForm(UserCreationForm):
    hire_date = forms.DateField(
        label="Hire date",
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )

    class Meta(UserCreationForm.Meta):
        model = User
        fields = ("username",)

    def clean_hire_date(self):
        hire_date = self.cleaned_data["hire_date"]
        if hire_date > date.today():
            raise forms.ValidationError("Hire date cannot be in the future.")
        return hire_date

    def save(self, commit=True):
        user = super().save(commit=commit)
        if commit:
            Profile.objects.create(user=user, hire_date=self.cleaned_data["hire_date"])
        return user


class _BaseSelfLeaveForm(forms.Form):
    comment_placeholder = "Optional comment..."

    def __init__(self, *args, user=None, profile=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.profile = profile
        self.fields["agent_comment"].widget.attrs["placeholder"] = self.comment_placeholder
        self.can_attach_files = user_can_attach_leave_files(user)
        if "attachment" in self.fields and not self.can_attach_files:
            self.fields["attachment"].widget = forms.HiddenInput()

    def clean_attachment(self):
        attachment = self.cleaned_data.get("attachment")
        if attachment:
            _validate_leave_attachment(self.user, {"attachment": attachment})
        return attachment

    def clean(self):
        data = super().clean()
        _validate_leave_attachment(self.user, data)
        return _validate_leave_window(self.user, self.profile, data, require_profile=False)


class LeaveRequestForm(_BaseSelfLeaveForm):
    comment_placeholder = "Optional comment for the Ops Manager..."
    leave_type = forms.ChoiceField(
        choices=[("", "Select Leave Category...")] + list(LEAVE_LABELS.items()),
        widget=forms.Select(attrs={"class": "form-input"}),
    )
    start_date = forms.DateField(
        widget=forms.DateInput(attrs={"type": "date", "class": "form-input"}, format="%Y-%m-%d")
    )
    end_date = forms.DateField(
        widget=forms.DateInput(attrs={"type": "date", "class": "form-input"}, format="%Y-%m-%d")
    )
    agent_comment = forms.CharField(
        required=False,
        max_length=MAX_LEAVE_COMMENT_LENGTH,
        widget=forms.Textarea(
            attrs={
                "rows": 2,
                "class": "form-input",
                "maxlength": str(MAX_LEAVE_COMMENT_LENGTH),
            }
        ),
    )
    attachment = forms.FileField(
        required=False,
        help_text="Optional single file (.jpg, .jpeg, .png, .pdf, max 10 MB).",
        widget=forms.ClearableFileInput(
            attrs={
                "class": "form-input",
                "accept": ".jpg,.jpeg,.png,.pdf,image/jpeg,image/png,application/pdf",
                "data-max-size": str(MAX_LEAVE_ATTACHMENT_BYTES),
            }
        ),
    )


class SelfLeaveRequestForm(_BaseSelfLeaveForm):
    comment_placeholder = "Optional comment for your assigned supervisor..."
    leave_type = forms.ChoiceField(
        choices=[("", "Select Leave Category...")] + list(LEAVE_LABELS.items()),
        widget=forms.Select(attrs={"class": "note-input"}),
    )
    start_date = forms.DateField(
        widget=forms.DateInput(attrs={"type": "date", "class": "note-input"}, format="%Y-%m-%d")
    )
    end_date = forms.DateField(
        widget=forms.DateInput(attrs={"type": "date", "class": "note-input"}, format="%Y-%m-%d")
    )
    agent_comment = forms.CharField(
        required=False,
        max_length=MAX_LEAVE_COMMENT_LENGTH,
        widget=forms.Textarea(
            attrs={
                "rows": 2,
                "class": "note-input",
                "maxlength": str(MAX_LEAVE_COMMENT_LENGTH),
            }
        ),
    )
    attachment = forms.FileField(
        required=False,
        help_text="Optional single file (.jpg, .jpeg, .png, .pdf, max 10 MB).",
        widget=forms.ClearableFileInput(
            attrs={
                "class": "note-input",
                "accept": ".jpg,.jpeg,.png,.pdf,image/jpeg,image/png,application/pdf",
                "data-max-size": str(MAX_LEAVE_ATTACHMENT_BYTES),
            }
        ),
    )

    def clean(self):
        data = super(forms.Form, self).clean()
        _validate_leave_attachment(self.user, data)
        return _validate_leave_window(self.user, self.profile, data, require_profile=True)


TeamLeaderSelfLeaveForm = SelfLeaveRequestForm


class ManualLeaveForm(forms.Form):
    agent = forms.ModelChoiceField(
        queryset=User.objects.none(),
        empty_label="Select Agent...",
        widget=forms.Select(attrs={"class": "note-input"}),
    )
    leave_type = forms.ChoiceField(
        choices=[("annual", LEAVE_LABELS["annual"])]
        + [(k, v) for k, v in LEAVE_LABELS.items() if k != "annual"],
        widget=forms.Select(attrs={"class": "note-input"}),
    )
    start_date = forms.DateField(
        widget=forms.DateInput(attrs={"type": "date", "class": "note-input"}, format="%Y-%m-%d")
    )
    end_date = forms.DateField(
        widget=forms.DateInput(attrs={"type": "date", "class": "note-input"}, format="%Y-%m-%d")
    )
    days = forms.IntegerField(
        min_value=1,
        required=False,
        widget=forms.NumberInput(attrs={"class": "note-input", "placeholder": "Auto"}),
    )
    note = forms.CharField(
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"class": "note-input", "placeholder": "PTOUP/PTOPP/PTOUU..."}),
    )

    def __init__(self, *args, agent_queryset=None, **kwargs):
        super().__init__(*args, **kwargs)
        if agent_queryset is not None:
            self.fields["agent"].queryset = agent_queryset
        else:
            self.fields["agent"].queryset = (
                User.objects.filter(
                    Q(profile__role="agent")
                    | Q(profile__role_obj__slug="agent")
                    | Q(profile__role_obj__dashboard_tier=Role.DashboardTier.AGENT)
                )
                .distinct()
                .order_by("username")
            )

    def clean(self):
        data = super().clean()
        agent = data.get("agent")
        leave_type = data.get("leave_type")
        start = data.get("start_date")
        end = data.get("end_date")
        manual_days = data.get("days")

        if not (agent and leave_type and start and end):
            return data
        if end < start:
            raise forms.ValidationError("End date cannot be before start date.")

        max_calendar_days = _calendar_days(start, end)
        if manual_days and manual_days > max_calendar_days:
            raise forms.ValidationError(
                f"Deducted days ({manual_days}) cannot exceed the date range ({max_calendar_days} days)."
            )
        days = manual_days or max_calendar_days

        overlap = LeaveRequest.objects.filter(
            user=agent,
            status__in=["pending", "ops_approved", "approved"],
            start_date__lte=end,
            end_date__gte=start,
        ).exists()
        if overlap:
            raise forms.ValidationError(
                f"{agent.username} already has a pending or approved leave overlapping those dates."
            )

        profile = getattr(agent, "profile", None)
        if profile:
            balances = balances_for(profile, agent.leave_requests.all())
            available = balances[leave_type]["available"]
            if days > available:
                raise forms.ValidationError(
                    f"{agent.username} only has {available:g} day(s) available for {LEAVE_LABELS[leave_type]} "
                    f"(attempted to deduct {days})."
                )

        data["days"] = days
        return data


class SingleAgentUploadForm(forms.Form):
    username = forms.CharField(
        max_length=150,
        label="Login Username",
        widget=forms.TextInput(attrs={"class": "note-input", "placeholder": "e.g. ama.mensah"}),
    )
    agent_id = forms.CharField(
        max_length=50,
        label="Agent ID",
        widget=forms.TextInput(attrs={"class": "note-input", "placeholder": "e.g. 1042"}),
    )
    agent_name = forms.CharField(
        max_length=150,
        label="Agent Full Name",
        widget=forms.TextInput(attrs={"class": "note-input", "placeholder": "e.g. Ama Mensah"}),
    )
    email = forms.EmailField(
        max_length=254,
        label="Email",
        widget=forms.EmailInput(attrs={"class": "note-input", "placeholder": "e.g. ama.mensah@company.com"}),
    )
    program = forms.ChoiceField(
        label="Program / Campaign",
        required=True,
        widget=forms.Select(attrs={"class": "note-input"}),
    )
    hire_date = forms.DateField(
        label="Hire Date",
        widget=forms.DateInput(attrs={"type": "date", "class": "note-input"}, format="%Y-%m-%d"),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        choices = [("", "-- Select a program --")]
        try:
            programs = _program_queryset().values_list("name", flat=True)
            choices.extend((name, name) for name in programs)
        except (OperationalError, ProgrammingError):
            pass
        self.fields["program"].choices = choices

    def clean_username(self):
        username = (self.cleaned_data.get("username") or "").strip().lower()
        if not username or " " in username or re.search(r"\d", username):
            raise forms.ValidationError("Username must be letters only with no spaces.")
        if User.objects.filter(username__iexact=username).exists():
            raise forms.ValidationError(f"Username '{username}' is already taken.")
        return username

    def clean_agent_id(self):
        agent_id = (self.cleaned_data.get("agent_id") or "").strip()
        if Profile.objects.filter(agent_id__iexact=agent_id).exists():
            raise forms.ValidationError(f"Agent ID '{agent_id}' already exists.")
        return agent_id

    def clean_agent_name(self):
        raw_name = " ".join((self.cleaned_data.get("agent_name") or "").strip().split())
        if not raw_name or re.search(r"\d", raw_name):
            raise forms.ValidationError("Agent full name is required and cannot contain numbers.")
        return re.sub(r"(^|[\s\-'])([a-z])", lambda m: m.group(1) + m.group(2).upper(), raw_name.lower())

    def clean_email(self):
        email = (self.cleaned_data.get("email") or "").strip().lower()
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError(f"Email '{email}' is already used by another account.")
        return email

    def clean_program(self):
        program = " ".join((self.cleaned_data.get("program") or "").strip().split())
        if not program:
            raise forms.ValidationError("Please select a program.")
        if not _program_queryset().filter(name__iexact=program).exists():
            raise forms.ValidationError("Selected program is not active or does not exist.")
        return program

    def clean_hire_date(self):
        hire_date = self.cleaned_data["hire_date"]
        if hire_date > date.today():
            raise forms.ValidationError("Hire date cannot be in the future.")
        return hire_date


class BulkAgentUploadForm(forms.Form):
    program = forms.ChoiceField(
        label="Program",
        required=True,
        widget=forms.Select(attrs={"class": "note-input"}),
    )
    csv_file = forms.FileField(
        label="CSV File",
        widget=forms.ClearableFileInput(attrs={"class": "note-input", "accept": ".csv"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        choices = [("", "-- Select a program --")]
        try:
            programs = _program_queryset().values_list("name", flat=True)
            choices.extend((name, name) for name in programs)
        except (OperationalError, ProgrammingError):
            pass
        self.fields["program"].choices = choices

    def clean_program(self):
        program = (self.cleaned_data.get("program") or "").strip()
        if not program:
            raise forms.ValidationError("Please select a program.")
        if not _program_queryset().filter(name__iexact=program).exists():
            raise forms.ValidationError("Selected program is not active or does not exist.")
        return program

    def clean_csv_file(self):
        f = self.cleaned_data["csv_file"]
        if not f.name.lower().endswith(".csv"):
            raise forms.ValidationError("Please upload a .csv file (Save As -> CSV UTF-8 in Excel).")
        return f


class ManualStaffCreateForm(forms.Form):
    ROLE_CHOICES = [
        ("team_leader", "Team Leader"),
        ("real_time_analyst", "Real-Time Analyst"),
        ("quality_analyst", "Quality Analyst"),
        ("trainer", "Trainer"),
        ("ops_manager", "Operations Manager"),
        ("senior_operations_manager", "Senior Operations Manager"),
        ("scheduler", "Scheduler"),
        ("hr", "HR"),
    ]

    username = forms.CharField(max_length=150)
    full_name = forms.CharField(max_length=150)
    email = forms.EmailField(max_length=254)
    role = forms.ChoiceField(choices=ROLE_CHOICES)
    leave_supervisor = forms.ModelChoiceField(
        queryset=User.objects.none(),
        required=False,
        empty_label="No supervisor assigned",
        help_text="Optional supervisor who approves this staff member's personal leave.",
    )
    assigned_programs = forms.ModelMultipleChoiceField(
        queryset=Program.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        help_text="Select one or more programs for OM, TL, or Scheduler (leave blank for all programs).",
    )
    programs = forms.CharField(
        required=False,
        help_text="Optional comma-separated programs (leave blank for all programs).",
    )
    hire_date = forms.DateField(required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["role"].choices = self._get_role_choices()
        self.fields["leave_supervisor"].queryset = _supervisor_queryset()
        self.fields["assigned_programs"].queryset = _program_queryset()

    @classmethod
    def _get_role_choices(cls):
        fallback = list(cls.ROLE_CHOICES) or [
            (slug, label) for slug, label in Profile.ROLE_CHOICES if slug != "agent"
        ]
        try:
            active_roles = list(
                Role.objects.filter(is_active=True)
                .exclude(dashboard_tier=Role.DashboardTier.AGENT)
                .exclude(slug__in=["agent", "hr_head", "admin"])
                .order_by("name")
                .values_list("slug", "name")
            )
        except (OperationalError, ProgrammingError):
            return fallback

        if not active_roles:
            return fallback

        seen_slugs = {slug.lower() for slug, _ in active_roles}
        merged = list(active_roles)
        for slug, label in fallback:
            if slug.lower() not in seen_slugs:
                merged.append((slug, label))
                seen_slugs.add(slug.lower())
        return merged

    def clean_email(self):
        email = (self.cleaned_data.get("email") or "").strip().lower()
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError(f"Email '{email}' is already used by another account.")
        return email

    def clean_username(self):
        username = (self.cleaned_data.get("username") or "").strip().lower()
        if not username or " " in username or re.search(r"\d", username):
            raise forms.ValidationError("Username must be letters only with no spaces.")
        if User.objects.filter(username__iexact=username).exists():
            raise forms.ValidationError("That username is already taken.")
        return username

    def clean_full_name(self):
        raw_name = " ".join((self.cleaned_data.get("full_name") or "").strip().split())
        if not raw_name or re.search(r"\d", raw_name):
            raise forms.ValidationError("Full name is required and cannot contain numbers.")
        return re.sub(r"(^|[\s\-'])([a-z])", lambda m: m.group(1) + m.group(2).upper(), raw_name.lower())


class StaffAssignmentForm(forms.ModelForm):
    assigned_programs = forms.ModelMultipleChoiceField(
        queryset=Program.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        help_text="Assign one or more programs (especially for OM, TL, and Scheduler).",
    )

    class Meta:
        model = Profile
        fields = ["role", "leave_supervisor", "assigned_programs"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["role"].choices = ManualStaffCreateForm._get_role_choices()
        self.fields["leave_supervisor"].queryset = _supervisor_queryset()
        self.fields["assigned_programs"].queryset = _program_queryset()

    def save(self, commit=True):
        profile = super().save(commit=commit)
        if commit:
            profile.sync_programs_text()
        return profile


class LowercaseAlphaLoginForm(AuthenticationForm):
    def clean_username(self):
        username = (self.cleaned_data.get("username") or "").strip().lower()
        if re.search(r"\d", username):
            raise forms.ValidationError("Username cannot contain numbers.")
        return username


class TeamLeaderBookLeaveForm(forms.Form):
    agent = forms.ModelChoiceField(
        queryset=User.objects.none(),
        empty_label="Select Agent...",
        widget=forms.Select(attrs={"class": "form-input"}),
    )
    leave_type = forms.ChoiceField(
        choices=[("", "Select Leave Category...")] + list(LEAVE_LABELS.items()),
        widget=forms.Select(attrs={"class": "note-input"}),
    )
    start_date = forms.DateField(
        widget=forms.DateInput(attrs={"type": "date", "class": "form-input"}, format="%Y-%m-%d")
    )
    end_date = forms.DateField(
        widget=forms.DateInput(attrs={"type": "date", "class": "form-input"}, format="%Y-%m-%d")
    )
    agent_comment = forms.CharField(
        required=False,
        max_length=MAX_LEAVE_COMMENT_LENGTH,
        widget=forms.TextInput(
            attrs={
                "placeholder": "Optional comment",
                "class": "form-input",
                "maxlength": str(MAX_LEAVE_COMMENT_LENGTH),
            }
        ),
    )
    attachment = forms.FileField(
        required=False,
        help_text="Optional single file (.jpg, .jpeg, .png, .pdf, max 10 MB).",
        widget=forms.ClearableFileInput(
            attrs={
                "class": "note-input",
                "accept": ".jpg,.jpeg,.png,.pdf,image/jpeg,image/png,application/pdf",
                "data-max-size": str(MAX_LEAVE_ATTACHMENT_BYTES),
            }
        ),
    )

    def __init__(self, *args, agent_queryset=None, actor=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.actor = actor
        self.can_attach_files = user_can_attach_leave_files(actor)
        if agent_queryset is not None:
            self.fields["agent"].queryset = agent_queryset
        if not self.can_attach_files:
            self.fields["attachment"].widget = forms.HiddenInput()

        for field in self.fields.values():
            existing = field.widget.attrs.get("class", "")
            classes = [c for c in existing.split() if c != "form-input"]
            if "note-input" not in classes:
                classes.append("note-input")
            field.widget.attrs["class"] = " ".join(classes)

    def clean_attachment(self):
        attachment = self.cleaned_data.get("attachment")
        if attachment:
            _validate_leave_attachment(self.actor, {"attachment": attachment})
        return attachment

    def clean(self):
        data = super().clean()
        agent = data.get("agent")
        profile = getattr(agent, "profile", None) if agent else None
        if agent and not profile:
            raise forms.ValidationError("Selected agent does not have a profile.")
        _validate_leave_attachment(self.actor, data)
        return _validate_leave_window(agent, profile, data, require_profile=False)


class FirstTimePasswordSetupForm(forms.Form):
    new_password1 = forms.CharField(
        label="New password",
        widget=forms.PasswordInput(attrs={"class": "note-input", "autocomplete": "new-password"}),
    )
    new_password2 = forms.CharField(
        label="Confirm new password",
        widget=forms.PasswordInput(attrs={"class": "note-input", "autocomplete": "new-password"}),
    )
    question_1 = forms.ChoiceField(choices=SECURITY_QUESTION_CHOICES, label="Security Question 1", widget=forms.Select(attrs={"class": "note-input"}))
    answer_1 = forms.CharField(label="Answer 1", widget=forms.TextInput(attrs={"class": "note-input", "autocomplete": "off"}))
    question_2 = forms.ChoiceField(choices=SECURITY_QUESTION_CHOICES, label="Security Question 2", widget=forms.Select(attrs={"class": "note-input"}))
    answer_2 = forms.CharField(label="Answer 2", widget=forms.TextInput(attrs={"class": "note-input", "autocomplete": "off"}))
    question_3 = forms.ChoiceField(choices=SECURITY_QUESTION_CHOICES, label="Security Question 3", widget=forms.Select(attrs={"class": "note-input"}))
    answer_3 = forms.CharField(label="Answer 3", widget=forms.TextInput(attrs={"class": "note-input", "autocomplete": "off"}))

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user

    def clean(self):
        cleaned = super().clean()
        p1, p2 = cleaned.get("new_password1"), cleaned.get("new_password2")
        if p1 and p2 and p1 != p2:
            self.add_error("new_password2", "Passwords do not match.")
        if p1 and self.user:
            validate_password(p1, user=self.user)
        qs = [cleaned.get("question_1"), cleaned.get("question_2"), cleaned.get("question_3")]
        if len(set(filter(None, qs))) < 3:
            raise forms.ValidationError("Please choose 3 different security questions.")
        for field in ("answer_1", "answer_2", "answer_3"):
            if not (cleaned.get(field) or "").strip():
                self.add_error(field, "Answer is required.")
        return cleaned


class SecurityQuestionPasswordChangeForm(forms.Form):
    current_password = forms.CharField(label="Current password", widget=forms.PasswordInput(attrs={"class": "note-input", "autocomplete": "current-password"}))
    answer_1 = forms.CharField(label="Answer 1", widget=forms.TextInput(attrs={"class": "note-input", "autocomplete": "off"}))
    answer_2 = forms.CharField(label="Answer 2", widget=forms.TextInput(attrs={"class": "note-input", "autocomplete": "off"}))
    answer_3 = forms.CharField(label="Answer 3", widget=forms.TextInput(attrs={"class": "note-input", "autocomplete": "off"}))
    new_password1 = forms.CharField(label="New password", widget=forms.PasswordInput(attrs={"class": "note-input", "autocomplete": "new-password"}))
    new_password2 = forms.CharField(label="Confirm new password", widget=forms.PasswordInput(attrs={"class": "note-input", "autocomplete": "new-password"}))

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user

    def clean_current_password(self):
        pwd = self.cleaned_data["current_password"]
        if not self.user.check_password(pwd):
            raise forms.ValidationError("Current password is incorrect.")
        return pwd

    def clean(self):
        cleaned = super().clean()
        p1, p2 = cleaned.get("new_password1"), cleaned.get("new_password2")
        if p1 and p2 and p1 != p2:
            self.add_error("new_password2", "Passwords do not match.")
        if p1 and self.user:
            validate_password(p1, user=self.user)
        return cleaned