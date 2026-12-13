import argparse
from datetime import date
from pathlib import Path

from .evidence import read_items
from .graph import build_graph
from .provider import load_model
from .tracing import run, span


def main():
    parser = argparse.ArgumentParser(description="Build a cited macro brief for one currency")
    parser.add_argument("evidence", type=Path)
    parser.add_argument("--currency", required=True, type=str.upper)
    parser.add_argument("--question", default="What are the main macro developments and conflicts?")
    parser.add_argument("--since", type=date.fromisoformat)
    parser.add_argument("--until", type=date.fromisoformat)
    parser.add_argument("--provider", default="local")
    parser.add_argument("--config", type=Path, default=Path("providers.toml"))
    args = parser.parse_args()
    try:
        with run("file",args.currency,args.provider) as outcome:
            with span("retrieval") as details:
                items = [i for i in read_items(args.evidence)
                         if args.currency in map(str.upper, i.currencies)
                         and (not args.since or i.published_at.date() >= args.since)
                         and (not args.until or i.published_at.date() <= args.until)]
                details["count"]=len(items)
            if not items:
                outcome["status"]="no_evidence"
                print("No evidence matches this currency and date range.")
                return
            model = load_model(args.config, args.provider)
            state = build_graph(model).invoke({"items": items, "question": f"{args.currency}: {args.question}"})
            if state["error"]:
                raise ValueError(f"Brief failed validation after three attempts: {state['error']}")
        brief = state["brief"]
        print(f"# {args.currency} macro brief")
        for title, claims in [("Findings", brief.findings), ("Conflicts", brief.conflicts)]:
            print(f"\n{title}")
            for claim in claims:
                print(f"- {claim.text} [{', '.join(claim.ids)}]")
            if not claims:
                print("No disagreement identified in the supplied evidence.")
        used = {key for claim in brief.findings + brief.conflicts for key in claim.ids}
        print("\nSources and figures")
        for item in items:
            if item.id in used:
                print(f"[{item.id}] {item.source} | {item.published_at.date()} | {item.title}")
                if item.url:
                    print(item.url)
                if item.page:
                    print(f"Page {item.page}")
                if facts := item.facts():
                    print(", ".join(f"{k}={v}" for k, v in facts.items()), item.unit or "")
    except (ValueError, RuntimeError, OSError, KeyError) as exc:
        parser.exit(1, f"Error: {exc}\n")


if __name__ == "__main__":
    main()
