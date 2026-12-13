from html import escape
from urllib.parse import urlsplit
from collections import defaultdict
from contextlib import closing
from datetime import datetime, time, timedelta
from pathlib import Path
import tomllib
import os
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st
from dotenv import load_dotenv

from macro_agent.analysis import report_day
from macro_agent.answer_ui import ask
from macro_agent.weekly import refresh_sources
from macro_agent.trace_ui import trace_panel
from macro_agent.library_ui import catchup, library
from macro_agent.store import Store, now

ECONOMIES = {"USD": "United States", "EUR": "Euro area", "JPY": "Japan", "GBP": "United Kingdom",
             "CAD": "Canada", "CHF": "Switzerland", "AUD": "Australia", "NZD": "New Zealand"}
CATEGORIES = {"calendar": "Economic calendar", "cot": "COT positioning", "lf_delta": "LF delta",
              "news": "News", "research": "Bank research"}


def day(item, zone):
    return report_day(item) if item.report_date else item.published_at.astimezone(zone).date()


def rows(items, zone):
    return [{"Date": day(i, zone), "Record": i.title, "Source": i.source,
             "Page": i.page, "Link": i.url} for i in items]


def grid(records):
    st.dataframe(pd.DataFrame(records), hide_index=True, width="stretch",
                 column_config={"Link": st.column_config.LinkColumn(display_text="Open source")})


def dashboard(db, hosted=False):
    config = tomllib.loads(Path("desk.toml").read_text())
    zone = ZoneInfo(config["timezone"])
    current = now().astimezone(zone)
    today = current.date()
    this_week = today - timedelta(days=today.weekday())
    st.sidebar.markdown('<div class="desk-brand"><span>MD</span> Macro desk</div>', unsafe_allow_html=True)
    currency = st.sidebar.selectbox("Economy", ECONOMIES, format_func=lambda c: f"{ECONOMIES[c]} · {c}")
    period_choice = st.sidebar.radio("Period", ["This week","Previous week","Choose date"])
    date_input = today if period_choice=="This week" else today - timedelta(days=7)
    if period_choice=="Choose date":
        date_input = st.sidebar.date_input("Week containing", value=today, max_value=today)
    start = date_input - timedelta(days=date_input.weekday())
    end = start + timedelta(days=6)
    cutoff = min(current, datetime.combine(end, time.max, zone))
    st.sidebar.caption(f"Week of {start:%d %b %Y} · {zone.key}")
    if st.sidebar.button("Refresh all sources"):
        with st.sidebar.status("Fetching latest data…") as status:
            failures = refresh_sources(db, config, include_desk=True,
                                       progress=lambda message: status.update(label=message))
            if failures:
                status.update(label="Refresh finished with gaps", state="error", expanded=True)
                status.write("Unavailable: " + ", ".join(failures))
            else:
                status.update(label="All configured sources refreshed", state="complete")
        current = now().astimezone(zone)
        cutoff = min(current, datetime.combine(end, time.max, zone))
    records = list(db.records(current, upcoming_days=7))
    if hosted and not records:
        st.info("Select Refresh all sources to populate this deployment.")
    items = [i for i in records if currency in i.currencies and day(i, zone) is not None]
    items.sort(key=lambda i: (day(i, zone), i.published_at), reverse=True)
    week = [i for i in items if start <= day(i, zone) <= end]
    groups = defaultdict(list)
    for i in week:
        groups[i.kind].append(i)
    late = [i for i in week if i.received_at > cutoff]
    pending = [i for i in groups["calendar"] if i.published_at <= cutoff and i.actual is None]
    alerts = dict(db.sql("select item_id,sent from alerts"))
    missed_alerts = [i for i in groups["news"] if i.id in alerts and
                     (not alerts[i.id] or datetime.fromisoformat(alerts[i.id]) > cutoff)]
    status = "Week in progress" if start == this_week else "Completed week"
    st.markdown(f'<header class="desk-hero"><div><div class="ticker">{currency}</div>'
                f'<h1>{ECONOMIES[currency]}</h1></div><div><div class="dates">'
                f'{start:%d %b} – {end:%d %b %Y}</div><div class="status">{status}</div></div></header>',
                unsafe_allow_html=True)
    counts = {"Scheduled releases": len(groups["calendar"]),
              "Positioning updates":len(groups["cot"])+len(groups["lf_delta"]),
              "News stories":len(groups["news"]),
              "Bank reports":len({(i.source,i.title,i.published_at) for i in groups["research"]})}
    cells = "".join(f'<div class="kpi-cell"><span>{label}</span><b>{count}</b></div>'
                    for label,count in counts.items())
    st.markdown(f'<div class="kpi-strip">{cells}</div>',unsafe_allow_html=True)
    overview, headlines, research_tab, coverage, sources, analysis, traces_tab = st.tabs(
        ["Economy data","News catch-up","Full research PDFs","Weekly gaps","Sources","Briefs & questions","Traces"])
    with headlines:
        catchup(db,records,start,end,zone,currency)
    with research_tab:
        library(config["research_dir"],start,end,zone)
    with overview:
        chart, stories = st.columns([3,2],gap="medium")
        with chart.container(border=True):
            st.subheader("Leveraged-fund positioning")
            history = [i for i in items if i.source=="cot_leveraged_funds_breakdown"
                       and day(i,zone)<=end and "net_positions" in i.facts()]
            if history:
                latest = history[0]
                facts = latest.facts()
                st.metric("Latest net position · contracts", f"{int(float(facts['net_positions'])):,}")
                st.caption(f"Report date {day(latest,zone):%d %b %Y} · Supabase COT leveraged funds")
                series = pd.DataFrame([{"Report date":day(i,zone),"Net contracts":float(i.facts()["net_positions"])}
                                       for i in reversed(history[:26])])
                st.line_chart(series,x="Report date",y="Net contracts",color="#12685c",height=240)
            else:
                st.info("No leveraged-fund position is available through this week.")
        with stories.container(border=True):
            st.subheader("Latest headlines")
            if not groups["news"]:
                st.caption("No archived headlines for this economy this week.")
            for story in groups["news"][:4]:
                url = story.url or ""
                source = urlsplit(url).hostname or story.source
                title = escape(story.title.removeprefix("FinancialJuice: "))
                if urlsplit(url).scheme in {"http","https"}:
                    title = f'<a href="{escape(url,quote=True)}" target="_blank" rel="noopener">{title}</a>'
                stamp = story.published_at.astimezone(zone)
                st.markdown(f'<article class="desk-story"><small>{stamp:%d %b · %H:%M} · '
                            f'{escape(source.removeprefix("www."))}</small>{title}</article>',unsafe_allow_html=True)
        st.subheader("Positioning details")
        for source in ["cot_current_week_overview","cot_leveraged_funds_breakdown","cot_detailed_breakdown","commodity_cot"]:
            latest = next((i for i in items if i.source==source and day(i,zone)<=end),None)
            if latest:
                with st.expander(f"{source.replace('_',' ')} · {day(latest,zone):%d %b %Y}"):
                    grid([{"Field":k,"Value":v} for k,v in latest.facts().items()])
        st.subheader("Economic releases")
        if groups["calendar"]:
            grid([dict(r,Actual=i.actual, Forecast=i.forecast, Previous=i.previous,
                       Surprise=i.facts().get("surprise"),Unit=i.unit)
                  for r,i in zip(rows(groups["calendar"],zone),groups["calendar"])])
        else:
            st.caption("No calendar entries recorded for this economy this week.")
    with coverage:
        st.subheader("What the desk missed")
        st.caption("Based on records currently in the desk. Positioning uses the report week. Other sources use the publication or scheduled release week.")
        for label,subset in [("Past releases missing actual values",pending),
                             ("High-impact stories without a recorded push by cutoff",missed_alerts),
                             ("Records first received after week close",late)]:
            with st.expander(f"{label} · {len(subset)}", expanded=bool(subset)):
                if subset:
                    grid([dict(r,Received=i.received_at.astimezone(zone).strftime("%Y-%m-%d %H:%M"))
                          for r,i in zip(rows(subset,zone),subset)])
                else:
                    st.caption("No matching records.")
        st.subheader("Coverage by source type")
        grid([{"Source type":label,"Records":len(groups[key]),
               "Coverage":"Recorded" if groups[key] else "No records in selected week"}
              for key,label in CATEGORIES.items()])
        st.caption("An empty source type can reflect a quiet week or an unconnected feed. Actual missed market events require labelled historical data.")
    with sources:
        kind = st.selectbox("Source type",list(CATEGORIES),format_func=CATEGORIES.get)
        if groups[kind]:
            grid(rows(groups[kind],zone))
            selected = st.selectbox("Inspect record", groups[kind],format_func=lambda i:
                                    f"{i.title} · {i.id[:8]}")
            st.text(selected.body or selected.title)
            st.json(selected.facts(),expanded=True)
        else:
            st.info("No matching records for the selected week.")
    with analysis:
        period = st.radio("Saved brief",["weekly","daily"],horizontal=True)
        reports = [(slot,content) for slot,content in db.sql(
            "select slot,content from briefs where slot like ? order by slot desc",(f"% {currency} {period}",))
                   if start.isoformat()<=slot[:10]<=end.isoformat()]
        if reports:
            for slot,content in reports:
                with st.expander(slot,expanded=len(reports)==1):
                    st.markdown(content)
        else:
            st.caption("No saved brief for this economy and week.")
        profiles = list(tomllib.loads(Path("providers.toml").read_text()))
        if hosted and not os.getenv("LOCAL_MODEL_URL"):
            profiles.remove("local")
        default = "api" if hosted and ("OPENAI_API_KEY" in os.environ or "local" not in profiles) else profiles[0]
        if hosted and os.getenv("GEMINI_API_KEY") and not os.getenv("OPENAI_API_KEY"):
            default = "gemini"
        provider = st.selectbox("Model provider",profiles,index=profiles.index(default))
        with st.expander("Memory, routing and cost controls"):
            analyst=st.selectbox("Analyst model provider",["Same as answer provider",*profiles])
            limit=st.select_slider("Maximum output tokens per model call",[256,512,768,1024,2048],value=768)
            remember=st.checkbox("Use recent conversation for follow-up questions",value=True)
            reuse=st.checkbox("Reuse verified answers when evidence is unchanged",value=True)
            session=st.session_state.setdefault("desk_conversations",{}).setdefault(
                (currency,start.isoformat()),{"history":[],"cache":{}})
            if st.button("Clear this conversation and cache"):
                session["history"].clear()
                session["cache"].clear()
            for prior,reply in session["history"]:
                st.write(prior)
                st.caption(reply)
        question = st.text_input("Ask about this economy")
        if st.button("Run analysis"):
            try:
                ask(db,currency,question or "Summarize developments and conflicts.",provider,cutoff,
                    analyst=provider if analyst=="Same as answer provider" else analyst,
                    history=session["history"] if remember else None,cache=session["cache"] if reuse else None,max_tokens=limit)
            except (RuntimeError,ValueError,OSError) as exc:
                st.error(str(exc))

    with traces_tab:
        trace_panel()


def main(hosted=False):
    st.set_page_config(page_title="Macro desk",layout="wide")
    st.html(Path(__file__).with_name("desk.css"))
    if not hosted:
        load_dotenv(".env")
    store = Store()
    with closing(store.db):
        if hosted and store.pg:
            config = tomllib.loads(Path("desk.toml").read_text())
            from macro_agent.weekly import restore_pdfs
            restore_pdfs(store,Path(config["research_dir"]))
        dashboard(store, hosted)


if __name__ == "__main__":
    main()
