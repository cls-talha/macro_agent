"""Promptfoo custom provider around the same graph used by the CLI."""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from macro_agent.evidence import read_items
from macro_agent.graph import build_graph
from macro_agent.provider import load_model


def call_api(prompt, options, context):
    model = load_model(ROOT/"providers.toml",os.getenv("EVAL_PROVIDER","local"))
    items = read_items(ROOT/"examples/jpy.json")
    state = build_graph(model).invoke({"items":items,"question":prompt})
    if state["error"]:
        return {"error":state["error"]}
    return {"output":state["brief"].model_dump_json()}
