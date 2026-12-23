from django.contrib import admin
from .models import Profile, LeaveRequest
from django.contrib import admin
from .models import Permission, Role, RolePermission
from .permissions import invalidate_role_permissions_cache


@admin.register(Profile)
class ProfileAdmin(admin.ModelAdmin):
    list_display = ("user", "agent_id", "full_name", "program", "programs", "role", "hire_date")
    list_filter = ("role", "program")
    search_fields = ("user__username", "agent_id", "full_name", "program", "programs")


@admin.register(LeaveRequest)
class LeaveRequestAdmin(admin.ModelAdmin):
    list_display = ("user", "leave_type", "start_date", "end_date", "days", "status", "ops_reviewer", "scheduler_reviewer")
    list_filter = ("status", "leave_type")

class RolePermissionInline(admin.TabularInline):
    model = RolePermission
    extra = 1
    autocomplete_fields = ["permission"]


@admin.register(Role)
class RoleAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "dashboard_url_name", "is_active")
    list_filter = ("is_active",)
    search_fields = ("name", "slug")
    prepopulated_fields = {"slug": ("name",)}
    inlines = [RolePermissionInline]

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        invalidate_role_permissions_cache(obj.slug)

    def delete_model(self, request, obj):
        slug = obj.slug
        super().delete_model(request, obj)
        invalidate_role_permissions_cache(slug)


@admin.register(Permission)
class PermissionAdmin(admin.ModelAdmin):
    list_display = ("codename", "label", "category")
    list_filter = ("category",)
    search_fields = ("codename", "label")

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        invalidate_role_permissions_cache()


@admin.register(RolePermission)
class RolePermissionAdmin(admin.ModelAdmin):
    list_display = ("role", "permission", "program_scoped")
    list_filter = ("program_scoped", "role")
    search_fields = ("role__slug", "permission__codename")

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        invalidate_role_permissions_cache(obj.role.slug)

    def delete_model(self, request, obj):
        slug = obj.role.slug
        super().delete_model(request, obj)
        invalidate_role_permissions_cache(slug)