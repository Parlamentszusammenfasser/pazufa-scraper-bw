"""Plenum agendas (Tagesordnungen) from landtag-bw.de → TOPs (GitHub issue #66, DD-070).

The page links the agenda PDF of the next Plenarsitzung only; committee agendas are not
published (DD-064). The file name carries the date and the session number.
"""

import logging
import re
from dataclasses import dataclass
from datetime import date

from bawue.pdf_text import normalize_volltext

logger = logging.getLogger(__name__)

TAGESORDNUNGEN_URL = "https://www.landtag-bw.de/de/aktuelles/tagesordnungen"
_SITE = "https://www.landtag-bw.de"

_AGENDA_LINK_RE = re.compile(r"/resource/blob/[^\"'\s]+/(\d{4}-\d{2}-\d{2})_(\d+)_Plenarsitzung\.pdf")
_MONATE = "Januar|Februar|März|April|Mai|Juni|Juli|August|September|Oktober|November|Dezember"
# "2. Mai 2020" in a wrapped title is a date, not item 2.
_ITEM_START_RE = re.compile(rf"^\s*(\d{{1,3}})\.(?!\s*(?:{_MONATE})\b)(?:\s+(.*))?$")
# "18/........" (not printed yet) has no number and is skipped.
_DRUCKSACHE_RE = re.compile(r"Drucksache\s+(\d+/\d+)")
# A reading of a Gesetzentwurf: only these have a Vorgang (DD-070).
_GESETZENTWURF_TOP_RE = re.compile(r"(?:Erste|Zweite|Dritte) Beratung (?:des|der) Gesetzentw")
# The agenda uses an en dash; pazufa-parser puts the dashed "Drucksache" at the end of the title's last line (#233).
_DRUCKSACHE_LINE_RE = re.compile(r"(?:^|\s)[–-]\s*Drucksache\b")  # noqa: RUF001
# kreuzberg joins a line break but keeps its hyphen ("Untersuchungsaus-schusses", issue #20).
# shortcut: also joins real compounds ("baden-württembergischen"), until pazufa-parser reads the agenda (#233).
_LINEBREAK_HYPHEN_RE = re.compile(r"(?<=[a-zäöüß])-(?=[a-zäöüß])")


@dataclass(frozen=True)
class ParsedTop:
    nummer: int
    titel: str
    # Only for Gesetzentwurf TOPs: other Vorgangstypen are not scraped, so their
    # Dokumente would have no Vorgang in the backend (DD-070).
    drucksachen: tuple[str, ...]


def agenda_links(html: str) -> list[tuple[date, int, str]]:
    """(Sitzungsdatum, Sitzungsnummer, PDF URL) of each Plenarsitzung agenda linked on the page."""
    links: dict[tuple[date, int, str], None] = {}
    for m in _AGENDA_LINK_RE.finditer(html):
        try:
            links[(date.fromisoformat(m.group(1)), int(m.group(2)), _SITE + m.group(0))] = None
        except ValueError:
            logger.warning("Tagesordnung link with an invalid date skipped: %s", m.group(0))
    return list(links)


def parse_tops(text: str) -> list[ParsedTop]:
    """Split the agenda text into numbered items.

    An item starts at a line "N." or "N. <text>" with N the next expected number and no
    month name after it, so a wrapped date like "2. Mai 2020" never starts one. The title runs from the item
    start to its first line with a dashed "Drucksache", else it is the first line: what follows are
    notes and the speaking-time column, and only macOS extraction separates them by a
    blank line.
    """
    items: list[list[str]] = []
    for line in text.splitlines():
        m = _ITEM_START_RE.match(line)
        if m and int(m.group(1)) == len(items) + 1:
            items.append([m.group(2) or ""])
        elif items:
            items[-1].append(line)

    tops = []
    for nummer, lines in enumerate(items, start=1):
        block = "\n".join(lines)
        content = [line.strip() for line in lines if line.strip()]
        end = next((i for i, line in enumerate(content) if _DRUCKSACHE_LINE_RE.search(line)), 0)
        titel = _LINEBREAK_HYPHEN_RE.sub("", normalize_volltext(" ".join(content[: end + 1])))
        drucksachen = tuple(dict.fromkeys(_DRUCKSACHE_RE.findall(block))) if _GESETZENTWURF_TOP_RE.match(titel) else ()
        tops.append(ParsedTop(nummer, titel, drucksachen))
    return tops
