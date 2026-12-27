# brief

A personal tech reading feed that learns what you like. Calm, Medium-style reading UI with dark
mode; 👍 / 👎 / save teach it your taste; the best articles get a short "why it matters" summary.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/feed-dark.webp">
  <img src="docs/screenshots/feed-light.webp" alt="The For you feed: ranked articles with a one-line reason to read each" width="720">
</picture>

<details>
<summary>More screenshots</summary>

| Article | Sources |
|---|---|
| <img src="docs/screenshots/article.webp" alt="Reading view with the In brief summary" width="400"> | <img src="docs/screenshots/sources.webp" alt="Sources grouped by topic" width="400"> |

| Saved | Phone | Phone, dark |
|---|---|---|
| <img src="docs/screenshots/saved.webp" alt="Saved articles" width="400"> | <img src="docs/screenshots/mobile-feed.webp" alt="The feed on a phone" width="200"> | <img src="docs/screenshots/mobile-article.webp" alt="An article on a phone in dark mode" width="200"> |

Sample data: real Hacker News stories with hand-written summaries and placeholder thumbnails. The article shown is
[Frontier AI arrives in laptop-sized open models approximately 11 months later](https://epoch.ai/data-insights/laptop-open-models-eci-gap)
by Avery Yen, Epoch AI ([CC BY](https://creativecommons.org/licenses/by/4.0/)).

</details>

```
 sources ──► Miniflux ──────► brief ─────────────► you (web UI, phone first)
 (RSS, HN,   fetching,        embeds every article,  👍 👎 save → taste profile
  Reddit,    full text,       ranks by your taste,   └─ optional pings via /api/notify
  Medium…)   back-off         summarises the best
```

- **Miniflux** does the plumbing (fetching, full-text extraction, rate limits). Its UI is never needed.
- **Ranking**: each article is embedded; your likes, saves and opens pull the profile, dislikes push
  it away; feeds earn a reputation from your votes; freshness and popularity add a little.
  A few slots per page are "outside your usual" so the feed does not become an echo chamber.
- **LLM**: any OpenAI-compatible endpoint (Ollama, LiteLLM, vLLM, OpenAI). Embeddings for all
  articles; chat summaries only for the top few per cycle.
- **Sources**: paste a site, feed, `r/subreddit` or Medium tag/author on the Sources page.

## Run it

```sh
cp config.example.yaml config.yaml      # your interests + starter sources
cat > .env <<EOF
MINIFLUX_PASSWORD=$(openssl rand -hex 16)
LLM_BASE_URL=http://host.docker.internal:11434/v1
EMBED_MODEL=nomic-embed-text
SUMMARY_MODEL=llama3.1
EOF
docker compose up -d                    # → http://localhost:8000
```

brief has no login of its own, so compose only listens on localhost. To reach it from elsewhere, put it behind your reverse proxy's auth (e.g. Authentik/Authelia
forward-auth) and keep `/api/*` for trusted callers (`BRIEF_API_TOKEN`).

## Configuration

| Env | Default | |
|---|---|---|
| `MINIFLUX_URL` / `MINIFLUX_USERNAME` / `MINIFLUX_PASSWORD` | `http://miniflux:8080` | Miniflux API |
| `LLM_BASE_URL` / `LLM_API_KEY` | `http://localhost:4000/v1` | OpenAI-compatible endpoint |
| `EMBED_MODEL` / `SUMMARY_MODEL` | `text-embedding-3-small` / `gpt-4o-mini` | |
| `BRIEF_CONFIG` | `config.yaml` | interests, starter sources, notification limits |
| `BRIEF_DB` | `brief.db` | SQLite file (votes, embeddings, summaries) |
| `BRIEF_API_TOKEN` | – | bearer token for `/api/*` (empty = API disabled) |
| `BRIEF_PUBLIC_URL` | – | used in links returned by the API |
| `BRIEF_CYCLE_SECONDS` | `600` | how often new articles are pulled and ranked |
| `TZ` | `UTC` | for quiet hours |

## API (for assistants / bots)

`Authorization: Bearer $BRIEF_API_TOKEN`

- `GET /api/top?n=5&days=2` — best unread articles
- `GET /api/search?q=…&n=5` — semantic search over the last 30 days
- `POST /api/articles/{id}/vote` `{"vote": 1 | -1}`
- `POST /api/sources` `{"url": "…", "topic": "AI"}`
- `GET /api/notify` — articles worth interrupting you for right now (respects quiet hours,
  daily cap, minimum gap; claiming marks them sent)
- `GET /api/catchup?hours=24&n=3` — morning catch-up: best unseen above-bar articles, ignores quiet
  hours/cap/gap; claiming marks them sent (and counts toward the day's pings)

## Develop

```sh
uv sync && uv run pytest && uv run ruff check .
uv run uvicorn brief.web:app --reload
```

## License

[MIT](LICENSE)
