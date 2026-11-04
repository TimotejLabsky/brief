"""Miniflux is brief's plumbing: it owns feeds, fetching (caching, back-off, Reddit throttling)
and full-text extraction. brief never shows its UI; it reads entries through the REST API."""
import os
import re

import httpx

BASE = os.environ.get("MINIFLUX_URL", "http://miniflux:8080").rstrip("/")
USER = os.environ.get("MINIFLUX_USERNAME", "")
PASSWORD = os.environ.get("MINIFLUX_PASSWORD", "")


def _client() -> httpx.Client:
    return httpx.Client(base_url=f"{BASE}/v1", auth=(USER, PASSWORD), timeout=60)


def entries_after(after_id: int, limit: int = 200) -> list[dict]:
    """Entries with id > after_id, oldest first (ids only grow, so this is a cheap cursor)."""
    with _client() as c:
        r = c.get("/entries", params={"after_entry_id": after_id, "order": "id", "direction": "asc",
                                      "limit": limit})
        r.raise_for_status()
        return r.json().get("entries", [])


def fetch_content(entry_id: int) -> str:
    """Ask Miniflux to download and extract the full article (readability)."""
    with _client() as c:
        r = c.get(f"/entries/{entry_id}/fetch-content", params={"update_content": "true"})
        r.raise_for_status()
        return r.json().get("content", "")


def set_starred(entry_id: int, starred: bool, currently: bool) -> None:
    if starred != currently:
        with _client() as c:
            c.put(f"/entries/{entry_id}/bookmark").raise_for_status()


def mark_read(entry_id: int) -> None:
    with _client() as c:
        c.put("/entries", json={"entry_ids": [entry_id], "status": "read"}).raise_for_status()


def feeds() -> list[dict]:
    with _client() as c:
        r = c.get("/feeds")
        r.raise_for_status()
        return r.json()


def _tidy_title(c: httpx.Client, created: httpx.Response, url: str) -> None:
    """Reddit names its feeds "top scoring links : kubernetes"; call them r/kubernetes."""
    m = re.search(r"reddit\.com/r/([A-Za-z0-9_]+)", url)
    if m and created.status_code in (200, 201):
        c.put(f"/feeds/{created.json()['feed_id']}", json={"title": f"r/{m.group(1)}"})


def delete_feed(feed_id: int) -> None:
    with _client() as c:
        c.delete(f"/feeds/{feed_id}").raise_for_status()


def _category_id(c: httpx.Client, title: str) -> int:
    for cat in c.get("/categories").json():
        if cat["title"].lower() == title.lower():
            return cat["id"]
    r = c.post("/categories", json={"title": title})
    r.raise_for_status()
    return r.json()["id"]


def sync_sources(sources: list[dict]) -> tuple[list[str], list[str]]:
    """Add starter sources that Miniflux does not have yet; never removes or edits feeds.
    Reddit rate-limits bursts (Miniflux fetches a feed when it is created), so at most one
    Reddit feed is added per call. -> (urls now present, "url: error" for ones to retry later)."""
    done, failed = [], []
    reddit_added = False
    with _client() as c:
        have = {f["feed_url"] for f in c.get("/feeds").json()}
        for s in sources:
            if s["url"] in have:
                done.append(s["url"])
                continue
            if "reddit.com" in s["url"]:
                if reddit_added:
                    continue  # next cycle
                reddit_added = True
            r = c.post("/feeds", json={"feed_url": s["url"], "category_id": _category_id(c, s["topic"])})
            _tidy_title(c, r, s["url"])
            if r.status_code in (200, 201) or "duplicated feed" in r.text:  # redirected feeds are
                done.append(s["url"])                                       # stored under their target URL
            else:
                failed.append(f"{s['url']}: {r.text[:120]}")
    return done, failed


def normalize_source_url(url: str) -> str:
    """What people paste → something Miniflux can discover a feed from."""
    url = url.strip()
    if m := re.match(r"^(?:https?://(?:www\.|old\.)?reddit\.com)?/?r/([A-Za-z0-9_]+)", url):
        return f"https://www.reddit.com/r/{m.group(1)}/top/.rss?t=day"
    if m := re.match(r"^(?:https?://)?medium\.com/tag/([^/?#]+)", url):
        return f"https://medium.com/feed/tag/{m.group(1)}"
    if m := re.match(r"^(?:https?://)?medium\.com/(?!feed/)(@?[^/?#]+)/?$", url):
        return f"https://medium.com/feed/{m.group(1)}"
    return url if url.startswith("http") else "https://" + url


def add_source(url: str, topic: str = "Suggested") -> dict:
    """The reader suggests a place to read: a feed, a site, a subreddit or a Medium
    tag/author/publication. -> {"title", "feed_url"} or raises ValueError with a readable reason."""
    url = normalize_source_url(url)
    with _client() as c:
        found = c.post("/discover", json={"url": url})
        if found.status_code != 200 or not found.json():
            raise ValueError("no RSS/Atom feed found there — paste the feed URL if the site has one")
        feed_url = found.json()[0]["url"]
        r = c.post("/feeds", json={"feed_url": feed_url, "category_id": _category_id(c, topic)})
        _tidy_title(c, r, feed_url)
        if r.status_code not in (200, 201):
            msg = r.json().get("error_message", r.text) if r.headers.get("content-type", "").startswith(
                "application/json") else r.text
            raise ValueError(f"Miniflux refused it: {msg[:160]}")
        return {"title": found.json()[0].get("title") or feed_url, "feed_url": feed_url}
