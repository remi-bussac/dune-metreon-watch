"""Tests for what the emails SAY, as opposed to when they are sent.

The render_* functions are pure: no SMTP, no environment. These pin the
parts that matter if the HTML is ever restyled: every booking link survives,
page text cannot inject markup, the plain-text part that Gmail searches and
old filters rely on keeps its shape, and the message really is
multipart/alternative.

To look at the result rather than assert on it:
    .venv/bin/python scripts/preview_emails.py /tmp/emails
"""

import sys
from datetime import date
from html import escape
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "scripts" / "sources"))

import alert  # noqa: E402
from normalize import Showtime, SourceResult  # noqa: E402

TARGET = {"id": "dune-part-three", "film_name": "Dune: Part Three",
          "venue": "AMC Metreon 16", "format": "IMAX 70mm"}


def show(d, t, url=None):
    return Showtime(date=d, time=t, format="IMAX 70mm", venue="AMC Metreon 16",
                    booking_url=url or f"https://tickets.example/{d}/{t}?a=1&b=2")


def ticket(shows, source="fandango"):
    return SourceResult(source=source, target_id="dune-part-three", status="ok",
                        kind="showtime", showtimes=shows,
                        checked_at="2026-12-10T04:59:28+00:00")


SEARCH_WORDS = ("TICKETS", "MONITOR BROKEN", "BLOCKED", "Monitor heartbeat")


def test_ticket_subject_keeps_its_search_word():
    """Inbox searches key on the leading word of each subject (SEARCH_WORDS)."""
    email = alert.render_ticket_alert(TARGET, ticket([show("2027-01-15", "19:00")]))
    assert email.subject == "🎟️ TICKETS: Dune: Part Three 70mm at AMC Metreon 16 · fandango"


def test_ticket_links_every_showtime_and_keeps_the_text_part():
    shows = [show("2027-01-16", "14:30"), show("2027-01-15", "19:00"), show("2027-01-15", "11:00")]
    email = alert.render_ticket_alert(TARGET, ticket(shows))
    for s in shows:
        assert f'href="{escape(s.booking_url, quote=True)}"' in email.html
        assert f"  - {s.date} {s.time} · IMAX 70mm · AMC Metreon 16" in email.text
    # The big button goes to the first showtime the source reported.
    assert shows[0].booking_url in email.text.splitlines()[3]
    # Dates are grouped in calendar order, times in order within a date.
    assert email.html.index("Fri, Jan 15") < email.html.index("Sat, Jan 16")
    assert email.html.index(">11:00<") < email.html.index(">19:00<")


def test_ticket_with_a_huge_wave_stays_under_gmail_clipping():
    """Gmail hides everything past ~100 KB of HTML behind 'Message clipped'.
    A wave bigger than the Aug 18 one (46 buyable) must still fit."""
    long_url = "https://tickets.fandango.com/transaction/ticketing/mobile/jump.aspx?" + "x" * 230
    shows = [show(f"2027-01-{d:02d}", f"{h:02d}:00", long_url)
             for d in range(1, 29) for h in (10, 13, 16, 19, 22)]
    email = alert.render_ticket_alert(TARGET, ticket(shows))
    assert len(shows) == 140
    assert len(email.html.encode()) < 90_000


def test_page_text_cannot_inject_markup():
    evil = dict(TARGET, film_name="<script>x</script>", venue='"><img src=x>')
    email = alert.render_ticket_alert(
        evil, ticket([show("2027-01-15", "19:00", 'https://x/"onmouseover="y')]))
    assert "<script>x</script>" not in email.html
    assert '"><img' not in email.html
    assert '"onmouseover=' not in email.html


def test_message_is_multipart_alternative_with_a_display_name():
    email = alert.render_ticket_alert(TARGET, ticket([show("2027-01-15", "19:00")]))
    msg = alert.build_message(email, "sender@example.com", "me@example.com")
    assert msg.get_content_type() == "multipart/alternative"
    parts = [p.get_content_type() for p in msg.iter_parts()]
    assert parts == ["text/plain", "text/html"]
    assert msg["From"] == "70mm Watcher <sender@example.com>"
    assert msg["Subject"] == email.subject


def test_fault_alert_subjects_keep_their_search_words():
    assert alert.render_broken_alert("fandango", "the-odyssey", 3, "boom").subject == (
        "⚠️ MONITOR BROKEN: fandango (the-odyssey)")
    assert alert.render_blocked_alert("fandango", "the-odyssey", "403", 4).subject == (
        "🚫 BLOCKED: fandango (the-odyssey), 4 runs in a row")


def test_fault_alerts_say_plainly_they_are_not_ticket_alerts():
    broken = alert.render_broken_alert("fandango", "the-odyssey", 3, "<b>raw</b>")
    assert "does NOT mean tickets are on sale" in broken.text
    assert "not a ticket alert" in broken.html
    assert "&lt;b&gt;raw&lt;/b&gt;" in broken.html


ROWS = [
    {"key": "dune-part-three::fandango", "target_id": "dune-part-three", "source": "fandango",
     "film": "Dune: Part Three", "venue": "AMC Metreon 16", "status": "ok",
     "last_checked": "2026-12-08T22:27:40+00:00", "error": None, "disabled": False,
     "showtimes": 147, "first_date": "2026-12-18", "last_date": "2027-01-14"},
    {"key": "dune-part-three::reddit_rss", "target_id": "dune-part-three", "source": "reddit_rss",
     "film": "Dune: Part Three", "venue": "AMC Metreon 16", "status": "blocked",
     "last_checked": "2026-11-19T00:00:00+00:00", "error": "429", "disabled": True,
     "showtimes": 0, "first_date": None, "last_date": None},
]


def test_heartbeat_text_keeps_its_old_lines():
    email = alert.render_heartbeat(ROWS, today=date(2026, 12, 8))
    assert email.subject == "✅ Monitor heartbeat: alive, nothing missed"
    assert "  dune-part-three::fandango: ok (last checked 2026-12-08T22:27:40+00:00)" in email.text
    assert "  dune-part-three::reddit_rss: disabled, not polled (last status blocked)" in email.text


def test_heartbeat_html_shows_the_calendar_reach_and_ignores_disabled_sources():
    email = alert.render_heartbeat(ROWS, today=date(2026, 12, 8))
    assert "Alive, the check is OK" in email.html
    assert "147 showtimes seen on sale" in email.html
    assert "Thu, Jan 14" in email.html
    assert "1/1" in email.html  # the disabled Reddit row is not counted as a failing check
    assert "Not polled" in email.html


def test_heartbeat_flags_a_failing_check():
    rows = [dict(ROWS[0], status="parse_error", error="no cards")]
    email = alert.render_heartbeat(rows, today=date(2026, 12, 8))
    assert "1 of 1 checks need a look" in email.html
    assert "no cards" in email.html


def test_moments_are_shown_in_cinema_time():
    assert alert.fmt_moment("2026-12-10T04:59:28+00:00") == "Wed, Dec 9, 8:59 PM PST"
    assert alert.fmt_moment("2026-08-11T20:10:00+00:00") == "Tue, Aug 11, 1:10 PM PDT"
    assert alert.fmt_moment(None) == "never"
    assert alert.fmt_date("2027-01-14") == "Thu, Jan 14"


def test_no_em_dash_in_any_email():
    """Owner's writing rule (AGENTS.md): no em dash, anywhere."""
    shows = [show("2027-01-15", "19:00")]
    emails = [
        alert.render_ticket_alert(TARGET, ticket(shows)),
        alert.render_mention_alert(TARGET, ticket(shows, "reddit_rss")),
        alert.render_broken_alert("fandango", "x", 3, "e"),
        alert.render_blocked_alert("fandango", "x", "e", 3),
        alert.render_heartbeat(ROWS, today=date(2026, 12, 8)),
    ]
    for email in emails:
        assert any(word in email.subject for word in SEARCH_WORDS) or "Leading indicator" in email.subject
        for part in (email.subject, email.text, email.html):
            assert "\u2014" not in part and " \u2013 " not in part
