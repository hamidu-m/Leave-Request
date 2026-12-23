from django.db import migrations

PERMISSIONS = [
    ("book_leave", "Book Leave", "leave", "Submit personal leave requests."),
    ("view_own_balances", "View Own Balances", "leave", "View personal leave balances."),
    ("view_admin_dashboard", "View Admin Dashboard", "admin", "Access the staff admin workspace."),
    ("approve_team_leave", "Approve Team Leave", "approvals", "Approve first-level/team leave requests."),
    ("approve_ops_leave", "Approve Ops Leave", "approvals", "Approve operations-level leave requests."),
    ("manage_agents", "Manage Agents", "hr", "Add, edit, bulk-import, or remove agents."),
    ("manage_staff", "Manage Staff", "hr", "Create and edit staff accounts."),
    ("assign_programs_supervisors", "Assign Programs & Supervisors", "hr", "Assign programs and supervisors."),
    ("reset_security_qa", "Reset Security Q&A", "security", "Reset security questions and temp password."),
    ("view_audit_log", "View Audit Log", "audit", "Inspect HR and admin audit logs."),
    ("export_reports", "Export Reports", "reports", "Export CSV leave and audit reports."),
    ("manage_roles_permissions", "Manage Roles & Permissions", "superuser", "Create roles and assign permissions."),
]

ROLE_SPECS = [
    {
        "slug": "agent",
        "name": "Agent",
        "dashboard_tier": "agent",
        "dashboard_url_name": "agent_dashboard",
        "annual_cap_days": "18.0",
        "is_system": True,
        "perms": [("book_leave", False), ("view_own_balances", False)],
    },
    {
        "slug": "team_leader",
        "name": "Team Leader",
        "dashboard_tier": "admin",
        "dashboard_url_name": "admin_dashboard",
        "annual_cap_days": "21.0",
        "is_system": True,
        "perms": [
            ("book_leave", False),
            ("view_own_balances", False),
            ("view_admin_dashboard", True),
            ("approve_team_leave", True),
        ],
    },
    {
        "slug": "real_time_analyst",
        "name": "Real-Time Analyst",
        "dashboard_tier": "admin",
        "dashboard_url_name": "admin_dashboard",
        "annual_cap_days": "21.0",
        "is_system": True,
        "perms": [("book_leave", False), ("view_own_balances", False), ("view_admin_dashboard", True)],
    },
    {
        "slug": "quality_analyst",
        "name": "Quality Analyst",
        "dashboard_tier": "admin",
        "dashboard_url_name": "admin_dashboard",
        "annual_cap_days": "21.0",
        "is_system": True,
        "perms": [("book_leave", False), ("view_own_balances", False), ("view_admin_dashboard", True)],
    },
    {
        "slug": "trainer",
        "name": "Trainer",
        "dashboard_tier": "admin",
        "dashboard_url_name": "admin_dashboard",
        "annual_cap_days": "21.0",
        "is_system": True,
        "perms": [("book_leave", False), ("view_own_balances", False), ("view_admin_dashboard", True)],
    },
    {
        "slug": "scheduler",
        "name": "Scheduler",
        "dashboard_tier": "admin",
        "dashboard_url_name": "admin_dashboard",
        "annual_cap_days": "21.0",
        "is_system": True,
        "perms": [
            ("book_leave", False),
            ("view_own_balances", False),
            ("view_admin_dashboard", True),
            ("export_reports", True),
        ],
    },
    {
        "slug": "ops_manager",
        "name": "Operations Manager",
        "dashboard_tier": "admin",
        "dashboard_url_name": "admin_dashboard",
        "annual_cap_days": "21.0",
        "is_system": True,
        "perms": [
            ("book_leave", False),
            ("view_own_balances", False),
            ("view_admin_dashboard", True),
            ("approve_team_leave", True),
            ("approve_ops_leave", True),
            ("export_reports", True),
        ],
    },
    {
        "slug": "hr",
        "name": "HR",
        "dashboard_tier": "admin",
        "dashboard_url_name": "admin_dashboard",
        "annual_cap_days": "21.0",
        "is_system": True,
        "perms": [
            ("book_leave", False),
            ("view_own_balances", False),
            ("view_admin_dashboard", False),
            ("manage_agents", False),
            ("manage_staff", False),
            ("assign_programs_supervisors", False),
            ("reset_security_qa", False),
            ("export_reports", False),
        ],
    },
    {
        "slug": "hr_head",
        "name": "HR Head",
        "dashboard_tier": "admin",
        "dashboard_url_name": "admin_dashboard",
        "annual_cap_days": "21.0",
        "is_system": True,
        "perms": [
            ("book_leave", False),
            ("view_own_balances", False),
            ("view_admin_dashboard", False),
            ("manage_agents", False),
            ("manage_staff", False),
            ("assign_programs_supervisors", False),
            ("reset_security_qa", False),
            ("view_audit_log", False),
            ("export_reports", False),
        ],
    },
]


def seed_rbac(apps, schema_editor):
    Role = apps.get_model("leave", "Role")
    Permission = apps.get_model("leave", "Permission")
    RolePermission = apps.get_model("leave", "RolePermission")
    Profile = apps.get_model("leave", "Profile")

    perm_map = {}
    for codename, label, category, description in PERMISSIONS:
        obj, _ = Permission.objects.update_or_create(
            codename=codename,
            defaults={"label": label, "category": category, "description": description},
        )
        perm_map[codename] = obj

    role_map = {}
    for spec in ROLE_SPECS:
        role_obj, _ = Role.objects.update_or_create(
            slug=spec["slug"],
            defaults={
                "name": spec["name"],
                "dashboard_tier": spec["dashboard_tier"],
                "dashboard_url_name": spec["dashboard_url_name"],
                "annual_cap_days": spec["annual_cap_days"],
                "is_system": spec["is_system"],
                "is_active": True,
            },
        )
        role_map[spec["slug"]] = role_obj

        desired_codes = set()
        for codename, program_scoped in spec["perms"]:
            perm_obj = perm_map.get(codename)
            if not perm_obj:
                continue
            desired_codes.add(codename)
            RolePermission.objects.update_or_create(
                role=role_obj,
                permission=perm_obj,
                defaults={"program_scoped": program_scoped},
            )
        RolePermission.objects.filter(role=role_obj).exclude(
            permission__codename__in=desired_codes
        ).delete()

    agent_role = role_map["agent"]
    for profile in Profile.objects.filter(role_obj__isnull=True).iterator():
        profile.role_obj = role_map.get(profile.role, agent_role)
        profile.save(update_fields=["role_obj"])


class Migration(migrations.Migration):
    dependencies = [
        ("leave", "0021_role_annual_cap_days_role_dashboard_tier_and_more"),
    ]

    operations = [
        migrations.RunPython(seed_rbac, migrations.RunPython.noop),
    ]