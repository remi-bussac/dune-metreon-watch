"""Orchestrator: for every active target in config/targets.json, run every
source check, diff against state/state.json, alert on anything new or
broken, and write updated state back to disk. Invoked once per cron tick by
.github/workflows/monitor.yml — one run, no internal retry loops (that's
what "honest request rate" means here: the cadence itself is the rate
limit, not a busy-loop inside a single run).

Deliberately simple control flow — this needs to be readable cold in
November by someone who wrote it in July.
"""

from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "scripts" / "sources"))

import alert  # noqa: E402
from normalize import (  # noqa: E402
    Showtime, SourceResult, diff_showtimes, state_key, venue_today,
)
from sources import amc_showtimes, amc_film_page, imax_page, fandango, reddit_rss  # noqa: E402

TARGETS_PATH = REPO_ROOT / "config" / "targets.json"
STATE_PATH = REPO_ROOT / "state" / "state.json"

PARSE_ERROR_THRESHOLD = 3  # consecutive runs before the "monitor broken" alert fires
HEARTBEAT_INTERVAL = timedelta(days=7)

# Being blocked is not urgent. Because known_showtimes is a union, a blocked
# run simply contributes nothing -- no state is lost and nothing is missed
# permanently. What matters is whether it stays blocked. Alerting on the
# first 403 meant every blocked -> ok -> blocked flap produced a fresh pair
# of emails; 4 of 6 blocked emails in one week came from exactly that, while
# Fandango rate-limited us in bursts. So: only speak up once it is sustained,
# and then at most once every few hours.
BLOCKED_THRESHOLD = 3
BLOCKED_ALERT_COOLDOWN = timedelta(hours=6)

# Reddit "leading indicator" emails stay OFF. Owner's decision, deliberately
# held after reviewing the evidence both ways.
#
# While the source was polled, everything it matched was recorded in
# state.json -- this is a mute, not a removal. Polling itself has since been
# stopped (see DISABLED_SOURCES below), because Reddit stopped answering; if
# the source is ever re-enabled, the mute still applies and the log resumes.
#
# For the record, because it argues the other way: on 2026-08-11 this source
# caught both announcements of the Aug 18 on-sale (r/dune 16:15 PT, r/imax
# 19:06 PT) roughly a day early, and they went unseen because of this flag.
# The counter-argument, which is the one that holds: a pre-announced drop is
# not what this project is for. It exists to catch releases that arrive with
# no warning, where Fandango polling is the only thing that can help. Reddit
# noise degrades the channel that has to stay trustworthy for that case.
MENTION_ALERTS_ENABLED = False

# A brand-new DATE always alerts. A new TIME on a date we already knew only
# alerts if that date is at least this far out.
#
# The point is to drop routine schedule churn -- a cinema finalising next
# week's times -- without dropping a real wave. Both are "new showtimes";
# only the lead time separates them. Measured from the actual false
# positives this produced:
#
#     detected Aug 5 -> showtimes Aug 8   lead 3 days   (churn)
#     detected Aug 5 -> showtimes Aug 7   lead 2 days   (churn)
#
# and from RESEARCH.md, the shortest lead time of any real 70mm wave ever
# recorded is 22 days (Sinners); the rest run 29-256. So anything from 4 to
# 21 separates the two cleanly. 6 is chosen at the cautious end: it clears
# observed churn by 2x while still firing on anything a week or more out,
# deliberately accepting some false positives rather than risk a miss.
# US cinemas schedule on a weekly cycle, so churn at 4-7 days is plausible
# on a week not yet observed -- if that shows up, raise this toward 14.
MIN_LEAD_DAYS = 6

# How recently we must have READ a date for a change on it to count as news.
#
# The lead-time floor above only works on dates we are actually watching. A
# date we last read three weeks ago tells us nothing about when its showtimes
# appeared: everything found on it accumulated while we were not looking. That
# is not a release, it is a backlog, and emailing it is what produced the
# Sept 7-9 Odyssey alerts. Each named a date whose times had been on sale for
# weeks (verified against the live site on Sept 8: every time the Sept 20
# alert would name was already buyable, and none was locked or sold out).
#
# This is a safety net, not the mechanism. STALE_ROTATION in fandango.py keeps
# every date read within about 45 minutes, so in normal running nothing is
# ever stale and this gate never fires. It exists for the gaps that rotation
# cannot cover: the VM down overnight, or a source blocked for hours. A day is
# the line because an hours-old release is still worth an email (late beats
# never) while a weeks-old backlog is only noise.
FRESH_WITHIN = timedelta(hours=24)

# The baseline timer interval, from deploy/dune-watch.timer. Recorded here
# only so test_rotation_outruns_the_freshness_gate can prove the rotation
# still covers every date well inside FRESH_WITHIN. FRESH_WITHIN and
# STALE_ROTATION are coupled: make the rotation slow enough and every date
# reads as stale, and the monitor goes permanently silent. The bug this fixes
# came from exactly such a coupling (MIN_LEAD_DAYS against NEAR_TERM_RESCAN)
# holding by luck with nothing asserting it. This one is asserted.
BASELINE_CADENCE = timedelta(minutes=15)

SOURCE_MODULES = [fandango]

# Retained in the tree but NOT polled. amc_showtimes, amc_film_page and
# imax_page have never once succeeded from a GitHub runner -- every single
# CI attempt returned a Cloudflare 403 or a Queue-it waiting room. Polling
# them bought no redundancy, only refused requests: 6 per run, which at the
# planned December cadence would have been ~1,700 rejected requests a day
# against sites that had already said no. Continuing to knock is both rude
# and, from the outside, indistinguishable from abusive scraping.
#
# reddit_rss joined them on 2026-11-19, by the owner's call. By then it had
# been blocked for 156 consecutive runs on the VM, and probing the feeds
# showed Reddit refusing unauthenticated scripted requests even on the very
# first one (429 with the rate-limit budget already at zero, or a fake
# "Not Found" feed with a 404). No change to this code can fix that: it
# needs Reddit API credentials, which is the owner's to obtain. Its output
# was already muted (MENTION_ALERTS_ENABLED below), so nothing anyone saw
# depended on it, and what remained was a refused request every pass plus a
# recurring BLOCKED email.
#
# To re-enable one (e.g. if AMC ever stops blocking datacenter IPs, or Reddit
# credentials get wired into reddit_rss.py), move it back into SOURCE_MODULES
# above. Nothing else needs to change. Existing state entries for a disabled
# source are kept as they are, and the heartbeat labels them as disabled.
DISABLED_SOURCES = [amc_showtimes, amc_film_page, imax_page, reddit_rss]


def load_targets() -> list[dict]:
    targets = json.loads(TARGETS_PATH.read_text())
    return [t for t in targets if t.get("active", True)]


def modules_for(target: dict) -> list:
    """Which sources this target wants, defaulting to all of them.

    Exists because the same film is now watched at two venues, and running
    Reddit twice for one film buys nothing: the feeds are cached per process
    so it costs no extra requests, but it doubles the mentions in state and
    the lines in the log for a source whose alerts are muted anyway.
    """
    wanted = target.get("sources")
    if not wanted:
        return SOURCE_MODULES
    return [m for m in SOURCE_MODULES if m.SOURCE_NAME in wanted]


def load_state() -> dict:
    if STATE_PATH.exists():
        return migrate_state(json.loads(STATE_PATH.read_text()))
    return {"sources": {}, "last_heartbeat_sent": None}


def migrate_state(state: dict) -> dict:
    """known_evaluated_dates was a list of dates; it is now date -> when we
    last read it.

    An entry written before this change carries no timestamp, so it loads as
    None, which reads as "read, but we cannot say when". That is the honest
    answer and it has a useful consequence: the first run after this deploys
    treats every pre-existing date as stale and absorbs the accumulated
    backlog silently, instead of emailing eleven nights of Odyssey catch-up.
    """
    for entry in state.get("sources", {}).values():
        seen = entry.get("known_evaluated_dates")
        if isinstance(seen, list):
            entry["known_evaluated_dates"] = {d: None for d in seen}
        elif not isinstance(seen, dict):
            # Some older entries carry an explicit null here, which is not a
            # shape any code below expects. Left alone it would reach set()
            # and raise out of process_result, and a run that raises never
            # reaches save_state and loses everything it found.
            entry["known_evaluated_dates"] = {}
    return state


def save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


def default_source_entry() -> dict:
    return {
        "known_showtimes": [],
        "known_calendar_dates": [],
        "known_evaluated_dates": {},  # date -> ISO time we last read it
        "pending_late": [],  # after-midnight shows waiting for the next email
        "consecutive_parse_errors": 0,
        "consecutive_blocked": 0,
        "broken_alert_sent": False,
        "blocked_alert_sent": False,
        "last_blocked_alert_at": None,
        "last_status": None,
        "last_checked_at": None,
        "last_error": None,
    }


MENTION_RETENTION = timedelta(days=30)


def merge_known(known: list[dict], current: list[Showtime], kind: str) -> list[dict]:
    """Union of what we already knew with what this run saw, pruned of
    entries that can no longer matter.

    Union, emphatically NOT replacement. Replacing meant a single flaky
    scrape shrank the known set, and the next healthy run then re-reported
    those same showtimes as brand new. That produced exactly the observed
    bug: two "new showtimes" emails for The Odyssey with nothing actually
    released in between, the second one "completing" the first. Fandango's
    scrape was measured returning 103 showtimes on some passes and 110 on
    others, so the flap was routine, not exceptional.

    Because a union never shrinks, a partial scrape is now harmless: it
    simply contributes nothing that pass.

    Pruning keeps it bounded. Showtimes in the past are dropped outright --
    they cannot be bought. Reddit mentions are kept for 30 days, comfortably
    longer than the ~3 days of posts an RSS feed actually carries, so a
    pruned post can never scroll back into the feed and re-alert."""
    today = venue_today()
    merged = {tuple(sorted(d.items())): d for d in known}
    for showtime in current:
        d = showtime.to_dict()
        merged[tuple(sorted(d.items()))] = d

    if kind == "showtime":
        cutoff = today.isoformat()
    else:
        cutoff = (today - MENTION_RETENTION).isoformat()

    return sorted(
        (d for d in merged.values() if d.get("date", "") >= cutoff or d.get("date") == "unknown"),
        key=lambda d: (d.get("date", ""), d.get("time", "")),
    )


def alertable_showtimes(
    new: list[Showtime],
    scraped_dates: set[str],
    calendar_dates: set[str],
    evaluated_dates: set[str],
    today: date,
    first_pass: bool = False,
    stale_dates: frozenset[str] = frozenset(),
) -> tuple[list[Showtime], list[Showtime]]:
    """Split newly-detected showtimes into (worth emailing, not worth it).

    Three different things all look like "a showtime we have not got", and
    only one of them means tickets were released:

      calendar grew    the date is not one the calendar has ever offered, so
                       a run was extended or a wave opened     -> ALERT
      backfill         the calendar already offered this date, we simply had
                       not managed to read it yet. Nothing was released; we
                       just got a clean scrape at last          -> silent
      re-baseline      we HAVE read this date, but not within FRESH_WITHIN, so
                       we cannot say when it changed. Catching up on a date we
                       stopped watching is not a release        -> silent
      new time         a date we HAD already read gained a time -> ALERT if
                       far enough out (MIN_LEAD_DAYS), else churn
      date is over     merge_known forgets past dates, so an alert on one
                       would repeat on every pass               -> silent

    The backfill case is what produced the Aug 25 false alert: an earlier
    pass skipped that date (a date-confirm failure recorded it as missed),
    so when a later pass read it successfully all four showtimes looked
    brand new. Reading the calendar's date buttons costs nothing -- no
    clicks, no requests -- so tracking what the calendar has offered is what
    separates "released" from "finally readable".

    first_pass silences everything: on a target's very first run every date
    is new to us and none of it is news. That is the cold start that emailed
    ~170 Odyssey showtimes when the VM came up with empty state.
    """
    if first_pass:
        return [], list(new)

    alert_these, quiet = [], []
    for showtime in new:
        if showtime.date < today.isoformat():
            quiet.append(showtime)
            continue
        if showtime.date not in calendar_dates:
            alert_these.append(showtime)     # the calendar itself grew
            continue
        if showtime.date not in evaluated_dates:
            # We have never managed to READ this date -- a skipped click, or
            # rationed away. Its showtimes may have been on sale all along,
            # so this is a backfill, not news. (The Aug 25 false alert.)
            quiet.append(showtime)
            continue
        if showtime.date in stale_dates:
            # Read before, but too long ago to date the change. Everything
            # here accumulated while we were not looking, so re-baseline
            # quietly. These were the Sept 7-9 false positives: dates last
            # read weeks earlier whose times had been on sale throughout.
            quiet.append(showtime)
            continue
        if showtime.date not in scraped_dates:
            # We DID read this date before and it held nothing for our venue.
            # It now does. That is a release, and it is the single most
            # likely shape of the Dune wave: Dec 17-20 have been in the
            # calendar and read clean on every pass since Metreon's April
            # allocation sold out. Treating this as backfill made the wave
            # silent -- caught by test_wave_on_existing_dates_fires.
            alert_these.append(showtime)
            continue
        try:
            lead = (date.fromisoformat(showtime.date) - today).days
        except ValueError:
            alert_these.append(showtime)     # unparseable: when in doubt, tell the user
            continue
        (alert_these if lead >= MIN_LEAD_DAYS else quiet).append(showtime)
    return alert_these, quiet


def dates_gone_stale(read_times: dict, now: datetime | None = None) -> frozenset[str]:
    """Dates we have read, but not within FRESH_WITHIN.

    A missing or unparseable timestamp counts as stale: it means the entry
    predates this bookkeeping, so we genuinely do not know when we last
    looked, and the safe reading of "do not know" is "too long ago".
    """
    now = now or datetime.now(timezone.utc)
    out = set()
    for read_date, stamp in read_times.items():
        if not stamp:
            out.add(read_date)
            continue
        try:
            if now - datetime.fromisoformat(stamp) > FRESH_WITHIN:
                out.add(read_date)
        except ValueError:
            out.add(read_date)
    return frozenset(out)


def late_shows_waiting(entry: dict, result: SourceResult) -> list[Showtime]:
    """After-midnight shows found on earlier passes and not emailed yet, minus
    those now over, or gone from a date this pass has just read."""
    today = venue_today().isoformat()
    buyable = {s.key() for s in result.showtimes}
    read = set(result.evaluated_dates)
    waiting = [Showtime.from_dict(d) for d in entry.get("pending_late") or []]
    return [s for s in waiting
            if s.date >= today and (s.date not in read or s.key() in buyable)]


def _blocked_cooldown_expired(entry: dict) -> bool:
    """True if enough time has passed since the last blocked email. Stops a
    long outage from producing one email per run once the threshold is met."""
    last = entry.get("last_blocked_alert_at")
    if not last:
        return True
    return datetime.now(timezone.utc) - datetime.fromisoformat(last) >= BLOCKED_ALERT_COOLDOWN


def rebuild_showtime_state(target: dict, result: SourceResult, state: dict) -> None:
    """Replace a source's known showtimes with what it can see on sale NOW.

    A one-time migration, and the fix is incomplete without it.

    Until 2026-08-19 the parser could not tell a buyable showtime from one
    the site merely prints, so state.json filled up with showtimes that were
    never on sale: 101 of the 147 recorded for Dune. Leaving them there
    breaks the next release in two separate ways, and the second one is
    silent:

      1. Click rationing scans "every date we have never seen, plus the
         nearest few". A date with phantom showtimes counts as seen, so all
         19 unreleased dates were excluded. The live monitor was reading 7
         of 30 dates per run and had not looked at January since Aug 18.
      2. The phantoms carry the same times the real showtimes will have when
         they open. 2027-01-08 is recorded as 08:30, 12:00, 15:30, 19:00,
         22:30, which is exactly what will go on sale. diff_showtimes keys
         on (date, time, format, venue), so the release would have matched
         entries already in state and alerted nobody.

    So the very event this monitor exists to catch was, as of this morning,
    guaranteed to pass in silence. Dropping the phantoms restores both: the
    dates go back to unseen and get scanned every run, and their showtimes
    become genuinely new when they arrive.

    Deliberately keeps known_calendar_dates and known_evaluated_dates. They
    are what tells "the calendar grew" from "we finally read a date", and
    clearing them would make the next run look like a first pass and swallow
    a real release as baseline. It does stamp the reading times, because a
    rebuild scans the entire calendar: leaving them unset would mark every
    date stale and make the very next run suppress whatever it found. Mentions are left alone: they are pruned on
    a 30-day window and re-alerting an old Reddit post is not a risk worth
    the extra moving part.

        .venv/bin/python scripts/monitor.py --rebuild-state
    """
    if result.status != "ok" or result.kind != "showtime":
        return
    key = state_key(target["id"], result.source)
    entry = state["sources"].setdefault(key, default_source_entry())
    before = len(entry["known_showtimes"])
    entry["known_showtimes"] = merge_known([], result.showtimes, result.kind)
    after = len(entry["known_showtimes"])
    read_times = dict(entry.get("known_evaluated_dates") or {})
    for read_date in result.evaluated_dates:
        read_times[read_date] = result.checked_at
    entry["known_evaluated_dates"] = dict(sorted(read_times.items()))
    print(
        f"  [REBUILD] {key}: {before} known -> {after} buyable "
        f"({before - after} phantom showtime(s) dropped, {len(result.locked_showtimes)} "
        f"still listed as sold out)"
    )


def process_result(target: dict, result: SourceResult, state: dict) -> bool:
    """Update state for one source result, sending alerts as needed.

    Returns False if an alert could not be delivered. A send failure is
    never allowed to abort the run: a transient SMTP error used to raise
    all the way out of main(), so save_state() never ran and the entire
    run's progress was lost (this actually happened — two runs died on
    SMTPAuthenticationError before the secrets were fixed). Instead the
    failure is recorded, the newly-found showtimes are deliberately NOT
    marked as known so the next run retries them, and main() exits
    non-zero at the very end so GitHub's own workflow-failure notification
    surfaces it — the one alerting channel that still works when email
    is the thing that's broken."""
    key = state_key(target["id"], result.source)
    entry = state["sources"].setdefault(key, default_source_entry())

    entry["last_status"] = result.status
    entry["last_checked_at"] = result.checked_at
    entry["last_error"] = result.error
    delivered = True

    if result.status == "ok":
        known = [Showtime.from_dict(d) for d in entry["known_showtimes"]]
        new = diff_showtimes(known, result.showtimes)
        waiting = late_shows_waiting(entry, result)

        if new and result.kind == "showtime":
            # Lead-time and backfill policy apply to real showtimes only.
            # Reddit mentions carry a post date, not a showtime date, so the
            # notion of "lead" is meaningless for them.
            prior_calendar = set(entry.get("known_calendar_dates", []))
            # No calendar recorded yet => this is the target's first pass.
            first_pass = not entry.get("known_calendar_dates")
            read_times = entry.get("known_evaluated_dates") or {}
            new, quiet = alertable_showtimes(
                new,
                scraped_dates={s.date for s in known},
                calendar_dates=prior_calendar,
                evaluated_dates=set(read_times),
                today=venue_today(),
                first_pass=first_pass,
                stale_dates=dates_gone_stale(read_times),
            )
            if quiet:
                reason = "first pass, recording baseline" if first_pass else (
                    "backfill, stale re-baseline, or under the lead-time floor"
                )
                print(f"  ({len(quiet)} new showtime(s) not alerted for {key} — {reason})")

            # After midnight: the owner rarely goes to those (2026-12-25), so
            # they never cause an email. They wait here for the next one that
            # goes out anyway, a ticket alert or the weekly heartbeat.
            late = [s for s in new if s.after_midnight]
            new = [s for s in new if not s.after_midnight]
            waiting += late
            if late:
                print(f"  ({len(late)} new after-midnight showtime(s) for {key}, held for the next email)")

        if new:
            alert_result = SourceResult(
                source=result.source,
                target_id=target["id"],
                status="ok",
                kind=result.kind,
                showtimes=new,
                late_showtimes=waiting,
                checked_at=result.checked_at,
            )
            try:
                if result.kind == "showtime":
                    alert.send_ticket_alert(target, alert_result)
                elif MENTION_ALERTS_ENABLED:
                    alert.send_mention_alert(target, alert_result)
                else:
                    # Recorded below and visible in the logs, just not emailed.
                    print(f"  (mention alert suppressed: {len(new)} new for {key})")
            except Exception as e:
                print(f"  !! alert delivery FAILED for {key}: {e}")
                entry["last_error"] = f"alert delivery failed: {e}"
                # Leave known_showtimes untouched so the next run re-detects
                # these and tries again. Better a duplicate email later than
                # a drop that was found and then silently forgotten.
                return False
            waiting = []

        entry["pending_late"] = [s.to_dict() for s in waiting]
        entry["known_showtimes"] = merge_known(
            entry["known_showtimes"], result.showtimes, result.kind
        )
        # Union, same reasoning as known_showtimes: a pass that fails to read
        # the calendar must not make previously-offered dates look new again.
        if result.calendar_dates:
            entry["known_calendar_dates"] = sorted(
                set(entry.get("known_calendar_dates", [])) | set(result.calendar_dates)
            )
        if result.evaluated_dates:
            # Union as before, but the value carries the reading: a date is
            # only evidence about the site as of the moment we last read it.
            read_times = dict(entry.get("known_evaluated_dates") or {})
            for read_date in result.evaluated_dates:
                read_times[read_date] = result.checked_at
            entry["known_evaluated_dates"] = dict(sorted(read_times.items()))
        entry["consecutive_parse_errors"] = 0
        entry["consecutive_blocked"] = 0
        entry["broken_alert_sent"] = False
        entry["blocked_alert_sent"] = False

    elif result.status == "parse_error":
        entry["consecutive_parse_errors"] += 1
        if entry["consecutive_parse_errors"] >= PARSE_ERROR_THRESHOLD and not entry["broken_alert_sent"]:
            try:
                alert.send_broken_alert(
                    result.source, target["id"], entry["consecutive_parse_errors"], result.error
                )
                entry["broken_alert_sent"] = True
            except Exception as e:
                print(f"  !! broken-alert delivery FAILED for {key}: {e}")
                delivered = False

    elif result.status == "blocked":
        entry["consecutive_blocked"] = entry.get("consecutive_blocked", 0) + 1
        if entry["consecutive_blocked"] >= BLOCKED_THRESHOLD and _blocked_cooldown_expired(entry):
            try:
                alert.send_blocked_alert(
                    result.source, target["id"], result.error, entry["consecutive_blocked"]
                )
                entry["last_blocked_alert_at"] = datetime.now(timezone.utc).isoformat()
                entry["blocked_alert_sent"] = True
            except Exception as e:
                print(f"  !! blocked-alert delivery FAILED for {key}: {e}")
                delivered = False
        else:
            print(
                f"  (blocked x{entry['consecutive_blocked']} for {key} — "
                f"not alerting yet; threshold {BLOCKED_THRESHOLD})"
            )

    elif result.status == "no_data":
        pass  # transient network hiccup; visible in state/heartbeat, not alert-worthy on its own

    return delivered


def build_heartbeat_rows(state: dict) -> list[dict]:
    """One row per target::source in state, with what the heartbeat shows:
    status, when it was last read, and how far the bookable calendar is known
    to reach. A disabled source is flagged so its stale last_status is shown
    as history rather than as a current fault. A target switched off in the
    config is left out: its state is frozen at the last pass that read it, so
    a row here would keep saying "ok" about something nobody checks."""
    disabled = {m.SOURCE_NAME for m in DISABLED_SOURCES}
    try:
        # Every target, active or not: state can outlive a target's active flag.
        targets = {t["id"]: t for t in json.loads(TARGETS_PATH.read_text())}
    except (OSError, ValueError, KeyError):
        targets = {}
    rows = []
    for key in sorted(state["sources"]):
        entry = state["sources"][key]
        target_id, _, source = key.rpartition("::")
        target = targets.get(target_id, {})
        if not target.get("active", True):
            continue
        # Reddit mentions live in known_showtimes too; they are not seats.
        seats = [
            s for s in entry.get("known_showtimes", [])
            if not str(s.get("format", "")).startswith("reddit-mention:")
        ]
        dates = sorted({s["date"] for s in seats if s.get("date")})
        rows.append({
            "key": key,
            "target_id": target_id,
            "source": source,
            "film": target.get("film_name", target_id),
            "venue": target.get("venue", ""),
            "status": entry.get("last_status"),
            "last_checked": entry.get("last_checked_at"),
            "error": entry.get("last_error"),
            "disabled": source in disabled,
            "showtimes": len(seats),
            "first_date": dates[0] if dates else None,
            "last_date": dates[-1] if dates else None,
            "late": [Showtime.from_dict(d) for d in entry.get("pending_late") or []],
        })
    return rows


def build_heartbeat_summary(state: dict) -> str:
    """The heartbeat's plain-text status lines."""
    return alert.heartbeat_text(build_heartbeat_rows(state))


def maybe_send_heartbeat(state: dict) -> bool:
    """Send the weekly proof-of-life digest if due. Returns False only if a
    due heartbeat failed to send."""
    last = state.get("last_heartbeat_sent")
    now = datetime.now(timezone.utc)
    if last is not None:
        last_dt = datetime.fromisoformat(last)
        if now - last_dt < HEARTBEAT_INTERVAL:
            return True
    rows = build_heartbeat_rows(state)
    try:
        alert.send_heartbeat(rows)
    except Exception as e:
        print(f"  !! heartbeat delivery FAILED: {e}")
        return False
    for row in rows:
        state["sources"][row["key"]]["pending_late"] = []
    state["last_heartbeat_sent"] = now.isoformat()
    return True


def meaningful_fingerprint(state: dict) -> str:
    """Everything in state EXCEPT the per-run timestamps.

    last_checked_at changes on literally every run, so committing whenever
    state.json differs meant a commit every single run — ~288/day at the
    December cadence, which buries the handful of commits that actually
    represent something happening. Persisting only on a meaningful change
    keeps the git history usable as the audit trail it was meant to be."""
    trimmed = {}
    for key, entry in state["sources"].items():
        slim = {k: v for k, v in entry.items() if k != "last_checked_at"}
        seen = slim.get("known_evaluated_dates")
        if isinstance(seen, dict):
            # WHICH dates we have read is meaningful: a date read for the
            # first time is a real change. WHEN we last read each one is not,
            # it moves on every pass exactly like last_checked_at, and
            # leaving it in here made every pass look like news and wrote
            # state.json every time.
            slim["known_evaluated_dates"] = sorted(seen)
        trimmed[key] = slim
    return json.dumps(
        {"sources": trimmed, "last_heartbeat_sent": state.get("last_heartbeat_sent")},
        sort_keys=True,
    )


def enable_dry_run() -> None:
    """Print what would be emailed instead of sending it, and never touch
    state.json.

    Exists because every change to this project used to be validated by
    letting it email the user for real -- which is how several false alerts
    got discovered in an inbox rather than in a test. Run:

        .venv/bin/python scripts/monitor.py --dry-run
    """
    def show(label):
        def send(*args, **kwargs):
            target = args[0] if args and isinstance(args[0], dict) else None
            result = args[1] if len(args) > 1 else None
            name = target.get("film_name", "?") if target else args[0] if args else "?"
            print(f"  [DRY-RUN] would send {label}: {name}")
            if result is not None and getattr(result, "showtimes", None):
                for s in result.showtimes[:12]:
                    print(f"             {s.date} {s.time} · {s.format} · {s.venue}")
                if len(result.showtimes) > 12:
                    print(f"             ... and {len(result.showtimes) - 12} more")
                for s in result.late_showtimes:
                    print(f"             also after midnight: {s.date} {s.time}")
        return send

    alert.send_ticket_alert = show("TICKET ALERT")
    alert.send_mention_alert = show("mention")
    alert.send_blocked_alert = show("BLOCKED")
    alert.send_broken_alert = show("BROKEN")
    alert.send_heartbeat = lambda rows: print("  [DRY-RUN] would send heartbeat")


def main() -> None:
    dry_run = "--dry-run" in sys.argv
    rebuild = "--rebuild-state" in sys.argv
    if dry_run:
        enable_dry_run()
        print("=== DRY RUN: nothing will be emailed, state.json will not be written ===")
    if rebuild:
        # Belt as well as braces: the rebuild path never calls the alert
        # functions, and this makes sure a mistake there cannot email
        # anything either. See rebuild_showtime_state.
        enable_dry_run()
        print("=== REBUILD: dropping showtimes that are not actually on sale ===")

    targets = load_targets()
    state = load_state()
    before = meaningful_fingerprint(state)
    all_delivered = True

    for target in targets:
        for module in modules_for(target):
            # Dates we already have showtimes for. fandango uses this to
            # decide which dates are worth spending a click on: an unseen
            # date always gets scanned, a known one only if it is near-term.
            prior = state["sources"].get(state_key(target["id"], module.SOURCE_NAME), {})
            known_dates = {s.get("date") for s in prior.get("known_showtimes", [])}
            # The shows themselves, so the source can tell it has found a
            # release and read every other date before we email about it.
            known_showtimes = {
                Showtime.from_dict(s).key() for s in prior.get("known_showtimes", [])
            }
            # When each date was last actually read, so the source can spend
            # its rotation budget on whichever has gone longest unlooked-at.
            read_times = prior.get("known_evaluated_dates", {}) or {}
            if rebuild:
                # A rebuild REPLACES state, so it has to see the whole
                # calendar: passing the usual known_dates would ration the
                # scan down to a handful of dates and then throw away every
                # showtime it did not look at. Rehearsed against the live
                # VM state, that dropped 123 of 147 and kept 24, including
                # binning Dec 23-26, which are genuinely on sale and would
                # have come back as a fresh "new showtimes" alert.
                known_dates = set()
                known_showtimes = set()
                read_times = {}
            try:
                result = module.check(
                    target, known_dates=known_dates, read_times=read_times,
                    known_showtimes=known_showtimes,
                )
            except Exception as e:
                result = SourceResult(
                    source=module.SOURCE_NAME,
                    target_id=target["id"],
                    status="parse_error",
                    error=f"unhandled exception: {e}",
                )
            # The locked count is worth a line of its own. It is the number
            # that used to be emailed as a release: on 2026-08-18 the single
            # alert of the day carried 101 showtimes nobody could buy. Seeing
            # "46 buyable, 101 locked" in the journal is how you tell "the
            # wave has not opened yet" from "the parser has gone blind".
            locked = len(result.locked_showtimes)
            summary = f"{len(result.showtimes)} showtimes"
            if locked:
                summary += f", {locked} locked (listed, not on sale)"
            print(f"[{target['id']}] {result.source}: {result.status} ({summary})")
            if rebuild:
                rebuild_showtime_state(target, result, state)
            elif not process_result(target, result, state):
                all_delivered = False

    if rebuild:
        if dry_run:
            print("dry run — rebuilt state NOT written")
        else:
            save_state(state)
            print("state rebuilt from what is on sale now — nothing emailed")
        return

    if not maybe_send_heartbeat(state):
        all_delivered = False

    if dry_run:
        print("dry run — state.json left untouched")
    elif meaningful_fingerprint(state) != before:
        save_state(state)
        print("state changed — written to disk for commit")
    else:
        print("no meaningful state change — leaving state.json untouched")

    if not all_delivered:
        # State is already saved at this point, so nothing is lost. Exit
        # non-zero purely so the run shows up as failed and GitHub emails
        # about it -- when email delivery is what's broken, the workflow's
        # own failure notification is the only channel left.
        print("one or more alerts could not be delivered — failing the run to surface it")
        sys.exit(1)


if __name__ == "__main__":
    main()
