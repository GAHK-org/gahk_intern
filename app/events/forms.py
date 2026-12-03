"""The create/edit form, including the invite picker.

The visibility toggle and the picker ship together on purpose: a private event with no invitees is
one nobody — not even its organiser — can find in a list, so a mode where the toggle exists and the
picker does not would be reachable and broken.

THE MINIMUM IS ENFORCED HERE, and it has to be. "At least four invitees besides the organiser" is a
condition across related rows, which no CheckConstraint can express without a trigger. That makes it
the form's job on create AND on edit — the create-only version is the obvious bug, and it has its
own test.
"""

import datetime

from django import forms
from django.conf import settings

from access import audiences
from access.api import KITCHEN, real_roles
from core.clock import current_datetime
from core.emoji import is_emoji, is_only_one_emoji, normalize_emoji
from core.uploads import validate_image_upload
from residents.models import Account, Residency, active_period

from .models import MIN_INVITEES, Event, EventComment, Visibility


def invitable_residents(exclude: Account | None = None) -> object:
    """Who can be invited: whoever lives here this month, minus the organiser.

    Current residency rather than "every Account row", because the table also holds alumni — a
    picker offering four hundred names, most of whom moved out years ago, is not a picker. This is
    the same question ak.services asks, and it is answered the same way.

    The organiser is dropped because they are implicitly part of their own event; leaving them in
    would let somebody satisfy the four-person minimum by inviting themselves.
    """
    year, month = active_period()
    living_here = Residency.objects.filter(year=year, month=month).values("resident_id")
    qs = Account.objects.filter(person__resident__in=living_here).order_by("first_name", "last_name")
    return qs.exclude(pk=exclude.pk) if exclude else qs


class LocalDateTimeInput(forms.DateTimeInput):
    """A native datetime-local picker.

    `type=datetime-local` rather than a text field with a JS calendar: every phone and desktop
    browser already has one, it is localised for free, and on iOS it gives the wheel picker — the
    same argument Den Hurtige's composer makes for keeping its duration a native <select>.

    The format matters. `datetime-local` only pre-fills a value shaped exactly "YYYY-MM-DDTHH:MM";
    Django's default rendering has a space instead of the T, which the browser silently discards, so
    an edit form would come up blank and quietly wipe the time on save.
    """

    input_type = "datetime-local"

    def __init__(self, **kwargs: object) -> None:
        super().__init__(format="%Y-%m-%dT%H:%M", **kwargs)  # type: ignore[arg-type]


class ResidentChoiceField(forms.ModelMultipleChoiceField):
    """Names only in the guest list.

    Account.__str__ is "Ann Anden <ann@gahk.dk>", which is right in the admin and wrong here:
    sixty rows of address noise in a list you are meant to scan by name, and everybody's e-mail on
    screen for no reason. The search box filters on the rendered label, so shortening it also stops
    a search for "ak" matching half the house through their addresses.
    """

    def label_from_instance(self, obj: Account) -> str:
        return obj.full_name


class EventForm(forms.ModelForm):
    """`organiser` is not a field — the view sets it. `invitees` is not a model field either: the
    invites are their own table, reconciled in `save_invites` below."""

    invitees = ResidentChoiceField(
        queryset=Account.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label="Inviterede",
    )

    class Meta:
        model = Event
        fields = [
            "title",
            "description",
            "image",
            "location",
            "starts_at",
            "ends_at",
            "visibility",
            "capacity",
            "rsvp_deadline_at",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 6, "data-mentionable": ""}),
            "starts_at": LocalDateTimeInput(),
            "ends_at": LocalDateTimeInput(),
            "rsvp_deadline_at": LocalDateTimeInput(),
            # The accept attribute is what frontend/src/imageupload.ts looks for, so without it a
            # phone photo went up at full size and was refused by the 5 MB cap.
            "image": forms.ClearableFileInput(attrs={"accept": "image/*,.heic,.heif"}),
            # Radios, not a <select>: two options that change what the rest of the form means are
            # worth showing both of at once, and a phone renders a two-item select as a wheel.
            "visibility": forms.RadioSelect,
        }
        labels = {
            "visibility": "Hvem kan se den?",
            "title": "Titel",
            "description": "Beskrivelse",
            "image": "Billede",
            "location": "Sted",
            "starts_at": "Starter",
            "ends_at": "Slutter",
            "capacity": "Antal pladser",
            "rsvp_deadline_at": "Svarfrist",
        }
        help_texts = {
            "description": "Markdown virker — ligesom på opslagstavlen.",
            "capacity": "Lad stå tomt hvis der ikke er nogen grænse. "
            "Når der er fuldt, kommer flere på venteliste.",
            # No entry for the three datetime fields: they are declared below, and a declared field
            # ignores Meta.help_texts entirely.
        }

    # Accepts the value the browser's datetime-local actually sends (with a T) as well as the space
    # form, so a hand-typed or pasted value is not rejected for a separator nobody can see.
    starts_at = forms.DateTimeField(
        label="Starter",
        widget=LocalDateTimeInput(),
        input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M"],
    )
    ends_at = forms.DateTimeField(
        label="Slutter",
        required=False,
        widget=LocalDateTimeInput(),
        input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M"],
    )
    rsvp_deadline_at = forms.DateTimeField(
        label="Svarfrist",
        required=False,
        widget=LocalDateTimeInput(),
        input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M"],
        # Declared here rather than in Meta.help_texts, which a DECLARED field ignores — the three
        # datetime fields are declared for their input_formats, so their labels and help text have
        # to come with them or they silently vanish from the page.
        #
        # It says what the empty value MEANS, because "ingen frist" would otherwise read as "svar
        # hvornår du vil" and the rule is the opposite. See services.answers_locked.
        help_text=(
            "Lad stå tomt hvis der ikke er nogen frist — så lukker svarene når begivenheden "
            "starter. Bagefter kan ingen ændre deres svar."
        ),
    )

    audience_preset = forms.ChoiceField(
        label="Åben for",
        choices=(),
        required=False,
        help_text="Hvem kan se den, når den er åben.",
    )

    def __init__(self, *args: object, organiser: Account | None = None, **kwargs: object) -> None:
        """`organiser` is passed by the view so they can be kept out of their own guest list.

        The queryset is bound HERE rather than at class definition, because it depends on
        active_period() — a class-level queryset would be evaluated at import and freeze whichever
        month the process happened to start in.
        """
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        who = organiser or (self.instance.organiser if self.instance.pk else None)
        # Who an open event is for: an audience the organiser is in themselves (access.audiences);
        # the kitchen has no Begivenheder, so none with it. One saved that is not offered stays.
        mine = real_roles(who) if who is not None else frozenset()
        presets = [
            p for p in audiences.PRESETS if audiences.includes(p.roles, mine) and KITCHEN not in p.roles
        ]
        self._presets = {p.key: p for p in presets}
        current = (
            audiences.preset_of(self.instance.audience)
            if self.instance.pk
            else (presets[0] if presets else None)
        )
        choices = [(p.key, p.label) for p in presets]
        if current is None or current.key not in self._presets:
            choices.insert(0, ("", audiences.label(self.instance.audience)))
        self.fields["audience_preset"].choices = choices  # type: ignore[attr-defined]
        self.fields["audience_preset"].initial = (
            current.key if current and current.key in self._presets else ""
        )
        order = list(self.fields)
        order.remove("audience_preset")
        order.insert(order.index("visibility") + 1, "audience_preset")
        self.order_fields(order)
        self.fields["invitees"].queryset = invitable_residents(exclude=who)  # type: ignore[attr-defined]
        if self.instance.pk:
            self.fields["invitees"].initial = [i.resident_id for i in self.instance.invites.all()]

    def clean(self) -> dict:
        """The four-invitee minimum, on create and on edit alike.

        Not a CheckConstraint: it counts rows in another table, which SQL cannot express as a check
        without a trigger. Runs on every save, so switching an existing open event to invite-only
        has to satisfy it too — that transition is the one a create-only check would miss.
        """
        cleaned = super().clean() or self.cleaned_data
        if cleaned.get("visibility") == Visibility.KUN_INVITEREDE:
            chosen = cleaned.get("invitees") or []
            if len(chosen) < MIN_INVITEES:
                self.add_error(
                    "invitees",
                    f"Vælg mindst {MIN_INVITEES} beboere ud over dig selv, "
                    "eller gør begivenheden åben for alle.",
                )
        return cleaned

    def clean_audience_preset(self) -> str:
        key = self.cleaned_data.get("audience_preset") or ""
        if key and key not in self._presets:
            raise forms.ValidationError("Vælg en af mulighederne.")
        return key

    def save(self, commit: bool = True) -> Event:
        event = super().save(commit=False)
        key = self.cleaned_data.get("audience_preset")
        if key:
            event.audience = sorted(self._presets[key].roles)
        if commit:
            event.save()
            self.save_m2m()
        return event

    def clean_image(self) -> object:
        """One image policy for the whole site, in Danish. See core.uploads."""
        upload = self.cleaned_data.get("image")
        if upload and hasattr(upload, "content_type"):
            return validate_image_upload(upload, settings.EVENT_IMAGE_MAX_MB)
        return upload

    def clean_ends_at(self) -> datetime.datetime | None:
        end = self.cleaned_data.get("ends_at")
        start = self.cleaned_data.get("starts_at")
        if end and start and end <= start:
            raise forms.ValidationError("Sluttidspunktet skal ligge efter starten.")
        return end

    def clean_rsvp_deadline_at(self) -> datetime.datetime | None:
        """A deadline after the start is refused rather than quietly ignored.

        `answers_locked` closes at the start regardless, so such a deadline has no effect at all —
        and a field that displays "svar inden lørdag" while the answers actually shut on Friday is
        worse than no field. Refusing is the only version that cannot mislead.
        """
        deadline = self.cleaned_data.get("rsvp_deadline_at")
        start = self.cleaned_data.get("starts_at")
        if deadline and start and deadline > start:
            raise forms.ValidationError(
                "Svarfristen skal ligge før begivenheden starter — svarene lukker under alle "
                "omstændigheder ved start."
            )
        return deadline

    def clean_starts_at(self) -> datetime.datetime:
        start: datetime.datetime = self.cleaned_data["starts_at"]
        # Only on CREATE. An existing event may legitimately be edited while it is running, or just
        # after — fixing the location of tonight's dinner at 18.05 must not be refused because the
        # start is now in the past.
        if self.instance.pk is None and start < current_datetime():
            raise forms.ValidationError("Begivenheden kan ikke starte i fortiden.")
        return start

    def clean_capacity(self) -> int | None:
        capacity = self.cleaned_data.get("capacity")
        if capacity is None or self.instance.pk is None:
            return capacity
        # Refusing rather than silently demoting: somebody was told they were coming. The organiser
        # gets a number they can act on instead of a quiet betrayal of four people.
        #
        # Seating is derived (services.seated), so LOWERING the cap would otherwise just move the
        # tail of the list onto the venteliste with no warning and no notification — which is
        # exactly the silent demotion this refuses.
        from . import services

        taken = len(services.seated(self.instance))
        if capacity < taken:
            raise forms.ValidationError(
                f"Der er allerede {taken} tilmeldte. Antallet kan ikke sættes under {taken}."
            )
        return capacity


class EventCommentForm(forms.ModelForm):
    """One comment.

    Strips the body but does not reject an empty one: a comment may be a photo on its own, and the
    photo is validated outside this form (see views.create_comment) so a refused file can be
    dropped with a warning instead of failing the submission. "Neither text nor picture" is the
    view's call. A textarea full of spaces is still `is_valid()` to Django and an empty bubble to a
    reader, which is what the strip is for.
    """

    class Meta:
        model = EventComment
        fields = ["body"]
        labels = {"body": "Kommentar"}
        widgets = {
            "body": forms.Textarea(
                attrs={"rows": 3, "placeholder": "Skriv en kommentar…", "data-mentionable": ""}
            ),
        }

    def clean_body(self) -> str:
        return (self.cleaned_data.get("body") or "").strip()


class ReactionForm(forms.Form):
    """Exactly one emoji, for a reaction on a comment. opslagstavle.forms.ReactionForm's twin: this
    app does not import opslagstavle at module level (see views._related_notices), and the grammar
    itself lives in core.emoji, so only the wording is repeated."""

    emoji = forms.CharField(max_length=32)

    def clean_emoji(self) -> str:
        value = normalize_emoji(self.cleaned_data["emoji"])
        if not value:
            raise forms.ValidationError("Vælg en emoji.")
        if not is_only_one_emoji(value):
            raise forms.ValidationError("Kun emoji kan bruges som reaktion.")
        if not is_emoji(value):
            raise forms.ValidationError("Vælg kun én emoji.")
        return value
