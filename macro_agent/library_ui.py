import json
from io import BytesIO
from threading import Lock

import pypdfium2 as pdfium
from pypdf import PdfReader
from datetime import datetime, timedelta
from pathlib import Path

from html import escape
from itertools import groupby
from urllib.parse import urlsplit
import streamlit as st

from .store import now
from .weekly import BANKS, FJ, MAJOR, RESEARCH_BANKS


_pdf_lock = Lock()  # PDFium requires serialized access across Streamlit sessions.


@st.cache_data(max_entries=48, show_spinner=False)
def render_page(content, number):
    with _pdf_lock, pdfium.PdfDocument(content) as doc:
        page = doc[number - 1]
        bitmap = page.render(scale=min(2, 1600 / max(page.get_size())))
        output = BytesIO()
        bitmap.to_pil().save(output, format="PNG")
        return output.getvalue()


def library(folder, start, end, zone):
    st.subheader("Bank research library")
    st.caption("Research PDFs from all economies")
    scope = st.radio("Publication dates",["Selected week","All archived reports"],horizontal=True)
    reports=[]
    for path in Path(folder).glob("*.pdf"):
        try:
            metadata=json.loads(path.with_suffix(".json").read_text())
            day=datetime.fromisoformat(metadata["published_at"]).astimezone(zone).date()
        except (OSError,KeyError,ValueError):
            continue
        if scope=="All archived reports" or start<=day<=end:
            reports.append((day,metadata["bank"],metadata.get("title",path.stem),path,metadata.get("url")))
    reports.sort(reverse=True)
    if not reports:
        st.info("No archived report for this selection.")
        return
    banks=sorted({r[1] for r in reports})
    search_col, publisher_col = st.columns([2,1])
    query = search_col.text_input("Find a report",placeholder="Title, publisher or date").casefold().split()
    bank = publisher_col.selectbox("Publisher",["All banks",*banks])
    choices = []
    for report in reports:
        day,publisher,title,_,_ = report
        searchable = f"{publisher} {title} {day:%d %B %Y} {day.isoformat()}".casefold()
        if (bank == "All banks" or publisher == bank) and all(term in searchable for term in query):
            choices.append(report)
    if not choices:
        st.info("No reports match these filters. Try a shorter search or choose All archived reports.")
        return
    st.caption(f"{len(choices)} of {len(reports)} reports")
    day,publisher,title,path,url=st.selectbox("Report",choices,
        format_func=lambda r:f"{r[0]:%d %b %Y} · {r[1]} · {r[2]}")
    left,right=st.columns(2)
    content = path.read_bytes()
    left.download_button("Download complete PDF",content,file_name=path.name,mime="application/pdf")
    if url:
        right.link_button("Open publisher PDF",url)
    pages = len(PdfReader(BytesIO(content)).pages)
    with st.container(height=850, key=f"report-reader-{path.stem}", border=True):
        for number in range(1, pages + 1):
            st.image(render_page(content, number), width="stretch",
                     caption=f"{title} · Page {number} of {pages}")


PUBLISHERS = {url: name for name,(url,_) in BANKS.items()}
PUBLISHERS[FJ] = "FinancialJuice"


def headline_rows(stories, zone, *, group_by_day=False, show_currencies=False):
    sections = []
    for day, entries in groupby(stories, key=lambda i: i.published_at.astimezone(zone).date()):
        if group_by_day:
            sections.append(f'<section><h4 class="news-date"><time datetime="{day.isoformat()}">{day:%A, %d %B %Y}</time></h4>')
        for item in entries:
            source = PUBLISHERS.get(item.source) or urlsplit(item.source).hostname or item.source
            title = escape(item.title.removeprefix("FinancialJuice: "))
            url = item.url or ""
            if urlsplit(url).scheme in {"http","https"}:
                title = f'<a href="{escape(url,quote=True)}" target="_blank" rel="noopener noreferrer">{title}</a>'
            stamp = item.published_at.astimezone(zone)
            when = stamp.strftime("%H:%M %Z" if group_by_day else "%d %b · %H:%M %Z")
            meta = [source.removeprefix("www."), when]
            if show_currencies:
                meta.extend(item.currencies)
            sections.append(f'<article class="desk-story"><div class="story-title">{title}</div>'
                            f'<div class="story-meta">{escape(" · ".join(meta))}</div></article>')
        if group_by_day:
            sections.append("</section>")
    rows = "".join(sections)
    if group_by_day:
        rows = f'<div class="news-scroll" role="region" aria-label="Headlines by date" tabindex="0">{rows}</div>'
    st.html(rows)


def catchup(db, records, start, end, zone, currency):
    st.subheader("Weekly news catch-up")
    scope=st.radio("News coverage",["Selected economy","All economies"],horizontal=True)
    scope_records=[i for i in records if start<=i.published_at.astimezone(zone).date()<=end
                   and i.published_at<=now() and (scope=="All economies" or currency in i.currencies)]
    subset=st.selectbox("Show",["Major developments","Central-bank releases","FinancialJuice","All headlines"])
    reviewed={row[0] for row in db.sql("select id from reviewed_news")}
    unread=st.checkbox("Only headlines I haven’t reviewed",value=True)
    hits=[]
    for i in scope_records:
        if i.kind!="news" or (unread and i.id in reviewed):
            continue
        if subset=="Central-bank releases" and i.source not in {v[0] for v in BANKS.values()}:
            continue
        if subset=="FinancialJuice" and i.source!=FJ:
            continue
        if subset=="Major developments" and not MAJOR.search(i.title):
            continue
        hits.append(i)
    hits.sort(key=lambda i:i.published_at,reverse=True)

    if hits:
        headline_rows(hits,zone,group_by_day=True,show_currencies=scope=="All economies")
        chosen=st.multiselect("Mark headlines as reviewed",[i.id for i in hits],
                             format_func={i.id:i.title for i in hits}.get)
        if st.button("Mark reviewed",disabled=not chosen):
            for key in chosen:
                db.sql("insert into reviewed_news(id) values(?) on conflict(id) do nothing",(key,))
            db.db.commit()
            st.rerun()
    else:
        st.info("No matching archived headlines for this week and filter.")
    with st.expander("Feed coverage and last checks"):
        for name in ["FinancialJuice","Forex Factory",*BANKS,*RESEARCH_BANKS]:
            row=db.sql("select checked,latest,error from health where source=?",(name,)).fetchone()
            if not row:
                st.write(f"{name} · Awaiting first sync")
                continue
            stamp=datetime.fromisoformat(row[0]).astimezone(zone)
            status=row[2] or ("Refresh overdue" if now()-stamp>timedelta(hours=1) else "Checked")
            st.write(f"{name} · {status} · {stamp:%d %b %H:%M %Z}")
        st.caption("Rolling feeds can omit stories published before archiving began. The recorded review status is local to this desk.")
