from django.db import migrations


def seed_roles_and_permissions(apps, schema_editor):
    Role = apps.get_model("leave", "Role")
    Permission = apps.get_model("leave", "Permission")
    RolePermission = apps.get_model("leave", "RolePermission")

    permission_specs = {
        "view_staff_dashboard": ("View Staff Dashboard", "dashboards", False),
        "book_own_leave": ("Book Own Leave", "leave", False),
        "export_approved_leaves": ("Export Approved Leaves", "exports", True),
    }

    permissions = {}
    for codename, (label, category, program_scoped) in permission_specs.items():
        perm, created = Permission.objects.get_or_create(
            codename=codename,
            defaults={"label": label, "category": category},
        )
        if not created:
            updates = []
            if not perm.label:
                perm.label = label
                updates.append("label")
            if not perm.category:
                perm.category = category
                updates.append("category")
            if updates:
                perm.save(update_fields=updates)
        permissions[codename] = (perm, program_scoped)

    role_specs = [
        (
            "real_time_analyst",
            "Real-Time Analyst",
            ["view_staff_dashboard", "book_own_leave", "export_approved_leaves"],
        ),
        (
            "quality_analyst",
            "Quality Analyst",
            ["view_staff_dashboard", "book_own_leave"],
        ),
        (
            "trainer",
            "Trainer",
            ["view_staff_dashboard", "book_own_leave"],
        ),
    ]

    for slug, name, codenames in role_specs:
        role, created = Role.objects.get_or_create(
            slug=slug,
            defaults={
                "name": name,
                "dashboard_url_name": "staff_dashboard",
                "is_active": True,
            },
        )
        if not created:
            updates = []
            if role.name != name:
                role.name = name
                updates.append("name")
            if role.dashboard_url_name != "staff_dashboard":
                role.dashboard_url_name = "staff_dashboard"
                updates.append("dashboard_url_name")
            if not role.is_active:
                role.is_active = True
                updates.append("is_active")
            if updates:
                role.save(update_fields=updates)

        for codename in codenames:
            perm, program_scoped = permissions[codename]
            RolePermission.objects.get_or_create(
                role=role,
                permission=perm,
                defaults={"program_scoped": program_scoped},
            )


class Migration(migrations.Migration):
    dependencies = [
        ("leave", "0017_profile_leave_supervisor_alter_hrauditlog_action_and_more"),
    ]

    operations = [
        migrations.RunPython(seed_roles_and_permissions, migrations.RunPython.noop),
    ]