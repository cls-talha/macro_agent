"""Refresh publisher research and weekly market feeds independently of model inference."""
import argparse
import json
import os
import re
import tempfile
import time
import tomllib
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
import requests
from requests.exceptions import HTTPError
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from . import research_publishers as publishers
from .collectors import indexed_research, rss, tags, uid
from .evidence import Item
from .store import Store, now
from .refresh_log import activity, capture, source_label

FJ = "https://www.financialjuice.com/feed.ashx?xy=rss"
FF = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
RBNZ = "https://www.rbnz.govt.nz/feeds"
BANKS = {
    "Swiss National Bank": ("https://www.snb.ch/public/rss/en/mopo","CHF"),
    "Bank of England": ("https://www.bankofengland.co.uk/rss/news","GBP"),
    "Reserve Bank of New Zealand": (RBNZ,"NZD"),
    "Reserve Bank of Australia": ("https://www.rba.gov.au/rss/rss-cb-media-releases.xml","AUD"),
    "Bank of Japan": ("https://www.boj.or.jp/en/rss/whatsnew.xml","JPY"),
    "Federal Reserve": ("https://www.federalreserve.gov/feeds/press_monetary.xml","USD"),
    "Bank of Canada": ("https://www.bankofcanada.ca/content_type/press-releases/feed/","CAD"),
    "ECB": ("https://www.ecb.europa.eu/rss/press.html","EUR"),
}
RESEARCH_BANKS = ("OCBC", "MUFG", "Scotiabank", "Danske Bank", "Citigroup", "Westpac", *publishers.ADDITIONAL_BANKS)
WESTPAC_WEEKLY = "https://assets.dam.westpac.co.nz/is/content/wnzl/dist/all-of-bank/economic-reports/weekly-commentary/"
CITI_WEEKLY = ("https://www.citibank.ae/content/dam/cgcpc/ae/prelogin/"
               "www-citibank-ae/doc/en/pdf/wealth-management/weekly-market-analysis.pdf")
MUFG = "https://www.mufgresearch.com/fx/"
SCOTIA = "https://www.scotiabank.com/content/dam/scotiabank/sub-brands/scotiabank-economics/english/documents/daily-points/"
OCBC = "https://www.ocbc.com/iwov-resources/sg/ocbc/gbc/pdf/weekly%20macro%20view/"
MAJOR = re.compile(r"\b(fomc|rate decision|policy (?:decision|rate|statement)|inflation|cpi|payrolls?|gdp|central bank|tariffs?|sanctions?|tankers?|ceasefire|intervention|interest rate|monetary policy|rate (?:cut|hike)|hikes?|unemployment)\b",re.I)


def fetch(url):
    response = requests.get(url, timeout=(8, 30))
    response.raise_for_status()
    return response.content


class Links(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.links=[]
        self.feed(page.decode("utf-8","replace"))

    def handle_starttag(self,tag,attrs):
        if tag=="a":
            self.links.append(dict(attrs))


def atomic(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        f.write(content)
    os.replace(f.name,path)


def reports(bank, start, today, read=None):
    if bank in publishers.ADDITIONAL_BANKS:
        yield from publishers.reports(bank, start, today, read or fetch)
    elif bank=="MUFG":
        seen=set()
        for link in Links(fetch(MUFG)).links:
            slug=link.get("href","")
            match=re.fullmatch(r"/fx/(fx-weekly|asia-fx-weekly|jpy-weekly|fx-daily-snapshot)-(\d{1,2}-[a-z]+-\d{4})/",slug)
            if not match or slug in seen:
                continue
            seen.add(slug)
            day=datetime.strptime(match[2],"%d-%B-%Y").date()
            if start<=day<=today:
                for anchor in Links(fetch(urljoin(MUFG,slug))).links:
                    target=anchor.get("data-download-url","")
                    if target.lower().endswith(".pdf"):
                        yield day,anchor.get("download") or match[1],urljoin(MUFG,target)
                        break
    else:
        for offset in range((today-start).days+1):
            day=start+timedelta(days=offset)
            if bank=="Danske Bank" and day.weekday()==4:
                code = day.strftime("%d%m%y")
                yield day,"Weekly Focus",f"https://research.danskebank.com/link/WeeklyFocus{code}/$file/Weekly%20Focus_{code}.pdf"
            elif bank == "Westpac" and day.weekday() == 0:
                filename = f"Weekly-Commentary_{day:%d%m%y}_report_{day:%d%b%y}.pdf"
                yield day, "Weekly Economic Commentary", WESTPAC_WEEKLY + filename
            elif bank=="Scotiabank" and day.weekday()<5:
                yield day,"Daily Points",SCOTIA+f"dailypoints{day:%Y%m%d}.pdf"
            elif bank=="OCBC" and day.weekday()==0:
                yield day,"Weekly Macro View",OCBC+f"wmv%20{day.day}%20{day:%b}%20{day.year}.pdf".lower()


def archived_issue(folder, bank, url):
    pattern = f"{bank}-*.json" if bank == "Citigroup" else f"{bank}-*-{uid(url)[:10]}.json"
    for side in sorted(folder.glob(pattern), reverse=True):
        if side.with_suffix(".pdf").is_file():
            meta = json.loads(side.read_text())
            if meta.get("url", url) == url or meta.get("validator_url") == url:
                return {**meta, "archive_name": side.with_suffix(".pdf").name}
    return {}


def rolling_issue(bank, folder, url, title):
    cached = archived_issue(folder, bank, url)
    headers = {}
    if cached.get("etag"):
        headers["If-None-Match"] = cached["etag"]
    if cached.get("modified"):
        headers["If-Modified-Since"] = cached["modified"]
    activity("CHECK", f"{bank} · checking the current PDF edition")
    with requests.get(url, headers=headers, stream=True, timeout=(8, 30)) as response:
        response.raise_for_status()
        validators = {"etag": response.headers.get("ETag"), "modified": response.headers.get("Last-Modified")}
        # Some servers ignore conditional GET but return the same validator.
        etag = validators["etag"]
        unchanged = (etag == cached.get("etag") if etag else
                     validators["modified"] and validators["modified"] == cached.get("modified"))
        if cached and (response.status_code == 304 or unchanged):
            activity("SKIP", f"{bank} · publisher confirms the archived PDF is unchanged")
            return datetime.fromisoformat(cached["published_at"]).date(), None, {}
        activity("FETCH", f"{bank} · reading the current PDF to identify the issue")
        data = response.content
    cover = PdfReader(BytesIO(data)).pages[0].extract_text() or ""
    day = bulletin_date(bank, title, cover)
    if cached and datetime.fromisoformat(cached["published_at"]).date() == day:
        path = folder / cached["archive_name"]
        if path.read_bytes() == data:
            side = path.with_suffix(".json")
            meta = json.loads(side.read_text())
            if any(meta.get(k) != v for k, v in validators.items()):
                atomic(side, json.dumps({**meta, **validators}).encode())
            return day, None, {}
    return day, data, validators


def bulletin_date(bank, title, cover):
    expected = "Weekly Bulletin" if bank == "Citigroup" else title
    if expected.lower() not in cover.lower():
        raise ValueError(f"No verified {bank} report title on the cover")
    match = re.search(publishers.DATE, cover, re.I)
    if not match:
        raise ValueError(f"No verified {bank} publication date on the cover")
    return datetime.strptime(match[0], "%B %d, %Y").date()



def bank_research(bank, folder, db=None, timezone="UTC"):
    if bank == "BNZ":
        with publishers.bnz_reader(fetch) as read:
            yield from _bank_research(bank, folder, db, timezone, read)
    else:
        yield from _bank_research(bank, folder, db, timezone, fetch)


def _bank_research(bank, folder, db, timezone, read):
    today = now().astimezone(ZoneInfo(timezone)).date()
    start = today - timedelta(days=today.weekday() + 7)
    folder.mkdir(parents=True, exist_ok=True)
    data, validators = None, {}
    rolling_url = CITI_WEEKLY if bank == "Citigroup" else publishers.NATIONAL_PDF
    if bank in ("Citigroup", publishers.NATIONAL):
        title = "Citi Wealth CIO Weekly Bulletin" if bank == "Citigroup" else "Weekly Economic Watch"
        candidates = []
        try:
            rolling_day, data, validators = rolling_issue(bank, folder, rolling_url, title)
            candidates.append((rolling_day, title, rolling_url))
        except (requests.RequestException, ValueError, PyPdfError):
            if bank != "Citigroup":
                raise
            rolling_day = None
            activity("WARN", "Citi rolling bulletin unavailable; checking dated publisher PDFs")
        if bank == "Citigroup":
            for offset in range((today - start).days + 1):
                day = start + timedelta(days=offset)
                if day.weekday() == 1 and day != rolling_day:
                    url = f"https://www.docs.citi.com/WealthOCIO/{day:%Y%m%d}_CIO_Bulletin.pdf"
                    candidates.append((day, title, url))
    else:
        candidates = reports(bank, start, today, read)
    activity("CHECK", f"{bank} · discovering available reports")
    found = False
    for day, title, url in candidates:
        rolling = url == rolling_url
        content = data if rolling else None
        issue_validators = validators if rolling else {}
        if day is None:  # Mizuho publishes a monthly index; the PDF has the full date.
            cached = archived_issue(folder, bank, url)
            if cached:
                day = datetime.fromisoformat(cached["published_at"]).date()
            else:
                activity("FETCH", f"{bank} · downloading the monthly outlook")
                content = fetch(url)
                cover = PdfReader(BytesIO(content)).pages[0].extract_text() or ""
                match = re.search(publishers.DATE, cover)
                if not match:
                    raise ValueError("No publication date on the Mizuho cover")
                day = datetime.strptime(match[0], "%B %d, %Y").date()
        if day > today or (day < start and bank not in publishers.MONTHLY):
            continue
        # BNZ appends a cache-busting query to an already dated PDF path.
        identity = urlsplit(url)._replace(query="", fragment="").geturl() if bank == "BNZ" else url
        path = folder / f"{bank}-{day}-{uid(identity)[:10]}.pdf"
        if bank == "Citigroup" and not path.exists():
            # Two Citi endpoints can publish the same issue. Reuse its existing archive entry.
            other_url = (f"https://www.docs.citi.com/WealthOCIO/{day:%Y%m%d}_CIO_Bulletin.pdf"
                         if rolling else CITI_WEEKLY)
            other = folder / f"{bank}-{day}-{uid(other_url)[:10]}.pdf"
            if other.is_file() and other.with_suffix(".json").is_file():
                path = other
                if rolling:
                    issue_validators = {**issue_validators, "validator_url": rolling_url}
        if rolling and path.is_file() and path.with_suffix(".json").is_file():
            # Rolling URLs can also replace an already published issue on the same date.
            # Keep an immutable, distinguishable edition for the reader and the DB archive.
            previous = archived_issue(folder, bank, url)
            if previous and datetime.fromisoformat(previous["published_at"]).date() == day:
                path = folder / previous["archive_name"]
            if content is not None and path.read_bytes() != content:
                revision = json.loads(path.with_suffix(".json").read_text()).get("revision", 1) + 1
                title = f"{title} (revision {revision})"
                path = folder / f"{bank}-{day}-v{revision:05d}-{uid(url)[:10]}.pdf"
                issue_validators = {**issue_validators, "revision": revision}
                activity("CHECK", f"{bank} · detected revised PDF for {day}")
        side = path.with_suffix(".json")
        if not (path.exists() and side.exists()):
            try:
                if content is None:
                    activity("FETCH", f"{bank} · requesting PDF for {day}")
                pdf_data = content if content is not None else read(url)
            except HTTPError as exc:
                if exc.response.status_code in (404, 410):
                    activity("SKIP", f"{bank} · no PDF at the expected link for {day}")
                    continue
                raise
            if not pdf_data.startswith(b"%PDF"):
                activity("WARN", f"{bank} · publisher returned a non-PDF for {day}")
                continue
            reader = PdfReader(BytesIO(pdf_data))
            if not len(reader.pages):
                activity("WARN", f"{bank} · empty PDF for {day}")
                continue
            if bank == "Citigroup" and not rolling:
                if bulletin_date(bank, title, reader.pages[0].extract_text() or "") != day:
                    activity("WARN", f"Citi bulletin cover date differs from its filename for {day}")
                    continue
            text = " ".join((p.extract_text() or "") for p in reader.pages[:3])
            meta = {"title": title, "bank": bank, "published_at": day.isoformat()+"T00:00:00+00:00",
                    "currencies": tags(text) or ["GLOBAL"], "url": url, **issue_validators}
            atomic(path, pdf_data)
            atomic(side, json.dumps(meta).encode())
            activity("SAVED", f"{bank} · archived {day} PDF ({len(reader.pages)} pages)")
        elif issue_validators:
            # Backfill HTTP validators for an edition archived before conditional requests.
            meta = json.loads(side.read_text())
            if any(meta.get(k) != v for k, v in issue_validators.items()):
                atomic(side, json.dumps({**meta, **issue_validators}).encode())
        found = True
        yield from indexed_research(path, db)
    if not found:
        raise ValueError(f"No matching {bank} PDF available for the report period")


def factory():
    for row in json.loads(fetch(FF)):
        title=row["title"]
        stamp=datetime.fromisoformat(row["date"])
        unit_values={key: row.get(key) for key in ("actual","forecast","previous") if row.get(key)}
        body=" | ".join([row["impact"]+" impact"]+[f"{k}: {v}" for k,v in unit_values.items()])
        parsed={}
        units=set()
        for key,value in unit_values.items():
            m=re.fullmatch(r"([+-]?[\d,]+(?:\.\d+)?)([%KMB]?)",str(value))
            if m:
                parsed[key]=m[1].replace(",","")
                units.add(m[2])
        if len(units)>1:
            parsed={}
        yield Item(id=uid("Forex Factory",row["country"],row["date"],title),kind="calendar",
                   source="Forex Factory",title=title,published_at=stamp,currencies=[row["country"]],
                   body=body,url="https://www.forexfactory.com/calendar?day="+stamp.strftime("%b%d.%Y").lower(),
                   unit=next(iter(units)) if len(units)==1 else None,**parsed)


def rbnz_releases():
    from bs4 import BeautifulSoup
    directory = BeautifulSoup(fetch(RBNZ), "html.parser")
    for link in directory.select("a[href]"):
        label = " ".join(link.stripped_strings).lower()
        if "media release" in label and "feed" in label:
            url = urljoin(RBNZ, link["href"])
            if urlsplit(url).hostname != urlsplit(RBNZ).hostname:
                continue
            for item in rss(url, default_currency="NZD", read=fetch):
                yield item.model_copy(update={"source": RBNZ})
            return
    raise ValueError("RBNZ media releases feed unavailable in publisher directory")


def policy_fallback(name, primary, config, db=None):
    """Prefer publisher feeds, then recover dated policy decisions from publisher pages."""
    from bs4 import BeautifulSoup
    feed, currency = BANKS[name]
    try:
        items = list(primary())
        if items:
            return items
        raise ValueError("Empty publisher feed")
    except (requests.RequestException, ValueError) as failure:
        if currency == "GBP":
            import subprocess
            from zoneinfo import ZoneInfo
            from .releases import extract
            month = now().date().replace(day=1)
            results = []
            for _ in range(4):
                slug = month.strftime("%B-%Y").lower()
                url = f"https://www.bankofengland.co.uk/monetary-policy-summary-and-minutes/{month.year}/{slug}"
                month = (month - timedelta(days=1)).replace(day=1)
                try:
                    page = subprocess.check_output(["curl","--fail","--silent","--max-time","15",url])
                    soup = BeautifulSoup(page, "html.parser")
                    body = extract(page)
                except (OSError, subprocess.CalledProcessError, ValueError):
                    continue
                title, stamp = soup.select_one("h1"), soup.select_one(".published-date")
                if not title or not stamp or "monetary policy" not in title.get_text().lower():
                    continue
                if "to be published" in title.get_text(" ",strip=True).lower():
                    continue
                published = datetime.strptime(stamp.get_text(" ",strip=True).removeprefix("Published on").strip(), "%d %B %Y")
                results.append(Item(id=uid(feed,url), source=feed, kind="news", currencies=[currency],
                                    title=title.get_text(" ",strip=True), url=url, body="Publisher page text:\n"+body,
                                    published_at=published.replace(tzinfo=ZoneInfo("Europe/London"))))
            if results:
                return results
        if feed != RBNZ:
            raise ValueError(f"{name} official sources unavailable") from failure
        key = os.getenv("EXA_API_KEY")
        if not key:
            raise ValueError(f"Policy fallback exhausted; indexed lookup requires EXA_API_KEY ({failure})") from failure
        return cached_exa(name, config, key, db)


def cached_exa(name, config, key, db=None):
    # Dashboard and worker hold the shared refresh lock throughout collection.
    feed, currency = BANKS[name]
    return cached_lookup(currency, config, db, lambda: search_exa(name, feed, currency, key))


def cached_lookup(currency, config, db, lookup):
    path = Path(config["research_dir"]) / f".exa-{currency}.json"
    checked = now()
    if db is not None and db.pg:
        interval = timedelta(hours=config.get("exa_interval_hours",12))
        reserved = db.sql("""insert into exa_lookup(currency,checked,items) values(?,?,null)
            on conflict(currency) do update set checked=excluded.checked,items=null
            where exa_lookup.checked<=? returning checked""",
            (currency,checked.isoformat(),(checked-interval).isoformat())).fetchone()
        db.db.commit()
        if not reserved:
            last,items = db.sql("select checked,items from exa_lookup where currency=?",(currency,)).fetchone()
            if items is None:
                raise ValueError(f"Exa lookup unavailable; next attempt after {datetime.fromisoformat(last)+interval}")
            return [Item.model_validate(i) for i in json.loads(items)]
        results = lookup()
        db.sql("update exa_lookup set items=? where currency=? and checked=?",
               (json.dumps([i.model_dump(mode="json") for i in results]),currency,checked.isoformat()))
        db.db.commit()
        return results
    if path.exists():
        cache = json.loads(path.read_text())
        expires = datetime.fromisoformat(cache["checked"]) + timedelta(hours=config.get("exa_interval_hours", 12))
        if checked < expires:
            if "items" in cache:
                return [Item.model_validate(item) for item in cache["items"]]
            raise ValueError(f"Exa lookup unavailable; next attempt after {expires.isoformat()}")
    # Reserve the attempt before sending it, including timeouts and interrupted runs.
    cache = {"checked": checked.isoformat()}
    atomic(path, json.dumps(cache).encode())
    results = lookup()
    cache["items"] = [item.model_dump(mode="json") for item in results]
    atomic(path, json.dumps(cache).encode())
    return results


def search_exa(name, feed, currency, key):
    host = urlsplit(feed).hostname.removeprefix("www.")
    query = f"{name} monetary policy decision statement and minutes"
    if feed == RBNZ:
        query += " and Monetary Policy Statement media conference event or transcript"
    response = requests.post("https://api.exa.ai/search", headers={"x-api-key":key},
        json={"query":query,
              "includeDomains":[host], "startPublishedDate":(now()-timedelta(days=90)).isoformat(),
              "numResults":10, "contents":{"text":True}}, timeout=(5,35))
    response.raise_for_status()
    results = []
    for row in response.json().get("results", []):
        url, title, body = (row.get(k) or "" for k in ("url","title","text"))
        parsed = urlsplit(url)
        if parsed.scheme != "https" or (parsed.hostname or "").removeprefix("www.") != host:
            continue
        if not row.get("publishedDate") or len(body.strip()) < 350:
            continue
        stamp = datetime.fromisoformat(row["publishedDate"].replace("Z","+00:00"))
        if stamp.tzinfo is None or not now()-timedelta(days=90) <= stamp <= now():
            continue
        if not re.search(r"monetary policy|cash rate|bank rate|repo rate|\bOCR\b", title, re.I):
            continue
        results.append(Item(id=uid(feed,url), source=feed, kind="news", currencies=[currency],
                            title=title, url=url, published_at=stamp,
                            body="Indexed publisher text (Exa):\n"+body))
    if not results:
        raise ValueError("No dated policy releases found in publisher index")
    return results


def weekly_sources(config, db=None):
    from .fed_conference import SOURCE, collect
    yield SOURCE, collect
    yield "FinancialJuice",lambda:rss(FJ,default_currency="GLOBAL",read=fetch)
    yield "Forex Factory",factory
    for name,(url,currency) in BANKS.items():
        if url == RBNZ:
            yield name,lambda name=name: policy_fallback(name,rbnz_releases,config,db)
        elif currency == "GBP":
            yield name,lambda name=name,url=url: policy_fallback(name,lambda:rss(url,default_currency="GBP",read=fetch),config)
        else:
            yield name,lambda url=url,currency=currency:rss(url,default_currency=currency,read=fetch)
    if db is not None:
        from .bank_conferences import collect as conference, decision, source
        for bank in BANKS:
            if BANKS[bank][1] in {"AUD","JPY","EUR"}:
                yield bank+" policy decision",lambda bank=bank:decision(bank)
            if bank != "Federal Reserve":
                yield source(bank),lambda bank=bank:conference(bank,db,config)
    for bank in RESEARCH_BANKS:
        yield bank,lambda bank=bank:bank_research(bank, Path(config["research_dir"]), db,
                                               config.get("timezone", "UTC"))


def restore_pdfs(db,folder):
    folder.mkdir(parents=True,exist_ok=True)
    for (name,) in db.sql("select name from research_pdfs").fetchall():
        if Path(name).name != name or not name.endswith(".pdf"):
            continue
        path = folder/name
        side = path.with_suffix(".json")
        if path.exists() and side.exists():
            continue
        metadata, content = db.sql("select metadata,content from research_pdfs where name=?",(name,)).fetchone()
        atomic(path,content)
        atomic(side,metadata.encode())
        activity("SAVED", f"Restored archived PDF · {name}")


def persist_pdfs(db,folder):
    saved = {name for (name,) in db.sql("select name from research_pdfs")}
    for path in folder.glob("*.pdf"):
        side = path.with_suffix(".json")
        if path.name not in saved and side.exists():
            db.sql("insert into research_pdfs values(?,?,?) on conflict(name) do nothing",
                   (path.name,side.read_text(),path.read_bytes()))
            db.db.commit()
            activity("SAVED", f"Stored PDF in PostgreSQL · {path.name}")


def refresh_sources(db, config, include_desk=False, progress=None, *, origin="manual", on_event=None):
    import fcntl
    from itertools import chain
    from .collectors import sources
    from .releases import archive

    folder = Path(config["research_dir"])
    folder.mkdir(parents=True, exist_ok=True)
    failures = []
    started = time.monotonic()
    with (folder / ".refresh.lock").open("a") as lock, capture(db, origin, progress, on_event) as checkpoint:
        activity("WAIT", "Waiting for the collection lock")
        fcntl.flock(lock, fcntl.LOCK_EX)
        activity("CHECK", f"Starting {origin} refresh")
        if db.pg:
            activity("CHECK", "Restoring missing PDFs from PostgreSQL")
            restore_pdfs(db, folder)
        for name, collect in chain(sources(config, db) if include_desk else (), weekly_sources(config, db)):
            label = source_label(name)
            activity("CHECK", f"Checking {label}")
            checkpoint()
            count, error = db.ingest(name, collect)
            if error:
                failures.append(name)
                # Do not log request headers, credential-bearing URLs or response bodies.
                kind = error.partition(":")[0]
                activity("ERROR", f"{label} · source failed ({kind}). Continuing with other sources.")
            else:
                activity("DONE", f"{label} · {count} records processed")
        if db.pg:
            activity("CHECK", "Saving new PDFs to PostgreSQL")
            persist_pdfs(db, folder)
        activity("CHECK", "Collecting official release text")
        checkpoint(force=True)
        added, unavailable = archive(db)
        activity("DONE", f"Official releases · {added} added, {unavailable} unavailable")
        if unavailable:
            failures.append(f"{unavailable} official release documents")
        elapsed = time.monotonic() - started
        activity("WARN" if failures else "DONE",
                 f"Refresh finished in {elapsed:.1f}s · {len(failures)} coverage gaps")
    return failures


def main():
    import fcntl
    parser=argparse.ArgumentParser()
    parser.add_argument("--watch",action="store_true")
    args=parser.parse_args()
    load_dotenv(".env")
    config=tomllib.loads(Path("desk.toml").read_text())
    folder=Path(config["research_dir"])
    folder.mkdir(parents=True,exist_ok=True)
    with (folder/".weekly.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        db=Store()
        while True:
            refresh_sources(db, config, include_desk=True, origin="worker")
            if not args.watch:
                break
            activity("WAIT", f"Next collection in {config['poll_minutes']} minutes")
            time.sleep(config["poll_minutes"]*60)


if __name__=="__main__":
    main()
