"""Asking for an item of a locked album to be deleted, and deciding it (photo_album.deletion_requests)."""

from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from notifications import categories
from notifications.models import Notification
from photo_album import access, deletion_requests
from photo_album.models import Album, Media, MediaDeletionRequest, MediaStatus
from photo_album.services import delete, purge_expired, restore
from residents.models import Resident, Role

Capture = Callable[..., AbstractContextManager[list[Callable[[], object]]]]
State = MediaDeletionRequest.State


@pytest.fixture
def anders(make_resident: Callable[..., Resident]) -> Resident:
    return make_resident(email="anders@gahk.dk", first_name="Anders", last_name="And")


@pytest.fixture
def admin(make_resident: Callable[..., Resident]) -> Resident:
    return make_resident(email="admin@gahk.dk", first_name="Ada", roles=(Role.ADMINISTRATOR,))


@pytest.fixture
def other_admin(make_resident: Callable[..., Resident]) -> Resident:
    return make_resident(email="admin2@gahk.dk", first_name="Bo", roles=(Role.ADMINISTRATOR,))


@pytest.fixture
def photographer(make_resident: Callable[..., Resident]) -> Resident:
    return make_resident(email="foto@gahk.dk", first_name="Foto", roles=(Role.FOTO,))


def _album(name: str = "Fest", *, locked: bool = True) -> Album:
    return Album.objects.create(
        folder="2024", name=name, manually_locked_at=timezone.now() if locked else None
    )


def _media(album: Album, by: Resident, **fields: object) -> Media:
    defaults: dict[str, object] = {
        "title": "photo",
        "original": "a",
        "high_definition": "b",
        "thumbnail": "c",
        "status": MediaStatus.APPROVED,
    }
    return Media.objects.create(album=album, requested_by=by, **{**defaults, **fields})


def _notified(resident: Resident) -> list[Notification]:
    return list(Notification.objects.filter(recipient=resident).order_by("pk"))


# --- Opening a request ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_resident_asks_to_delete_from_a_locked_album_and_the_approvers_are_told(
    client: Client,
    anders: Resident,
    admin: Resident,
    photographer: Resident,
    django_capture_on_commit_callbacks: Capture,
) -> None:
    media = _media(_album(), photographer)
    client.force_login(anders)
    url = reverse("photo_album:request_deletion", args=[media.pk])

    assert "Anmod om sletning" in client.get(url).content.decode()
    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(url, {"reason": "Jeg vil ikke være med på det billede."})

    change = MediaDeletionRequest.objects.get()
    assert response.status_code == 302
    assert response["Location"] == reverse("photo_album:deletion_request", args=[change.pk])
    assert (change.media, change.requested_by, change.state) == (media, anders, State.OPEN)
    told = _notified(admin)
    assert [n.category for n in told] == [categories.PHOTO_ALBUM_APPROVALS]
    assert "Anders" in told[0].title and told[0].url.endswith(f"/sletning/{change.pk}")
    assert _notified(anders) == []
    # Fotogruppen does not decide these (one administrator does), so is not told.
    assert _notified(photographer) == []


@pytest.mark.django_db
def test_a_reason_is_required(client: Client, anders: Resident, photographer: Resident) -> None:
    media = _media(_album(), photographer)
    client.force_login(anders)

    response = client.post(reverse("photo_album:request_deletion", args=[media.pk]), {"reason": "  "})

    assert response.status_code == 200
    assert "Skriv, hvorfor mediet skal slettes." in response.content.decode()
    assert not MediaDeletionRequest.objects.exists()
    with pytest.raises(ValidationError):
        deletion_requests.request(media, anders, "")


@pytest.mark.django_db
def test_only_media_of_a_locked_album_can_be_asked_for(
    client: Client, anders: Resident, photographer: Resident
) -> None:
    media = _media(_album(locked=False), photographer)
    client.force_login(anders)

    assert client.get(reverse("photo_album:request_deletion", args=[media.pk])).status_code == 403
    with pytest.raises(ValidationError):
        deletion_requests.request(media, anders, "Væk")
    detail = client.get(reverse("photo_album:media_detail", args=[media.pk])).json()
    assert detail["requestDeletionUrl"] == ""


@pytest.mark.django_db
def test_pending_binned_or_hidden_media_cannot_be_asked_for(
    client: Client, anders: Resident, make_resident: Callable[..., Resident]
) -> None:
    bente = make_resident(email="bente@gahk.dk")
    album = _album()
    pending = _media(album, bente, status=MediaStatus.PENDING)
    binned = _media(album, bente, deleted_at=timezone.now())
    client.force_login(anders)

    for media in (pending, binned):
        assert client.get(reverse("photo_album:request_deletion", args=[media.pk])).status_code == 403


@pytest.mark.django_db
def test_only_one_request_per_item_is_open(
    client: Client, anders: Resident, photographer: Resident, make_resident: Callable[..., Resident]
) -> None:
    media = _media(_album(), photographer)
    first = deletion_requests.request(media, anders, "Væk")
    bente = make_resident(email="bente@gahk.dk")

    with pytest.raises(ValidationError):
        deletion_requests.request(media, bente, "Også væk")
    client.force_login(bente)
    response = client.get(reverse("photo_album:request_deletion", args=[media.pk]))
    assert response.status_code == 403  # bente may not read anders's request
    client.force_login(anders)
    response = client.get(reverse("photo_album:request_deletion", args=[media.pk]))
    assert response["Location"] == reverse("photo_album:deletion_request", args=[first.pk])

    deletion_requests.withdraw(first)
    assert deletion_requests.request(media, bente, "Nu igen").is_open


@pytest.mark.django_db
def test_the_viewer_offers_the_request_or_shows_the_open_one(
    client: Client, anders: Resident, admin: Resident, photographer: Resident
) -> None:
    media = _media(_album(), photographer)
    client.force_login(anders)
    detail_url = reverse("photo_album:media_detail", args=[media.pk])

    detail = client.get(detail_url).json()
    assert detail["requestDeletionUrl"] == reverse("photo_album:request_deletion", args=[media.pk])
    assert detail["deleteUrl"] == ""  # the lock still holds against deleting it directly

    change = deletion_requests.request(media, anders, "Væk")
    detail = client.get(detail_url).json()
    assert detail["requestDeletionUrl"] == ""
    assert detail["deletionRequestUrl"] == reverse("photo_album:deletion_request", args=[change.pk])
    client.force_login(photographer)  # not an approver, and not who asked
    assert client.get(detail_url).json()["deletionRequestUrl"] == ""


# --- Deciding ------------------------------------------------------------------------------------


@pytest.mark.django_db
def test_approved_the_item_goes_to_the_bin_restorable_and_is_purged_after_30_days(
    client: Client,
    anders: Resident,
    admin: Resident,
    photographer: Resident,
    django_capture_on_commit_callbacks: Capture,
) -> None:
    media = _media(_album(), photographer)
    change = deletion_requests.request(media, anders, "Væk")
    client.force_login(admin)
    page = client.get(reverse("photo_album:deletion_request", args=[change.pk])).content.decode()
    assert "Godkend" in page and "Afvis" in page and "Væk" in page

    with django_capture_on_commit_callbacks(execute=True):
        client.post(reverse("photo_album:deletion_vote", args=[change.pk]), {"decision": "approve"})

    change.refresh_from_db()
    media.refresh_from_db()
    assert change.state == State.APPROVED and change.decided_at is not None
    assert media.deleted_at is not None and media.deleted_by == admin
    told = _notified(anders)
    assert [n.category for n in told] == [categories.GENERAL]
    assert "godkendt" in told[0].title and "papirkurven" in told[0].body
    # In the bin: Fotogruppen can restore it, though the album is locked.
    client.force_login(photographer)
    client.post(reverse("photo_album:restore", args=[media.pk]))
    media.refresh_from_db()
    assert media.deleted_at is None
    # Binned again and left there, the nightly purge removes it after 30 days, request and all.
    Media.objects.filter(pk=media.pk).update(deleted_at=timezone.now() - timedelta(days=31))
    assert purge_expired() == 1
    assert not Media.objects.filter(pk=media.pk).exists()
    assert not MediaDeletionRequest.objects.exists()


@pytest.mark.django_db
def test_rejected_the_item_stays_and_the_resident_is_told_why(
    client: Client,
    anders: Resident,
    admin: Resident,
    photographer: Resident,
    django_capture_on_commit_callbacks: Capture,
) -> None:
    media = _media(_album(), photographer)
    change = deletion_requests.request(media, anders, "Væk")
    client.force_login(admin)

    with django_capture_on_commit_callbacks(execute=True):
        client.post(
            reverse("photo_album:deletion_vote", args=[change.pk]),
            {"decision": "reject", "comment": "Det er et fint billede af hele gangen."},
        )

    change.refresh_from_db()
    media.refresh_from_db()
    assert change.state == State.REJECTED and change.note == "Det er et fint billede af hele gangen."
    assert media.deleted_at is None
    told = _notified(anders)
    assert "afvist" in told[0].title and "Det er et fint billede af hele gangen." in told[0].body


@pytest.mark.django_db
def test_nobody_decides_their_own_request(anders: Resident, admin: Resident, photographer: Resident) -> None:
    change = deletion_requests.request(_media(_album(), photographer), admin, "Væk")

    with pytest.raises(ValidationError, match="din egen"):
        deletion_requests.vote(change, admin, approve=True)
    change.refresh_from_db()
    assert change.is_open and not change.votes.exists()


@pytest.mark.django_db
def test_own_request_shows_no_vote_buttons_and_a_post_is_refused(
    client: Client, admin: Resident, photographer: Resident
) -> None:
    change = deletion_requests.request(_media(_album(), photographer), admin, "Væk")
    client.force_login(admin)

    page = client.get(reverse("photo_album:deletion_request", args=[change.pk])).content.decode()
    assert 'name="decision"' not in page and "Træk anmodningen tilbage" in page
    response = client.post(reverse("photo_album:deletion_vote", args=[change.pk]), {"decision": "approve"})
    assert response.status_code == 403


@pytest.mark.django_db
def test_a_decided_request_takes_no_more_votes(
    anders: Resident, admin: Resident, other_admin: Resident, photographer: Resident
) -> None:
    change = deletion_requests.request(_media(_album(), photographer), anders, "Væk")
    deletion_requests.vote(change, admin, approve=False)

    with pytest.raises(ValidationError, match="allerede afgjort"):
        deletion_requests.vote(change, other_admin, approve=True)
    with pytest.raises(ValidationError):
        deletion_requests.vote(change, admin, approve=True)


@pytest.mark.django_db
def test_only_the_approvers_may_decide(
    client: Client, anders: Resident, photographer: Resident, make_resident: Callable[..., Resident]
) -> None:
    change = deletion_requests.request(_media(_album(), photographer), anders, "Væk")
    bente = make_resident(email="bente@gahk.dk")

    for resident in (bente, photographer):
        with pytest.raises(ValidationError):
            deletion_requests.vote(change, resident, approve=True)
        client.force_login(resident)
        assert client.get(reverse("photo_album:deletion_request", args=[change.pk])).status_code == 403
        vote = client.post(reverse("photo_album:deletion_vote", args=[change.pk]), {"decision": "approve"})
        assert vote.status_code == 403
        withdraw = client.post(reverse("photo_album:deletion_withdraw", args=[change.pk]))
        assert withdraw.status_code == 403
    change.refresh_from_db()
    assert change.is_open


@pytest.mark.django_db
def test_anonymous_visitors_are_sent_to_log_in(
    client: Client, anders: Resident, photographer: Resident
) -> None:
    media = _media(_album(), photographer)
    change = deletion_requests.request(media, anders, "Væk")

    for url in (
        reverse("photo_album:request_deletion", args=[media.pk]),
        reverse("photo_album:deletion_request", args=[change.pk]),
    ):
        assert client.get(url).status_code == 302
    assert (
        client.post(
            reverse("photo_album:deletion_vote", args=[change.pk]), {"decision": "approve"}
        ).status_code
        == 302
    )


@pytest.mark.django_db
def test_two_groups_need_one_approval_each_and_one_person_counts_once(
    monkeypatch: pytest.MonkeyPatch,
    anders: Resident,
    admin: Resident,
    other_admin: Resident,
    photographer: Resident,
    make_resident: Callable[..., Resident],
) -> None:
    """The other way #194 suggests: an administrator and Inspektionen. An administrator holds every
    role, so could stand for both; their one vote counts for one group only."""
    monkeypatch.setattr(
        access,
        "DELETION_APPROVER_GROUPS",
        (
            access.ApproverGroup("administrator", "en administrator", (Role.ADMINISTRATOR,)),
            access.ApproverGroup("inspektion", "Inspektionen", (Role.INSPEKTION,)),
        ),
    )
    inspector = make_resident(email="insp@gahk.dk", roles=(Role.INSPEKTION,))
    media = _media(_album(), photographer)
    change = deletion_requests.request(media, anders, "Væk")

    change = deletion_requests.vote(change, admin, approve=True)
    assert change.is_open
    assert [group.key for group in deletion_requests.missing_groups(change)] == ["inspektion"]
    with pytest.raises(ValidationError):
        deletion_requests.vote(change, admin, approve=True)  # not twice, not for the other group

    change = deletion_requests.vote(change, inspector, approve=True)
    assert change.state == State.APPROVED
    media.refresh_from_db()
    assert media.deleted_at is not None
    assert sorted(change.votes.values_list("group", flat=True)) == ["administrator", "inspektion"]


@pytest.mark.django_db
def test_the_inspector_alone_cannot_approve_for_the_administrators(
    monkeypatch: pytest.MonkeyPatch,
    anders: Resident,
    photographer: Resident,
    make_resident: Callable[..., Resident],
) -> None:
    monkeypatch.setattr(
        access,
        "DELETION_APPROVER_GROUPS",
        (
            access.ApproverGroup("administrator", "en administrator", (Role.ADMINISTRATOR,)),
            access.ApproverGroup("inspektion", "Inspektionen", (Role.INSPEKTION,)),
        ),
    )
    inspector = make_resident(email="insp@gahk.dk", roles=(Role.INSPEKTION,))
    other_inspector = make_resident(email="insp2@gahk.dk", roles=(Role.INSPEKTION,))
    change = deletion_requests.request(_media(_album(), photographer), anders, "Væk")

    deletion_requests.vote(change, inspector, approve=True)
    with pytest.raises(ValidationError, match="allerede godkendt"):
        deletion_requests.vote(change, other_inspector, approve=True)
    change.refresh_from_db()
    assert change.is_open


# --- Closing by itself ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_request_nobody_decides_expires_after_30_days_in_the_nightly_purge(
    anders: Resident, admin: Resident, photographer: Resident, django_capture_on_commit_callbacks: Capture
) -> None:
    media = _media(_album(), photographer)
    old = deletion_requests.request(media, anders, "Væk")
    fresh = deletion_requests.request(_media(_album("Jul"), photographer), anders, "Også væk")
    MediaDeletionRequest.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=31))

    with django_capture_on_commit_callbacks(execute=True):
        call_command("purge_photo_album")

    old.refresh_from_db()
    fresh.refresh_from_db()
    assert (old.state, fresh.state) == (State.EXPIRED, State.OPEN)
    media.refresh_from_db()
    assert media.deleted_at is None
    assert ["udløbet" in n.title for n in _notified(anders)] == [True]


@pytest.mark.django_db
def test_the_resident_may_withdraw_their_open_request(
    client: Client, anders: Resident, admin: Resident, photographer: Resident
) -> None:
    change = deletion_requests.request(_media(_album(), photographer), anders, "Væk")
    client.force_login(anders)

    client.post(reverse("photo_album:deletion_withdraw", args=[change.pk]))

    change.refresh_from_db()
    assert change.state == State.WITHDRAWN
    with pytest.raises(ValidationError):
        deletion_requests.vote(change, admin, approve=True)
    assert client.post(reverse("photo_album:deletion_withdraw", args=[change.pk])).status_code == 403


@pytest.mark.django_db
def test_binning_the_item_another_way_closes_its_request(
    anders: Resident, admin: Resident, photographer: Resident
) -> None:
    """Unlocked again, Fotogruppen may bin it directly; the request is moot then."""
    album = _album()
    media = _media(album, photographer)
    change = deletion_requests.request(media, anders, "Væk")
    Album.objects.filter(pk=album.pk).update(manually_locked_at=None, unlocked_at=timezone.now())

    delete(Media.objects.get(pk=media.pk), photographer)

    change.refresh_from_db()
    assert change.state == State.WITHDRAWN
    restore(Media.objects.get(pk=media.pk))  # restored, nothing reopens


# --- The approvals page --------------------------------------------------------------------------


@pytest.mark.django_db
def test_open_requests_are_listed_on_the_approvals_page_for_the_approvers(
    client: Client, anders: Resident, admin: Resident, photographer: Resident
) -> None:
    change = deletion_requests.request(_media(_album(), photographer), anders, "Jeg vil ikke være med")
    url = reverse("photo_album:approvals")

    client.force_login(admin)
    page = client.get(url).content.decode()
    assert "Anmodninger om sletning" in page
    assert reverse("photo_album:deletion_request", args=[change.pk]) in page
    client.force_login(photographer)  # Fotogruppen approves uploads, but not these
    page = client.get(url).content.decode()
    assert "Anmodninger om sletning" not in page
    client.force_login(anders)
    assert client.get(url).status_code == 403
