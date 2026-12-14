"""/calendar/: the resident's calendar subscription. English paths (docs: technical names), mounted
from config.urls BEFORE the intranet so the feed never sits behind a gate added to it later — a
calendar app does not report a failed refresh, it just stops updating.

/calendar/ itself is left free for a calendar view of one's own. The feeds have a prefix of their
own, so a page under /calendar/ can never collide with a token, and plumbing rules (the kitchen
account's allowlist) can name them by prefix."""

from django.urls import path

from access.api import Feature, in_feature

from . import views

app_name = "calendars"

urlpatterns = [
    # The subscription carries the calendar's events (and its birthdays): its page is begivenheder's.
    path("settings", in_feature(Feature.EVENTS, views.settings_page), name="settings"),
    path("settings/new-link", in_feature(Feature.EVENTS, views.rotate_token), name="rotate_token"),
    # No session: the token is the credential. What goes in follows the subscriber's own access
    # (calendars.feed.render), so a feed whose owner lost begivenheder empties rather than leaks.
    path("feed/<str:token>.ics", in_feature(Feature.PUBLIC, views.calendar_feed), name="feed"),
]
