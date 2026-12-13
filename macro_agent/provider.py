import json
import os
import tomllib
from pathlib import Path

from dotenv import load_dotenv
from .tracing import event, span


def load_model(config: Path, name: str, *, stream=False, max_tokens=None):
    load_dotenv(".env")
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    from litellm import completion

    profiles = tomllib.loads(config.read_text())
    if name not in profiles:
        raise ValueError(f"Unknown provider {name}. Available: {', '.join(profiles)}")
    profile = profiles[name]
    if name == "local" and os.getenv("LOCAL_MODEL_URL"):
        profile = {**profile, "url":os.environ["LOCAL_MODEL_URL"],
                   "model":os.getenv("LOCAL_MODEL_NAME",profile["model"])}
        if os.getenv("LOCAL_MODEL_API_KEY"):
            profile["key_env"] = "LOCAL_MODEL_API_KEY"
    options = {"model": profile.get("route", "openai/" + profile["model"]),
               "timeout": profile.get("timeout",120), "num_retries":1}
    if max_tokens is not None:
        options.update(max_tokens=max_tokens, num_retries=0)
    if "url" in profile:
        options["api_base"] = profile["url"]
    if key_env := profile.get("key_env"):
        key = os.getenv(key_env)
        if not key:
            raise ValueError(f"Set {key_env} for provider {name}")
        options["api_key"] = key
    elif name == "local" or profile.get("url","").startswith(("http://localhost:", "http://127.0.0.1:")):
        options["api_key"] = "local"

    def messages(system, payload):
        return [{"role":"system","content":system}, {"role":"user","content":json.dumps(payload)}]

    if stream:
        def stream_text(system, payload):
            try:
                with span("model",model=profile["model"],streaming=True) as metrics:
                    chunks = completion(messages=messages(system,payload), stream=True, **options)
                    first = True
                    for chunk in chunks:
                        if usage := getattr(chunk,"usage",None):
                            metrics.update(input_tokens=usage.prompt_tokens,output_tokens=usage.completion_tokens)
                        if chunk.choices and (text := chunk.choices[0].delta.content):
                            if first:
                                event("first_token")
                                first = False
                            yield text
            except Exception as exc:
                raise RuntimeError(f"Model {name} stream failed ({type(exc).__name__}).") from None
        return stream_text

    def complete(system, payload):
        try:
            with span("model",model=profile["model"],streaming=False) as metrics:
                response = completion(messages=messages(system,payload), **options)
                if usage := getattr(response,"usage",None):
                    metrics.update(input_tokens=usage.prompt_tokens,output_tokens=usage.completion_tokens)
            content = response.choices[0].message.content
            if not isinstance(content,str):
                raise ValueError("Empty response")
            if os.getenv("LANGFUSE_SECRET_KEY"):
                from langfuse.decorators import langfuse_context
                usage = response.usage
                langfuse_context.update_current_observation(model=profile["model"],
                    usage={"input":usage.prompt_tokens,"output":usage.completion_tokens})
            return content
        except Exception as exc:
            raise RuntimeError(f"Model {name} failed ({type(exc).__name__}). Check its endpoint and configuration.") from None

    return traced(complete,"model","generation")


def traced(fn, name, kind=None):
    if not os.getenv("LANGFUSE_SECRET_KEY"):
        return fn
    from langfuse.decorators import observe
    return observe(name=name,as_type=kind,capture_input=False,capture_output=False)(fn)
