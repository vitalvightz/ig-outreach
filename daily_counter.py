"""Incremental Notion reconciliation with transactional, durable checkpoints."""
from __future__ import annotations

import copy
from contextlib import closing
import json
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

import requests

from core import _notion_headers, candidate_from_page
from qualification import (QUALIFIED_AT, RECEIPT, count_today,
                           profile, receipt, reconcile, stage, today_bounds, utc_time)


import importlib.util
import sys
from urllib.parse import urlsplit


_SHARED_LIMITER = None
_SHARED_LIMITER_CHECKED = False


def _load_shared_limiter():
    """Reuse Jugging's tools/sync_notion_followups.py rate limiter without duplicating it.

    Fails loudly (no silent fallback) when NOTION_RATE_LIMITER_PATH or
    NOTION_RATE_LIMIT_STATE is explicitly configured.
    """
    global _SHARED_LIMITER, _SHARED_LIMITER_CHECKED
    if _SHARED_LIMITER_CHECKED:
        return _SHARED_LIMITER

    require_shared = bool(
        os.getenv("NOTION_RATE_LIMITER_PATH", "").strip()
        or os.getenv("NOTION_RATE_LIMIT_STATE", "").strip()
    )

    if "sync_notion_followups" in sys.modules:
        _SHARED_LIMITER = sys.modules["sync_notion_followups"]
        _SHARED_LIMITER_CHECKED = True
        return _SHARED_LIMITER

    here = Path(__file__).resolve()
    env_path = os.getenv("NOTION_RATE_LIMITER_PATH", "").strip()
    candidates = [Path(env_path)] if env_path else [
        Path("/opt/unlxck/tools/sync_notion_followups.py"),
        here.parents[2] / "tools" / "sync_notion_followups.py",
        here.parent.parent / "Jugging" / "tools" / "sync_notion_followups.py",
    ]
    for candidate in candidates:
        if candidate.is_file():
            spec = importlib.util.spec_from_file_location("sync_notion_followups", candidate)
            if spec and spec.loader:
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                sys.modules["sync_notion_followups"] = module
                _SHARED_LIMITER = module
                _SHARED_LIMITER_CHECKED = True
                return _SHARED_LIMITER

    if require_shared:
        checked = ", ".join(str(c) for c in candidates)
        raise RuntimeError(
            f"Shared Notion rate limiter not found (checked: {checked}). "
            "Set NOTION_RATE_LIMITER_PATH to /opt/unlxck/tools/sync_notion_followups.py."
        )
    _SHARED_LIMITER_CHECKED = True
    return None


class NotionSession(requests.Session):
    """Pace Notion requests via the shared rate limiter and retry transient failures."""
    def __init__(self, limiter=None):
        super().__init__()
        self._limiter = limiter if limiter is not None else _load_shared_limiter()
        self._last_request = 0.0

    def _reserve_slot(self):
        if self._limiter is not None:
            self._limiter._reserve_request_slot()
        else:
            time.sleep(max(0, 0.45 - (time.monotonic() - self._last_request)))
            self._last_request = time.monotonic()

    def _parse_retry_after(self, value, default):
        if self._limiter is not None:
            return self._limiter.parse_retry_after(value, default)
        try:
            return max(0.0, float(value)) if value is not None else default
        except (TypeError, ValueError):
            return default

    def _record_cooldown(self, delay):
        if self._limiter is not None:
            self._limiter._record_cooldown(delay)

    def _log_metric(self, method, url, status, retry_after=None):
        if self._limiter is not None:
            path = urlsplit(str(url)).path.removeprefix("/v1")
            self._limiter._log_notion_metric(method.upper(), path, status, retry_after=retry_after)

    def request(self, method, url, **kwargs):
        for attempt in range(5):
            self._reserve_slot()  # Every attempt (including retries) checks shared cooldown & pacing.
            try:
                response = super().request(method, url, **kwargs)
            except (requests.Timeout, requests.ConnectionError):
                if attempt == 4:
                    raise
                self._record_cooldown(2 ** attempt)
                continue

            status = response.status_code
            delay = None
            if status in {429, 529}:
                delay = self._parse_retry_after(response.headers.get("Retry-After"), 2 ** attempt)
                self._record_cooldown(delay)
            self._log_metric(method, url, status, retry_after=delay)

            if status not in {429, 500, 502, 503, 504, 529} or attempt == 4:
                return response
            if delay is None:
                delay = self._parse_retry_after(response.headers.get("Retry-After"), 2 ** attempt)
            if delay > 60:
                response.raise_for_status()  # Cooldown already persisted; defer to next scheduler pass.
            if self._limiter is None:
                time.sleep(max(0, delay))
            else:
                self._record_cooldown(delay)
        raise RuntimeError("Notion retry budget exhausted")


def api(session, settings, method, path, **kwargs):
    response = getattr(session, method)(f"https://api.notion.com/v1/{path}",
                                       headers=_notion_headers(settings.notion_api_key),
                                       timeout=30, **kwargs)
    response.raise_for_status()
    return response.json()


def query_all(session, settings, filter_=None):
    pages, cursor, seen = [], None, set()
    while True:
        payload = {"page_size": 100, "sorts": [{"timestamp": "created_time", "direction": "ascending"}]}
        if filter_:
            payload["filter"] = filter_
        if cursor:
            payload["start_cursor"] = cursor
        body = api(session, settings, "post", f"data_sources/{settings.notion_data_source_id}/query", json=payload)
        if not isinstance(body.get("results"), list) or type(body.get("has_more")) is not bool:
            raise RuntimeError("Incomplete Notion query response; counter left unchanged")
        pages.extend(body["results"])
        if not body["has_more"]:
            return pages
        cursor = body.get("next_cursor")
        if not cursor or cursor in seen:
            raise RuntimeError("Invalid Notion pagination; counter left unchanged")
        seen.add(cursor)


def apply_properties(page, properties):
    """Build the same parsed shape as a Notion response, for committed metadata."""
    page = copy.deepcopy(page)
    for name, value in properties.items():
        prop = copy.deepcopy(value)
        prop["type"] = next(iter(value))
        if "rich_text" in prop:
            for item in prop["rich_text"]:
                item["plain_text"] = item["text"]["content"]
        key = next((key for key, old in page["properties"].items()
                    if key == name or old.get("id") == name), name)
        if "id" in page["properties"].get(key, {}):
            prop["id"] = page["properties"][key]["id"]
        page["properties"][key] = prop
    return page


def ensure_schema(session, settings, *, apply=False):
    """Add only our two metadata fields; never touch formulas or views."""
    path = f"data_sources/{settings.notion_data_source_id}"
    schema = api(session, settings, "get", path)["properties"]
    additions = {}
    for name, kind in ((QUALIFIED_AT, "date"), (RECEIPT, "rich_text")):
        if name in schema:
            if schema[name].get("type") != kind:
                raise RuntimeError(f"{name} exists with the wrong type; refusing to replace it")
        else:
            additions[name] = {kind: {}}
    if additions and apply and not settings.dry_run:
        api(session, settings, "patch", path, json={"properties": additions})
    return additions


def sync_counter(session, settings, stage_id, counter_id, *, now=None, state_path=None, contacted_counter_id=None):
    now = now or datetime.now(timezone.utc)
    state_path = state_path or os.getenv("OUTREACH_COUNTER_STATE", "var/daily-counter.sqlite3")
    path = Path(state_path)
    counter_ids = {counter_id.replace("-", "")}
    if contacted_counter_id:
        counter_ids.add(contacted_counter_id.replace("-", ""))
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        path.chmod(0o600)
        db.execute("CREATE TABLE IF NOT EXISTS pages (id TEXT PRIMARY KEY, body TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.commit()
        db.execute("BEGIN IMMEDIATE")  # Another local pass must not publish an older snapshot.
        source = db.execute("SELECT value FROM metadata WHERE key='source'").fetchone()
        if source and source[0] != settings.notion_data_source_id:
            raise RuntimeError("Counter state belongs to a different Notion data source")
        if ensure_schema(session, settings):
            raise RuntimeError("Run migrate_counter.py --apply-schema before enabling the counter")
        checkpoint = db.execute("SELECT value FROM metadata WHERE key='checkpoint'").fetchone()
        cached = {id_: json.loads(body) for id_, body in db.execute("SELECT id, body FROM pages")}
        filter_ = None
        if checkpoint:
            since = utc_time(checkpoint[0]) - timedelta(minutes=5)
            filter_ = {"timestamp": "last_edited_time", "last_edited_time": {"on_or_after": since.isoformat()}}
        # All pages must be fetched successfully before any metadata or UI writes.
        changed_ids = set()
        contact_transitions = set()
        for page in query_all(session, settings, filter_):
            if page["id"].replace("-", "") not in counter_ids:
                previous = cached.get(page["id"])
                # Only stamp observed future transitions; never invent old contact dates
                # when the checkpoint is absent or a legacy row is first discovered.
                if (previous is not None and stage(previous, stage_id) != "Contacted"
                        and stage(page, stage_id) == "Contacted"):
                    contact_transitions.add(page["id"])
                cached[page["id"]] = page
                changed_ids.add(page["id"])

        start, end = today_bounds(now)
        # A complete date query is authoritative membership, including archive/delete
        # removal. Refreshing up to 50 contributors takes one paginated query rather
        # than 50 page retrievals. Any failed/incomplete query aborts publication.
        live_today = query_all(session, settings, {"and": [
            {"property": QUALIFIED_AT, "date": {"on_or_after": start.isoformat()}},
            {"property": QUALIFIED_AT, "date": {"before": end.isoformat()}},
        ]})
        live_ids = {p["id"] for p in live_today}
        todays_handles = set()
        for id_, page in list(cached.items()):
            proof = receipt(page)
            if proof and proof.get("at") and start <= utc_time(proof["at"]) < end:
                todays_handles.add(profile(page))
                if id_ not in live_ids and id_ not in changed_ids:
                    cached[id_] = dict(page, archived=True)
        for page in live_today:
            cached[page["id"]] = page
            todays_handles.add(profile(page))

        # Historical duplicates also own credit. Check only owners of profiles
        # relevant today, so archived historical duplicates cannot suppress credit.
        owners = {id_: page for id_, page in cached.items()
                  if receipt(page) and profile(page) in todays_handles and id_ not in live_ids}
        handles = sorted({candidate_from_page(p)["instagram_handle"] for p in owners.values()})
        found_ids = set()
        for offset in range(0, len(handles), 50):
            matches = query_all(session, settings, {"or": [
                {"property": "Instagram Handle", "rich_text": {"equals": handle}}
                for handle in handles[offset:offset+50]
            ]})
            for page in matches:
                found_ids.add(page["id"])
                cached[page["id"]] = page
        for id_, page in owners.items():
            if id_ not in found_ids:
                cached[id_] = dict(page, archived=True)
        for id_, page in list(cached.items()):
            properties = reconcile(page, stage_id, now)
            if (id_ in contact_transitions and not page.get("archived")
                    and not page.get("in_trash")):
                # Re-read the live page to respect concurrent stage and date edits.
                current = api(session, settings, "get", f"pages/{id_}")
                if stage(current, stage_id) == "Contacted":
                    page = current
                    cached[id_] = page
                    properties = reconcile(page, stage_id, now)
                    existing = (page.get("properties", {}).get("Date Contacted") or {}).get("date")
                    if not existing:
                        edited = page.get("last_edited_time")
                        if not edited:
                            raise RuntimeError("Cannot stamp Date Contacted without an edit timestamp")
                        # Convert the actual Notion edit timestamp, not the cron-run
                        # timestamp, so updates spanning UK midnight use the right day.
                        london_date = utc_time(edited).astimezone(ZoneInfo("Europe/London")).date()
                        properties["Date Contacted"] = {"date": {"start": london_date.isoformat()}}
            if stage_id in properties and not settings.dry_run:
                # A stale Ready snapshot must never regress a newly Contacted row.
                page = api(session, settings, "get", f"pages/{id_}")
                cached[id_] = page
                properties = reconcile(page, stage_id, now)
            if properties:
                if not settings.dry_run and not page.get("archived") and not page.get("in_trash"):
                    api(session, settings, "patch", f"pages/{id_}", json={"properties": properties})
                cached[id_] = apply_properties(page, properties)
        count = count_today(list(cached.values()), stage_id, now)
        contacted = None
        if contacted_counter_id:
            london_day = now.astimezone(ZoneInfo("Europe/London")).date().isoformat()
            contacted_pages = query_all(session, settings, {
                "property": "Date Contacted", "date": {"equals": london_day},
            })
            contacted = len({handle for page in contacted_pages if (handle := profile(page))})
        if settings.dry_run:
            db.rollback()
            print(f"Dry-run daily progress: {count}/50, contacted: {contacted}/35 (no writes)")
            return count
        api(session, settings, "patch", f"pages/{counter_id}", json={"properties": {
            "Candidate": {"title": [{"type": "text", "text": {"content": f"{count} / 50 complete"}}]},
            "Priority Score": {"number": count},
        }})
        if contacted_counter_id:
            api(session, settings, "patch", f"pages/{contacted_counter_id}", json={"properties": {
                "Candidate": {"title": [{"type": "text", "text": {
                    "content": f"{contacted} / 35 contacted today"}}]},
                "Priority Score": {"number": contacted},
            }})
        db.executemany("INSERT OR REPLACE INTO pages VALUES (?, ?)",
                       [(id_, json.dumps(page)) for id_, page in cached.items()])
        db.executemany("INSERT OR REPLACE INTO metadata VALUES (?, ?)",
                       [("checkpoint", now.isoformat()), ("source", settings.notion_data_source_id)])
        db.commit()
        print(f"Daily progress: {count}/50, contacted: {contacted}/35")
        return count
