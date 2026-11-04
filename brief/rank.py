"""Ranking: how much the reader will probably like an article, learned from 👍/👎/saves/opens.

score = similarity to the taste profile (liked + saved + opened − disliked, seeded with the
configured interests until enough real signal exists) + source reputation + popularity + freshness.
A few feed slots are "exploration": popular but outside the profile, so the feed does not
collapse into an echo chamber and new interests can surface.
"""
import math
import time

import numpy as np

from . import config, db

FRESH_HALF_LIFE_DAYS = 3.0
WINDOW_DAYS = 14


def _unit(v: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(v))
    return v / n if n else v


def seed_vectors(c) -> list[np.ndarray]:
    out = []
    for name in config.load()["interests"]:
        blob = db.meta_get(c, f"interest_emb:{name}")
        if blob:
            out.append(_unit(db.from_blob(blob)))
    return out


def profile(c):
    """-> (positive unit vector or None, negative unit vector or None, amount of real signal)."""
    rows = c.execute("SELECT emb, vote, saved, opened_at FROM articles WHERE emb IS NOT NULL "
                     "AND (vote != 0 OR saved = 1 OR opened_at IS NOT NULL)").fetchall()
    pos, neg, n_pos = None, None, 0.0
    for r in rows:
        e = _unit(db.from_blob(r["emb"]))
        w = (1.0 if r["vote"] == 1 else 0.0) + (0.8 if r["saved"] else 0.0)
        w += 0.3 if (r["opened_at"] and r["vote"] != -1) else 0.0
        if w:
            pos = e * w if pos is None else pos + e * w
            n_pos += w
        if r["vote"] == -1:
            neg = e.copy() if neg is None else neg + e
    seeds = seed_vectors(c)
    if seeds:
        s = _unit(sum(seeds))
        seed_w = 3.0 / (3.0 + n_pos)  # interests matter less as real signal accumulates
        pos = s if pos is None else _unit(pos) * (1 - seed_w) + s * seed_w
    return (_unit(pos) if pos is not None else None, _unit(neg) if neg is not None else None, n_pos)


def source_reputation(c) -> dict[int, float]:
    """Bayesian like-ratio per feed, centred on 0 (−0.5..+0.5)."""
    rep = {}
    for r in c.execute("SELECT feed_id, SUM(vote = 1) + SUM(saved) AS up, SUM(vote = -1) AS down "
                       "FROM articles GROUP BY feed_id"):
        up, down = r["up"] or 0, r["down"] or 0
        rep[r["feed_id"]] = (up + 1) / (up + down + 2) - 0.5
    return rep


def rescore(c) -> int:
    pos, neg, _ = profile(c)
    rep = source_reputation(c)
    now = time.time()
    rows = c.execute("SELECT id, emb, feed_id, points, published FROM articles "
                     "WHERE emb IS NOT NULL AND published > ?", (now - WINDOW_DAYS * 86400,)).fetchall()
    scored = []
    for r in rows:
        e = _unit(db.from_blob(r["emb"]))
        sim = float(e @ pos) if pos is not None else 0.0
        if neg is not None:
            sim -= 0.5 * float(e @ neg)
        age_days = max(0.0, (now - r["published"]) / 86400)
        pop = 0.05 * math.log10(1 + (r["points"] or 0))
        fresh = 0.15 * 0.5 ** (age_days / FRESH_HALF_LIFE_DAYS)
        scored.append((r["id"], sim + 0.2 * rep.get(r["feed_id"], 0.0) + pop + fresh, sim, pop))
    if not scored:
        return 0
    sims = sorted(s[2] for s in scored)
    median_sim = sims[len(sims) // 2]
    explore = {s[0] for s in sorted((s for s in scored if s[2] < median_sim), key=lambda s: -s[3])[:4]}
    c.execute("BEGIN")
    for aid, score, sim, _ in scored:
        c.execute("UPDATE articles SET score=?, sim=?, explore=? WHERE id=?",
                  (score, sim, int(aid in explore), aid))
    c.execute("COMMIT")
    return len(scored)


def notify_threshold(c) -> float | None:
    """Score at the configured percentile of the last two weeks: 'interesting' is relative."""
    rows = [r["score"] for r in c.execute(
        "SELECT score FROM articles WHERE score IS NOT NULL AND published > ? ORDER BY score",
        (time.time() - WINDOW_DAYS * 86400,))]
    if len(rows) < 30:
        return None  # not enough history yet to know what stands out
    return rows[int(len(rows) * config.load()["notify"]["percentile"])]
