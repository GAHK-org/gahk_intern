"""Regnskab (accounting) role: gated settlement view of moved-out residents' AK + ØK status (F-010)."""

from collections.abc import Callable

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from ak.models import AkEntry
from core.models import Room, Workgroup
from oelkaelder.ledger import open_shopper_account
from oelkaelder.models import Shopper
from oelkaelder.services import record_deposit
from regnskab import alumneregning, economic, tasks
from residents.models import Account, Person, Residency, Resident, prev_period


@pytest.fixture(autouse=True)
def _any_account_name_matches(monkeypatch: pytest.MonkeyPatch) -> None:
    """The e-conomic mocks here use placeholder account names; the name check itself is tested in
    test_economic_account_number.py."""
    monkeypatch.setattr(alumneregning, "account_name_matches", lambda resident, name: True)


def _setup_leaver_and_stayer(make_resident: Callable) -> None:
    """A leaver (present last month, gone this month) with AK debt + ØK balance, plus a current stayer."""
    now = timezone.localtime()
    cy, cm = now.year, now.month
    py, pm = prev_period((cy, cm))

    stayer = make_resident(email="stay@gahk.dk", first_name="Sta", last_name="Yer")
    Residency.objects.create(
        resident=stayer.house,
        year=cy,
        month=cm,
        room=Room.objects.create(legacy_index=2, number=4, floor="stuen", side="mod gården"),
    )

    leaver = make_resident(email="leaver@gahk.dk", first_name="Lea", last_name="Ver")
    Residency.objects.create(
        resident=leaver.house,
        year=py,
        month=pm,
        room=Room.objects.create(legacy_index=1, number=3, floor="stuen", side="mod gaden"),
    )
    AkEntry.objects.create(resident=leaver, delta=-4)  # owes 4 krydser
    for amount in (5000, 2000):  # two accounts → 70,00 kr total, exercises the cross-account sum
        record_deposit(
            Shopper.objects.create(resident=leaver, credit_account=open_shopper_account(leaver)),
            amount,
            actor=None,
        )


def _mock_entries(
    monkeypatch: pytest.MonkeyPatch,
    posted: list[economic.LedgerEntry] | None = None,
    drafts: list[economic.LedgerEntry] | None = None,
) -> None:
    monkeypatch.setattr(economic, "get_posted_entries_in_range", lambda n, f, t: posted or [])
    monkeypatch.setattr(economic, "get_draft_entries_for_account", lambda n: drafts or [])


@pytest.mark.django_db
def test_leavers_show_ak_and_oek_status(make_resident: Callable) -> None:
    _setup_leaver_and_stayer(make_resident)
    acc = make_resident(email="acc@gahk.dk", roles=("regnskab",))
    c = Client()
    c.force_login(acc)

    html = c.get(reverse("regnskab:overview")).content.decode()
    leavers = html.split("Slå en beboer op")[0]

    assert "Lea Ver" in leavers  # the leaver is listed
    assert "Sta Yer" not in leavers  # a current resident is NOT a leaver
    assert "-4 krydser" in html  # AK shown as raw krydser
    assert "70,00 kr" in html  # ØK balance summed across both accounts
    assert "003" in html  # prior-month room number


@pytest.mark.django_db
def test_lookup_finds_any_resident(make_resident: Callable) -> None:
    _setup_leaver_and_stayer(make_resident)
    acc = make_resident(email="acc@gahk.dk", roles=("regnskab",))
    c = Client()
    c.force_login(acc)

    # The stayer is not a leaver, so finding them proves the free lookup works.
    html = c.get(reverse("regnskab:overview"), {"q": "Sta"}).content.decode()
    assert "Sta Yer" in html


@pytest.mark.django_db
def test_view_is_regnskab_gated(make_resident: Callable) -> None:
    plain = make_resident(email="plain@gahk.dk")
    admin = make_resident(email="admin@gahk.dk", roles=("administrator",))

    plain_c = Client()
    plain_c.force_login(plain)
    assert plain_c.get(reverse("regnskab:overview")).status_code == 403

    admin_c = Client()
    admin_c.force_login(admin)  # administrator implies every role
    assert admin_c.get(reverse("regnskab:overview")).status_code == 200


@pytest.mark.django_db
def test_economic_account_number_not_editable_via_django_admin_by_regnskab_alone(
    make_resident: Callable,
) -> None:
    """A plain regnskab-role user must not reach the Django Admin change form for a Account."""
    acc = make_resident(email="acc@gahk.dk", roles=("regnskab",))
    target = make_resident(email="target@gahk.dk", economic_account_number=4207)
    c = Client()
    c.force_login(acc)

    response = c.get(f"/django-admin/residents/account/{target.pk}/change/")

    assert response.status_code != 200


@pytest.mark.django_db
def test_economic_account_number_editable_via_django_admin_by_approved_administrator(
    make_resident: Callable,
) -> None:
    from residents.models import AdminAccessGrant

    admin = make_resident(email="admin@gahk.dk", roles=("administrator",))
    AdminAccessGrant.objects.filter(resident=admin).update(status=AdminAccessGrant.Status.APPROVED)
    target = make_resident(email="target@gahk.dk", economic_account_number=4207)
    c = Client()
    c.force_login(admin)

    response = c.get(f"/django-admin/residents/account/{target.pk}/change/")

    assert response.status_code == 200


@pytest.mark.django_db
def test_send_alumneregninger_requires_regnskab_role(make_resident: Callable) -> None:
    plain = make_resident(email="plain@gahk.dk")
    c = Client()
    c.force_login(plain)

    assert c.post(reverse("regnskab:send_alumneregninger")).status_code == 403


@pytest.mark.django_db
def test_send_alumneregninger_rejects_get(make_resident: Callable) -> None:
    acc = make_resident(email="acc@gahk.dk", roles=("regnskab",))
    c = Client()
    c.force_login(acc)

    assert c.get(reverse("regnskab:send_alumneregninger")).status_code == 405


@pytest.mark.django_db
def test_send_alumneregninger_queues_the_task_and_the_status_page_shows_the_result(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    """The send is a background task (Celery), not inline in the request — the POST just queues it and
    redirects to the status page. CELERY_TASK_ALWAYS_EAGER (test settings) runs the task inline, so by
    the time the redirect is followed the result is already there."""
    alumne = make_resident(
        email="alumne@gahk.dk", economic_account_number=1101, first_name="Alu", last_name="Mne"
    )
    Residency.objects.create(
        resident=alumne.house,
        year=2026,
        month=8,
        room=Room.objects.create(legacy_index=1, number=1, floor="stuen", side="mod gaden"),
    )
    # Created AFTER the Residency above: active_period() picks the most recent Residency's (year,
    # month) over today's real calendar month once one exists, so "acc"'s role grant must be made
    # for whatever active_period() resolves to at that point, not whatever it was before.
    acc = make_resident(email="acc@gahk.dk", roles=("regnskab",))
    monkeypatch.setattr(economic, "get_account", lambda n: economic.EconomicAccount(n, "x", 600.0))
    _mock_entries(monkeypatch)  # nothing posted this period
    c = Client()
    c.force_login(acc)

    response = c.post(reverse("regnskab:send_alumneregninger"), {"fra": "2026-08-01", "til": "2026-08-31"})
    assert response.status_code == 302
    html = c.get(response.url).content.decode()

    assert "Alu Mne" in html
    assert "Sendt" in html
    assert "videreført" in html


@pytest.mark.django_db
def test_send_alumneregninger_auth_error_does_not_crash_the_request(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    """An invalid/revoked e-conomic connection fails the task (tasks.py), not the view —
    there is no HTTP response left for a background job to show an error on. The POST itself always
    just queues and redirects; the status page simply shows nobody processed yet."""
    alumne = make_resident(email="alumne@gahk.dk", economic_account_number=1101)
    Residency.objects.create(
        resident=alumne.house,
        year=2026,
        month=8,
        room=Room.objects.create(legacy_index=1, number=1, floor="stuen", side="mod gaden"),
    )
    acc = make_resident(email="acc@gahk.dk", roles=("regnskab",))  # see note above: created after

    def get_account(account_number: int) -> economic.EconomicAccount:
        raise economic.EconomicAuthError("token revoked")

    monkeypatch.setattr(economic, "get_account", get_account)
    # The job does fail (#397) — but on the worker, not in the request, as with a real broker.
    monkeypatch.setattr(
        tasks.send_alumneregninger_task,
        "delay",
        lambda *args: tasks.send_alumneregninger_task.apply(args=args, throw=False),
    )
    c = Client()
    c.force_login(acc)

    response = c.post(reverse("regnskab:send_alumneregninger"), {"fra": "2026-08-01", "til": "2026-08-31"})

    assert response.status_code == 302  # queuing always succeeds, whatever the task later does
    html = c.get(response.url).content.decode()
    assert "Venter" in html  # nobody was actually processed


@pytest.mark.django_db
def test_send_alumneregninger_rejects_missing_period(make_resident: Callable) -> None:
    acc = make_resident(email="acc@gahk.dk", roles=("regnskab",))
    c = Client()
    c.force_login(acc)

    response = c.post(reverse("regnskab:send_alumneregninger"), {"fra": "2026-08-01"})  # no "til"

    assert response.status_code == 302
    assert response.url == reverse("regnskab:overview")


@pytest.mark.django_db
def test_send_alumneregninger_rejects_fra_after_til(make_resident: Callable) -> None:
    acc = make_resident(email="acc@gahk.dk", roles=("regnskab",))
    c = Client()
    c.force_login(acc)

    response = c.post(reverse("regnskab:send_alumneregninger"), {"fra": "2026-08-31", "til": "2026-08-01"})

    assert response.status_code == 302
    assert response.url == reverse("regnskab:overview")


@pytest.mark.django_db
def test_status_rejects_invalid_period(make_resident: Callable) -> None:
    acc = make_resident(email="acc@gahk.dk", roles=("regnskab",))
    c = Client()
    c.force_login(acc)

    response = c.get(reverse("regnskab:alumneregninger_status"), {"fra": "2026-08-31", "til": "2026-08-01"})

    assert response.status_code == 302
    assert response.url == reverse("regnskab:overview")


@pytest.mark.django_db
def test_preview_requires_regnskab_role(make_resident: Callable) -> None:
    plain = make_resident(email="plain@gahk.dk")
    c = Client()
    c.force_login(plain)

    response = c.get(reverse("regnskab:preview_alumneregninger"), {"fra": "2026-08-01", "til": "2026-08-31"})

    assert response.status_code == 403


@pytest.mark.django_db
def test_preview_renders_rows_and_pdf_link(monkeypatch: pytest.MonkeyPatch, make_resident: Callable) -> None:
    alumne = make_resident(
        email="alumne@gahk.dk", economic_account_number=1101, first_name="Alu", last_name="Mne"
    )
    Residency.objects.create(
        resident=alumne.house,
        year=2026,
        month=8,
        room=Room.objects.create(legacy_index=1, number=1, floor="stuen", side="mod gaden"),
    )
    acc = make_resident(email="acc@gahk.dk", roles=("regnskab",))  # created after, see note above
    monkeypatch.setattr(economic, "get_account", lambda n: economic.EconomicAccount(n, "x", 100.0))
    _mock_entries(
        monkeypatch,
        posted=[
            economic.LedgerEntry(
                entry_number=1,
                is_draft=False,
                date="2026-08-01",
                text="Husleje",
                amount=100.0,
                entry_type="financeVoucher",
                voucher_number=1,
                due_date=None,
            )
        ],
    )
    c = Client()
    c.force_login(acc)

    html = c.get(
        reverse("regnskab:preview_alumneregninger"), {"fra": "2026-08-01", "til": "2026-08-31"}
    ).content.decode()

    assert "Alu Mne" in html
    assert "Vil blive sendt" in html
    assert "Bekræft og send" in html
    pdf_url = (
        f"{reverse('regnskab:alumneregning_statement_pdf', args=[alumne.pk])}?fra=2026-08-01&til=2026-08-31"
    )
    assert pdf_url in html  # ISO dates, not Danish-locale-formatted — the link must actually resolve
    assert c.get(pdf_url)["Content-Type"] == "application/pdf"


@pytest.mark.django_db
def test_preview_rejects_invalid_period(make_resident: Callable) -> None:
    acc = make_resident(email="acc@gahk.dk", roles=("regnskab",))
    c = Client()
    c.force_login(acc)

    response = c.get(reverse("regnskab:preview_alumneregninger"), {"fra": "2026-08-31", "til": "2026-08-01"})

    assert response.status_code == 302
    assert response.url == reverse("regnskab:overview")


@pytest.mark.django_db
def test_statement_pdf_view_returns_pdf(monkeypatch: pytest.MonkeyPatch, make_resident: Callable) -> None:
    alumne = make_resident(email="alumne@gahk.dk", economic_account_number=1101)
    acc = make_resident(email="acc@gahk.dk", roles=("regnskab",))
    monkeypatch.setattr(economic, "get_account", lambda n: economic.EconomicAccount(n, "x", 100.0))
    _mock_entries(
        monkeypatch,
        posted=[
            economic.LedgerEntry(
                entry_number=1,
                is_draft=False,
                date="2026-08-01",
                text="Husleje",
                amount=100.0,
                entry_type="financeVoucher",
                voucher_number=1,
                due_date=None,
            )
        ],
    )
    c = Client()
    c.force_login(acc)

    response = c.get(
        reverse("regnskab:alumneregning_statement_pdf", args=[alumne.pk]),
        {"fra": "2026-08-01", "til": "2026-08-31"},
    )

    assert response.status_code == 200
    assert response["Content-Type"] == "application/pdf"
    assert response.content.startswith(b"%PDF-")


@pytest.mark.django_db
def test_statement_pdf_view_works_with_no_entries_in_range(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    """No postings in the chosen range is not a 404 — the account still has a balance to show."""
    alumne = make_resident(email="alumne@gahk.dk", economic_account_number=1101)
    acc = make_resident(email="acc@gahk.dk", roles=("regnskab",))
    monkeypatch.setattr(economic, "get_account", lambda n: economic.EconomicAccount(n, "x", 600.0))
    _mock_entries(monkeypatch)
    c = Client()
    c.force_login(acc)

    response = c.get(
        reverse("regnskab:alumneregning_statement_pdf", args=[alumne.pk]),
        {"fra": "2026-08-01", "til": "2026-08-31"},
    )

    assert response.status_code == 200
    assert response.content.startswith(b"%PDF-")


@pytest.mark.django_db
def test_statement_pdf_view_404s_without_account_number(make_resident: Callable) -> None:
    alumne = make_resident(email="alumne@gahk.dk")  # no economic_account_number set
    acc = make_resident(email="acc@gahk.dk", roles=("regnskab",))
    c = Client()
    c.force_login(acc)

    response = c.get(
        reverse("regnskab:alumneregning_statement_pdf", args=[alumne.pk]),
        {"fra": "2026-08-01", "til": "2026-08-31"},
    )

    assert response.status_code == 404


@pytest.mark.django_db
def test_regnskab_workgroup_grants_role(make_resident: Callable) -> None:
    """Being placed in the 'Regnskab' embedsgruppe gives the regnskab role for that month."""
    r = make_resident(email="d@gahk.dk")
    wg, _ = Workgroup.objects.get_or_create(name="Regnskabsgruppen")  # created by migration core.0003
    room = Room.objects.create(legacy_index=141, number=141, floor="stuen", side="mod gaden")

    Residency.objects.create(resident=r.house, room=room, workgroup=wg, year=2026, month=8)

    assert r.has_role("regnskab", (2026, 8)) and not r.has_role("regnskab", (2026, 7))


def _alumne_in_august(email: str, number: int | None, room: int) -> Account:
    person = Person.objects.create(first_name=email.partition("@")[0])
    Resident.objects.create(person=person)
    alumne = Account.objects.create(
        email=email, first_name=email.partition("@")[0], economic_account_number=number, person=person
    )
    Residency.objects.create(
        resident=alumne.house,
        year=2026,
        month=8,
        room=Room.objects.create(legacy_index=room, number=room, floor="stuen", side="mod gaden"),
    )
    return alumne


@pytest.mark.django_db
def test_the_overview_lists_who_is_missing_a_kontonr(make_resident: Callable) -> None:
    _alumne_in_august("harnumber@gahk.dk", 1101, 1)
    missing = _alumne_in_august("nonumber@gahk.dk", None, 2)
    acc = make_resident(email="acc@gahk.dk", roles=("regnskab",))
    c = Client()
    c.force_login(acc)

    html = c.get(reverse("regnskab:overview"), {"period": "2026-8"}).content.decode()
    section = html.split("Alumneregninger")[1]

    assert "Mangler e-conomic kontonr. (1)" in section
    assert "nonumber@gahk.dk" in section
    assert "harnumber@gahk.dk" not in section
    assert reverse("regnskab:edit_economic_account_number", args=[missing.pk]) in section


@pytest.mark.django_db
def test_nothing_is_missing_when_everyone_has_a_kontonr(make_resident: Callable) -> None:
    _alumne_in_august("harnumber@gahk.dk", 1101, 1)
    acc = make_resident(email="acc@gahk.dk", roles=("regnskab",))
    c = Client()
    c.force_login(acc)

    html = c.get(reverse("regnskab:overview"), {"period": "2026-8"}).content.decode()
    assert "Mangler e-conomic kontonr." not in html


@pytest.mark.django_db
@pytest.mark.parametrize("method", ["preview", "send"])
def test_alumneregninger_go_ahead_with_a_warning_when_someone_lacks_a_kontonr(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable, method: str
) -> None:
    _alumne_in_august("harnumber@gahk.dk", 1101, 1)
    _alumne_in_august("nonumber@gahk.dk", None, 2)
    acc = make_resident(email="acc@gahk.dk", roles=("regnskab",))
    queued: list[tuple[str, str]] = []
    monkeypatch.setattr(tasks.send_alumneregninger_task, "delay", lambda *a: queued.append(a))
    monkeypatch.setattr(alumneregning, "preview_alumneregninger", lambda *a: [])
    c = Client()
    c.force_login(acc)

    period = {"fra": "2026-08-01", "til": "2026-08-31"}
    if method == "preview":
        html = c.get(reverse("regnskab:preview_alumneregninger"), period).content.decode()
    else:
        response = c.post(reverse("regnskab:send_alumneregninger"), period)
        assert queued == [("2026-08-01", "2026-08-31")]
        html = c.get(response.url).content.decode()

    assert "1 i perioden har intet e-conomic kontonr. og får ingen alumneregning: nonumber" in html


@pytest.mark.django_db
def test_the_status_page_follows_each_mail_through_the_queue(make_resident: Callable) -> None:
    from datetime import date, timedelta

    from django.utils import timezone

    from core.models import OutgoingMail
    from regnskab.models import AlumneregningSend

    period = {"date_from": date(2026, 8, 1), "date_to": date(2026, 8, 31)}
    for i, (status, error) in enumerate(
        [
            (OutgoingMail.Status.QUEUED, ""),
            (OutgoingMail.Status.FAILED, "550 no such user"),
            (OutgoingMail.Status.UNKNOWN, "Afbrudt"),
        ],
        start=1,
    ):
        alumne = _alumne_in_august(f"alumne{i}@gahk.dk", 1100 + i, i)
        mail = OutgoingMail.objects.create(
            subject="Alumneregning",
            recipients=alumne.email,
            status=status,
            error=error,
            expires_at=timezone.now() + timedelta(days=3),
        )
        AlumneregningSend.objects.create(
            resident=alumne, outcome="sent", detail="saldo 0,00 kr.", mail=mail, **period
        )
    acc = make_resident(email="acc@gahk.dk", roles=("regnskab",))
    c = Client()
    c.force_login(acc)

    html = c.get(reverse("regnskab:alumneregninger_status"), {"fra": "2026-08-01", "til": "2026-08-31"})

    text = html.content.decode()
    assert "1 mail venter på at blive sendt" in text
    assert "I mailkøen" in text
    assert "Mailen kunne ikke sendes: 550 no such user" in text
    assert "det er uvist, om mailen kom frem" in text
    unknown = AlumneregningSend.objects.get(resident__email="alumne3@gahk.dk")
    assert reverse("regnskab:alumneregning_not_received", args=[unknown.pk]) in text


@pytest.mark.django_db
def test_a_statement_that_did_not_arrive_is_sent_again(
    make_resident: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mail cut off mid-send is not resent by itself; regnskab's "Kom ikke frem" sends that one again."""
    from datetime import date, timedelta

    from django.core import mail
    from django.utils import timezone

    from core.models import OutgoingMail
    from regnskab import alumneregning, economic
    from regnskab.models import AlumneregningSend

    monkeypatch.setattr(alumneregning, "account_name_matches", lambda resident, name: True)
    monkeypatch.setattr(economic, "get_account", lambda n: economic.EconomicAccount(n, "Alumne", 0.0))
    monkeypatch.setattr(economic, "get_posted_entries_in_range", lambda n, f, t: [])
    monkeypatch.setattr(economic, "get_draft_entries_for_account", lambda n: [])
    alumne = _alumne_in_august("alumne@gahk.dk", 1101, 1)
    cut_off = OutgoingMail.objects.create(
        subject="Alumneregning",
        recipients=alumne.email,
        status=OutgoingMail.Status.UNKNOWN,
        payload={"subject": "old"},
        expires_at=timezone.now() + timedelta(days=3),
    )
    send = AlumneregningSend.objects.create(
        resident=alumne, outcome="sent", date_from=date(2026, 8, 1), date_to=date(2026, 8, 31), mail=cut_off
    )
    acc = make_resident(email="acc@gahk.dk", roles=("regnskab",))
    c = Client()
    c.force_login(acc)

    assert alumneregning.send_alumneregninger(date(2026, 8, 1), date(2026, 8, 31)) == []  # not by itself

    response = c.post(reverse("regnskab:alumneregning_not_received", args=[send.pk]))

    assert response.status_code == 302
    assert [m.to for m in mail.outbox] == [["alumne@gahk.dk"]]
    cut_off.refresh_from_db()
    assert (cut_off.status, cut_off.payload) == (OutgoingMail.Status.FAILED, {})  # replaced, not resendable
    assert "Kom ikke frem" in cut_off.error
    send.refresh_from_db()
    assert send.mail is not None and send.mail.status == OutgoingMail.Status.SENT


@pytest.mark.django_db
def test_the_status_page_links_each_mail_for_administrators_only(make_resident: Callable) -> None:
    """The mail page is the administrators'; regnskab alone would be sent to a 403."""
    from datetime import date, timedelta

    from django.utils import timezone

    from core.models import OutgoingMail
    from regnskab.models import AlumneregningSend
    from residents.models import Role

    alumne = _alumne_in_august("alumne@gahk.dk", 1101, 1)
    mail = OutgoingMail.objects.create(
        subject="Alumneregning", recipients=alumne.email, expires_at=timezone.now() + timedelta(days=3)
    )
    AlumneregningSend.objects.create(
        resident=alumne, outcome="sent", date_from=date(2026, 8, 1), date_to=date(2026, 8, 31), mail=mail
    )
    link = reverse("siteadmin:mail_detail", args=[mail.pk])
    query = {"fra": "2026-08-01", "til": "2026-08-31"}
    c = Client()

    c.force_login(make_resident(email="acc@gahk.dk", roles=("regnskab",)))
    assert link not in c.get(reverse("regnskab:alumneregninger_status"), query).content.decode()

    c.force_login(make_resident(email="adm@gahk.dk", roles=("regnskab", Role.ADMINISTRATOR)))
    assert link in c.get(reverse("regnskab:alumneregninger_status"), query).content.decode()
