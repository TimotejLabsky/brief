"""Background loop: pull new Miniflux entries, get full text, embed, rescore, summarise the best."""
import asyncio
import html
import json
import logging
import os
import re
import time
from datetime import datetime

import trafilatura

from . import config, db, llm, miniflux, rank

log = logging.getLogger("brief.worker")
CYCLE_S = int(os.environ.get("BRIEF_CYCLE_SECONDS", "600"))
MIN_TEXT = 600          # shorter than this → ask Miniflux for the full article
FULLTEXT_PER_CYCLE = 15
EMBED_BATCH = 16
KEEP_DAYS = 30


def html_to_text(content: str) -> str:
    if not content:
        return ""
    text = trafilatura.extract(f"<html><body>{content}</body></html>", include_comments=False) or ""
    if not text:  # fall back to tag stripping for fragments trafilatura rejects
        text = html.unescape(re.sub(r"</(p|div|li|h\d)>|<br\s*/?>", "\n", content))
        text = re.sub(r"<[^>]+>", " ", text)
    # keep paragraphs (the reading view renders them), normalise spaces inside each one
    paras = [" ".join(p.split()) for p in text.split("\n")]
    return "\n".join(p for p in paras if p)


def first_image(content: str) -> str | None:
    m = re.search(r'<img[^>]+src="(https?://[^"]+)"', content or "")
    return m.group(1) if m else None


def points(entry: dict) -> int | None:
    m = re.search(r"Points:\s*(\d+)", entry.get("content") or "")  # hnrss
    return int(m.group(1)) if m else None


def sync_entries(c) -> int:
    cursor = int(db.meta_get(c, "miniflux_cursor") or 0)
    n = 0
    while True:
        batch = miniflux.entries_after(cursor)
        if not batch:
            break
        for e in batch:
            cursor = max(cursor, e["id"])
            try:
                published = datetime.fromisoformat(e["published_at"]).timestamp()
            except (KeyError, TypeError, ValueError):
                published = time.time()
            if published < time.time() - 7 * 86400:
                continue
            feed = e.get("feed") or {}
            text = html_to_text(e.get("content") or "")
            c.execute(
                "INSERT OR IGNORE INTO articles(id, url, title, feed_id, feed_title, category, comments_url,"
                " published, fetched_at, points, text, excerpt, image) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (e["id"], e["url"], e["title"] or e["url"], e["feed_id"], feed.get("title"),
                 (feed.get("category") or {}).get("title"), e.get("comments_url") or None, published,
                 time.time(), points(e), text[:30000], " ".join(text.split())[:400],
                 first_image(e.get("content") or "")))
            n += 1
        db.meta_set(c, "miniflux_cursor", str(cursor))
        if len(batch) < 200:
            break
    return n


def fill_fulltext(c) -> int:
    # Best-ranked first: those are the ones that get read and summarised.
    rows = c.execute("SELECT id FROM articles WHERE extract_tried = 0 AND length(coalesce(text,'')) < ? "
                     "ORDER BY score DESC NULLS LAST, published DESC LIMIT ?",
                     (MIN_TEXT, FULLTEXT_PER_CYCLE)).fetchall()
    for r in rows:
        try:
            content = miniflux.fetch_content(r["id"])
            text = html_to_text(content)
            if len(text) > MIN_TEXT:
                c.execute("UPDATE articles SET text=?, excerpt=?, image=coalesce(image, ?) WHERE id=?",
                          (text[:30000], " ".join(text.split())[:400], first_image(content), r["id"]))
        except Exception as e:  # noqa: BLE001 — one bad page must not stop the cycle
            log.info("full text failed for %s: %s", r["id"], e)
        c.execute("UPDATE articles SET extract_tried = 1 WHERE id=?", (r["id"],))
    return len(rows)


def embed_interests(c) -> None:
    for name, desc in config.load()["interests"].items():
        key = f"interest_emb:{name}"
        if db.meta_get(c, f"{key}:text") == desc:
            continue
        db.meta_set(c, key, db.to_blob(llm.embed([f"{name}: {desc}"])[0]))
        db.meta_set(c, f"{key}:text", desc)


def embed_new(c) -> int:
    rows = c.execute("SELECT id, title, text, feed_title FROM articles WHERE emb IS NULL "
                     "ORDER BY published DESC LIMIT 200").fetchall()
    for i in range(0, len(rows), EMBED_BATCH):
        chunk = rows[i:i + EMBED_BATCH]
        vecs = llm.embed([f"{r['title']}\n{r['feed_title'] or ''}\n{(r['text'] or '')[:2000]}" for r in chunk])
        for r, v in zip(chunk, vecs):
            c.execute("UPDATE articles SET emb=? WHERE id=?", (db.to_blob(v), r["id"]))
    return len(rows)


def summarize_top(c) -> int:
    limit = int(config.load().get("summaries_per_cycle", 4))
    # Best-ranked articles that have enough text to summarise (short ones get full text first).
    rows = c.execute("SELECT id, title, feed_title, text FROM articles WHERE summary IS NULL "
                     "AND summary_tried < 2 AND score IS NOT NULL AND vote != -1 "
                     "AND length(coalesce(text, '')) >= 200 AND published > ? ORDER BY score DESC LIMIT ?",
                     (time.time() - 3 * 86400, limit)).fetchall()
    done = 0
    for r in rows:
        try:
            s = llm.summarize(r["title"], r["feed_title"] or "", r["text"])
            c.execute("UPDATE articles SET summary=?, why=?, tags=?, read_min=? WHERE id=?",
                      (s["summary"], s["why"], s["tags"], s["read_min"], r["id"]))
            done += 1
        except Exception as e:  # noqa: BLE001
            log.info("summary failed for %s: %s", r["id"], e)
            c.execute("UPDATE articles SET summary_tried = summary_tried + 1 WHERE id=?", (r["id"],))
    return done


def prune(c) -> None:
    c.execute("DELETE FROM articles WHERE published < ? AND vote = 0 AND saved = 0",
              (time.time() - KEEP_DAYS * 86400,))


def cycle() -> dict:
    stats = {}
    with db.tx() as c:
        # Starter sources are offered once per URL: new ones in the config get added, but a
        # source the reader deleted is not brought back on the next restart.
        offered = set(json.loads(db.meta_get(c, "sources_offered") or "[]"))
        fresh = [s for s in config.load().get("sources", []) if s["url"] not in offered]
        if fresh:
            done, failed = miniflux.sync_sources(fresh)
            log.info("starter sources: %d added, retry later: %s", len(done), failed)
            db.meta_set(c, "sources_offered", json.dumps(sorted(offered | set(done))))
        stats["new"] = sync_entries(c)
        stats["fulltext"] = fill_fulltext(c)
        embed_interests(c)
        stats["embedded"] = embed_new(c)
        stats["scored"] = rank.rescore(c)
        stats["summarized"] = summarize_top(c)
        prune(c)
    return stats


async def run_forever() -> None:
    while True:
        try:
            stats = await asyncio.to_thread(cycle)
            log.info("cycle: %s", stats)
        except Exception:
            log.exception("cycle failed; retrying next time")
        await asyncio.sleep(CYCLE_S)
