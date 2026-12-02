"""Read-only (core.admin.ReadOnlyAdmin): bookings are made, approved and cancelled on the site, where
the overlap rule and the audit trail apply. The admin is for looking."""

from django.contrib import admin

from core.admin import ReadOnlyAdmin

from .models import Booking, Facility


@admin.register(Facility)
class FacilityAdmin(ReadOnlyAdmin):
    list_display = ["name", "capacity", "requires_approval", "is_active"]


@admin.register(Booking)
class BookingAdmin(ReadOnlyAdmin):
    list_display = ["facility", "starts_at", "ends_at", "booked_by", "status", "event"]
    list_filter = ["facility", "status"]
    date_hierarchy = "starts_at"
