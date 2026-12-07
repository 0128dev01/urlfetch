from __future__ import annotations

import html
import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timedelta
from urllib.parse import urlencode, urlparse

import httpx

import store

SEARCH_PATH = "/jobs/remote/engineering/mid-level/senior"
SEARCH_QUERY = {
    "search": "engineer",
    "daysSinceUpdated": "3",
    "country": "USA",
    "allLocations": "true",
}
SITE = "https://builtin.com"
MAX_PAGES = 30

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml",
}


class BuiltinError(RuntimeError):
    pass


def search_url(page: int = 1) -> str:
    query = dict(SEARCH_QUERY)
    if page > 1:
        query["page"] = str(page)
    return f"{SITE}{SEARCH_PATH}?{urlencode(query)}"


def _get(page: int) -> str:
    try:
        with httpx.Client(headers=HEADERS, timeout=40, follow_redirects=True) as client:
            resp = client.get(search_url(page))
    except httpx.HTTPError as exc:
        raise BuiltinError(f"Built In request failed: {exc}") from exc
    if resp.status_code >= 400:
        raise BuiltinError(f"Built In request failed ({resp.status_code}).")
    return resp.text


def _max_page(page_html: str) -> int:
    numbers = [int(item) for item in re.findall(r"[?&](?:amp;)?page=(\d+)", page_html)]
    if not numbers:
        return 1
    return max(1, min(max(numbers), MAX_PAGES))


def _clean(value: str) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", value or ""))
    return re.sub(r"\s+", " ", text).strip()


def _posted_stamp(label: str) -> tuple[str, str]:
    text = (label or "").strip().lower()
    moment = store.local_now()
    amount = 0
    match = re.search(r"\d+", text)
    if match:
        amount = int(match.group())
    if "minute" in text:
        moment -= timedelta(minutes=amount or 1)
    elif "hour" in text:
        moment -= timedelta(hours=amount or 1)
    elif text == "yesterday":
        moment -= timedelta(days=1)
    elif "day" in text:
        moment -= timedelta(days=amount or 1)
    publish_time = moment.isoformat(timespec="seconds")
    return publish_time, moment.strftime("%Y-%m-%d")


def _parse_page(page_html: str) -> list[dict]:
    parts = re.split(r'id="job-card-(\d+)"', page_html)
    jobs: list[dict] = []
    for index in range(1, len(parts), 2):
        job_id = parts[index]
        chunk = parts[index + 1]
        href = re.search(r'href="(/job/[^"]+)"[^>]*data-id="job-card-title"', chunk)
        title_match = re.search(r'data-id="job-card-title"[^>]*>(.*?)</a>', chunk, re.S)
        if not href or not title_match:
            continue
        title = _clean(title_match.group(1))
        if not title:
            continue
        company_match = re.search(
            r'data-id="company-title"[^>]*>\s*<span>(.*?)</span>',
            chunk,
            re.S,
        )
        posted_match = re.search(r'fa-clock[^>]*>\s*</i>\s*([^<]+)', chunk)
        salary_match = re.search(
            r"(\d[\d,]*K\s*-\s*\d[\d,]*K(?:\s+Annually)?|\d[\d,]*K(?:\s+Annually)?)",
            chunk,
            re.I,
        )
        places = [
            _clean(item)
            for item in re.findall(r"text-truncate&#x27;&gt;([^&<]+)", chunk)
        ]
        places = [item for item in places if item]
        work_match = re.search(
            r"fa-house-building[\s\S]{0,240}?font-barlow text-gray-04[^>]*>([^<]+)",
            chunk,
        )
        work_model = _clean(work_match.group(1)) if work_match else "Remote"
        location = work_model
        if places:
            location = f"{work_model} · {', '.join(places[:3])}"
        posted_label = _clean(posted_match.group(1)) if posted_match else ""
        publish_time, posted_date = _posted_stamp(posted_label)
        jobs.append(
            {
                "job_id": f"builtin-{job_id}",
                "title": title,
                "company": _clean(company_match.group(1)) if company_match else "",
                "apply_url": SITE + href.group(1),
                "jobright_url": "",
                "salary": _clean(salary_match.group(1)) if salary_match else "",
                "location": location,
                "remote": "remote" in work_model.lower() or not work_model,
                "seniority": "",
                "work_model": work_model,
                "posted": posted_label,
                "publish_time": publish_time,
                "posted_date": posted_date,
                "match": None,
                "status": "new",
                "source": "builtin",
                "link_host": "builtin.com",
            }
        )
    return jobs


def fetch_jobs() -> list[dict]:
    first = _get(1)
    last = _max_page(first)
    pages = {1: first}
    if last > 1:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = {pool.submit(_get, page): page for page in range(2, last + 1)}
            for future in as_completed(futures):
                page = futures[future]
                pages[page] = future.result()

    jobs: list[dict] = []
    seen: set[str] = set()
    for page in range(1, last + 1):
        for job in _parse_page(pages.get(page) or ""):
            if job["job_id"] in seen:
                continue
            seen.add(job["job_id"])
            jobs.append(job)
    if not jobs:
        raise BuiltinError("Built In returned no job links.")
    return jobs


def _host(url: str) -> str:
    host = urlparse(url or "").netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def _is_builtin(url: str) -> bool:
    host = _host(url)
    return not host or host == "builtin.com" or host.endswith(".builtin.com")


def _continue_profile() -> tuple[str, str, str]:
    current = store.load_state()
    return (
        str(current.get("builtin_first_name") or "").strip(),
        str(current.get("builtin_last_name") or "").strip(),
        str(current.get("builtin_email") or "").strip(),
    )


def _apply_target(page_html: str) -> tuple[bool, str] | None:
    start = page_html.find("Builtin.jobPostInit(")
    if start < 0:
        return None
    try:
        data, _end = json.JSONDecoder().raw_decode(page_html[start + len("Builtin.jobPostInit(") :])
    except json.JSONDecodeError:
        return None
    job = data.get("job") if isinstance(data, dict) else None
    if not isinstance(job, dict):
        return None
    return bool(job.get("isEasyApply")), str(job.get("applyUrl") or "")


def _follow_apply(client: httpx.Client, job_url: str, apply_url: str) -> str:
    current = apply_url if apply_url.startswith("http") else f"{SITE}{apply_url}"
    for _ in range(6):
        try:
            resp = client.get(current, headers={"Referer": job_url})
        except httpx.HTTPError:
            return job_url
        location = resp.headers.get("location") or ""
        if resp.status_code < 300 or resp.status_code >= 400 or not location:
            return str(resp.url)
        if location.startswith("/"):
            location = f"{SITE}{location}"
        if not _is_builtin(location):
            return location
        current = location
    return job_url


def _open_continue_session(client: httpx.Client, job_url: str, first: str, last: str, email: str) -> None:
    page = job_url.split("?", 1)[0]
    resp = None
    try:
        client.get(page)
        resp = client.post(
            f"{page}?handler=HandleSaveNewUser",
            json={"firstName": first, "lastName": last, "email": email},
            headers={
                "Content-Type": "application/json",
                "Origin": SITE,
                "Referer": page,
            },
        )
        payload = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        if resp is not None and resp.status_code == 429:
            raise BuiltinError("Built In is limiting requests. These pages will be checked again.") from exc
        raise BuiltinError("Built In did not accept the continue info.") from exc
    if payload.get("status") == "success":
        return
    errors = payload.get("errors") if isinstance(payload.get("errors"), dict) else {}
    message = str(errors.get("message") or "Built In did not accept the continue info.")
    raise BuiltinError(message)


def _apply_link_host(job: dict) -> None:
    host = _host(str(job.get("apply_url") or ""))
    if host:
        job["link_host"] = host


def _resolve_one(cookies: dict[str, str], job: dict) -> str:
    job_url = str(job.get("apply_url") or "")
    if not job_url:
        return ""
    try:
        with httpx.Client(headers=HEADERS, cookies=cookies, timeout=40, follow_redirects=False) as client:
            page = client.get(job_url)
            target = _apply_target(page.text)
            if target is None:
                job["builtin_apply"] = "pending"
                return job_url
            easy, apply_url = target
            if easy:
                job["builtin_apply"] = "easy"
                return job_url
            if not apply_url:
                job["builtin_apply"] = "pending"
                return job_url
            if apply_url.startswith("http") and not _is_builtin(apply_url):
                job["builtin_apply"] = "external"
                return apply_url
            final = _follow_apply(client, job_url, apply_url)
    except httpx.HTTPError:
        return job_url
    if final and not _is_builtin(final):
        job["builtin_apply"] = "external"
        return final
    job["builtin_apply"] = "pending"
    return job_url


def _saved_unresolved(known: dict, fetched_ids: set[str]) -> list[dict]:
    """Built In rows still pointing at a builtin.com page that we have not checked."""
    extra: list[dict] = []
    for job_id, job in known.items():
        if job_id in fetched_ids or str(job.get("source") or "") != "builtin":
            continue
        if str(job.get("builtin_apply") or "") == "easy":
            continue
        if not _is_builtin(str(job.get("apply_url") or "")):
            continue
        extra.append(dict(job))
    return extra


def resolve_direct_links(jobs: list[dict], known: dict | None = None) -> int:
    """Replace non-easy-apply Built In pages with the company apply URL."""
    def finish(count: int) -> int:
        for job in jobs:
            _apply_link_host(job)
        return count

    first, last, email = _continue_profile()
    if not first or not last or not email:
        return finish(0)
    known = known or {}
    direct = 0
    pending: list[dict] = []
    for job in jobs:
        existing = known.get(job["job_id"]) or {}
        current_url = str(existing.get("apply_url") or "")
        kind = str(existing.get("builtin_apply") or "")
        if kind == "easy" and _is_builtin(current_url or str(job.get("apply_url") or "")):
            if current_url:
                job["apply_url"] = current_url
            job["builtin_apply"] = kind
            continue
        if current_url and not _is_builtin(current_url):
            job["apply_url"] = current_url
            job["builtin_apply"] = "external"
            direct += 1
            continue
        pending.append(job)
    if not pending:
        return finish(direct)
    seed = str(pending[0].get("apply_url") or "")
    with httpx.Client(headers=HEADERS, timeout=40, follow_redirects=False) as client:
        _open_continue_session(client, seed, first, last, email)
        cookies = {name: value for name, value in client.cookies.items()}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {pool.submit(_resolve_one, cookies, job): job for job in pending}
        for future in as_completed(futures):
            job = futures[future]
            final = future.result()
            if final and not _is_builtin(final):
                job["apply_url"] = final
                job["builtin_apply"] = "external"
                direct += 1
    return finish(direct)


def save_jobs(jobs: list[dict] | None = None) -> tuple[int, int, int, int, int]:
    """Store Built In jobs. Returns fetched, added, title-filtered, direct links, link matches."""
    fetched = jobs if jobs is not None else fetch_jobs()
    current = store.load_state()
    known = current.get("jobs") or {}
    added = sum(1 for job in fetched if job["job_id"] not in known)
    batch = fetched + _saved_unresolved(known, {job["job_id"] for job in fetched})
    direct = resolve_direct_links(batch, known)
    store.upsert_jobs(
        batch,
        int(current.get("next_position") or 0),
        0,
        current.get("filter_chips") or [],
        False,
        bool(current.get("has_more")),
    )
    skipped, _restored = store.apply_builtin_title_filter()
    store.sync_apply_link_hosts()
    matched = store.apply_builtin_link_matches()
    return len(fetched), added, skipped, direct, matched
