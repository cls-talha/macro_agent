from collections import defaultdict, deque
from contextlib import closing
from datetime import datetime, time, timedelta
from pathlib import Path
import json
import tomllib
import os
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st
from dotenv import load_dotenv

from macro_agent.analysis import report_day
from macro_agent.answer_ui import ask, show_previous
from macro_agent.weekly import BANKS, refresh_sources
from macro_agent.trace_ui import trace_panel
from macro_agent.library_ui import catchup, headline_rows, library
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


STAGE_ICONS = {"CHECK": "🔎", "FETCH": "🔵", "INDEX": "🟣", "SAVED": "🟢", "DONE": "✅",
               "SKIP": "⚪", "WAIT": "🕒", "WARN": "🟠", "ERROR": "🔴"}


def event_line(event, zone):
    stamp = datetime.fromisoformat(event["time"]).astimezone(zone)
    return f"{stamp:%H:%M:%S}  {STAGE_ICONS[event['stage']]} {event['stage']}  {event['message']}"


def refresh_activity(db, zone):
    with st.sidebar.popover("Refresh activity", icon=":material/history:"):
        st.button("Reload log", key="reload_refresh_log")
        rows = db.sql("select origin, updated, events from refresh_activity order by updated desc").fetchall()
        if not rows:
            st.caption("Activity appears when the first collection starts.")
        for origin, updated, payload in rows:
            stamp = datetime.fromisoformat(updated).astimezone(zone)
            st.markdown(f"**{origin.capitalize()} refresh**")
            st.caption(f"Last update {stamp:%d %b %Y · %H:%M:%S %Z} · newest first")
            with st.container(height=270):
                st.text("\n".join(event_line(e, zone) for e in reversed(json.loads(payload))))


def dashboard(db, hosted=False):
    config = tomllib.loads(Path("desk.toml").read_text())
    zone = ZoneInfo(config["timezone"])
    current = now().astimezone(zone)
    today = current.date()
    this_week = today - timedelta(days=today.weekday())
    st.sidebar.html('<div class="desk-brand"><span class="desk-mark" aria-hidden="true">'
                    '<i></i><i></i><i></i></span>Macro desk</div>')
    currency = st.radio("Economy", list(ECONOMIES), horizontal=True, key="desk_economy",
                        label_visibility="collapsed", width="stretch")
    period_choice = st.sidebar.radio("Reporting period", ["This week", "Previous week", "Choose date"], key="desk_period")
    date_input = today if period_choice=="This week" else today - timedelta(days=7)
    if period_choice=="Choose date":
        date_input = st.sidebar.date_input("Week containing", value=today, max_value=today)
    start = date_input - timedelta(days=date_input.weekday())
    end = start + timedelta(days=6)
    cutoff = min(current, datetime.combine(end, time.max, zone))
    st.sidebar.caption(f"Week of {start:%d %b %Y} · {zone.key}")
    if st.sidebar.button("Refresh all sources", icon=":material/refresh:", width="stretch"):
        folder = Path(config["research_dir"])
        before = {path.name for path in folder.glob("*.pdf")}
        with st.sidebar.status("Fetching latest data…") as status:
            recent = deque(maxlen=8)
            live = status.empty()
            def show_step(event):
                recent.appendleft(event_line(event, zone))
                live.text("\n".join(recent))
            failures = refresh_sources(db, config, include_desk=True, origin="dashboard", on_event=show_step)
            if failures:
                status.update(label="Refresh finished with gaps", state="error", expanded=True)
                status.write("Unavailable: " + ", ".join(failures))
            else:
                status.update(label="All configured sources refreshed", state="complete")
        added = sum(path.name not in before for path in folder.glob("*.pdf"))
        st.sidebar.caption(f"Research PDFs added to the library: {added}")
        current = now().astimezone(zone)
        cutoff = min(current, datetime.combine(end, time.max, zone))
    refresh_activity(db, zone)
    records = list(db.records(current, upcoming_days=7))
    bank = next(name for name,(_,code) in BANKS.items() if code == currency)
    health = db.sql("select checked,error from health where source=?", (bank,)).fetchone()
    publication = next((i for i in records if i.source == BANKS[bank][0]), None)
    source_status = st.sidebar.container(key="desk_source_status")
    source_status.markdown(f"**{bank}**")
    if health:
        checked = datetime.fromisoformat(health[0]).astimezone(zone)
        state = "Source unavailable" if health[1] else "Checked"
        source_status.caption(f"{state} · {checked:%d %b %H:%M %Z}")
    else:
        source_status.caption("Awaiting first source check")
    source_status.caption(f"Latest archived release · {publication.published_at:%d %b %Y}" if publication
                       else "No archived release")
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
    st.html(f'<div class="desk-heading"><h1>{ECONOMIES[currency]} '
            f'<span class="currency-code">{currency}</span></h1>'
            f'<div class="desk-period"><strong>{start:%d %b} – {end:%d %b %Y}</strong>'
            f'<span>{status}</span></div></div>')
    counts = {"Scheduled releases": len(groups["calendar"]),
              "Positioning updates":len(groups["cot"])+len(groups["lf_delta"]),
              "News stories":len(groups["news"]),
              "Bank reports":len({(i.source,i.title,i.published_at) for i in groups["research"]})}
    overview, headlines, research_tab, analysis = st.tabs(["Overview", "News", "Research", "Ask"])
    with headlines:
        news_view = st.radio("News view", ["Headlines", "Coverage gaps"], horizontal=True,
                             key="desk_news_view", label_visibility="collapsed")
        if news_view == "Headlines":
            catchup(db,records,start,end,zone,currency)
    with research_tab:
        research_view = st.radio("Research view", ["Bank PDFs", "Source records"], horizontal=True,
                                 key="desk_research_view", label_visibility="collapsed")
        if research_view == "Bank PDFs":
            library(config["research_dir"],start,end,zone)
    with overview:
        st.html('<dl class="desk-totals">' + "".join(
            f'<div><dt>{label}</dt><dd>{value:,}</dd></div>' for label, value in counts.items()
        ) + '</dl>')
        chart, stories = st.columns([3,2],gap="medium")
        with chart.container(border=True, key="desk_positioning"):
            st.subheader("Leveraged-fund positioning", anchor=False)
            history = [i for i in items if i.source=="cot_leveraged_funds_breakdown"
                       and day(i,zone)<=end and "net_positions" in i.facts()]
            if history:
                latest = history[0]
                facts = latest.facts()
                st.metric("Latest net position · contracts", f"{int(float(facts['net_positions'])):,}")
                st.caption(f"Report date {day(latest,zone):%d %b %Y} · Supabase COT leveraged funds")
                series = pd.DataFrame([{"Report date":day(i,zone),"Net contracts":float(i.facts()["net_positions"])}
                                       for i in reversed(history[:26])])
                st.line_chart(series,x="Report date",y="Net contracts",color=st.get_option("theme.chartCategoricalColors")[0],height=240)
            else:
                st.info("No leveraged-fund position is available through this week.")
        with stories.container(border=True, key="desk_headlines"):
            st.subheader("Latest headlines", anchor=False)
            if not groups["news"]:
                st.caption("No archived headlines for this economy this week.")
            else:
                headline_rows(groups["news"][:4],zone)
        st.subheader("Positioning details")
        for source, title in [("cot_current_week_overview", "Weekly COT overview"),
                              ("cot_leveraged_funds_breakdown", "Leveraged funds"),
                              ("cot_detailed_breakdown", "Detailed COT breakdown"),
                              ("commodity_cot", "Commodity positioning")]:
            latest = next((i for i in items if i.source==source and day(i,zone)<=end),None)
            if latest:
                with st.expander(f"{title} · {day(latest,zone):%d %b %Y}"):
                    grid([{"Field":k,"Value":v} for k,v in latest.facts().items()])
        st.subheader("Economic releases")
        if groups["calendar"]:
            grid([dict(r,Actual=i.actual, Forecast=i.forecast, Previous=i.previous,
                       Surprise=i.facts().get("surprise"),Unit=i.unit)
                  for r,i in zip(rows(groups["calendar"],zone),groups["calendar"])])
        else:
            st.caption("No calendar entries recorded for this economy this week.")
    if news_view == "Coverage gaps":
        with headlines:
            st.caption(f"{ECONOMIES[currency]} · {start:%d %b} – {end:%d %b %Y}")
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

    if research_view == "Source records":
        with research_tab:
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
        question = st.text_input("Ask about this economy", placeholder="What changed in the latest policy decision?")
        profiles = list(tomllib.loads(Path("providers.toml").read_text()))
        if hosted and not os.getenv("LOCAL_MODEL_URL"):
            profiles.remove("local")
        default = "api" if hosted and ("OPENAI_API_KEY" in os.environ or "local" not in profiles) else profiles[0]
        if hosted and os.getenv("GEMINI_API_KEY") and not os.getenv("OPENAI_API_KEY"):
            default = "gemini"
        model_col, action_col = st.columns([2,1],vertical_alignment="bottom")
        provider = model_col.selectbox("Model provider",profiles,index=profiles.index(default))
        run = action_col.button("Run analysis",type="primary")
        answer = st.container()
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
                session.pop("last_answer",None)
            for prior,reply in session["history"]:
                st.write(prior)
                st.caption(reply)
        if run:
            try:
                with answer:
                    submitted = question.strip() or "Summarize developments and conflicts."
                    result = ask(db,currency,submitted,provider,cutoff,
                                 analyst=provider if analyst=="Same as answer provider" else analyst,
                                 history=session["history"] if remember else None,
                                 cache=session["cache"] if reuse else None,max_tokens=limit)
                    session["last_answer"] = (submitted,cutoff,result)
            except (RuntimeError,ValueError,OSError) as exc:
                answer.error(str(exc))
        elif "last_answer" in session:
            with answer:
                show_previous(db,currency,session["last_answer"])

        period = st.radio("Saved brief",["weekly","daily"],horizontal=True)
        reports = [(slot,content) for slot,content in db.sql(
            "select slot,content from briefs where slot like ? order by slot desc",(f"% {currency} {period}",))
                   if start.isoformat()<=slot[:10]<=end.isoformat()]
        if reports:
            for slot,content in reports:
                with st.expander(slot,expanded=False):
                    st.markdown(content)
        else:
            st.caption("No saved brief for this economy and week.")

    with analysis.expander("Agent traces"):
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
