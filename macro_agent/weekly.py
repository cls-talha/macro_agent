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
from pathlib import Path
import requests
from requests.exceptions import HTTPError
from urllib.parse import urljoin, urlsplit

from dotenv import load_dotenv
from pypdf import PdfReader

from .collectors import research, rss, tags, uid
from .evidence import Item
from .store import Store, now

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
RESEARCH_BANKS = ("OCBC", "MUFG", "Scotiabank", "Danske Bank", "Citigroup", "Westpac")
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


def reports(bank, start, today):
    if bank=="MUFG":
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


def bank_research(bank,folder):
    today=now().date()
    start=today-timedelta(days=today.weekday()+7)
    folder.mkdir(parents=True,exist_ok=True)
    found=0
    data = None
    if bank == "Citigroup":
        # The publisher replaces the PDF at one URL. Date the exact bytes we archive.
        from io import BytesIO
        data = fetch(CITI_WEEKLY)
        cover = PdfReader(BytesIO(data)).pages[0].extract_text() or ""
        match = re.search(r"weekly bulletin\s*[|–-]?\s*([a-z]+\s+\d{1,2},\s+\d{4})",cover,re.I)
        if not match:
            raise ValueError("Citi weekly bulletin has no recognizable cover date")
        day = datetime.strptime(match[1],"%B %d, %Y").date()
        if not start <= day <= today:
            raise ValueError(f"Citi bulletin dated {day} is outside this and the previous week")
        candidates = [(day,"Citi Wealth CIO Weekly Bulletin",CITI_WEEKLY)]
    else:
        candidates = reports(bank,start,today)
    for day,title,url in candidates:
        path=folder/f"{bank}-{day}-{uid(url)[:10]}.pdf"
        side=path.with_suffix(".json")
        if not (path.exists() and side.exists()):
            try:
                pdf_data=data if data is not None else fetch(url)
            except HTTPError as exc:
                if exc.response.status_code in (404,410):
                    continue
                raise
            if not pdf_data.startswith(b"%PDF"):
                continue
            from io import BytesIO
            reader=PdfReader(BytesIO(pdf_data))
            if not len(reader.pages):
                continue
            text=" ".join((p.extract_text() or "") for p in reader.pages[:3])
            currencies=tags(text) or ["GLOBAL"]
            meta={"title":title,"bank":bank,"published_at":day.isoformat()+"T00:00:00+00:00",
                  "currencies":currencies,"url":url}
            atomic(path,pdf_data)
            atomic(side,json.dumps(meta).encode())
        found+=1
        yield from research(path)
    if not found:
        raise ValueError("No verified PDF found for this or the previous week")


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
        results = search_exa(name,feed,currency,key)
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
    results = search_exa(name, feed, currency, key)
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
                yield source(bank),lambda bank=bank:conference(bank,db)
    for bank in RESEARCH_BANKS:
        yield bank,lambda bank=bank:bank_research(bank,Path(config["research_dir"]))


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


def persist_pdfs(db,folder):
    saved = {name for (name,) in db.sql("select name from research_pdfs")}
    for path in folder.glob("*.pdf"):
        side = path.with_suffix(".json")
        if path.name not in saved and side.exists():
            db.sql("insert into research_pdfs values(?,?,?) on conflict(name) do nothing",
                   (path.name,side.read_text(),path.read_bytes()))
            db.db.commit()


def refresh_sources(db, config, include_desk=False, progress=print):
    import fcntl
    from itertools import chain
    from .collectors import sources
    from .releases import archive

    folder = Path(config["research_dir"])
    folder.mkdir(parents=True, exist_ok=True)
    failures = []
    with (folder / ".refresh.lock").open("a") as lock:
        progress("Waiting for any active collection to finish")
        fcntl.flock(lock, fcntl.LOCK_EX)
        for name, collect in chain(sources(config) if include_desk else (), weekly_sources(config, db)):
            progress(f"Checking {name}")
            count, error = db.ingest(name, collect)
            if error:
                failures.append(name)
            print(name, error or count, flush=True)
        if db.pg:
            persist_pdfs(db,folder)
        progress("Fetching official release text")
        added, unavailable = archive(db)
        print("Official release bodies (added, unavailable):", (added, unavailable), flush=True)
        if unavailable:
            failures.append(f"{unavailable} official release documents")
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
            refresh_sources(db, config)
            if not args.watch:
                break
            time.sleep(config["poll_minutes"]*60)


if __name__=="__main__":
    main()
