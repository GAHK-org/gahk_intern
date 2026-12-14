"""regnskab.alumneregning — the "one button" billing mail for a chosen period (F-010 regnskab role).
economic.get_account/get_posted_entries_in_range/get_draft_entries_for_account are monkeypatched
directly."""

import io
from collections.abc import Callable
from datetime import date

import pytest
from django.conf import settings
from django.core import mail
from django.core.files.base import ContentFile
from fpdf import FPDF
from pypdf import PdfReader

from core.models import Room
from regnskab import alumneregning, economic
from regnskab.models import AlumneregningSend, AlumneregningSettings, EconomicLedgerEntry
from residents.models import Account, Residency

AUGUST = (date(2026, 8, 1), date(2026, 8, 31))


@pytest.fixture(autouse=True)
def _any_account_name_matches(monkeypatch: pytest.MonkeyPatch) -> None:
    """The e-conomic mocks here use placeholder account names; the name check itself is tested in
    test_economic_account_number.py."""
    monkeypatch.setattr(alumneregning, "account_name_matches", lambda resident, name: True)


def _account(balance: float, name: str = "Alumne") -> economic.EconomicAccount:
    return economic.EconomicAccount(account_number=1101, name=name, balance=balance)


def _entry(number: int, date_str: str, amount: float, is_draft: bool = False) -> economic.LedgerEntry:
    return economic.LedgerEntry(
        entry_number=number,
        is_draft=is_draft,
        date=date_str,
        text="Husleje",
        amount=amount,
        entry_type="financeVoucher",
        voucher_number=1,
        due_date=None,
    )


def _one_page_pdf(text: str) -> bytes:
    """A minimal real PDF — pypdf.PdfReader needs an actual parseable document."""
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("helvetica", "", 12)
    pdf.cell(0, 10, text)
    return bytes(pdf.output())


def _give_residency(resident: Account, year: int, month: int, room_index: int) -> None:
    room = Room.objects.create(legacy_index=room_index, number=room_index, floor="stuen", side="mod gaden")
    Residency.objects.create(resident=resident.house, room=room, year=year, month=month)


def _mock_entries(
    monkeypatch: pytest.MonkeyPatch,
    posted: list[economic.LedgerEntry] | None = None,
    drafts: list[economic.LedgerEntry] | None = None,
) -> None:
    monkeypatch.setattr(economic, "get_posted_entries_in_range", lambda n, f, t: posted or [])
    monkeypatch.setattr(economic, "get_draft_entries_for_account", lambda n: drafts or [])


@pytest.mark.django_db
def test_sends_mail_with_generated_pdf_for_the_period(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    resident = make_resident(email="alumne@gahk.dk", economic_account_number=1101)
    _give_residency(resident, 2026, 8, room_index=1)
    monkeypatch.setattr(economic, "get_account", lambda n: _account(250.0))
    _mock_entries(monkeypatch, posted=[_entry(1, "2026-08-01", 250.0)])

    results = alumneregning.send_alumneregninger(*AUGUST)

    assert len(results) == 1
    assert results[0].resident == resident
    assert results[0].outcome == "sent"
    assert "250,00 kr" in results[0].detail
    assert len(mail.outbox) == 1
    sent = mail.outbox[0]
    assert sent.to == ["alumne@gahk.dk"]
    assert sent.subject == "Alumneregning"
    assert sent.from_email == f"GAHK Regnskabsgruppen <{settings.MAIL_SENDER}>"
    assert sent.reply_to == [settings.REGNSKAB_EMAIL]
    assert "250,00 kr" in sent.body
    assert "din gæld til kollegiet" in sent.body
    filename, content, content_type = sent.attachments[0]
    assert filename == "alumneregning-2026-08-01.pdf"
    assert content.startswith(b"%PDF-")
    assert content_type == "application/pdf"
    # The balance quoted in the mail came from a row actually mirrored into the local ledger.
    assert EconomicLedgerEntry.objects.filter(resident=resident, entry_number=1).exists()
    # And a send is recorded — the audit trail / dedup key for a retry.
    send = AlumneregningSend.objects.get(resident=resident, date_from=AUGUST[0], date_to=AUGUST[1])
    assert send.outcome == "sent"


@pytest.mark.django_db
def test_sends_mail_even_with_no_new_entries_when_a_balance_carries_forward(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    """GAHK's real alumni accounts are balance-sheet ("status") accounts — a nonzero balance with
    nothing posted this period is still real debt, so the alumne still gets a reminder mail."""
    resident = make_resident(email="alumne@gahk.dk", economic_account_number=1101)
    _give_residency(resident, 2026, 8, room_index=1)
    monkeypatch.setattr(economic, "get_account", lambda n: _account(600.0))
    _mock_entries(monkeypatch)  # nothing posted or drafted

    results = alumneregning.send_alumneregninger(*AUGUST)

    assert results[0].outcome == "sent"
    assert "videreført" in results[0].detail
    assert "600,00 kr" in results[0].detail
    assert len(mail.outbox) == 1
    assert "600,00 kr" in mail.outbox[0].body
    assert not EconomicLedgerEntry.objects.filter(resident=resident).exists()  # nothing to mirror


@pytest.mark.django_db
def test_draft_entries_are_added_on_top_of_the_posted_balance(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    """e-conomic's own account balance is posted-only — it does not reflect drafts, which regnskab
    wants counted too. Confirmed against the real account 4207: get_account() returned 132.81 while
    the true balance, drafts included, was 214.01 — exactly the drafts' own net amount (81.20)."""
    resident = make_resident(email="alumne@gahk.dk", economic_account_number=1101)
    _give_residency(resident, 2026, 8, room_index=1)
    monkeypatch.setattr(economic, "get_account", lambda n: _account(132.81))
    _mock_entries(
        monkeypatch,
        drafts=[
            _entry(1, "2026-08-01", -250.0, is_draft=True),
            _entry(2, "2026-08-01", 5.0, is_draft=True),
            _entry(3, "2026-08-01", 255.0, is_draft=True),
            _entry(4, "2026-08-01", 1.2, is_draft=True),
            _entry(5, "2026-08-01", 70.0, is_draft=True),
        ],
    )

    results = alumneregning.send_alumneregninger(*AUGUST)

    assert "214,01 kr" in results[0].detail
    assert "214,01 kr" in mail.outbox[0].body


@pytest.mark.django_db
def test_a_draft_outside_the_billed_period_still_counts_toward_the_balance(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    """A draft dated before date_from is still real, uncounted debt until it is posted or withdrawn —
    get_draft_entries_for_account is called unscoped (no dates) for exactly this reason."""
    resident = make_resident(email="alumne@gahk.dk", economic_account_number=1101)
    _give_residency(resident, 2026, 8, room_index=1)
    monkeypatch.setattr(economic, "get_account", lambda n: _account(100.0))
    _mock_entries(monkeypatch, drafts=[_entry(1, "2026-01-01", 50.0, is_draft=True)])  # dated in January

    results = alumneregning.send_alumneregninger(*AUGUST)

    assert "150,00 kr" in results[0].detail


@pytest.mark.django_db
def test_skips_residents_without_a_residency_in_the_billed_period(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    resident = make_resident(email="alumne@gahk.dk", economic_account_number=1101)
    _give_residency(resident, 2025, 1, room_index=1)  # lived there, but not in August 2026
    monkeypatch.setattr(economic, "get_account", lambda n: _account(100.0))
    _mock_entries(monkeypatch, posted=[_entry(1, "2026-08-01", 100.0)])

    results = alumneregning.send_alumneregninger(*AUGUST)

    assert results == []
    assert mail.outbox == []


@pytest.mark.django_db
def test_skips_residents_without_an_account_number(make_resident: Callable) -> None:
    resident = make_resident(email="no-number@gahk.dk")
    _give_residency(resident, 2026, 8, room_index=1)

    results = alumneregning.send_alumneregninger(*AUGUST)

    assert results == []
    assert mail.outbox == []


@pytest.mark.django_db
def test_ledger_sync_is_idempotent_across_sends(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    resident = make_resident(email="alumne@gahk.dk", economic_account_number=1101)
    _give_residency(resident, 2026, 8, room_index=1)
    _give_residency(resident, 2026, 9, room_index=2)
    monkeypatch.setattr(economic, "get_account", lambda n: _account(250.0))
    _mock_entries(monkeypatch, posted=[_entry(1, "2026-08-01", 250.0)])

    alumneregning.send_alumneregninger(*AUGUST)
    # A later send for a DIFFERENT period re-reads the same posted entry (e-conomic returns it again).
    other_period = (date(2026, 9, 1), date(2026, 9, 30))
    alumneregning.send_alumneregninger(*other_period)

    assert EconomicLedgerEntry.objects.filter(resident=resident).count() == 1  # not duplicated
    assert "250,00 kr" in mail.outbox[1].body  # balance still correct, not doubled to 500


@pytest.mark.django_db
def test_a_resident_already_billed_for_the_exact_period_is_skipped_on_retry(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    """Retrying a send (the task re-run, the button pressed twice) must not bill the same period
    twice — AlumneregningSend(outcome="sent") is the dedup key."""
    resident = make_resident(email="alumne@gahk.dk", economic_account_number=1101)
    _give_residency(resident, 2026, 8, room_index=1)
    monkeypatch.setattr(economic, "get_account", lambda n: _account(250.0))
    _mock_entries(monkeypatch, posted=[_entry(1, "2026-08-01", 250.0)])

    alumneregning.send_alumneregninger(*AUGUST)
    results = alumneregning.send_alumneregninger(*AUGUST)  # identical period, retried

    assert results == []  # nothing new to report — everyone billable was already sent
    assert len(mail.outbox) == 1  # not re-mailed
    assert (
        AlumneregningSend.objects.filter(resident=resident, date_from=AUGUST[0], date_to=AUGUST[1]).count()
        == 1
    )


@pytest.mark.django_db
def test_a_failed_send_is_retried_not_skipped(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    resident = make_resident(email="alumne@gahk.dk", economic_account_number=1101)
    _give_residency(resident, 2026, 8, room_index=1)
    attempts = {"n": 0}

    def get_account(account_number: int) -> economic.EconomicAccount:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise economic.EconomicApiError("transient e-conomic error")
        return _account(100.0)

    monkeypatch.setattr(economic, "get_account", get_account)
    _mock_entries(monkeypatch, posted=[_entry(1, "2026-08-01", 100.0)])

    first = alumneregning.send_alumneregninger(*AUGUST)
    second = alumneregning.send_alumneregninger(*AUGUST)

    assert first[0].outcome == "failed"
    assert second[0].outcome == "sent"  # not skipped — only a successful send blocks a retry
    assert len(mail.outbox) == 1


@pytest.mark.django_db
def test_a_mail_send_error_is_reported_and_does_not_abort_the_batch(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    """An SMTPException (or any other error from the actual send) must not take the whole batch down
    with it — regnskab.alumneregning's own docstring already claims best-effort for e-conomic errors,
    and a mail error is no different."""
    failing = make_resident(email="fails@gahk.dk", economic_account_number=1, first_name="Fail")
    _give_residency(failing, 2026, 8, room_index=1)
    ok = make_resident(email="ok@gahk.dk", economic_account_number=2, first_name="Ok")
    _give_residency(ok, 2026, 8, room_index=2)
    monkeypatch.setattr(economic, "get_account", lambda n: _account(0.0))
    _mock_entries(monkeypatch, posted=[_entry(1, "2026-08-01", 0.0)])

    from django.core.mail import EmailMessage

    real_send = EmailMessage.send

    def flaky_send(self: EmailMessage, *args: object, **kwargs: object) -> int:
        if self.to == ["fails@gahk.dk"]:
            raise ConnectionRefusedError("smtp connection refused")
        return real_send(self, *args, **kwargs)

    monkeypatch.setattr(EmailMessage, "send", flaky_send)

    results = alumneregning.send_alumneregninger(*AUGUST)

    by_email = {r.resident.email: r for r in results}
    assert by_email["fails@gahk.dk"].outcome == "failed"
    assert "Kunne ikke sende mail" in by_email["fails@gahk.dk"].detail
    assert by_email["ok@gahk.dk"].outcome == "sent"
    assert len(mail.outbox) == 1  # only the one that actually sent


@pytest.mark.django_db
def test_credit_balance_gets_the_other_wording(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    resident = make_resident(email="alumne@gahk.dk", economic_account_number=1101)
    _give_residency(resident, 2026, 8, room_index=1)
    monkeypatch.setattr(economic, "get_account", lambda n: _account(-100.0))
    _mock_entries(monkeypatch, posted=[_entry(1, "2026-08-01", -100.0)])

    alumneregning.send_alumneregninger(*AUGUST)

    assert "kollegiet skylder dig penge" in mail.outbox[0].body


@pytest.mark.django_db
def test_uses_the_regnskab_edited_message_template(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    resident = make_resident(email="alumne@gahk.dk", economic_account_number=1101, first_name="Tove")
    _give_residency(resident, 2026, 8, room_index=1)
    AlumneregningSettings.objects.create(
        pk=1, message_template="Kære $FORNAVN. $SALDO_LINE Konto: $KONTO_NR."
    )
    monkeypatch.setattr(economic, "get_account", lambda n: _account(100.0))
    _mock_entries(monkeypatch, posted=[_entry(1, "2026-08-01", 100.0)])

    alumneregning.send_alumneregninger(*AUGUST)

    assert (
        mail.outbox[0].body
        == "Kære Tove. Din saldo er nu 100,00 kr. — det er din gæld til kollegiet. Konto: 1642410853."
    )


@pytest.mark.django_db
def test_unknown_placeholder_in_edited_template_renders_literally(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    """A regnskab typo ($SALDOO) must not break the send for everyone — safe_substitute leaves it as-is
    (AlumneregningSettingsForm.clean_message_template rejects this at edit time, but a row written
    directly, e.g. a fixture or a pre-validation row, must still not crash a send)."""
    resident = make_resident(email="alumne@gahk.dk", economic_account_number=1101)
    _give_residency(resident, 2026, 8, room_index=1)
    AlumneregningSettings.objects.create(pk=1, message_template="Saldo: $SALDOO")
    monkeypatch.setattr(economic, "get_account", lambda n: _account(0.0))
    _mock_entries(monkeypatch, posted=[_entry(1, "2026-08-01", 0.0)])

    results = alumneregning.send_alumneregninger(*AUGUST)

    assert results[0].outcome == "sent"
    assert mail.outbox[0].body == "Saldo: $SALDOO"


@pytest.mark.django_db
def test_followup_pdf_is_merged_in_as_the_first_page(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    resident = make_resident(email="alumne@gahk.dk", economic_account_number=1101)
    _give_residency(resident, 2026, 8, room_index=1)
    mail_settings = AlumneregningSettings.objects.create(pk=1)
    mail_settings.followup_pdf.save("folgebrev.pdf", ContentFile(_one_page_pdf("Kaere alumner")), save=True)
    monkeypatch.setattr(economic, "get_account", lambda n: _account(0.0))
    _mock_entries(monkeypatch, posted=[_entry(1, "2026-08-01", 0.0)])

    alumneregning.send_alumneregninger(*AUGUST)

    # One PDF, not a separate attachment — the følgebrev's page(s) come first.
    assert len(mail.outbox[0].attachments) == 1
    name, content, _mimetype = mail.outbox[0].attachments[0]
    assert name == "alumneregning-2026-08-01.pdf"
    merged = PdfReader(io.BytesIO(content))
    assert len(merged.pages) == 2
    assert "Kaere alumner" in merged.pages[0].extract_text()
    assert "Alumneregning" in merged.pages[1].extract_text()


@pytest.mark.django_db
def test_no_followup_pdf_means_statement_only(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    resident = make_resident(email="alumne@gahk.dk", economic_account_number=1101)
    _give_residency(resident, 2026, 8, room_index=1)
    monkeypatch.setattr(economic, "get_account", lambda n: _account(0.0))
    _mock_entries(monkeypatch, posted=[_entry(1, "2026-08-01", 0.0)])

    alumneregning.send_alumneregninger(*AUGUST)

    assert len(mail.outbox[0].attachments) == 1
    _name, content, _mimetype = mail.outbox[0].attachments[0]
    assert len(PdfReader(io.BytesIO(content)).pages) == 1


@pytest.mark.django_db
def test_one_failure_does_not_stop_the_rest(monkeypatch: pytest.MonkeyPatch, make_resident: Callable) -> None:
    failing = make_resident(email="fails@gahk.dk", economic_account_number=1, first_name="Fail")
    _give_residency(failing, 2026, 8, room_index=1)
    ok = make_resident(email="ok@gahk.dk", economic_account_number=2, first_name="Ok")
    _give_residency(ok, 2026, 8, room_index=2)

    def get_account(account_number: int) -> economic.EconomicAccount:
        if account_number == 1:
            raise economic.EconomicApiError("e-conomic 500")
        return _account(0.0)

    monkeypatch.setattr(economic, "get_account", get_account)
    _mock_entries(monkeypatch, posted=[_entry(1, "2026-08-01", 0.0)])

    results = alumneregning.send_alumneregninger(*AUGUST)

    by_resident = {r.resident.pk: r for r in results}
    assert by_resident[failing.pk].outcome == "failed"
    assert by_resident[ok.pk].outcome == "sent"
    assert len(mail.outbox) == 1  # only the one that succeeded


@pytest.mark.django_db
def test_a_long_e_conomic_error_message_does_not_crash_the_batch(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    """AlumneregningSend.detail must hold e-conomic's raw error body verbatim, however long — a
    CharField(255) here (fixed to TextField) would raise an uncaught DataError on Postgres for any
    error long enough, aborting every resident after the one that triggered it. Only visible under
    Postgres (task test:pg) since SQLite does not enforce varchar length."""
    failing = make_resident(email="fails@gahk.dk", economic_account_number=1, first_name="Fail")
    _give_residency(failing, 2026, 8, room_index=1)
    ok = make_resident(email="ok@gahk.dk", economic_account_number=2, first_name="Ok")
    _give_residency(ok, 2026, 8, room_index=2)
    long_message = "e-conomic 500 on https://restapi.e-conomic.com/accounts/1: " + "x" * 300

    def get_account(account_number: int) -> economic.EconomicAccount:
        if account_number == 1:
            raise economic.EconomicApiError(long_message, status_code=500)
        return _account(0.0)

    monkeypatch.setattr(economic, "get_account", get_account)
    _mock_entries(monkeypatch, posted=[_entry(1, "2026-08-01", 0.0)])

    results = alumneregning.send_alumneregninger(*AUGUST)

    by_email = {r.resident.email: r for r in results}
    assert by_email["fails@gahk.dk"].outcome == "failed"
    assert by_email["fails@gahk.dk"].detail == long_message
    assert by_email["ok@gahk.dk"].outcome == "sent"  # not aborted by the long message
    assert len(mail.outbox) == 1
    send = AlumneregningSend.objects.get(resident=failing, date_from=AUGUST[0], date_to=AUGUST[1])
    assert send.detail == long_message


@pytest.mark.django_db
def test_a_404_from_e_conomic_gets_a_friendly_danish_message(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    resident = make_resident(email="alumne@gahk.dk", economic_account_number=1101)
    _give_residency(resident, 2026, 8, room_index=1)

    def get_account(account_number: int) -> economic.EconomicAccount:
        raise economic.EconomicApiError("e-conomic 404 on .../accounts/1101: not found", status_code=404)

    monkeypatch.setattr(economic, "get_account", get_account)

    results = alumneregning.send_alumneregninger(*AUGUST)

    assert results[0].outcome == "failed"
    assert results[0].detail == "Kontonr. 1101 findes ikke i e-conomic."


@pytest.mark.django_db
def test_auth_error_aborts_the_whole_batch(monkeypatch: pytest.MonkeyPatch, make_resident: Callable) -> None:
    """An invalid/revoked e-conomic connection affects every alumne equally — stop immediately
    rather than report the same "reconnect e-conomic" failure once per remaining alumne."""
    alice = make_resident(email="alice@gahk.dk", economic_account_number=1, first_name="Alice")
    _give_residency(alice, 2026, 8, room_index=1)  # processed first (alphabetical)
    bob = make_resident(email="bob@gahk.dk", economic_account_number=2, first_name="Bob")
    _give_residency(bob, 2026, 8, room_index=2)

    def get_account(account_number: int) -> economic.EconomicAccount:
        raise economic.EconomicAuthError("token revoked")

    monkeypatch.setattr(economic, "get_account", get_account)

    with pytest.raises(economic.EconomicAuthError):
        alumneregning.send_alumneregninger(*AUGUST)

    assert mail.outbox == []  # Bob was never even attempted


@pytest.mark.django_db
def test_rate_limit_error_is_reported_and_batch_continues(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    alice = make_resident(email="alice@gahk.dk", economic_account_number=1, first_name="Alice")
    _give_residency(alice, 2026, 8, room_index=1)  # processed first
    bob = make_resident(email="bob@gahk.dk", economic_account_number=2, first_name="Bob")
    _give_residency(bob, 2026, 8, room_index=2)

    def get_account(account_number: int) -> economic.EconomicAccount:
        if account_number == 1:
            raise economic.EconomicRateLimitError("still 429 after retries")
        return _account(0.0)

    monkeypatch.setattr(economic, "get_account", get_account)
    _mock_entries(monkeypatch, posted=[_entry(1, "2026-08-01", 0.0)])

    results = alumneregning.send_alumneregninger(*AUGUST)

    by_email = {r.resident.email: r for r in results}
    assert by_email["alice@gahk.dk"].outcome == "failed"
    assert "rate-limit" in by_email["alice@gahk.dk"].detail
    assert by_email["bob@gahk.dk"].outcome == "sent"
    assert len(mail.outbox) == 1


@pytest.mark.django_db
def test_preview_does_not_send_or_mirror_entries(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    """A preview is a read — it must not write to the local ledger, unlike an actual send."""
    resident = make_resident(email="alumne@gahk.dk", economic_account_number=1101)
    _give_residency(resident, 2026, 8, room_index=1)
    monkeypatch.setattr(economic, "get_account", lambda n: _account(250.0))
    _mock_entries(monkeypatch, posted=[_entry(1, "2026-08-01", 250.0)])

    rows = alumneregning.preview_alumneregninger(*AUGUST)

    assert len(rows) == 1
    assert rows[0].resident == resident
    assert rows[0].status == "ready"
    assert "250,00 kr" in rows[0].detail
    assert mail.outbox == []  # nothing was sent
    assert not EconomicLedgerEntry.objects.filter(resident=resident).exists()  # nor mirrored


@pytest.mark.django_db
def test_preview_reports_balance_even_with_no_entries(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    resident = make_resident(email="alumne@gahk.dk", economic_account_number=1101)
    _give_residency(resident, 2026, 8, room_index=1)
    monkeypatch.setattr(economic, "get_account", lambda n: _account(600.0))
    _mock_entries(monkeypatch)

    rows = alumneregning.preview_alumneregninger(*AUGUST)

    assert rows[0].status == "ready"
    assert "videreført" in rows[0].detail


@pytest.mark.django_db
def test_preview_auth_error_aborts(monkeypatch: pytest.MonkeyPatch, make_resident: Callable) -> None:
    resident = make_resident(email="alumne@gahk.dk", economic_account_number=1101)
    _give_residency(resident, 2026, 8, room_index=1)

    def get_account(account_number: int) -> economic.EconomicAccount:
        raise economic.EconomicAuthError("token revoked")

    monkeypatch.setattr(economic, "get_account", get_account)

    with pytest.raises(economic.EconomicAuthError):
        alumneregning.preview_alumneregninger(*AUGUST)


@pytest.mark.django_db
def test_render_preview_pdf_returns_bytes(monkeypatch: pytest.MonkeyPatch, make_resident: Callable) -> None:
    resident = make_resident(email="alumne@gahk.dk", economic_account_number=1101)
    monkeypatch.setattr(economic, "get_account", lambda n: _account(250.0))
    _mock_entries(monkeypatch, posted=[_entry(1, "2026-08-01", 250.0)])

    pdf = alumneregning.render_preview_pdf(resident, *AUGUST)

    assert pdf is not None
    assert pdf.startswith(b"%PDF-")
    assert not EconomicLedgerEntry.objects.filter(resident=resident).exists()  # a PDF view is a read too


@pytest.mark.django_db
def test_render_preview_pdf_works_with_no_entries(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    resident = make_resident(email="alumne@gahk.dk", economic_account_number=1101)
    monkeypatch.setattr(economic, "get_account", lambda n: _account(600.0))
    _mock_entries(monkeypatch)

    pdf = alumneregning.render_preview_pdf(resident, *AUGUST)

    assert pdf is not None
    assert pdf.startswith(b"%PDF-")


@pytest.mark.django_db
def test_render_preview_pdf_none_without_account_number(make_resident: Callable) -> None:
    resident = make_resident(email="alumne@gahk.dk")

    assert alumneregning.render_preview_pdf(resident, *AUGUST) is None


def _two_alumner(monkeypatch: pytest.MonkeyPatch, make_resident: Callable) -> None:
    for i, name in enumerate(["Anna", "Bo"], start=1):
        _give_residency(
            make_resident(email=f"{name.lower()}@gahk.dk", economic_account_number=i, first_name=name),
            2026,
            8,
            room_index=i,
        )
    monkeypatch.setattr(economic, "get_account", lambda n: _account(0.0))
    _mock_entries(monkeypatch)


def test_the_statement_renders_characters_outside_latin_1() -> None:
    from decimal import Decimal

    from regnskab import statement_pdf

    entry = economic.LedgerEntry(**{**_entry(1, "2026-08-01", 10.0).__dict__, "text": "Husleje aug – sep €"})
    pdf = statement_pdf.render(
        Account(first_name="Łukasz", last_name="Kæmpe"), 4201, [entry], Decimal(10), *AUGUST
    )

    text = PdfReader(io.BytesIO(pdf)).pages[0].extract_text()
    assert "?ukasz Kæmpe" in text
    assert "Husleje aug ? sep ?" in text


@pytest.mark.django_db
def test_an_unexpected_error_for_one_alumne_does_not_stop_the_send(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    from regnskab import statement_pdf

    for i, name in enumerate(["Broken", "Ok"], start=1):
        _give_residency(
            make_resident(email=f"{name.lower()}@gahk.dk", economic_account_number=i, first_name=name),
            2026,
            8,
            room_index=i,
        )
    monkeypatch.setattr(economic, "get_account", lambda n: _account(0.0))
    _mock_entries(monkeypatch)
    real_render = statement_pdf.render

    def render(resident: Account, *args: object) -> bytes:
        if resident.first_name == "Broken":
            raise RuntimeError("unforeseen")
        return real_render(resident, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(statement_pdf, "render", render)

    results = {r.resident.first_name: r for r in alumneregning.send_alumneregninger(*AUGUST)}

    assert results["Broken"].outcome == "failed"
    assert results["Ok"].outcome == "sent"


@pytest.mark.django_db
def test_each_statement_is_queued_with_its_row_and_sent_once(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable, mail_stays_queued: None
) -> None:
    """Through the outbox (core.mail): the row and the mail are written together, so a second run —
    the button pressed while the mails are still queued — finds everyone sent theirs and queues nothing."""
    from core.models import OutgoingMail

    _two_alumner(monkeypatch, make_resident)

    alumneregning.send_alumneregninger(*AUGUST)
    again = alumneregning.send_alumneregninger(*AUGUST)

    assert again == []
    assert OutgoingMail.objects.count() == 2
    assert mail.outbox == []  # not sent by the run: deliver_mail does that
    sends = AlumneregningSend.objects.select_related("mail")
    assert {(s.resident.email, s.mail.recipients) for s in sends} == {  # type: ignore[union-attr]
        ("anna@gahk.dk", "anna@gahk.dk"),
        ("bo@gahk.dk", "bo@gahk.dk"),
    }
    [attachment] = OutgoingMail.objects.get(recipients="bo@gahk.dk").payload["attachments"]
    assert attachment["mimetype"] == "application/pdf"


@pytest.mark.django_db
@pytest.mark.parametrize("status", ["failed", "expired"])
def test_an_alumne_whose_mail_did_not_arrive_is_sent_it_again_by_the_next_run(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable, mail_stays_queued: None, status: str
) -> None:
    from core.models import OutgoingMail

    _two_alumner(monkeypatch, make_resident)
    alumneregning.send_alumneregninger(*AUGUST)
    failed = OutgoingMail.objects.get(recipients="anna@gahk.dk")
    OutgoingMail.objects.filter(pk=failed.pk).update(status=status)

    [result] = alumneregning.send_alumneregninger(*AUGUST)

    assert result.resident.email == "anna@gahk.dk"
    anna = AlumneregningSend.objects.get(resident__email="anna@gahk.dk")
    assert anna.mail is not None and anna.mail.status == OutgoingMail.Status.QUEUED
    failed.refresh_from_db()
    assert failed.payload == {}  # replaced: it cannot also be sent again by hand


@pytest.mark.django_db
def test_an_alumne_whose_mail_was_cut_off_is_not_sent_it_again_by_itself(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable, mail_stays_queued: None
) -> None:
    """It may well have arrived (core.mail.LOST_ERROR); regnskab decides (mark_not_received)."""
    from core.models import OutgoingMail

    _two_alumner(monkeypatch, make_resident)
    alumneregning.send_alumneregninger(*AUGUST)
    OutgoingMail.objects.filter(recipients="anna@gahk.dk").update(status=OutgoingMail.Status.UNKNOWN)

    assert alumneregning.send_alumneregninger(*AUGUST) == []

    anna = AlumneregningSend.objects.get(resident__email="anna@gahk.dk")
    assert alumneregning.mark_not_received(anna, by="Regnskabsgruppen")
    [result] = alumneregning.send_alumneregninger(*AUGUST)
    assert result.resident.email == "anna@gahk.dk"


@pytest.mark.django_db
def test_the_job_fails_when_someones_statement_could_not_be_made(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    """#397: it used to finish as done with failures only in the log."""
    from regnskab import tasks

    _two_alumner(monkeypatch, make_resident)
    monkeypatch.setattr(
        alumneregning, "account_name_matches", lambda resident, name: resident.first_name != "Anna"
    )

    with pytest.raises(tasks.AlumneregningerFailed, match="1 af 2"):
        tasks.send_alumneregninger_task("2026-08-01", "2026-08-31")
    assert len(mail.outbox) == 1  # Bo was still sent his


@pytest.mark.django_db
def test_the_job_tries_again_after_economics_rate_limit(
    monkeypatch: pytest.MonkeyPatch, make_resident: Callable
) -> None:
    from regnskab import tasks

    _two_alumner(monkeypatch, make_resident)
    calls: list[int] = []

    def get_account(number: int) -> economic.EconomicAccount:
        calls.append(number)
        if len(calls) == 1:
            raise economic.EconomicRateLimitError("429")
        return _account(0.0)

    monkeypatch.setattr(economic, "get_account", get_account)
    retried: list[int] = []
    monkeypatch.setattr(
        tasks.send_alumneregninger_task,
        "retry",
        lambda **kw: retried.append(kw["countdown"]) or RuntimeError(),
    )

    with pytest.raises(RuntimeError):
        tasks.send_alumneregninger_task("2026-08-01", "2026-08-31")
    assert retried == [tasks.ECONOMIC_RETRY_COUNTDOWN]

    assert tasks.send_alumneregninger_task("2026-08-01", "2026-08-31") == 1  # the retry: only the one left
    assert {s.outcome for s in AlumneregningSend.objects.all()} == {"sent"}
    assert len(mail.outbox) == 2
