"""Public research series outside the original six-bank collection."""
from contextlib import ExitStack, contextmanager
import json
import shutil
import re
from datetime import datetime, timedelta
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from requests.exceptions import HTTPError, RequestException

from .refresh_log import activity

NATIONAL = "National Bank of Canada"
NATIONAL_PDF = "https://www.nbc.ca/content/dam/bnc/taux-analyses/analyse-eco/weekly-economic-watch.pdf"
ANZ = "https://www.anz.co.nz/about-us/economic-markets-research/data-wrap.model.json"
TD = "https://economics.td.com/ca-weekly-bottom-line"
BNZ = "https://www.bnz.co.nz/institutional-banking/research/publications/markets-outlook"
MIZUHO = "https://www.mizuhogroup.com/bank/insights/information?tab=market-outlooks"
RBC = "https://www.rbc.com/en/economics/monthly-forecast-update/"
KBC = "https://www.kbc.com/en/economics/publications/"
ADDITIONAL_BANKS = (NATIONAL, "ANZ", "TD", "BNZ", "Mizuho", "RBC", "KBC")
MONTHLY = {"Mizuho", "RBC", "KBC"}
DATE = r"[A-Za-z]+\s+\d{1,2},\s+\d{4}"


def links(page, url, host=None):
    """Resolve only HTTPS links on the publisher's expected document host."""
    for anchor in BeautifulSoup(page, "html.parser").select("a[href]"):
        href = urljoin(url, anchor["href"])
        parsed = urlsplit(href)
        if parsed.scheme == "https" and parsed.hostname == (host or urlsplit(url).hostname):
            yield href, anchor.get_text(" ", strip=True)


def anz_links(node):
    if isinstance(node, dict):
        if isinstance(node.get("href"), str):
            yield node["href"], node.get("title", "")
        for value in node.values():
            yield from anz_links(value)
    elif isinstance(node, list):
        for value in node:
            yield from anz_links(value)


def dated_links(entries, pattern, start, today, title):
    seen = set()
    for url, label in entries:
        match = re.search(pattern, urlsplit(url).path, re.I)
        if not match:
            continue
        day = datetime.strptime(match[1], "%Y%m%d").date()
        if start <= day <= today and url not in seen:
            seen.add(url)
            yield day, label if title is None else title, url


def reports(bank, start, today, fetch):
    if bank == "ANZ":
        rows = ((urljoin(ANZ, href), title) for href, title in anz_links(json.loads(fetch(ANZ)))
                if href.startswith("/content/dam/anzconz/"))
        yield from dated_links(rows, r"/ANZ-Data-Wrap-(\d{8})(?:-\d+)?\.pdf$", start, today, None)
    elif bank == "TD":
        yield from dated_links(links(fetch(TD), TD), r"/BottomLine_(\d{8})\.pdf$", start, today,
                               "Weekly Bottom Line")
    elif bank == "BNZ":
        try:
            page = fetch(BNZ)
            rows = list(dated_links(links(page, BNZ), r"/(?=[^/]*BNZMO)(?:BNZMO_)?(\d{8})(?:_BNZMO)?[a-z]?\.pdf$",
                                    start, today, "Markets Outlook"))
        except RequestException:
            rows = []
        if rows:
            yield from rows
        else:
            activity("CHECK", "BNZ · checking dated Monday PDFs directly")
            for offset in range((today - start).days + 1):
                day = today - timedelta(days=offset)
                if day.weekday() == 0:
                    yield day, "Markets Outlook", urljoin(BNZ, f"/assets/markets/research/{day:%Y%m%d}_BNZMO.pdf")
    elif bank == "Mizuho":
        for url, title in links(fetch(MIZUHO), MIZUHO, "library.mizuhogroup.com"):
            if "forex medium-term outlook" in title.lower() and urlsplit(url).path.lower().endswith(".pdf"):
                # The index names the month. Read the exact issue date from the PDF.
                yield None, "Forex Medium-Term Outlook", url
                return
    elif bank == "RBC":
        for article, title in links(fetch(RBC), RBC):
            stamp = re.search(DATE + r"$", title)
            if stamp and "/financial-markets-monthly/" in article:
                day = datetime.strptime(stamp[0], "%B %d, %Y").date()
                if day > today:
                    continue
                for url, label in links(fetch(article), article):
                    if label.lower() == "download the report" and urlsplit(url).path.lower().endswith(".pdf"):
                        yield day, "Monthly Forecast Update", url
                        return
                raise ValueError("RBC issue has no report download")
    elif bank == "KBC":
        month = today.replace(day=1)
        for _ in range(3):
            article = urljoin(KBC, f"economic-perspectives-{month:%B-%Y}.html".lower())
            month = (month - timedelta(days=1)).replace(day=1)
            try:
                page = fetch(article)
            except HTTPError as exc:
                if exc.response.status_code in (404, 410):
                    continue
                raise
            for url, _label in links(page, article, "multimediafiles.kbcgroup.eu"):
                if re.search(r"/EP\d{6}E\.pdf$", url, re.I):
                    stamp = re.search(rb'"datePublished"\s*:\s*"(\d{2}-\d{2}-\d{4})"', page)
                    if not stamp:
                        raise ValueError("KBC report has no publication date")
                    yield datetime.strptime(stamp[1].decode(), "%d-%m-%Y").date(), "Economic Perspectives", url
                    return


@contextmanager
def bnz_reader(http_read):
    """Use one ordinary browser session for BNZ's public index and its linked PDFs."""
    executable = shutil.which("chromium") or shutil.which("google-chrome")
    if not executable:
        yield http_read
        return
    with ExitStack() as stack:
        try:
            from playwright.sync_api import Error, sync_playwright
        except ImportError:
            yield http_read
            return
        try:
            playwright = stack.enter_context(sync_playwright())
            browser = playwright.chromium.launch(executable_path=executable, headless=True)
            stack.callback(browser.close)
            page = browser.new_page()
            response = page.goto(BNZ, wait_until="domcontentloaded", timeout=20000)
            if not response or not response.ok or urlsplit(page.url).hostname != urlsplit(BNZ).hostname:
                raise ValueError("BNZ index unavailable in browser")
            page.locator('a[href*=".pdf"]').first.wait_for(state="attached", timeout=8000)
            index = page.content().encode()
        except (Error, OSError, ValueError):
            activity("WARN", "BNZ browser index unavailable; checking public HTTP sources")
            yield http_read
            return

        def read(url):
            if url == BNZ:
                return index
            parsed = urlsplit(url)
            if (parsed.scheme, parsed.netloc) != ("https", "www.bnz.co.nz") or not parsed.path.startswith("/assets/markets/research/"):
                raise ValueError("Expected a BNZ research document")
            with page.expect_response(lambda r: r.url == url, timeout=25000) as result:
                page.evaluate("""async url => {
                    const r = await fetch(url, {redirect: 'error', signal: AbortSignal.timeout(20000)});
                    await r.arrayBuffer();
                }""", url)
            if not result.value.ok:
                raise ValueError(f"BNZ PDF returned HTTP {result.value.status}")
            return result.value.body()
        yield read
