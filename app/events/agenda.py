"""The dashboard's "Begivenheder på GAHK": what is coming up, in date order.

Upcoming events the resident may see, plus the mærkedage in the same window. Replaces the embedded
Google Calendar, so the front page shows the kollegium's own calendar.

Each event row also says where you stand — "Du kommer", "Du har ikke svaret · svarfrist torsdag" —
with Ja/Nej right there while answers are open (GitHub #155, #541). The page you most often land on
is the one that should tell you an answer is still owed.
"""

import datetime
from dataclasses import dataclass

from django.urls import reverse
from django.utils import timezone

from core.clock import current_date, current_datetime
from residents.models import Resident

from . import access, maerkedage, services
from .models import Answer, Event

# How many events the card lists, and how far ahead a mærkedag is announced.
AGENDA_EVENTS = 6
MAERKEDAG_LOOKAHEAD = datetime.timedelta(days=30)
# A svarfrist closer than this is named by its weekday ("torsdag"), further out by its date.
DEADLINE_BY_WEEKDAY = datetime.timedelta(days=6)


@dataclass(frozen=True)
class RsvpStrip:
    """Where you stand on one event, as its dashboard row shows it.

    `state` is services.my_state's: "kommer" / "venteliste" / "nej", or None for no answer yet.
    `open` is "can you still answer". Once it is False an unanswered event loses its buttons; it says
    "svarfristen er udløbet" only when it had an explicit svarfrist, since without one answers close
    when the event starts, and an event underway needs no reminder that you did not answer.
    """

    event_pk: int
    state: str | None
    open: bool
    deadline: datetime.datetime | None
    # Within the coming week, so the weekday alone ("svarfrist torsdag") is unambiguous.
    deadline_soon: bool
    full: bool


def rsvp_strip(event: Event, resident: Resident) -> RsvpStrip:
    """The strip for one event, read from its prefetched rsvps — no query of its own.

    Shared by the agenda and by the answer view's dashboard partial, so the row you get back after
    pressing Ja and the row the next page load renders cannot disagree.
    """
    rows = event.rsvps.all()
    deadline = event.rsvp_deadline_at
    return RsvpStrip(
        event_pk=event.pk,
        state=services.my_state(event, resident),
        open=not services.answers_locked(event),
        deadline=timezone.localtime(deadline) if deadline else None,
        deadline_soon=deadline is not None and deadline - current_datetime() < DEADLINE_BY_WEEKDAY,
        full=event.capacity is not None and sum(r.answer == Answer.JA for r in rows) >= event.capacity,
    )


@dataclass(frozen=True)
class AgendaItem:
    day: datetime.date
    title: str
    time: str = ""  # "18.00"; empty for an all-day mærkedag
    url: str = ""
    note: str = ""
    maerkedag: bool = False
    cancelled: bool = False
    rsvp: RsvpStrip | None = None  # None on a mærkedag and on a cancelled event


def agenda(resident: Resident) -> list[AgendaItem]:
    today = current_date()
    items: list[AgendaItem] = []
    # One rsvps query for all the rows; rsvp_strip reads your answer and the seat count from it.
    events = access.visible_to(resident).upcoming().prefetch_related("rsvps")[:AGENDA_EVENTS]
    for event in events:
        starts = timezone.localtime(event.starts_at)
        items.append(
            AgendaItem(
                day=starts.date(),
                title=event.title,
                time=f"{starts:%H.%M}",
                url=reverse("events:detail", args=[event.pk]),
                note=event.location,
                cancelled=event.cancelled_at is not None,
                rsvp=None if event.cancelled_at is not None else rsvp_strip(event, resident),
            )
        )
    for day, marked in maerkedage.in_span(today, today + MAERKEDAG_LOOKAHEAD).items():
        items += [AgendaItem(day=day, title=m.title, note=m.note, maerkedag=True) for m in marked]
    # A mærkedag sorts before the same day's events, like an all-day entry.
    return sorted(items, key=lambda item: (item.day, not item.maerkedag, item.time))
