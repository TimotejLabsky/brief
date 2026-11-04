"""brief's configuration: who the reader is, what they care about, where to read, how often to
ping. Loaded from BRIEF_CONFIG (YAML); see config.example.yaml."""
import os
from functools import lru_cache

import yaml

DEFAULT = {
    "reader": "a software engineer",
    "interests": {"Engineering": "software engineering, system design, programming languages"},
    "sources": [],
    "notify": {"max_per_day": 3, "min_gap_hours": 3, "quiet_hours": [22, 8], "percentile": 0.9},
    "summaries_per_cycle": 4,
}


@lru_cache(maxsize=1)
def load() -> dict:
    cfg = dict(DEFAULT)
    path = os.environ.get("BRIEF_CONFIG", "config.yaml")
    if os.path.exists(path):
        with open(path) as f:
            user = yaml.safe_load(f) or {}
        cfg.update(user)
        cfg["notify"] = {**DEFAULT["notify"], **(user.get("notify") or {})}
    return cfg
