from django.core.cache import cache
from django.db import migrations

ATTACH_CODENAME = "attach_leave_files"
ELIGIBLE_ROLE_SLUGS = (
    "agent",
    "team_leader",
    "real_time_analyst",
    "quality_analyst",
    "trainer",
)


def seed_attach_leave_files_permission(apps, schema_editor):
    Permission = apps.get_model("leave", "Permission")
    Role = apps.get_model("leave", "Role")
    RolePermission = apps.get_model("leave", "RolePermission")

    permission, _ = Permission.objects.get_or_create(
        codename=ATTACH_CODENAME,
        defaults={
            "label": "Attach leave files",
            "category": "leave",
        },
    )

    for slug in ELIGIBLE_ROLE_SLUGS:
        role = Role.objects.filter(slug__iexact=slug).first()
        if not role:
            continue
        RolePermission.objects.get_or_create(
            role=role,
            permission=permission,
            defaults={"program_scoped": False},
        )

    cache.clear()


def unseed_attach_leave_files_permission(apps, schema_editor):
    Permission = apps.get_model("leave", "Permission")
    RolePermission = apps.get_model("leave", "RolePermission")

    RolePermission.objects.filter(permission__codename=ATTACH_CODENAME).delete()
    Permission.objects.filter(codename=ATTACH_CODENAME).delete()
    cache.clear()


class Migration(migrations.Migration):
    dependencies = [
        ("leave", "0027_leaverequestattachment"),
    ]

    operations = [
        migrations.RunPython(
            seed_attach_leave_files_permission,
            reverse_code=unseed_attach_leave_files_permission,
        ),
    ]