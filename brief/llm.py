"""Any OpenAI-compatible endpoint: embeddings for ranking, short summaries for the top articles."""
import json
import os
import re

import httpx

from . import config

BASE = os.environ.get("LLM_BASE_URL", "http://localhost:4000/v1").rstrip("/")
KEY = os.environ.get("LLM_API_KEY", "none")
EMBED_MODEL = os.environ.get("EMBED_MODEL", "text-embedding-3-small")
SUMMARY_MODEL = os.environ.get("SUMMARY_MODEL", "gpt-4o-mini")
H = {"Authorization": f"Bearer {KEY}"}


def embed(texts: list[str]) -> list[list[float]]:
    r = httpx.post(f"{BASE}/embeddings", headers=H, timeout=180,
                   json={"model": EMBED_MODEL, "input": [t[:6000] for t in texts]})
    r.raise_for_status()
    data = sorted(r.json()["data"], key=lambda d: d["index"])
    return [d["embedding"] for d in data]


PROMPT = """You curate a personal tech reading feed. The reader is {reader}.
Read the article and answer with ONLY a JSON object:
{"summary": "2-3 plain sentences: what the article actually says (facts, not hype)",
 "why": "one sentence: why it is worth the reader's time, or what they would learn",
 "tags": ["2-4 short lowercase topic tags"],
 "read_min": <estimated reading time in minutes, integer>}

Title: {title}
Source: {source}

{text}"""


def summarize(title: str, source: str, text: str) -> dict:
    r = httpx.post(f"{BASE}/chat/completions", headers=H, timeout=600, json={
        "model": SUMMARY_MODEL, "reasoning_effort": "low", "temperature": 0.3, "max_tokens": 1200,
        "messages": [{"role": "user", "content": PROMPT.replace("{reader}", config.load()["reader"])
                      .replace("{title}", title)
                      .replace("{source}", source).replace("{text}", text[:12000])}]})
    r.raise_for_status()
    content = r.json()["choices"][0]["message"].get("content") or ""
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL)
    m = re.search(r"\{.*\}", content, re.DOTALL)
    if not m:
        raise ValueError(f"no JSON in model output: {content[:200]!r}")
    out = json.loads(m.group(0))
    return {"summary": str(out.get("summary", ""))[:1200], "why": str(out.get("why", ""))[:400],
            "tags": ",".join(str(t).lower()[:24] for t in out.get("tags", [])[:4]),
            "read_min": int(out.get("read_min") or 0) or None}
