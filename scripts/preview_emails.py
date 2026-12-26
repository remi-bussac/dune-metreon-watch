"""Render every email the monitor can send, without sending anything.

    .venv/bin/python scripts/preview_emails.py OUT_DIR
    .venv/bin/python scripts/preview_emails.py OUT_DIR --send ticket,heartbeat

Writes one .html file per shape (ticket, mention, broken, blocked, heartbeat)
into OUT_DIR, to open in a browser. The heartbeat is built from the real
state/state.json, so on the VM it shows live data; the ticket alert reuses
real showtimes from state when there are some, so its links work.

--send emails the named shapes through the same SMTP path as the monitor
(same GMAIL_* variables), each subject prefixed with "[TEST] " so a preview
can never pass for a real alert or heartbeat. It does not touch state.json.
"""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "scripts" / "sources"))

import alert  # noqa: E402
import monitor  # noqa: E402
from normalize import Showtime, SourceResult, state_key  # noqa: E402


def sample_ticket(targets: dict, state: dict) -> alert.Email:
    target = targets.get("dune-part-three") or next(iter(targets.values()))
    entry = state["sources"].get(state_key(target["id"], "fandango"), {})
    known = [Showtime.from_dict(d) for d in entry.get("known_showtimes", [])]
    late = [s for s in known if s.after_midnight][-2:] or [
        Showtime(date=d, time="01:00", format=target["format"], venue=target["venue"],
                 booking_url=target.get("fandango_film_url", "https://www.fandango.com/"))
        for d in ("2027-01-15", "2027-01-16")
    ]
    known = [s for s in known if not s.after_midnight]
    if known:
        last_dates = sorted({s.date for s in known})[-2:]
        shows = [s for s in known if s.date in last_dates]
    else:
        url = target.get("fandango_film_url", "https://www.fandango.com/")
        shows = [
            Showtime(date=d, time=t, format=target["format"], venue=target["venue"], booking_url=url)
            for d in ("2027-01-15", "2027-01-16") for t in ("11:00", "14:30", "18:10", "21:40")
        ]
    result = SourceResult(source="fandango", target_id=target["id"], status="ok",
                          kind="showtime", showtimes=shows, late_showtimes=late)
    return alert.render_ticket_alert(target, result)


def sample_mention(targets: dict) -> alert.Email:
    target = targets.get("dune-part-three") or next(iter(targets.values()))
    shows = [Showtime(date="2026-08-11", time="16:15",
                      format="reddit-mention:Dune: Part Three IMAX 70mm tickets go on sale Aug 18",
                      venue="r/dune", booking_url="https://www.reddit.com/r/dune/")]
    result = SourceResult(source="reddit_rss", target_id=target["id"], status="ok",
                          kind="mention", showtimes=shows)
    return alert.render_mention_alert(target, result)


def build_all() -> dict[str, alert.Email]:
    targets = {t["id"]: t for t in json.loads(monitor.TARGETS_PATH.read_text())}
    state = monitor.load_state()
    return {
        "ticket": sample_ticket(targets, state),
        "mention": sample_mention(targets),
        "broken": alert.render_broken_alert(
            "fandango", "dune-part-three", 3,
            "no theater cards found for 2026-12-27 (page layout changed?)"),
        "blocked": alert.render_blocked_alert(
            "fandango", "dune-part-three", "HTTP 403, blocked or challenge interstitial", 3),
        "heartbeat": alert.render_heartbeat(monitor.build_heartbeat_rows(state)),
    }


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        sys.exit(__doc__)
    out = Path(args[0])
    out.mkdir(parents=True, exist_ok=True)
    emails = build_all()
    for name, email in emails.items():
        path = out / f"{name}.html"
        path.write_text(email.html)
        print(f"{name:9} {path}  ({len(email.html.encode()) // 1024} KB)  {email.subject}")

    if "--send" in sys.argv:
        idx = sys.argv.index("--send")
        wanted = sys.argv[idx + 1].split(",") if idx + 1 < len(sys.argv) else []
        for name in wanted:
            email = emails[name]
            alert.send(replace(email, subject=f"[TEST] {email.subject}"))
            print(f"sent [TEST] {name}")


if __name__ == "__main__":
    main()
