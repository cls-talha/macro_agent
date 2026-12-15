import hashlib
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import streamlit as st

from .analysis import select
from .graph import Brief, build_graph
from .tracing import event as trace_event, run as trace_run
from langsmith import tracing_context
from .provider import load_model


def prose(answer, sources):
    paragraphs = []
    for section in ("findings","conflicts"):
        lines = []
        for claim in answer.get(section, []) if isinstance(answer.get(section),list) else []:
            if not isinstance(claim,dict) or not isinstance(claim.get("text"),str):
                continue
            text = claim["text"].strip()
            if not text:
                continue
            refs = claim.get("ids",[])
            citations = []
            for key in dict.fromkeys(x for x in refs if isinstance(x,str)) if isinstance(refs,list) else ():
                item = sources.get(key)
                if item is None:
                    continue
                publisher = urlsplit(item.source).hostname or item.source
                label = f"{publisher} · {item.published_at:%d %b}"
                if item.page:
                    label += f" · p. {item.page}"
                if item.url and urlsplit(item.url).scheme in ("http","https"):
                    citations.append(f"[{label}](<{item.url}>)")
                else:
                    citations.append(f"{label} (source {key[1:]})")
            lines.append(" ".join([text,*citations]))
        if section == "conflicts" and lines:
            paragraphs.append("**Where the evidence differs**")
        paragraphs.extend(lines)
    return "\n\n".join(paragraphs)


def ask(db,currency,question,provider,end,*,analyst=None,history=None,cache=None,max_tokens=768):
    analyst = analyst or provider
    history = history if history is not None else []
    enabled = os.getenv("LANGSMITH_TRACING","").lower()=="true" and bool(os.getenv("LANGSMITH_API_KEY"))
    os.environ.setdefault("LANGSMITH_HIDE_INPUTS","true")
    os.environ.setdefault("LANGSMITH_HIDE_OUTPUTS","true")
    with trace_run("dashboard",currency,provider) as outcome:
        with tracing_context(enabled=enabled,
                             metadata={"economy":currency,"analyst_provider":analyst,"synthesis_provider":provider}):
            return _ask(db,currency,question,provider,end,outcome,analyst,history,cache,max_tokens)


def _ask(db,currency,question,provider,end,outcome,analyst,history,cache,max_tokens):
    from .bank_conferences import overview
    if overview(db,currency,question,end):
        outcome["status"]="official_documents"
        return {"documents": True}
    # Repeating a question reuses its original conversational context.
    previous = history[:-1] if history and history[-1][0]==question else history
    context = previous[-3:]
    retrieval = " ".join([q for q,_ in context]+[question])
    items = select(db,currency,retrieval,7,end)
    from .weekly import BANKS
    bank = next((name for name,(_,code) in BANKS.items() if code==currency),None)
    official = [i for i in items if i.source==bank and i.body.startswith(("Official release excerpt:", "Indexed publisher text (Exa):"))]
    if official:
        latest=max(official,key=lambda i:i.published_at)
        st.caption(f"Latest archived {bank} release used as context · {latest.published_at:%d %b %Y} · {latest.title}")
    elif bank:
        st.caption(f"No archived {bank} release text available at this cutoff.")
    if not items:
        outcome["status"]="no_evidence"
        message = "No matching evidence for this question."
        st.info(message)
        return {"message": message}
    sources = {f"S{n}":i for n,i in enumerate(items,1)}
    model_config = Path("providers.toml")
    digest = hashlib.sha256(json.dumps([currency,question,context,provider,analyst,max_tokens,
        model_config.read_text(),[i.model_dump(mode="json") for i in items]],sort_keys=True).encode()).hexdigest()
    cached = cache.get(digest) if cache is not None else None
    trace_event("route",analyst=analyst,synthesis=provider,max_output_tokens_per_call=max_tokens,
          memory_turns=len(context),cache_hit=cached is not None)
    graph = None if cached else build_graph(load_model(model_config,analyst,max_tokens=max_tokens),
                    load_model(model_config,provider,stream=True,max_tokens=max_tokens))
    state = {"question":f"{currency} — {question}",
             "items":[i.model_copy(update={"id":key}) for key,i in sources.items()]}
    if context:
        state["question"] += "\nEarlier conversation for resolving references only. Verify all claims with current evidence: "+json.dumps(context)
    status = st.empty()
    status.caption("Reading calendar, positioning, research and news…")
    output = st.empty()
    last_text = ""
    final = Brief.model_validate(cached) if cached else None
    error = ""
    partial = False
    try:
        for mode,event in (graph.stream(state,stream_mode=["custom","updates"]) if graph else ()):
            if mode=="custom" and "preview" in event:
                if not event["preview"]:
                    status.caption("Writing answer…")
                    output.empty()
                    last_text = ""
                text = prose(event["preview"],sources)
                # Hold an unfinished numeric reference until its field name arrives.
                text = re.sub(r"\{[^}]*$", "", text)
                def fill(match):
                    item = sources.get(match[1])
                    if item is None or match[2] not in item.facts():
                        return "…"
                    return item.facts()[match[2]] + (" "+item.unit if item.unit else "")
                text = re.sub(r"\{(S\d+)\.(\w+)\}",fill,text)
                if text and text != last_text:
                    output.markdown(text+" ▌")
                    last_text = text
            elif mode=="updates" and "validate" in event:
                update = event["validate"]
                partial = update.get("partial_answer",False)
                final,error = update.get("brief"),update.get("error","")
        if error or final is None:
            outcome["status"]="evidence_fallback"
            output.empty()
            message = "The model could not support a conclusion. Here are matching source records."
            st.info(message)
            terms = set(re.findall(r"\w+",question.casefold()))
            def relevance(key):
                item = sources[key]
                words = set(re.findall(r"\w+",(item.title+" "+item.body).casefold()))
                return len(terms & words)
            used = sorted(sources,key=relevance,reverse=True)[:3]
        else:
            output.markdown(prose(final.model_dump(),sources))
            if cached:
                outcome["status"]="cache_hit"
                st.caption("Answered from this session’s evidence cache.")
            elif cache is not None and not partial:
                if len(cache)>=32:
                    cache.pop(next(iter(cache)))
                cache[digest]=final.model_dump()
            turn=(question," ".join(c.text for c in final.findings)[:1200])
            if not history or history[-1]!=turn:
                history.append(turn)
                del history[:-4]
            used = dict.fromkeys(k for claim in final.findings+final.conflicts for k in claim.ids)
            if partial:
                outcome["status"]="partial"
                st.caption("Some model claims were omitted because their references could not be verified.")
    except Exception:
        output.empty()
        raise
    finally:
        status.empty()
    supported = final is not None and not error
    evidence = {k:sources[k] for k in used}
    show_sources(evidence,expanded=not supported)
    return {"answer":prose(final.model_dump(),sources) if supported else "",
            "message":"" if supported else message, "partial":partial, "sources":evidence}


def show_previous(db,currency,last):
    question,end,result = last
    st.caption(f"Last question · {question}")
    if result.get("documents"):
        from .bank_conferences import overview
        overview(db,currency,question,end)
        return
    if result.get("message"):
        st.info(result["message"])
    if result.get("answer"):
        st.markdown(result["answer"])
    if result.get("partial"):
        st.caption("Some model claims were omitted because their references could not be verified.")
    if result.get("sources"):
        show_sources(result["sources"],expanded=not result.get("answer"))


def show_sources(sources,expanded):
    with st.expander(f"Sources and figures ({len(sources)})", expanded=expanded):
        for key in sorted(sources,key=lambda k:int(k[1:])):
            item=sources[key]
            st.markdown(f"**{key[1:]}. {item.title}**")
            publisher=urlsplit(item.source).hostname or item.source
            st.caption(f"{publisher} · {item.published_at:%d %b %Y}" +
                       (f" · page {item.page}" if item.page else ""))
            if item.body.startswith("Official release excerpt:"):
                st.text(item.body)
            if facts:=item.facts():
                st.text(" · ".join(f"{k.replace('_',' ')}: {v}" for k,v in facts.items())+
                        (f" ({item.unit})" if item.unit else ""))
            if item.url and urlsplit(item.url).scheme in {"https","http"}:
                st.markdown(f"[Open source]({item.url})")
