"""CalDAV → local SQLite sync.

The Settings UI lets users save CalDAV credentials, but the original
sync path was removed when calendar storage was migrated to SQLite.
This module re-wires that gap as a one-way pull (remote → local),
called on calendar open and from a periodic scheduler loop.

Design notes:
- We use the `caldav` lib so PROPFIND discovery + REPORT XML work
  across Radicale / Nextcloud / Apple / Fastmail without us
  reinventing the protocol. It's pure Python.
- The lib is synchronous; we run it in a threadpool via
  `asyncio.to_thread` so the FastAPI event loop stays free.
- Each remote calendar maps to one local `CalendarCal` row with
  `source="caldav"` and `id` = a stable hash of the remote URL so
  re-syncs idempotently target the same row.
- Events upsert by VEVENT UID (kept as the local `uid`). Local
  CalDAV-sourced events not seen in the latest pull are deleted so
  remote deletions propagate.
- Datetimes are converted to UTC and the row is flagged `is_utc=True`
  so the serializer adds the Z suffix and the frontend renders in the
  user's local TZ correctly.
"""

import asyncio
import hashlib
import logging
import uuid
from datetime import date, datetime, timedelta, timezone

logger = logging.getLogger(__name__)

# Pull window: 90 days back, 1 year forward. Keeps the REPORT cheap and
# matches what the calendar UI typically renders. Far-future recurring
# events still come through via RRULE expansion on the frontend.
_LOOKBACK_DAYS = 90
_LOOKAHEAD_DAYS = 365
_CALDAV_TIMEOUT_SECONDS = 30


def _event_etag(obj) -> str:
    """Best-effort ETag extraction from python-caldav resources."""
    try:
        etag = getattr(obj, "etag", None)
        if callable(etag):
            etag = etag()
        return str(etag or "")
    except Exception:
        return ""


def _stable_cal_id(remote_url: str) -> str:
    """Deterministic local id for a remote CalDAV calendar — same URL
    always maps to the same local row across restarts and re-syncs."""
    h = hashlib.sha256(remote_url.encode("utf-8")).hexdigest()[:24]
    return f"caldav-{h}"


def _to_utc_naive(dt):
    """CalDAV datetimes can be tz-aware (with a TZID) or naive. The DB
    column is naive but we set is_utc=True so the serializer adds Z.
    All-day events stay as date and get widened to datetime here."""
    if isinstance(dt, datetime):
        if dt.tzinfo is not None:
            return dt.astimezone(timezone.utc).replace(tzinfo=None), False
        return dt, False  # naive → treat as local
    # date-only (all-day)
    return datetime(dt.year, dt.month, dt.day), True


def _event_dt_for_ical(dt: datetime, all_day: bool, is_utc: bool):
    if all_day:
        return date(dt.year, dt.month, dt.day)
    if is_utc:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _event_to_ical(ev) -> str:
    """Build a minimal standards-compliant VCALENDAR for a local event row."""
    from icalendar import Calendar as iCal, Event as iEvent, vRecur

    cal = iCal()
    cal.add("prodid", "-//Odysseus//Calendar//EN")
    cal.add("version", "2.0")

    comp = iEvent()
    comp.add("uid", ev.uid)
    comp.add("dtstamp", datetime.now(timezone.utc))
    comp.add("summary", ev.summary or "")
    comp.add("dtstart", _event_dt_for_ical(ev.dtstart, bool(ev.all_day), bool(ev.is_utc)))
    comp.add("dtend", _event_dt_for_ical(ev.dtend, bool(ev.all_day), bool(ev.is_utc)))
    if ev.description:
        comp.add("description", ev.description)
    if ev.location:
        comp.add("location", ev.location)
    if ev.status:
        comp.add("status", ev.status.upper())
    if ev.rrule:
        try:
            comp.add("rrule", vRecur.from_ical(ev.rrule))
        except Exception:
            logger.warning("Skipping invalid RRULE for CalDAV push uid=%s", ev.uid)

    cal.add_component(comp)
    return cal.to_ical().decode("utf-8")


def _load_caldav_config(owner: str) -> tuple[str, str, str]:
    from routes.prefs_routes import _load_for_user

    cfg = (_load_for_user(owner) or {}).get("caldav", {}) or {}
    url = (cfg.get("url") or "").strip()
    user = (cfg.get("username") or "").strip()
    pw = cfg.get("password") or ""
    if not (url and user and pw):
        raise RuntimeError("CalDAV is not configured")
    return url, user, pw


def _discover_calendars(client, url: str):
    from caldav.lib.error import AuthorizationError, NotFoundError

    try:
        principal = client.principal()
        calendars = principal.calendars()
    except (AuthorizationError, NotFoundError):
        raise
    except Exception:
        calendars = []
    if calendars:
        return calendars
    return [client.calendar(url=url)]


def _remote_calendar_for_local(client, url: str, local_cal):
    if getattr(local_cal, "caldav_base_url", None):
        return client.calendar(url=local_cal.caldav_base_url)

    calendars = _discover_calendars(client, url)
    for remote_cal in calendars:
        remote_url = str(remote_cal.url)
        if _stable_cal_id(remote_url) == local_cal.id:
            local_cal.caldav_base_url = remote_url
            return remote_cal
    raise RuntimeError("Remote CalDAV calendar could not be matched")


def _sync_blocking(owner: str, url: str, username: str, password: str) -> dict:
    """The actual sync — synchronous, intended to run in a threadpool.
    Returns counts: {calendars, events, deleted, errors}."""
    # Lazy imports so a missing `caldav` dep doesn't break app startup —
    # the integrations form still works, sync just no-ops with an error.
    import caldav
    from caldav.lib.error import AuthorizationError, NotFoundError
    from core.database import CalendarCal, CalendarEvent, SessionLocal

    result = {"calendars": 0, "events": 0, "deleted": 0, "errors": []}

    client = caldav.DAVClient(
        url=url,
        username=username,
        password=password,
        timeout=_CALDAV_TIMEOUT_SECONDS,
    )

    # Discovery: try principal → calendars first; if the server doesn't
    # support discovery (or the URL points directly at a calendar), fall
    # back to treating the URL as a single calendar.
    try:
        calendars = _discover_calendars(client, url)
    except (AuthorizationError, NotFoundError) as e:
        result["errors"].append(f"Discovery failed: {e}")
        return result
    except Exception as e:
        result["errors"].append(f"Could not open CalDAV calendars: {e}")
        return result

    start = datetime.utcnow() - timedelta(days=_LOOKBACK_DAYS)
    end = datetime.utcnow() + timedelta(days=_LOOKAHEAD_DAYS)

    db = SessionLocal()
    try:
        for remote_cal in calendars:
            try:
                remote_url = str(remote_cal.url)
                cal_id = _stable_cal_id(remote_url)
                display_name = (remote_cal.name or "").strip() or "CalDAV"

                local_cal = db.query(CalendarCal).filter(
                    CalendarCal.id == cal_id,
                    CalendarCal.owner == owner,
                ).first()
                if not local_cal:
                    local_cal = CalendarCal(
                        id=cal_id,
                        owner=owner,
                        name=display_name,
                        color="#5b8abf",
                        source="caldav",
                        caldav_base_url=remote_url,
                    )
                    db.add(local_cal)
                    db.commit()
                else:
                    # Refresh the display name if the user renamed it
                    # remotely; preserve any local color override.
                    if local_cal.name != display_name:
                        local_cal.name = display_name
                    if local_cal.caldav_base_url != remote_url:
                        local_cal.caldav_base_url = remote_url
                    if db.is_modified(local_cal):
                        db.commit()
                result["calendars"] += 1

                # Fetch events in window. `date_search` returns CalendarObject
                # resources; each may contain one VEVENT (most servers) or
                # several (rare).
                from icalendar import Calendar as iCal

                seen_uids = set()
                # Track events added to the session but not yet committed so
                # duplicate UIDs within the same batch are updated, not re-inserted
                # (which would violate the UNIQUE constraint on commit).
                pending: dict = {}
                try:
                    objs = remote_cal.date_search(start=start, end=end, expand=False)
                except Exception as e:
                    result["errors"].append(f"{display_name}: date_search failed ({e})")
                    continue

                for obj in objs:
                    try:
                        ical = iCal.from_ical(obj.data)
                    except Exception as e:
                        result["errors"].append(f"{display_name}: parse failed ({e})")
                        continue

                    for comp in ical.walk():
                        if comp.name != "VEVENT":
                            continue
                        uid_val = str(comp.get("uid", "")) or str(uuid.uuid4())
                        seen_uids.add(uid_val)

                        dtstart_p = comp.get("dtstart")
                        if not dtstart_p:
                            continue
                        start_dt, all_day = _to_utc_naive(dtstart_p.dt)

                        dtend_p = comp.get("dtend")
                        if dtend_p:
                            end_dt, _ = _to_utc_naive(dtend_p.dt)
                        elif all_day:
                            end_dt = start_dt + timedelta(days=1)
                        else:
                            end_dt = start_dt + timedelta(hours=1)

                        # is_utc reflects whether the source carried a TZ
                        # we converted from. All-day = no TZ semantics.
                        row_is_utc = (
                            not all_day
                            and isinstance(dtstart_p.dt, datetime)
                            and dtstart_p.dt.tzinfo is not None
                        )

                        summary = str(comp.get("summary", ""))
                        description = str(comp.get("description", ""))
                        location = str(comp.get("location", ""))
                        rrule = (
                            comp.get("rrule").to_ical().decode()
                            if comp.get("rrule")
                            else ""
                        )

                        existing = pending.get(uid_val) or db.query(CalendarEvent).filter(
                            CalendarEvent.uid == uid_val,
                        ).first()
                        if existing:
                            if existing.caldav_sync_pending in {"create", "update"}:
                                result["events"] += 1
                                continue
                            existing.calendar_id = local_cal.id
                            existing.summary = summary
                            existing.description = description
                            existing.location = location
                            existing.dtstart = start_dt
                            existing.dtend = end_dt
                            existing.all_day = all_day
                            existing.is_utc = row_is_utc
                            existing.rrule = rrule
                            existing.remote_href = str(getattr(obj, "url", "") or "") or None
                            existing.remote_etag = _event_etag(obj) or None
                            existing.caldav_sync_pending = None
                        else:
                            new_ev = CalendarEvent(
                                uid=uid_val,
                                calendar_id=local_cal.id,
                                summary=summary,
                                description=description,
                                location=location,
                                dtstart=start_dt,
                                dtend=end_dt,
                                all_day=all_day,
                                is_utc=row_is_utc,
                                rrule=rrule,
                                remote_href=str(getattr(obj, "url", "") or "") or None,
                                remote_etag=_event_etag(obj) or None,
                            )
                            db.add(new_ev)
                            pending[uid_val] = new_ev
                        result["events"] += 1
                db.commit()

                # Prune locally-cached CalDAV events that vanished
                # upstream (only within our sync window — events outside
                # the window aren't in `objs`, so we'd false-delete them).
                stale = db.query(CalendarEvent).filter(
                    CalendarEvent.calendar_id == local_cal.id,
                    CalendarEvent.dtstart >= start,
                    CalendarEvent.dtstart <= end,
                    CalendarEvent.remote_href.isnot(None),
                    CalendarEvent.caldav_sync_pending.is_(None),
                    ~CalendarEvent.uid.in_(seen_uids) if seen_uids else CalendarEvent.uid.isnot(None),
                ).all()
                for ev in stale:
                    db.delete(ev)
                result["deleted"] += len(stale)
                db.commit()
            except Exception as e:
                logger.exception("CalDAV sync failed for one calendar")
                result["errors"].append(str(e)[:200])
                db.rollback()
    finally:
        db.close()

    return result


def _push_create_or_update_blocking(owner: str, uid: str) -> dict:
    """Push one local event to its remote CalDAV calendar."""
    import caldav
    from caldav.lib.error import NotFoundError
    from core.database import CalendarCal, CalendarEvent, SessionLocal

    url, username, password = _load_caldav_config(owner)
    db = SessionLocal()
    try:
        ev = (
            db.query(CalendarEvent)
            .join(CalendarCal)
            .filter(CalendarEvent.uid == uid, CalendarCal.owner == owner)
            .first()
        )
        if not ev:
            raise RuntimeError("Event not found")
        local_cal = ev.calendar
        if not local_cal or local_cal.source != "caldav":
            return {"ok": True, "skipped": True}

        client = caldav.DAVClient(
            url=url,
            username=username,
            password=password,
            timeout=_CALDAV_TIMEOUT_SECONDS,
        )
        remote_cal = _remote_calendar_for_local(client, url, local_cal)
        ical = _event_to_ical(ev)

        obj = None
        if ev.remote_href:
            try:
                obj = caldav.Event(
                    client=client,
                    url=ev.remote_href,
                    data=ical,
                    parent=remote_cal,
                )
                obj = obj.save(no_create=True, only_this_recurrence=None)
            except NotFoundError:
                logger.info("CalDAV remote event missing; recreating uid=%s", uid)
                obj = None

        if obj is None:
            # Odysseus generates fresh UUID-style UIDs for local creates.
            # Avoid no_overwrite=True here: python-caldav implements it by
            # doing a UID REPORT search before the PUT, which is slow enough
            # to time out against Google CalDAV in live smoke tests.
            obj = remote_cal.add_event(ical)

        ev.remote_href = str(getattr(obj, "url", "") or "") or ev.remote_href
        ev.remote_etag = _event_etag(obj) or ev.remote_etag
        ev.caldav_sync_pending = None
        db.commit()
        return {"ok": True, "uid": uid, "remote_href": ev.remote_href, "remote_etag": ev.remote_etag}
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _push_delete_blocking(owner: str, uid: str) -> dict:
    """Delete one remote CalDAV event if we know its resource URL."""
    import caldav
    from caldav.lib.error import NotFoundError
    from core.database import CalendarCal, CalendarDeletedEvent, CalendarEvent, SessionLocal

    url, username, password = _load_caldav_config(owner)
    db = SessionLocal()
    try:
        ev = (
            db.query(CalendarEvent)
            .join(CalendarCal)
            .filter(CalendarEvent.uid == uid, CalendarCal.owner == owner)
            .first()
        )
        tombstone = None
        if ev:
            local_cal = ev.calendar
            remote_href = ev.remote_href
            caldav_base_url = getattr(local_cal, "caldav_base_url", None)
            if not local_cal or local_cal.source != "caldav" or not remote_href:
                return {"ok": True, "skipped": True}
        else:
            tombstone = db.query(CalendarDeletedEvent).filter(
                CalendarDeletedEvent.uid == uid,
                CalendarDeletedEvent.owner == owner,
            ).first()
            if not tombstone or not tombstone.remote_href:
                return {"ok": True, "skipped": True}
            remote_href = tombstone.remote_href
            caldav_base_url = tombstone.caldav_base_url

        if not caldav_base_url:
            return {"ok": True, "skipped": True}

        client = caldav.DAVClient(
            url=url,
            username=username,
            password=password,
            timeout=_CALDAV_TIMEOUT_SECONDS,
        )
        remote_cal = client.calendar(url=caldav_base_url)
        obj = caldav.Event(client=client, url=remote_href, parent=remote_cal)
        try:
            obj.delete()
        except NotFoundError:
            logger.info("CalDAV remote event already deleted uid=%s", uid)
        if tombstone:
            db.delete(tombstone)
            db.commit()
        return {"ok": True, "uid": uid, "remote_href": remote_href}
    except Exception as e:
        db.rollback()
        tombstone = db.query(CalendarDeletedEvent).filter(
            CalendarDeletedEvent.uid == uid,
            CalendarDeletedEvent.owner == owner,
        ).first()
        if tombstone:
            tombstone.last_error = str(e)[:500]
            db.commit()
        raise
    finally:
        db.close()


def _push_pending_blocking(owner: str) -> dict:
    """Retry pending/unsynced CalDAV event pushes for an owner."""
    from core.database import CalendarCal, CalendarDeletedEvent, CalendarEvent, SessionLocal

    result = {"events": 0, "errors": []}
    db = SessionLocal()
    try:
        rows = (
            db.query(CalendarEvent.uid)
            .join(CalendarCal)
            .filter(
                CalendarCal.owner == owner,
                CalendarCal.source == "caldav",
                CalendarEvent.status != "cancelled",
                (
                    (CalendarEvent.caldav_sync_pending.isnot(None))
                    | (CalendarEvent.remote_href.is_(None))
                ),
            )
            .all()
        )
        uids = [row[0] for row in rows]
        delete_rows = (
            db.query(CalendarDeletedEvent.uid)
            .filter(CalendarDeletedEvent.owner == owner)
            .all()
        )
        delete_uids = [row[0] for row in delete_rows]
    finally:
        db.close()

    for event_uid in uids:
        try:
            _push_create_or_update_blocking(owner, event_uid)
            result["events"] += 1
        except Exception as e:
            logger.warning("CalDAV pending push failed for uid=%s: %s", event_uid, e)
            result["errors"].append(f"{event_uid}: {str(e)[:160]}")
    for event_uid in delete_uids:
        try:
            _push_delete_blocking(owner, event_uid)
            result["events"] += 1
        except Exception as e:
            logger.warning("CalDAV pending delete failed for uid=%s: %s", event_uid, e)
            result["errors"].append(f"{event_uid}: {str(e)[:160]}")
    return result


async def sync_caldav(owner: str) -> dict:
    """Pull CalDAV state into local DB for `owner`. Returns counts +
    errors. Loads credentials from the user's prefs; no-ops with a
    clear error if CalDAV isn't configured."""
    from routes.prefs_routes import _load_for_user

    cfg = (_load_for_user(owner) or {}).get("caldav", {}) or {}
    url = (cfg.get("url") or "").strip()
    user = (cfg.get("username") or "").strip()
    pw = cfg.get("password") or ""
    if not (url and user and pw):
        return {
            "calendars": 0, "events": 0, "deleted": 0,
            "errors": ["CalDAV is not configured"],
        }
    try:
        return await asyncio.to_thread(_sync_blocking, owner, url, user, pw)
    except Exception as e:
        logger.exception("CalDAV sync raised")
        return {"calendars": 0, "events": 0, "deleted": 0, "errors": [str(e)[:200]]}


async def push_event_create(owner: str, uid: str) -> dict:
    return await asyncio.to_thread(_push_create_or_update_blocking, owner, uid)


async def push_event_update(owner: str, uid: str) -> dict:
    return await asyncio.to_thread(_push_create_or_update_blocking, owner, uid)


async def push_event_delete(owner: str, uid: str) -> dict:
    return await asyncio.to_thread(_push_delete_blocking, owner, uid)


async def push_pending_events(owner: str) -> dict:
    return await asyncio.to_thread(_push_pending_blocking, owner)


async def sync_caldav_direction(owner: str, direction: str = "pull") -> dict:
    direction = (direction or "pull").strip().lower()
    if direction == "pull":
        return await sync_caldav(owner)
    if direction == "push":
        return await push_pending_events(owner)
    if direction == "both":
        pushed = await push_pending_events(owner)
        pulled = await sync_caldav(owner)
        return {"push": pushed, "pull": pulled}
    return {
        "calendars": 0,
        "events": 0,
        "deleted": 0,
        "errors": [f"Unsupported CalDAV sync direction: {direction}"],
    }
