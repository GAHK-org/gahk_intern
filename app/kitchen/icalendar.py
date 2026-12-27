"""Kitchen shifts as VEVENTs for the resident's personal calendar subscription (calendars.feed).

Uses core.icalendar's escaping and UTC formatting so every kind of entry obeys the same rules.
"""

from django.conf import settings
from django.urls import reverse

from core.icalendar import escape, utc
from events.models import ICAL_UID_DOMAIN

from .models import KitchenAssignment


def vevent(assignment: KitchenAssignment) -> list[str]:
    shift = assignment.shift
    stamp = max(shift.updated_at, assignment.updated_at)
    summary = f"Køkkenvagt: {shift.title}"
    if assignment.spots > 1:
        summary += f" ({assignment.spots} pladser)"
    lines = [
        "BEGIN:VEVENT",
        f"UID:koekkenvagt-{shift.pk}@{ICAL_UID_DOMAIN}",
        f"DTSTAMP:{utc(stamp)}",
        f"DTSTART:{utc(shift.starts_at)}",
        f"DTEND:{utc(shift.ends_at)}",
        f"SUMMARY:{escape(summary)}",
        f"URL:{settings.SITE_URL.rstrip('/')}{reverse('kitchen:shift', args=[shift.pk])}",
        f"LAST-MODIFIED:{utc(stamp)}",
        "LOCATION:Køkkenet",
    ]
    if shift.is_disabled:
        lines += ["STATUS:CANCELLED", "TRANSP:TRANSPARENT"]
        if shift.disabled_reason:
            lines.append(f"DESCRIPTION:{escape('Aflyst: ' + shift.disabled_reason)}")
    else:
        lines += ["STATUS:CONFIRMED", "TRANSP:OPAQUE"]
    lines.append("END:VEVENT")
    return lines


def vevents_for(resident_id: int, since: object) -> list[str]:
    assignments = (
        KitchenAssignment.objects.filter(resident_id=resident_id, shift__starts_at__gte=since)
        .select_related("shift")
        .order_by("shift__starts_at")
    )
    return [line for a in assignments for line in vevent(a)]
