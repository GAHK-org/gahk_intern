"""Accounts, people and residents, to read — with the two switches nothing else on the site has.

Everything else about them has a page of its own: Indstillingen edit a resident's details (person,
residency facts and login together) and the monthly list (room, embedsgruppe, rengøring), the
resident edits their profile, roles are given on the site-admin's roles page, and regnskab sets the
e-conomic account number. Those pages also do what an edit here would skip: the role page records
who gave `administrator`, which the two-person rule on Django-admin access depends on
(residents.admin_access).

That rule is also why `is_superuser`, `is_staff`, groups and permissions are read-only here: an
administrator who could tick them on their own row would not need the second administrator at all.
"""

from django.contrib import admin

from core.admin import ReadOnlyAdmin

from .models import Account, Person, Residency, Resident, RoleAssignment


@admin.register(Account)
class AccountAdmin(ReadOnlyAdmin):
    """`is_active` closes a login (nothing else does), and `is_kitchen` marks the shared kitchen
    account, which gives it the kitchen's role (access.roles, access.policy). No adding or deleting: accounts come from the
    monthly list, and deleting one would take every post, comment and picture it made with it.
    The password hash is left out of the page altogether."""

    list_display = ("email", "first_name", "last_name", "is_staff", "is_active", "is_kitchen")
    list_filter = ("is_kitchen", "is_active")
    search_fields = ("email", "first_name", "last_name")
    ordering = ("first_name", "last_name")
    exclude = ("password",)
    editable_fields = ("is_active", "is_kitchen")


@admin.register(Person)
class PersonAdmin(ReadOnlyAdmin):
    """Edited with the resident, on the list's edit page."""

    list_display = ("first_name", "last_name", "birthday")
    search_fields = ("first_name", "last_name")


@admin.register(Resident)
class ResidentAdmin(ReadOnlyAdmin):
    """Edited on the list's edit page, with the person and their login."""

    list_display = ("person", "move_in_date", "move_out_date", "study")
    search_fields = ("person__first_name", "person__last_name", "study")


@admin.register(Residency)
class ResidencyAdmin(ReadOnlyAdmin):
    list_display = ("resident", "year", "month", "room", "workgroup", "cleaning")
    list_filter = ("year", "month")
    search_fields = ("resident__person__first_name", "resident__person__last_name")


@admin.register(RoleAssignment)
class RoleAssignmentAdmin(ReadOnlyAdmin):
    list_display = ("resident", "role", "year", "month")
    list_filter = ("role", "year", "month")
    search_fields = ("resident__email", "resident__first_name", "resident__last_name")
