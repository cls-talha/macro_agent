"""Archive official release bodies separately from the rolling RSS summaries."""
import re
from datetime import timedelta
from io import BytesIO
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from .refresh_log import activity
from .store import INJECTION, iso, now
from .weekly import BANKS

BY_FEED = {feed: name for name,(feed,_) in BANKS.items()}
ALIASES = {"Swiss National Bank":r"\b(?:snb|swiss national bank)\b",
           "Bank of England":r"\b(?:boe|bank of england)\b","Federal Reserve":r"\b(?:fed|fomc|federal reserve)\b", "ECB":r"\b(?:ecb|european central bank)\b",
           "Bank of Canada":r"\b(?:boc|bank of canada)\b", "Bank of Japan":r"\b(?:boj|bank of japan)\b",
           "Reserve Bank of New Zealand":r"\b(?:rbnz|reserve bank of new zealand)\b",
           "Reserve Bank of Australia":r"\b(?:rba|reserve bank of australia)\b"}
POLICY = re.compile(r"fomc statement|monetary policy (?:decision|statement)|policy rate|interest rate decision|statement on monetary policy|cash rate|monetary policy assessment|bank rate|repo rate",re.I)


def download(url, host):
    for _ in range(4):
        parsed=urlsplit(url)
        if (parsed.hostname or "").removeprefix("www.") != host.removeprefix("www.") or parsed.scheme not in ("http","https") or parsed.username or parsed.port not in (None,443):
            raise ValueError("Expected an official publisher URL")
        response=requests.get(parsed._replace(scheme="https").geturl(),timeout=(5,15),allow_redirects=False)
        if response.is_redirect:
            url=urljoin(url,response.headers["Location"])
            continue
        response.raise_for_status()
        return response.content
    raise ValueError("Too many publisher redirects")


def extract(data):
    if data.startswith(b"%PDF"):
        return "\n\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(data)).pages).strip()
    soup=BeautifulSoup(data,"html.parser")
    for node in soup.select("nav,footer,header,aside,script,style,form,.breadcrumb"):
        node.decompose()
    for selector in ("#article .col-xs-12.col-sm-8", ".post-content", ".entry-content",
                     "article", "#article", "main", "#content", "#contents", "body"):
        root=soup.select_one(selector)
        if root:
            paragraphs=[" ".join(p.stripped_strings) for p in root.find_all("p")]
            text="\n\n".join(p for p in paragraphs if len(p)>35)
            if len(text)>180:
                return text
    raise ValueError("No readable release body")


def archive(db):
    cutoff=now()-timedelta(days=35)
    added=failed=0
    for item in list(db.records()):
        if item.published_at<cutoff and not POLICY.search(item.title):
            continue
        if item.source not in BY_FEED or not item.url:
            continue
        path = urlsplit(item.url).path.lower()
        if path.endswith((".xls",".xlsx",".csv",".zip")) or (BY_FEED[item.source]=="Bank of Japan" and path.startswith(("/en/statistics/","/en/research/imes/"))):
            continue
        if db.sql("select 1 from release_text where id=?",(item.id,)).fetchone():
            continue
        label = f"{BY_FEED[item.source]} · {item.published_at:%Y-%m-%d} · {item.id[:8]}"
        activity("FETCH", f"Reading official release · {label}")
        try:
            if BY_FEED[item.source] == "Bank of England" and item.body.startswith("Publisher page text:\n"):
                text = item.body.split("\n", 1)[1]
            elif (BY_FEED[item.source] == "Reserve Bank of New Zealand"
                  and urlsplit(item.url).scheme == "https"
                  and urlsplit(item.url).hostname in ("rbnz.govt.nz", "www.rbnz.govt.nz")
                  and item.body.startswith("Indexed publisher text (Exa):\n")):
                text = item.body
            else:
                host = urlsplit(item.source).hostname
                data = download(item.url, host)
                text = extract(data)
            if len(text)<180 or INJECTION.search(text):
                raise ValueError("Unusable release text")
        except (requests.RequestException, ValueError, OSError, RuntimeError, PyPdfError) as exc:
            failed+=1
            activity("WARN", f"Release unavailable · {label} ({type(exc).__name__})")
            continue
        db.sql("insert into release_text values(?,?,?) on conflict(id) do nothing",(item.id,iso(now()),text))
        db.db.commit()
        activity("SAVED", f"Archived official release · {label}")
        added+=1
    return added,failed


def excerpt(text, question, limit=2200):
    terms=set(re.findall(r"[a-z]{4,}",question.lower()))-{"what","does","said","about","this","week","bank","statement","release"}
    paragraphs=[p.strip() for p in text.splitlines() if p.strip()]
    if not paragraphs:
        return ""
    # Retain the opening decision and select additional passages by question relevance.
    order=sorted(range(1,len(paragraphs)),key=lambda n:len(terms.intersection(
        re.findall(r"[a-z]+",paragraphs[n].lower()))),reverse=True)
    chosen={0:paragraphs[0][:limit//2]}
    left=limit-len(chosen[0])
    for n in order:
        if left<100:
            break
        chosen[n]=paragraphs[n][:left]
        left-=len(chosen[n])+2
    return "\n\n".join(chosen[n] for n in sorted(chosen))
