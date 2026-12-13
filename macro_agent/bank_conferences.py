"""Official conference publications and date-bounded dashboard overviews."""
import re
import subprocess
from datetime import datetime, timedelta, timezone
from io import BytesIO
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from pypdf import PdfReader

from .collectors import uid, rss
from .evidence import Item
from .releases import ALIASES, POLICY, download, extract
from .store import INJECTION, now
from .weekly import BANKS, fetch

FED = "Federal Reserve"
CONF = re.compile(r"press conference|news conference|media conference|presser", re.I)
# Dashboard shorthand for the selected bank. Publisher discovery uses CONF above.
RECENT_CONFERENCE = re.compile(r"\b(?:last|latest|previous|most recent)\s+conference\b", re.I)
OVERVIEW = re.compile(
    r"\b(?:list|summar\w*|overview|latest|recap|highlights?|takeaways?)\b|"
    r"\b(?:all|key|main|meeting|discussion|talking)\s+points\b", re.I
)
RELEASE = re.compile(r"(?:press|central.bank|policy|official|bank) releases?|policy (?:statement|decision)|rate decision", re.I)


def source(bank):
    return bank + " press conference"


def latest_link(index, pattern, fmt):
    soup = BeautifulSoup(fetch(index), "html.parser")
    candidates = []
    for link in soup.select("a[href]"):
        url = urljoin(index, link["href"])
        match = re.search(pattern, url)
        if match and urlsplit(url).hostname == urlsplit(index).hostname:
            stamp = datetime.strptime(match[1], fmt).replace(tzinfo=timezone.utc)
            if stamp <= now():
                candidates.append((stamp, url))
    if not candidates:
        raise ValueError("No dated conference in publisher index")
    return max(candidates)


def decision(bank):
    feed,code = BANKS[bank]
    year = now().year
    if code == "AUD":
        index = "https://www.rba.gov.au/monetary-policy/int-rate-decisions/"
        links = BeautifulSoup(fetch(index),"html.parser").select('a[href*="/media-releases/"]')
        dated = [(datetime.strptime(a.get_text(" ",strip=True),"%d %B %Y").replace(tzinfo=timezone.utc),
                  urljoin(index,a["href"])) for a in links if re.fullmatch(r"\d{1,2} [A-Za-z]+ \d{4}",a.get_text(" ",strip=True))]
        stamp,url = max(row for row in dated if row[0]<=now())
    else:
        for y in (year,year-1):
            index,pattern = ((f"https://www.boj.or.jp/en/mopo/mpmdeci/mpr_{y}/index.htm",r"/k(\d{6})a\.pdf$")
                             if code=="JPY" else (f"https://www.ecb.europa.eu/press/govcdec/mopo/{y}/html/index_include.en.html",r"/ecb\.mp(\d{6})~[^/]+\.en\.html$"))
            try:
                stamp,url = latest_link(index,pattern,"%y%m%d")
                break
            except ValueError:
                if y != year:
                    raise
    yield Item(id=uid(feed,url),source=feed,kind="news",currencies=[code],published_at=stamp,
               title=f"{bank} monetary policy decision",url=url)


def publication(bank, db):
    feed, code = BANKS[bank]
    if code == "JPY":
        stamp,url = latest_link("https://www.boj.or.jp/about/press/",r"/kaiken_\d+/kk(\d{6})a\.pdf$","%y%m%d")
        return stamp,url,"Governor’s press conference (Japanese transcript, publication date)"
    if code == "EUR":
        for year in (now().year, now().year-1):
            try:
                stamp,url = latest_link(f"https://www.ecb.europa.eu/press/press_conference/monetary-policy-statement/{year}/html/index_include.en.html",r"/ecb\.is(\d{6})~[^/]+\.en\.html$","%y%m%d")
                return stamp,url,"Monetary policy statement and Q&A"
            except ValueError:
                continue
    if code == "AUD":
        stamp,url = latest_link("https://www.rba.gov.au/speeches/",r"/mc-gov-(\d{4}-\d{2}-\d{2})\.html$","%Y-%m-%d")
        return stamp,url,"Monetary policy media conference transcript"
    if code == "CHF":
        for i in rss("https://www.snb.ch/public/rss/en/speeches",default_currency=code,read=fetch):
            if CONF.search(i.title):
                return i.published_at,i.url,i.title
    for i in db.records():
        if i.source != feed or not POLICY.search(i.title):
            continue
        d = i.published_at
        if code == "CAD":
            return d, f"https://www.bankofcanada.ca/{d:%Y/%m}/opening-statement-{d:%Y-%m-%d}/","Monetary policy press conference opening statement"
        if code == "GBP" and d.month in (2,5,8,11):
            month = d.strftime("%B").lower()
            return d,f"https://www.bankofengland.co.uk/-/media/boe/files/monetary-policy-report/{d.year}/{month}/mpr-press-conference-transcript-{month}-{d.year}.pdf","Monetary Policy Report press conference transcript"
        if code == "NZD" and "monetary policy statement" in i.title.lower():
            month = d.strftime("%B").lower()
            return d,f"https://www.rbnz.govt.nz/en/news-and-events/events/{d.year}/{month}/monetary-policy-statement-and-ocr-{month}-{d.year}","Monetary Policy Statement media conference event"
    raise ValueError("No dated conference publication discovered")


def collect(bank,db):
    if BANKS[bank][1] == "NZD":
        for i in db.records():
            if (i.source==BANKS[bank][0] and "/events/" in (i.url or "") and
                    CONF.search(i.body) and i.body.startswith("Indexed publisher text")):
                yield i.model_copy(update={"source":source(bank),"id":uid(bank,i.url),"kind":"research",
                                           "title":"Monetary policy media conference event (indexed)"})
                return
    stamp,url,title = publication(bank,db)
    host = urlsplit(BANKS[bank][0]).hostname
    if bank == "Bank of England":
        data = subprocess.check_output(["curl","--silent","--fail","--max-time","20",url])
    else:
        data = download(url, host)
    if data.startswith(b"%PDF"):
        parts = [(n,p.extract_text() or "") for n,p in enumerate(PdfReader(BytesIO(data)).pages,1)]
    else:
        soup = BeautifulSoup(data,"html.parser")
        target = soup.select_one(".page-transcript")
        body = target.get_text("\n",strip=True) if target else extract(data)
        parts = [(None,body)]
    for n,body in parts:
        if not body.strip() or INJECTION.search(body):
            raise ValueError("Unreadable conference document")
        yield Item(id=uid(bank,url,n),source=source(bank),kind="research",currencies=[BANKS[bank][1]],
                   published_at=stamp,title=title,url=url+(f"#page={n}" if n else ""),page=n,body=body)


def overview(db, currency, question, end):
    import streamlit as st
    conference = CONF.search(question) or RECENT_CONFERENCE.search(question)
    release = RELEASE.search(question)
    if not (conference or release) or not OVERVIEW.search(question):
        return False
    names = [b for b in BANKS if re.search(ALIASES[b],question,re.I)]
    if re.search(r"all (?:central )?banks",question,re.I):
        names = list(BANKS)
    if not names:
        names = [b for b,(_,code) in BANKS.items() if code==currency]
    records = list(db.records(end))
    for bank in names:
        if len(names) == 1:
            bank_documents(db,records,bank,question,end,conference,release)
            continue
        decision = next((i for i in records if i.source == BANKS[bank][0] and POLICY.search(i.title)),None)
        event = next((i for i in records if i.source == source(bank)),None)
        decision_date = decision.published_at.strftime("%d %b %Y") if decision else "unavailable"
        event_date = event.published_at.strftime("%d %b %Y") if event else "unavailable"
        material = event.title if event else "No conference material"
        label = f"{bank} · Decision {decision_date} · Conference {event_date} · {material}"
        with st.expander(label):
            bank_documents(db,records,bank,question,end,conference,release)
    return True


def transcript_view(pages):
    import streamlit as st
    with st.expander(f"Read transcript · {len(pages)} pages"):
        for item in pages:
            st.markdown(f"[Page {item.page}]({item.url})")
            st.text(item.body)


def bank_documents(db,records,bank,question,end,conference,release):
    import streamlit as st
    if conference:
        if bank == FED:
            from .fed_conference import show_overview
            show_overview(db,end)
        else:
            pages = [i for i in records if i.source == source(bank)]
            if pages:
                latest = max(i.published_at for i in pages)
                pages = sorted((i for i in pages if i.published_at==latest),key=lambda i:i.page or 0)
                st.subheader(bank+" · "+pages[0].title)
                st.caption(f"Published {latest:%d %b %Y}")
                for label,text,url in highlights(pages):
                    st.markdown(f"- **{label}** · {text} [Source]({url})")
                if pages[0].page:
                    transcript_view(pages)
                else:
                    render(pages[0],pages[0].body)
            else:
                st.info(f"{bank} · No verified conference material archived by this cutoff.")
    if release:
        items = [i for i in records if i.source==BANKS[bank][0]]
        if re.search(r"policy|rate decision",question,re.I):
            items = [i for i in items if POLICY.search(i.title) or re.search(r"\bOCR (?:held|increased|reduced)",i.title,re.I)]
            # Prefer the dated publication over a same-day rate ticker.
            items.sort(key=lambda i:(i.published_at.date(),bool(urlsplit(i.url or "").path.strip("/")),
                                     i.published_at),reverse=True)
        st.subheader(bank+" · official releases")
        if not items:
            st.info("No matching release archived by this cutoff.")
        elif not re.search(r"\ball\b|\blist\b",question,re.I):
            items=items[:1]
        else:
            items=[i for i in items if i.published_at >= end-timedelta(days=7)] or items[:1]
        for i in items:
            row=db.sql("select body from release_text where id=? and fetched<=?",(i.id,end.astimezone(timezone.utc).isoformat())).fetchone()
            st.markdown(f"**{i.published_at:%d %b %Y} · {i.title}**")
            render(i,row[0] if row else i.body)



def highlights(pages):
    """Quote attributable sentences by subject, retaining the original language and page."""
    themes = {"Policy rates":r"policy rate|cash rate|interest rates?|金利",
              "Inflation":r"inflation|price stability|物価",
              "Growth":r"economic growth|economic activity|GDP|景気",
              "Employment":r"unemployment|labour market|labor market|雇用",
              "Outlook":r"forecast|outlook|projection|見通し"}
    used=set()
    for label,pattern in themes.items():
        for page in pages:
            sentences = re.split(r"(?<=[.!?])\s+|(?<=。)",re.sub(r"\s+"," ",page.body))
            hit=next((x.strip() for x in sentences if 35<len(x)<450 and x not in used and
                      not x.endswith("?") and re.search(pattern,x,re.I)),None)
            if hit:
                used.add(hit)
                yield label,hit,page.url
                break


def render(item,body):
    import streamlit as st
    if body and not INJECTION.search(body):
        paragraphs=[p.strip() for p in re.split(r"\n\s*\n",body) if p.strip()]
        if paragraphs:
            st.write(paragraphs[0][:550])
        with st.expander(f"Read archived text · {item.page or item.title}"):
            st.text(body)
    st.markdown(f"[Official source{f' · page {item.page}' if item.page else ''}]({item.url})")
