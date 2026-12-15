"""Recover one dated monetary policy Q&A from RBNZ's multi-conference page."""
import os
import re
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

from .collectors import uid
from .evidence import Item
from .refresh_log import activity
from .releases import download
from .store import INJECTION, now

BANK = "Reserve Bank of New Zealand"
URL = "https://www.rbnz.govt.nz/news-and-events/media-conferences"
SOURCE = BANK + " press conference"


def parse(text, meeting, indexed=False):
    # The page includes earlier OCR meetings and financial stability conferences.
    lines = [line.strip().lstrip("#").strip() for line in text.splitlines() if line.strip()]
    start = next((i for i, line in enumerate(lines) if line.casefold() == "monetary policy statement"), None)
    if start is None:
        raise ValueError("RBNZ policy conference section unavailable")
    section = lines[start + 1:]
    intro = next((i for i, line in enumerate(section) if line.lower().startswith("introductory statement")), None)
    if intro is None or str(meeting.year) not in section[:intro]:
        raise ValueError("RBNZ transcript year could not be matched to the policy meeting")
    end = next((i for i in range(intro + 1, len(section))
                if section[i].lower().startswith(("introductory statement", "financial stability report"))
                or section[i].isdigit() and len(section[i]) == 4), len(section))
    if indexed and end == len(section) and len(text) >= 150000:
        raise ValueError("Indexed RBNZ response ended before a transcript boundary")
    body = "\n\n".join(section[intro:end])
    if not re.search(rf"\b{meeting:%B}\s+(?:monetary policy (?:statement|review)|MPS|MPR)\b",
                     body[:1800], re.I):
        raise ValueError("RBNZ transcript opening does not match the latest policy meeting")
    if not re.search(r"\bMedia questions\b", body, re.I) or not re.search(r"(?im)^Media:", body):
        raise ValueError("RBNZ has not supplied a verifiable Q&A for this meeting")
    if INJECTION.search(body):
        raise ValueError("Unusable conference text")
    # Use the page's publication/update date, never the fetch date, for historical cutoffs.
    update = re.search(r"Last updated:\s*(\d{1,2} [A-Za-z]+ \d{4})", "\n".join(lines[:start]), re.I)
    if not update:
        raise ValueError("RBNZ transcript publication date unavailable")
    published = datetime.strptime(update[1], "%d %B %Y").replace(tzinfo=meeting.tzinfo)
    if published.date() < meeting.date() or published > now():
        raise ValueError("Invalid RBNZ transcript publication date")
    title = f"Monetary policy media conference · {meeting:%d %b %Y} · official transcript"
    return Item(id=uid(SOURCE, URL, meeting.date().isoformat()), source=SOURCE,
                kind="research", currencies=["NZD"], title=title + (" (indexed copy)" if indexed else ""),
                published_at=published, url=URL, body=body)


def indexed_copy(key, meeting):
    response = requests.post("https://api.exa.ai/contents", headers={"x-api-key": key},
                             json={"urls": [URL], "text": {"maxCharacters": 150000}}, timeout=(5, 35))
    response.raise_for_status()
    for row in response.json().get("results", []):
        if (row.get("url") or "").rstrip("/") in (URL, URL.replace("/news-", "/en/news-")):
            return [parse(row.get("text") or "", meeting, indexed=True)]
    raise ValueError("Exa returned no indexed copy of the official RBNZ conference page")


def collect(db, config):
    from .weekly import RBNZ, cached_lookup
    records = list(db.records())
    decision = next((i for i in records if i.source == RBNZ and
                     re.match(r"(?:Monetary Policy (?:Statement|Review)\b|OCR (?:held|increased|reduced|raised|lowered)\b)", i.title, re.I)), None)
    if decision is None:
        raise ValueError("No dated RBNZ policy decision available to identify the conference")
    meeting = decision.published_at.astimezone(ZoneInfo("Pacific/Auckland"))
    expected = uid(SOURCE, URL, meeting.date().isoformat())
    if any(i.id == expected and i.source == SOURCE for i in records):
        activity("SKIP", f"RBNZ · verified transcript already archived for {meeting:%d %b %Y}")
        return
    try:
        page = BeautifulSoup(download(URL, "www.rbnz.govt.nz"), "html.parser")
        text = (page.select_one("main") or page).get_text("\n", strip=True)
        result = parse(text, meeting)
    except (requests.RequestException, ValueError) as exc:
        key = os.getenv("EXA_API_KEY")
        if not key:
            raise ValueError("RBNZ transcript unavailable directly; configure EXA_API_KEY for the indexed copy") from exc
        activity("CHECK", "RBNZ · checking cached official conference transcript via Exa")
        results = cached_lookup("NZD-conference", config, db, lambda: indexed_copy(key, meeting))
        result = next((i for i in results if i.id == expected and i.source == SOURCE and i.url == URL), None)
        if result is None:
            raise ValueError("Cached RBNZ transcript is for a previous meeting; waiting for next lookup")
    yield result
