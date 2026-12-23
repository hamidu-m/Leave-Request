from django.contrib.auth.models import Group, Permission
from django.core.management.base import BaseCommand

from leave.permissions import ROLE_GROUPS


class Command(BaseCommand):
    help = "Create Django auth Groups and assign model permissions for DeskEscape roles."

    def handle(self, *args, **options):
        for role_key, config in ROLE_GROUPS.items():
            group, _ = Group.objects.get_or_create(name=role_key)
            perms = []
            for perm_str in config["permissions"]:
                app_label, codename = perm_str.split(".", 1)
                perm = Permission.objects.filter(
                    content_type__app_label=app_label,
                    codename=codename,
                ).first()
                if perm:
                    perms.append(perm)
                else:
                    self.stderr.write(self.style.WARNING(f"Missing permission: {perm_str}"))
            group.permissions.set(perms)
            self.stdout.write(self.style.SUCCESS(f"Synced group '{role_key}' ({len(perms)} perms)"))