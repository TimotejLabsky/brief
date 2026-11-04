import os
import time

import numpy as np
import pytest

os.environ.setdefault("BRIEF_NO_WORKER", "1")


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    from brief import config, db
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "t.db"))
    config.load.cache_clear()
    monkeypatch.setenv("BRIEF_CONFIG", str(tmp_path / "missing.yaml"))
    db.init()
    return db


def add(c, db, aid, vec, feed=1, vote=0, published=None):
    c.execute("INSERT INTO articles(id,url,title,feed_id,published,fetched_at,emb,vote) VALUES(?,?,?,?,?,?,?,?)",
              (aid, f"https://x/{aid}", f"t{aid}", feed, published or time.time(), time.time(),
               db.to_blob(np.asarray(vec, dtype=np.float32)), vote))


@pytest.mark.parametrize("given,expected", [
    ("r/rust", "https://www.reddit.com/r/rust/top/.rss?t=day"),
    ("https://www.reddit.com/r/selfhosted/", "https://www.reddit.com/r/selfhosted/top/.rss?t=day"),
    ("medium.com/tag/kubernetes", "https://medium.com/feed/tag/kubernetes"),
    ("https://medium.com/@someone", "https://medium.com/feed/@someone"),
    ("https://medium.com/feed/tag/llm", "https://medium.com/feed/tag/llm"),
    ("blog.example.com", "https://blog.example.com"),
])
def test_normalize_source_url(given, expected):
    from brief.miniflux import normalize_source_url
    assert normalize_source_url(given) == expected


@pytest.mark.parametrize("hour,quiet", [(23, True), (2, True), (7, True), (8, False), (12, False), (21, False)])
def test_quiet_hours_wrap_midnight(hour, quiet):
    from brief.web import in_quiet_hours
    assert in_quiet_hours(hour, 22, 8) is quiet


def test_votes_move_the_ranking(fresh_db):
    from brief import rank
    db = fresh_db
    with db.tx() as c:
        add(c, db, 1, [1, 0, 0], vote=1)        # liked: "kubernetes"
        add(c, db, 2, [0, 1, 0], vote=-1)       # disliked: "crypto"
        add(c, db, 3, [0.9, 0.1, 0])            # similar to liked
        add(c, db, 4, [0.1, 0.9, 0])            # similar to disliked
        rank.rescore(c)
        s = {r["id"]: r["score"] for r in c.execute("SELECT id, score FROM articles")}
    assert s[3] > s[4]


def test_source_reputation(fresh_db):
    from brief import rank
    db = fresh_db
    with db.tx() as c:
        for i in range(5):
            add(c, db, 10 + i, [1, 0, 0], feed=7, vote=1)
            add(c, db, 20 + i, [1, 0, 0], feed=8, vote=-1)
        rep = rank.source_reputation(c)
    assert rep[7] > 0 > rep[8]


def test_notify_needs_history(fresh_db):
    from brief import rank
    db = fresh_db
    with db.tx() as c:
        add(c, db, 1, [1, 0, 0])
        rank.rescore(c)
        assert rank.notify_threshold(c) is None   # too little history to judge "interesting"


def test_pages_render_with_real_looking_articles(fresh_db, monkeypatch):
    """Every page must render for articles with tags, summaries, images and votes."""
    from fastapi.testclient import TestClient

    from brief import miniflux, web
    db = fresh_db
    monkeypatch.setattr(miniflux, "feeds", lambda: [{"id": 1, "title": "HN", "feed_url": "https://x/rss",
                                                     "category": {"title": "Engineering"}}])
    monkeypatch.setattr(miniflux, "mark_read", lambda aid: None)
    monkeypatch.setattr(miniflux, "set_starred", lambda *a: None)
    with db.tx() as c:
        add(c, db, 1, [1, 0, 0])
        add(c, db, 2, [0, 1, 0])
        c.execute("UPDATE articles SET tags='local-llm,qwen,mlx', summary='s', why='w', feed_title='HN', "
                  "image='https://x/i.png', text='para one\npara two', score=0.5")
    client = TestClient(web.app)
    for path in ("/", "/saved", "/liked", "/sources", "/a/1"):
        r = client.get(path)
        assert r.status_code == 200, (path, r.text[:300])
    assert client.post("/a/1/vote/1", data={"where": "feed"}).status_code == 200
    assert client.post("/a/2/vote/-1", data={"where": "feed"}).status_code == 200
    assert client.post("/a/2/vote/-1", data={"where": "undo"}).status_code == 200
    assert client.post("/a/1/save", data={"where": "article"}).status_code == 200
