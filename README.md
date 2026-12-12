# The Daily Token

A daily AI newspaper, built by GitHub Actions and served by GitHub Pages at
https://dev.meetgor.com/daily-token/.

## How an edition is made

`python backend/main.py` runs five steps:

1. **Collect** (`backend/sources.py`): Hacker News (Algolia search, Firebase fallback) and
   18 official RSS/Atom feeds, each with a timeout. A dead feed is logged and skipped;
   the run log prints a feed-health table.
2. **Select** (`backend/edition.py`): keep the last 48 hours and AI topics, drop anything
   printed in the last 7 editions, merge the same story across sources, rank it, and give
   it a section by keyword rules.
3. **Fill thin descriptions**: for top stories with no feed text, read the article's meta
   description or opening paragraphs.
4. **Write**: every story first gets rule-based text (headline from the source title,
   1-3 whole sentences from the source's own description). Then `backend/llm.py` asks
   AI models to rewrite it. Every AI result is checked (facts must come from the source,
   no slop words, no em dashes, whole sentences) and kept only if it passes.
5. **Publish**: a sanity gate refuses empty or thin editions, then `backend/render.py`
   writes `docs/archive/YYYY/MM/DD/edition.json` and re-renders every page.

## AI providers

AI is used first, with the rule-based text as the fallback. Providers are rows in
`backend/llm_providers.json`; a row is used only if its key is set as an environment
variable (or repository secret):

| Provider | Secret |
|---|---|
| GitHub Models | none: uses the workflow's `GITHUB_TOKEN` (`models: read`) |
| Groq | `GROQ_API_KEY` |
| Cerebras | `CEREBRAS_API_KEY` |
| Google Gemini | `GEMINI_API_KEY` |
| Mistral | `MISTRAL_API_KEY` |
| OpenRouter (free models only) | `OPENROUTER_API_KEY` (optional `OPENROUTER_MODEL`) |
| Hugging Face router | `HF_TOKEN` (optional `HF_MODEL`) |
| Any OpenAI-compatible API | `LLM_BASE_URL` + `LLM_API_KEY` (optional `LLM_MODEL`) |

Models are discovered from each provider's `/models` list on every run. Success,
failures, rejected output and cooldowns are tracked in `output/llm_health.json`; failing
models sink and are re-tried later. To add a provider, add a row to the JSON file.

## Commands

```bash
pip install -r requirements.txt
python backend/main.py                        # today's edition
python backend/main.py --raw FILE --offline   # replay saved items, no network
python backend/main.py --render-only          # re-render all pages
python backend/backfill_archive.py 2026-10-28 2026-12-11   # rebuild empty days
python backend/check_links.py docs            # every internal link must return 200
python -m unittest discover -s backend/tests  # tests, no network
```

## Monitoring

Each run commits `output/health.json`: whether the edition was published, the gate
reason, the feed-health table and which models wrote what. A failed run fails the
workflow (GitHub emails the repository owner) and publishes nothing.
