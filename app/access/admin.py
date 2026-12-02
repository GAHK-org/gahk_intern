"""Grants, to read and, for now, to make.

UNTIL THE ACCESS PAGE (#503): the site-admin's roles page gives and ends an embedsgruppe's or the
administrators' role by hand, but nothing else on the site gives the other roles a grant exists for
(a stage for a guest staying a few months, someone who moved out but still finishes their group's
accounts) or sets a grant's dates. So this admin may add a grant and change its reason and dates;
who it is for, which role and who gave it are fixed once it exists, and `granted_by` is the admin
who made it. Never deleted: a grant that ended is ended (ends_on), and the history stays. The access
page takes this over, and this becomes read-only like every other admin (core.admin.ReadOnlyAdmin).
"""

from django.contrib import admin
from django.db.models import Model
from django.forms import ModelForm
from django.http import HttpRequest

from residents.permissions import current_resident

from .models import Grant


@admin.register(Grant)
class GrantAdmin(admin.ModelAdmin):
    list_display = ("account", "role", "starts_on", "ends_on", "reason")
    list_filter = ("role",)
    search_fields = ("account__email", "account__first_name", "account__last_name")
    raw_id_fields = ("account",)
    exclude = ("granted_by",)

    def get_readonly_fields(self, request: HttpRequest, obj: Model | None = None) -> tuple[str, ...]:
        return ("account", "role", "created_at") if obj is not None else ("created_at",)

    def has_delete_permission(self, request: HttpRequest, obj: Model | None = None) -> bool:
        return False

    def save_model(self, request: HttpRequest, obj: Grant, form: ModelForm, change: bool) -> None:
        if not change:
            obj.granted_by = current_resident(request)
        super().save_model(request, obj, form, change)
