"""Grants, to read. They are given, ended and explained on the access page (access.views), which
records who gave each one and why, and checks what the policy allows; an edit here would skip all of
it (core.admin.ReadOnlyAdmin)."""

from django.contrib import admin

from core.admin import ReadOnlyAdmin

from .models import Grant


@admin.register(Grant)
class GrantAdmin(ReadOnlyAdmin):
    list_display = ("account", "role", "starts_on", "ends_on", "reason")
    list_filter = ("role",)
    search_fields = ("account__email", "account__first_name", "account__last_name")
