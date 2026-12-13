"""From the project directory: .venv/bin/python -m evals.run_reference"""
import json
import time
from datetime import datetime
from pathlib import Path

from macro_agent.analysis import select
from macro_agent.graph import build_graph
from macro_agent.provider import load_model
from macro_agent.store import Store


def main():
    folder = Path(__file__).parent
    spec = json.loads((folder/"weekly_reference.json").read_text())
    end = datetime.fromisoformat(spec["as_of"])
    db = Store()
    config = Path("providers.toml")
    graph = build_graph(load_model(config,"local",max_tokens=768),
                        load_model(config,"local",stream=True,max_tokens=768))
    results = []
    for case in spec["cases"]:
        started = time.monotonic()
        currency, question = case["currency"], case["question"]
        items = select(db,currency,question,7,end)
        aliases = {f"S{n}":i for n,i in enumerate(items,1)}
        row = {"id":case["id"],"retrieved":[i.id for i in items],"claims":[]}
        try:
            state = graph.invoke({"items":[i.model_copy(update={"id":k}) for k,i in aliases.items()],
                                  "question":currency+" — "+question})
            row["validation_error"] = state["error"]
            if state.get("brief"):
                for claim in state["brief"].findings + state["brief"].conflicts:
                    row["claims"].append({"text":claim.text,"sources":[aliases[k].id for k in claim.ids]})
        except Exception as exc:
            row["error"] = str(exc)
        gold = set(case["sources"])
        cited = {k for claim in row["claims"] for k in claim["sources"]}
        row.update(retrieval_pass=gold.issubset(row["retrieved"]),citation_coverage_pass=gold.issubset(cited),
                   seconds=round(time.monotonic()-started,1))
        results.append(row)
        (folder/"weekly_results.json").write_text(json.dumps(results,indent=2)+"\n")
        print(case["id"],row["claims"],flush=True)


if __name__=="__main__":
    main()
