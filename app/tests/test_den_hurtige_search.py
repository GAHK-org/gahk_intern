"""Searching Den Hurtige (den_hurtige.search): from the site-wide search and from the archive page.

Mostly who sees what: a message's text in a result is already the leak, so a channel the reader may
not open, the kitchen account's gate and Den Hurtige's own rollout gate must all hold here too.
"""

import datetime
from collections.abc import Callable

import pytest
from django.test import Client
from django.utils import timezone

from den_hurtige import access, channels
from den_hurtige.channels import Channel
from den_hurtige.models import QuickComment, QuickPost
from residents.models import Resident, Role

pytestmark = pytest.mark.django_db

MakeResident = Callable[..., Resident]
ARCHIVE_URL = "/den-hurtige/arkiv"


@pytest.fixture(autouse=True)
def rollout_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(access, "ACCESS_ROLES", None)


@pytest.fixture
def beboer(make_resident: MakeResident) -> Resident:
    return make_resident(email="beboer@gahk.dk", first_name="Bente", last_name="Beboer")


@pytest.fixture
def secret_channel(monkeypatch: pytest.MonkeyPatch) -> Channel:
    secret = Channel("internt", "Internt", "flash", "", roles=(Role.INSPEKTION,))
    monkeypatch.setattr(channels, "CHANNELS", (*channels.CHANNELS, secret))
    monkeypatch.setattr(channels, "BY_SLUG", {**channels.BY_SLUG, "internt": secret})
    return secret


def client_for(resident: Resident) -> Client:
    client = Client()
    client.force_login(resident)
    return client


def post(author: Resident, content: str, channel: str = "generelt", archived: bool = False) -> QuickPost:
    expires = timezone.now() + datetime.timedelta(days=-1 if archived else 1)
    return QuickPost.objects.create(author=author, content=content, channel=channel, expires_at=expires)


def site_hits(resident: Resident, q: str) -> list:
    response = client_for(resident).get("/search/", {"q": q})
    assert response.status_code == 200
    return [
        hit
        for section in response.context["sections"]
        if section.key == "den_hurtige"
        for hit in section.hits
    ]


def archive_hits(resident: Resident, q: str, kanal: str = "generelt") -> list:
    response = client_for(resident).get(ARCHIVE_URL, {"kanal": kanal, "q": q})
    assert response.status_code == 200
    return response.context["search_hits"]


# --- the site-wide search ----------------------------------------------------------------------------


def test_the_site_search_finds_live_and_archived_messages_newest_first(beboer: Resident) -> None:
    old = post(beboer, "Sælger min gamle cykel, 300 kr", archived=True)
    new = post(beboer, "Hvem har lånt min cykelpumpe?")
    post(beboer, "Pizza i aften?")

    hits = site_hits(beboer, "cykel")
    assert [hit.url for hit in hits] == [f"/den-hurtige/?traad={new.pk}", f"/den-hurtige/?traad={old.pk}"]
    assert hits[0].title == "Bente Beboer"
    assert "arkiveret" in hits[1].detail
    page = client_for(beboer).get("/search/", {"q": "cykel"}).content.decode()
    assert 'id="search-den_hurtige"' in page
    assert '<mark class="search-hit">cykel</mark>' in page


def test_every_word_must_match_in_the_text_or_as_the_author(
    beboer: Resident, make_resident: MakeResident
) -> None:
    anders = make_resident(email="anders@gahk.dk", first_name="Anders", last_name="And")
    mine = post(anders, "Boremaskinen står i kælderen")
    post(beboer, "Boremaskinen er væk")

    assert [hit.url for hit in site_hits(beboer, "anders boremaskine")] == [f"/den-hurtige/?traad={mine.pk}"]
    assert site_hits(beboer, "boremaskine cykel") == []


def test_a_matching_reply_jumps_to_its_thread(beboer: Resident) -> None:
    message = post(beboer, "Nogen der skal i Netto?", channel="mhga")
    QuickComment.objects.create(post=message, author=beboer, content="Ja, jeg tager havregryn med")

    [hit] = site_hits(beboer, "havregryn")
    assert hit.url == f"/den-hurtige/mhga/?traad={message.pk}"
    assert "svar i tråd" in hit.detail
    assert client_for(beboer).get(f"/den-hurtige/{message.pk}/traad").status_code == 200


def test_a_deleted_message_is_never_found(beboer: Resident) -> None:
    gone = post(beboer, "Hemmelig kode 1234")
    gone.soft_delete()
    post(beboer, "Hemmelig fest", archived=True)
    assert len(site_hits(beboer, "hemmelig")) == 1


def test_a_channel_the_reader_may_not_open_is_never_searched(
    beboer: Resident, make_resident: MakeResident, secret_channel: Channel
) -> None:
    post(beboer, "Inspektionsmøde om vandskaden", channel="internt")
    post(beboer, "Vandskaden i kælderen er fikset", channel="generelt")

    assert [hit.url.split("?")[0] for hit in site_hits(beboer, "vandskaden")] == ["/den-hurtige/"]
    inspektion = make_resident(email="insp@gahk.dk", roles=(Role.INSPEKTION,))
    assert len(site_hits(inspektion, "vandskaden")) == 2


def test_the_kitchen_account_only_finds_its_own_channel(
    beboer: Resident, make_resident: MakeResident
) -> None:
    kitchen = make_resident(email="koekken@gahk.dk", is_kitchen=True)
    post(beboer, "Køkkenet: frikadeller på torsdag", channel="koekken")
    post(beboer, "Frikadeller til GAHKroom-festen", channel="gahkroom")

    hits = site_hits(kitchen, "frikadeller")
    assert [hit.url.split("?")[0] for hit in hits] == ["/den-hurtige/koekken/"]
    assert (
        "GAHKroom"
        not in client_for(kitchen).get("/search/suggestions", {"q": "frikadeller"}).content.decode()
    )


def test_no_section_when_den_hurtige_is_closed_to_the_reader(
    beboer: Resident, monkeypatch: pytest.MonkeyPatch
) -> None:
    post(beboer, "Grillen er tændt")
    monkeypatch.setattr(access, "ACCESS_ROLES", (Role.INSPEKTION,))
    response = client_for(beboer).get("/search/", {"q": "grillen"})
    assert "den_hurtige" not in [section.key for section in response.context["sections"]]


# --- the archive's search box ------------------------------------------------------------------------


def test_the_archive_searches_its_own_channel_only(beboer: Resident) -> None:
    here = post(beboer, "Fodbold i parken kl 16", channel="sportsmann", archived=True)
    post(beboer, "Fodbold på storskærm", channel="tv-rezz")

    hits = archive_hits(beboer, "fodbold", kanal="sportsmann")
    assert [hit.url for hit in hits] == [f"/den-hurtige/sportsmann/?traad={here.pk}"]
    page = client_for(beboer).get(ARCHIVE_URL, {"kanal": "sportsmann", "q": "fodbold"}).content.decode()
    assert 'id="soeg"' in page
    assert "Hele arkivet" in page
    assert (
        "Ingen beskeder i TV-Rezz"
        in client_for(beboer).get(ARCHIVE_URL, {"kanal": "tv-rezz", "q": "parken"}).content.decode()
    )


def test_the_archive_search_answers_a_too_short_query_without_searching(beboer: Resident) -> None:
    post(beboer, "a b c")
    response = client_for(beboer).get(ARCHIVE_URL, {"kanal": "generelt", "q": "a"})
    assert response.status_code == 200
    assert response.context["search_hits"] == []
    assert "Skriv mindst 2 tegn" in response.content.decode()


def test_the_archive_search_404s_on_a_channel_the_reader_may_not_open(
    beboer: Resident, secret_channel: Channel
) -> None:
    post(beboer, "Inspektionsmøde", channel="internt")
    response = client_for(beboer).get(ARCHIVE_URL, {"kanal": "internt", "q": "inspektionsmøde"})
    assert response.status_code == 404


def test_the_archive_without_a_query_still_pages_the_archive(beboer: Resident) -> None:
    post(beboer, "Gammel besked", archived=True)
    response = client_for(beboer).get(ARCHIVE_URL, {"kanal": "generelt"})
    assert response.status_code == 200
    assert "Gammel besked" in response.content.decode()
    assert 'id="soeg"' in response.content.decode()


def test_the_feed_links_to_its_channels_search(beboer: Resident) -> None:
    page = client_for(beboer).get("/den-hurtige/sportsmann/").content.decode()
    assert f"{ARCHIVE_URL}?kanal=sportsmann#soeg" in page
