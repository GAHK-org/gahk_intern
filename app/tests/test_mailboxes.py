"""Group-mailbox webmail on intern (mailboxes): who may open what, the passwords' life cycle, the
webmail key, the pages, and that a password never leaks."""

import datetime
import itertools
import logging
from collections.abc import Callable, Iterator
from unittest import mock

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from django.test import Client, override_settings

from audit.models import AuditChange, AuditEvent
from core.clock import current_date
from core.models import Room, Workgroup
from mailboxes import access, services, token, webmail_key
from mailboxes.imap import CheckResult
from mailboxes.models import Mailbox, MailboxAssignment, WebmailKey
from notifications.categories import Importance
from notifications.models import Notification
from residents.models import Residency, Resident, active_period

pytestmark = pytest.mark.django_db

CURRENT = "Gammel-Kode-2345abcdEFGH"
PENDING = "Ny-Kode_6789wxyzKLMN.pq"
_rooms = itertools.count(9100)
# The real fetch, before the autouse fixture below replaces it.
_real_fetch = webmail_key._fetch


# --- fixtures ---------------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _webmail_key(settings: object) -> Iterator[X25519PrivateKey]:
    """Webmail's key, as if fetched: no test reaches the network."""
    private = X25519PrivateKey.generate()
    raw = token._raw(private.public_key())
    webmail_key.forget()
    with mock.patch.object(
        webmail_key, "_fetch", return_value=webmail_key.PublicKey(raw, token.fingerprint(raw))
    ):
        yield private
    webmail_key.forget()


@pytest.fixture
def imap() -> Iterator[mock.Mock]:
    """IMAP logins: by default only CURRENT works. Set .side_effect to change that."""
    with mock.patch("mailboxes.imap.check_login") as check:
        check.side_effect = lambda address, password: CheckResult(
            password == CURRENT, "" if password == CURRENT else "NO [AUTHENTICATIONFAILED]"
        )
        yield check


@pytest.fixture
def beboer(make_resident: Callable[..., Resident]) -> Resident:
    return make_resident(email="beboer@gahk.dk", first_name="Anna", last_name="Beboer")


@pytest.fixture
def admin(make_resident: Callable[..., Resident]) -> Resident:
    return make_resident(email="admin@gahk.dk", first_name="Ada", last_name="Admin", roles=("administrator",))


@pytest.fixture
def indstillingen() -> Workgroup:
    return Workgroup.objects.get_or_create(name="Indstillingen")[0]


def _on_list(resident: Resident, workgroup: Workgroup | None, period: tuple[int, int] | None = None) -> None:
    n = next(_rooms)
    room = Room.objects.create(legacy_index=n, number=n, floor="stuen", side="mod gaden")
    year, month = period or active_period()
    Residency.objects.create(resident=resident, room=room, workgroup=workgroup, year=year, month=month)


def _mailbox(
    address: str = "indstillingen@gahk.dk", *workgroups: Workgroup, password: str = CURRENT
) -> Mailbox:
    mailbox = Mailbox.objects.create(address=address, name="Indstillingen – GAHK")
    mailbox.workgroups.set(workgroups)
    if password:
        mailbox.password_encrypted = services.secrets.encrypt(password)
        mailbox.save()
    return mailbox


def _client(resident: Resident) -> Client:
    client = Client()
    client.force_login(resident)
    return client


def _next_month() -> tuple[int, int]:
    year, month = active_period()
    return (year + 1, 1) if month == 12 else (year, month + 1)


# --- access -----------------------------------------------------------------------------------------


def test_this_months_workgroup_opens_the_mailbox(beboer: Resident, indstillingen: Workgroup) -> None:
    mailbox = _mailbox("indstillingen@gahk.dk", indstillingen)
    _on_list(beboer, indstillingen)
    assert list(access.openable(beboer)) == [mailbox]
    assert access.may_open(beboer, mailbox)


def test_next_months_workgroup_does_not_yet(beboer: Resident, indstillingen: Workgroup) -> None:
    mailbox = _mailbox("indstillingen@gahk.dk", indstillingen)
    _on_list(beboer, None)
    _on_list(beboer, indstillingen, _next_month())
    assert not access.may_open(beboer, mailbox)


def test_another_workgroup_does_not(beboer: Resident, indstillingen: Workgroup) -> None:
    mailbox = _mailbox("indstillingen@gahk.dk", indstillingen)
    _on_list(beboer, Workgroup.objects.get_or_create(name="Køkkengruppen")[0])
    assert not access.may_open(beboer, mailbox)


def test_an_assignment_opens_it_until_its_last_day(beboer: Resident, admin: Resident) -> None:
    mailbox = _mailbox("regnskab@gahk.dk")
    today = current_date()
    row = MailboxAssignment.objects.create(
        mailbox=mailbox,
        account=beboer,
        reason="Afslutter regnskabet",
        starts_on=today,
        ends_on=today,
        granted_by=admin,
    )
    assert access.may_open(beboer, mailbox)
    row.ends_on = today - datetime.timedelta(days=1)
    row.starts_on = today - datetime.timedelta(days=5)
    row.save()
    assert not access.may_open(beboer, mailbox)


def test_an_assignment_that_has_not_started_does_not(beboer: Resident) -> None:
    mailbox = _mailbox("regnskab@gahk.dk")
    MailboxAssignment.objects.create(
        mailbox=mailbox, account=beboer, reason="x", starts_on=current_date() + datetime.timedelta(days=1)
    )
    assert not access.may_open(beboer, mailbox)


@override_settings(MAIL_EXCLUDED_ADDRESSES=frozenset({"it@gahk.dk"}))
def test_an_excluded_address_is_never_openable(beboer: Resident, indstillingen: Workgroup) -> None:
    mailbox = _mailbox("it@gahk.dk", indstillingen)
    _on_list(beboer, indstillingen)
    MailboxAssignment.objects.create(mailbox=mailbox, account=beboer, reason="x", starts_on=current_date())
    assert not access.may_open(beboer, mailbox)
    assert mailbox not in access.managed()


def test_anonymous_opens_nothing() -> None:
    from django.contrib.auth.models import AnonymousUser

    _mailbox()
    assert list(access.openable(AnonymousUser())) == []


# --- opening webmail ----------------------------------------------------------------------------------


def _open(resident: Resident, mailbox: Mailbox) -> services.Handoff:
    return services.open_webmail(mailbox, resident)


def _claims(handoff: services.Handoff, private: X25519PrivateKey) -> dict[str, object]:
    return token.open_sealed(handoff.token, private.private_bytes_raw())


def test_opening_seals_the_current_password_without_an_imap_round_trip(
    beboer: Resident, indstillingen: Workgroup, imap: mock.Mock, _webmail_key: X25519PrivateKey
) -> None:
    mailbox = _mailbox("indstillingen@gahk.dk", indstillingen)
    _on_list(beboer, indstillingen)
    handoff = _open(beboer, mailbox)
    claims = _claims(handoff, _webmail_key)
    assert claims["address"] == "indstillingen@gahk.dk"
    assert claims["password"] == CURRENT
    assert claims["name"] == "Indstillingen – GAHK"
    assert claims["imap_host"] == "imap.one.com"
    assert claims["exp"] - claims["iat"] == 60  # type: ignore[operator]
    assert handoff.url == "https://webmail.gahk.dk/?_task=login&_action=plugin.gahk_token"
    imap.assert_not_called()
    assert AuditEvent.objects.filter(action="mailboxes.webmail.opened", actor=beboer).exists()


def test_each_token_is_new(
    beboer: Resident, indstillingen: Workgroup, _webmail_key: X25519PrivateKey
) -> None:
    mailbox = _mailbox("indstillingen@gahk.dk", indstillingen)
    _on_list(beboer, indstillingen)
    assert (
        _claims(_open(beboer, mailbox), _webmail_key)["jti"]
        != _claims(_open(beboer, mailbox), _webmail_key)["jti"]
    )


def test_nobody_else_gets_a_token(beboer: Resident) -> None:
    with pytest.raises(services.MailboxError):
        _open(beboer, _mailbox())


def _with_pending(mailbox: Mailbox, admin: Resident) -> Mailbox:
    mailbox.pending_password_encrypted = services.secrets.encrypt(PENDING)
    mailbox.pending_since = services.current_datetime()
    mailbox.pending_by = admin
    mailbox.save()
    return mailbox


@pytest.mark.parametrize(
    ("works", "expect"),
    [
        ({CURRENT}, CURRENT),
        ({CURRENT, PENDING}, CURRENT),
        ({PENDING}, PENDING),
        (set(), None),
    ],
    ids=["only-current", "both", "only-pending", "neither"],
)
def test_opening_with_a_pending_password(
    works: set[str],
    expect: str | None,
    beboer: Resident,
    admin: Resident,
    indstillingen: Workgroup,
    imap: mock.Mock,
    _webmail_key: X25519PrivateKey,
) -> None:
    imap.side_effect = lambda address, password: CheckResult(
        password in works, "" if password in works else "NO"
    )
    mailbox = _with_pending(_mailbox("indstillingen@gahk.dk", indstillingen), admin)
    _on_list(beboer, indstillingen)
    if expect is None:
        with pytest.raises(services.MailboxError):
            _open(beboer, mailbox)
        mailbox.refresh_from_db()
        assert services.current_password(mailbox) == CURRENT
        assert services.pending_password(mailbox) == PENDING
        assert not AuditEvent.objects.filter(action="mailboxes.webmail.opened").exists()
        return
    assert _claims(_open(beboer, mailbox), _webmail_key)["password"] == expect
    mailbox.refresh_from_db()
    if expect == PENDING:
        # Promoted, as if the administrator had clicked Bekræft.
        assert services.current_password(mailbox) == PENDING
        assert not mailbox.has_pending_password
        assert AuditEvent.objects.filter(action="mailboxes.password.promoted").exists()
    else:
        assert services.pending_password(mailbox) == PENDING


def test_a_mailbox_with_no_password_says_so(beboer: Resident, indstillingen: Workgroup) -> None:
    mailbox = _mailbox("indstillingen@gahk.dk", indstillingen, password="")
    _on_list(beboer, indstillingen)
    with pytest.raises(services.MailboxError, match="ingen adgangskode"):
        _open(beboer, mailbox)


def test_webmail_not_answering_issues_no_token(beboer: Resident, indstillingen: Workgroup) -> None:
    mailbox = _mailbox("indstillingen@gahk.dk", indstillingen)
    _on_list(beboer, indstillingen)
    webmail_key.forget()
    with (
        mock.patch.object(webmail_key, "_fetch", side_effect=webmail_key.KeyUnavailable("down")),
        pytest.raises(services.MailboxError, match="Webmail svarer ikke"),
    ):
        _open(beboer, mailbox)


def test_an_old_secret_key_is_replaced_on_use(beboer: Resident, indstillingen: Workgroup) -> None:
    with override_settings(SECRET_KEY="the-old-key"):
        mailbox = _mailbox("indstillingen@gahk.dk", indstillingen)
    _on_list(beboer, indstillingen)
    with override_settings(SECRET_KEY="the-new-key", SECRET_KEY_FALLBACKS=["the-old-key"]):
        _open(beboer, mailbox)
        mailbox.refresh_from_db()
        assert services.secrets.decrypt(mailbox.password_encrypted).stale is False
    with override_settings(SECRET_KEY="the-new-key", SECRET_KEY_FALLBACKS=[]):
        assert services.current_password(mailbox) == CURRENT


# --- passwords (administrators) -----------------------------------------------------------------------


def test_a_generated_password_meets_the_rules() -> None:
    for _ in range(50):
        password = services.generate_password()
        assert len(password) == 24
        assert any(c.isupper() for c in password)
        assert any(c.islower() for c in password)
        assert any(c.isdigit() for c in password)
        assert any(c in "-_.!" for c in password)
        assert not set(password) & set("0O1lI")


def test_confirm_promotes_a_working_pending_password(admin: Resident, imap: mock.Mock) -> None:
    imap.side_effect = lambda address, password: CheckResult(True)
    mailbox = _with_pending(_mailbox(), admin)
    assert services.confirm_pending(mailbox).ok
    mailbox.refresh_from_db()
    assert services.current_password(mailbox) == PENDING
    assert not mailbox.has_pending_password
    assert mailbox.last_check_ok is True


def test_confirm_changes_nothing_when_it_does_not_work(admin: Resident, imap: mock.Mock) -> None:
    mailbox = _with_pending(_mailbox(), admin)
    result = services.confirm_pending(mailbox)
    assert not result.ok
    mailbox.refresh_from_db()
    assert services.current_password(mailbox) == CURRENT
    assert services.pending_password(mailbox) == PENDING


def test_check_connection_records_the_result(imap: mock.Mock) -> None:
    mailbox = _mailbox()
    assert services.check_connection(mailbox).ok
    imap.assert_called_once_with("indstillingen@gahk.dk", CURRENT)
    mailbox.refresh_from_db()
    assert mailbox.last_check_ok is True
    assert mailbox.last_check_at is not None


@override_settings(MAIL_EXCLUDED_ADDRESSES=frozenset({"it@gahk.dk"}))
def test_an_excluded_address_cannot_be_added(admin: Resident) -> None:
    response = _client(admin).post("/admin/postkasser/ny", {"address": "IT@gahk.dk", "name": "IT"})
    assert response.status_code == 200
    assert "må ikke styres herfra" in response.content.decode()
    assert not Mailbox.objects.exists()
    with pytest.raises(services.MailboxError):
        services.create("it@gahk.dk", "IT")


# --- the webmail key ----------------------------------------------------------------------------------


def _fetched(private: X25519PrivateKey) -> webmail_key.PublicKey:
    raw = token._raw(private.public_key())
    return webmail_key.PublicKey(raw, token.fingerprint(raw))


def test_the_first_key_is_only_recorded(
    admin: Resident, django_capture_on_commit_callbacks: Callable
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        key = webmail_key.current(refresh=True)
    assert WebmailKey.objects.get().fingerprint == key.fingerprint
    assert not Notification.objects.exists()
    assert not AuditEvent.objects.filter(action="mailboxes.webmail_key.changed").exists()


def test_a_changed_key_alarms_the_administrators(
    admin: Resident, beboer: Resident, django_capture_on_commit_callbacks: Callable
) -> None:
    webmail_key.current(refresh=True)
    old = WebmailKey.objects.get().fingerprint
    new = _fetched(X25519PrivateKey.generate())
    with (
        mock.patch.object(webmail_key, "_fetch", return_value=new),
        django_capture_on_commit_callbacks(execute=True),
    ):
        webmail_key.current(refresh=True)
    assert WebmailKey.objects.get().fingerprint == new.fingerprint
    event = AuditEvent.objects.get(action="mailboxes.webmail_key.changed")
    assert event.details == {"old_fingerprint": old, "new_fingerprint": new.fingerprint}
    notification = Notification.objects.get()
    assert notification.recipient_id == admin.pk
    assert notification.importance == Importance.KRITISK


def test_the_same_key_again_is_quiet(admin: Resident, django_capture_on_commit_callbacks: Callable) -> None:
    webmail_key.current(refresh=True)
    with django_capture_on_commit_callbacks(execute=True):
        webmail_key.current(refresh=True)
    assert not Notification.objects.exists()


def test_the_key_is_cached_and_refetched_after_a_failed_token(beboer: Resident) -> None:
    with mock.patch.object(webmail_key, "_fetch", wraps=webmail_key._fetch) as fetch:
        webmail_key.current()
        webmail_key.current()
        assert fetch.call_count == 1
        _client(beboer).get("/mail/?webmail=fejl")
        webmail_key.current()
        assert fetch.call_count == 2


def test_a_published_fingerprint_that_does_not_match_is_refused() -> None:
    raw = token._raw(X25519PrivateKey.generate().public_key())
    response = mock.Mock()
    response.json.return_value = {"alg": token.ALGORITHM, "key": token.b64url(raw), "fingerprint": "0" * 64}
    response.raise_for_status.return_value = None
    with mock.patch("mailboxes.webmail_key.requests.get", return_value=response) as get:
        with pytest.raises(webmail_key.KeyUnavailable):
            _real_fetch()
        assert get.call_args.args[0] == "https://webmail.gahk.dk/.well-known/gahk-webmail-key"
        assert "verify" not in get.call_args.kwargs  # requests checks the certificate by default


# --- the pages ----------------------------------------------------------------------------------------


def test_every_resident_has_the_mail_menu_entry(beboer: Resident) -> None:
    body = _client(beboer).get("/mail/").content.decode()
    assert 'href="/mail/"' in body
    assert "Du har ikke adgang til nogen postkasser" in body


def test_the_mail_page_lists_what_you_may_open(beboer: Resident, indstillingen: Workgroup) -> None:
    _mailbox("indstillingen@gahk.dk", indstillingen)
    _mailbox("regnskab@gahk.dk")
    _on_list(beboer, indstillingen)
    body = _client(beboer).get("/mail/").content.decode()
    assert "indstillingen@gahk.dk" in body
    assert "regnskab@gahk.dk" not in body
    assert "Åbn webmail" in body


def test_the_mail_page_says_why_you_have_access(
    beboer: Resident, indstillingen: Workgroup, admin: Resident
) -> None:
    regnskab = _mailbox("regnskab@gahk.dk")
    pr = _mailbox("pr@gahk.dk")
    _mailbox("indstillingen@gahk.dk", indstillingen)
    _on_list(beboer, indstillingen)
    last_day = current_date() + datetime.timedelta(days=10)
    MailboxAssignment.objects.create(
        mailbox=regnskab, account=beboer, reason="Revision", starts_on=current_date(), ends_on=last_day
    )
    MailboxAssignment.objects.create(mailbox=pr, account=beboer, reason="PR", starts_on=current_date())
    body = _client(beboer).get("/mail/").content.decode()
    assert "Adgang gennem din embedsgruppe Indstillingen på månedens liste" in body
    assert "Tildelt adgang uden slutdato" in body
    months = [
        "januar",
        "februar",
        "marts",
        "april",
        "maj",
        "juni",
        "juli",
        "august",
        "september",
        "oktober",
        "november",
        "december",
    ]
    assert (
        f"Tildelt adgang, udløber efter {last_day.day}. {months[last_day.month - 1]} {last_day.year}" in body
    )
    why = {m.address: w for m, w in access.openable_with_reasons(beboer)}
    assert why["indstillingen@gahk.dk"].workgroups == ["Indstillingen"]
    assert why["indstillingen@gahk.dk"].assigned_until == []
    assert why["regnskab@gahk.dk"].assigned_until == [last_day]
    assert why["pr@gahk.dk"].assigned_until == [None]


def test_the_admin_page_puts_the_password_below_who_may_open(admin: Resident) -> None:
    mailbox = _mailbox("regnskab@gahk.dk")
    body = _client(admin).get(f"/admin/postkasser/{mailbox.pk}").content.decode()
    assert body.index("Hvem kan åbne den") < body.index("<h2>Adgangskode</h2>") < body.index("Indstillinger")


def test_open_posts_the_token_to_webmail(beboer: Resident, indstillingen: Workgroup) -> None:
    mailbox = _mailbox("indstillingen@gahk.dk", indstillingen)
    _on_list(beboer, indstillingen)
    client = _client(beboer)
    assert client.get(f"/mail/{mailbox.pk}/aabn").status_code == 405
    response = client.post(f"/mail/{mailbox.pk}/aabn")
    body = response.content.decode()
    assert response.status_code == 200
    assert response["Cache-Control"] == "no-store"
    assert response["Referrer-Policy"] == "no-referrer"
    assert 'method="post" action="https://webmail.gahk.dk/?_task=login&amp;_action=plugin.gahk_token"' in body
    assert 'name="_gahk_token"' in body
    assert CURRENT not in body


def test_open_refuses_a_mailbox_you_may_not_open(beboer: Resident) -> None:
    mailbox = _mailbox()
    assert _client(beboer).post(f"/mail/{mailbox.pk}/aabn").status_code == 403


def test_webmail_sends_people_back_with_a_reason(beboer: Resident) -> None:
    response = _client(beboer).get("/mail/?webmail=server", follow=True)
    assert "forskellige mailservere" in response.content.decode()


@pytest.mark.parametrize(
    "path",
    [
        "/admin/postkasser",
        "/admin/postkasser/ny",
        "/admin/postkasser/{pk}",
    ],
)
def test_the_admin_pages_are_for_administrators(path: str, beboer: Resident, admin: Resident) -> None:
    url = path.format(pk=_mailbox().pk)
    assert _client(beboer).get(url).status_code == 403
    assert _client(admin).get(url).status_code == 200


@pytest.mark.parametrize(
    "action", ["adgangskode", "adgangskode/bekraeft", "adgangskode/kasser", "tjek", "personer"]
)
def test_the_admin_actions_are_for_administrators(action: str, beboer: Resident, imap: mock.Mock) -> None:
    mailbox = _mailbox()
    assert _client(beboer).post(f"/admin/postkasser/{mailbox.pk}/{action}").status_code == 403


def test_create_and_assign(admin: Resident, beboer: Resident, indstillingen: Workgroup) -> None:
    client = _client(admin)
    response = client.post(
        "/admin/postkasser/ny",
        {"address": "Regnskab@GAHK.dk", "name": "Regnskab – GAHK", "workgroups": [indstillingen.pk]},
    )
    mailbox = Mailbox.objects.get()
    assert response.url == f"/admin/postkasser/{mailbox.pk}"  # type: ignore[attr-defined]
    assert mailbox.address == "regnskab@gahk.dk"
    assert list(mailbox.workgroups.all()) == [indstillingen]
    client.post(f"/admin/postkasser/{mailbox.pk}/personer", {"account": beboer.pk, "reason": "Revisor"})
    row = MailboxAssignment.objects.get()
    assert (row.account, row.granted_by, row.ends_on) == (beboer, admin, None)
    assert access.may_open(beboer, mailbox)
    client.post(f"/admin/postkasser/{mailbox.pk}/personer/{row.pk}/afslut")
    assert not access.may_open(beboer, mailbox)


def test_a_generated_password_is_shown_once(admin: Resident, imap: mock.Mock) -> None:
    mailbox = _mailbox()
    client = _client(admin)
    response = client.post(f"/admin/postkasser/{mailbox.pk}/adgangskode")
    mailbox.refresh_from_db()
    password = services.pending_password(mailbox)
    assert password in response.content.decode()
    assert "no-store" in response["Cache-Control"]
    assert services.current_password(mailbox) == CURRENT  # still in use
    for page in [
        "/admin/postkasser",
        f"/admin/postkasser/{mailbox.pk}",
        f"/django-admin/mailboxes/mailbox/{mailbox.pk}/change/",
    ]:
        assert password not in client.get(page).content.decode()
    # A second click does not silently replace the one being set at the provider.
    client.post(f"/admin/postkasser/{mailbox.pk}/adgangskode")
    mailbox.refresh_from_db()
    assert services.pending_password(mailbox) == password
    client.post(f"/admin/postkasser/{mailbox.pk}/adgangskode", {"replace": "1"})
    mailbox.refresh_from_db()
    assert services.pending_password(mailbox) != password


def test_no_password_reaches_the_logs_or_the_trail(
    admin: Resident,
    beboer: Resident,
    indstillingen: Workgroup,
    imap: mock.Mock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    mailbox = _mailbox("indstillingen@gahk.dk", indstillingen)
    _on_list(beboer, indstillingen)
    client = _client(admin)
    client.post(f"/admin/postkasser/{mailbox.pk}/tjek")
    client.post(f"/admin/postkasser/{mailbox.pk}/adgangskode")
    mailbox.refresh_from_db()
    generated = services.pending_password(mailbox)
    client.post(f"/admin/postkasser/{mailbox.pk}/adgangskode/bekraeft")  # fails: only CURRENT works
    _client(beboer).post(f"/mail/{mailbox.pk}/aabn")
    imap.side_effect = lambda address, password: CheckResult(True)
    client.post(f"/admin/postkasser/{mailbox.pk}/adgangskode/bekraeft")
    for page in [
        "/admin/postkasser",
        f"/admin/postkasser/{mailbox.pk}",
        "/admin/audit",
        "/django-admin/mailboxes/mailbox/",
    ]:
        body = client.get(page).content.decode()
        assert CURRENT not in body and generated not in body, page

    trail = " ".join(
        [str(e.details) for e in AuditEvent.objects.all()]
        + [f"{c.before} {c.after}" for c in AuditChange.objects.all()]
    )
    assert CURRENT not in trail and generated not in trail
    assert AuditChange.objects.filter(field="password_encrypted", redacted=True).exists()
    assert CURRENT not in caplog.text and generated not in caplog.text


def test_the_imap_check_never_repeats_the_password() -> None:
    import imaplib

    from mailboxes import imap

    class Refusing:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def __enter__(self) -> "Refusing":
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def login(self, user: str, password: str) -> None:
            raise imaplib.IMAP4.error(f"bad password {password}".encode())

    with mock.patch("mailboxes.imap.imaplib.IMAP4_SSL", Refusing):
        result = imap.check_login("a@gahk.dk", CURRENT)
    assert not result.ok
    assert CURRENT not in result.error
