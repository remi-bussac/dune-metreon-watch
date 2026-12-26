"""Gmail SMTP alerting. Distinct email shapes so the user can never mistake
one for another at a glance: a ticket alert (act now), a leading-indicator
mention (heads up), a broken-monitor alert (fix me), a blocked alert (keep an
eye on it), and a weekly heartbeat (silence would otherwise be ambiguous).

Every email goes out as multipart/alternative: an HTML card for reading in
Gmail, and the plain text it always had as the fallback part. Each shape is
built by a render_* function that returns an Email and touches neither the
network nor the environment, so tests and scripts/preview_emails.py can look
at exactly what would be sent without sending it.

The HTML is table-based with inline styles because that is what mail clients
render reliably: no <style> block, no web fonts, no images.

Credentials come from environment variables (a local .env-style export, the
VM's credentials file) -- never hardcoded, never logged.
"""

from __future__ import annotations

import os
import smtplib
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.message import EmailMessage
from email.utils import formataddr
from html import escape
from pathlib import Path

from normalize import VENUE_TZ, SourceResult
from self_update import installed_version

# Shown in the inbox instead of the bare sending address.
SENDER_NAME = "70mm Watcher"

# Above this many showtimes in one alert, the time chips stop being links of
# their own (each date still links to its first showtime). Every Fandango
# booking URL is ~250 characters, and Gmail clips an HTML body past ~100 KB
# behind a "[Message clipped]" link. The Aug 18 wave would have been 46.
LINK_EACH_TIME_UP_TO = 60


@dataclass(frozen=True)
class Email:
    subject: str
    text: str
    html: str


# --------------------------------------------------------------------------
# Sending
# --------------------------------------------------------------------------

def build_message(email: Email, from_addr: str, to_addr: str) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = email.subject
    msg["From"] = formataddr((SENDER_NAME, from_addr))
    msg["To"] = to_addr
    msg.set_content(email.text)
    msg.add_alternative(email.html, subtype="html")
    return msg


def send(email: Email) -> None:
    gmail_address = os.environ["GMAIL_ADDRESS"].strip()
    # Google displays app passwords as four space-separated groups ("abcd efgh
    # ijkl mnop"). Pasting that verbatim is the obvious thing to do and gets a
    # completely unhelpful "535 Username and Password not accepted" from SMTP,
    # which reads like a wrong password rather than a formatting problem.
    # Strip all whitespace so either form works.
    app_password = "".join(os.environ["GMAIL_APP_PASSWORD"].split())
    to_addr = os.environ["ALERT_EMAIL_TO"].strip()

    msg = build_message(email, gmail_address, to_addr)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(gmail_address, app_password)
        server.send_message(msg, from_addr=gmail_address, to_addrs=[to_addr])


def send_ticket_alert(target: dict, result: SourceResult) -> None:
    send(render_ticket_alert(target, result))


def send_mention_alert(target: dict, result: SourceResult) -> None:
    send(render_mention_alert(target, result))


def send_broken_alert(source_name: str, target_id: str, consecutive_failures: int, error: str | None) -> None:
    send(render_broken_alert(source_name, target_id, consecutive_failures, error))


def send_blocked_alert(
    source_name: str, target_id: str, error: str | None, consecutive: int = 1
) -> None:
    send(render_blocked_alert(source_name, target_id, error, consecutive))


def send_heartbeat(rows: list[dict]) -> None:
    repo = Path(__file__).resolve().parent.parent
    send(render_heartbeat(rows, version=installed_version(repo)))


# --------------------------------------------------------------------------
# Formatting helpers
# --------------------------------------------------------------------------

def _e(value) -> str:
    return escape(str(value), quote=True)


def fmt_date(iso: str) -> str:
    """'2026-12-27' -> 'Sun, Dec 27'. Unparseable input comes back as is."""
    try:
        d = date.fromisoformat(iso)
    except (TypeError, ValueError):
        return str(iso)
    return f"{d:%a}, {d:%b} {d.day}"


def fmt_moment(iso: str | None) -> str:
    """A stored UTC timestamp -> 'Wed, Dec 9, 8:59 PM PST', cinema time."""
    if not iso:
        return "never"
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return str(iso)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(VENUE_TZ)
    hour = local.hour % 12 or 12
    half = "AM" if local.hour < 12 else "PM"
    return f"{local:%a}, {local:%b} {local.day}, {hour}:{local.minute:02d} {half} {local.tzname()}"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _late_nights(shows: list, render=lambda st: fmt_time(st.time)) -> str:
    """'night of Wed, Jan 13 at 1:00am, 2:30am; night of Thu, Jan 14 at 1:00am'.
    "Night of" because a 1:00am show is listed under the evening it follows:
    Jan 13's runs on Jan 14 by the clock."""
    nights: dict[str, list[str]] = {}
    for st in sorted(shows, key=_show_order):
        nights.setdefault(st.date, []).append(render(st))
    return "; ".join(f"night of {fmt_date(d)} at {', '.join(times)}" for d, times in nights.items())


def _late_line(label: str, shows: list, accent: str, link: bool) -> str:
    """The after-midnight shows as one quiet HTML line, no chips or tiles."""
    def render(st) -> str:
        time = _e(fmt_time(st.time))
        if not link:
            return time
        return (f'<a href="{_e(st.booking_url)}" style="color:{accent};'
                f'text-decoration:underline">{time}</a>')
    return _paragraph(f"<b>{_e(label)}:</b> {_late_nights(shows, render)}.",
                      size=13, color=MUTED, top=16)


# --------------------------------------------------------------------------
# HTML building blocks (same card as the other routine emails: grey page,
# white 600px card, coloured header band, stat tiles, small caps labels)
# --------------------------------------------------------------------------

FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
MONO = "ui-monospace,SFMono-Regular,Menlo,Consolas,monospace"
INK = "#1c1f23"
MUTED = "#6b7280"
TABLE = 'width="100%" cellpadding="0" cellspacing="0" border="0"'

# Header band, kicker text, accent (buttons, links, chips), soft accent fill.
THEMES = {
    "ticket": ("#7F1D1D", "#FECACA", "#B91C1C", "#FEF2F2"),
    "mention": ("#312E81", "#C7D2FE", "#4338CA", "#EEF2FF"),
    "broken": ("#78350F", "#FDE68A", "#B45309", "#FEF3C7"),
    "blocked": ("#1F2937", "#CBD5E1", "#475569", "#F1F5F9"),
    "heartbeat": ("#0B3B3A", "#99F6E4", "#0F766E", "#EEF7F5"),
    "heartbeat_warn": ("#78350F", "#FDE68A", "#B45309", "#FEF3C7"),
}


def _page(theme: str, *, preheader: str, kicker: str, title: str,
          subtitle: str = "", rows: list[str]) -> str:
    band, kicker_color, _, _ = THEMES[theme]
    sub = (
        f'<div style="font-size:14px;line-height:20px;color:#ffffff;opacity:.85;'
        f'margin-top:4px">{subtitle}</div>' if subtitle else ""
    )
    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"></head>'
        '<body style="margin:0;padding:0;background:#F3F4F1">'
        # Preheader: what Gmail shows as the preview line in the inbox list.
        f'<div style="display:none;max-height:0;overflow:hidden;mso-hide:all">{_e(preheader)}</div>'
        f'<table {TABLE} bgcolor="#F3F4F1"><tr><td align="center" style="padding:24px 12px">'
        f'<table {TABLE} bgcolor="#FFFFFF" align="center" style="max-width:600px;'
        f'border-radius:14px;font-family:{FONT};color:{INK}">'
        f'<tr><td bgcolor="{band}" style="border-radius:14px 14px 0 0;padding:18px 22px">'
        f'<div style="font-size:12px;letter-spacing:1px;text-transform:uppercase;'
        f'color:{kicker_color};font-weight:700">{kicker}</div>'
        f'<div style="font-size:20px;line-height:26px;font-weight:700;color:#ffffff;'
        f'margin-top:4px">{title}</div>{sub}</td></tr>'
        + "".join(rows)
        + '<tr><td style="padding:0 0 10px"></td></tr>'
        "</table></td></tr></table></body></html>"
    )


def _tiles(tiles: list[tuple[str, str, str, str]]) -> str:
    """tiles: (value, label_html, fill, value colour)."""
    width = f"{100 // len(tiles)}%"
    cells = "".join(
        f'<td width="{width}" valign="top" style="padding:0 4px">'
        f'<table {TABLE} bgcolor="{fill}" style="border-radius:12px"><tr>'
        f'<td align="center" style="padding:14px 6px">'
        f'<div style="font-size:30px;line-height:36px;font-weight:800;color:{color}">{_e(value)}</div>'
        # Fixed height so one- and two-line labels keep the tiles level.
        f'<div style="font-size:12px;line-height:16px;height:32px;color:{MUTED};margin-top:4px">{label}</div>'
        "</td></tr></table></td>"
        for value, label, fill, color in tiles
    )
    return f'<tr><td style="padding:18px 18px 4px"><table {TABLE}><tr>{cells}</tr></table></td></tr>'


def _label(text: str) -> str:
    return (
        f'<tr><td style="padding:18px 22px 0;font-size:12px;font-weight:700;'
        f'text-transform:uppercase;letter-spacing:.8px;color:{MUTED}">{_e(text)}</td></tr>'
    )


def _button(url: str, label: str, color: str) -> str:
    return (
        f'<tr><td style="padding:18px 22px 0"><table cellpadding="0" cellspacing="0" border="0">'
        f'<tr><td bgcolor="{color}" style="border-radius:10px">'
        f'<a href="{_e(url)}" style="display:inline-block;padding:13px 22px;font-size:16px;'
        f'font-weight:700;color:#ffffff;text-decoration:none;border-radius:10px">{_e(label)}</a>'
        "</td></tr></table></td></tr>"
    )


def _paragraph(html_text: str, size: int = 14, color: str = INK, top: int = 12) -> str:
    return (
        f'<tr><td style="padding:{top}px 22px 0;font-size:{size}px;line-height:{size + 6}px;'
        f'color:{color}">{html_text}</td></tr>'
    )


def _notes(items: list[str], dot: str) -> str:
    """Bulleted 'worth knowing' lines; items are already-escaped HTML."""
    rows = "".join(
        f'<tr><td width="18" valign="top" style="padding:7px 0 0;font-size:10px;color:{dot}">&#9679;</td>'
        f'<td style="padding:4px 0 0;font-size:14px;line-height:20px">{item}</td></tr>'
        for item in items
    )
    return f'<tr><td style="padding:14px 22px 0"><table {TABLE}>{rows}</table></td></tr>'


def _code(text: str) -> str:
    return (
        f'<tr><td style="padding:8px 22px 0"><div style="background:#F3F4F6;border-radius:8px;'
        f'padding:10px 12px;font-family:{MONO};font-size:12px;line-height:18px;color:{INK};'
        f'word-break:break-word">{_e(text)}</div></td></tr>'
    )


def _footer(text: str) -> str:
    return _paragraph(_e(text), size=12, color=MUTED, top=18)


def _pill(text: str, fill: str, color: str) -> str:
    return (
        f'<span style="display:inline-block;padding:2px 9px;border-radius:999px;background:{fill};'
        f'color:{color};font-size:12px;font-weight:700">{_e(text)}</span>'
    )


# --------------------------------------------------------------------------
# Ticket alert: act now
# --------------------------------------------------------------------------

def amc_day_url(target: dict, iso_date: str) -> str | None:
    """AMC's page for this film on one day, or None for a non-AMC venue.

    Built from the config, never fetched: AMC's Cloudflare refuses the VM
    (403 "you have been blocked", checked 2026-12-10), so the per-showtime
    seat page (/showtimes/<id>/seats) is out of reach, its id exists only on
    AMC. This page lists the film at the theatre selected in the visitor's
    AMC account or browser."""
    base = target.get("amc_film_url")
    return f"{base.rstrip('/')}/showtimes?date={iso_date}" if base else None


def amc_theatre_day_url(target: dict, iso_date: str) -> str | None:
    """The theatre's own page for one day: always the right theatre, but every
    film. The fallback for a browser with no AMC theatre selected, where the
    film page asks to pick one instead of listing showtimes."""
    base = target.get("amc_theatre_url")
    return f"{base.rstrip('/')}/showtimes?date={iso_date}" if base else None


def _ticket_subject(target: dict, shows: list) -> str:
    """'🎟️ TICKETS: Dune 70mm, Mon Jan 11 8:30am (+2 dates)'. Naming the show
    keeps Gmail from threading a new release under older alerts, which is what
    happened while every subject was the same. `shows` is in show order."""
    subject = f"🎟️ TICKETS: {target.get('short_name') or target['film_name']} 70mm"
    if not shows:
        return subject
    subject += f", {fmt_date(shows[0].date).replace(',', '')} {fmt_time(shows[0].time)}"
    more_dates = len({s.date for s in shows}) - 1
    if more_dates:
        return f"{subject} (+{_plural(more_dates, 'date')})"
    return f"{subject} (+{_plural(len(shows) - 1, 'time')})" if len(shows) > 1 else subject


def render_ticket_alert(target: dict, result: SourceResult) -> Email:
    """At an AMC venue: the main button and one button per day open that day
    on AMC (where the owner books), and each time opens that exact showtime on
    Fandango, one click from the seat map. Elsewhere everything is Fandango."""
    film, venue, fmt = target["film_name"], target["venue"], target["format"]
    shows = sorted(result.showtimes, key=_show_order)
    late = result.late_showtimes
    subject = _ticket_subject(target, shows)
    first_url = result.showtimes[0].booking_url if result.showtimes else None

    by_date: dict[str, list] = {}
    for st in shows:
        by_date.setdefault(st.date, []).append(st)
    dates = list(by_date)
    amc_first = amc_day_url(target, dates[0]) if dates else None

    lines = [
        f"New {fmt} showtime(s) detected for {film} at {venue}, via {result.source}.",
        "",
        "GO NOW, this can sell out in minutes:",
        first_url or "(no URL captured)",
    ]
    if amc_first:
        lines += ["", "On AMC, day by day:"]
        lines += [f"  {d}: {amc_day_url(target, d)}" for d in dates]
    lines += ["", "Showtimes found:"]
    for st in result.showtimes:
        lines.append(f"  - {st.date} {st.time} · {st.format} · {st.venue}")
    if late:
        lines += ["", f"Also new after midnight: {_late_nights(late)}."]
    lines += ["", f"Detected at {result.checked_at}."]

    _, _, accent, soft = THEMES["ticket"]
    tiles = [(str(len(shows)), "new showtimes" if len(shows) != 1 else "new showtime", soft, accent)]
    if dates:
        first = date.fromisoformat(dates[0]) if _is_iso(dates[0]) else None
        day_label = f"{first:%a} · first date" if first else "first date"
        if len(dates) > 1:
            day_label += f"<br>+{_plural(len(dates) - 1, 'more date')}"
        value = f"{first:%b} {first.day}" if first else dates[0]
        tiles.append((value, day_label, "#F3F4F6", "#4b5563"))

    when = fmt_date(dates[0]) if len(dates) == 1 else (
        f"{len(dates)} dates from {fmt_date(dates[0])}" if dates else "no dates"
    )
    preheader = f"{_plural(len(shows), 'new showtime')} at {venue}, {when}. Book before it sells out."

    rows = [_tiles(tiles)]
    if amc_first:
        rows.append(_button(amc_first, "Book on AMC →", accent))
        rows.append(_paragraph(
            "This can sell out in minutes. AMC opens the day. A time opens that exact "
            "showtime on Fandango.", size=13, color=MUTED,
        ))
        fallback = amc_theatre_day_url(target, dates[0])
        if fallback:
            rows.append(_paragraph(
                f'If AMC asks you to pick a theatre: <a href="{_e(fallback)}" style="color:{accent};'
                f'text-decoration:underline">{_e(venue)} page for that day</a> '
                f"(lists every film, {_e(film)} included).",
                size=12, color=MUTED, top=8,
            ))
    else:
        if first_url:
            rows.append(_button(first_url, f"Book on {_source_label(result.source)} →", accent))
        rows.append(_paragraph(
            "This can sell out in minutes. Every time below opens its own booking page.",
            size=13, color=MUTED,
        ))

    link_each = len(shows) + len(late) <= LINK_EACH_TIME_UP_TO
    if shows:
        rows.append(_label("Showtimes found"))
        day_rows = []
        for d, day_shows in by_date.items():
            chips = "".join(_time_chip(s, accent, link_each) for s in day_shows)
            extras = sorted({s.format for s in day_shows} - {fmt}) + sorted(
                {s.venue for s in day_shows} - {venue}
            )
            extra = (
                f'<div style="font-size:12px;font-weight:400;color:{MUTED};margin-top:2px">'
                f'{_e(" · ".join(extras))}</div>' if extras else ""
            )
            amc = amc_day_url(target, d)
            if amc:
                day_cell = f'{_e(fmt_date(d))}{extra}<div style="margin-top:4px">{_amc_chip(amc, accent)}</div>'
                chips = (
                    f'<div style="font-size:11px;color:{MUTED};padding-top:4px">Fandango, exact showtime</div>'
                    + chips
                )
            else:
                day_cell = (
                    f'<a href="{_e(day_shows[0].booking_url)}" style="color:{INK};text-decoration:none">'
                    f"{_e(fmt_date(d))}</a>{extra}"
                )
            day_rows.append(
                f'<tr><td width="112" valign="top" style="padding:12px 0 6px;font-size:14px;'
                f'font-weight:700;border-top:1px solid #E5E7EB">{day_cell}</td>'
                f'<td valign="top" style="padding:8px 0 0;border-top:1px solid #E5E7EB">{chips}</td></tr>'
            )
        rows.append(f'<tr><td style="padding:8px 22px 0"><table {TABLE}>{"".join(day_rows)}</table></td></tr>')

    if late:
        rows.append(_late_line("Also new after midnight", late, accent, link_each))

    rows.append(_footer(f"Detected {fmt_moment(result.checked_at)} by the {result.source} check."))

    html = _page(
        "ticket", preheader=preheader,
        kicker=f"Tickets on sale · {_e(_source_label(result.source))}",
        title=_e(film), subtitle=f"{_e(fmt)} at {_e(venue)}", rows=rows,
    )
    return Email(subject, "\n".join(lines), html)


def fmt_time(hhmm: str) -> str:
    """'14:30' -> '2:30pm', the way AMC and Fandango print it."""
    try:
        h, m = (int(x) for x in hhmm.split(":"))
    except (AttributeError, ValueError):
        return str(hhmm)
    return f"{h % 12 or 12}:{m:02d}{'am' if h < 12 else 'pm'}"


def _show_order(st) -> tuple:
    """Date, then time in cinema order: a show at 1:00am belongs to the END of
    the date it is listed under (it runs after midnight), which is where AMC
    puts it too."""
    try:
        hour = int(st.time.split(":")[0])
    except (AttributeError, ValueError):
        return (st.date, 99, st.time)
    return (st.date, hour + 24 if st.after_midnight else hour, st.time)


def _time_chip(st, accent: str, link: bool) -> str:
    style = (
        f"display:inline-block;margin:4px 6px 4px 0;padding:6px 11px;border:1px solid {accent};"
        f"border-radius:8px;color:{accent};font-size:14px;font-weight:700;text-decoration:none"
    )
    if link:
        return f'<a href="{_e(st.booking_url)}" style="{style}">{_e(fmt_time(st.time))}</a>'
    return f'<span style="{style}">{_e(fmt_time(st.time))}</span>'


def _amc_chip(url: str, accent: str) -> str:
    return (
        f'<a href="{_e(url)}" style="display:inline-block;padding:6px 11px;border:1px solid {accent};'
        f'border-radius:8px;background:{accent};color:#ffffff;font-size:14px;font-weight:700;'
        f'text-decoration:none">AMC →</a>'
    )


def _is_iso(value: str) -> bool:
    try:
        date.fromisoformat(value)
        return True
    except (TypeError, ValueError):
        return False


def _source_label(source: str) -> str:
    return {"fandango": "Fandango", "amc_showtimes": "AMC", "amc_film_page": "AMC",
            "imax_page": "IMAX", "reddit_rss": "Reddit"}.get(source, source)


# --------------------------------------------------------------------------
# Mention alert: heads up (muted by MENTION_ALERTS_ENABLED in monitor.py)
# --------------------------------------------------------------------------

def render_mention_alert(target: dict, result: SourceResult) -> Email:
    film = target["film_name"]
    subject = f"👀 Leading indicator: {film} mentioned near '70mm'/'tickets'"
    lines = [
        f"A Reddit post matching {film} + 70mm/tickets keywords was found.",
        "This is NOT confirmation tickets are on sale, only a heads-up to watch closely.",
        "",
    ]
    for st in result.showtimes:
        lines.append(f"  - {st.venue}: {st.format}")
        lines.append(f"    {st.booking_url}")
    lines += ["", f"Detected at {result.checked_at}."]

    _, _, accent, soft = THEMES["mention"]
    posts = "".join(
        f'<tr><td style="padding:10px 0;border-top:1px solid #E5E7EB">'
        f'<div style="font-size:12px;font-weight:700;color:{MUTED}">{_e(st.venue)} · {_e(fmt_date(st.date))}</div>'
        f'<a href="{_e(st.booking_url)}" style="font-size:15px;line-height:21px;color:{accent};'
        f'font-weight:600;text-decoration:none">{_e(st.format.removeprefix("reddit-mention:"))}</a>'
        "</td></tr>"
        for st in result.showtimes
    )
    rows = [
        _tiles([(str(len(result.showtimes)), "matching posts", soft, accent)]),
        _notes(["<b>Not a confirmation.</b> Tickets are not known to be on sale. "
                "Watch Fandango closely for the next day or so."], accent),
        _label("Posts"),
        f'<tr><td style="padding:8px 22px 0"><table {TABLE}>{posts}</table></td></tr>',
        _footer(f"Detected {fmt_moment(result.checked_at)}."),
    ]
    html = _page(
        "mention", preheader=f"{film} mentioned near 70mm/tickets on Reddit. Not a confirmation.",
        kicker="Heads-up · Reddit", title=_e(film),
        subtitle="Mentioned next to 70mm or tickets", rows=rows,
    )
    return Email(subject, "\n".join(lines), html)


# --------------------------------------------------------------------------
# Broken monitor: fix me
# --------------------------------------------------------------------------

def render_broken_alert(source_name: str, target_id: str, consecutive_failures: int,
                        error: str | None) -> Email:
    subject = f"⚠️ MONITOR BROKEN: {source_name} ({target_id})"
    text = (
        f"{source_name} has failed to parse the page structure {consecutive_failures} runs in a row "
        f"for target '{target_id}'.\n\n"
        f"Last error: {error}\n\n"
        "This likely means the site changed its layout and the extraction logic needs updating. "
        "This is a DISTINCT alert from a ticket alert. It does NOT mean tickets are on sale: "
        "it means this check can no longer confirm either way for this target. Until it is "
        "fixed, look at the site by hand."
    )
    _, _, accent, soft = THEMES["broken"]
    rows = [
        _tiles([(str(consecutive_failures), "failed runs in a row", soft, accent)]),
        _label("Last error"),
        _code(error or "(none recorded)"),
        _notes([
            "The site probably changed its layout, so the extraction logic needs updating.",
            "<b>This is not a ticket alert.</b> It does not mean tickets are on sale: this "
            "check can no longer tell either way for this target.",
            "Until it is fixed, look at the site by hand.",
        ], accent),
        _footer(f"Sent {fmt_moment(datetime.now(timezone.utc).isoformat())}."),
    ]
    html = _page(
        "broken", preheader=f"{source_name} cannot read the page for {target_id}. Not a ticket alert.",
        kicker=f"Monitor broken · {_e(source_name)}", title=f"{_e(_source_label(source_name))} check is broken",
        subtitle=f"Target {_e(target_id)}", rows=rows,
    )
    return Email(subject, text, html)


# --------------------------------------------------------------------------
# Blocked: keep an eye on it
# --------------------------------------------------------------------------

def render_blocked_alert(source_name: str, target_id: str, error: str | None,
                         consecutive: int = 1) -> Email:
    subject = f"🚫 BLOCKED: {source_name} ({target_id}), {consecutive} runs in a row"
    text = (
        f"{source_name} has been blocked for {consecutive} consecutive runs while checking "
        f"target '{target_id}' (HTTP 403/429 or a waiting-room interstitial).\n\n"
        f"Detail: {error}\n\n"
        "Nothing has been lost: known showtimes are stored as a union, so a blocked run "
        "contributes nothing rather than erasing anything. This is only worth acting on "
        "if it persists.\n\n"
        "This could mean: (a) this source is now blocking the monitor's requests, or "
        "(b) a real traffic spike is happening right now, possibly the drop itself. "
        "Worth checking the site manually either way."
    )
    _, _, accent, soft = THEMES["blocked"]
    rows = [
        _tiles([(str(consecutive), "blocked runs in a row", soft, accent)]),
        _label("Detail"),
        _code(error or "(none recorded)"),
        _notes([
            "<b>Nothing is lost.</b> Known showtimes are kept as a union, so a blocked run "
            "adds nothing and erases nothing. Only worth acting on if it persists.",
            "Either the site now refuses the monitor's requests, or a real traffic spike is "
            "happening, <b>possibly the drop itself</b>. Check the site by hand either way.",
        ], accent),
        _footer(f"Sent {fmt_moment(datetime.now(timezone.utc).isoformat())}."),
    ]
    html = _page(
        "blocked", preheader=f"{source_name} refused {consecutive} runs in a row for {target_id}. Check the site by hand.",
        kicker=f"Blocked · {_e(source_name)}",
        title=f"{_e(_source_label(source_name))} blocked {_e(_plural(consecutive, 'run'))} in a row",
        subtitle=f"Target {_e(target_id)} · HTTP 403/429 or a waiting room", rows=rows,
    )
    return Email(subject, text, html)


# --------------------------------------------------------------------------
# Weekly heartbeat: proof of life
# --------------------------------------------------------------------------

def heartbeat_text(rows: list[dict]) -> str:
    """The plain-text status lines. Their exact shape is what past heartbeats
    look like in the inbox, and what searches for them rely on."""
    lines = []
    for r in rows:
        if r.get("disabled"):
            # The entry is a leftover from when the source was polled. Its
            # last_status (often "blocked") is history, not a current fault.
            lines.append(f"  {r['key']}: disabled, not polled (last status {r['status']})")
        else:
            lines.append(f"  {r['key']}: {r['status']} (last checked {r['last_checked']})")
    return "\n".join(lines) if lines else "  (no sources checked yet)"


def render_heartbeat(rows: list[dict], today: date | None = None,
                     version: str | None = None) -> Email:
    subject = "✅ Monitor heartbeat: alive, nothing missed"
    text = f"Weekly heartbeat. Nothing to act on unless noted below.\n\n{heartbeat_text(rows)}"
    today = today or datetime.now(VENUE_TZ).date()
    late = [s for r in rows for s in r.get("late") or []]
    if late:
        text += f"\n\nNew after midnight this week: {_late_nights(late)}."
    if version:
        text += f"\n\nVersion {version[:7]}."

    live = [r for r in rows if not r.get("disabled")]
    off = [r for r in rows if r.get("disabled")]
    healthy = [r for r in live if r.get("status") == "ok"]
    all_ok = len(healthy) == len(live)
    theme = "heartbeat" if all_ok else "heartbeat_warn"
    _, _, accent, soft = THEMES[theme]

    on_sale = sum(r.get("showtimes", 0) for r in live)
    tiles = [
        (f"{len(healthy)}/{len(live)}", "checks OK", soft, accent),
        (str(len({r.get('target_id') for r in live})), "targets watched", "#F3F4F6", "#4b5563"),
        (str(on_sale), "showtimes on sale", "#F3F4F6", "#4b5563"),
    ]

    if not live:
        title = "Alive, but nothing has been checked yet"
    elif all_ok:
        title = f"Alive, all {_plural(len(live), 'check')} OK" if len(live) > 1 else "Alive, the check is OK"
    else:
        title = f"Alive, {len(live) - len(healthy)} of {len(live)} checks need a look"

    checks = []
    for r in live:
        ok = r.get("status") == "ok"
        pill = _pill(r.get("status") or "unknown", "#DCFCE7" if ok else "#FEE2E2",
                     "#166534" if ok else "#991B1B")
        detail = [f"{_e(_source_label(r.get('source', '')))} · checked {_e(fmt_moment(r.get('last_checked')))}"]
        if r.get("showtimes"):
            detail.append(
                f"{_e(_plural(r['showtimes'], 'showtime'))} seen on sale, "
                f"{_e(fmt_date(r['first_date']))} → {_e(fmt_date(r['last_date']))}"
            )
        if not ok and r.get("error"):
            detail.append(f'<span style="font-family:{MONO}">{_e(r["error"])}</span>')
        venue = f' <span style="font-weight:400;color:{MUTED}">· {_e(r["venue"])}</span>' if r.get("venue") else ""
        checks.append(
            f'<tr><td valign="top" style="padding:10px 0;border-top:1px solid #E5E7EB">'
            f'<div style="font-size:15px;line-height:21px;font-weight:700">{_e(r.get("film", r["key"]))}{venue}</div>'
            f'<div style="font-size:12px;line-height:18px;color:{MUTED};margin-top:2px">'
            f'{"<br>".join(detail)}</div></td>'
            f'<td width="70" align="right" valign="top" style="padding:12px 0 0;border-top:1px solid #E5E7EB">{pill}</td></tr>'
        )

    body = [_tiles(tiles)]
    if live:
        body += [_label("Checks"),
                 f'<tr><td style="padding:6px 22px 0"><table {TABLE}>{"".join(checks)}</table></td></tr>']
    if late:
        body.append(_late_line("New after midnight this week", late, accent,
                               len(late) <= LINK_EACH_TIME_UP_TO))
    if off:
        names = sorted({_source_label(r.get("source", "")) for r in off})
        last = sorted({str(r.get("status")) for r in off})
        body.append(_label("Not polled"))
        body.append(_paragraph(
            f"{_e(', '.join(names))}: switched off on purpose, kept in state only "
            f"(last status {_e(', '.join(last))}). Not a fault.",
            size=13, color=MUTED, top=6,
        ))
    body.append(_notes(
        ["Nothing to act on unless a check above is not OK. Next heartbeat in a week."
         if all_ok else "<b>At least one check is not OK.</b> Its last error is shown above."],
        accent,
    ))
    if version:
        body.append(_footer(f"Version {version[:7]}, the last one from GitHub that passed its checks."))
    preheader = (
        f"{len(healthy)} of {len(live)} checks OK. " + (
            "Nothing missed this week." if all_ok else "Something needs a look."
        )
    )
    html = _page(
        theme, preheader=preheader,
        kicker=f"Weekly heartbeat · {today:%a}, {today:%b} {today.day}",
        title=_e(title), rows=body,
    )
    return Email(subject, text, html)
