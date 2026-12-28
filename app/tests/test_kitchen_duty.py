"""Køkkenvagter (spec/features/kitchen-duty.md): calendar, ledger, enrolment, trading, completion,
absence, administration, notifications, the balance forecast and the personal calendar feed."""

import datetime
import re
from collections.abc import Callable

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from calendars.models import CalendarSubscription
from core.models import Room
from kitchen import services
from kitchen.models import KitchenAssignment, KitchenPointEntry, KitchenShift
from notifications import categories
from notifications.models import Notification
from residents.models import Residency, Role, active_period

pytestmark = pytest.mark.django_db


def _shift(
    starts_in: datetime.timedelta, *, hours: int = 1, spots: int = 1, points: int = 3, **extra: object
) -> KitchenShift:
    start = timezone.now() + starts_in
    return KitchenShift.objects.create(
        kind=KitchenShift.Kind.SPECIAL,
        date=timezone.localtime(start).date(),
        starts_at=start,
        ends_at=start + datetime.timedelta(hours=hours),
        spots=spots,
        points_per_spot=points,
        **extra,
    )


@pytest.fixture
def sale_bonus_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Extra points with a sale are switched off (services.SALE_BONUS_ENABLED); these tests switch them on."""
    monkeypatch.setattr(services, "SALE_BONUS_ENABLED", True)


def _end(shift: KitchenShift) -> None:
    """Move a shift into the recent past so it can be completed."""
    shift.starts_at = timezone.now() - datetime.timedelta(hours=2)
    shift.ends_at = timezone.now() - datetime.timedelta(hours=1)
    shift.save()


def _balance(resident: object) -> int:
    return KitchenPointEntry.balance_for(resident.pk)  # type: ignore[attr-defined]


def _live_here(resident: object, year: int | None = None, month: int | None = None) -> None:
    """Put `resident` on a month's alumneliste (the active one by default)."""
    if year is None:
        year, month = active_period()
    room, _ = Room.objects.get_or_create(legacy_index=1, number=1, floor="stuen", side="mod gaden")
    Residency.objects.create(resident=resident, room=room, year=year, month=month)


def test_free_spots_are_coloured_by_how_soon_the_shift_starts() -> None:
    from kitchen.views import _urgency

    now = timezone.now()
    assert _urgency(_shift(datetime.timedelta(hours=5)), now) == "critical"
    assert _urgency(_shift(datetime.timedelta(hours=48)), now) == "soon"
    assert _urgency(_shift(datetime.timedelta(days=5)), now) == ""
    assert _urgency(_shift(-datetime.timedelta(minutes=10)), now) == "critical"  # running: still takeable
    assert _urgency(_shift(-datetime.timedelta(hours=2)), now) == ""  # over


def test_standard_calendar_is_generated_three_months_ahead_and_idempotent() -> None:
    created = services.ensure_calendar()
    assert created > 0
    assert KitchenShift.objects.filter(date=services.calendar_horizon()).count() == 3
    assert services.ensure_calendar() == 0

    friday = KitchenShift.objects.filter(kind="evening", date__week_day=6).first()  # Django: Sunday=1
    sunday = KitchenShift.objects.filter(kind="evening", date__week_day=1).first()
    saturday = KitchenShift.objects.filter(kind="evening", date__week_day=7).first()
    monday_morning = KitchenShift.objects.filter(kind="morning", date__week_day=2).first()
    assert (friday.points_per_spot, friday.spots) == (4, 2)
    assert (sunday.points_per_spot, sunday.spots) == (2, 1)
    assert (saturday.points_per_spot, saturday.spots) == (1, 1)
    assert timezone.localtime(monday_morning.starts_at).time() == datetime.time(6, 30)


def test_ledger_records_balance_before_and_after(make_resident: Callable) -> None:
    r = make_resident()
    services.post_entry(r.pk, 5, "a", KitchenPointEntry.Kind.MANUAL)
    entry = services.post_entry(r.pk, -7, "b", KitchenPointEntry.Kind.MANUAL)
    assert (entry.balance_before, entry.amount, entry.balance_after) == (5, -7, -2)
    assert _balance(r) == -2
    assert KitchenPointEntry.balances()[r.pk] == -2


def test_monthly_charge_hits_current_residents_once(make_resident: Callable) -> None:
    year, month = active_period()
    member = make_resident(email="m@gahk.dk")
    outsider = make_resident(email="o@gahk.dk")
    Residency.objects.create(
        resident=member,
        room=Room.objects.create(legacy_index=1, number=1, floor="stuen", side="mod gaden"),
        year=year,
        month=month,
    )
    assert services.apply_monthly_charge(year, month) == 1
    assert services.apply_monthly_charge(year, month) == 0
    assert _balance(member) == -4
    assert _balance(outsider) == 0


def test_single_holder_of_multi_spot_shift_gets_all_spots(make_resident: Callable) -> None:
    r = make_resident()
    shift = _shift(datetime.timedelta(days=1), spots=2, points=3)
    services.enroll(shift, r)
    _end(shift)
    assert services.complete_finished_shifts() == 1
    assert _balance(r) == 6
    assert services.complete_finished_shifts() == 0  # never booked twice


def test_two_holders_each_get_their_own_spot(make_resident: Callable) -> None:
    a, b = make_resident(email="a@gahk.dk"), make_resident(email="b@gahk.dk")
    shift = _shift(datetime.timedelta(days=1), spots=2, points=3)
    services.enroll(shift, a)
    services.enroll(shift, b)
    _end(shift)
    services.complete_finished_shifts()
    assert (_balance(a), _balance(b)) == (3, 3)


def test_full_shift_refuses_but_multi_spot_holder_can_be_overridden(make_resident: Callable) -> None:
    a, b, c = (make_resident(email=f"{x}@gahk.dk") for x in "abc")
    shift = _shift(datetime.timedelta(days=1), spots=2)
    services.enroll(shift, a, spots=2)
    services.enroll(shift, b)
    assert KitchenAssignment.objects.get(resident=a).spots == 1
    assert KitchenAssignment.objects.get(resident=b).spots == 1
    with pytest.raises(services.ShiftError):
        services.enroll(shift, c)


def test_disabled_or_ended_shift_cannot_be_taken(make_resident: Callable) -> None:
    r = make_resident()
    shift = _shift(datetime.timedelta(days=1))
    services.disable_shift(shift, "Køkkenet er lukket")
    with pytest.raises(services.ShiftError):
        services.enroll(shift, r)
    ended = _shift(-datetime.timedelta(hours=2))
    with pytest.raises(services.ShiftError, match="slut"):
        services.enroll(ended, r)


def test_a_free_spot_can_be_taken_until_the_shift_ends_but_not_taken_over(make_resident: Callable) -> None:
    a, b, c = (make_resident(email=f"{x}@gahk.dk") for x in "abc")
    running = _shift(-datetime.timedelta(minutes=10), spots=3)
    KitchenAssignment.objects.create(shift=running, resident=a, spots=2)
    client = Client()
    client.force_login(b)
    page = client.get(reverse("kitchen:shift", args=[running.pk])).content.decode()
    assert "Skriv mig på" in page and 'name="spots" min="1"' not in page  # just the one free spot
    assert "data-duty-no-regret" in page  # taken while it runs: no regret window
    assert services.open_shifts().filter(pk=running.pk).exists()  # so "Ledige og til salg" lists it
    client.post(reverse("kitchen:enroll", args=[running.pk]), {"spots": "1"})
    assert KitchenAssignment.objects.get(shift=running, resident=b).spots == 1
    # Full now: a's second spot could have been taken over before the start, not after.
    with pytest.raises(services.ShiftError, match="startet"):
        services.enroll(running, c)
    assert KitchenAssignment.objects.get(shift=running, resident=a).spots == 2


def test_unenroll_only_more_than_30_days_ahead(make_resident: Callable) -> None:
    r = make_resident()
    far = _shift(datetime.timedelta(days=40))
    near = _shift(datetime.timedelta(days=10))
    services.enroll(far, r)
    services.enroll(near, r)
    KitchenAssignment.objects.update(self_enrolled_at=timezone.now() - datetime.timedelta(minutes=11))
    services.unenroll(KitchenAssignment.objects.get(shift=far))
    with pytest.raises(services.ShiftError):
        services.unenroll(KitchenAssignment.objects.get(shift=near))


def test_fresh_signup_can_be_regretted_unless_shift_is_within_an_hour(make_resident: Callable) -> None:
    r = make_resident()
    tomorrow = _shift(datetime.timedelta(days=1))
    imminent = _shift(datetime.timedelta(minutes=50))
    services.enroll(tomorrow, r)
    services.enroll(imminent, r)
    services.unenroll(KitchenAssignment.objects.get(shift=tomorrow))
    with pytest.raises(services.ShiftError):
        services.unenroll(KitchenAssignment.objects.get(shift=imminent))


@pytest.mark.usefixtures("sale_bonus_on")
def test_bought_shift_is_not_in_the_regret_window(make_resident: Callable) -> None:
    seller, buyer = make_resident(email="s@gahk.dk"), make_resident(email="k@gahk.dk")
    shift = _shift(datetime.timedelta(days=2))
    services.enroll(shift, seller)
    assignment = KitchenAssignment.objects.get(resident=seller)
    services.put_for_sale(assignment, 3)
    services.buy(assignment, buyer)
    with pytest.raises(services.ShiftError):
        services.unenroll(KitchenAssignment.objects.get(resident=buyer))


def test_extra_points_with_a_sale_are_switched_off(make_resident: Callable) -> None:
    seller = make_resident(email="s@gahk.dk")
    shift = _shift(datetime.timedelta(days=2))
    services.enroll(shift, seller)
    assignment = KitchenAssignment.objects.get(resident=seller)
    client = Client()
    client.force_login(seller)
    page = client.get(reverse("kitchen:shift", args=[shift.pk])).content.decode()
    assert "Sæt til salg" in page and 'name="bonus"' not in page
    with pytest.raises(services.ShiftError):
        services.put_for_sale(assignment, 1)
    services.put_for_sale(assignment, 0)
    assert KitchenAssignment.objects.get(pk=assignment.pk).for_sale


@pytest.mark.usefixtures("sale_bonus_on")
def test_trading_moves_shift_and_extra_points(make_resident: Callable) -> None:
    seller, buyer = make_resident(email="s@gahk.dk"), make_resident(email="k@gahk.dk")
    shift = _shift(datetime.timedelta(days=2), points=3)
    services.enroll(shift, seller)
    assignment = KitchenAssignment.objects.get(resident=seller)
    with pytest.raises(services.ShiftError):
        services.put_for_sale(assignment, 4)
    services.put_for_sale(assignment, 2)
    services.buy(assignment, buyer)
    assert KitchenAssignment.objects.get(shift=shift).resident == buyer
    assert (_balance(seller), _balance(buyer)) == (-2, 2)
    _end(shift)
    services.complete_finished_shifts()
    assert (_balance(seller), _balance(buyer)) == (-2, 5)


def test_absence_reverts_points_and_fines(make_resident: Callable) -> None:
    admin, r = make_resident(email="adm@gahk.dk"), make_resident()
    shift = _shift(datetime.timedelta(days=1), points=3)
    services.enroll(shift, r)
    _end(shift)
    services.complete_finished_shifts()
    services.mark_absent(KitchenAssignment.objects.get(resident=r), None, admin)
    assert _balance(r) == -3
    with pytest.raises(services.ShiftError):
        services.mark_absent(KitchenAssignment.objects.get(resident=r), None, admin)


def test_absence_fine_can_be_adjusted_and_window_is_45_days(make_resident: Callable) -> None:
    admin, r = make_resident(email="adm@gahk.dk"), make_resident()
    shift = _shift(datetime.timedelta(days=1), points=3)
    services.enroll(shift, r)
    _end(shift)
    services.mark_absent(KitchenAssignment.objects.get(resident=r), 1, admin)  # completes first
    assert _balance(r) == -1

    assert services.ABSENCE_WINDOW_DAYS == 45
    inside = _shift(-datetime.timedelta(days=44))
    KitchenAssignment.objects.create(shift=inside, resident=r)
    services.mark_absent(KitchenAssignment.objects.get(shift=inside), None, admin)
    old = _shift(-datetime.timedelta(days=46))
    KitchenAssignment.objects.create(shift=old, resident=r)
    with pytest.raises(services.ShiftError):
        services.mark_absent(KitchenAssignment.objects.get(shift=old), None, admin)


def test_kitchen_group_puts_residents_on_and_takes_them_off_a_shift(make_resident: Callable) -> None:
    officer = make_resident(email="k@gahk.dk", roles=(Role.KOKKENGRUPPE,))
    resident = make_resident(email="r@gahk.dk", first_name="Rasmus")
    other = make_resident(email="o@gahk.dk")
    for r in (officer, resident, other):
        _live_here(r)
    shift = _shift(datetime.timedelta(days=3), spots=2)  # inside the binding 30 days
    client = Client()

    client.force_login(resident)  # a resident cannot do it for others
    assert (
        client.post(reverse("kitchen:admin_add", args=[shift.pk]), {"resident": other.pk}).status_code == 403
    )

    client.force_login(officer)
    page = client.get(reverse("kitchen:shift", args=[shift.pk])).content.decode()
    assert "Skriv en beboer på" in page and f'value="{resident.pk}"' in page
    client.post(reverse("kitchen:admin_add", args=[shift.pk]), {"resident": resident.pk, "spots": "2"})
    added = KitchenAssignment.objects.get(shift=shift)
    assert (added.resident, added.spots, added.self_enrolled_at) == (resident, 2, None)
    note = Notification.objects.get(recipient=resident)
    assert note.title == "Du er skrevet på en køkkenvagt" and note.url == reverse(
        "kitchen:shift", args=[shift.pk]
    )
    # Full now: only free spots, never taken over from a holder of several.
    client.post(reverse("kitchen:admin_add", args=[shift.pk]), {"resident": other.pk})
    assert list(KitchenAssignment.objects.filter(shift=shift)) == [added]

    client.force_login(resident)  # inside 30 days a resident cannot drop it, nor remove it this way
    assert client.post(reverse("kitchen:admin_remove", args=[added.pk])).status_code == 403
    client.force_login(officer)
    client.post(reverse("kitchen:admin_remove", args=[added.pk]))
    assert not KitchenAssignment.objects.filter(shift=shift).exists()
    assert Notification.objects.filter(recipient=resident, title="Du er fjernet fra en køkkenvagt").exists()


def test_kitchen_group_corrects_a_shift_within_45_days_points_and_fines_follow(
    make_resident: Callable,
) -> None:
    officer = make_resident(email="k@gahk.dk", roles=(Role.KOKKENGRUPPE,))
    did_it, forgot, wrongly = (make_resident(email=f"{n}@gahk.dk") for n in ("d", "f", "w"))
    for r in (did_it, forgot, wrongly):
        _live_here(r)  # the residents Køkkengruppen picks from
    shift = _shift(datetime.timedelta(days=1), spots=3, points=3)
    services.enroll(shift, wrongly)
    services.enroll(shift, forgot)
    _end(shift)  # started two hours ago
    services.complete_shift(shift)
    assert (_balance(wrongly), _balance(forgot)) == (3, 3)

    # Put on afterwards: the points come at once.
    services.admin_enroll(shift, did_it, 1, officer)
    assert _balance(did_it) == 3
    assert KitchenAssignment.objects.get(shift=shift, resident=did_it).awarded_points == 3

    # Taken off afterwards: what the shift gave goes back, absence and fine included.
    services.admin_unenroll(KitchenAssignment.objects.get(shift=shift, resident=wrongly), officer)
    assert _balance(wrongly) == 0
    services.mark_absent(KitchenAssignment.objects.get(shift=shift, resident=forgot), None, officer)
    assert _balance(forgot) == -3  # 3 back + 3 in fine
    services.admin_unenroll(KitchenAssignment.objects.get(shift=shift, resident=forgot), officer)
    assert _balance(forgot) == 0
    entry = KitchenPointEntry.objects.filter(resident=forgot).latest("id")
    assert (entry.amount, entry.created_by) == (3, officer) and entry.message.startswith("Fjernet fra")

    client = Client()
    client.force_login(officer)
    page = client.get(reverse("kitchen:shift", args=[shift.pk])).content.decode()
    assert "Skriv en beboer på" in page and "og vagtens point med det samme" in page
    assert "Fjern fra vagten" in page

    # Older than the 45 days: no more changes.
    shift.starts_at = timezone.now() - datetime.timedelta(days=46)
    shift.ends_at = shift.starts_at + datetime.timedelta(hours=1)
    shift.save()
    with pytest.raises(services.ShiftError):
        services.admin_enroll(shift, forgot, 1, officer)
    with pytest.raises(services.ShiftError):
        services.admin_unenroll(KitchenAssignment.objects.get(shift=shift, resident=did_it), officer)
    assert "Fjern fra vagten" not in client.get(reverse("kitchen:shift", args=[shift.pk])).content.decode()


def test_shift_page_tells_removing_apart_from_an_absence(make_resident: Callable) -> None:
    officer = make_resident(email="k@gahk.dk", roles=(Role.KOKKENGRUPPE,))
    resident = make_resident(email="r@gahk.dk", first_name="Rasmus")
    past, future = _shift(-datetime.timedelta(days=1)), _shift(datetime.timedelta(days=5))
    for shift in (past, future):
        KitchenAssignment.objects.create(shift=shift, resident=resident)
    client = Client()
    client.force_login(officer)

    page = client.get(reverse("kitchen:shift", args=[past.pk])).content.decode()
    assert "En rettelse, ikke en straf" in page and "En straf:" in page
    assert "Fjern fra vagten" in page and "Udeblevet…" in page
    assert "Det er ikke en udeblivelse: Rasmus får ingen bøde." in page  # the removal's confirm
    assert 'name="fine" min="0" value="3"' in page  # the default fine: the shift's points

    page = client.get(reverse("kitchen:shift", args=[future.pk])).content.decode()
    assert "Fjern fra vagten" in page  # nothing to punish before the shift: no absence, no explainer
    assert "Udeblevet…" not in page and "En rettelse, ikke en straf" not in page


def test_absence_registered_by_mistake_is_withdrawn_with_its_points_and_fine(make_resident: Callable) -> None:
    officer = make_resident(email="k@gahk.dk", roles=(Role.KOKKENGRUPPE,))
    r = make_resident(email="r@gahk.dk")
    shift = _shift(datetime.timedelta(days=1), points=3)
    services.enroll(shift, r)
    _end(shift)
    services.complete_shift(shift)
    services.mark_absent(KitchenAssignment.objects.get(shift=shift), 2, officer)
    assert _balance(r) == -2  # 3 back + 2 in fine

    client = Client()
    client.force_login(officer)
    assert (
        "Træk udeblivelsen tilbage" in client.get(reverse("kitchen:shift", args=[shift.pk])).content.decode()
    )
    assignment = KitchenAssignment.objects.get(shift=shift)
    client.post(reverse("kitchen:withdraw_absence", args=[assignment.pk]))
    assignment.refresh_from_db()
    assert _balance(r) == 3 and not assignment.is_absent
    assert Notification.objects.filter(recipient=r, title="Din udeblivelse er trukket tilbage").exists()
    with pytest.raises(services.ShiftError):  # nothing left to withdraw
        services.withdraw_absence(assignment, officer)
    services.mark_absent(assignment, None, officer)  # and it can be registered again
    assert _balance(r) == -3


def test_names_link_to_the_residents_kitchen_page_for_those_who_may_open_it(make_resident: Callable) -> None:
    officer = make_resident(email="k@gahk.dk", roles=(Role.KOKKENGRUPPE,))
    holder = make_resident(email="h@gahk.dk", first_name="Hanne")
    other = make_resident(email="o@gahk.dk")
    shift = _shift(datetime.timedelta(days=3))
    services.enroll(shift, holder)
    url = reverse("kitchen:shift", args=[shift.pk])
    client = Client()

    client.force_login(officer)
    assert (
        f'href="{reverse("kitchen:resident", args=[holder.pk])}">{holder.full_name}</a>'
        in client.get(url).content.decode()
    )
    client.force_login(holder)  # one's own name leads to Min konto
    assert f'href="{reverse("kitchen:account")}">{holder.full_name}</a>' in client.get(url).content.decode()
    client.force_login(other)  # anyone else's is plain text
    page = client.get(url).content.decode()
    assert holder.full_name in page and reverse("kitchen:resident", args=[holder.pk]) not in page


def test_take_dialog_leads_the_kitchen_group_to_the_shifts_page(make_resident: Callable) -> None:
    officer = make_resident(email="k@gahk.dk", roles=(Role.KOKKENGRUPPE,))
    admin = make_resident(email="a@gahk.dk", roles=(Role.ADMINISTRATOR,))
    resident = make_resident(email="r@gahk.dk")
    shift = _shift(datetime.timedelta(days=20))  # on the first screen of the sheet, taken by nobody
    link = f'data-duty-shift="{reverse("kitchen:shift", args=[shift.pk])}"'
    client = Client()

    client.force_login(resident)  # a resident's take dialog is the plain one
    page = client.get(reverse("kitchen:market")).content.decode()
    assert "data-duty-shift" not in page and "Gå til vagten" not in page

    for user in (officer, admin):
        client.force_login(user)
        page = client.get(reverse("kitchen:market")).content.decode()
        assert link in page and "Gå til vagten" in page
        assert "Vælg beboer" not in page  # putting someone else on happens on the shift's page
        rows = client.get(
            reverse("kitchen:sheet_rows") + f"?fra={timezone.localdate():%Y-%m-%d}"
        ).content.decode()
        assert link in rows  # the rows loaded as the sheet scrolls too


def test_an_ended_shifts_empty_spot_leads_the_kitchen_group_to_its_page(make_resident: Callable) -> None:
    officer = make_resident(email="k@gahk.dk", roles=(Role.KOKKENGRUPPE,))
    resident = make_resident(email="r@gahk.dk")
    _live_here(resident)
    shift = _shift(-datetime.timedelta(days=1))
    url = reverse("kitchen:shift", args=[shift.pk])
    client = Client()

    client.force_login(resident)  # nobody can take an ended shift themselves
    page = client.get(reverse("kitchen:history")).content.decode()
    assert "is-openable" not in page and "duty-take" not in page

    client.force_login(officer)
    page = client.get(reverse("kitchen:history")).content.decode()
    assert f'<a href="{url}" class="duty-slot is-empty is-openable"' in page
    assert f'<option value="{resident.pk}">' in client.get(url).content.decode()
    response = client.post(reverse("kitchen:admin_add", args=[shift.pk]), {"resident": resident.pk})
    assert response["Location"] == url
    assert _balance(resident) == 3  # the shift was over: its points at once


def _standard_shift(starts_in: datetime.timedelta = datetime.timedelta(days=20)) -> KitchenShift:
    shift = _shift(starts_in, spots=2)
    KitchenShift.objects.filter(pk=shift.pk).update(kind=KitchenShift.Kind.EVENING)
    shift.refresh_from_db()
    return shift


def test_kitchen_group_sets_what_a_standard_shift_gives(make_resident: Callable) -> None:
    officer = make_resident(email="k@gahk.dk", roles=(Role.KOKKENGRUPPE,))
    r = make_resident(email="r@gahk.dk")
    shift = _standard_shift()
    services.enroll(shift, r, spots=2)
    client = Client()
    client.force_login(officer)
    url = reverse("kitchen:set_points", args=[shift.pk])

    for points, expected in (("0", 0), ("25", 25), ("2", 2)):  # both ends of the range included
        client.post(url, {"points": points})
        shift.refresh_from_db()
        assert (shift.points_per_spot_total, shift.points_per_spot) == (expected, 3)
    for refused in ("26", "-1", "", "to"):
        page = client.post(url, {"points": refused}, follow=True).content.decode()
        assert "Point skal være et helt tal fra 0 til 25." in page
        shift.refresh_from_db()
        assert shift.adjusted_points == 2

    assert [s.amount for s in services.forecast(r)] == [4]  # the forecast counts what it gives now
    _end(shift)
    services.complete_shift(shift)
    assert _balance(r) == 4


def _notices(resident: object) -> list[str]:
    return list(
        Notification.objects.filter(recipient=resident, title__contains="andre point")
        .order_by("pk")
        .values_list("body", flat=True)
    )


def test_changing_an_ended_shifts_points_corrects_the_accounts_within_45_days(
    make_resident: Callable,
) -> None:
    officer = make_resident(email="k@gahk.dk", roles=(Role.KOKKENGRUPPE,))
    present, absent = make_resident(email="p@gahk.dk"), make_resident(email="a@gahk.dk")
    shift = _standard_shift()
    for r in (present, absent):
        services.enroll(shift, r)
    _end(shift)
    services.complete_shift(shift)
    assignment = KitchenAssignment.objects.get(shift=shift, resident=absent)
    services.mark_absent(assignment, 1, officer)
    assert (_balance(present), _balance(absent)) == (3, -1)

    services.set_points(shift, 2, officer)
    assert (_balance(present), _balance(absent)) == (2, -1)  # nothing to correct for the absent
    entry = present.kitchen_entries.first()
    assert (entry.amount, entry.kind, entry.created_by) == (-1, "shift", officer)
    assert "fra 3 til 2 point" in entry.message
    assert "1 point er trukket fra din konto" in _notices(present)[0]
    assert "Din konto ændres ikke" in _notices(absent)[0]
    services.set_points(shift, 5, officer)
    assert _balance(present) == 5 and "3 point er lagt til din konto" in _notices(present)[1]

    # Withdrawn, the absence gives what the shift gives now; taken off, everything goes back.
    assignment.refresh_from_db()
    services.withdraw_absence(assignment, officer)
    assert _balance(absent) == 5
    services.admin_unenroll(KitchenAssignment.objects.get(shift=shift, resident=present), officer)
    assert _balance(present) == 0

    for days, allowed in ((44, True), (46, False)):
        shift.starts_at = timezone.now() - datetime.timedelta(days=days)
        shift.save()
        page_client = Client()
        page_client.force_login(officer)
        page = page_client.get(reverse("kitchen:shift", args=[shift.pk])).content.decode()
        assert ('name="points"' in page) == allowed
    with pytest.raises(services.ShiftError, match="45 dage"):
        services.set_points(shift, 1, officer)


def test_changing_points_ahead_tells_those_on_the_shift_and_asks_first(make_resident: Callable) -> None:
    officer = make_resident(email="k@gahk.dk", roles=(Role.KOKKENGRUPPE,))
    r, other = make_resident(email="r@gahk.dk", first_name="Rasmus"), make_resident(email="o@gahk.dk")
    shift = _standard_shift()
    url = reverse("kitchen:shift", args=[shift.pk])
    client = Client()
    client.force_login(officer)
    assert "data-duty-points-confirm" not in client.get(url).content.decode()  # nobody to ask about

    services.enroll(shift, r)
    page = client.get(url).content.decode()
    assert "data-duty-points-confirm" in page and "Er du sikker?" in page
    dialog = page[page.index('<dialog class="duty-dialog" data-duty-points-dialog') :]
    assert "Rasmus" in dialog[: dialog.index("</dialog>")]
    services.set_points(shift, 2, officer)
    assert len(_notices(r)) == 1 and "2 point pr. plads i stedet for 3" in _notices(r)[0]
    assert "konto" not in _notices(r)[0] and _balance(r) == 0  # not handed out yet
    assert not _notices(other)
    with pytest.raises(services.ShiftError, match="allerede 2 point"):
        services.set_points(shift, 2, officer)
    assert len(_notices(r)) == 1

    past = _standard_shift(-datetime.timedelta(days=1))  # over, though nobody was on it
    page = client.get(reverse("kitchen:shift", args=[past.pk])).content.decode()
    assert "data-duty-points-confirm" in page and "Ingen står på vagten." in page


def test_only_the_kitchen_group_sets_points(make_resident: Callable) -> None:
    shift = _standard_shift()
    client = Client()
    for email, roles in (("r@gahk.dk", ()), ("i@gahk.dk", (Role.INSPEKTION,))):
        client.force_login(make_resident(email=email, roles=roles))
        response = client.post(reverse("kitchen:set_points", args=[shift.pk]), {"points": "2"})
        assert response.status_code == 403
        assert 'name="points"' not in client.get(reverse("kitchen:shift", args=[shift.pk])).content.decode()
    shift.refresh_from_db()
    assert shift.adjusted_points is None

    client.force_login(make_resident(email="k@gahk.dk", roles=(Role.KOKKENGRUPPE,)))
    assert 'name="points"' in client.get(reverse("kitchen:shift", args=[shift.pk])).content.decode()


def test_a_special_shifts_points_are_simply_its_own(make_resident: Callable) -> None:
    officer = make_resident(email="k@gahk.dk", roles=(Role.KOKKENGRUPPE,))
    r = make_resident(email="r@gahk.dk")
    shift = _shift(datetime.timedelta(days=3), points=4)
    services.enroll(shift, r)
    client = Client()
    client.force_login(officer)
    url = reverse("kitchen:set_points", args=[shift.pk])

    page = client.post(url, {"points": "25"}, follow=True).content.decode()
    shift.refresh_from_db()
    assert (shift.points_per_spot_total, shift.adjusted_points, shift.points_trend) == (25, None, "")
    assert 'max="25"' in page and "Fra 0 til 25." in page and "ormalt" not in page
    page = client.post(url, {"points": "26"}, follow=True).content.decode()
    assert "Point skal være et helt tal fra 0 til 25." in page
    assert "25 point pr. plads i stedet for 4" in _notices(r)[0]

    _end(shift)
    services.complete_shift(shift)
    client.post(url, {"points": "6"})  # and after it, the account follows
    assert _balance(r) == 6


def test_the_migration_folds_a_bonus_into_the_points_so_no_shift_changes() -> None:
    """0004 against stand-in rows: the column is gone from the real model."""
    import importlib
    from types import SimpleNamespace

    def shift(kind: str, points: int, bonus: int) -> SimpleNamespace:
        return SimpleNamespace(
            kind=kind,
            points_per_spot=points,
            adjusted_points=None,
            bonus_points=bonus,
            save=lambda update_fields: None,
        )

    rows = [shift("evening", 3, 2), shift("special", 4, 2)]
    model = SimpleNamespace(objects=SimpleNamespace(filter=lambda **_: rows))
    migration = importlib.import_module("kitchen.migrations.0004_shift_adjusted_points")
    migration.fold(SimpleNamespace(get_model=lambda *_: model), None)
    assert [(r.points_per_spot, r.adjusted_points) for r in rows] == [(3, 5), (6, None)]


def test_a_shift_that_gives_other_points_than_scheduled_is_marked(make_resident: Callable) -> None:
    officer = make_resident(email="k@gahk.dk", roles=(Role.KOKKENGRUPPE,))
    client = Client()
    client.force_login(make_resident())
    shift = _standard_shift(datetime.timedelta(days=2))  # in the sheet and among the offers above it

    def pages() -> list[str]:
        urls = (reverse("kitchen:market"), reverse("kitchen:shift", args=[shift.pk]))
        return [client.get(url).content.decode() for url in urls]

    for page in pages():
        assert "normalt 3" not in page and "is-less" not in page and "is-more" not in page

    services.set_points(shift, 2, officer)
    market, detail = pages()
    assert 'class="duty-pts is-less" title="2 point pr. plads (normalt 3)"' in market
    assert 'class="duty-pts is-less" title="2 point (normalt 3)"' in market  # the offer
    assert "· 2 point (normalt 3)" in market  # the take dialog
    assert "duty-points-changed is-less" in detail and "(normalt 3)" in detail

    services.set_points(shift, 4, officer)
    assert all("is-more" in page for page in pages())

    services.set_points(shift, 3, officer)  # the schedule's own number puts it back
    shift.refresh_from_db()
    assert shift.adjusted_points is None and shift.points_trend == ""


def test_rules_page_explains_the_rules_with_the_numbers_the_code_uses(make_resident: Callable) -> None:
    client = Client()
    client.force_login(make_resident())
    response = client.get(reverse("kitchen:rules"))
    page = response.content.decode()
    assert response.status_code == 200
    assert f"<strong>{services.MONTHLY_CHARGE} point</strong>" in page
    assert f"<strong>{services.FREE_UNENROLL_DAYS} dage</strong>" in page
    week = {row["label"]: [s["points"] for s in row["shifts"]] for row in response.context["week"]}
    assert week == {
        "Mandag–torsdag": [1, 1, 3],
        "Fredag": [1, 1, 4],
        "Lørdag": [1, 1, 1],
        "Søndag": [1, 1, 2],
    }
    assert "egne point oveni" not in page  # extra points with a sale are switched off
    assert reverse("kitchen:rules") in client.get(reverse("kitchen:market")).content.decode()


def test_admin_page_lists_future_special_shifts_the_next_90_days_first(make_resident: Callable) -> None:
    officer = make_resident(email="k@gahk.dk", roles=(Role.KOKKENGRUPPE,))
    taker = make_resident(email="t@gahk.dk")
    soon = _shift(datetime.timedelta(days=10), spots=3, description="Julefrokost")
    services.enroll(soon, taker)
    cancelled = _shift(datetime.timedelta(days=20), description="Maling af køkkenet", is_disabled=True)
    later = _shift(datetime.timedelta(days=120), description="Sommerfest")
    _shift(-datetime.timedelta(days=3), description="Forbi")  # over: not listed
    client = Client()
    client.force_login(officer)

    response = client.get(reverse("kitchen:admin"))
    assert response.context["specials_soon"] == [soon, cancelled]
    assert response.context["specials_later"] == [later]
    assert response.context["specials_soon"][0].seats == [True, False, False]
    page = response.content.decode()
    assert 'aria-label="1 af 3 pladser taget"' in page and "Aflyst" in page
    quiet = page[page.index('class="duty-specials-later"') :]
    assert "Sommerfest" in quiet and "0/1 taget" in quiet and "Forbi" not in page


def test_admin_pages_require_kitchen_role(make_resident: Callable) -> None:
    resident = make_resident(email="r@gahk.dk")
    officer = make_resident(email="k@gahk.dk", roles=(Role.KOKKENGRUPPE,))
    client = Client()
    client.force_login(resident)
    assert client.get(reverse("kitchen:market")).status_code == 200
    assert client.get(reverse("kitchen:account")).status_code == 200
    assert client.get(reverse("kitchen:admin")).status_code == 403

    client.force_login(officer)
    assert client.get(reverse("kitchen:admin")).status_code == 200
    day = timezone.localdate() + datetime.timedelta(days=5)
    form = {
        "description": "Julefrokost",
        "date": day.isoformat(),
        "start": "16:00",
        "end": "23:00",
        "points_per_spot": 25,
        "spots": 4,
    }
    client.post(reverse("kitchen:admin"), {**form, "points_per_spot": 26})
    assert not KitchenShift.objects.filter(kind="special").exists()  # over the most a shift may give
    response = client.post(reverse("kitchen:admin"), form)
    special = KitchenShift.objects.get(kind="special")
    assert response.status_code == 302
    assert (special.title, special.spots, special.points_per_spot) == ("Julefrokost", 4, 25)
    assert client.get(reverse("kitchen:shift", args=[special.pk])).status_code == 200

    client.post(reverse("kitchen:resident", args=[resident.pk]), {"amount": "3", "message": "Ekstra"})
    assert _balance(resident) == 3
    assert client.get(reverse("kitchen:dashboard")).status_code == 200

    client.force_login(resident)
    assert client.get(reverse("kitchen:dashboard")).status_code == 403
    assert client.get(reverse("kitchen:resident", args=[officer.pk])).status_code == 403


def test_inspektion_sees_the_overview_and_forecasts_but_nothing_administrative(
    make_resident: Callable,
) -> None:
    resident = make_resident(email="r@gahk.dk")
    _live_here(resident)
    inspector = make_resident(email="i@gahk.dk", roles=(Role.INSPEKTION,))
    shift = _shift(datetime.timedelta(days=3))
    client = Client()
    client.force_login(inspector)

    assert client.get(reverse("kitchen:dashboard")).status_code == 200
    page = client.get(reverse("kitchen:resident", args=[resident.pk]))
    assert page.status_code == 200
    assert 'id="kitchen-forecast-data"' in page.content.decode()
    assert "Manuel postering" not in page.content.decode()
    assert reverse("kitchen:admin") not in client.get(reverse("kitchen:dashboard")).content.decode()

    before = _balance(resident)
    response = client.post(reverse("kitchen:resident", args=[resident.pk]), {"amount": "3", "message": "x"})
    assert response.status_code == 403 and _balance(resident) == before
    assert client.get(reverse("kitchen:admin")).status_code == 403
    assert client.post(reverse("kitchen:disable", args=[shift.pk]), {"reason": "x"}).status_code == 403
    assert client.post(reverse("kitchen:set_points", args=[shift.pk]), {"points": "2"}).status_code == 403


def _months_ago(months: int) -> tuple[int, int]:
    year, month = active_period()
    then = services.add_months(datetime.date(year, month, 1), -months)
    return then.year, then.month


def test_moved_out_lists_former_residents_the_most_recent_first(make_resident: Callable) -> None:
    """By move-out date; without one, by the last alumneliste they were on."""
    officer = make_resident(email="k@gahk.dk", roles=(Role.KOKKENGRUPPE,))
    _live_here(officer)
    year, month = active_period()
    this_month = datetime.date(year, month, 1)
    long_gone = make_resident(email="a@gahk.dk", move_out_date=this_month - datetime.timedelta(days=400))
    no_date = make_resident(email="b@gahk.dk")
    _live_here(no_date, *_months_ago(3))
    _live_here(no_date, *_months_ago(2))
    just_left = make_resident(email="c@gahk.dk", move_out_date=this_month)
    _live_here(just_left, *_months_ago(1))
    in_that_month = make_resident(email="d@gahk.dk", move_out_date=datetime.date(*_months_ago(2), 20))
    # Not moved out: still on the list although the date has passed, and not yet moved in.
    _live_here(make_resident(email="e@gahk.dk", move_out_date=this_month))
    _live_here(make_resident(email="f@gahk.dk"), *_months_ago(-1))
    services.manual_entry(just_left, -5, "Mangler vagter", officer)
    services.manual_entry(just_left, 2, "Hjalp til", officer)

    client = Client()
    client.force_login(officer)
    assert reverse("kitchen:moved_out") in client.get(reverse("kitchen:dashboard")).content.decode()
    response = client.get(reverse("kitchen:moved_out"))
    rows = response.context["rows"]
    assert [row["resident"] for row in rows] == [just_left, no_date, in_that_month, long_gone]
    assert [row["balance"] for row in rows] == [-3, 0, 0, 0]
    assert rows[0]["latest"] is not None and rows[1]["latest"] is None
    assert rows[1]["last_month"] == datetime.date(*_months_ago(2), 1)
    page = response.content.decode()
    assert reverse("kitchen:resident", args=[just_left.pk]) in page
    assert client.get(reverse("kitchen:resident", args=[just_left.pk])).status_code == 200


def test_moved_out_is_paged_by_20_and_searched_across_all_pages(make_resident: Callable) -> None:
    admin = make_resident(email="admin@gahk.dk", roles=(Role.ADMINISTRATOR,))
    _live_here(admin)
    today = timezone.localdate()
    gone = [
        make_resident(
            email=f"r{i}@gahk.dk",
            first_name="Vilma" if i in (3, 21) else "Anders",
            last_name=f"Nr{i}",
            move_out_date=today - datetime.timedelta(days=i),
        )
        for i in range(22)
    ]
    client = Client()
    client.force_login(admin)
    url = reverse("kitchen:moved_out")

    def shown(**params: str) -> list[object]:
        return [row["resident"] for row in client.get(url, params).context["rows"]]

    assert shown() == gone[:20]
    assert shown(page="2") == gone[20:]
    assert shown(q="vilma") == [gone[3], gone[21]]
    assert shown(q="vilma nr21") == [gone[21]]
    assert shown(q="r21@gahk") == [gone[21]]
    assert shown(q="ukendt") == []
    # The other pages keep the search.
    assert "?q=gahk+r&amp;page=2" in client.get(url, {"q": "gahk r"}).content.decode()


def test_only_the_kitchen_group_and_administrators_see_who_has_moved_out(make_resident: Callable) -> None:
    client = Client()
    for email, roles, status in (
        ("k@gahk.dk", (Role.KOKKENGRUPPE,), 200),
        ("adm@gahk.dk", (Role.ADMINISTRATOR,), 200),
        ("i@gahk.dk", (Role.INSPEKTION,), 403),
        ("r@gahk.dk", (), 403),
    ):
        client.force_login(make_resident(email=email, roles=roles))
        assert client.get(reverse("kitchen:moved_out")).status_code == status, email
    client.force_login(make_resident(email="i2@gahk.dk", roles=(Role.INSPEKTION,)))
    assert reverse("kitchen:moved_out") not in client.get(reverse("kitchen:dashboard")).content.decode()


def test_resident_enrolls_through_the_view(make_resident: Callable) -> None:
    r = make_resident()
    shift = _shift(datetime.timedelta(days=3))
    client = Client()
    client.force_login(r)
    client.post(reverse("kitchen:enroll", args=[shift.pk]), {"spots": "1"})
    assert KitchenAssignment.objects.filter(shift=shift, resident=r).exists()


def test_sheet_shows_slots_and_take_button_returns_to_it(make_resident: Callable) -> None:
    r = make_resident(first_name="Vilma")
    services.ensure_calendar()
    shift = KitchenShift.objects.filter(kind="evening", starts_at__gt=timezone.now()).first()
    client = Client()
    client.force_login(r)
    page = client.get(reverse("kitchen:market")).content.decode()
    assert "17:30–21:00" in page and ">Ledig<" in page
    assert "data-duty-confirm=" in page and "data-duty-dialog" in page

    response = client.post(reverse("kitchen:enroll", args=[shift.pk]), {"spots": "1", "next": "market"})
    assert response["Location"].endswith(f"#dag-{shift.date:%Y-%m-%d}")
    page = client.get(response["Location"]).content.decode()
    assert "duty-slot is-mine" in page and "Vilma" in page


def test_sheet_folds_a_special_shift_to_its_name_time_points_and_spots_taken(make_resident: Callable) -> None:
    taker = make_resident(email="t@gahk.dk", first_name="Tove")
    viewer = make_resident(email="v@gahk.dk")
    shift = _shift(datetime.timedelta(days=5), spots=3, points=2, description="Julefrokost – opvask")
    services.enroll(shift, taker)
    client = Client()
    client.force_login(viewer)
    page = client.get(reverse("kitchen:market")).content.decode()

    folded = page[page.index('<details class="duty-special') : page.index("</summary>")]
    assert "Julefrokost – opvask" in folded and "1/3 taget" in folded
    assert '<span class="duty-pts">2</span>' in folded and "2 point pr. plads" in folded
    assert "Tove" not in folded  # the takers only show when it is opened
    body = page[page.index("</summary>") : page.index("</details>")]
    assert "Tove" in body and ">Ledig<" in body
    assert 'class="duty-special is-free"' in page  # green while a spot is free for you

    client.force_login(taker)  # blue when one of its spots is yours
    assert 'class="duty-special is-mine"' in client.get(reverse("kitchen:market")).content.decode()

    # A free spot within 24 hours is marked, in the sheet and on the folded box.
    _shift(datetime.timedelta(hours=10), description="Oprydning")
    client.force_login(viewer)
    page = client.get(reverse("kitchen:market")).content.decode()
    assert 'class="duty-special is-free is-critical"' in page
    assert 'class="duty-slot is-free is-critical"' in page
    assert "– starter inden for 24 timer" in page


def test_extra_spots_of_a_multi_spot_holder_render_as_overridable(make_resident: Callable) -> None:
    holder = make_resident(email="h@gahk.dk", first_name="Holger")
    other = make_resident(email="o@gahk.dk")
    services.ensure_calendar()
    shift = KitchenShift.objects.filter(kind="evening", spots=2, starts_at__gt=timezone.now()).first()
    services.enroll(shift, holder, spots=2)
    client = Client()

    client.force_login(holder)  # the holder never sees their own spots as overridable
    page = client.get(reverse("kitchen:market")).content.decode()
    assert "duty-take-label" not in page

    client.force_login(other)
    page = client.get(reverse("kitchen:market")).content.decode()
    assert page.count("duty-take-label") == 1
    client.post(reverse("kitchen:enroll", args=[shift.pk]), {"spots": "1", "next": "market"})
    assert KitchenAssignment.objects.get(resident=holder).spots == 1
    assert KitchenAssignment.objects.get(resident=other).spots == 1


def test_sheet_shows_30_days_and_loads_more_up_to_the_horizon(make_resident: Callable) -> None:
    client = Client()
    client.force_login(make_resident())
    today = timezone.localdate()
    page = client.get(reverse("kitchen:market")).content.decode()
    assert f'id="dag-{today + datetime.timedelta(days=30):%Y-%m-%d}"' in page
    assert f'id="dag-{today + datetime.timedelta(days=31):%Y-%m-%d}"' not in page
    assert f"?fra={today + datetime.timedelta(days=31):%Y-%m-%d}" in page

    horizon = services.calendar_horizon()
    last = client.get(reverse("kitchen:sheet_rows"), {"fra": f"{horizon:%Y-%m-%d}"}).content.decode()
    assert f'id="dag-{horizon:%Y-%m-%d}"' in last and "duty-more" not in last

    # A loaded chunk only gets a month heading where a month actually begins.
    fra = today + datetime.timedelta(days=30)
    chunk = client.get(reverse("kitchen:sheet_rows"), {"fra": f"{fra:%Y-%m-%d}"}).content.decode()
    firsts = sum((fra + datetime.timedelta(days=i)).day == 1 for i in range(30))
    assert chunk.count('class="duty-month"') == firsts


def test_each_run_of_weekdays_and_each_weekend_opens_with_its_times(make_resident: Callable) -> None:
    """The heads of a phone's sheet: one per run, also across the days added while scrolling."""
    services.ensure_calendar()
    client = Client()
    client.force_login(make_resident(email="ida@example.com"))
    today = timezone.localdate()

    def rows(url: str, **params: str) -> list[tuple[str, str]]:
        html = client.get(reverse(url), params).content.decode()
        return re.findall(r'<tr (?:class="duty-times( is-weekend-times)?"|id="dag-([\d-]+)")', html)

    # Every start of a chunk within a week: in the middle of a run, on a Saturday and on a Monday.
    for days in range(31, 38):
        start = today + datetime.timedelta(days=days)
        shown = rows("kitchen:market", til=f"{start:%Y-%m-%d}") + rows(
            "kitchen:sheet_rows", fra=f"{start:%Y-%m-%d}"
        )
        _assert_a_head_per_run(shown)
    _assert_a_head_per_run(rows("kitchen:history"))

    market = client.get(reverse("kitchen:market")).content.decode()
    weekend = market.split('class="duty-times is-weekend-times"')[1].split("</tr>")[0]
    assert re.findall(r"<th>(.*?)</th>", weekend) == ["Lør-søn", "8:00–10:00", "13:00–14:00", "19:00–20:00"]


def _assert_a_head_per_run(rows: list[tuple[str, str]]) -> None:
    head: bool | None = None  # the last head: is it a weekend's?
    fresh = False  # no day under it yet
    for weekend, day in rows:
        if not day:
            assert not fresh and bool(weekend) != head, "two heads for one run"
            head, fresh = bool(weekend), True
        else:
            assert head == (datetime.date.fromisoformat(day).weekday() >= 5), day
            fresh = False
    assert head is not None


def test_sheet_marks_where_free_unenrolment_starts(make_resident: Callable) -> None:
    client = Client()
    client.force_login(make_resident())
    cutoff = timezone.localdate() + datetime.timedelta(days=services.FREE_UNENROLL_DAYS)
    page = client.get(reverse("kitchen:market")).content.decode()
    assert page.count('class="duty-ruler"') == 1
    ruler, cutoff_row = page.index("duty-ruler"), page.index(f'id="dag-{cutoff:%Y-%m-%d}"')
    assert ruler < cutoff_row
    assert page.index(f'id="dag-{cutoff - datetime.timedelta(days=1):%Y-%m-%d}"') < ruler


def test_history_pages_through_the_past(make_resident: Callable) -> None:
    r = make_resident()
    old = _shift(-datetime.timedelta(days=40))
    KitchenAssignment.objects.create(shift=old, resident=r)
    client = Client()
    client.force_login(r)
    first = client.get(reverse("kitchen:history")).content.decode()
    assert f'id="dag-{old.date:%Y-%m-%d}"' not in first and "Ældre" in first
    older = timezone.localdate() - datetime.timedelta(days=30)
    page = client.get(reverse("kitchen:history"), {"til": f"{older:%Y-%m-%d}"}).content.decode()
    assert f'id="dag-{old.date:%Y-%m-%d}"' in page and "Nyere" in page


def test_assigned_shift_appears_in_personal_calendar_feed(make_resident: Callable) -> None:
    r = make_resident()
    shift = _shift(datetime.timedelta(days=3))
    services.enroll(shift, r)
    token = CalendarSubscription.for_resident(r).token
    body = Client().get(reverse("calendars:feed", args=[token])).content.decode()
    assert f"UID:koekkenvagt-{shift.pk}@gahk.dk" in body
    assert f"/koekkenvagter/vagt/{shift.pk}" in body and "/intern/" not in body


@pytest.mark.usefixtures("sale_bonus_on")
def test_market_lists_free_spots_within_72_hours_and_everything_for_sale_in_one_list(
    make_resident: Callable,
) -> None:
    seller = make_resident(email="s@gahk.dk", first_name="Sigrid")
    viewer = make_resident(email="v@gahk.dk")
    later = _shift(datetime.timedelta(days=10), description="Sælges senere")
    services.enroll(later, seller)
    services.put_for_sale(KitchenAssignment.objects.get(shift=later), 2)
    soon = _shift(datetime.timedelta(hours=10), spots=2, points=4, description="Snart ledig")
    distant = _shift(datetime.timedelta(days=5), description="Ledig om fem dage")  # not within 72 hours
    client = Client()
    client.force_login(viewer)

    response = client.get(reverse("kitchen:market"))
    # The page also fills in the standard calendar, whose own shifts are left out here.
    offers = [o for o in response.context["offers"] if o["shift"] in (soon, later, distant)]
    assert [(o["kind"], o["shift"]) for o in offers] == [("free", soon), ("sale", later)]
    assert offers[0]["urgency"] == "critical" and offers[0]["seats"] == [False, False]
    assert offers[1]["bonus"] == 2 and not offers[1]["mine"]
    page = response.content.decode()
    listing = page[
        page.index('<ul class="duty-offers">') : page.index("</ul>", page.index('<ul class="duty-offers">'))
    ]
    assert 'class="duty-offer is-free is-critical"' in listing and 'class="duty-offer is-sale"' in listing
    assert "Snart ledig" in listing and "Sigrid" in listing and ">+2<" in listing
    assert "point pr. plads" not in listing and "Ledig om fem dage" not in listing
    assert 'aria-label="2 af 2 pladser ledige"' in listing


@pytest.mark.usefixtures("sale_bonus_on")
def test_shift_for_sale_notifies_this_months_residents_but_not_the_seller(make_resident: Callable) -> None:
    seller, buyer, outsider = (make_resident(email=f"{n}@gahk.dk") for n in ("s", "b", "o"))
    _live_here(seller)
    _live_here(buyer)
    shift = _shift(datetime.timedelta(days=2))
    services.enroll(shift, seller)
    services.put_for_sale(KitchenAssignment.objects.get(shift=shift), 2)
    row = Notification.objects.get()
    assert (row.recipient_id, row.category) == (buyer.pk, categories.KITCHEN)
    assert row.body.endswith("(+2 ekstra point)")
    assert row.expires_at == shift.starts_at
    assert outsider.pk != row.recipient_id


def test_shift_for_sale_more_than_a_week_ahead_is_not_announced(make_resident: Callable) -> None:
    seller, other = make_resident(email="s@gahk.dk"), make_resident(email="b@gahk.dk")
    _live_here(seller)
    _live_here(other)
    shift = _shift(datetime.timedelta(days=10))
    services.enroll(shift, seller)
    services.put_for_sale(KitchenAssignment.objects.get(shift=shift), 0)
    assert not Notification.objects.exists()


def test_seller_s_message_is_shown_with_the_offer_and_in_the_notification(make_resident: Callable) -> None:
    seller = make_resident(email="s@gahk.dk", first_name="Sigrid")
    buyer = make_resident(email="b@gahk.dk")
    _live_here(seller)
    _live_here(buyer)
    shift = _shift(datetime.timedelta(days=2))
    services.enroll(shift, seller)
    assignment = KitchenAssignment.objects.get(shift=shift)
    client = Client()
    client.force_login(seller)
    sell = reverse("kitchen:sell", args=[assignment.pk])

    client.post(sell, {"message": "x" * 251})
    assert not KitchenAssignment.objects.get(pk=assignment.pk).for_sale
    assert not Notification.objects.exists()

    client.post(sell, {"message": "  Jeg skal\r\n til lægen  "})
    assignment.refresh_from_db()
    assert (assignment.for_sale, assignment.sale_message) == (True, "Jeg skal til lægen")
    assert Notification.objects.get().body.endswith(": „Jeg skal til lægen“")

    client.force_login(buyer)
    for page in (reverse("kitchen:shift", args=[shift.pk]), reverse("kitchen:market")):
        assert "„Jeg skal til lægen“" in client.get(page).content.decode()

    services.cancel_sale(assignment)
    assert KitchenAssignment.objects.get(pk=assignment.pk).sale_message == ""
    services.put_for_sale(assignment, 0, "Igen")
    services.buy(assignment, buyer)
    assert KitchenAssignment.objects.get(pk=assignment.pk).sale_message == ""


def test_a_long_sale_message_is_cut_with_its_quote_closed(make_resident: Callable) -> None:
    seller, other = make_resident(email="s@gahk.dk"), make_resident(email="b@gahk.dk")
    _live_here(seller)
    _live_here(other)
    shift = _shift(datetime.timedelta(days=2), description="Julefrokost " * 8)
    services.enroll(shift, seller)
    services.put_for_sale(KitchenAssignment.objects.get(shift=shift), 0, "y" * 250)
    body = Notification.objects.get().body
    assert len(body) == 300 and body.endswith("y…“")


def test_unmanned_shifts_notify_everyone_within_a_day_and_the_negative_within_three(
    make_resident: Callable,
) -> None:
    fine, broke = make_resident(email="f@gahk.dk"), make_resident(email="n@gahk.dk")
    _live_here(fine)
    _live_here(broke)
    services.post_entry(broke.pk, -1, "x", KitchenPointEntry.Kind.MANUAL)
    _shift(datetime.timedelta(hours=48))
    services.notify_unmanned_daily()
    assert list(Notification.objects.values_list("recipient_id", flat=True)) == [broke.pk]

    Notification.objects.all().delete()
    _shift(datetime.timedelta(hours=5))
    services.notify_unmanned_daily()
    assert sorted(Notification.objects.values_list("recipient_id", flat=True)) == sorted([fine.pk, broke.pk])


def test_zones_are_green_yellow_red_and_alarm_under_minus_six() -> None:
    assert [services.zone(b) for b in (3, 2, 0, -1, -6, -7)] == [
        "good",
        "warn",
        "warn",
        "neg",
        "neg",
        "alarm",
    ]


def test_forecast_books_held_shifts_and_the_monthly_charges(make_resident: Callable) -> None:
    r = make_resident()
    _live_here(r)
    services.post_entry(r.pk, 5, "start", KitchenPointEntry.Kind.MANUAL)
    services.enroll(_shift(datetime.timedelta(days=2), points=3), r)
    # Lone holder of one of two spots: only their own spot counts, as somebody else may take the other.
    services.enroll(_shift(datetime.timedelta(days=5), spots=2, points=3), r)
    services.enroll(_shift(datetime.timedelta(days=8), spots=2, points=3), r, spots=2)
    cancelled = _shift(datetime.timedelta(days=6))
    services.enroll(cancelled, r)
    services.disable_shift(cancelled, "Lukket")

    steps = services.forecast(r)
    assert [s.at for s in steps] == sorted(s.at for s in steps)
    assert sorted(s.amount for s in steps) == [-4, -4, -4, 3, 3, 6]
    assert "(2 pladser)" in next(s.label for s in steps if s.amount == 6)
    running = 5
    for step in steps:
        running += step.amount
        assert step.balance == running
    assert steps[-1].balance == 5 + 3 + 3 + 6 - 3 * services.MONTHLY_CHARGE
    assert services.balance_at(5, steps, timezone.now()) == 5
    assert services.balance_at(5, steps, steps[-1].at) == steps[-1].balance


def test_forecast_charges_follow_move_out_and_published_lists(make_resident: Callable) -> None:
    year, month = active_period()
    next_month = services.add_months(datetime.date(year, month, 1), 1)
    leaving = make_resident(email="l@gahk.dk", move_out_date=next_month + datetime.timedelta(days=10))
    _live_here(leaving)
    assert [s.amount for s in services.forecast(leaving)] == [-4]

    # Not here now, but on next month's published list: charged for that month only.
    arriving = make_resident(email="a@gahk.dk")
    _live_here(arriving, next_month.year, next_month.month)
    assert [s.at.date() for s in services.forecast(arriving)] == [next_month]

    # Here now, but left off next month's published list: that month is skipped, later ones assumed.
    dropped = make_resident(email="d@gahk.dk")
    _live_here(dropped)
    assert next_month not in [s.at.date() for s in services.forecast(dropped)]
    assert len(services.forecast(dropped)) == 2


def test_account_page_draws_the_forecast_and_raises_the_alarm_under_minus_six(
    make_resident: Callable,
) -> None:
    r = make_resident()
    _live_here(r)
    services.post_entry(r.pk, 10, "start", KitchenPointEntry.Kind.MANUAL)
    client = Client()
    client.force_login(r)

    page = client.get(reverse("kitchen:account")).content.decode()
    assert 'id="kitchen-forecast-data"' in page and "forecast-alarm" not in page

    services.post_entry(r.pk, -12, "bøde", KitchenPointEntry.Kind.MANUAL)
    page = client.get(reverse("kitchen:account")).content.decode()
    assert "forecast-alarm" in page and "Du rammer -10 point" in page


def test_resident_page_warns_only_of_a_dip_under_minus_six_within_the_binding_30_days(
    make_resident: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    officer = make_resident(email="k@gahk.dk", roles=(Role.KOKKENGRUPPE,))
    r = make_resident(email="b@gahk.dk", first_name="Bente")
    _live_here(r)
    services.post_entry(r.pk, 20, "start", KitchenPointEntry.Kind.MANUAL)
    officer_client, own_client = Client(), Client()
    officer_client.force_login(officer)
    own_client.force_login(r)

    def dip_in(days: int) -> None:
        at = timezone.now() + datetime.timedelta(days=days)
        step = services.ForecastStep(at=at, amount=-28, label="Månedlig afregning", balance=-8)
        monkeypatch.setattr(services, "forecast", lambda resident: [step])

    # Under -6 only after the binding 30 days: tentative, so the overview's page leaves it to the
    # resident, whose own page still warns them.
    dip_in(services.OUTLOOK_DAYS + 10)
    page = officer_client.get(reverse("kitchen:resident", args=[r.pk])).content.decode()
    assert "forecast-alarm" not in page
    assert "Du rammer -8 point" in own_client.get(reverse("kitchen:account")).content.decode()

    dip_in(services.OUTLOOK_DAYS - 10)
    page = officer_client.get(reverse("kitchen:resident", args=[r.pk])).content.decode()
    assert "forecast-alarm" in page and "Bente rammer -8 point" in page


def test_overview_judges_low_balances_at_30_days_and_at_the_end_of_the_calendar(
    make_resident: Callable,
) -> None:
    officer = make_resident(email="k@gahk.dk", roles=(Role.KOKKENGRUPPE,))
    soon_only = make_resident(email="c@gahk.dk", first_name="Ida")
    later_only = make_resident(email="m@gahk.dk", first_name="Mads")
    sinking = make_resident(email="s@gahk.dk", first_name="Bo")
    flush = make_resident(email="f@gahk.dk", first_name="Eva")
    for r in (soon_only, later_only, sinking, flush):
        _live_here(r)
    # The page charges this month first, so these are -6, -6, -13 and 16 once it has loaded; three
    # more monthly charges (-12) fall before the end of the calendar.
    services.post_entry(soon_only.pk, -2, "x", KitchenPointEntry.Kind.MANUAL)
    services.post_entry(later_only.pk, -2, "x", KitchenPointEntry.Kind.MANUAL)
    services.post_entry(sinking.pk, -9, "x", KitchenPointEntry.Kind.MANUAL)
    services.post_entry(flush.pk, 20, "x", KitchenPointEntry.Kind.MANUAL)
    # 16 points inside the binding 30 days: fine then (-6 + 16, less at most two charges), short at
    # the end (-6 + 16 - 12).
    for days in (2, 3, 4, 5):
        services.enroll(_shift(datetime.timedelta(days=days), points=4), soon_only)
    # 20 points, all after the 30 days: short then, fine at the end (-6 + 20 - 12).
    for days in (40, 45, 50, 55, 60):
        services.enroll(_shift(datetime.timedelta(days=days), points=4), later_only)

    client = Client()
    client.force_login(officer)
    response = client.get(reverse("kitchen:dashboard"))
    low = {row.resident.pk: row for row in response.context["low"]}
    assert set(low) == {soon_only.pk, later_only.pk, sinking.pk}
    fine = {pk: (row.soon >= 0, row.end_balance >= 0) for pk, row in low.items()}
    assert fine == {soon_only.pk: (True, False), later_only.pk: (False, True), sinking.pk: (False, False)}
    assert low[sinking.pk].soon_zone == "alarm"
    assert [row.resident for row in response.context["rows"]] == [sinking, later_only, soon_only, flush]
    assert response.context["negative_now"] == 3 and response.context["alarm_now"] == 1
    assert response.context["negative_end"] == 2
    # The end of the calendar is named by how far ahead it is, never by its date.
    end_days = (services.calendar_horizon() - timezone.localdate()).days
    assert response.context["end_days"] == end_days and 89 <= end_days <= 92
    distribution = [d["label"] for d in response.context["distribution"]]
    assert distribution == ["Nu", f"Om {services.OUTLOOK_DAYS} dage", f"Om {end_days} dage"]
    page = response.content.decode()
    assert page.count(f"Om {end_days} dage <span") == 2

    # Each resident's chart gets a point where the binding 30 days end, for the dashed part to start.
    chart = client.get(reverse("kitchen:resident", args=[later_only.pk])).context["forecast"]["chart"]
    outlook = next(p for p in chart["points"] if p.get("kind") == "outlook")
    assert outlook["x"] == chart["outlookAt"] and outlook["y"] < 0
