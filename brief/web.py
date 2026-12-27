"""brief's web app: the reading UI and the small JSON API an assistant (Hermes) uses."""
import asyncio
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
import numpy as np
from fastapi import Depends, FastAPI, Form, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import config, db, llm, miniflux, rank, worker

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("brief.web")
HERE = Path(__file__).parent
API_TOKEN = os.environ.get("BRIEF_API_TOKEN", "")
PUBLIC_URL = os.environ.get("BRIEF_PUBLIC_URL", "").rstrip("/")
TZ = ZoneInfo(os.environ.get("TZ", "UTC"))
FEED_SIZE = 30


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()
    task = None if os.environ.get("BRIEF_NO_WORKER") else asyncio.create_task(worker.run_forever())
    yield
    if task:
        task.cancel()


app = FastAPI(title="brief", lifespan=lifespan, docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")


def _same_origin(request: Request) -> bool:
    """Whether a browser sent this from brief's own pages. Clients that send neither header are not browsers."""
    if site := request.headers.get("sec-fetch-site"):
        return site in ("same-origin", "none")
    if origin := request.headers.get("origin"):  # plain http: browsers leave Sec-Fetch-Site out
        return urlsplit(origin).netloc in {request.headers.get("host"), urlsplit(PUBLIC_URL).netloc} - {"", None}
    return True


@app.middleware("http")
async def block_cross_site_writes(request: Request, call_next):
    """CSRF: the proxy's login cookie must not let other sites vote or edit sources. /api/* needs a token."""
    if request.method == "POST" and not request.url.path.startswith("/api/") and not _same_origin(request):
        return PlainTextResponse("cross-site request blocked", 403)
    return await call_next(request)


def _ago(ts: float) -> str:
    d = time.time() - ts
    if d < 3600:
        return f"{max(1, int(d // 60))}m ago"
    if d < 86400:
        return f"{int(d // 3600)}h ago"
    return datetime.fromtimestamp(ts, TZ).strftime("%b %d")


templates.env.filters["ago"] = _ago
_TABLE_RULE = re.compile(r"^\|(\s*:?-+:?\s*\|)+$")


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip()[1:-1].split("|")]


def blocks(text: str | None) -> list[dict]:
    """Split stored article text into paragraphs and tables (extraction writes a table as `| a | b |` lines)."""
    lines = [ln.strip() for ln in (text or "").split("\n") if ln.strip()]
    out: list[dict] = []
    table = None
    for i, line in enumerate(lines):
        if not (len(line) > 1 and line[0] == "|" and line[-1] == "|" and (table or len(_cells(line)) > 1)):
            table = None
            out.append({"p": line})
        elif _TABLE_RULE.match(line):
            continue
        elif i + 1 < len(lines) and _TABLE_RULE.match(lines[i + 1]):  # a header row starts a new table
            table = {"head": _cells(line), "rows": []}
            out.append(table)
        else:
            if table is None:
                table = {"head": [], "rows": []}
                out.append(table)
            table["rows"].append(_cells(line))
    return out


templates.env.filters["blocks"] = blocks


def _read_min(a) -> int:
    return a["read_min"] or max(1, round(len((a["text"] or "").split()) / 230))


templates.env.globals["read_min"] = _read_min

COLS = ("id, url, title, feed_title, category, comments_url, published, points, excerpt, image, summary, "
        "why, tags, read_min, score, explore, vote, saved, opened_at, text")


def feed_rows(c, where: str, order: str, args=(), limit=FEED_SIZE):
    return c.execute(f"SELECT {COLS} FROM articles WHERE {where} ORDER BY {order} LIMIT ?",
                     (*args, limit)).fetchall()


# ---------------------------------------------------------------- pages
@app.get("/", response_class=HTMLResponse)
def for_you(request: Request):
    with db.tx() as c:
        week = time.time() - 7 * 86400
        main = feed_rows(c, "vote = 0 AND score IS NOT NULL AND explore = 0 AND published > ?",
                         "(summary IS NOT NULL) DESC, score DESC", (week,))
        explore = feed_rows(c, "vote = 0 AND explore = 1 AND published > ?", "score DESC", (week,), 4)
        learned = c.execute("SELECT COUNT(*) FROM articles WHERE vote != 0").fetchone()[0]
    items = list(main)
    for i, e in enumerate(explore):  # one "outside your bubble" pick every ~8 cards
        items.insert(min(len(items), 7 + i * 8), e)
    return templates.TemplateResponse(request, "feed.html", {"items": items, "tab": "foryou",
                                                             "learned": learned})


@app.get("/saved", response_class=HTMLResponse)
def saved(request: Request):
    with db.tx() as c:
        items = feed_rows(c, "saved = 1", "published DESC", limit=200)
    return templates.TemplateResponse(request, "feed.html", {"items": items, "tab": "saved"})


@app.get("/liked", response_class=HTMLResponse)
def liked(request: Request):
    with db.tx() as c:
        items = feed_rows(c, "vote = 1", "voted_at DESC", limit=200)
    return templates.TemplateResponse(request, "feed.html", {"items": items, "tab": "liked"})


@app.get("/a/{aid}", response_class=HTMLResponse)
def article(request: Request, aid: int):
    with db.tx() as c:
        rows = feed_rows(c, "id = ?", "id", (aid,), 1)
        if not rows:
            raise HTTPException(404)
        if not rows[0]["opened_at"]:
            c.execute("UPDATE articles SET opened_at=? WHERE id=?", (time.time(), aid))
            try:
                miniflux.mark_read(aid)
            except httpx.HTTPError as e:  # reading must not depend on Miniflux being up
                log.warning("mark_read %s failed: %s", aid, e)
    return templates.TemplateResponse(request, "article.html", {"a": rows[0]})


def _vote(aid: int, vote: int) -> None:
    with db.tx() as c:
        row = c.execute("SELECT vote, saved FROM articles WHERE id=?", (aid,)).fetchone()
        if not row:
            raise HTTPException(404)
        vote = 0 if row["vote"] == vote else vote  # tapping the same thumb again undoes it
        c.execute("UPDATE articles SET vote=?, voted_at=? WHERE id=?", (vote, time.time(), aid))
        try:
            miniflux.set_starred(aid, vote == 1 or bool(row["saved"]), bool(row["saved"]) or row["vote"] == 1)
        except httpx.HTTPError as e:  # the vote counts even if Miniflux is down
            log.warning("star sync %s failed: %s", aid, e)
        rank.rescore(c)  # the feed reflects the vote on the next page load


@app.post("/a/{aid}/vote/{vote}", response_class=HTMLResponse)
def vote(request: Request, aid: int, vote: int, where: str = Form("feed")):
    if vote not in (-1, 1):
        raise HTTPException(400)
    _vote(aid, vote)
    with db.tx() as c:
        a = feed_rows(c, "id = ?", "id", (aid,), 1)[0]
    if where == "feed" and a["vote"] == -1:
        return templates.TemplateResponse(request, "_gone.html", {"a": a})
    if where == "undo":  # restore the whole card in the feed
        return templates.TemplateResponse(request, "_card.html", {"a": a})
    return templates.TemplateResponse(request, "_actions.html", {"a": a, "where": where})


@app.post("/a/{aid}/save", response_class=HTMLResponse)
def save(request: Request, aid: int, where: str = Form("feed")):
    with db.tx() as c:
        c.execute("UPDATE articles SET saved = 1 - saved WHERE id=?", (aid,))
        a = feed_rows(c, "id = ?", "id", (aid,), 1)[0]
    return templates.TemplateResponse(request, "_actions.html", {"a": a, "where": where})


@app.get("/sources", response_class=HTMLResponse)
def sources(request: Request, added: str = "", error: str = ""):
    try:
        fl = sorted(miniflux.feeds(), key=lambda f: ((f.get("category") or {}).get("title", ""),
                                                     f["title"].lower()))
        err = error
    except Exception as e:  # noqa: BLE001
        fl, err = [], f"Miniflux is not reachable: {e}"
    return templates.TemplateResponse(request, "sources.html", {
        "feeds": fl, "added": added, "error": err, "tab": "sources",
        "topics": list(config.load()["interests"]) + ["Suggested"]})


@app.post("/sources")
def add_source(url: str = Form(...), topic: str = Form("Suggested")):
    try:
        f = miniflux.add_source(url, topic)
        return RedirectResponse(f"/sources?added={f['title']}", status_code=303)
    except Exception as e:  # noqa: BLE001
        return RedirectResponse(f"/sources?error={str(e)[:200]}", status_code=303)


@app.post("/sources/{fid}/delete")
def delete_source(fid: int):
    miniflux.delete_feed(fid)
    return RedirectResponse("/sources", status_code=303)


@app.get("/healthz")
def healthz():
    return {"ok": True}


# ---------------------------------------------------------------- API (assistant)
def require_token(authorization: str = Header("")):
    if not API_TOKEN or authorization != f"Bearer {API_TOKEN}":
        raise HTTPException(401)


def _json(a) -> dict:
    return {"id": a["id"], "title": a["title"], "url": a["url"], "source": a["feed_title"],
            "brief_url": f"{PUBLIC_URL}/a/{a['id']}", "summary": a["summary"], "why": a["why"],
            "tags": a["tags"], "read_min": _read_min(a), "published": int(a["published"]),
            "vote": a["vote"], "saved": bool(a["saved"])}


@app.get("/api/top", dependencies=[Depends(require_token)])
def api_top(n: int = 5, days: float = 2):
    with db.tx() as c:
        rows = feed_rows(c, "vote = 0 AND score IS NOT NULL AND published > ?", "score DESC",
                         (time.time() - days * 86400,), min(n, 20))
    return [_json(a) for a in rows]


@app.get("/api/search", dependencies=[Depends(require_token)])
def api_search(q: str, n: int = 5, days: float = 30):
    qv = np.asarray(llm.embed([q])[0], dtype=np.float32)
    qv /= np.linalg.norm(qv) or 1
    with db.tx() as c:
        sims = []
        for r in c.execute("SELECT id, emb FROM articles WHERE emb IS NOT NULL AND published > ?",
                           (time.time() - days * 86400,)):
            e = db.from_blob(r["emb"])
            sims.append((float(e @ qv) / (float(np.linalg.norm(e)) or 1.0), r["id"]))
        best = [aid for _, aid in sorted(sims, reverse=True)[:min(n, 20)]]
        rows = {a["id"]: a for aid in best for a in feed_rows(c, "id = ?", "id", (aid,), 1)}
    return [_json(rows[aid]) for aid in best if aid in rows]


@app.post("/api/articles/{aid}/vote", dependencies=[Depends(require_token)])
def api_vote(aid: int, body: dict):
    v = int(body.get("vote", 0))
    if v not in (-1, 1):
        raise HTTPException(400, "vote must be 1 or -1")
    _vote(aid, v)
    return {"ok": True}


@app.post("/api/sources", dependencies=[Depends(require_token)])
def api_add_source(body: dict):
    try:
        return miniflux.add_source(body["url"], body.get("topic") or "Suggested")
    except ValueError as e:
        raise HTTPException(422, str(e)) from e


def in_quiet_hours(hour: int, start: int, end: int) -> bool:
    """Quiet window [start, end) in local hours; wraps past midnight when start > end."""
    return (hour >= start or hour < end) if start > end else (start <= hour < end)


@app.get("/api/notify", dependencies=[Depends(require_token)])
def api_notify(claim: bool = True):
    """Articles worth interrupting the reader for, right now. Claiming marks them notified.
    Limits: quiet hours, max per day, min gap between pings, a relative quality bar."""
    n = config.load()["notify"]
    now = datetime.now(TZ)
    if in_quiet_hours(now.hour, *n["quiet_hours"]):
        return []
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    with db.tx() as c:
        sent = c.execute("SELECT COUNT(*), MAX(notified_at) FROM articles WHERE notified_at > ?",
                         (day_start,)).fetchone()
        if sent[0] >= n["max_per_day"] or (sent[1] and time.time() - sent[1] < n["min_gap_hours"] * 3600):
            return []
        bar = rank.notify_threshold(c)
        if bar is None:
            return []
        rows = feed_rows(c, "vote = 0 AND notified_at IS NULL AND opened_at IS NULL AND summary IS NOT NULL "
                            "AND explore = 0 AND score >= ? AND published > ?", "score DESC",
                         (bar, time.time() - 2 * 86400), max(0, min(2, n["max_per_day"] - sent[0])))
        if claim:
            for a in rows:
                c.execute("UPDATE articles SET notified_at=? WHERE id=?", (time.time(), a["id"]))
    return [_json(a) for a in rows]


@app.get("/api/catchup", dependencies=[Depends(require_token)])
def api_catchup(hours: float = 24, n: int = 3, claim: bool = True):
    """Morning catch-up: the best unseen articles of the last `hours`, above the notify bar.
    Ignores quiet hours, daily cap and min gap (the caller picks the time). Claiming marks them
    notified, which deliberately counts toward the day's cap/min gap: fewer pings after a catch-up."""
    with db.tx() as c:
        bar = rank.notify_threshold(c)
        if bar is None:
            return []
        rows = feed_rows(c, "vote = 0 AND notified_at IS NULL AND opened_at IS NULL AND summary IS NOT NULL "
                            "AND explore = 0 AND score >= ? AND published > ?", "score DESC",
                         (bar, time.time() - hours * 3600), max(1, min(5, n)))
        if claim:
            for a in rows:
                c.execute("UPDATE articles SET notified_at=? WHERE id=?", (time.time(), a["id"]))
    return [_json(a) for a in rows]
