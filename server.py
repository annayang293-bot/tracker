#!/usr/bin/env python3
"""Local server for GT Seat Tracker UI.

Serves static UI files and lightweight API routes used by the frontend:
- /api/terms
- /api/oscar-sections?term=202608&subject=CS&number=1331
- /api/seat?term=202608&crn=12345
"""

from __future__ import annotations

import html
import http.cookiejar
import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8000"))

TERM_INDEX_URL = "https://gt-scheduler.github.io/crawler/index.json"
SEAT_PROXY_URL = "https://gt-scheduler.azurewebsites.net/proxy/class_section?term={term}&crn={crn}"
OSCAR_LIST_URL = "https://oscar.gatech.edu/bprod/bwckctlg.p_disp_listcrse?crse_in={crse}&schd_in=%25&subj_in={subj}&term_in={term}"
OSCAR_DETAIL_URL = "https://oscar.gatech.edu/bprod/bwckschd.p_disp_detail_sched?term_in={term}&crn_in={crn}"
BANNER_BASE_URL = "https://registration.banner.gatech.edu/StudentRegistrationSsb/ssb"


class ApiError(Exception):
    def __init__(self, message: str, status: int = HTTPStatus.BAD_REQUEST):
        super().__init__(message)
        self.status = status


def fetch_text(url: str, timeout: int = 25) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "gt-seat-tracker-ui/1.0",
            "Accept": "application/json,text/html,text/plain,*/*",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise ApiError(f"HTTP {exc.code} for {url}", HTTPStatus.BAD_GATEWAY) from exc
    except urllib.error.URLError as exc:
        raise ApiError(f"Network error for {url}: {exc.reason}", HTTPStatus.BAD_GATEWAY) from exc


def fetch_json(url: str) -> Any:
    payload = fetch_text(url)
    try:
        return json.loads(payload)
    except json.JSONDecodeError as exc:
        raise ApiError(f"Invalid JSON from {url}", HTTPStatus.BAD_GATEWAY) from exc


def banner_prepare_session(term: str) -> urllib.request.OpenerDirector:
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    url = f"{BANNER_BASE_URL}/term/search?mode=search"
    body = urllib.parse.urlencode(
        {
            "term": term,
            "studyPath": "",
            "studyPathText": "",
            "startDatepicker": "",
            "endDatepicker": "",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "User-Agent": "gt-seat-tracker-ui/1.0",
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        },
        method="POST",
    )
    try:
        with opener.open(req, timeout=25):
            pass
    except urllib.error.HTTPError as exc:
        raise ApiError(f"Banner term session failed (HTTP {exc.code}).", HTTPStatus.BAD_GATEWAY) from exc
    except urllib.error.URLError as exc:
        raise ApiError(f"Banner network error: {exc.reason}", HTTPStatus.BAD_GATEWAY) from exc
    return opener


def banner_search_results(
    opener: urllib.request.OpenerDirector,
    term: str,
    subject: str = "",
    number: str = "",
    crn: str = "",
) -> List[Dict[str, Any]]:
    params = {
        "txt_term": term,
        "startDatepicker": "",
        "endDatepicker": "",
        "pageOffset": "0",
        "pageMaxSize": "500",
        "sortColumn": "subjectDescription",
        "sortDirection": "asc",
    }
    if subject:
        params["txt_subject"] = subject
    if number:
        params["txt_courseNumber"] = number
    if crn:
        params["txt_courseReferenceNumber"] = crn
        params["txt_crn"] = crn

    url = f"{BANNER_BASE_URL}/searchResults/searchResults?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "gt-seat-tracker-ui/1.0",
            "Accept": "application/json, text/plain, */*",
        },
    )
    try:
        with opener.open(req, timeout=25) as resp:
            payload = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise ApiError(f"Banner search failed (HTTP {exc.code}).", HTTPStatus.BAD_GATEWAY) from exc
    except urllib.error.URLError as exc:
        raise ApiError(f"Banner network error: {exc.reason}", HTTPStatus.BAD_GATEWAY) from exc

    try:
        data = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise ApiError("Banner search returned non-JSON.", HTTPStatus.BAD_GATEWAY) from exc

    if isinstance(data, dict):
        rows = data.get("data")
        if isinstance(rows, list):
            return [r for r in rows if isinstance(r, dict)]
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    return []


def banner_instructor_name(row: Dict[str, Any]) -> str:
    # Banner payload shape varies; try common instructor fields first.
    direct_keys = ("facultyMemberName", "instructor", "instructorName", "primaryInstructorName")
    for key in direct_keys:
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()

    # Often nested in faculty/meeting arrays.
    nested_arrays = ("faculty", "facultyMembers", "meetingsFaculty", "meetings")
    for array_key in nested_arrays:
        value = row.get(array_key)
        if not isinstance(value, list):
            continue
        names: List[str] = []
        for item in value:
            if not isinstance(item, dict):
                continue
            for key in ("displayName", "name", "facultyName", "instructorName"):
                cand = item.get(key)
                if isinstance(cand, str) and cand.strip():
                    names.append(cand.strip())
                    break
        if names:
            deduped: List[str] = []
            seen = set()
            for n in names:
                if n in seen:
                    continue
                seen.add(n)
                deduped.append(n)
            return ", ".join(deduped)
    return ""


def banner_row_to_section(term: str, row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    crn = str(row.get("courseReferenceNumber", "")).strip()
    subject = str(row.get("subject", "")).strip().upper()
    number = str(row.get("courseNumber", "")).strip().upper()
    if not re.fullmatch(r"\d{5}", crn):
        return None
    if not subject or not number:
        return None
    section = str(row.get("sequenceNumber", "")).strip().upper()
    title = str(row.get("courseTitle", "")).strip()
    instructor = banner_instructor_name(row)
    return {
        "term": term,
        "crn": crn,
        "subject": subject,
        "number": number,
        "section": section,
        "title": title,
        "instructor": instructor,
        "label": f"{subject} {number} {section} - {title} (CRN {crn})".strip(),
    }


def banner_row_to_seat_state(row: Dict[str, Any]) -> Dict[str, Any]:
    remaining = extract_int(row.get("seatsAvailable"))
    capacity = extract_int(row.get("maximumEnrollment"))
    actual = extract_int(row.get("enrollment"))
    if remaining is None and capacity is not None and actual is not None:
        remaining = capacity - actual

    is_open = None if remaining is None else remaining > 0
    status_text = ""
    for key in ("enrollmentStatus", "statusDescription", "instructionalMethodDescription"):
        if isinstance(row.get(key), str) and row.get(key).strip():
            status_text = row.get(key).strip()
            break
    if not status_text:
        status_text = "Open" if is_open else "Closed/Full" if is_open is False else "Unknown"
    instructor = banner_instructor_name(row)

    wait_capacity = extract_int(row.get("waitCapacity"))
    wait_actual = extract_int(row.get("waitCount"))
    wait_available = extract_int(row.get("waitAvailable"))

    # Fallback key names seen in some Banner payload variants.
    if wait_capacity is None:
        wait_capacity = extract_int(row.get("waitlistCapacity"))
    if wait_actual is None:
        wait_actual = extract_int(row.get("waitlistCount"))
    if wait_available is None:
        wait_available = extract_int(row.get("waitlistAvailable"))

    if wait_available is None and wait_capacity is not None and wait_actual is not None:
        wait_available = wait_capacity - wait_actual

    return {
        "isOpen": is_open,
        "remaining": remaining,
        "statusText": status_text,
        "instructor": instructor,
        "waitCapacity": wait_capacity,
        "waitActual": wait_actual,
        "waitAvailable": wait_available,
        "source": "banner",
    }


def extract_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        return int(value.strip())
    return None


def find_first_numeric_by_keys(payload: Any, keys: Tuple[str, ...]) -> Optional[int]:
    if isinstance(payload, dict):
        for key in keys:
            if key in payload:
                val = extract_int(payload[key])
                if val is not None:
                    return val
        for value in payload.values():
            found = find_first_numeric_by_keys(value, keys)
            if found is not None:
                return found
    elif isinstance(payload, list):
        for item in payload:
            found = find_first_numeric_by_keys(item, keys)
            if found is not None:
                return found
    return None


def find_status_text(payload: Any) -> str:
    if isinstance(payload, dict):
        for key in ("status", "enrollmentStatus", "enrollment_status", "message"):
            if key in payload and isinstance(payload[key], str) and payload[key].strip():
                return payload[key].strip()
        for value in payload.values():
            text = find_status_text(value)
            if text:
                return text
    elif isinstance(payload, list):
        for item in payload:
            text = find_status_text(item)
            if text:
                return text
    return ""


def derive_seat_state(payload: Any) -> Dict[str, Any]:
    remaining = find_first_numeric_by_keys(
        payload,
        (
            "remaining",
            "remainingSeats",
            "seatsRemaining",
            "seats_remaining",
            "available",
            "openSeats",
            "open_seats",
            "seatsAvailable",
        ),
    )

    if remaining is None:
        capacity = find_first_numeric_by_keys(
            payload,
            ("capacity", "maximumEnrollment", "max_enrollment", "seats", "maxSeats"),
        )
        actual = find_first_numeric_by_keys(
            payload,
            ("actual", "actualEnrollment", "actual_enrollment", "enrolled"),
        )
        if capacity is not None and actual is not None:
            remaining = capacity - actual

    is_open = None
    explicit_open = find_first_numeric_by_keys(payload, ("open", "isOpen", "is_open"))
    if explicit_open is not None:
        is_open = explicit_open > 0
    if remaining is not None:
        is_open = remaining > 0

    status_text = find_status_text(payload)
    if is_open is None and status_text:
        lowered = status_text.lower()
        if "full" in lowered or "closed" in lowered:
            is_open = False
        elif "open" in lowered:
            is_open = True

    return {
        "isOpen": is_open,
        "remaining": remaining,
        "statusText": status_text,
    }


def parse_oscar_detail_seat_state(term: str, crn: str) -> Dict[str, Any]:
    url = OSCAR_DETAIL_URL.format(term=urllib.parse.quote(term), crn=urllib.parse.quote(crn))
    body = fetch_text(url)

    # OSCAR detail pages include an enrollment table row under headers:
    # Capacity / Actual / Remaining
    row_match = re.search(
        r"Capacity</th>\s*<th[^>]*>\s*Actual</th>\s*<th[^>]*>\s*Remaining</th>"
        r".*?<tr>\s*<td[^>]*>\s*(\d+)\s*</td>\s*<td[^>]*>\s*(\d+)\s*</td>\s*<td[^>]*>\s*(\d+)\s*</td>",
        body,
        re.IGNORECASE | re.DOTALL,
    )
    if not row_match:
        # Fallback for variant OSCAR markup: strip tags then read first numeric triple
        # after the "Capacity Actual Remaining" header sequence.
        text = re.sub(r"<[^>]+>", " ", body)
        text = html.unescape(text)
        text = re.sub(r"\s+", " ", text).strip()
        text_match = re.search(
            r"Capacity\s+Actual\s+Remaining\s+(\d+)\s+(\d+)\s+(\d+)",
            text,
            re.IGNORECASE,
        )
        if text_match:
            capacity = int(text_match.group(1))
            actual = int(text_match.group(2))
            remaining = int(text_match.group(3))
            is_open = remaining > 0
            status = "Open" if is_open else "Closed/Full"
            return {
                "isOpen": is_open,
                "remaining": remaining,
                "statusText": f"{status} (capacity={capacity}, actual={actual})",
            }

    if not row_match:
        raise ApiError("OSCAR detail page did not contain enrollment counts.", HTTPStatus.BAD_GATEWAY)

    capacity = int(row_match.group(1))
    actual = int(row_match.group(2))
    remaining = int(row_match.group(3))
    is_open = remaining > 0
    status = "Open" if is_open else "Closed/Full"
    return {
        "isOpen": is_open,
        "remaining": remaining,
        "statusText": f"{status} (capacity={capacity}, actual={actual})",
    }


def oscar_sections(term: str, subject: str, number: str) -> List[Dict[str, str]]:
    url = OSCAR_LIST_URL.format(
        term=urllib.parse.quote(term),
        subj=urllib.parse.quote(subject.upper()),
        crse=urllib.parse.quote(number.upper()),
    )
    body = fetch_text(url)

    # Pattern like: Intro-Object Orient Prog - 84661 - CS 1331 - A
    pattern = re.compile(
        r">\s*([^<\n]+?)\s*-\s*(\d{5})\s*-\s*([A-Z]{1,10})\s+(\d+[A-Z]?)\s*-\s*([A-Z0-9]{1,6})\s*<",
        re.IGNORECASE,
    )

    rows: List[Dict[str, str]] = []
    seen = set()

    for match in pattern.finditer(body):
        title, crn, subj, num, sec = match.groups()
        subj_u = subj.upper()
        num_u = num.upper()
        if subj_u != subject.upper() or num_u != number.upper():
            continue
        key = (term, crn)
        if key in seen:
            continue
        seen.add(key)
        clean_title = html.unescape(title.strip())
        rows.append(
            {
                "term": term,
                "crn": crn,
                "subject": subj_u,
                "number": num_u,
                "section": sec,
                "title": clean_title,
                "instructor": "",
                "label": f"{subj_u} {num_u} {sec} - {clean_title} (CRN {crn})",
            }
        )

    return rows


class Handler(SimpleHTTPRequestHandler):
    def _send_json(self, obj: Any, status: int = HTTPStatus.OK) -> None:
        payload = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _handle_api(self) -> bool:
        parsed = urllib.parse.urlparse(self.path)
        if not parsed.path.startswith("/api/"):
            return False

        params = urllib.parse.parse_qs(parsed.query)

        try:
            if parsed.path == "/api/terms":
                data = fetch_json(TERM_INDEX_URL)
                terms = data.get("terms") if isinstance(data, dict) else []
                if not isinstance(terms, list):
                    terms = []
                self._send_json({"terms": [str(t) for t in terms]})
                return True

            if parsed.path == "/api/seat":
                term = (params.get("term") or [""])[0].strip()
                crn = (params.get("crn") or [""])[0].strip()
                subject = (params.get("subject") or [""])[0].strip().upper()
                number = (params.get("number") or [""])[0].strip().upper()
                if not re.fullmatch(r"\d{6}", term):
                    raise ApiError("Invalid term; expected 6 digits.")
                if not re.fullmatch(r"\d{5}", crn):
                    raise ApiError("Invalid CRN; expected 5 digits.")
                if subject and not re.fullmatch(r"[A-Z]{1,10}", subject):
                    raise ApiError("Invalid subject.")
                if number and not re.fullmatch(r"\d+[A-Z]?", number):
                    raise ApiError("Invalid course number.")

                result: Optional[Dict[str, Any]] = None
                banner_error = None
                proxy_error = None
                oscar_error = None

                try:
                    opener = banner_prepare_session(term)
                    rows: List[Dict[str, Any]] = []
                    if subject and number:
                        rows = banner_search_results(opener, term, subject=subject, number=number)
                    if not rows:
                        rows = banner_search_results(opener, term, crn=crn)
                    for row in rows:
                        row_crn = str(row.get("courseReferenceNumber", "")).strip()
                        if row_crn == crn:
                            result = banner_row_to_seat_state(row)
                            break
                    if result is None and rows:
                        # If results came back but not exact CRN, keep a signal for debug.
                        banner_error = "Banner results did not include this CRN."
                except ApiError as exc:
                    banner_error = str(exc)

                if result is None or (result.get("isOpen") is None and result.get("remaining") is None):
                    try:
                        url = SEAT_PROXY_URL.format(term=urllib.parse.quote(term), crn=urllib.parse.quote(crn))
                        payload = fetch_json(url)
                        result = derive_seat_state(payload)
                        result["source"] = "gt-scheduler"
                    except ApiError as exc:
                        proxy_error = str(exc)

                if result is None or (result.get("isOpen") is None and result.get("remaining") is None):
                    try:
                        result = parse_oscar_detail_seat_state(term, crn)
                        result["source"] = "oscar"
                    except ApiError as exc:
                        oscar_error = str(exc)

                if result is None:
                    parts = []
                    if banner_error:
                        parts.append(f"Banner: {banner_error}")
                    if proxy_error:
                        parts.append(f"GT Scheduler: {proxy_error}")
                    if oscar_error:
                        parts.append(f"OSCAR: {oscar_error}")
                    detail = "; ".join(parts) if parts else "No source returned data."
                    raise ApiError(f"Seat lookup failed. {detail}", HTTPStatus.BAD_GATEWAY)

                self._send_json(result)
                return True

            if parsed.path == "/api/oscar-sections":
                term = (params.get("term") or [""])[0].strip()
                subject = (params.get("subject") or [""])[0].strip().upper()
                number = (params.get("number") or [""])[0].strip().upper()

                if not re.fullmatch(r"\d{6}", term):
                    raise ApiError("Invalid term; expected 6 digits.")
                if not re.fullmatch(r"[A-Z]{1,10}", subject):
                    raise ApiError("Invalid subject.")
                if not re.fullmatch(r"\d+[A-Z]?", number):
                    raise ApiError("Invalid course number.")

                rows: List[Dict[str, Any]] = []
                source = "oscar"
                try:
                    opener = banner_prepare_session(term)
                    banner_rows = banner_search_results(opener, term, subject=subject, number=number)
                    for row in banner_rows:
                        sec = banner_row_to_section(term, row)
                        if sec and sec["subject"] == subject and sec["number"] == number:
                            rows.append(sec)
                    if rows:
                        source = "banner"
                except ApiError:
                    rows = []

                if not rows:
                    rows = oscar_sections(term, subject, number)
                    source = "oscar"

                self._send_json({"sections": rows, "source": source})
                return True

            if parsed.path == "/api/notify":
                title = (params.get("title") or ["GT Seat Tracker"])[0].strip() or "GT Seat Tracker"
                body = (params.get("body") or ["Notification"])[0].strip() or "Notification"
                if len(title) > 120:
                    title = title[:120]
                if len(body) > 300:
                    body = body[:300]

                delivered = False
                error_text = ""
                if os.name == "posix" and os.uname().sysname == "Darwin":
                    safe_title = title.replace('"', "'")
                    safe_body = body.replace('"', "'")
                    script = f'display notification "{safe_body}" with title "{safe_title}"'
                    try:
                        subprocess.run(
                            ["osascript", "-e", script],
                            check=True,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                        delivered = True
                    except Exception as exc:
                        error_text = str(exc)
                else:
                    error_text = "Native notify endpoint currently supports macOS only."

                self._send_json({"ok": delivered, "error": error_text})
                return True

            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            return True
        except ApiError as exc:
            self._send_json({"error": str(exc)}, exc.status)
            return True

    def do_GET(self) -> None:
        if self._handle_api():
            return
        super().do_GET()


def main() -> None:
    # Always serve static files from the directory containing this script.
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    with ThreadingHTTPServer((HOST, PORT), Handler) as httpd:
        print(f"Serving GT Seat Tracker on http://{HOST}:{PORT}")
        print("Press Ctrl+C to stop.")
        httpd.serve_forever()


if __name__ == "__main__":
    main()
