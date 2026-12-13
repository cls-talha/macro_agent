"""One append-only JSONL timeline per agent invocation."""
import json
import os
import time
from contextlib import contextmanager, ExitStack
from dotenv import load_dotenv
from langsmith import trace, tracing_context
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from uuid import uuid4

_active = ContextVar("macro_trace", default=None)
_parent = ContextVar("macro_parent_span", default=None)


def directory():
    return Path(os.getenv("MACRO_TRACE_DIR", "data/traces"))


def event(name, **details):
    active = _active.get()
    if active is None:
        return
    path, start, lock = active
    with lock:
        row = {"time": datetime.now(timezone.utc).isoformat(),
               "elapsed_ms": round((time.monotonic()-start)*1000),
               "event":name, "span":_parent.get(), **details}
        with path.open("a", encoding="utf-8") as output:
            output.write(json.dumps(row,ensure_ascii=False)+"\n")


@contextmanager
def run(entry, currency, provider):
    root = directory()
    root.mkdir(parents=True, exist_ok=True)
    key = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")+"-"+uuid4().hex[:10]
    path = root / (key+".jsonl")
    path.touch(mode=0o600, exist_ok=False)
    token = _active.set((path,time.monotonic(),Lock()))
    result = {"status":"completed"}
    try:
        event("run.start",entry=entry,currency=currency,provider=provider)
        load_dotenv(".env")
        enabled = os.getenv("LANGSMITH_TRACING","").lower()=="true" and bool(os.getenv("LANGSMITH_API_KEY"))
        with ExitStack() as stack:
            if enabled:
                metadata = {"agent_id": os.getenv("LANGSMITH_AGENT_ID","macro-agent"),
                            "environment": os.getenv("LANGSMITH_AGENT_ENVIRONMENT","local"),
                            "entry":entry,"currency":currency,"provider":provider,"local_trace":key}
                stack.enter_context(tracing_context(enabled=True))
                stack.enter_context(trace("macro-agent.run",metadata=metadata,tags=[metadata["agent_id"],metadata["environment"]]))
            yield result
    except BaseException as exc:
        result.update(status="failed" if isinstance(exc,Exception) else "interrupted",
                      error_type=type(exc).__name__)
        raise
    finally:
        try:
            event("run.end",**result)
        finally:
            _active.reset(token)


@contextmanager
def span(stage, **details):
    if _active.get() is None:
        yield {}
        return
    parent = _parent.get()
    token = _parent.set(uuid4().hex[:12])
    started = time.monotonic()
    result = {}
    try:
        event("span.start",stage=stage,parent=parent,**details)
        yield result
    except BaseException as exc:
        result.update(status="failed",error_type=type(exc).__name__)
        raise
    finally:
        try:
            result.setdefault("status","completed")
            event("span.end",stage=stage,duration_ms=round(1000*(time.monotonic()-started)),**result)
        finally:
            _parent.reset(token)


def observe_node(name, function):
    def observed(state):
        with span(name) as meta:
            update = function(state)
            if name=="validate":
                meta["status"] = "rejected" if update.get("error") else "passed"
                meta["attempt"] = state.get("attempts",1)
                error = update.get("error","")
                if error:
                    if "allowed_ids" in error:
                        meta["reason"]="Invalid source reference"
                    elif "literal figures" in error:
                        meta["reason"]="Unverified figure"
                    else:
                        meta["reason"]="Invalid answer format"
                elif brief := update.get("brief"):
                    meta["findings"]=len(brief.findings)
                    meta["conflicts"]=len(brief.conflicts)
                if update.get("partial_answer"):
                    meta["partial_answer"] = True
            elif name=="synthesis":
                meta["attempt"] = update["attempts"]
            elif update.get(name)=="No evidence.":
                meta["status"]="skipped"
            return update
    return observed


def read_events(path):
    events=[]
    with path.open(encoding="utf-8") as src:
        for line in src:
            if line.endswith("\n"):
                events.append(json.loads(line))
    return events
