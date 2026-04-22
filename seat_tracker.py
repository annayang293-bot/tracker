#!/usr/bin/env python3
"""GT Scheduler open-seat tracker.

Tracks CRNs and polls GT Scheduler's seat proxy endpoint. Alerts when a section
transitions from closed/full to open seats.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

TERM_INDEX_URL = "https://gt-scheduler.github.io/crawler/index.json"
TERM_DATA_URL = "https://gt-scheduler.github.io/crawler/{term}.json"
SEAT_PROXY_URL = "https://gt-scheduler.azurewebsites.net/proxy/class_section?term={term}&crn={crn}"
WATCHLIST_FILE = "watchlist.json"


class TrackerError(Exception):
    pass


@dataclass
class Section:
    term: str
    crn: str
    subject: str
    number: str
    section: str
    title: str

    @property
    def label(self) -> str:
        chunks = [f"{self.subject} {self.number}"]
        if self.section:
            chunks.append(self.section)
        if self.title:
            chunks.append(f"- {self.title}")
        chunks.append(f"(CRN {self.crn})")
        return " ".join(chunks)


def now_iso() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def parse_term(term_text: str) -> str:
    text = term_text.strip()
    if re.fullmatch(r"\d{6}", text):
        return text

    match = re.fullmatch(r"(\d{4})\s*[-_ ]\s*(spring|summer|fall)", text, flags=re.I)
    if not match:
        raise TrackerError("Term must be like '2026 Fall' or '202608'.")

    year, season = match.group(1), match.group(2).lower()
    suffix = {"spring": "02", "summer": "05", "fall": "08"}[season]
    return f"{year}{suffix}"


def parse_course_query(course: str) -> Tuple[str, str]:
    text = course.strip().upper()
    compact = re.sub(r"\s+", "", text)
    compact_match = re.fullmatch(r"([A-Z]+)(\d+[A-Z]?)", compact)
    if compact_match:
        return compact_match.group(1), compact_match.group(2)

    spaced_match = re.fullmatch(r"([A-Z]+)\s+(\d+[A-Z]?)", text)
    if spaced_match:
        return spaced_match.group(1), spaced_match.group(2)

    raise TrackerError("Course must look like 'CS 1331' or 'CS1331'.")


def fetch_json(url: str, timeout: int = 20) -> Any:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "seat-tracker/1.0",
            "Accept": "application/json, text/plain, */*",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise TrackerError(f"HTTP {exc.code} for {url}") from exc
    except urllib.error.URLError as exc:
        raise TrackerError(f"Network error for {url}: {exc.reason}") from exc

    try:
        return json.loads(payload)
    except json.JSONDecodeError as exc:
        raise TrackerError(f"Invalid JSON from {url}") from exc


def normalize_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def first_nonempty(d: Dict[str, Any], keys: Iterable[str]) -> str:
    for key in keys:
        val = normalize_text(d.get(key))
        if val:
            return val
    return ""


def walk_sections(node: Any, context: Dict[str, str], term: str, out: List[Section]) -> None:
    if isinstance(node, dict):
        next_context = dict(context)

        subject = first_nonempty(node, ["subject", "subj", "subjectCode", "course_subject"])
        number = first_nonempty(
            node,
            [
                "courseNumber",
                "course_number",
                "courseNum",
                "course_num",
                "number",
                "catalogNumber",
                "catalog_number",
            ],
        )
        title = first_nonempty(node, ["courseTitle", "course_title", "title", "name"])

        if subject:
            next_context["subject"] = subject.upper()
        if number:
            next_context["number"] = number.upper()
        if title:
            next_context["title"] = title

        crn = first_nonempty(node, ["crn", "CRN"])
        if crn:
            section = first_nonempty(node, ["section", "sectionCode", "section_code", "seq"])
            section_item = Section(
                term=term,
                crn=crn,
                subject=next_context.get("subject", ""),
                number=next_context.get("number", ""),
                section=section,
                title=next_context.get("title", ""),
            )
            out.append(section_item)

        for value in node.values():
            walk_sections(value, next_context, term, out)
        return

    if isinstance(node, list):
        for item in node:
            walk_sections(item, context, term, out)


def dedupe_sections(sections: List[Section]) -> List[Section]:
    seen = set()
    deduped: List[Section] = []
    for sec in sections:
        key = (sec.term, sec.crn)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(sec)
    return deduped


def fetch_sections_for_term(term: str) -> List[Section]:
    data = fetch_json(TERM_DATA_URL.format(term=urllib.parse.quote(term)))
    sections: List[Section] = []
    walk_sections(data, context={}, term=term, out=sections)
    return dedupe_sections(sections)


def load_watchlist(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        return {"items": []}

    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)

    if not isinstance(data, dict) or "items" not in data or not isinstance(data["items"], list):
        raise TrackerError(f"Invalid watchlist file: {path}")
    return data


def save_watchlist(path: str, data: Dict[str, Any]) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def ensure_terms_available(term: str) -> None:
    index = fetch_json(TERM_INDEX_URL)
    terms = index.get("terms") if isinstance(index, dict) else None
    if not isinstance(terms, list):
        return
    if term not in [str(t) for t in terms]:
        print(
            f"Warning: term {term} not listed in crawler index. Continuing anyway.",
            file=sys.stderr,
        )


def find_matching_sections(term: str, course_query: str) -> List[Section]:
    subject, number = parse_course_query(course_query)
    all_sections = fetch_sections_for_term(term)

    matches: List[Section] = []
    for sec in all_sections:
        if sec.subject.upper() == subject and sec.number.upper() == number:
            matches.append(sec)

    return matches


def extract_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        value = value.strip()
        if re.fullmatch(r"-?\d+", value):
            return int(value)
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
            if key in payload and isinstance(payload[key], str):
                return payload[key]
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


def determine_open_state(payload: Any) -> Tuple[Optional[bool], Optional[int], str]:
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

    status_text = find_status_text(payload)
    open_flag = None

    explicit_open = find_first_numeric_by_keys(payload, ("open", "isOpen", "is_open"))
    if explicit_open is not None:
        open_flag = explicit_open > 0

    if remaining is not None:
        open_flag = remaining > 0

    if open_flag is None and status_text:
        text = status_text.lower()
        if "full" in text or "closed" in text:
            open_flag = False
        elif "open" in text:
            open_flag = True

    return open_flag, remaining, status_text


def fetch_seat_state(term: str, crn: str) -> Tuple[Optional[bool], Optional[int], str]:
    url = SEAT_PROXY_URL.format(term=urllib.parse.quote(term), crn=urllib.parse.quote(crn))
    payload = fetch_json(url)
    return determine_open_state(payload)


def notify(title: str, message: str) -> None:
    print(f"[{now_iso()}] {title}: {message}")

    if sys.platform == "darwin":
        script = f'display notification "{message.replace("\"", "'")}" with title "{title.replace("\"", "'")}"'
        try:
            subprocess.run(["osascript", "-e", script], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass


def cmd_add(args: argparse.Namespace) -> int:
    term = parse_term(args.term)
    ensure_terms_available(term)

    watchlist = load_watchlist(args.file)
    existing_keys = {(str(item.get("term")), str(item.get("crn"))) for item in watchlist["items"]}

    new_items = []

    if args.crn:
        crn = str(args.crn)
        key = (term, crn)
        if key in existing_keys:
            print(f"Already tracking CRN {crn} for term {term}.")
            return 0

        label = args.label or f"CRN {crn}"
        new_items.append(
            {
                "term": term,
                "crn": crn,
                "label": label,
                "last_open": None,
                "last_remaining": None,
                "added_at": now_iso(),
            }
        )
    else:
        matches = find_matching_sections(term, args.course)
        if not matches:
            print(f"No sections found for {args.course} in term {term}.")
            return 1

        for sec in matches:
            key = (sec.term, sec.crn)
            if key in existing_keys:
                continue
            new_items.append(
                {
                    "term": sec.term,
                    "crn": sec.crn,
                    "label": sec.label,
                    "last_open": None,
                    "last_remaining": None,
                    "added_at": now_iso(),
                }
            )

    if not new_items:
        print("No new items added.")
        return 0

    watchlist["items"].extend(new_items)
    save_watchlist(args.file, watchlist)

    print(f"Added {len(new_items)} item(s) to {args.file}:")
    for item in new_items:
        print(f"- {item['label']} [term={item['term']} crn={item['crn']}]")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    watchlist = load_watchlist(args.file)
    items = watchlist.get("items", [])
    if not items:
        print("Watchlist is empty.")
        return 0

    print(f"Tracking {len(items)} section(s):")
    for item in items:
        last_open = item.get("last_open")
        if last_open is True:
            state = "open"
        elif last_open is False:
            state = "closed/full"
        else:
            state = "unknown"
        print(
            f"- {item.get('label', 'Unnamed')} [term={item.get('term')} crn={item.get('crn')}] last={state}"
        )
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    watchlist = load_watchlist(args.file)
    old_len = len(watchlist.get("items", []))

    target = str(args.crn)
    term = parse_term(args.term) if args.term else None

    kept = []
    removed = []
    for item in watchlist.get("items", []):
        item_crn = str(item.get("crn"))
        item_term = str(item.get("term"))
        if item_crn == target and (term is None or item_term == term):
            removed.append(item)
            continue
        kept.append(item)

    watchlist["items"] = kept
    save_watchlist(args.file, watchlist)

    if not removed:
        print("No matching watch item found.")
        return 1

    print(f"Removed {len(removed)} item(s).")
    print(f"Watchlist size: {old_len} -> {len(kept)}")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    watchlist = load_watchlist(args.file)
    items = watchlist.get("items", [])
    if not items:
        print("Watchlist is empty.")
        return 0

    failures = 0
    changed = False

    for item in items:
        term = str(item.get("term"))
        crn = str(item.get("crn"))
        label = item.get("label") or f"CRN {crn}"
        prev_open = item.get("last_open")

        try:
            is_open, remaining, status_text = fetch_seat_state(term, crn)
        except TrackerError as exc:
            failures += 1
            print(f"- {label}: error: {exc}")
            continue

        state_desc = "unknown"
        if is_open is True:
            state_desc = "open"
        elif is_open is False:
            state_desc = "closed/full"

        extra = []
        if remaining is not None:
            extra.append(f"remaining={remaining}")
        if status_text:
            extra.append(f"status='{status_text}'")
        suffix = f" ({', '.join(extra)})" if extra else ""
        print(f"- {label}: {state_desc}{suffix}")

        item["last_checked_at"] = now_iso()
        item["last_open"] = is_open
        item["last_remaining"] = remaining

        if prev_open is False and is_open is True:
            changed = True
            notify("Seat Open", label)

    save_watchlist(args.file, watchlist)

    if failures:
        print(f"Completed with {failures} fetch error(s).")
        return 1

    if changed:
        print("Detected at least one newly open section.")
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    stop = False

    def handle_sigint(_sig: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, handle_sigint)
    signal.signal(signal.SIGTERM, handle_sigint)

    print(f"Watching {args.file} every {args.interval}s. Press Ctrl+C to stop.")

    while not stop:
        rc = cmd_check(args)
        if args.once:
            return rc
        if stop:
            break
        time.sleep(args.interval)

    print("Stopped.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Track GT class seat openings via GT Scheduler data.")
    parser.add_argument("--file", default=WATCHLIST_FILE, help="Watchlist JSON file (default: watchlist.json)")

    sub = parser.add_subparsers(dest="command", required=True)

    add = sub.add_parser("add", help="Add a class or CRN to watchlist")
    add.add_argument("--term", default="2026 Fall", help="Term like '2026 Fall' or '202608'")
    add_group = add.add_mutually_exclusive_group(required=True)
    add_group.add_argument("--course", help="Course like 'CS 1331' (adds all matching sections)")
    add_group.add_argument("--crn", help="Exact CRN")
    add.add_argument("--label", help="Custom label (for --crn)")
    add.set_defaults(func=cmd_add)

    ls = sub.add_parser("list", help="List watched sections")
    ls.set_defaults(func=cmd_list)

    rm = sub.add_parser("remove", help="Remove a watched section by CRN")
    rm.add_argument("--crn", required=True)
    rm.add_argument("--term", help="Optional term filter")
    rm.set_defaults(func=cmd_remove)

    check = sub.add_parser("check", help="Poll all watched sections once")
    check.set_defaults(func=cmd_check)

    watch = sub.add_parser("watch", help="Continuously poll watched sections")
    watch.add_argument("--interval", type=int, default=120, help="Polling interval in seconds")
    watch.add_argument("--once", action="store_true", help="Run one poll and exit")
    watch.set_defaults(func=cmd_watch)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    try:
        return int(args.func(args))
    except TrackerError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Interrupted.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
