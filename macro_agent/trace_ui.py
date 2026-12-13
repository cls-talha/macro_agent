from datetime import datetime
import json

import pandas as pd
import streamlit as st

from .tracing import directory, read_events


def trace_panel():
    st.subheader("Agent traces")
    live = st.toggle("Live updates", key="trace_live", value=False)

    @st.fragment(run_every="2s" if live else None)
    def timeline():
        files=sorted(directory().glob("*.jsonl"),reverse=True)[:100]
        if not files:
            st.info("Run a question or generate a brief to record the first trace.")
            return
        path=st.selectbox("Recent runs",files,format_func=lambda p:p.stem)
        events=read_events(path)
        if not events:
            return
        start,last=events[0],events[-1]
        status=last.get("status") if last["event"]=="run.end" else "No completion recorded"
        st.caption(f"{start['currency']} · {start['provider']} · {start['entry']} · {status} · "
                   f"{datetime.fromisoformat(start['time']):%Y-%m-%d %H:%M:%S UTC}")
        route=next((e for e in events if e["event"]=="route"),None)
        if route:
            st.caption(f"Analysts: {route['analyst']} · Synthesis: {route['synthesis']} · "
                       f"Limit: {route['max_output_tokens_per_call']} output tokens/call · "
                       f"Prior turns: {route['memory_turns']} · Cache hit: {route['cache_hit']}")
        spans={}
        evidence=[]
        for e in events:
            if e["event"]=="span.start":
                parent=spans.get(e.get("parent"),{}).get("Stage")
                spans[e["span"]]={"Stage":e["stage"],"Parent":parent,"Start (ms)":e["elapsed_ms"],
                                  "Status":"Started"}
            elif e["event"]=="span.end":
                row=spans[e["span"]]
                row.update({"Status":e["status"],"Duration (ms)":e["duration_ms"]})
                for key in ("attempt","reason","findings","conflicts","input_tokens","output_tokens","error_type"):
                    if key in e:
                        row[key.replace("_"," ").title()]=e[key]
                evidence=e.get("evidence",evidence)
            elif e["event"]=="first_token":
                row=spans[e["span"]]
                row["First token (ms)"]=e["elapsed_ms"]-row["Start (ms)"]
        if spans:
            st.dataframe(pd.DataFrame(spans.values()),hide_index=True,width="stretch")
        if evidence:
            with st.expander(f"Retrieved evidence ({len(evidence)})"):
                st.dataframe(pd.DataFrame(evidence),hide_index=True,width="stretch")
        st.download_button("Download trace",json.dumps(events,indent=2),file_name=path.stem+".json",mime="application/json")
    timeline()
