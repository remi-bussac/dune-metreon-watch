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

import pytest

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


@pytest.mark.parametrize("shows, subject", [
    ([("2027-01-11", "08:30")], "🎟️ TICKETS: Dune 70mm, Mon Jan 11 8:30am"),
    ([("2027-01-11", "12:00"), ("2027-01-11", "08:30")],
     "🎟️ TICKETS: Dune 70mm, Mon Jan 11 8:30am (+1 time)"),
    ([("2027-01-13", "08:30"), ("2027-01-11", "08:30"), ("2027-01-12", "08:30"), ("2027-01-12", "12:00")],
     "🎟️ TICKETS: Dune 70mm, Mon Jan 11 8:30am (+2 dates)"),
])
def test_ticket_subject_says_which_show(shows, subject):
    """Every subject used to be identical, so Gmail threaded a real release
    under a pile of older alerts. The leading word stays: inbox searches key
    on it (SEARCH_WORDS)."""
    target = dict(TARGET, short_name="Dune")
    assert alert.render_ticket_alert(target, ticket([show(*s) for s in shows])).subject == subject


def test_ticket_subject_without_a_short_name_uses_the_full_one():
    email = alert.render_ticket_alert(TARGET, ticket([show("2027-01-11", "08:30")]))
    assert email.subject == "🎟️ TICKETS: Dune: Part Three 70mm, Mon Jan 11 8:30am"


def test_the_watched_target_has_a_short_name():
    import monitor
    assert [t["short_name"] for t in monitor.load_targets()] == ["Dune"]


def test_late_shows_are_one_line_under_the_ticket_email():
    """They are listed under the evening they follow, and say so: 1:00am on
    the night of Jan 13 is Jan 14 on the clock."""
    late = [show("2027-01-13", "02:30"), show("2027-01-13", "01:00"), show("2027-01-14", "01:00")]
    result = ticket([show("2027-01-13", "19:00")])
    result.late_showtimes = late
    email = alert.render_ticket_alert(TARGET, result)
    assert ("Also new after midnight: night of Wed, Jan 13 at 1:00am, 2:30am; "
            "night of Thu, Jan 14 at 1:00am") in email.text
    assert "night of Wed, Jan 13" in email.html
    assert email.html.index(">7:00pm<") < email.html.index("Also new after midnight")
    for s in late:
        assert f'href="{escape(s.booking_url, quote=True)}"' in email.html
    assert "1 new showtime " in email.html, "late shows are not counted in the headline"


def test_no_late_shows_no_late_line():
    email = alert.render_ticket_alert(TARGET, ticket([show("2027-01-13", "19:00")]))
    assert "after midnight" not in email.text + email.html


def test_heartbeat_lists_the_late_shows_that_were_waiting():
    rows = [dict(ROWS[0], late=[show("2027-01-13", "01:00")]), ROWS[1]]
    email = alert.render_heartbeat(rows, today=date(2026, 12, 8))
    assert "New after midnight this week: night of Wed, Jan 13 at 1:00am" in email.text
    assert "New after midnight this week" in email.html
    assert "after midnight" not in alert.render_heartbeat(ROWS, today=date(2026, 12, 8)).html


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
    assert email.html.index(">11:00am<") < email.html.index(">7:00pm<")
    # Not an AMC target in config terms (no amc_film_url): no AMC links at all.
    assert "amctheatres.com" not in email.html


AMC_TARGET = dict(
    TARGET,
    amc_film_url="https://www.amctheatres.com/movies/dune-part-three-77032",
    amc_theatre_url="https://www.amctheatres.com/movie-theatres/san-francisco/amc-metreon-16",
)


def test_amc_venue_books_on_amc_by_day_and_keeps_fandango_per_time():
    """The owner books on AMC. Its per-showtime seat page needs an id only AMC
    knows (and AMC blocks the VM), so AMC gets the day, Fandango the time."""
    shows = [show("2027-01-03", "09:00"), show("2027-01-02", "07:30"), show("2027-01-02", "01:00")]
    email = alert.render_ticket_alert(AMC_TARGET, ticket(shows))
    day = "https://www.amctheatres.com/movies/dune-part-three-77032/showtimes?date="
    # The main button opens the FIRST date on AMC, whatever order the source used.
    above_the_list = email.html.split("Showtimes found")[0]
    assert f'href="{day}2027-01-02"' in above_the_list
    assert f'href="{day}2027-01-03"' not in above_the_list
    assert "Book on AMC" in email.html
    for d in ("2027-01-02", "2027-01-03"):
        assert f'href="{day}{d}"' in email.html
        assert f"  {d}: {day}{d}" in email.text
    for s in shows:
        assert f'href="{escape(s.booking_url, quote=True)}"' in email.html
    # Fallback for a browser with no AMC theatre selected.
    assert "amc-metreon-16/showtimes?date=2027-01-02" in email.html


def test_a_show_after_midnight_closes_its_day():
    """Fandango and AMC list a 1:00am show under the date it follows. Sorting
    by clock time put it first, above the 7:30am show of the same day."""
    shows = [show("2027-01-02", "01:00"), show("2027-01-02", "23:00"), show("2027-01-02", "07:30")]
    html = alert.render_ticket_alert(AMC_TARGET, ticket(shows)).html
    assert html.index(">7:30am<") < html.index(">11:00pm<") < html.index(">1:00am<")


def test_ticket_with_a_huge_wave_stays_under_gmail_clipping():
    """Gmail hides everything past ~100 KB of HTML behind 'Message clipped'.
    A wave bigger than the Aug 18 one (46 buyable) must still fit."""
    long_url = "https://tickets.fandango.com/transaction/ticketing/mobile/jump.aspx?" + "x" * 230
    shows = [show(f"2027-01-{d:02d}", f"{h:02d}:00", long_url)
             for d in range(1, 29) for h in (10, 13, 16, 19, 22)]
    email = alert.render_ticket_alert(AMC_TARGET, ticket(shows))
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


def test_heartbeat_leaves_out_targets_that_are_switched_off():
    """A target set to active: false keeps its state, frozen at the last pass
    that read it. Reported as a check it would say "ok" for ever, about
    something nobody is looking at."""
    import monitor
    entry = {"last_status": "ok", "known_showtimes": []}
    rows = monitor.build_heartbeat_rows({"sources": {
        "dune-part-three::fandango": entry,
        "dune-part-three-dublin::fandango": entry,
        "the-odyssey::fandango": entry,
    }})
    assert [r["target_id"] for r in rows] == ["dune-part-three"]


def test_heartbeat_says_which_version_the_server_runs():
    """The only way to see from the inbox that a push really went live."""
    email = alert.render_heartbeat(ROWS, today=date(2026, 12, 8), version="c9569a4d00")
    assert "Version c9569a4" in email.text and "Version c9569a4" in email.html
    assert "Version" not in alert.render_heartbeat(ROWS, today=date(2026, 12, 8)).text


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
    assert alert.fmt_time("14:30") == "2:30pm"
    assert alert.fmt_time("00:15") == "12:15am"
    assert alert.fmt_time("12:00") == "12:00pm"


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
