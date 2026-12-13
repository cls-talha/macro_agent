import json
from io import BytesIO
from threading import Lock

import pypdfium2 as pdfium
from pypdf import PdfReader
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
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
    bank=st.selectbox("Publisher",["All banks",*banks])
    choices=[r for r in reports if bank=="All banks" or r[1]==bank]
    st.caption(f"{len(choices)} complete PDFs · all economies")
    day,publisher,title,path,url=st.selectbox("Report",choices,
        format_func=lambda r:f"{r[0]:%d %b %Y} · {r[1]} · {r[2]}")
    left,right=st.columns(2)
    content = path.read_bytes()
    left.download_button("Download complete PDF",content,file_name=path.name,mime="application/pdf")
    if url:
        right.link_button("Open publisher PDF",url)
    pages = len(PdfReader(BytesIO(content)).pages)
    number = st.number_input(f"Page (1–{pages})", min_value=1, max_value=pages,
                             value=1, step=1, key=f"page-{path.name}")
    st.image(render_page(content, number), caption=f"{title} · Page {number} of {pages}")


def catchup(db, records, start, end, zone, currency):
    st.subheader("Weekly news catch-up")
    scope=st.radio("News coverage",["All economies","Selected economy"],horizontal=True)
    scope_records=[i for i in records if start<=i.published_at.astimezone(zone).date()<=end
                   and i.published_at<=now() and (scope=="All economies" or currency in i.currencies)]
    names={url:name for name,(url,_) in BANKS.items()}
    names[FJ]="FinancialJuice"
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
    st.caption("Major developments are selected by headline terms covering policy, inflation, employment, growth and geopolitical disruptions.")
    if hits:
        st.dataframe(pd.DataFrame([{"Local time":i.published_at.astimezone(zone).strftime("%a %d %b %H:%M"),
                      "Source":names.get(i.source,i.source),"Headline":i.title,
                      "Economies":", ".join(i.currencies),"Article":i.url} for i in hits]),
                      hide_index=True,width="stretch",column_config={"Article":st.column_config.LinkColumn(display_text="Read")})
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
