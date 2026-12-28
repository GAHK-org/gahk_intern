"""Køkkenvagter in the Django admin: to read. Shifts, sign-ups and points are written on the feature's
own pages (/koekkenvagter/, and Køkkengruppen's /koekkenvagter/admin), never here — see core.admin."""

from django.contrib import admin

from core.admin import ReadOnlyAdmin, ReadOnlyTabularInline

from .models import KitchenAssignment, KitchenPointEntry, KitchenShift


class KitchenAssignmentInline(ReadOnlyTabularInline):
    model = KitchenAssignment


@admin.register(KitchenShift)
class KitchenShiftAdmin(ReadOnlyAdmin):
    list_display = [
        "date",
        "kind",
        "starts_at",
        "spots",
        "points_per_spot",
        "adjusted_points",
        "bonus_points",
        "is_disabled",
    ]
    list_filter = ["kind", "is_disabled"]
    date_hierarchy = "date"
    inlines = [KitchenAssignmentInline]


@admin.register(KitchenPointEntry)
class KitchenPointEntryAdmin(ReadOnlyAdmin):
    """Append-only as well: editing a row would break the balance_before/after chain."""

    list_display = ["created_at", "resident", "kind", "balance_before", "amount", "balance_after", "message"]
    list_filter = ["kind"]
    search_fields = ["resident__first_name", "resident__last_name", "message"]
