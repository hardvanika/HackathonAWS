"""Calendarios .ics: los que publica SEA y la lectura de los de Luma."""
import hashlib
import re
import urllib.request
from datetime import datetime, timezone
from urllib.parse import urlparse

from core import site, HttpError, event_times, now, to_madrid, to_utc

LUMA_HOSTS = {"api.lu.ma", "api.luma.com", "api2.luma.com", "lu.ma", "luma.com"}
LUMA_LINK = re.compile(r"https://(?:www\.)?(?:lu\.ma|luma\.com)/[A-Za-z0-9_/-]+")


def _esc(s):
    return str(s or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r", "").replace("\n", "\\n")


def _fold(line):
    out, cur = [], b""
    for ch in line:
        b = ch.encode()
        if len(cur) + len(b) > 73:
            out.append(cur.decode())
            cur = b" "
        cur += b
    return "\r\n".join([*out, cur.decode()])


def build(events, name="SEA events"):
    z = "%Y%m%dT%H%M%SZ"
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//SEA//Events//EN", "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
             f"X-WR-CALNAME:{_esc(name)}", "X-WR-TIMEZONE:Europe/Madrid",
             "REFRESH-INTERVAL;VALUE=DURATION:PT6H", "X-PUBLISHED-TTL:PT6H"]
    for e in events:
        a, b = event_times(e)
        lines += ["BEGIN:VEVENT", f"UID:{e['id']}@sea", f"DTSTAMP:{now().strftime(z)}", f"DTSTART:{a.strftime(z)}",
                  f"DTEND:{b.strftime(z)}", f"SUMMARY:{_esc(e['title'])}", f"DESCRIPTION:{_esc(e.get('text'))}",
                  f"LOCATION:{_esc(e.get('place'))}", f"URL:{e.get('lumaUrl') or site() + '/#calendar'}", *(["STATUS:CANCELLED"] if e.get("status") == "cancelled" else []), "END:VEVENT"]
    return "\r\n".join(_fold(x) for x in [*lines, "END:VCALENDAR"]) + "\r\n"


def check_luma_url(url):
    url = str(url or "").strip().replace("webcal://", "https://")
    p = urlparse(url)
    if p.scheme != "https" or p.hostname not in LUMA_HOSTS or p.port not in (None, 443):
        raise HttpError(400, "Paste the iCal link of your Luma calendar.", "bad_luma")
    return url


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a):
        return None


def fetch_luma(url):
    req = urllib.request.Request(check_luma_url(url), headers={"User-Agent": "sea-calendar"})
    with urllib.request.build_opener(_NoRedirect).open(req, timeout=10) as r:
        return parse(r.read(2_000_000).decode("utf-8", "replace"))


def _unesc(s):
    return re.sub(r"\\(.)", lambda m: "\n" if m[1] in "nN" else m[1], s)


def _when(value):
    if len(value) == 8:
        return to_utc(f"{value[:4]}-{value[4:6]}-{value[6:8]}", "00:00")
    d = datetime.strptime(value.rstrip("Z"), "%Y%m%dT%H%M%S")
    # Las horas sin zona o con zona propia se toman como hora de Madrid
    return d.replace(tzinfo=timezone.utc) if value.endswith("Z") else to_utc(d.date().isoformat(), d.strftime("%H:%M"))


def parse(text):
    """VEVENTs de un .ics como eventos de SEA."""
    if "BEGIN:VCALENDAR" not in text:
        raise ValueError("no es un calendario")
    out, cur = [], None
    for line in re.sub(r"\r?\n[ \t]", "", text).splitlines():
        head, _, value = line.partition(":")
        prop = head.split(";")[0].upper()
        if line == "BEGIN:VEVENT":
            cur = {}
        elif line == "END:VEVENT" and cur is not None:
            if cur.get("DTSTART") and cur.get("SUMMARY") and cur.get("STATUS") != "CANCELLED":
                a = _when(cur["DTSTART"])
                b = _when(cur["DTEND"]) if cur.get("DTEND") else None
                la, lb = to_madrid(a), to_madrid(b) if b else None
                desc = _unesc(cur.get("DESCRIPTION", ""))
                link = LUMA_LINK.search(" ".join([cur.get("URL", ""), desc, cur.get("LOCATION", "")]))
                place = _unesc(cur.get("LOCATION", ""))
                out.append({
                    "id": "luma-" + hashlib.sha256(cur.get("UID", cur["SUMMARY"] + cur["DTSTART"]).encode()).hexdigest()[:14],
                    "date": la.date().isoformat(), "from": la.strftime("%H:%M"), "to": lb.strftime("%H:%M") if lb else "",
                    "title": _unesc(cur["SUMMARY"])[:120], "text": desc[:1200],
                    "place": "" if place.startswith("http") else place[:160], "lumaUrl": link[0] if link else ""})
            cur = None
        elif cur is not None and prop in ("DTSTART", "DTEND", "SUMMARY", "DESCRIPTION", "LOCATION", "URL", "UID", "STATUS"):
            cur[prop] = value.strip()
    return out
