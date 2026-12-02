"""Subtitle files an editor uploads for a video: SRT or WebVTT, read and written out again as WebVTT.

What the player gets is never the file as uploaded but the cues read from it, in a WebVTT file this
module writes: a start, an end and lines of text each. A file that is not one of the two, is too big,
is not text, has no cue or has a cue whose times make no sense is refused with a Danish message
(ValidationError) that says which. Cue text is kept as written — <i> and <b> included — since the
player draws it with getCueAsHTML, which keeps those few tags and runs nothing.
"""

import re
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


# The kinds accepted, by file name ending.
SUFFIXES = (".srt", ".vtt")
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
        raise ValidationError("Filen er ikke en tekstfil. Vælg en SRT- eller WebVTT-fil.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def parse(data: bytes, filename: str) -> list[Cue]:
    """The cues of an uploaded SRT or WebVTT file. Raises ValidationError."""
    suffix = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if suffix not in SUFFIXES:
        raise ValidationError("Kun SRT- og WebVTT-filer (.srt og .vtt) kan bruges som undertekster.")
    if len(data) > max_bytes():
        raise ValidationError(f"Undertekstfilen må højst fylde {settings.GAHKFLIX_SUBTITLE_MAX_KB} kB.")
    text = _decode(data)
    blocks = [block for block in re.split(r"\n[ \t]*\n", text.strip("\n")) if block.strip()]
    if suffix == ".vtt":
        if not blocks or not re.match(r"WEBVTT(?:[ \t]|$)", blocks[0]):
            raise ValidationError("En WebVTT-fil skal begynde med linjen »WEBVTT«.")
        _header, *rest = blocks[0].split("\n")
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
    if not cues:
        raise ValidationError(
            "Filen indeholder ingen undertekster. Tjek, at det er en SRT- eller WebVTT-fil."
        )
    return cues


def webvtt(cues: list[Cue]) -> str:
    """The cues as a WebVTT file, the format a browser's player reads."""
    parts = ["WEBVTT", ""]
    for cue in cues:
        timing = f"{_stamp(cue.start)} --> {_stamp(cue.end)}"
        parts += [f"{timing} {cue.settings}" if cue.settings else timing, cue.text, ""]
    return "\n".join(parts)


def read_upload(upload: Any) -> str:  # noqa: ANN401 — an UploadedFile
    """An uploaded subtitle file as WebVTT text. Raises ValidationError."""
    if upload is None:
        raise ValidationError("Vælg en undertekstfil.")
    if upload.size is not None and upload.size > max_bytes():
        raise ValidationError(f"Undertekstfilen må højst fylde {settings.GAHKFLIX_SUBTITLE_MAX_KB} kB.")
    # One byte past the limit is enough to know it is too big, without reading a huge file whole.
    data = upload.read(max_bytes() + 1)
    return webvtt(parse(data, upload.name or ""))
