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


TABLES = ("Intro.\n| Gear | Buy |\n|---|---|\n| ESP8266 board | Amazon |\n| OLED screen | Amazon |\n"
          "| Gear | Buy |\n|---|---|\n| Dimmer <b>switch</b> | Amazon |\nOutro | with a pipe.")


def test_blocks_turn_pipe_rows_into_tables():
    from brief.web import blocks
    assert blocks(TABLES) == [
        {"p": "Intro."},
        {"head": ["Gear", "Buy"], "rows": [["ESP8266 board", "Amazon"], ["OLED screen", "Amazon"]]},
        {"head": ["Gear", "Buy"], "rows": [["Dimmer <b>switch</b>", "Amazon"]]},
        {"p": "Outro | with a pipe."},
    ]
    assert blocks("| a | b |\n| c | d |") == [{"head": [], "rows": [["a", "b"], ["c", "d"]]}]
    assert blocks("| not a table |") == [{"p": "| not a table |"}]
    assert blocks(None) == []


def test_article_renders_tables(fresh_db, monkeypatch):
    from fastapi.testclient import TestClient

    from brief import miniflux, web
    monkeypatch.setattr(miniflux, "mark_read", lambda aid: None)
    with fresh_db.tx() as c:
        add(c, fresh_db, 1, [1, 0, 0])
        c.execute("UPDATE articles SET text=?", (TABLES,))
    page = TestClient(web.app).get("/a/1").text
    assert page.count("<table>") == 2 and "<th>Gear</th>" in page and "<td>OLED screen</td>" in page
    assert "|---|" not in page and "Dimmer &lt;b&gt;switch&lt;/b&gt;" in page


def test_api_catchup(fresh_db, monkeypatch):
    from fastapi.testclient import TestClient

    from brief import web
    db = fresh_db
    monkeypatch.setattr(web, "API_TOKEN", "t")
    monkeypatch.setattr(web, "in_quiet_hours", lambda *a: True)   # it's 07:00: /api/notify stays silent
    now = time.time()
    with db.tx() as c:
        for i in range(100):                                      # read history; bar = 99 at the 0.9 percentile
            add(c, db, 1000 + i, [1, 0, 0])
            c.execute("UPDATE articles SET score=?, summary='s', opened_at=1 WHERE id=?", (i, 1000 + i))
        good = {1: 104, 2: 103, 3: 102, 4: 101}
        bad = {10: "opened_at=1", 11: "notified_at=1", 12: "explore=1", 13: "summary=NULL", 14: "vote=1",
               15: f"published={now - 30 * 3600}"}
        for aid, score in [*good.items(), *((aid, 110) for aid in bad)]:
            add(c, db, aid, [1, 0, 0])
            c.execute("UPDATE articles SET score=?, summary='s' WHERE id=?", (score, aid))
        for aid, sql in bad.items():
            c.execute(f"UPDATE articles SET {sql} WHERE id=?", (aid,))
    client = TestClient(web.app)
    auth = {"Authorization": "Bearer t"}
    assert client.get("/api/catchup").status_code == 401
    assert client.get("/api/notify", headers=auth).json() == []
    peek = client.get("/api/catchup?n=10&claim=false", headers=auth).json()
    assert [a["id"] for a in peek] == [1, 2, 3, 4]                # n clamped to 5; only 4 qualify
    got = client.get("/api/catchup?n=2", headers=auth).json()
    assert [a["id"] for a in got] == [1, 2] and set(got[0]) >= {"title", "url", "brief_url", "summary"}
    with db.tx() as c:
        assert {r["id"] for r in c.execute("SELECT id FROM articles WHERE notified_at > 1")} == {1, 2}
    assert [a["id"] for a in client.get("/api/catchup?n=0", headers=auth).json()] == [3]
    assert [a["id"] for a in client.get("/api/catchup", headers=auth).json()] == [4]
    assert client.get("/api/catchup", headers=auth).json() == []


@pytest.mark.parametrize("headers,allowed", [
    ({}, True),
    ({"Sec-Fetch-Site": "same-origin", "Origin": "https://behind-a-proxy.example"}, True),
    ({"Sec-Fetch-Site": "cross-site"}, False),
    ({"Sec-Fetch-Site": "same-site"}, False),
    ({"Origin": "http://testserver"}, True),
    ({"Origin": "https://brief.example"}, True),
    ({"Origin": "https://evil.example"}, False),
    ({"Origin": "null"}, False),
])
def test_cross_site_posts_are_blocked(monkeypatch, headers, allowed):
    from fastapi.testclient import TestClient

    from brief import miniflux, web
    deleted = []
    monkeypatch.setattr(web, "PUBLIC_URL", "https://brief.example")
    monkeypatch.setattr(miniflux, "delete_feed", deleted.append)
    r = TestClient(web.app).post("/sources/7/delete", headers=headers, follow_redirects=False)
    assert (r.status_code, deleted) == ((303, [7]) if allowed else (403, []))
