"""One fetcher per ATS. Each takes the company's board slug and returns every open posting as a Job.

All endpoints here are the public, unauthenticated ones the boards themselves use to render
careers pages. Nothing is scraped from HTML; the pages read (YC's, Google's and Apple's) carry
their postings as JSON in an attribute or a script.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import re
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from urllib.parse import quote

from .http import FetchError, get_json, get_text, post_json


class Partial(list):
    """Postings from a board that was only read newest-first up to a page limit.

    Anything older than the window is missing, so the poller only treats a posting on a
    partial board as new if its posted date is after the board was first seen.
    """


@dataclass(frozen=True)
class Job:
    company: str
    id: str
    title: str
    url: str
    location: str = ""  # every location, joined with " | "
    remote: bool | None = None
    posted: str | None = None  # UTC "YYYY-MM-DDTHH:MM:SSZ", or "YYYY-MM-DD" when the board gives no time
    department: str | None = None


def _join(*parts) -> str:
    seen, out = set(), []
    for p in parts:
        p = (p or "").strip() if isinstance(p, str) else ""
        if p and p.lower() not in seen:
            seen.add(p.lower())
            out.append(p)
    return " | ".join(out)


def _place(*parts) -> str:
    return ", ".join(p.strip() for p in parts if isinstance(p, str) and p.strip())


MAX_POSTINGS = 5000  # a board bigger than this is a marketplace or a wrong slug, not a company


def _check_size(n: int, slug: str) -> None:
    if n > MAX_POSTINGS:
        raise FetchError(f"{slug}: {n} postings is more than the {MAX_POSTINGS} limit; is this the right board?")


def _date(s) -> str | None:
    """A board's posted time as UTC "YYYY-MM-DDTHH:MM:SSZ", or just "YYYY-MM-DD" if it gives no time."""
    if not isinstance(s, str) or not re.match(r"\d{4}-\d{2}-\d{2}", s.strip()):
        return None
    s = s.strip()
    if len(s) == 10:
        return s
    try:
        t = dt.datetime.fromisoformat(s.replace(" UTC", "+00:00"))
    except ValueError:
        return s[:10]
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return _utc(t)


def _utc(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _workday_posted(text: str | None, today: dt.date | None = None) -> str | None:
    """Workday only says "Posted Today", "Posted Yesterday", "Posted 3 Days Ago" or "Posted 30+ Days Ago"."""
    today = today or dt.datetime.now(dt.timezone.utc).date()
    t = (text or "").lower()
    if "today" in t:
        return today.isoformat()
    if "yesterday" in t:
        return (today - dt.timedelta(days=1)).isoformat()
    m = re.search(r"(\d+)(\+?) days? ago", t)
    return (today - dt.timedelta(days=int(m.group(1)))).isoformat() if m else None


# --- the big three for startups -------------------------------------------------------------

def greenhouse(slug: str, company: str) -> list[Job]:
    data = get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
    return [Job(company, str(j["id"]), j["title"].strip(), j["absolute_url"],
                location=(j.get("location") or {}).get("name", ""),
                posted=_date(j.get("first_published")))  # not updated_at: edits aren't new postings
            for j in data["jobs"]]


def lever(slug: str, company: str) -> list[Job]:
    host = "api.eu.lever.co" if slug.startswith("eu:") else "api.lever.co"
    slug = slug.removeprefix("eu:")
    jobs, skip = [], 0
    while True:  # Lever returns everything by default; paging keeps huge boards bounded
        page = get_json(f"https://{host}/v0/postings/{slug}?mode=json&limit=500&skip={skip}")
        for j in page:
            cat = j.get("categories") or {}
            jobs.append(Job(company, j["id"], j["text"].strip(), j["hostedUrl"],
                            location=_join(cat.get("location"), *(cat.get("allLocations") or [])),
                            remote=(j.get("workplaceType") == "remote") or None,
                            posted=_ms_date(j.get("createdAt")), department=cat.get("team")))
        if len(page) < 500:
            return jobs
        skip += 500
        _check_size(skip, slug)


def _ms_date(ms) -> str | None:
    if not isinstance(ms, (int, float)):
        return None
    return _utc(dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc))


def ashby(slug: str, company: str) -> list[Job]:
    data = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{quote(slug)}")  # some have spaces
    out = []
    for j in data["jobs"]:
        if j.get("isListed") is False:
            continue
        addr = ((j.get("address") or {}).get("postalAddress") or {})
        out.append(Job(company, j["id"], j["title"].strip(), j["jobUrl"],
                       location=_join(j.get("location"),
                                      _place(addr.get("addressLocality"), addr.get("addressRegion"), addr.get("addressCountry")),
                                      *[s.get("location") for s in j.get("secondaryLocations") or []]),
                       remote=j.get("isRemote") or (j.get("workplaceType") == "Remote") or None,
                       posted=_date(j.get("publishedAt")), department=j.get("department")))
    return out


# --- other startup / mid-market boards -----------------------------------------------------

def workable(slug: str, company: str) -> list[Job]:
    data = get_json(f"https://apply.workable.com/api/v1/widget/accounts/{slug}")
    out = []
    for j in data["jobs"]:
        locs = [_place(l.get("city"), l.get("region"), l.get("country")) for l in j.get("locations") or []]
        out.append(Job(company, j["shortcode"], j["title"].strip(), j["url"],
                       location=_join(_place(j.get("city"), j.get("state"), j.get("country")), *locs),
                       remote=bool(j.get("telecommuting")) or None,
                       posted=_date(j.get("published_on")), department=j.get("department")))
    return out


def smartrecruiters(slug: str, company: str) -> list[Job]:
    out, offset = [], 0
    while True:
        page = get_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100&offset={offset}")
        _check_size(page.get("totalFound", 0), slug)
        for j in page["content"]:
            loc = j.get("location") or {}
            out.append(Job(company, j["id"], j["name"].strip(), f"https://jobs.smartrecruiters.com/{slug}/{j['id']}",
                           location=loc.get("fullLocation") or _place(loc.get("city"), loc.get("region"), loc.get("country")),
                           remote=loc.get("remote") or None, posted=_date(j.get("releasedDate")),
                           department=(j.get("department") or {}).get("label")))
        offset += len(page["content"])
        if not page["content"] or offset >= page.get("totalFound", 0):
            return out


def recruitee(slug: str, company: str) -> list[Job]:
    data = get_json(f"https://{slug}.recruitee.com/api/offers/")
    return [Job(company, str(j["id"]), j["title"].strip(), j["careers_url"],
                location=_join(j.get("location"), *[l.get("name") for l in j.get("locations") or []]),
                remote=j.get("remote") or None, posted=_date(j.get("published_at")),
                department=j.get("department"))
            for j in data["offers"] if j.get("status", "published") == "published"]


def bamboohr(slug: str, company: str) -> list[Job]:
    data = get_json(f"https://{slug}.bamboohr.com/careers/list", headers={"X-Requested-With": "XMLHttpRequest"})
    out = []
    for j in data["result"]:
        loc, ats = j.get("location") or {}, j.get("atsLocation") or {}
        out.append(Job(company, str(j["id"]), j["jobOpeningName"].strip(), f"https://{slug}.bamboohr.com/careers/{j['id']}",
                       location=_join(_place(loc.get("city"), loc.get("state")),
                                      _place(ats.get("city"), ats.get("state") or ats.get("province"), ats.get("country"))),
                       remote=bool(j.get("isRemote")) or j.get("locationType") == "1" or None,
                       department=j.get("departmentLabel")))
    return out


def breezy(slug: str, company: str) -> list[Job]:
    data = get_json(f"https://{slug}.breezy.hr/json")
    out = []
    for j in data:
        locs = [j.get("location") or {}, *(j.get("locations") or [])]
        out.append(Job(company, j["id"], j["name"].strip(), j["url"],
                       location=_join(*[l.get("name") for l in locs],
                                      *[(l.get("country") or {}).get("name") for l in locs]),
                       remote=any(l.get("is_remote") for l in locs) or None,
                       posted=_date(j.get("published_date")), department=j.get("department")))
    return out


def pinpoint(slug: str, company: str) -> list[Job]:
    data = get_json(f"https://{slug}.pinpointhq.com/postings.json")
    out = []
    for j in data["data"]:
        loc = j.get("location") or {}
        out.append(Job(company, str(j["id"]), j["title"].strip(), j["url"],
                       location=_join(loc.get("name"), _place(loc.get("city"), loc.get("province"))),
                       remote=(j.get("workplace_type") == "remote") or None,
                       department=((j.get("job") or {}).get("department") or {}).get("name")))
    return out


def rippling(slug: str, company: str) -> list[Job]:
    data = get_json(f"https://api.rippling.com/platform/api/ats/v1/board/{slug}/jobs")
    return [Job(company, j["uuid"], j["name"].strip(), j["url"],
                location=(j.get("workLocation") or {}).get("label", ""),
                department=(j.get("department") or {}).get("label"))
            for j in data]


def gem(slug: str, company: str) -> list[Job]:
    data = get_json(f"https://api.gem.com/job_board/v0/{slug}/job_posts/")
    return [Job(company, str(j["id"]), j["title"].strip(), j["absolute_url"],
                location=_join((j.get("location") or {}).get("name"),
                               *[(o.get("location") or {}).get("name") for o in j.get("offices") or []]),
                remote=(j.get("location_type") == "remote") or None,
                posted=_date(j.get("first_published_at")),
                department=((j.get("departments") or [{}])[0] or {}).get("name"))
            for j in data]


def dover(slug: str, company: str) -> list[Job]:
    page = get_json(f"https://app.dover.com/api/v1/careers-page-slug/{slug}")
    url = f"https://app.dover.com/api/v1/careers-page/{page['id']}/jobs"
    out = []
    while url:
        data = get_json(url)
        _check_size(data.get("count", 0), slug)
        for j in data["results"]:
            if not j.get("is_published", True) or j.get("is_sample"):
                continue
            locs = j.get("locations") or []
            out.append(Job(company, j["id"], j["title"].strip(), f"https://app.dover.com/apply/{slug}/{j['id']}",
                           location=_join(*[l.get("name") for l in locs]),
                           remote=(j.get("workplace_type") == "REMOTE") or None))
        url = data.get("next")
    return out


def manatal(slug: str, company: str) -> list[Job]:
    url = f"https://api.manatal.com/open/v3/career-page/{slug}/jobs/?page_size=100"
    out = []
    while url:
        data = get_json(url)
        _check_size(data.get("count", 0), slug)
        for j in data["results"]:
            out.append(Job(company, str(j["id"]), j["position_name"].strip(),
                           f"https://www.careers-page.com/{slug}/job/{j['hash']}",
                           location=j.get("location_display") or _place(j.get("city"), j.get("state"), j.get("country")),
                           remote=j.get("is_remote") or None))
        url = data.get("next")
    return out


TT = "{https://teamtailor.com/locations}"


def teamtailor(slug: str, company: str) -> list[Job]:
    host = slug if "." in slug else f"{slug}.teamtailor.com"
    root = ET.fromstring(get_text(f"https://{host}/jobs.rss", accept="application/rss+xml"))
    out = []
    for it in root.iter("item"):
        locs = [_place(l.findtext(f"{TT}city"), l.findtext(f"{TT}country")) or l.findtext(f"{TT}name")
                for l in it.iter(f"{TT}location")]
        out.append(Job(company, it.findtext("guid") or it.findtext("link"), (it.findtext("title") or "").strip(),
                       it.findtext("link") or "", location=_join(*locs),
                       remote=(it.findtext("remoteStatus") in ("fully", "remote")) or None,
                       posted=_rfc822_date(it.findtext("pubDate")), department=it.findtext(f"{TT}department")))
    return out


def _rfc822_date(s: str | None) -> str | None:
    try:
        return _utc(parsedate_to_datetime(s)) if s else None
    except (TypeError, ValueError):
        return None


def yc(slug: str, company: str) -> list[Job]:
    """Y Combinator's Work at a Startup, for YC companies that post nowhere else. slug is the
    company's YC directory slug, as in ycombinator.com/companies/{slug}/jobs. The page is an
    Inertia app: every posting is in the JSON of its data-page attribute."""
    page = get_text(f"https://www.ycombinator.com/companies/{quote(slug)}/jobs", accept="text/html")
    m = re.search(r'data-page="([^"]+)"', page)
    if not m:
        raise FetchError(f"no data-page JSON on the YC page for {slug}; did the layout change?")
    data = json.loads(html.unescape(m.group(1)))
    return [Job(company, str(j["id"]), j["title"].strip(), f"https://www.ycombinator.com{j['url']}",
                location=_join(*(j.get("location") or "").split(" / ")),
                remote=bool(_YC_REMOTE.search(j.get("location") or "")) or None,
                posted=_yc_posted(j.get("createdAt")), department=j.get("prettyRole"))
            for j in (data.get("props") or {}).get("jobPostings") or [] if j.get("title")]


_YC_REMOTE = re.compile(r"\bremote\b", re.I)
_YC_UNITS = {"minute": dt.timedelta(minutes=1), "hour": dt.timedelta(hours=1), "day": dt.timedelta(days=1),
             "month": dt.timedelta(days=30), "year": dt.timedelta(days=365)}


def _yc_posted(text: str | None, now: dt.datetime | None = None) -> str | None:
    """YC gives only Rails' "less than a minute", "about 23 hours", "3 days", "about 1 month"
    (ago). Minutes and hours become a UTC time; days and longer only a date."""
    now = now or dt.datetime.now(dt.timezone.utc)
    t = (text or "").lower()
    if "less than a minute" in t:
        return _utc(now)
    m = re.search(r"(\d+)\s+(minute|hour|day|month|year)s?", t)
    if not m:
        return None
    ago = now - int(m.group(1)) * _YC_UNITS[m.group(2)]
    return _utc(ago) if m.group(2) in ("minute", "hour") else ago.date().isoformat()


# --- enterprise, for the few large companies worth watching --------------------------------

PAGE_WORKERS = 4  # concurrent page requests within one board, for boards stuck at 10-20 per page
# Newest 100 postings; new ones land at the top, so an hourly run never fills this. 10 boards x
# 10 pages x EIGHTFOLD_DELAY is ~7 minutes, inside the workflow's 20.
EIGHTFOLD_PAGES = 10
EIGHTFOLD_DELAY = 4.0  # seconds between Eightfold requests (all boards together), under its ~20/minute limit


def _paged(first: dict, total: int, page_size: int, fetch_page, workers: int = PAGE_WORKERS) -> list[dict]:
    """The first page is already fetched; get the rest a few at a time, in order."""
    offsets = range(page_size, total, page_size)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return [first, *pool.map(fetch_page, offsets)]


def workday(slug: str, company: str, search: tuple[str, ...] = (), facets: dict | None = None) -> list[Job]:
    """slug is the careers-site URL, e.g. nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite.

    Workday pages 20 postings per request, reports the total only on the first page, and caps
    a listing at 2,000. For huge boards (Walmart) pass `search` terms: each is a separate
    Workday search and the results are merged. `facets` narrows every request to Workday's own
    filters, e.g. {"jobFamilyGroup": [<category ids>]} (ids are in the response's "facets"):
    Salesforce's 1,500-posting board rate-limits GitHub's runners, its engineering categories don't.
    """
    host, site = _workday_parts(slug)
    tenant = host.split(".")[0]
    api = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    out: dict[str, Job] = {}
    for text in search or ("",):
        page = lambda offset: post_json(api, {"appliedFacets": facets or {}, "limit": 20, "offset": offset, "searchText": text})
        first = page(0)
        total = first.get("total", 0)
        _check_size(total, slug)
        for p in _paged(first, total, 20, page):
            for j in p.get("jobPostings") or []:
                if "externalPath" in j and j.get("title") and j["externalPath"] not in out:  # some have no title
                    out[j["externalPath"]] = Job(company, j["externalPath"], j["title"].strip(),
                                                 f"https://{host}/{site}{j['externalPath']}",
                                                 location=_workday_location(j),
                                                 posted=_workday_posted(j.get("postedOn")))
    return list(out.values())


def ukg(slug: str, company: str) -> list[Job]:
    """UKG Pro (UltiPro) Recruiting. slug is the job board URL without https://, e.g.
    recruiting2.ultipro.com/WEB1004WEBIN/JobBoard/1786dc47-531b-4fc7-a333-399de6a6684c"""
    board = "https://" + re.sub(r"^https?://", "", slug).strip("/")
    if "/JobBoard/" not in board:
        raise FetchError(f"ukg slug should be the .../JobBoard/<id> URL, got {slug!r}")
    out, skip = [], 0
    while True:
        data = post_json(f"{board}/JobBoardView/LoadSearchResults", {
            "opportunitySearch": {"Top": 100, "Skip": skip, "QueryString": "", "Filters": [],
                                  "OrderBy": [{"Value": "postedDateDesc", "PropertyName": "PostedDate", "Ascending": False}]},
            "matchCriteria": {"PreferredJobs": [], "Educations": [], "LicenseAndCertifications": [], "Skills": [],
                              "hasNoLicenses": False, "SkippedSkills": []}})
        _check_size(data.get("totalCount", 0), slug)
        opps = data.get("opportunities") or []
        for o in opps:
            locs = []
            for l in o.get("Locations") or []:
                a = l.get("Address") or {}
                locs.append(_place(a.get("City"), (a.get("State") or {}).get("Name") if isinstance(a.get("State"), dict) else a.get("State"),
                                   (a.get("Country") or {}).get("Name")) or l.get("LocalizedDescription"))
            out.append(Job(company, o["Id"], o["Title"].strip(), f"{board}/OpportunityDetail?opportunityId={o['Id']}",
                           location=_join(*locs), posted=_date(o.get("PostedDate")), department=o.get("JobCategoryName")))
        skip += len(opps)
        if not opps or skip >= data.get("totalCount", 0):
            return out


def eightfold(slug: str, company: str) -> list[Job]:
    """slug is "careers-host/email-domain", e.g. explore.jobs.netflix.net/netflix.com.

    Eightfold has two public search APIs; older sites answer /api/apply/v2/jobs, newer ones
    ("PCSX") only /api/pcsx/search. Both return 10 postings per request and rate-limit hard
    (~20 requests a minute), so pages are read one at a time, newest first, and a big board
    is read as a Partial window of its newest postings.
    """
    host, _, domain = slug.partition("/")
    if not domain:
        raise FetchError(f"eightfold slug should look like host/domain.com, got {slug!r}")

    def paced(url):
        def page(start):
            _eightfold_turn()
            return get_json(url.format(start=start))
        return page

    try:
        get_page = paced(f"https://{host}/api/apply/v2/jobs?domain={domain}&start={{start}}&num=10&sort_by=new")
        first, unwrap = get_page(0), lambda p: p
    except FetchError as e:
        if e.status != 403:
            raise
        get_page = paced(f"https://{host}/api/pcsx/search?domain={domain}&start={{start}}")  # sorted by date already
        first, unwrap = get_page(0), lambda p: p["data"]
    total = unwrap(first).get("count", 0)
    _check_size(total, slug)
    partial = total > EIGHTFOLD_PAGES * 10
    out = Partial() if partial else []
    for p in _paged(first, min(total, EIGHTFOLD_PAGES * 10), 10, get_page, workers=1):
        for j in unwrap(p).get("positions") or []:
            url = j.get("canonicalPositionUrl") or f"https://{host}{j.get('positionUrl', '')}"
            ts = j.get("postedTs") or j.get("t_create")
            out.append(Job(company, str(j["id"]), j["name"].strip(), url,
                           location=_join(*(j.get("locations") or []), j.get("location")),
                           remote=(j.get("workLocationOption") == "remote") or None,
                           posted=_ms_date(ts * 1000) if isinstance(ts, (int, float)) else None,
                           department=j.get("department")))
    return out


_eightfold_lock = threading.Lock()
_eightfold_next = 0.0


def _eightfold_turn() -> None:
    """Wait for this request's slot. Eightfold's limit is per client across all its customers'
    sites (Netflix, Qualcomm, Lam and Infineon in parallel got 429s), so every Eightfold
    request in the run shares one EIGHTFOLD_DELAY spacing."""
    global _eightfold_next
    with _eightfold_lock:
        now = time.monotonic()
        wait = max(0.0, _eightfold_next - now)
        _eightfold_next = max(now, _eightfold_next) + EIGHTFOLD_DELAY
    time.sleep(wait)


def oracle(slug: str, company: str) -> list[Job]:
    """Oracle Recruiting Cloud. slug is "host/siteNumber", e.g. ibqbjb.fa.ocs.oraclecloud.com/CX_1
    (the site number is in the careers page URL or source)."""
    host, _, site = slug.partition("/")
    if not site:
        raise FetchError(f"oracle slug should look like host/CX_1, got {slug!r}")
    out, offset = [], 0
    while True:
        data = get_json(f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions?onlyData=true"
                        f"&expand=requisitionList.secondaryLocations"
                        f"&finder=findReqs;siteNumber={site},limit=200,offset={offset},sortBy=POSTING_DATES_DESC")
        item = (data.get("items") or [{}])[0]
        _check_size(item.get("TotalJobsCount", 0), slug)
        reqs = item.get("requisitionList") or []
        for r in reqs:
            out.append(Job(company, str(r["Id"]), r["Title"].strip(),
                           f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{r['Id']}",
                           location=_join(r.get("PrimaryLocation"), *[s.get("Name") for s in r.get("secondaryLocations") or []]),
                           remote=(r.get("WorkplaceType") == "Remote") or None,
                           posted=_date(r.get("PostedDate"))))
        offset += len(reqs)
        if not reqs or offset >= item.get("TotalJobsCount", 0):
            return out


def jibe(slug: str, company: str) -> list[Job]:
    """Jibe (iCIMS Talent Cloud) careers sites. slug is the site host and the path its job pages
    live under, e.g. careers.amd.com/careers-home for careers.amd.com/careers-home/jobs/93267."""
    host, _, prefix = slug.partition("/")
    if not prefix:
        raise FetchError(f"jibe slug should look like host/path, e.g. careers.amd.com/careers-home, got {slug!r}")
    page = lambda n: get_json(f"https://{host}/api/jobs?page={n // 100 + 1}&limit=100&sortBy=posted_date&descending=true")
    first = page(0)
    total = first.get("totalCount") or 0
    _check_size(total, slug)
    out = []
    for p in _paged(first, total, 100, page):
        for j in (x["data"] for x in p.get("jobs") or []):
            extra = j.get("additional_locations") or []
            places = [_place(l.get("city"), l.get("state"), l.get("country"))
                      for l in [j, *(extra if isinstance(extra, list) else [extra])]]
            out.append(Job(company, str(j["slug"]), j["title"].strip(), f"https://{host}/{prefix}/jobs/{j['slug']}",
                           location=_join(*places) or j.get("full_location", ""),
                           posted=_date((j.get("posted_date") or "").replace("+0000", "+00:00")),
                           department=_first(j.get("category"))))
    return out


def _first(x) -> str | None:
    """A field that's a string on some Jibe sites and a list of strings on others."""
    x = (x[0] if x else None) if isinstance(x, list) else x
    return x.strip() or None if isinstance(x, str) else None


def successfactors(slug: str, company: str) -> list[Job]:
    """SAP SuccessFactors career sites (Recruiting Marketing). slug is the site host, e.g.
    careers.qorvo.com. Its RSS feed lists every posting, newest first, with the location in
    the title: "Principal Research Scientist (Richardson, TX, US, 75080)"."""
    root = ET.fromstring(get_text(f"https://{slug}/services/rss/job/?locale=en_US&keywords=&rows={MAX_POSTINGS + 1}",
                                  accept="application/rss+xml"))
    items = list(root.iter("item"))
    _check_size(len(items), slug)
    out = []
    for it in items:
        link = (it.findtext("link") or "").split("?")[0]
        m = re.match(r"(.*?)\s*\(([^()]*)\)\s*$", (it.findtext("title") or "").strip())
        title, loc = (m.group(1), m.group(2)) if m else ((it.findtext("title") or "").strip(), "")
        posted = _rfc822_date(it.findtext("pubDate"))  # midnight Pacific: only the date means anything
        out.append(Job(company, link.rstrip("/").rsplit("/", 1)[-1], title, link,
                       location=re.sub(r",\s*\d{5}(?:-\d{4})?$", "", loc), posted=posted and posted[:10]))
    return out


# --- companies on their own careers sites ----------------------------------------------------
# Each is a search newest first, read up to a page limit as a Partial: an hourly run only ever
# needs the top few pages, and the whole boards (Amazon's US one alone is ~10,000) are too big.

AMAZON_PAGES = 3  # of 100, per category
GOOGLE_PAGES = 10  # of 20
APPLE_PAGES = 15  # of 20; about 2 in 3 of Apple's US postings are retail store roles


def amazon(slug: str, company: str) -> list[Job]:
    """amazon.jobs. slug is a comma-separated list of its job categories, as in its search URLs,
    e.g. software-development,machine-learning-science. US postings only."""
    out, seen = Partial(), set()
    for cat in (c.strip() for c in slug.split(",") if c.strip()):
        page = lambda offset, cat=cat: get_json(
            f"https://www.amazon.jobs/en/search.json?offset={offset}&result_limit=100&sort=recent"
            f"&normalized_country_code%5B%5D=USA&category%5B%5D={quote(cat)}")
        first = page(0)
        for p in _paged(first, min(first.get("hits") or 0, AMAZON_PAGES * 100), 100, page):
            for j in p.get("jobs") or []:
                if j.get("id_icims") and j.get("title") and j["id_icims"] not in seen:
                    seen.add(j["id_icims"])
                    out.append(Job(company, j["id_icims"], j["title"].strip(), f"https://www.amazon.jobs{j['job_path']}",
                                   location=j.get("normalized_location") or j.get("location") or "",
                                   posted=_long_date(j.get("posted_date")), department=j.get("job_category")))
    return out


def _long_date(s: str | None) -> str | None:
    """"November 25, 2026" -> "2026-11-25"."""
    try:
        return dt.datetime.strptime((s or "").strip(), "%B %d, %Y").date().isoformat()
    except ValueError:
        return None


def google(slug: str, company: str) -> list[Job]:
    """google.com/about/careers. slug is the location filter, e.g. "United States". Each results
    page carries its 20 postings as JSON in an AF_initDataCallback script (key ds:1)."""
    base = f"https://www.google.com/about/careers/applications/jobs/results?location={quote(slug)}&sort_by=date"

    def page(offset):
        text = get_text(f"{base}&page={offset // 20 + 1}", accept="text/html")
        m = re.search(r"AF_initDataCallback\(\{key: 'ds:1', hash: '\d+', data:(.*?), sideChannel:", text, re.S)
        if not m:
            raise FetchError(f"no ds:1 data on Google's results page for {slug}; did the layout change?")
        return json.loads(m.group(1))

    first = page(0)
    total = first[2] if len(first) > 2 and isinstance(first[2], int) else 0
    out = Partial()
    for p in _paged(first, min(total, GOOGLE_PAGES * 20), 20, page):
        for r in p[0] or []:
            # [0] id, [1] title, [7] team, [9] locations, [14] published (seconds, nanos): a
            # repost has an old created time in [12] but is new to this list.
            when = r[14] if len(r) > 14 and r[14] else None
            out.append(Job(company, str(r[0]), r[1].strip(),
                           f"https://www.google.com/about/careers/applications/jobs/results/{r[0]}",
                           location=_join(*(l[0] for l in r[9] or [] if l and isinstance(l[0], str))),
                           posted=_ms_date(when[0] * 1000) if when else None, department=r[7]))
    return out


def apple(slug: str, company: str) -> list[Job]:
    """jobs.apple.com. slug is the location key from its search URLs, e.g. united-states-USA. Each
    search page carries its 20 results as JSON in window.__staticRouterHydrationData."""
    def page(offset):
        text = get_text(f"https://jobs.apple.com/en-us/search?sort=newest&location={quote(slug)}"
                        f"&page={offset // 20 + 1}", accept="text/html")
        m = re.search(r'window\.__staticRouterHydrationData = JSON\.parse\("(.*?)"\);', text, re.S)
        if not m:
            raise FetchError(f"no hydration data on Apple's search page for {slug}; did the layout change?")
        return json.loads(json.loads(f'"{m.group(1)}"'))["loaderData"]["search"]

    first = page(0)
    out = Partial()
    for p in _paged(first, min(first.get("totalRecords") or 0, APPLE_PAGES * 20), 20, page):
        for r in p.get("searchResults") or []:
            out.append(Job(company, r["id"], r["postingTitle"].strip(),
                           f"https://jobs.apple.com/en-us/details/{r['positionId']}/{r.get('transformedPostingTitle', '')}",
                           location=_join(*(_place(l.get("name"), l.get("countryName")) for l in r.get("locations") or [])),
                           remote=r.get("homeOffice") or None,
                           # nanoseconds, which fromisoformat won't take
                           posted=_date(re.sub(r"(\.\d{6})\d+", r"\1", r.get("postDateInGMT") or "")),
                           department=(r.get("team") or {}).get("teamName")))
    return out


def _workday_location(j: dict) -> str:
    """Workday shows multi-city postings as just "2 Locations"; the primary one is in the job's
    path, e.g. /job/India-Gurugram/... or /job/US-CA-Santa-Clara/..."""
    text = j.get("locationsText", "")
    m = re.fullmatch(r"(\d+) Locations?", text.strip())
    seg = re.match(r"/job/([^/]+)/", j.get("externalPath", ""))
    if m and seg:
        return f"{seg.group(1).replace('-', ' ')} (+{int(m.group(1)) - 1} more)"
    return text


def _workday_parts(slug: str) -> tuple[str, str]:
    s = re.sub(r"^https?://", "", slug).strip("/")
    host, _, path = s.partition("/")
    parts = [p for p in path.split("/") if p and not re.fullmatch(r"[a-z]{2}-[A-Z]{2}", p)]
    if not host.endswith("myworkdayjobs.com") or not parts:
        raise FetchError(f"workday slug should look like tenant.wdN.myworkdayjobs.com/SiteName, got {slug!r}")
    return host, parts[0]


FETCHERS = {
    "greenhouse": greenhouse, "lever": lever, "ashby": ashby, "workable": workable,
    "smartrecruiters": smartrecruiters, "recruitee": recruitee, "bamboohr": bamboohr,
    "breezy": breezy, "pinpoint": pinpoint, "rippling": rippling, "gem": gem, "dover": dover,
    "manatal": manatal, "teamtailor": teamtailor, "workday": workday, "eightfold": eightfold,
    "oracle": oracle, "ukg": ukg, "jibe": jibe, "successfactors": successfactors, "yc": yc,
    "amazon": amazon, "google": google, "apple": apple,
}

# Public board URL per ATS, for the discovery helper and for humans checking a slug.
BOARD_URL = {
    "greenhouse": "https://job-boards.greenhouse.io/{slug}",
    "lever": "https://jobs.lever.co/{slug}",
    "ashby": "https://jobs.ashbyhq.com/{slug}",
    "workable": "https://apply.workable.com/{slug}",
    "smartrecruiters": "https://jobs.smartrecruiters.com/{slug}",
    "recruitee": "https://{slug}.recruitee.com",
    "bamboohr": "https://{slug}.bamboohr.com/careers",
    "breezy": "https://{slug}.breezy.hr",
    "pinpoint": "https://{slug}.pinpointhq.com",
    "rippling": "https://ats.rippling.com/{slug}/jobs",
    "gem": "https://jobs.gem.com/{slug}",
    "dover": "https://app.dover.com/jobs/{slug}",
    "manatal": "https://www.careers-page.com/{slug}",
    "teamtailor": "https://{slug}.teamtailor.com/jobs",
    "workday": "https://{slug}",
    "jibe": "https://{slug}/jobs",
    "successfactors": "https://{slug}/search/",
    "yc": "https://www.ycombinator.com/companies/{slug}/jobs",
    "amazon": "https://www.amazon.jobs/en/search?sort=recent&country%5B%5D=USA",
    "google": "https://www.google.com/about/careers/applications/jobs/results?location={slug}&sort_by=date",
    "apple": "https://jobs.apple.com/en-us/search?sort=newest&location={slug}",
}


def board_url(ats: str, slug: str) -> str:
    if ats == "eightfold":
        return f"https://{slug.partition('/')[0]}/careers"
    if ats == "oracle":
        host, _, site = slug.partition("/")
        return f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}"
    if ats == "ukg":
        return "https://" + re.sub(r"^https?://", "", slug)
    return BOARD_URL[ats].format(slug=quote(slug, safe="/.:"))
