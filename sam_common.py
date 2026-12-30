from __future__ import annotations

import time
import copy
import html
import re
import sys
import json
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Tuple

import requests

RETRYABLE_STATUS = {429, 500, 502, 503, 504}
WATCHLIST_SCOPE = "reported-or-explicit-v1"


def load_opportunity_state(path: Path, opportunity_type: type) -> Dict[str, Any]:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("version") != 1 or not isinstance(data.get("opportunities"), list):
        raise ValueError(f"Invalid opportunity state: {path}")
    if data.get("watchlist_scope") != WATCHLIST_SCOPE:
        raise ValueError(f"Legacy full-result state requires bootstrap_opportunity_state.py migration: {path}")
    return {o.noticeId: o for raw in data["opportunities"]
            for o in [opportunity_type(**raw)] if o.noticeId}


def save_opportunity_state(path: Path, opportunities: list[Any]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"version": 1, "watchlist_scope": WATCHLIST_SCOPE,
                                     "opportunities": [asdict(o) for o in opportunities]},
                                    ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def select_watchlist(scored: list[Any], previous: Dict[str, Any], reported: list[Any]) -> list[Any]:
    """Track prior reported/explicit saves until confirmed closed, plus today's report."""
    ids = set(previous) | {o.noticeId for o in reported}
    return [o for o in scored if o.noticeId in ids or o.explicitly_saved]


def successor_matches(old: Any, new: Any) -> bool:
    """Never reconnect versions on title alone."""
    if old.noticeId == new.noticeId or new.refresh_status != "current":
        return False
    if not old.fullParentPathCode or old.fullParentPathCode != new.fullParentPathCode:
        return False
    if not new.postedDate or not old.postedDate or new.postedDate <= old.postedDate:
        return False
    if old.type and new.type and old.type != new.type:
        return False
    if old.solicitationNumber:
        return old.solicitationNumber == new.solicitationNumber
    # Legacy records lack solicitation numbers. Require multiple shared original attachments.
    return bool(old.title and old.title == new.title and
                len(set(old.resourceLinks) & set(new.resourceLinks)) >= 2)


def reconcile_notice_versions(seen: Dict[str, Any], previous: Dict[str, Any]) -> Dict[str, Any]:
    """Move tracking to an unambiguous newer version already obtained by discovery."""
    tracked = dict(previous)
    for notice_id, old in previous.items():
        current = seen.get(notice_id)
        if current is not None:
            current.explicitly_saved = current.explicitly_saved or old.explicitly_saved
            current.previous_notice_ids = list(dict.fromkeys(current.previous_notice_ids + old.previous_notice_ids))
            current.solicitationNumber = current.solicitationNumber or old.solicitationNumber
    proposals = {}
    for notice_id, old in previous.items():
        current = seen.get(notice_id)
        if current is None or current.refresh_status != "unavailable":
            continue
        matches = [o for o in seen.values() if successor_matches(old, o)]
        if len(matches) == 1:
            proposals[notice_id] = matches[0]
    targets = [o.noticeId for o in proposals.values()]
    for notice_id, new in proposals.items():
        if targets.count(new.noticeId) != 1:
            continue
        old = previous[notice_id]
        new.previous_notice_ids = list(dict.fromkeys(new.previous_notice_ids + old.previous_notice_ids + [notice_id]))
        new.explicitly_saved = new.explicitly_saved or old.explicitly_saved
        tracked.pop(notice_id, None)
        tracked[new.noticeId] = new
        seen.pop(notice_id, None)
        print(f"[INFO] Saved notice {notice_id}: tracking verified newer notice {new.noticeId}")
    return tracked


def response_deadline_open(deadline: Any, now: datetime) -> bool:
    if not deadline:
        return True
    try:
        due = datetime.fromisoformat(str(deadline).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        raise ValueError(f"Unparseable response deadline: {deadline}")
    if due.tzinfo is None:
        due = due.replace(tzinfo=timezone.utc)
    return due.astimezone(timezone.utc) > now.astimezone(timezone.utc)


def refresh_saved_opportunities(
    api_key: str,
    saved: Dict[str, Any],
    today: date,
    search: Callable[[str, Dict[str, Any]], Dict[str, Any]],
    normalize: Callable[[Dict[str, Any]], Any],
) -> Tuple[Dict[str, Any], list[Dict[str, Any]], int]:
    """Refresh every saved ID before considering its cached deadline.

    The public API requires posted-date bounds no wider than one year. Look
    newest first, then search older slices back through the original posting.
    An empty successful lookup retains a clearly marked cached record for retry.
    Request failures still stop the run so API/quota errors are not concealed.
    """
    refreshed: Dict[str, Any] = {}
    timings: list[Dict[str, Any]] = []
    total_calls = 0
    for notice_id, old in saved.items():
        started = time.monotonic()
        try:
            posted = date.fromisoformat((old.postedDate or "")[:10])
        except ValueError:
            posted = today - timedelta(days=364)
        end = today
        calls = 0
        found = None
        while end >= posted:
            start = max(posted, end - timedelta(days=364))
            params = {"postedFrom": start.strftime("%m/%d/%Y"),
                      "postedTo": end.strftime("%m/%d/%Y"),
                      "noticeid": notice_id, "limit": 10, "offset": 0}
            try:
                data = search(api_key, params)
            except Exception as exc:
                raise RuntimeError(f"Could not refresh saved notice {notice_id}") from exc
            calls += 1
            for item in data.get("opportunitiesData") or []:
                if item.get("noticeId") == notice_id:
                    found = normalize(item)
                    if not found.description_text:
                        found.description_text = old.description_text
                    found.explicitly_saved = old.explicitly_saved
                    found.previous_notice_ids = old.previous_notice_ids
                    found.solicitationNumber = found.solicitationNumber or old.solicitationNumber
                    break
            if found is not None:
                break
            end = start - timedelta(days=1)
        if found is None:
            found = retain_unavailable_notice(old)
        refreshed[notice_id] = found
        total_calls += calls
        timings.append({"query": f"notice:{notice_id}",
                        "seconds": round(time.monotonic() - started, 3),
                        "api_calls": calls, "items_returned": int(found.refresh_status != "unavailable"),
                        "refresh_status": found.refresh_status})
    return refreshed, timings, total_calls


def sam_search_with_retry(
    url: str,
    api_key: str,
    params: Dict[str, Any],
    *,
    timeout: int = 60,
    max_attempts: int = 4,
    backoff_seconds: float = 1.0,
) -> Dict[str, Any]:
    """Call the SAM.gov opportunities endpoint with bounded retries.

    Retries network failures plus 429/5xx responses. Error messages never include
    the API key.
    """
    query = dict(params)
    query["api_key"] = api_key
    last_error: Exception | None = None

    for attempt in range(1, max_attempts + 1):
        try:
            response = requests.get(url, params=query, timeout=timeout)
        except requests.RequestException as exc:
            last_error = exc
            if attempt == max_attempts:
                break
        else:
            if response.status_code == 200:
                try:
                    return response.json()
                except ValueError as exc:
                    raise RuntimeError("SAM API returned invalid JSON") from exc

            snippet = (response.text or "")[:500].replace("\n", " ")
            if response.status_code == 429:
                try:
                    quota = response.json()
                except ValueError:
                    quota = {}
                if isinstance(quota, dict) and quota.get("nextAccessTime"):
                    # A daily quota cannot recover during short backoff retries.
                    raise RuntimeError("SAM daily API quota exhausted; next access: " +
                                       str(quota["nextAccessTime"])[:100])
            if response.status_code not in RETRYABLE_STATUS:
                raise RuntimeError(f"SAM API error {response.status_code}: {snippet}")

            last_error = RuntimeError(
                f"SAM API retryable error {response.status_code}: {snippet}"
            )
            if attempt == max_attempts:
                break

            retry_after = response.headers.get("Retry-After")
            try:
                delay = (
                    float(retry_after)
                    if retry_after
                    else backoff_seconds * (2 ** (attempt - 1))
                )
            except (TypeError, ValueError):
                delay = backoff_seconds * (2 ** (attempt - 1))
            time.sleep(min(max(delay, 0.0), 60.0))
            continue

        time.sleep(min(backoff_seconds * (2 ** (attempt - 1)), 60.0))

    raise RuntimeError(
        f"SAM API request failed after {max_attempts} attempts"
    ) from last_error


def deadline_urgency_flag(deadline: Any, as_of: Any = None, urgent_days: int = 3) -> str:
    """Return an exclamation flag when a response deadline is very close."""
    if not deadline:
        return ""
    from datetime import datetime, timezone

    try:
        due = datetime.fromisoformat(str(deadline).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return ""

    if due.tzinfo is None:
        due = due.replace(tzinfo=timezone.utc)

    if as_of is None:
        now = datetime.now(timezone.utc)
    elif getattr(as_of, "tzinfo", None) is None:
        now = as_of.replace(tzinfo=timezone.utc)
    else:
        now = as_of.astimezone(timezone.utc)

    seconds_left = (due.astimezone(timezone.utc) - now).total_seconds()
    return "❗" if 0 <= seconds_left <= urgent_days * 86400 else ""


def write_runtime_metrics(
    scanner: str,
    queries: list[Dict[str, Any]],
    total_elapsed_seconds: float,
    api_calls: int,
    *,
    timeout_minutes: int = 60,
    path: str = "runtime_metrics.json",
) -> str:
    """Write consistent per-query and total runtime telemetry."""
    import json
    from datetime import datetime, timezone

    threshold_seconds = timeout_minutes * 60
    payload = {
        "scanner": scanner,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "timeout_minutes": timeout_minutes,
        "total_elapsed_seconds": round(float(total_elapsed_seconds), 3),
        "total_threshold_pct": round(float(total_elapsed_seconds) / threshold_seconds * 100, 2),
        "near_timeout": float(total_elapsed_seconds) >= 50 * 60,
        "timeout_threshold_reached": float(total_elapsed_seconds) >= threshold_seconds,
        "api_calls": int(api_calls),
        "queries": queries,
    }
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
        handle.write("\n")
    return path



def retain_unavailable_notice(old: Any) -> Any:
    """Retain cached facts, including a possibly superseded deadline, for retry."""
    retained = copy.deepcopy(old)
    retained.refresh_status = "unavailable"
    print(f"[WARN] Saved notice {old.noticeId}: refresh unavailable; retained last known record. "
          "Status and deadline are unverified.", file=sys.stderr)
    return retained


def add_refresh_warning(text: str, html_body: str, opportunities: list[Any]) -> tuple[str, str]:
    unavailable = [o for o in opportunities if o.refresh_status == "unavailable"]
    if not unavailable:
        return text, html_body
    warning = (f"WARNING: {len(unavailable)} saved notice(s) could not be refreshed. "
               "Their cached status and deadlines are UNVERIFIED; these are review items, "
               "not confirmed open opportunities. They remain saved for daily retry.\n" +
               "\n".join(f"- {o.title} | {o.noticeId} | last known deadline: "
                          f"{o.responseDeadLine or 'not provided'}" for o in unavailable))
    panel = '<div role="alert"><pre style="white-space:pre-wrap">' + html.escape(warning) + '</pre></div>'
    # Insert inside the HTML body when available.
    import re
    result, count = re.subn(r'(<body\b[^>]*>)', lambda m: m.group(1) + panel,
                           html_body, count=1, flags=re.IGNORECASE)
    if not count:
        result = panel + html_body
    return warning + "\n\n" + text, result


STATE_NAMES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
    "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts",
    "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
    "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico",
    "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming", "PR": "Puerto Rico", "GU": "Guam",
    "VI": "Virgin Islands", "AS": "American Samoa", "MP": "Northern Mariana Islands",
}
_STATE_CODES = {name.upper(): code for code, name in STATE_NAMES.items()}


def place_of_performance(item: Dict[str, Any]) -> Dict[str, Any]:
    """Where the work happens, from SAM's structured placeOfPerformance only.

    officeAddress is the contracting office and is never used here: VA cemetery
    buys, for example, are issued from Virginia for work in every state.
    """
    raw = item.get("placeOfPerformance")
    places = [p for p in (raw if isinstance(raw, list) else [raw]) if isinstance(p, dict)]

    def field(place: Dict[str, Any], key: str) -> Tuple[str, str]:
        node = place.get(key)
        if isinstance(node, dict):
            return str(node.get("code") or "").strip(), str(node.get("name") or "").strip()
        return "", str(node or "").strip()

    states: list[str] = []
    labels: list[str] = []
    for place in places:
        code, name = field(place, "state")
        state = (code or _STATE_CODES.get(name.upper(), "") or name).upper()
        city = field(place, "city")[1]
        country_code, country_name = field(place, "country")
        foreign = (country_code or country_name).upper() not in {"", "US", "USA", "UNITED STATES"}
        if state and not foreign and state not in states:
            states.append(state)
        label = ", ".join(x for x in (city, state, (country_name or country_code) if foreign else "") if x)
        if label and label not in labels:
            labels.append(label)
    return {"pop_states": states, "pop_label": "; ".join(labels)}


def states_in_text(text: str, codes: Any) -> list[str]:
    """States named in free text. Bare codes are ignored because "VA" usually means
    Veterans Affairs; a code counts only in an address, such as "Fort Gibson, OK 74434"."""
    found = []
    for code in codes:
        name = STATE_NAMES.get(code, "")
        prefix = r"(?<!West )" if code == "VA" else ""
        if (name and re.search(prefix + r"\b" + re.escape(name) + r"\b", text or "", re.I)) or \
                re.search(r",\s*" + re.escape(code) + r"\.?\s+\d{5}\b", text or ""):
            found.append(code)
    return found


def location_label(opp: Any) -> str:
    """Place of performance for reports. An office state is always named as such."""
    if opp.pop_label:
        return opp.pop_label
    office = f" (contracting office: {opp.office_state})" if opp.office_state else ""
    return "Place of performance not stated" + office
