from django.contrib import admin

from core.admin import ReadOnlyAdmin

from .models import CalendarSubscription


@admin.register(CalendarSubscription)
class CalendarSubscriptionAdmin(ReadOnlyAdmin):
    """Whether subscriptions are in use: when each address was last fetched, and how often.

    Read-only, like every admin here (core.admin): the resident chooses what the calendar holds and
    makes a new address, which stops the old one, on /calendar/settings. That is the revocation, and
    it is theirs; the row is no longer deleted here.

    The token is deliberately absent from every display (`exclude` keeps it out of the read-only
    fields as well): it is a bearer credential, and an admin changelist is exactly the place it
    should not be readable from.
    """

    list_display = ("resident", "events", "include_birthdays", "last_used_at", "fetch_count", "rotated_at")
    list_filter = ("events", "include_birthdays")
    search_fields = ("resident__first_name", "resident__last_name", "resident__email")
    exclude = ("token",)
    fields = (
        "resident",
        "events",
        "include_birthdays",
        "created_at",
        "rotated_at",
        "last_used_at",
        "fetch_count",
    )
