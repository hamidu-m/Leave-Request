from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import LeaveSupervisor, Profile

AUTO_SUPERVISOR_ROLES = {"ops_manager", "scheduler"}


@receiver(post_save, sender=Profile)
def sync_role_leave_supervisor(sender, instance: Profile, **kwargs):
    role_slug = instance.effective_role_slug()
    if role_slug not in AUTO_SUPERVISOR_ROLES:
        return

    entry, created = LeaveSupervisor.objects.get_or_create(
        user=instance.user,
        defaults={
            "is_active": True,
            "notes": "Auto-assigned by role",
        },
    )
    if not created and not entry.is_active:
        entry.is_active = True
        entry.save(update_fields=["is_active"])