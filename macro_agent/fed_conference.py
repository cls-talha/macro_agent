"""Collect the latest published FOMC conference transcript and retain page citations."""
import re
from datetime import datetime
from io import BytesIO
from zoneinfo import ZoneInfo

from pypdf import PdfReader

from .collectors import uid
from .evidence import Item
from .store import now

SOURCE = "Federal Reserve press conference"
ROOT = "https://www.federalreserve.gov"


def collect():
    from .weekly import Links, fetch
    days = set()
    for link in Links(fetch(ROOT + "/monetarypolicy/fomccalendars.htm")).links:
        match = re.fullmatch(r"/monetarypolicy/fomcpresconf(\d{8})\.htm", link.get("href", ""))
        if match and match[1] <= now().strftime("%Y%m%d"):
            days.add(match[1])
    if not days:
        raise ValueError("No dated Fed conference found")
    day = max(days)
    path = f"/mediacenter/files/FOMCpresconf{day}.pdf"
    page_links = Links(fetch(ROOT + f"/monetarypolicy/fomcpresconf{day}.htm")).links
    if not any(link.get("href") in (path, ROOT + path) for link in page_links):
        raise ValueError(f"Fed transcript pending for {day}")
    stamp = datetime.strptime(day, "%Y%m%d").replace(hour=14, minute=30, tzinfo=ZoneInfo("America/New_York"))
    for n,page in enumerate(PdfReader(BytesIO(fetch(ROOT + path))).pages, 1):
        body = page.extract_text() or ""
        if not body.strip():
            raise ValueError(f"Unreadable Fed transcript page {n}")
        yield Item(id=uid(SOURCE,day,n),source=SOURCE,kind="research",currencies=["USD"],
                   published_at=stamp,title=f"FOMC press conference · {stamp:%B %d, %Y}",
                   url=f"{ROOT}{path}#page={n}", page=n, body=body)


def overview_requested(question, currency):
    return (re.search(r"press\s+conference|presser",question,re.I)
            and (re.search(r"\b(fed|fomc|federal reserve)\b",question,re.I) or currency=="USD")
            and re.search(r"all points|list|summari[sz]e|summary|key points|overview",question,re.I))


def show_overview(db,end):
    import streamlit as st
    pages = [i for i in db.records(end) if i.source == SOURCE]
    if not pages:
        st.info("No Fed conference transcript was archived by the selected cutoff.")
        return
    latest = max(i.published_at for i in pages)
    pages = sorted((i for i in pages if i.published_at == latest),key=lambda i:i.page)
    st.subheader(pages[0].title)
    from pathlib import Path
    notes = Path(__file__).with_name("conference_notes") / f"{latest:%Y%m%d}.md"
    if notes.is_file():
        st.markdown(notes.read_text())
    else:
        from .bank_conferences import highlights
        for label, text, url in highlights(pages):
            st.markdown(f"- **{label}** · {text} [Source]({url})")
    st.markdown(f"[Read the official transcript]({pages[0].url})")
    from .bank_conferences import transcript_view
    transcript_view(pages)
