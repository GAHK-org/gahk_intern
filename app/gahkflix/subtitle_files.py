"""Subtitle files an editor uploads for a video: SRT, WebVTT or TTML, read and written out again as WebVTT.

What the player gets is never the file as uploaded but the cues read from it, in a WebVTT file this
module writes: a start, an end and lines of text each. A file that is not one of the three, is too
big, is not text, has no cue or has a cue whose times make no sense is refused with a Danish message
(ValidationError) that says which. SRT and WebVTT cue text is kept as written — <i> and <b> included —
since the player draws it with getCueAsHTML, which keeps those few tags and runs nothing; TTML text is
escaped and its italic and bold become <i> and <b>.

The track's language is what the file says (TTML's xml:lang, a WebVTT "Language:" header), else a
language code in the file name ("film.da.srt"), else a guess from the words of the text
(detect_language); the editor may also just pick it.
"""

import re

# Only ever given text with no DOCTYPE and so no entity declarations (_parse_ttml refuses those first):
# the XML attacks defusedxml guards against need one. ElementTree never fetches anything.
import xml.etree.ElementTree as ET  # nosec B405
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.core.exceptions import ValidationError

if TYPE_CHECKING:
    from .models import VideoSubtitle

# A subtitle track's language as the player's menu names it, by the ISO 639-2 code the file gives
# (both the bibliographic and the terminological one where they differ).
LANGUAGE_NAMES = {
    "dan": "Dansk", "eng": "Engelsk", "swe": "Svensk", "nor": "Norsk", "nob": "Norsk",
    "nno": "Nynorsk", "isl": "Islandsk", "ice": "Islandsk", "fao": "Færøsk", "fin": "Finsk",
    "deu": "Tysk", "ger": "Tysk", "fra": "Fransk", "fre": "Fransk", "spa": "Spansk", "ita": "Italiensk",
    "nld": "Hollandsk", "dut": "Hollandsk", "por": "Portugisisk", "pol": "Polsk", "rus": "Russisk",
    "ukr": "Ukrainsk", "tur": "Tyrkisk", "ara": "Arabisk", "zho": "Kinesisk", "chi": "Kinesisk",
    "jpn": "Japansk", "kor": "Koreansk", "grc": "Oldgræsk", "ell": "Græsk", "gre": "Græsk",
    "lat": "Latin",
}  # fmt: skip
# The language menu's first choice: what the file says, or else what its words are (detect_language).
AUTO_LANGUAGE = "auto"
# The languages an editor picks from for a file they upload, one code each; Danish first.
UPLOAD_LANGUAGES = [
    (code, LANGUAGE_NAMES[code])
    for code in (
        "dan", "eng", "swe", "nob", "isl", "fao", "fin", "deu", "fra", "spa", "ita", "nld", "por",
        "pol", "rus", "ukr", "tur", "ara", "zho", "jpn", "kor", "ell", "lat",
    )
]  # fmt: skip


def subtitle_label(track: "VideoSubtitle", number: int) -> str:
    """ "Dansk", "Engelsk (Kommentarspor)", "Dansk – kun tvungne"; "Spor 2" when the file says nothing."""
    language = LANGUAGE_NAMES.get(track.language.lower(), track.language)
    title = track.title.strip()
    if language and title and title.lower() != language.lower():
        label = f"{language} ({title})"
    else:
        label = language or title or f"Spor {number}"
    return f"{label} – kun tvungne" if track.is_forced else label


# The kinds accepted, by file name ending. .dfxp is TTML's older name, still what many tools write.
SUFFIXES = (".srt", ".vtt", ".ttml", ".dfxp")
TTML_SUFFIXES = (".ttml", ".dfxp")
FORMATS = "SRT-, WebVTT- og TTML-filer (.srt, .vtt, .ttml og .dfxp)"
# A film's worth of subtitles is some thousands of cues; well beyond that is not a subtitle file.
MAX_CUES = 20_000
# The longest line kept, in characters; a cue line is a few dozen.
MAX_LINE = 500

# "00:01:02,345", "01:02.345" (WebVTT may leave the hours out), and a dot or a comma either way.
_TIME = r"(?:(\d{1,3}):)?([0-5]?\d):([0-5]\d)[,.](\d{1,3})"
_TIMING = re.compile(rf"^\s*{_TIME}\s*-->\s*{_TIME}(?P<settings>[^\r\n]*)$")
# WebVTT's cue settings ("align:start line:90%"), kept only when they look like nothing else.
_SETTINGS = re.compile(r"^(?:\s+[a-z]+:[\w.%,-]+)*\s*$")


@dataclass(frozen=True)
class Cue:
    start: float
    end: float
    text: str
    settings: str = ""


def _seconds(hours: str | None, minutes: str, seconds: str, fraction: str) -> float:
    return int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds) + int(fraction.ljust(3, "0")) / 1000


def _stamp(seconds: float) -> str:
    millis = round(seconds * 1000)
    hours, millis = divmod(millis, 3_600_000)
    minutes, millis = divmod(millis, 60_000)
    whole, millis = divmod(millis, 1000)
    return f"{hours:02d}:{minutes:02d}:{whole:02d}.{millis:03d}"


def max_bytes() -> int:
    return settings.GAHKFLIX_SUBTITLE_MAX_KB * 1024


def _decode(data: bytes) -> str:
    """UTF-8 (with or without a BOM), else Windows-1252: what Danish subtitle files are mostly in."""
    if b"\x00" in data:
        raise ValidationError("Filen er ikke en tekstfil. Vælg en SRT-, WebVTT- eller TTML-fil.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


@dataclass(frozen=True)
class Parsed:
    cues: list[Cue]
    # The language the file itself states (a code as written: "da", "en-US", "dan"); "" when none.
    language: str = ""


def _suffix(filename: str) -> str:
    return "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""


def read(data: bytes, filename: str) -> Parsed:
    """The cues of an uploaded SRT, WebVTT or TTML file and the language it states. Raises ValidationError."""
    suffix = _suffix(filename)
    if suffix not in SUFFIXES:
        raise ValidationError(f"Kun {FORMATS} kan bruges som undertekster.")
    if len(data) > max_bytes():
        raise ValidationError(f"Undertekstfilen må højst fylde {settings.GAHKFLIX_SUBTITLE_MAX_KB} kB.")
    text = _decode(data)
    if suffix in TTML_SUFFIXES:
        return _parse_ttml(text)
    language = ""
    blocks = [block for block in re.split(r"\n[ \t]*\n", text.strip("\n")) if block.strip()]
    if suffix == ".vtt":
        if not blocks or not re.match(r"WEBVTT(?:[ \t\n]|$)", blocks[0]):
            raise ValidationError("En WebVTT-fil skal begynde med linjen »WEBVTT«.")
        _header, *rest = blocks[0].split("\n")
        # Header lines ("Language: da", "Kind: captions") come before the first cue's.
        while rest and "-->" not in rest[0] and ":" in rest[0] and not (len(rest) > 1 and "-->" in rest[1]):
            key, _, value = rest.pop(0).partition(":")
            if key.strip().lower() in ("language", "lang"):
                language = value.strip()
        # The header block may run straight into the first cue when the blank line is missing.
        blocks = (["\n".join(rest)] if rest else []) + blocks[1:]
    cues: list[Cue] = []
    for block in blocks:
        lines = block.split("\n")
        first = lines[0].strip()
        if suffix == ".vtt" and (first.startswith(("NOTE", "STYLE", "REGION")) and "-->" not in first):
            continue  # comments, styling and regions: the player has its own look
        # The timing line is the first, or the second after a cue number (SRT) or name (WebVTT).
        at = 0 if "-->" in lines[0] else 1 if len(lines) > 1 and "-->" in lines[1] else None
        if at is None:
            raise ValidationError(
                f"Undertekst nr. {len(cues) + 1} mangler en tidslinje som »00:00:01,000 --> 00:00:03,000«."
            )
        match = _TIMING.match(lines[at])
        if match is None:
            raise ValidationError(
                f"Undertekst nr. {len(cues) + 1} har en tidslinje, der ikke kan læses: »{lines[at].strip()[:80]}«."
            )
        start, end = _seconds(*match.groups()[0:4]), _seconds(*match.groups()[4:8])
        if end <= start:
            raise ValidationError(f"Undertekst nr. {len(cues) + 1} slutter, før den begynder.")
        body = [line.rstrip()[:MAX_LINE].replace("-->", "->") for line in lines[at + 1 :]]
        cue_settings = match["settings"] if suffix == ".vtt" and _SETTINGS.match(match["settings"]) else ""
        cues.append(Cue(start, end, "\n".join(line for line in body if line.strip()), cue_settings.strip()))
        if len(cues) > MAX_CUES:
            raise ValidationError(f"Filen har over {MAX_CUES} undertekster, og det er for mange.")
    _check_cues(cues)
    return Parsed(cues, language)


def _check_cues(cues: list[Cue]) -> None:
    if not cues:
        raise ValidationError(
            "Filen indeholder ingen undertekster. Tjek, at det er en SRT-, WebVTT- eller TTML-fil."
        )
    if len(cues) > MAX_CUES:
        raise ValidationError(f"Filen har over {MAX_CUES} undertekster, og det er for mange.")


def parse(data: bytes, filename: str) -> list[Cue]:
    """The cues of an uploaded subtitle file. Raises ValidationError."""
    return read(data, filename).cues


def webvtt(cues: list[Cue]) -> str:
    """The cues as a WebVTT file, the format a browser's player reads."""
    parts = ["WEBVTT", ""]
    for cue in cues:
        timing = f"{_stamp(cue.start)} --> {_stamp(cue.end)}"
        parts += [f"{timing} {cue.settings}" if cue.settings else timing, cue.text, ""]
    return "\n".join(parts)


# --- TTML ----------------------------------------------------------------------------------------

_XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"
# Clock time ("00:01:02.5", "00:01:02:12" with frames) and offset time ("62.5s", "1500ms", "90f").
_CLOCK = re.compile(r"^(\d+):(\d{2}):(\d{2}(?:\.\d+)?)(?::(\d+(?:\.\d+)?))?$")
_OFFSET = re.compile(r"^(\d+(?:\.\d+)?)(h|m|s|ms|f|t)$")


def _local(name: str) -> str:
    """An element's or attribute's name without its namespace: TTML has had three."""
    return name.rsplit("}", 1)[-1]


def _attr(element: ET.Element, name: str) -> str | None:
    for key, value in element.attrib.items():
        if _local(key) == name and key != _XML_LANG:
            return value
    return None


@dataclass(frozen=True)
class _Rates:
    frame: float = 30.0
    tick: float = 1.0


def _ttml_time(value: str, rates: _Rates) -> float | None:
    value = value.strip()
    if clock := _CLOCK.match(value):
        hours, minutes, seconds, frames = clock.groups()
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds) + float(frames or 0) / rates.frame
    if offset := _OFFSET.match(value):
        number, unit = float(offset[1]), offset[2]
        scale = {"h": 3600, "m": 60, "s": 1, "ms": 0.001, "f": 1 / rates.frame, "t": 1 / rates.tick}
        return number * scale[unit]
    return None


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _ttml_text(element: ET.Element) -> str:
    """A <p>'s text as WebVTT cue text: <br/> a new line, italic and bold spans <i> and <b>."""
    parts = [_escape(element.text or "")]
    for child in element:
        name = _local(child.tag)
        if name == "br":
            parts.append("\n")
        elif name == "span":
            inner = _ttml_text(child)
            if _attr(child, "fontStyle") == "italic":
                inner = f"<i>{inner}</i>"
            if _attr(child, "fontWeight") == "bold":
                inner = f"<b>{inner}</b>"
            parts.append(inner)
        parts.append(_escape(child.tail or ""))
    return "".join(parts)


def _parse_ttml(text: str) -> Parsed:
    """The <p>s of a TTML file, each timed by its begin and end (or dur), counted from its parents' begin."""
    if re.search(r"<!\s*(DOCTYPE|ENTITY)", text, re.IGNORECASE):
        raise ValidationError("TTML-filen må ikke have en DOCTYPE- eller ENTITY-erklæring.")
    try:
        root = ET.fromstring(text)  # noqa: S314  # nosec B314 — no DOCTYPE, see the import
    except ET.ParseError as exc:
        raise ValidationError(f"TTML-filen kan ikke læses som XML (linje {exc.position[0]}).") from exc
    if _local(root.tag) != "tt":
        raise ValidationError("En TTML-fil skal have <tt> som yderste element.")
    try:
        numerator, denominator = (_attr(root, "frameRateMultiplier") or "1 1").split()
        frame_rate = float(_attr(root, "frameRate") or 30) * float(numerator) / float(denominator)
        tick_rate = float(_attr(root, "tickRate") or (frame_rate if _attr(root, "frameRate") else 1))
        if not (frame_rate > 0 and tick_rate > 0):
            raise ValueError(frame_rate, tick_rate)
    except (ValueError, ZeroDivisionError) as exc:
        raise ValidationError("TTML-filens billed- eller tick-rate kan ikke læses.") from exc
    rates = _Rates(frame_rate, tick_rate)
    language = root.get(_XML_LANG, "")
    cues: list[Cue] = []

    def time(element: ET.Element, name: str) -> float | None:
        value = _attr(element, name)
        if value is None:
            return None
        seconds = _ttml_time(value, rates)
        if seconds is None:
            raise ValidationError(
                f"Undertekst nr. {len(cues) + 1} har et tidspunkt, der ikke kan læses: »{value.strip()[:40]}«."
            )
        return seconds

    def walk(element: ET.Element, offset: float) -> None:
        nonlocal language
        for child in element:
            name = _local(child.tag)
            if name in ("head", "metadata", "styling", "layout"):
                continue
            begin = time(child, "begin")
            start = offset + (begin or 0)
            if name != "p":
                if not language and child.get(_XML_LANG):
                    language = child.get(_XML_LANG, "")
                walk(child, start)
                continue
            if begin is None:
                raise ValidationError(
                    f"Undertekst nr. {len(cues) + 1} mangler et begyndelsestidspunkt (begin)."
                )
            end, duration = time(child, "end"), time(child, "dur")
            stop = offset + end if end is not None else start + duration if duration is not None else None
            if stop is None:
                raise ValidationError(
                    f"Undertekst nr. {len(cues) + 1} mangler et sluttidspunkt (end eller dur)."
                )
            if stop <= start:
                raise ValidationError(f"Undertekst nr. {len(cues) + 1} slutter, før den begynder.")
            lines = [line.strip()[:MAX_LINE] for line in _ttml_text(child).split("\n")]
            cues.append(Cue(start, stop, "\n".join(line for line in lines if line)))
            if len(cues) > MAX_CUES:
                raise ValidationError(f"Filen har over {MAX_CUES} undertekster, og det er for mange.")

    walk(root, 0.0)
    _check_cues(cues)
    return Parsed(sorted(cues, key=lambda cue: cue.start), language)


# --- The track's language -------------------------------------------------------------------------

# Two-letter (ISO 639-1) codes and the older three-letter ones, as the upload menu's code.
_CODES = {
    "da": "dan", "en": "eng", "sv": "swe", "nb": "nob", "no": "nob", "nor": "nob", "nn": "nno",
    "is": "isl", "ice": "isl", "fo": "fao", "fi": "fin", "de": "deu", "ger": "deu", "fr": "fra",
    "fre": "fra", "es": "spa", "it": "ita", "nl": "nld", "dut": "nld", "pt": "por", "pl": "pol",
    "ru": "rus", "uk": "ukr", "tr": "tur", "ar": "ara", "zh": "zho", "chi": "zho", "ja": "jpn",
    "ko": "kor", "el": "ell", "gre": "ell", "la": "lat",
}  # fmt: skip


def language_code(tag: str) -> str | None:
    """A language tag as a file gives it ("da", "da-DK", "en_US", "dan") as one of LANGUAGE_NAMES' codes."""
    primary = re.split(r"[-_]", tag.strip().lower(), maxsplit=1)[0]
    code = _CODES.get(primary, primary)
    return code if code in LANGUAGE_NAMES else None


# Common words of each language the text guess knows, none of them common in another of these: what
# tells Danish from Norwegian and Swedish is the few words they write differently.
_WORDS = {
    "dan": "hvad noget nogen meget lige synes måske gør sgu jer hende blive bliver tak lidt mand ud vores "
    "hvornår rigtig rigtigt øjeblik",
    "nob": "hva noe noen mye veldig kanskje gjør takk dere sånn litt mann meg deg seg hei etter nei",
    "swe": "och inte är jag att vad hon honom någon något mycket kanske bara tack också varför hur här där "
    "vill gör",
    "eng": "the and you it that what this have not are with your he she they know just do be can don't "
    "i'm it's yes",
    "deu": "und ist nicht ich das die der sie ein eine mit auf nein wir haben habe sein mir dich mich auch "
    "noch aber wenn zu schon doch",
    "fra": "les et est vous nous pas une des ce c'est qui pour dans avec mais oui moi toi suis ça sur j'ai",
    "spa": "el los las qué por para pero está estoy sí yo muy como lo su eso esto nada aquí tengo puedo",
    "ita": "che di è sono questo cosa sei io ho hai gli della anche bene molto perché dove voglio grazie "
    "ciao lei",
    "nld": "het een niet ik van dat wat zijn maar hij ze jij mij ook nog naar hebben heb wel moet goed nee "
    "waarom",
}
_LANGUAGE_OF_WORD = {word: code for code, words in _WORDS.items() for word in words.split()}
# A guess needs this many telling words, and this many times as many as the runner-up has.
_GUESS_MIN, _GUESS_MARGIN = 8, 3


def guess_language(cues: list[Cue]) -> str | None:
    """The language most of the cues' words are in, when it is clearly one of _WORDS'; else None."""
    words = re.findall(r"[^\W\d_]+(?:'[^\W\d_]+)?", re.sub(r"<[^>]*>", " ", " ".join(c.text for c in cues)))
    counts = Counter(_LANGUAGE_OF_WORD[w] for w in (word.lower() for word in words) if w in _LANGUAGE_OF_WORD)
    ranked = counts.most_common(2)
    if not ranked or ranked[0][1] < _GUESS_MIN:
        return None
    if len(ranked) > 1 and ranked[0][1] < _GUESS_MARGIN * ranked[1][1]:
        return None
    return ranked[0][0]


def detect_language(parsed: Parsed, filename: str) -> tuple[str, str] | None:
    """The track's language code and where it was found ("file", "filename" or "text"), or None."""
    if code := language_code(parsed.language):
        return code, "file"
    # "film.da.srt", "Revy 2024.dan.vtt", "film.en-US.ttml"
    parts = filename.rsplit(".", 2)
    if len(parts) == 3 and (code := language_code(parts[1])) and len(parts[1]) <= 6:
        return code, "filename"
    if code := guess_language(parsed.cues):
        return code, "text"
    return None


@dataclass(frozen=True)
class Upload:
    webvtt: str
    # (code, where it was found) — see detect_language; None when the file gave no clue.
    language: tuple[str, str] | None


def read_upload(upload: Any) -> Upload:  # noqa: ANN401 — an UploadedFile
    """An uploaded subtitle file as WebVTT text, with its language when it can be told. Raises ValidationError."""
    if upload is None:
        raise ValidationError("Vælg en undertekstfil.")
    if upload.size is not None and upload.size > max_bytes():
        raise ValidationError(f"Undertekstfilen må højst fylde {settings.GAHKFLIX_SUBTITLE_MAX_KB} kB.")
    # One byte past the limit is enough to know it is too big, without reading a huge file whole.
    data = upload.read(max_bytes() + 1)
    name = upload.name or ""
    parsed = read(data, name)
    return Upload(webvtt(parsed.cues), detect_language(parsed, name))
