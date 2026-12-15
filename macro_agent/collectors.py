"""Read-only source adapters. Publication dates are never inferred from COT as-of dates."""
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from time import sleep

from .evidence import Item, read_items
from .refresh_log import activity

TABLES = {
    "commodity_cot": "report_date commodity long_pos short_pos spread net_pos long_pct short_pct open_interest delta_net delta_long delta_short created_at",
    "cot_current_week_overview": "report_date currency lf_delta am_delta di_delta lf_am_long_positions lf_am_short_positions total_oi delta_long_positions delta_short_positions created_at",
    "cot_leveraged_funds_breakdown": "report_date currency net_positions net_percent net_percent_lf net_pct_lf_delta lf_long_delta lf_short_delta created_at",
    "cot_detailed_breakdown": "report_date currency delta_total_oi delta_lf_oi delta_lf_longs_usd_b delta_lf_shorts_usd_b delta_am_longs_usd_b delta_am_shorts_usd_b am_long_delta am_short_delta created_at",
}
ALIASES = {"USD": ["USD", "US DOLLAR", "FED"], "EUR": ["EUR", "EURO", "ECB"],
           "JPY": ["JPY", "JAPANESE YEN", "YEN", "BOJ"], "CHF": ["CHF", "SWISS FRANC", "SNB"],
           "GBP": ["GBP", "BRITISH POUND", "STERLING", "BOE"], "AUD": ["AUD", "AUSTRALIAN DOLLAR", "RBA"],
           "NZD": ["NZD", "NEW ZEALAND DOLLAR", "RBNZ"], "CAD": ["CAD", "CANADIAN DOLLAR", "BOC"]}


def tags(text):
    return [code for code, names in ALIASES.items()
            if any(re.search(r"\b" + name + r"\b", text.upper()) for name in names)]


def uid(*parts):
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:32]


def fetch(url, data=None, headers=None):
    req = Request(url, data=data, headers=headers or {})
    for attempt in range(3):
        try:
            with urlopen(req, timeout=30) as response:
                return response.read()
        except (HTTPError, URLError, TimeoutError) as exc:
            # Never retry sends, or errors such as a rejected credential.
            transient = not isinstance(exc, HTTPError) or exc.code in {429,500,502,503,504}
            if data is not None or not transient or attempt == 2:
                raise
            sleep(2**attempt)


def cot(table):
    key = os.environ["ANON_KEY"]
    endpoint = os.environ["SUPABASE_URL"].rstrip("/") + "/graphql/v1"
    collection = table + "Collection"
    query = ("query($after: Cursor) { " + collection +
             "(first: 100, after: $after) { pageInfo { hasNextPage endCursor } edges { node { " +
             TABLES[table] + " } } } }")
    cursor = None
    seen = set()
    while True:
        body = json.dumps({"query": query, "variables": {"after": cursor}}).encode()
        result = json.loads(fetch(endpoint, body, {"apikey": key, "Authorization": "Bearer " + key,
                                                  "Content-Type": "application/json"}))
        if result.get("errors"):
            raise ValueError(str([e.get("message") for e in result["errors"]]))
        page = result["data"][collection]
        activity("FETCH", f"{table} · page {1 + len(seen)} received ({len(page['edges'])} rows)")
        for edge in page["edges"]:
            row = edge["node"]
            name = row.get("currency") or row["commodity"]
            metrics = {k: v for k, v in row.items() if k not in
                       ("currency", "commodity", "report_date", "created_at") and v is not None}
            yield Item(id=uid(table, row["report_date"], name), source=table,
                       kind="lf_delta" if table == "cot_current_week_overview" else "cot",
                       published_at=row["created_at"], report_date=row["report_date"],
                       title=f"{name} {table} as of {row['report_date']}",
                       currencies=tags(name) or [name.upper()], measures=metrics)
        if not page["pageInfo"]["hasNextPage"]:
            return
        cursor = page["pageInfo"]["endCursor"]
        if not cursor or cursor in seen:
            raise ValueError("Supabase returned a repeated or missing pagination cursor")
        seen.add(cursor)


def rss(url, default_currency=None, read=fetch):
    import calendar
    import feedparser
    feed = feedparser.parse(read(url))
    if feed.bozo and not feed.entries:
        raise ValueError("Invalid RSS/Atom document")
    for entry in feed.entries:
        stamp = entry.get("published_parsed") or entry.get("updated_parsed")
        title = entry.get("title", "")
        body = re.sub("<[^>]+>", " ", entry.get("summary", ""))
        currencies = tags(title + " " + body)
        if default_currency and (default_currency != "GLOBAL" or not currencies):
            currencies = list(dict.fromkeys(currencies + [default_currency]))
        if stamp and currencies:
            yield Item(id=uid(url, entry.get("id") or entry.link), source=url,
                       kind="news", published_at=datetime.fromtimestamp(calendar.timegm(stamp), timezone.utc),
                       title=title, body=body, url=entry.get("link"), currencies=currencies)


def research(path, identity=None):
    from pypdf import PdfReader
    meta = json.loads(path.with_suffix(".json").read_text())
    reader = PdfReader(path)
    count = 0
    for page, obj in enumerate(reader.pages, 1):
        words = (obj.extract_text() or "").split()
        for start in range(0, len(words), 300):
            chunk = " ".join(words[start:start+320])
            count += 1
            yield Item(id=uid(identity or str(path.resolve()), page, start), kind="research",
                       source=meta["bank"], title=meta.get("title", path.stem), body=chunk,
                       page=page, url=meta.get("url",path.resolve().as_uri()) + f"#page={page}",
                       published_at=meta["published_at"], currencies=meta["currencies"])
    if not count:
        raise ValueError("PDF has no extractable text; supply a searchable PDF")


def indexed_research(path, db):
    """Mark a PDF complete in the same DB transaction as its last chunk."""
    if db is None:
        yield from research(path)
        return
    meta = path.with_suffix(".json").read_bytes()
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256")
    fields = json.loads(meta)
    # HTTP cache validators can change without changing the report or its attribution.
    fields.pop("etag", None)
    fields.pop("modified", None)
    fields.pop("validator_url", None)
    digest.update(json.dumps(fields, sort_keys=True).encode())
    signature = digest.hexdigest()
    row = db.sql("select digest from research_index where name=?", (path.name,)).fetchone()
    if row and row[0] == signature:
        activity("SKIP", f"Already indexed · {path.name}")
        return
    activity("INDEX", f"Extracting pages · {path.name}")
    # Keep IDs for already-ingested archives when upgrading an existing database.
    legacy = str(path.resolve())
    existing = db.sql("select 1 from items where id=?", (uid(legacy, 1, 0),)).fetchone()
    yield from research(path, legacy if existing else path.name)
    db.sql("""insert into research_index values(?,?) on conflict(name) do update
              set digest=excluded.digest""", (path.name, signature))


def sources(config, db=None):
    if os.getenv("SUPABASE_URL"):
        for table in TABLES:
            yield table, lambda table=table: cot(table)
    for cal in config.get("calendar_feeds", []):
        yield cal["url"], lambda cal=cal: calendar_feed(cal)
    for feed in config.get("news_feeds", []):
        yield feed, lambda feed=feed: rss(feed)
    for path in Path(config["calendar_dir"]).glob("*.json"):
        yield str(path), lambda path=path: read_items(path)
    for path in Path(config["research_dir"]).glob("*.pdf"):
        yield str(path), lambda path=path: indexed_research(path, db)


def calendar_feed(config):
    from icalendar import Calendar
    from datetime import time
    from zoneinfo import ZoneInfo
    url = config["url"]
    for event in Calendar.from_ical(fetch(url)).walk("VEVENT"):
        start = event.decoded("DTSTART")
        if not isinstance(start, datetime):
            start = datetime.combine(start, time.min)
        if start.tzinfo is None:
            start = start.replace(tzinfo=ZoneInfo("America/New_York"))
        title = str(event["SUMMARY"])
        yield Item(id=uid(url, str(event["UID"]),start.isoformat()), kind="calendar",
                   title=title, source=url, published_at=start, url=url,
                   currencies=[config["currency"]], body="Scheduled release. Actual value pending.")
