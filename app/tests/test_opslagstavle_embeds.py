"""Albums and films embedded in a post on opslagstavlen (core.embeds, opslagstavle.embeds): drawn as
their own features draw themselves, the composer's pickers, and "Del på opslagstavlen" on the
album's and the film's pages."""

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from django.db import connection
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import include, path
from django.utils import timezone

import config.urls
from core import embeds as embed_syntax
from gahkflix import access as gahkflix_access
from gahkflix.models import PremiereBlur, Series, Video, Watch
from opslagstavle import access as board_access
from opslagstavle import embeds
from opslagstavle import services as board_services
from opslagstavle.models import Notice
from photo_album.models import Album, DerivativeState, Media, MediaStatus
from residents.models import Resident, Role

from .test_gahkflix import make_video

BOARD = "/opslagstavle/"
START = datetime(2026, 12, 12, 18, tzinfo=UTC)
pytestmark = pytest.mark.django_db

# The site with the photo album and GAHKFlix moved to other addresses, for the test that posts follow
# them. Listed first, so reversing their names finds these mounts rather than the usual ones.
urlpatterns = [
    path("billeder/", include("photo_album.urls")),
    path("film/", include("gahkflix.urls")),
    *config.urls.urlpatterns,
]


@pytest.fixture
def beboer(make_resident: Callable[..., Resident]) -> Resident:
    return make_resident(email="beboer@gahk.dk", first_name="Bo", last_name="Beboer")


@pytest.fixture
def other(make_resident: Callable[..., Resident]) -> Resident:
    return make_resident(email="anden@gahk.dk", first_name="Ann", last_name="Anden")


@pytest.fixture
def member(make_resident: Callable[..., Resident]) -> Resident:
    """Fotogruppen: one of GAHKFlix's administrators."""
    return make_resident(email="foto@gahk.dk", roles=(Role.FOTO,), first_name="Dorte")


@pytest.fixture
def videos_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lift GAHKFlix's rollout gate: these tests are about the widget. The ones about the gate say so."""
    monkeypatch.setattr(gahkflix_access, "ACCESS_ROLES", None)


@pytest.fixture
def videos_gated(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn GAHKFlix's rollout gate back on, as it was during the trial: GAHKFlix is open to every
    resident now, and these tests are about a reader the gate would keep out."""
    monkeypatch.setattr(gahkflix_access, "ACCESS_ROLES", (Role.ADMINISTRATOR, Role.FOTO))


def client_for(resident: Resident) -> Client:
    client = Client()
    client.force_login(resident)
    return client


def post(author: Resident, body: str) -> Notice:
    return Notice.objects.create(author=author, body=body)


def album(name: str = "Julefrokost 2026", **fields: object) -> Album:
    return Album.objects.create(folder="2026", name=name, **fields)


def embed(thing: Album | Video, *featured: Media) -> str:
    """The Markdown that embeds an album or a film, as the picker writes it, with the album's picked
    pictures as `Vælg billeder` writes them."""
    if isinstance(thing, Album):
        return embed_syntax.markdown("album", thing.pk, thing.name, tuple(each.pk for each in featured))
    return embed_syntax.markdown("gahkflix", thing.pk, thing.title)


def photo(into: Album, owner: Resident, minute: int, **fields: object) -> Media:
    defaults: dict[str, object] = {
        "title": "foto",
        "original": "o",
        "high_definition": "h",
        "thumbnail": f"photo-album/{into.pk}/thumbnails/{minute}.jpg",
        "content_type": "image/jpeg",
        "status": MediaStatus.APPROVED,
        "captured_at": START + timedelta(minutes=minute),
    }
    return Media.objects.create(album=into, requested_by=owner, **{**defaults, **fields})


def album_widgets(html: str) -> list[str]:
    return re.findall(r'<a class="album-timeline-card album-embed.*?</a>', html, re.DOTALL)


def pictures(widget: str) -> list[str]:
    return re.findall(r'<img src="([^"]+)"', widget)


def textarea(html: str) -> tuple[str, str]:
    """The composer's body field: its tag, and what it holds."""
    found = re.search(r"(<textarea[^>]*>)(.*?)</textarea>", html, re.DOTALL)
    assert found is not None
    return found.group(1), found.group(2)


def body_of(html: str) -> str:
    """The post's own text, as drawn: from its .board-body to its foot."""
    return html.split('<div class="board-body prose-gahk" data-highlight-in>')[1].split(
        '<div class="notice-foot">', maxsplit=1
    )[0]


# --- the album's widget ---------------------------------------------------------------------------


def test_an_album_is_drawn_as_the_photo_albums_own_widget_where_it_is_embedded(beboer: Resident) -> None:
    party = album()
    for minute in range(3):
        photo(party, beboer, minute)
    notice = post(beboer, f"Så er billederne oppe!\n\n{embed(party)}\n\nTak for i aftes.")

    text = body_of(client_for(beboer).get(f"{BOARD}{notice.pk}").content.decode())

    [widget] = album_widgets(text)
    assert widget.startswith(
        f'<a class="album-timeline-card album-embed album-embed-n3" href="/fotoalbum/{party.pk}">'
    )
    assert '<span class="album-eyebrow">Fotoalbum · 2026</span>' in widget
    assert "<strong>Julefrokost 2026</strong>" in widget
    assert "3 billeder" in widget and "Se albummet →" in widget
    # Newest first, as the album page shows them.
    assert pictures(widget) == [f"/photo-album/{party.pk}/thumbnails/{minute}.jpg" for minute in (2, 1, 0)]
    # Where the author put it, between the two paragraphs, and nothing of the embed left in the text.
    assert text.index("Så er billederne oppe!") < text.index(widget) < text.index("Tak for i aftes.")
    assert "album:" not in text.replace(widget, "")


def test_the_feed_shows_the_excerpt_and_the_first_widget_under_it(beboer: Resident) -> None:
    first, second = album("Fredag"), album("Lørdag")
    notice = post(beboer, f"Fredag:\n\n{embed(first)}\n\nOg lørdag:\n\n{embed(second)}")
    client = client_for(beboer)

    feed = client.get(BOARD).content.decode()
    page = client.get(f"{BOARD}{notice.pk}").content.decode()

    [widget] = album_widgets(feed)
    assert "<strong>Fredag</strong>" in widget
    excerpt = feed.split('<div class="board-body prose-gahk" data-highlight-in>')[1].split("</div>")[0]
    assert "Fredag:" in excerpt and "Og lørdag:" in excerpt and "album-embed" not in excerpt
    assert [
        ("<strong>Fredag</strong>" in each, "<strong>Lørdag</strong>" in each) for each in album_widgets(page)
    ] == [
        (True, False),
        (False, True),
    ]


def test_an_embed_between_two_lines_is_drawn_between_them(beboer: Resident) -> None:
    notice = post(beboer, f"Se\n{embed(album())}\nfra i går.")

    text = body_of(client_for(beboer).get(f"{BOARD}{notice.pk}").content.decode())

    [widget] = album_widgets(text)
    assert text.index("<p>Se</p>") < text.index(widget) < text.index("<p>fra i går.</p>")


def test_the_album_widget_counts_pictures_and_videos_all_the_way_down(beboer: Resident) -> None:
    roskilde = album("Roskilde")
    saturday = album("Lørdag", parent=roskilde)
    for minute in range(4):
        photo(roskilde, beboer, minute)
    for minute in range(4, 9):
        photo(saturday, beboer, minute)
    photo(saturday, beboer, 9, content_type="video/mp4")
    notice = post(beboer, f"{embed(roskilde)}\n\n{embed(saturday)}")

    root, sub = album_widgets(client_for(beboer).get(f"{BOARD}{notice.pk}").content.decode())

    assert "9 billeder · 1 video" in root
    # The newest seven of the whole tree.
    assert len(pictures(root)) == 7
    assert pictures(root)[0] == f"/photo-album/{saturday.pk}/thumbnails/9.jpg"
    assert "album-embed-n6" in sub and "5 billeder · 1 video" in sub
    assert '<span class="album-eyebrow">Fotoalbum · 2026 · Roskilde</span>' in sub


def test_the_album_widget_shows_what_every_reader_sees(beboer: Resident, other: Resident) -> None:
    party = album()
    photo(party, beboer, 0)
    photo(party, other, 1, status=MediaStatus.PENDING)
    photo(party, beboer, 2, deleted_at=timezone.now())
    photo(party, beboer, 3, derivative_state=DerivativeState.PENDING)  # counted, not shown yet
    post(beboer, embed(party))

    # The uploader of the pending picture sees what everyone sees.
    [widget] = album_widgets(client_for(other).get(BOARD).content.decode())

    assert "2 billeder" in widget
    assert pictures(widget) == [f"/photo-album/{party.pk}/thumbnails/0.jpg"]


def test_an_empty_album_still_has_its_widget(beboer: Resident) -> None:
    post(beboer, embed(album()))

    [widget] = album_widgets(client_for(beboer).get(BOARD).content.decode())

    assert "album-embed-n0" in widget and "Ingen billeder endnu" in widget


def test_an_album_that_is_gone_leaves_its_name(beboer: Resident) -> None:
    party = album()
    notice = post(beboer, f"Billeder:\n\n{embed(party)}")
    party.delete()

    text = body_of(client_for(beboer).get(f"{BOARD}{notice.pk}").content.decode())

    assert album_widgets(text) == []
    assert "<p>Julefrokost 2026</p>" in text


def thumbnail(media: Media) -> str:
    return f"/{media.thumbnail.name}"


def test_an_album_shows_the_pictures_picked_for_it_in_their_order(beboer: Resident) -> None:
    party = album()
    shots = [photo(party, beboer, minute) for minute in range(4)]
    notice = post(beboer, embed(party, shots[0], shots[2]))

    [widget] = album_widgets(body_of(client_for(beboer).get(f"{BOARD}{notice.pk}").content.decode()))

    # Only those, the first the large one, and the tile laid out for two.
    assert pictures(widget) == [thumbnail(shots[0]), thumbnail(shots[2])]
    assert "album-embed-n2" in widget
    assert "4 billeder" in widget


def test_picks_are_passed_over_once_the_widget_may_not_show_them(beboer: Resident) -> None:
    party = album()
    under = album("Natten", parent=party)
    elsewhere = album("Andet")
    kept = photo(party, beboer, 0)
    from_below = photo(under, beboer, 1)
    binned = photo(party, beboer, 2, deleted_at=timezone.now())
    pending = photo(party, beboer, 3, status=MediaStatus.PENDING)
    building = photo(party, beboer, 4, derivative_state=DerivativeState.PENDING)
    not_its_own = photo(elsewhere, beboer, 5)
    notice = post(beboer, embed(party, binned, from_below, pending, building, not_its_own, kept))

    [widget] = album_widgets(body_of(client_for(beboer).get(f"{BOARD}{notice.pk}").content.decode()))

    assert pictures(widget) == [thumbnail(from_below), thumbnail(kept)]


def test_a_picture_picked_twice_is_shown_once(beboer: Resident) -> None:
    """Typed by hand, `album:84/512,513,512`: the album is still drawn, with each picture once, and
    the composer's buttons find the embed by what was typed."""
    party = album()
    first, second = photo(party, beboer, 0), photo(party, beboer, 1)
    source = f"album:{party.pk}/{first.pk},{second.pk},{first.pk}"
    client = client_for(beboer)
    notice = post(beboer, f"![Fest]({source})")

    [widget] = album_widgets(body_of(client.get(f"{BOARD}{notice.pk}").content.decode()))
    drawn = client.post(BOARD + "indlejret", {"body": f"![Fest]({source})"}).content.decode()

    assert pictures(widget) == [thumbnail(first), thumbnail(second)]
    assert f'data-embed-remove="{source}"' in drawn
    url = f"{BOARD}indlejr/album/{party.pk}/billeder?valgt={first.pk},{second.pk}"
    assert f'data-embed-feature="{source}" data-url="{url}"' in drawn


def test_with_none_of_its_picks_left_an_album_shows_its_newest_again(beboer: Resident) -> None:
    party = album()
    gone = photo(party, beboer, 0)
    newest = photo(party, beboer, 1)
    notice = post(beboer, embed(party, gone))
    gone.delete()

    [widget] = album_widgets(body_of(client_for(beboer).get(f"{BOARD}{notice.pk}").content.decode()))

    assert pictures(widget) == [thumbnail(newest)]


def test_one_album_embedded_twice_can_show_two_sets(beboer: Resident) -> None:
    party = album()
    first, second = photo(party, beboer, 0), photo(party, beboer, 1)
    notice = post(beboer, f"{embed(party, first)}\n\nOg resten:\n\n{embed(party)}")

    widgets = album_widgets(body_of(client_for(beboer).get(f"{BOARD}{notice.pk}").content.decode()))

    assert [pictures(widget) for widget in widgets] == [
        [thumbnail(first)],
        [thumbnail(second), thumbnail(first)],
    ]


# --- the film's widget ----------------------------------------------------------------------------


def test_a_film_is_drawn_as_gahkflixs_own_widget(beboer: Resident, videos_open: None) -> None:
    show = Series.objects.create(title="Revyen", created_by=beboer)
    film = make_video(
        beboer, title="Revy 2009", series=show, episode=3, duration=754.0, description="Sange og sketches."
    )
    notice = post(beboer, f"Se den!\n\n{embed(film)}")

    text = body_of(client_for(beboer).get(f"{BOARD}{notice.pk}").content.decode())

    assert '<div class="flix-embed">' in text
    assert '<span class="flix-embed-logo" aria-hidden="true">GAHKFLIX</span>' in text
    assert f'<a class="flix-embed-title" href="/gahkflix/v/{film.pk}">Revy 2009</a>' in text
    assert f'href="/gahkflix/v/{film.pk}/afspil"' in text
    assert '<b aria-hidden="true">G</b>Revyen' in text
    for item in ("Afsnit 3", "13 min", "HD", "Sange og sketches."):
        assert item in text
    assert re.search(rf'class="flix-embed-img" src="/gahkflix/v/{film.pk}/billede/banner\?v=', text)


def test_the_film_widget_says_how_far_the_reader_got(
    beboer: Resident, other: Resident, videos_open: None
) -> None:
    film = make_video(beboer, duration=600.0)
    post(beboer, embed(film))
    Watch.objects.create(video=film, resident=other, position=150.0, position_at=timezone.now())

    theirs = client_for(other).get(BOARD).content.decode()
    mine = client_for(beboer).get(BOARD).content.decode()

    assert '<div class="flix-embed has-progress">' in theirs
    assert '<span style="width:25%"></span>' in theirs
    assert ">Fortsæt</a>" in theirs
    assert ">Afspil</a>" in mine
    assert "flix-progress" not in mine


def test_a_draft_or_binned_film_is_drawn_only_for_those_who_may_see_it(
    beboer: Resident, other: Resident, member: Resident, videos_open: None
) -> None:
    draft = make_video(other, title="Ufærdig", published=False)
    binned = make_video(other, title="Væk", deleted_at=timezone.now())
    notice = post(other, f"{embed(draft)}\n\n{embed(binned)}")

    resident = client_for(beboer).get(f"{BOARD}{notice.pk}").content.decode()
    uploader = client_for(other).get(f"{BOARD}{notice.pk}").content.decode()
    administrator = client_for(member).get(f"{BOARD}{notice.pk}").content.decode()

    assert "flix-embed" not in resident
    assert "<p>Ufærdig</p>" in resident and "<p>Væk</p>" in resident
    assert '<span class="flix-state is-draft">Kladde</span>' in uploader
    assert '<span class="flix-state is-binned">I papirkurven</span>' in administrator


def test_an_upcoming_premiere_is_drawn_for_everybody_as_its_premiere_card(
    beboer: Resident, other: Resident, videos_open: None
) -> None:
    """As GAHKFlix's own card: the thumbnail blurred as chosen, never the banner (it is not blurred),
    no description, length or play button, and a link to the page only for its uploader."""
    show = Series.objects.create(title="Revyen", created_by=other)
    film = make_video(
        other,
        title="Revy 2027",
        series=show,
        episode=2,
        description="Hemmeligt indhold.",
        premiere_at=timezone.now() + timedelta(days=2),
        premiere_blur=PremiereBlur.MEDIUM,
    )
    notice = post(other, f"Premiere på fredag!\n\n{embed(film)}")
    reader = client_for(beboer)

    resident = body_of(reader.get(f"{BOARD}{notice.pk}").content.decode())
    uploader = body_of(client_for(other).get(f"{BOARD}{notice.pk}").content.decode())

    assert '<div class="flix-embed is-premiere">' in resident
    assert '<span class="flix-embed-title">Revy 2027</span>' in resident
    assert f'<span class="flix-state is-premiere">Premiere {film.premiere_label}</span>' in resident
    assert '<b aria-hidden="true">G</b>Revyen' in resident and "Afsnit 2" in resident
    picture = re.search(
        rf'class="flix-embed-img" src="(/gahkflix/v/{film.pk}/billede/thumbnail\?v=[^"]+)"', resident
    )
    assert picture is not None
    assert picture.group(1).endswith("&amp;premiere=medium")
    for hidden in ("banner", "afspil", "Hemmeligt indhold.", "flix-embed-quality", "10 min"):
        assert hidden not in resident
    # The picture it names is one this reader is served.
    assert reader.get(picture.group(1).replace("&amp;", "&")).status_code == 200
    assert f'<a class="flix-embed-title" href="/gahkflix/v/{film.pk}">Revy 2027</a>' in uploader
    assert "afspil" not in uploader

    Video.objects.filter(pk=film.pk).update(premiere_at=timezone.now() - timedelta(minutes=1))
    out = body_of(reader.get(f"{BOARD}{notice.pk}").content.decode())

    assert '<div class="flix-embed">' in out
    assert f'href="/gahkflix/v/{film.pk}/afspil"' in out
    assert "Hemmeligt indhold." in out
    assert "flix-state" not in out


def test_an_upcoming_premiere_between_two_lines_is_drawn_between_them(
    beboer: Resident, other: Resident, videos_open: None
) -> None:
    film = make_video(other, title="Revy 2027", premiere_at=timezone.now() + timedelta(days=2))
    notice = post(other, f"Premiere på fredag!\n{embed(film)}\nKom og se den.")

    text = body_of(client_for(beboer).get(f"{BOARD}{notice.pk}").content.decode())

    assert (
        text.index("<p>Premiere på fredag!</p>")
        < text.index('<div class="flix-embed is-premiere">')
        < text.index("<p>Kom og se den.</p>")
    )


def test_no_film_widget_for_a_reader_gahkflix_keeps_out(
    videos_gated: None, beboer: Resident, member: Resident
) -> None:
    """GAHKFlix's own rollout gate: its widget would be a play button that answers 403."""
    film = make_video(member, title="Revy")
    notice = post(member, f"{embed(film)}\n\n{embed(album())}")

    plain = body_of(client_for(beboer).get(f"{BOARD}{notice.pk}").content.decode())

    assert "flix-embed" not in plain
    assert "<p>Revy</p>" in plain
    assert len(album_widgets(plain)) == 1
    assert "flix-embed" in client_for(member).get(f"{BOARD}{notice.pk}").content.decode()


def test_the_kitchen_account_gets_no_widgets(make_resident: Callable[..., Resident]) -> None:
    """It can open neither the photo album nor GAHKFlix (core.middleware.KitchenAccountGate)."""
    kitchen = make_resident(email="koekken@gahk.dk", is_kitchen=True)
    post(kitchen, f"Fra køkkenet\n\n{embed(album())}")

    response = client_for(kitchen).get(BOARD)

    assert response.status_code == 200
    assert album_widgets(response.content.decode()) == []
    assert "Julefrokost 2026" in response.content.decode()


@override_settings(ROOT_URLCONF=__name__)
def test_the_widgets_follow_their_pages_to_new_addresses(beboer: Resident, videos_open: None) -> None:
    """Posts hold what they embed, not its address: move the pages and every post follows."""
    party = album()
    film = make_video(beboer)
    notice = post(beboer, f"{embed(party)}\n\n{embed(film)}")

    text = body_of(client_for(beboer).get(f"{BOARD}{notice.pk}").content.decode())

    assert f'href="/billeder/{party.pk}"' in text
    assert f'<a class="flix-embed-title" href="/film/v/{film.pk}">' in text
    assert f'href="/film/v/{film.pk}/afspil"' in text
    assert "/fotoalbum/" not in text
    assert "/gahkflix/v/" not in text


def test_widgets_cost_the_same_queries_however_many_posts_embed_one(
    beboer: Resident, videos_open: None
) -> None:
    notices = [post(beboer, "Ingen indlejringer") for _ in range(4)]
    client = client_for(beboer)

    def embedding(notice: Notice, n: int) -> None:
        party = album(f"Album {n}")
        photo(party, beboer, n)
        picked = embed_syntax.markdown("album", party.pk, party.name, (photo(party, beboer, n + 10).pk,))
        notice.body = f"{embed(party)}\n\n{picked}\n\n{embed(make_video(beboer, title=f'Film {n}'))}"
        notice.save()

    def board_queries() -> int:
        with CaptureQueriesContext(connection) as queries:
            assert client.get(BOARD).status_code == 200
        return len(queries.captured_queries)

    embedding(notices[0], 0)
    one_embedding = board_queries()
    for n, notice in enumerate(notices[1:], start=1):
        embedding(notice, n)

    assert board_queries() == one_embedding


def test_a_post_draws_at_most_ten_widgets(beboer: Resident) -> None:
    albums = [album(f"Album {n}") for n in range(embeds.MAX_PER_POST + 1)]
    notice = post(beboer, "\n\n".join(embed(each) for each in albums))

    text = body_of(client_for(beboer).get(f"{BOARD}{notice.pk}").content.decode())

    assert len(album_widgets(text)) == embeds.MAX_PER_POST
    assert f"<p>Album {embeds.MAX_PER_POST}</p>" in text


def test_core_and_the_board_know_the_same_kinds() -> None:
    assert set(embed_syntax.KINDS) == set(embeds.KINDS)


def test_an_album_can_be_the_whole_post(
    beboer: Resident, other: Resident, monkeypatch: pytest.MonkeyPatch
) -> None:
    party = album()
    told: list[str] = []
    monkeypatch.setattr(
        board_services.services, "notify", lambda *args, **kwargs: told.append(kwargs["body"])
    )

    response = client_for(beboer).post(BOARD + "opret", {"category": "nyt", "body": embed(party)})

    assert response.status_code == 302
    # The notification names what the post embeds.
    assert told == ["📷 Julefrokost 2026"]
    assert len(album_widgets(client_for(other).get(BOARD).content.decode())) == 1


# --- the composer and its pickers -------------------------------------------------------------------


def test_sharing_an_album_starts_a_post_with_it_embedded(beboer: Resident) -> None:
    party = album()
    photo(party, beboer, 0)

    html = client_for(beboer).get(BOARD + f"opret?album={party.pk}").content.decode()

    tag, body = textarea(html)
    assert "autofocus" in tag
    # An empty line on top for the text, where the cursor is.
    assert body.strip("\n") == f"![Julefrokost 2026](album:{party.pk})"
    assert body.startswith("\n\n\n")
    [widget] = album_widgets(html)
    # In the composer a widget opens a new tab, so following it does not lose the draft.
    assert 'target="_blank"' in widget
    assert f'data-embed-remove="album:{party.pk}"' in html


def test_sharing_a_film_starts_a_post_with_it_embedded(beboer: Resident, videos_open: None) -> None:
    film = make_video(beboer, title="Revy 2009")

    html = client_for(beboer).get(BOARD + f"opret?gahkflix={film.pk}").content.decode()

    assert f"![Revy 2009](gahkflix:{film.pk})" in textarea(html)[1]
    assert '<div class="flix-embed">' in html


def test_a_shared_name_stays_one_embed(beboer: Resident) -> None:
    party = album("[Revy] 2009")
    client = client_for(beboer)

    body = textarea(client.get(BOARD + f"opret?album={party.pk}").content.decode())[1].strip()
    assert body == rf"![\[Revy\] 2009](album:{party.pk})"

    client.post(BOARD + "opret", {"category": "nyt", "body": body})

    assert "<strong>[Revy] 2009</strong>" in album_widgets(client.get(BOARD).content.decode())[0]


@pytest.mark.parametrize("query", ["album=999999", "album=abc", "album=99999999999999999999", "noget=1"])
def test_sharing_nothing_embeddable_opens_an_empty_composer(beboer: Resident, query: str) -> None:
    tag, body = textarea(client_for(beboer).get(BOARD + f"opret?{query}").content.decode())

    assert body.strip() == ""
    assert "autofocus" not in tag


def test_an_upcoming_premiere_can_be_shared(beboer: Resident, videos_open: None) -> None:
    film = make_video(beboer, title="Revy 2027", premiere_at=timezone.now() + timedelta(days=2))

    page = client_for(beboer).get(f"/gahkflix/v/{film.pk}").content.decode()
    html = client_for(beboer).get(BOARD + f"opret?gahkflix={film.pk}").content.decode()

    assert f'href="/opslagstavle/opret?gahkflix={film.pk}"' in page
    assert f"![Revy 2027](gahkflix:{film.pk})" in textarea(html)[1]
    assert '<div class="flix-embed is-premiere">' in html


def test_a_draft_cannot_be_shared(beboer: Resident, videos_open: None) -> None:
    draft = make_video(beboer, published=False)

    html = client_for(beboer).get(BOARD + f"opret?gahkflix={draft.pk}").content.decode()

    assert textarea(html)[1].strip() == ""


def test_the_composer_offers_what_the_reader_may_embed(
    videos_gated: None, beboer: Resident, member: Resident
) -> None:
    plain = client_for(beboer).get(BOARD + "opret").content.decode()
    fotogruppen = client_for(member).get(BOARD + "opret").content.decode()

    assert 'data-embed-open="album"' in plain
    assert 'data-embed-open="gahkflix"' not in plain
    assert 'id="js-embed-gahkflix"' not in plain
    assert 'data-embed-open="gahkflix"' in fotogruppen
    assert 'id="js-embed-gahkflix"' in fotogruppen


def test_the_album_picker_lists_the_newest_and_finds_by_name(beboer: Resident) -> None:
    old = album("Forårsrengøring")
    party = album()
    photo(party, beboer, 0)
    client = client_for(beboer)

    newest = client.get(BOARD + "indlejr/album").content.decode()
    found = client.get(BOARD + "indlejr/album", {"q": "forår"}).content.decode()
    none = client.get(BOARD + "indlejr/album", {"q": "xyz"}).content.decode()

    assert newest.index("Julefrokost 2026") < newest.index("Forårsrengøring")
    assert f'data-embed="![Julefrokost 2026](album:{party.pk})"' in newest
    assert f'<img src="/photo-album/{party.pk}/thumbnails/0.jpg"' in newest
    assert "2026 · 1 billede" in newest
    assert f"(album:{old.pk})" in found
    assert "Julefrokost" not in found
    assert "Ingen albummer matcher «xyz»." in none


def test_the_film_picker_lists_published_films_and_upcoming_premieres_only(
    beboer: Resident, videos_open: None
) -> None:
    show = Series.objects.create(title="Gangen", created_by=beboer)
    film = make_video(beboer, title="Pilot", series=show)
    upcoming = make_video(beboer, title="Snart", premiere_at=timezone.now() + timedelta(days=2))
    draft = make_video(beboer, title="Ufærdig", published=False)
    binned = make_video(beboer, title="Væk", deleted_at=timezone.now())
    client = client_for(beboer)

    listed = client.get(BOARD + "indlejr/gahkflix").content.decode()
    by_series = client.get(BOARD + "indlejr/gahkflix", {"q": "gang"}).content.decode()

    assert f"(gahkflix:{film.pk})" in listed
    assert f"(gahkflix:{upcoming.pk})" in listed
    assert f"Premiere {upcoming.premiere_label}" in listed
    # Newest first, an upcoming premiere by its moment: it leads.
    assert listed.index("Snart") < listed.index("Pilot")
    assert f"(gahkflix:{draft.pk})" not in listed
    assert f"(gahkflix:{binned.pk})" not in listed
    assert f"(gahkflix:{film.pk})" in by_series


def test_no_film_picker_for_a_reader_gahkflix_keeps_out(
    videos_gated: None, beboer: Resident, member: Resident
) -> None:
    make_video(member, title="Revy")

    assert "Revy" not in client_for(beboer).get(BOARD + "indlejr/gahkflix").content.decode()


def test_the_composer_draws_the_widgets_the_body_embeds(beboer: Resident) -> None:
    party = album()
    client = client_for(beboer)

    drawn = client.post(BOARD + "indlejret", {"body": f"Hej\n\n{embed(party)}"}).content.decode()
    nothing = client.post(BOARD + "indlejret", {"body": "Ingen indlejringer"}).content.decode()

    assert len(album_widgets(drawn)) == 1
    assert f'data-embed-remove="album:{party.pk}"' in drawn
    assert album_widgets(nothing) == []


def test_the_visual_editor_draws_a_widget_from_its_embed_alone(beboer: Resident) -> None:
    """The visual editor (frontend/src/post-editor.ts) draws each widget in the text by posting its
    embed alone here, and takes the first `.board-embed`'s contents; its own "Fjern" replaces the
    `data-embed-remove` button, and "Vælg billeder" (`data-embed-feature`) is the composer's. That is
    the contract asserted: the JavaScript itself has no test runner here."""
    party = album()

    drawn = client_for(beboer).post(BOARD + "indlejret", {"body": embed(party)}).content.decode()

    assert drawn.count('<div class="board-embed">') == 1
    assert len(album_widgets(drawn)) == 1
    assert f'data-embed-remove="album:{party.pk}"' in drawn
    assert f'data-embed-feature="album:{party.pk}"' in drawn


def test_the_composer_keeps_its_markdown_textarea_under_the_visual_editor(beboer: Resident) -> None:
    """The visual editor mounts on the composer's own textarea, which stays the form field and holds
    the post's Markdown exactly as stored: without JavaScript, or in its Markdown mode, the composer
    is what it always was. The form says where the editor draws its widgets."""
    party = album()
    notice = post(beboer, f"**Hej** @[Bo](1)\n\n{embed(party)}")

    html = client_for(beboer).get(BOARD + f"{notice.pk}/rediger").content.decode()

    tag, held = textarea(html)
    assert 'name="body"' in tag
    assert "data-post-editor" in tag
    assert "data-mentionable" in tag
    assert held.strip() == f"**Hej** @[Bo](1)\n\n![Julefrokost 2026](album:{party.pk})"
    assert 'data-embedded-url="/opslagstavle/indlejret"' in html
    # The Markdown toolbar and its help, shown in Markdown mode.
    assert 'class="md-toolbar"' in html
    assert "data-md-image" in html
    assert "data-post-editor-source" in html


def test_the_preview_tab_draws_the_widgets_where_they_stand(beboer: Resident) -> None:
    party = album()

    response = client_for(beboer).post(
        BOARD + "forhaandsvisning", {"body": f"Før\n\n{embed(party)}\n\nEfter"}
    )

    html = response.content.decode()
    [widget] = album_widgets(html)
    assert html.index("Før") < html.index(widget) < html.index("Efter")


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("get", "indlejr/album"),
        ("get", "indlejr/gahkflix"),
        ("get", "indlejr/album/1/billeder"),
        ("post", "indlejret"),
    ],
)
def test_the_composer_endpoints_are_for_residents(client: Client, method: str, url: str) -> None:
    response = getattr(client, method)(BOARD + url)

    assert response.status_code == 302
    assert response["Location"].startswith("/login")


def test_an_albums_widget_in_the_composer_offers_to_pick_its_pictures(
    beboer: Resident, videos_open: None
) -> None:
    party = album()
    shot = photo(party, beboer, 0)
    film = make_video(beboer)

    drawn = (
        client_for(beboer)
        .post(BOARD + "indlejret", {"body": f"{embed(party)}\n\n{embed(party, shot)}\n\n{embed(film)}"})
        .content.decode()
    )

    url = f"{BOARD}indlejr/album/{party.pk}/billeder"
    assert f'data-embed-feature="album:{party.pk}" data-url="{url}"' in drawn
    assert f'data-embed-feature="album:{party.pk}/{shot.pk}" data-url="{url}?valgt={shot.pk}"' in drawn
    assert drawn.count("data-embed-feature") == 2  # a film has nothing to pick
    assert f'data-embed-remove="gahkflix:{film.pk}"' in drawn


def test_picking_pictures_lists_what_the_widget_may_show_newest_first(beboer: Resident) -> None:
    party = album()
    under = album("Natten", parent=party)
    older = photo(party, beboer, 0)
    newer = photo(under, beboer, 1, content_type="video/mp4")
    photo(party, beboer, 2, deleted_at=timezone.now())
    photo(party, beboer, 3, status=MediaStatus.PENDING)
    photo(album("Andet"), beboer, 4)

    html = client_for(beboer).get(f"{BOARD}indlejr/album/{party.pk}/billeder").content.decode()

    listed = re.findall(r'data-picture-pick="(\d+)"', html)
    assert listed == [str(newer.pk), str(older.pk)]
    assert html.count("board-picture-video") == 1
    assert "Valgt <span data-pictures-count>0</span> af 7" in html
    assert "Vis flere" not in html


def test_picking_pictures_shows_those_picked_in_their_order(beboer: Resident) -> None:
    party = album()
    first, second, third = (photo(party, beboer, minute) for minute in range(3))
    gone = photo(party, beboer, 3, deleted_at=timezone.now())
    picked = f"{third.pk},{gone.pk},{first.pk}"

    html = (
        client_for(beboer)
        .get(f"{BOARD}indlejr/album/{party.pk}/billeder", {"valgt": picked})
        .content.decode()
    )

    assert re.findall(r'data-picture-picked="(\d+)"', html) == [str(third.pk), str(first.pk)]
    assert "Valgt <span data-pictures-count>2</span> af 7" in html
    assert str(second.pk) not in re.findall(r'data-picture-picked="(\d+)"', html)


def test_picking_pictures_pages_through_a_big_album(
    beboer: Resident, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(embeds, "PICTURES_PAGE", 2)
    party = album()
    shots = [photo(party, beboer, minute) for minute in range(5)]
    client = client_for(beboer)
    url = f"{BOARD}indlejr/album/{party.pk}/billeder"

    first = client.get(url).content.decode()
    third = client.get(url, {"side": "3"}).content.decode()

    assert re.findall(r'data-picture-pick="(\d+)"', first) == [str(shots[4].pk), str(shots[3].pk)]
    assert f'hx-get="{url}?side=2"' in first
    # A later page is only the pictures, for the place of "Vis flere".
    assert re.findall(r'data-picture-pick="(\d+)"', third) == [str(shots[0].pk)]
    assert "data-pictures-picked" not in third and "Vis flere" not in third


@pytest.mark.parametrize("query", [{"side": "0"}, {"side": "x"}, {"side": "-1"}])
def test_picking_pictures_refuses_what_is_no_page(beboer: Resident, query: dict[str, str]) -> None:
    party = album()

    assert client_for(beboer).get(f"{BOARD}indlejr/album/{party.pk}/billeder", query).status_code == 404


def test_no_pictures_to_pick_for_an_album_that_is_gone_or_for_the_kitchen(
    beboer: Resident, make_resident: Callable[..., Resident]
) -> None:
    party = album()
    kitchen = make_resident(email="koekken@gahk.dk", is_kitchen=True)

    assert client_for(beboer).get(f"{BOARD}indlejr/album/{party.pk + 1}/billeder").status_code == 404
    assert client_for(kitchen).get(f"{BOARD}indlejr/album/{party.pk}/billeder").status_code == 404


# --- "Del på opslagstavlen" -------------------------------------------------------------------------


def test_the_album_page_offers_to_share_it(beboer: Resident) -> None:
    party = album()

    html = client_for(beboer).get(f"/fotoalbum/{party.pk}").content.decode()

    assert f'<a class="btn-link" href="{BOARD}opret?album={party.pk}">Del på opslagstavlen</a>' in html


def test_no_share_button_for_a_reader_the_board_keeps_out(
    beboer: Resident, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(board_access, "ACCESS_ROLES", (Role.INSPEKTION,))

    html = client_for(beboer).get(f"/fotoalbum/{album().pk}").content.decode()

    assert "Del på opslagstavlen" not in html


def test_a_published_film_offers_to_share_it_and_a_draft_does_not(
    beboer: Resident, videos_open: None
) -> None:
    film = make_video(beboer)
    draft = make_video(beboer, title="Kladde", published=False)
    client = client_for(beboer)

    assert f'href="{BOARD}opret?gahkflix={film.pk}"' in client.get(f"/gahkflix/v/{film.pk}").content.decode()
    assert "Del på opslagstavlen" not in client.get(f"/gahkflix/v/{draft.pk}").content.decode()
