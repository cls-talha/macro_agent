import json
import math
import os
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from rank_bm25 import BM25Okapi

from .collectors import fetch, uid
from .graph import build_graph
from .weekly import BANKS
from .releases import ALIASES, BY_FEED, POLICY, excerpt
from .tracing import run as trace_run, span
from .provider import load_model, traced
from .store import INJECTION, now


def tokens(text):
    return re.findall(r"\w+", text.casefold()) or [""]


def vector(db, item, text, model):
    fingerprint = uid(model,text)
    if item:
        row = db.sql("select embedding from vectors where id=? and fingerprint=?", (item.id,fingerprint)).fetchone()
        if row:
            return json.loads(row[0])
    url = os.getenv("EMBED_URL","http://localhost:11434/api/embed")
    out = json.loads(fetch(url,json.dumps({"model":model,"input":text}).encode(),
                           {"Content-Type":"application/json"}))["embeddings"][0]
    if item:
        db.sql("""insert into vectors(id,fingerprint,embedding) values(?,?,?) on conflict(id) do update set
                  fingerprint=excluded.fingerprint, embedding=excluded.embedding""",(item.id,fingerprint,json.dumps(out)))
        if db.pg:
            db.sql("update vectors set native_embedding=?::vector where id=?", (json.dumps(out),item.id))
    return out


def rank(db, items, question):
    docs = [i.title + " " + i.body for i in items]
    scores = BM25Okapi([tokens(d) for d in docs]).get_scores(tokens(question))
    order = sorted(range(len(items)), key=lambda n:scores[n], reverse=True)
    total = {n:1/(60+k) for k,n in enumerate(order)}
    if model := os.getenv("EMBED_MODEL"):
        q = vector(db,None,question,model)
        similarity = []
        for item,doc in zip(items,docs):
            v = vector(db,item,doc,model)
            similarity.append(sum(a*b for a,b in zip(v,q))/(math.hypot(*v)*math.hypot(*q) or 1))
        for k,n in enumerate(sorted(total,key=similarity.__getitem__,reverse=True)):
            total[n] += 1/(60+k)
    db.db.commit()
    return [items[n] for n in sorted(total,key=total.__getitem__,reverse=True)[:8]]


def report_day(item):
    if not item.report_date:
        return item.published_at.date()
    try:
        return date.fromisoformat(item.report_date)
    except ValueError:
        try:
            return datetime.strptime(item.report_date, "%B %d, %Y").date()
        except ValueError:
            return None


def select(db, currency, question, days, end):
    with span("retrieval") as meta:
        selected = _select(db,currency,question,days,end)
        meta["evidence"] = [{"id":i.id,"kind":i.kind,"source":i.source.split("?")[0]} for i in selected]
        meta["count"] = len(selected)
        return selected


def _select(db, currency, question, days, end):
    groups = defaultdict(list)
    named = {bank for bank,pattern in ALIASES.items() if re.search(pattern,question,re.I)}
    releases = []
    target_banks = named | {bank for bank,(_,code) in BANKS.items() if code==currency}
    for i in db.records(end, upcoming_days=days):
        bank = BY_FEED.get(i.source)
        matches = currency in [c.upper() for c in i.currencies]
        if bank in target_banks:
            row = db.sql("select body from release_text where id=? and fetched<=?",(i.id,end.astimezone(timezone.utc).isoformat())).fetchone()
            if not row and i.body.startswith(("Indexed publisher text (Exa):\n","Publisher page text:\n")) and not INJECTION.search(i.body):
                label, text = i.body.split("\n",1)
                releases.append(i.model_copy(update={"source":bank,"body":label+"\n"+excerpt(text,question)}))
                continue
            if row and not INJECTION.search(row[0]):
                label = "Official release excerpt:"
                text = row[0]
                if text.startswith("Indexed publisher text (Exa):\n"):
                    label, text = text.split("\n", 1)
                releases.append(i.model_copy(update={"source": bank, "body": label+"\n"+excerpt(text,question)}))
                continue
        if currency not in [c.upper() for c in i.currencies] or INJECTION.search(i.title+" "+i.body):
            continue
        if i.kind in ("cot","lf_delta"):
            if report_day(i) is not None:
                groups[i.source].append(i)
        elif i.published_at >= end-timedelta(days=days):
            groups[i.kind].append(i)
    selected = []
    for key,items in groups.items():
        if key == "research":
            selected.extend(rank(db,items,question))
        elif key in ("news","calendar"):
            selected.extend(items[:16])
        else:
            selected.extend(sorted(items,key=report_day,reverse=True)[:2])
    query_words = set(tokens(question))
    releases.sort(key=lambda i:(i.source in named, bool(POLICY.search(i.title)),
                                len(query_words.intersection(tokens(i.title))), i.published_at), reverse=True)
    # Reserve the newest archived policy decision and newest release for each target.
    anchors = []
    for bank in sorted(target_banks):
        dated = sorted((r for r in releases if r.source==bank),key=lambda r:r.published_at,reverse=True)
        decision = next((r for r in dated if POLICY.search(r.title)),None)
        if decision:
            anchors.append(decision)
        anchors.extend(dated[:1])
    releases = anchors + [r for r in releases if r.published_at>=end-timedelta(days=days)]
    primary = []
    seen_urls = set()
    for release in releases:
        url = (release.url or release.id).removeprefix("https://").removeprefix("http://")
        if url not in seen_urls:
            primary.append(release)
            seen_urls.add(url)
        if len(primary)>=max(4,len(anchors)):
            break
    return primary + selected


def brief(db, currency, question, days, provider, end=None):
    with trace_run("brief",currency,provider) as outcome:
        return _brief(db,currency,question,days,provider,end,outcome)


def _brief(db,currency,question,days,provider,end,outcome):
    items = select(db,currency,question,days,end or now())
    if not items:
        outcome["status"]="no_evidence"
        return "No matching evidence."
    run = traced(build_graph(load_model(Path("providers.toml"),provider)).invoke, "currency-brief")
    state = run(
        {"items":items,"question":currency+" — "+question})
    if state["error"]:
        outcome["status"] = "evidence_fallback"
        terms = set(re.findall(r"\w+", question.casefold()))
        ranked = sorted(items, key=lambda i: len(terms.intersection(
            re.findall(r"\w+", (i.title+" "+i.body).casefold()))), reverse=True)
        lines = ["The model could not verify its conclusion. Matching source records follow."]
        for item in ranked[:3]:
            lines.append(f"{item.source} · {item.published_at.date()} · {item.title}\n{item.url or ''}")
        return "\n\n".join(lines)
    if state.get("partial_answer"):
        outcome["status"]="partial"
    result = [f"# {currency} macro brief"]
    used = set()
    for title,claims in [("Findings",state["brief"].findings),("Conflicts",state["brief"].conflicts)]:
        result.append("## "+title)
        if not claims:
            result.append("No disagreement identified.")
        for claim in claims:
            result.append(claim.text+" ["+", ".join(claim.ids)+"]")
            used.update(claim.ids)
    for i in items:
        if i.id in used:
            result.append(f"[{i.id}] {i.source} | {i.published_at.date()} | {i.title} | {i.url or ''} " +
                          " ".join(f"{k}={v}" for k,v in i.facts().items())+" "+(i.unit or ""))
    return "\n\n".join(result)
