"""One email per release, and never the same show twice.

Written from the inbox of 2026-12-18 to 12-24: 38 ticket emails, of which 35
were repeats. A 1:00am show is listed under the evening it follows. At
midnight the monitor pruned that evening as past, found the show again on the
next pass, and emailed it every 15 minutes until it started. The other three
were one release, 8:30am on Jan 11, 12 and 13, in three emails over 46 minutes
because each pass only re-reads a few dates.
"""

import sys
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "scripts" / "sources"))

import alert  # noqa: E402
import monitor  # noqa: E402
from normalize import VENUE_TZ, Showtime, SourceResult, venue_today  # noqa: E402
from sources import fandango  # noqa: E402

METREON = "AMC Metreon 16"
TARGET = {"id": "dune-part-three", "film_name": "Dune: Part Three",
          "venue": METREON, "format": "IMAX 70mm", "fandango_film_url": "u"}
KEY = "dune-part-three::fandango"


def day(n):
    return (venue_today() + timedelta(days=n)).isoformat()


def st(d, t):
    return Showtime(date=d, time=t, format="IMAX 70mm", venue=METREON, booking_url=f"https://t.example/{d}/{t}")


def scan(shows, dates):
    """A clean pass that read every date it was offered."""
    return SourceResult(source="fandango", target_id=TARGET["id"], status="ok",
                        showtimes=shows, calendar_dates=dates, evaluated_dates=dates)


@pytest.fixture
def tickets(monkeypatch):
    box = []
    monkeypatch.setattr(alert, "send_ticket_alert", lambda target, result: box.append(result))
    return box


@pytest.fixture
def heartbeats(monkeypatch):
    box = []
    monkeypatch.setattr(alert, "send_heartbeat", box.append)
    return box


def watching(shows, dates):
    """State after a first pass that recorded `shows` as the baseline."""
    state = {"sources": {}, "last_heartbeat_sent": None}
    monitor.process_result(TARGET, scan(shows, dates), state)
    return state


def pending(state):
    return [(s["date"], s["time"]) for s in state["sources"][KEY]["pending_late"]]


# --------------------------------------------------------------------------
# Never the same show twice
# --------------------------------------------------------------------------

def test_regression_a_late_show_is_not_re_announced_after_midnight(tickets, monkeypatch):
    """The night of Dec 23 to 24, replayed. Dec 23's 1:00am show was already
    known, and was emailed at 00:25, 00:41, 00:57 and 01:12."""
    clock = datetime(2026, 12, 23, 22, 0, tzinfo=VENUE_TZ)
    monkeypatch.setattr(monitor, "venue_today", lambda: venue_today(clock))
    dates = ["2026-12-23", "2026-12-24"]
    shows = [st("2026-12-23", "01:00"), st("2026-12-24", "19:00")]
    state = watching(shows, dates)
    while clock < datetime(2026, 12, 24, 1, 30, tzinfo=VENUE_TZ):
        clock += timedelta(minutes=16)
        monitor.process_result(TARGET, scan(shows, dates), state)
    assert tickets == []


def test_a_show_that_sells_out_and_comes_back_is_not_announced_again(tickets):
    dates = [day(30)]
    both, one_left = [st(day(30), "19:00"), st(day(30), "22:30")], [st(day(30), "22:30")]
    state = watching(both, dates)
    monitor.process_result(TARGET, scan(one_left, dates), state)
    monitor.process_result(TARGET, scan(both, dates), state)
    assert tickets == []


def test_a_date_already_over_is_never_announced(tickets):
    """merge_known forgets past dates, so emailing one means emailing it again
    on every pass. If the page still offers yesterday, that is not news."""
    state = watching([st(day(30), "19:00")], [day(-1), day(30)])
    for _ in range(3):
        monitor.process_result(
            TARGET, scan([st(day(-1), "22:00"), st(day(30), "19:00")], [day(-1), day(30)]), state)
    assert tickets == []


# --------------------------------------------------------------------------
# After-midnight shows ride along, they never cause an email
# --------------------------------------------------------------------------

def test_new_after_midnight_shows_alone_send_nothing(tickets):
    state = watching([st(day(30), "19:00")], [day(30)])
    monitor.process_result(TARGET, scan([st(day(30), "19:00"), st(day(30), "01:00")], [day(30)]), state)
    assert tickets == []
    assert pending(state) == [(day(30), "01:00")]


def test_waiting_late_shows_join_the_next_ticket_email_once(tickets):
    dates = [day(30), day(31)]
    seven, late = st(day(30), "19:00"), st(day(30), "01:00")
    new, new_late = st(day(31), "19:00"), st(day(31), "01:00")
    state = watching([seven], dates)
    monitor.process_result(TARGET, scan([seven, late], dates), state)
    monitor.process_result(TARGET, scan([seven, late, new, new_late], dates), state)

    assert len(tickets) == 1
    assert tickets[0].showtimes == [new]
    assert tickets[0].late_showtimes == [late, new_late]
    assert pending(state) == []


def test_a_failed_send_loses_no_late_show(tickets, monkeypatch):
    dates = [day(30), day(31)]
    seven, late, new = st(day(30), "19:00"), st(day(30), "01:00"), st(day(31), "19:00")
    state = watching([seven], dates)
    monitor.process_result(TARGET, scan([seven, late], dates), state)

    def smtp_down(target, result):
        raise OSError("smtp down")
    with monkeypatch.context() as m:
        m.setattr(alert, "send_ticket_alert", smtp_down)
        assert monitor.process_result(TARGET, scan([seven, late, new], dates), state) is False

    monitor.process_result(TARGET, scan([seven, late, new], dates), state)
    assert [r.late_showtimes for r in tickets] == [[late]]


def test_a_waiting_late_show_that_sells_out_is_dropped(tickets):
    seven, late = st(day(30), "19:00"), st(day(30), "01:00")
    state = watching([seven], [day(30)])
    monitor.process_result(TARGET, scan([seven, late], [day(30)]), state)
    monitor.process_result(TARGET, scan([seven], [day(30)]), state)
    assert pending(state) == []


def test_late_shows_still_waiting_go_out_with_the_weekly_email(tickets, heartbeats):
    seven, late = st(day(30), "19:00"), st(day(30), "01:00")
    state = watching([seven], [day(30)])
    monitor.process_result(TARGET, scan([seven, late], [day(30)]), state)
    assert monitor.maybe_send_heartbeat(state) is True
    assert heartbeats[0][0]["late"] == [late]
    assert pending(state) == []


def test_a_failed_weekly_email_keeps_the_late_shows_waiting(tickets, monkeypatch):
    def smtp_down(rows):
        raise OSError("smtp down")
    monkeypatch.setattr(alert, "send_heartbeat", smtp_down)
    seven, late = st(day(30), "19:00"), st(day(30), "01:00")
    state = watching([seven], [day(30)])
    monitor.process_result(TARGET, scan([seven, late], [day(30)]), state)
    assert monitor.maybe_send_heartbeat(state) is False
    assert pending(state) == [(day(30), "01:00")]


# --------------------------------------------------------------------------
# One release, one email
# --------------------------------------------------------------------------

class FakeFandango:
    """The film page, reduced to a calendar and what each date sells."""

    def __init__(self, on_sale):
        self.on_sale, self.current, self.clicked = on_sale, None, []

    def locator(self, _selector):
        return self

    def count(self):
        return len(self.on_sale)

    def nth(self, i):
        d = date.fromisoformat(list(self.on_sale)[i])
        label = f"{d:%A}, {d:%B} {d.day}".upper()
        return type("Button", (), {"inner_text": staticmethod(lambda: label)})

    def wait_for_load_state(self, *a, **k):
        pass

    def wait_for_timeout(self, _ms):
        pass

    def evaluate(self, _js):
        return [{"theater": METREON, "groups": [{
            "amenities": "IMAX 70MM Film",
            "showtimes": [{"label": t, "available": True,
                           "href": f"https://t.example/?sdate={self.current}%2B{t}"}
                          for t in self.on_sale[self.current]],
        }]}]


@pytest.fixture
def run_check(monkeypatch):
    def run(on_sale, known):
        page = FakeFandango(on_sale)

        @contextmanager
        def opened():
            yield page

        def click(_page, d, _today):
            page.current = d
            page.clicked.append(d)
            return True
        monkeypatch.setattr(fandango, "polite_page", opened)
        monkeypatch.setattr(fandango, "goto_and_classify", lambda *a: ("ok", None))
        monkeypatch.setattr(fandango, "_dismiss_cookie_banner", lambda p: None)
        monkeypatch.setattr(fandango, "_ensure_metro", lambda *a: True)
        monkeypatch.setattr(fandango, "_click_date", click)
        monkeypatch.setattr(fandango, "_rendered_showtime_dates", lambda p: [p.current])
        # Read in calendar order, so the rotation picks the earliest of the rest.
        read_times = {d: f"2026-12-22T00:00:{i:02d}+00:00" for i, d in enumerate(on_sale)}
        result = fandango.check(
            TARGET, known_dates={d for d, _ in known}, read_times=read_times,
            known_showtimes={(d, t, "IMAX 70mm", METREON) for d, t in known})
        return result, page.clicked
    return run


DATES = [day(n) for n in range(1, 21)]
KNOWN = {(d, "19:00") for d in DATES}


def test_a_quiet_pass_still_rations_its_clicks(run_check):
    _, clicked = run_check({d: ["19:00"] for d in DATES}, KNOWN)
    assert len(clicked) == fandango.NEAR_TERM_RESCAN + fandango.STALE_ROTATION


def test_finding_something_new_reads_every_other_date_in_the_same_pass(run_check):
    """Dec 22: 8:30am appeared on Jan 11, 12 and 13. The rotation met one of
    them per pass, hence three emails."""
    on_sale = {d: ["19:00"] for d in DATES}
    added = [DATES[9], DATES[14], DATES[19]]     # only the first is in the rotation
    for d in added:
        on_sale[d] = ["08:30", "19:00"]
    result, clicked = run_check(on_sale, KNOWN)
    assert [s.date for s in result.showtimes if s.time == "08:30"] == added
    assert sorted(clicked) == DATES, "each date read once, none twice"
    assert sorted(result.evaluated_dates) == DATES


def test_a_new_late_show_does_not_trigger_the_full_read():
    """It sends no email, so there is nothing to complete."""
    late = [st(DATES[0], "01:00")]
    assert fandango.follow_up_dates(DATES, DATES[:10], late, known_showtimes=set()) == []
