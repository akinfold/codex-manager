from django.contrib import admin
from django.contrib.admin.forms import AdminAuthenticationForm

from .models import Event, Job, Project


def can_open_diagnostics(user):
    return user.is_active and user.is_staff and user.has_perm("registry.view_operations")


class DiagnosticsLoginForm(AdminAuthenticationForm):
    def confirm_login_allowed(self, user):
        super().confirm_login_allowed(user)
        if not can_open_diagnostics(user):
            raise self.get_invalid_login_error()


class DiagnosticsSite(admin.AdminSite):
    login_form = DiagnosticsLoginForm
    site_title = "Codex Manager Diagnostics"
    site_header = "Codex Manager Diagnostics"
    index_title = "Registry diagnostics"

    def has_permission(self, request):
        return can_open_diagnostics(request.user)


site = DiagnosticsSite(name="admin")


class ReadOnlyAdmin(admin.ModelAdmin):
    actions = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Project, site=site)
class ProjectAdmin(ReadOnlyAdmin):
    list_display = ["name", "slug", "owner", "state", "created_at", "archived_at"]
    search_fields = ["name", "slug"]
    list_filter = ["state"]


@admin.register(Job, site=site)
class JobAdmin(ReadOnlyAdmin):
    list_display = ["id", "project", "kind", "state", "attempts", "updated_at"]
    list_filter = ["state", "kind"]
    search_fields = ["project__slug"]


@admin.register(Event, site=site)
class EventAdmin(ReadOnlyAdmin):
    list_display = ["created_at", "project", "job", "actor", "label"]
    search_fields = ["project__slug", "label"]
