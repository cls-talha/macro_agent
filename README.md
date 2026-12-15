# Macro trading intelligence desk

Read-only macro research built with LangGraph. Four parallel analysts cover economic releases, COT and LF positioning, news, and bank research. Synthesis reports findings, disagreements and source IDs. Python supplies the numeric appendix. Citation validation checks known IDs and rejects digits in narrative claims, with two repair attempts. Human review is still needed to verify interpretation.

## Start

Requires Python 3.11+. From this directory:

    python -m venv .venv
    source .venv/bin/activate
    pip install -r requirements.txt
    python -m macro_agent.desk sync
    python -m macro_agent.desk health
    python -m macro_agent.desk brief --currency JPY --days 30 --provider local
    python -m streamlit run macro_agent/dashboard.py

The workspace already has a populated SQLite store and a private .env for the read-only Supabase connection. For a fresh installation, copy .env.example to .env and populate it. data/ and .env are ignored by Git. The original JSON-file CLI remains available with python -m macro_agent examples/jpy.json --currency JPY.

## Sources

| Input | How it enters the desk |
|---|---|
| Supabase positioning | Cursor-paginated reads of commodity_cot, cot_current_week_overview, cot_leveraged_funds_breakdown and cot_detailed_breakdown. All supplied numeric fields retain their source names. Stable keys use collection, instrument and report date. |
| Calendar | Official BEA iCalendar schedule. For released data, put a JSON array in data/calendar using the Item format in examples/jpy.json. Include actual, forecast, previous and unit. The schedule itself supplies no consensus or actual values. |
| News and squawk | ECB press and BBC Business RSS. Add licensed RSS/Atom feeds to news_feeds in desk.toml. Tags use currency and central-bank aliases. |
| Bank PDFs | Put a text-searchable PDF and same-stem JSON metadata file in data/research. The worker indexes overlapping page-local chunks. The supplied MUFG Asia FX Weekly is from November 20, 2026. Use a date window covering its publication date. |
| Research metadata | Required keys are bank, published_at (with offset) and currencies. Optional title and url control the citation. With no URL the citation opens the local PDF. |

The desk preserves the first local receipt time. For Supabase, created_at is the earliest availability proxy provided by the input, while report_date identifies the positioning week. For the historical MUFG example the sidecar uses end of the publication day in Hong Kong as a conservative proxy. Calendar timestamps describe scheduled events. Commodity rows without a currency match can be queried by instrument name via the CLI.

## Models and retrieval

For local inference, start Ollama and run ollama pull qwen2.5:7b. For hosted inference set OPENAI_API_KEY in .env and select --provider api. The selected provider receives matching public macro records and research excerpts. Keep private account or portfolio data out of the intake folders.

Add a section in providers.toml with model, url and an optional key_env. Set an explicit LiteLLM route for native providers, for example route = "anthropic/claude-sonnet-4-5" with key_env = "ANTHROPIC_API_KEY". OpenAI-compatible routes are inferred for existing profiles.

Research retrieval filters by currency and date and ranks with BM25. For hybrid semantic retrieval and near-duplicate urgent headlines, pull an embedding model with ollama pull nomic-embed-text and set EMBED_MODEL=nomic-embed-text. Embeddings are cached by model and content. Set IMPACT_PROVIDER to a short-timeout model profile for ambiguous news. Urgent rule matches skip the LLM.

## Scheduled briefs and alerts

    python -m macro_agent.desk worker --provider local

Run one worker. desk.toml sets the polling interval, currencies, local start hour and timezone. The worker saves one daily brief per currency and a weekly brief on Fridays. The dashboard reads these saved reports and accepts questions. Source failures are isolated and recorded in health. A news alert includes its source, link, trust label and arrival delay. Telegram delivery requires TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID. Historical headlines remain available in the dashboard; only fresh ones qualify for push. Telegram delivery can repeat after a crash between remote acceptance and local acknowledgement.

## Postgres, Redis and tracing

SQLite runs without services. For PostgreSQL, configure POSTGRES_PASSWORD and DATABASE_URL in .env and run docker compose up -d db redis. A subsequent sync populates that store. The pgvector image stores optional native embeddings. Set REDIS_URL to emit bounded ingestion events to macro:ingest. The database holds the durable alert queue. For local Langfuse v2 set strong NEXTAUTH_SECRET and LANGFUSE_SALT values, then run docker compose --profile tracing up -d. Create a Langfuse project and set LANGFUSE_HOST, LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY. Traces record latency and token counts with input/output capture disabled.

## Historical evaluation

    python -m macro_agent.desk replay --labels labels.json --currency JPY
    python -m macro_agent.desk replay --labels labels.json --with-briefs --provider local

Supply an array of objects with item (same schema as intake), important (boolean), received_at (timestamp with offset), and optionally observed_move (your recorded pair movement). Use held-out weeks. Replay uses an isolated database in arrival order, checks high-impact matches, repeated stories, delay and hourly limits. It reports precision, recall and median delay. With --with-briefs it also returns daily and Friday weekly reports for observed dates alongside supplied movement labels. Relate the result to actual movement using those labels. Historical snapshots should contain the values available at the time.

    python -m unittest discover -s tests

Inspect real figures without running a model:

    python -m macro_agent.desk evidence --currency JPY --days 30

For Promptfoo model regressions, activate the Python environment, choose EVAL_PROVIDER and run promptfoo eval -c evals/promptfooconfig.yaml. Supply higher_is ("positive" or "negative") on calendar inputs where you have established an event-specific direction convention. Unmapped events retain their arithmetic surprise.

## Weekly archive and catch-up

Run the publisher worker alongside the dashboard:

    .venv/bin/python -m macro_agent.weekly --watch

The worker and **Refresh all sources** check the same configured sources, including Supabase COT when configured, calendars, news feeds, central banks, and public bank PDFs. The worker waits 15 minutes between completed runs. Research publishers include OCBC, MUFG, Scotiabank, Danske Bank, Citigroup, Westpac, National Bank of Canada, ANZ, TD, BNZ, Mizuho, RBC and KBC. Each run checks weekly issues from this and the preceding week and the latest available Mizuho, RBC and KBC monthly outlooks. Publisher indexes may list only the current edition. Dated PDFs are reused locally. For rolling PDF URLs, Citi and National Bank of Canada send conditional requests when the publisher supplies validators. A publisher without validators may require another PDF transfer to identify the issue. Completed PDF indexes are recorded per database, so an existing archive is checked once on upgrade. Side-by-side instances should share PostgreSQL for persistent storage. Original PDFs and metadata persist in data/research. The public calendar export can omit actuals. FinancialJuice RSS is a rolling window. Previously archived records remain searchable after the publisher drops them. A stopped worker resumes by checking available publisher records on restart.

RBNZ conference collection uses the bank's Media conferences page, which contains multiple meetings. The collector matches the transcript to the archived policy decision and keeps that meeting's opening and Q&A. When direct access fails, it requests the official page through Exa with a separate conference cooldown (`exa_interval_hours`, default 12 hours). A successfully archived meeting is reused. Indexed release bodies retain their source label in the archive. Citi also checks dated CIO bulletins and verifies the cover date. BNZ opens its public research index and PDF links in system Chromium via Playwright. Community Cloud installs Chromium from `packages.txt`.

Use **Full research PDFs** to read or download a complete report across economies. **News catch-up** shows the selected week's source links and lets you mark headlines as reviewed. The central-bank filter includes press releases, policy decisions and speeches. The live worker publishes last-check times and failures under feed coverage. Bank report dates use the publisher's stated publication day; midnight is a date-only placeholder.

**Refresh activity** in the sidebar shows timestamped discovery, download, indexing, archive, skip, and failure events. Manual refresh streams the current steps. **Reload log** reads the latest worker or dashboard progress from the database. Each origin keeps its last 500 events. Interactive terminals color each stage. Use `NO_COLOR=1` for plain logs or `FORCE_COLOR=1` to force ANSI colors. A running systemd worker writes its full log to the journal:

    journalctl --user -u macro-desk-weekly.service -f -o cat

The worker checks for arrivals on each poll. Corrected same-date editions detected on the rolling Citi and National Bank of Canada URLs are archived separately. A publisher outage appears in the refresh log and is checked again on the next poll. To see an external worker's results on Streamlit Cloud, configure both processes with the same PostgreSQL database.

This workspace also includes deploy/macro-desk-weekly.service for user-level systemd supervision. When enabled, inspect it with systemctl --user status macro-desk-weekly and journalctl --user -u macro-desk-weekly. Run only one copy of the worker. Its lock prevents overlapping refreshes.

## Observe an agent run

Open **Traces** in the dashboard after asking a question. For live observation, open a second dashboard tab, turn on **Live updates**, and select the new run. The timeline shows retrieval, parallel analysts, model calls, synthesis attempts, validation, and elapsed milliseconds. Token counts appear when the provider reports them. Streaming model calls also record time to first token. The evidence table lists record IDs, kinds and sources.

Dashboard queries, CLI briefs, and scheduled briefs write one JSONL file per run in data/traces (override with MACRO_TRACE_DIR). Each line is written as the event occurs. The file captures execution metadata; model prompts, answers and source bodies are omitted. Runs without an end event may still be active or may have been interrupted. The Traces tab lists the latest 100 files and can export the selected timeline as JSON.

## Conversation state, routing and LangSmith

In Briefs & questions, expand Memory, routing and cost controls. The dashboard keeps four recent verified turns per economy and selected week within the browser session and supplies up to three to follow-up questions. Clear the conversation to reset its memory and cached answers. The 32-entry cache checks the question, conversation context, selected evidence, model configuration, routing and token limit before reuse. A cache hit skips inference. Partial answers and evidence fallbacks are not cached.

The analyst provider handles the four desks. The answer provider handles synthesis and validation repairs. Each model call has a configurable output token cap; this is not a currency-denominated spending limit. Routing, memory usage and cache hits appear in local traces.

For hosted LangSmith graph traces, set LANGSMITH_API_KEY, LANGSMITH_TRACING=true, LANGSMITH_ENDPOINT=https://api.smith.langchain.com, LANGSMITH_AGENT_ID=macro-agent and LANGSMITH_AGENT_ENVIRONMENT=local in .env and restart the dashboard. Inputs and outputs default to hidden for dashboard questions. Local JSONL tracing continues independently. LangSmith receives graph execution for cache misses.

## Streamlit Community Cloud

Deploy the GitHub repository using `streamlit_app.py` as the main file and Python 3.11 in Advanced settings. Keep the root requirements.txt, packages.txt, desk.toml, providers.toml, .streamlit/config.toml and the macro_agent package (including its CSS and conference notes) in the repository. Paste the settings you use from .streamlit/secrets.example.toml into the Cloud Secrets panel. Choose private app access if this is your personal research desk; viewers share the archive, refresh action, and configured API budget.

Select `gemini` for Google Gemini using GEMINI_API_KEY in Cloud Secrets. The hosted UI selects Gemini automatically when its key is configured and OPENAI_API_KEY is absent. Configure OPENAI_API_KEY for generated answers, or configure LOCAL_MODEL_URL and LOCAL_MODEL_NAME for a separately hosted, network-accessible OpenAI-compatible inference server. LOCAL_MODEL_API_KEY supplies its bearer credential. Official-document overviews can run without a model key. Your workstation's localhost is only accessible when running the local dashboard.

Set SUPABASE_URL and ANON_KEY for read-only COT access. Separately, set DATABASE_URL to a writable PostgreSQL database for durable agent records and archived research PDFs. Use a database or private schema dedicated to the agent with table creation permissions. Without DATABASE_URL the app uses local SQLite and files, which can be lost on a Cloud reboot. With DATABASE_URL, the RBNZ Exa cooldown is shared in PostgreSQL across restarts and workers. Local trace logs live on the instance filesystem. LangSmith tracing is optional.

On first launch, click **Refresh all sources**. This runs collection in the hosted app. Community Cloud does not start the systemd workers or vLLM. For unattended refreshes, run the existing worker separately against the same persistent database. Existing workstation records are not automatically migrated.
