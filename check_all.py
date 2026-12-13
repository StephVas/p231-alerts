"""Alert when a Toronto Fire pumper (default P231) is dispatched.

Checks several sources, sends one alert per call to ntfy and to GitHub
(an issue that @mentions the repo owner), and skips a call another source
already reported. One broken source never stops the others.
"""
import json, os, re, sys, urllib.parse
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import xml.etree.ElementTree as ET

import requests
from bs4 import BeautifulSoup

TZ = ZoneInfo("America/Toronto")
NUM = os.environ.get("APPARATUS", "231")
UNIT = f"P{NUM}"
TOPIC = os.environ["NTFY_TOPIC"]
GH_TOKEN = os.environ.get("GITHUB_TOKEN")
GH_REPO = os.environ.get("GITHUB_REPOSITORY")
GH_OWNER = os.environ.get("GITHUB_REPOSITORY_OWNER")
TEST = os.environ.get("TEST_NOTIFY") == "true"

STATE = "seen.json"
OLD_STATE = "seen.txt"           # event numbers from the old check_p231.py
SAME_CALL = timedelta(minutes=10)  # two reports this close together = one call
MAX_AGE = timedelta(minutes=90)    # never alert for calls older than this
NOW = datetime.now(TZ)

# ---------- shift schedule ----------
# Alerts only go out during Platoon A shifts (24 h, 6 am to 6 am).
# The pattern repeats every 28 days; these are the shift days within one
# cycle, counted from Jan 2 2026, which matches the 2026 Ops calendar.
# Set ONLY_ON_SHIFT = False to get alerts every day.
ONLY_ON_SHIFT = True
SHIFT_ANCHOR = date(2026, 1, 2)
SHIFT_DAYS = {0, 2, 5, 8, 11, 17, 20}
SHIFT_START_HOUR = 6


def on_shift(when):
    shift_day = (when - timedelta(hours=SHIFT_START_HOUR)).date()
    return (shift_day - SHIFT_ANCHOR).days % 28 in SHIFT_DAYS

UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) "
      "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 "
      "Mobile/15E148 Safari/604.1")
HEADERS = {"User-Agent": UA, "Accept-Language": "en-CA,en;q=0.9"}


# ---------- time helpers ----------

def today_at(text):
    """'5:43 pm', '17:43' or '17:43:05' -> datetime today in Toronto
    (yesterday if that would be in the future)."""
    m = re.search(r"(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([ap]\.?m\.?)?", text or "", re.I)
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    ap = (m.group(4) or "").lower().replace(".", "")
    if ap == "pm" and h != 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    if h > 23:
        return None
    dt = NOW.replace(hour=h, minute=mi, second=int(m.group(3) or 0), microsecond=0)
    return dt - timedelta(days=1) if dt > NOW + timedelta(minutes=10) else dt


def parse_when(text, date_text=""):
    text = (text or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text[:19], fmt).replace(tzinfo=TZ)
        except ValueError:
            pass
    t = today_at(text)
    if t and date_text:
        clean = re.sub(r"\s+", " ", date_text).strip()
        for fmt in ("%A, %B %d, %Y", "%A %B %d, %Y", "%B %d, %Y", "%Y-%m-%d",
                    "%a, %b %d, %Y", "%a %b %d %Y", "%A, %d %B %Y"):
            try:
                d = datetime.strptime(clean, fmt)
                return t.replace(year=d.year, month=d.month, day=d.day)
            except ValueError:
                pass
    return t


MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def call(src, key, when, kind="", where="", units=""):
    return {"src": src, "key": key, "when": when,
            "type": kind, "where": where, "units": units}


# ---------- sources ----------
# Each returns a list of P231 calls, or raises if the source is broken.

def city_feed():
    """City of Toronto live CAD feed. Same data as the toronto.ca
    'Toronto Fire Active Incidents' page."""
    r = requests.get("https://www.toronto.ca/data/fire/livecad.xml",
                     headers={"User-Agent": "p231-alerts/2.0"}, timeout=30)
    r.raise_for_status()
    out = []
    for ev in ET.fromstring(r.content).iter("event"):
        t = lambda k: (ev.findtext(k) or "").strip()
        units = [u.strip().upper() for u in t("units_disp").split(",")]
        if UNIT in units and t("event_num"):
            where = t("prime_street") + (f" / {t('cross_streets')}" if t("cross_streets") else "")
            alarm = f" (alarm {t('alarm_lev')})" if t("alarm_lev") not in ("", "0") else ""
            out.append(call("toronto.ca", t("event_num"), parse_when(t("dispatch_time")),
                            t("event_type") + alarm, where, t("units_disp")))
    return out


def gtaupdate():
    """gtaupdate.com/gta - lists today's calls, open and closed, with
    units written like PUMPER-231 or 'PUMPER 125,231'."""
    r = requests.get("https://gtaupdate.com/gta/", headers=HEADERS, timeout=30)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    rows = soup.find_all("tr")
    if not rows:
        raise RuntimeError("no table rows - page layout changed")
    unit_re = re.compile(r"PUMPER[\s-]*((?:\d{3}\s*,\s*)*\d{3})\b", re.I)
    out = []
    for tr in rows:
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
        if len(cells) < 3:
            continue
        text = " ".join(cells)
        nums = [n for m in unit_re.finditer(text) for n in re.findall(r"\d{3}", m.group(1))]
        if NUM not in nums and not re.search(rf"\b{UNIT}\b", text):
            continue
        time_cell = next((c for c in cells if re.search(r"\d{1,2}:\d{2}\s*[ap]m", c, re.I)), cells[0])
        details = cells[-1]
        parts = re.split(r"\s+[·•]\s+", details, maxsplit=1)
        head = re.split(r"\s+[—–]\s+", parts[0], maxsplit=1)
        kind = head[0]
        where = head[1] if len(head) > 1 else ""
        units = re.split(r"\s+-\s+Upd", parts[1])[0] if len(parts) > 1 else ""
        when = today_at(time_cell)
        md = re.search(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2})\b",
                       time_cell, re.I)
        if md and when:  # older calls are shown as "Dec. 11 8:11 pm"
            month = MONTHS.index(md.group(1)[:3].title()) + 1
            year = NOW.year - (1 if month > NOW.month else 0)
            when = when.replace(year=year, month=month, day=int(md.group(2)))
        stamp = when.strftime("%Y-%m-%d %H:%M") if when else time_cell
        out.append(call("gtaupdate.com", f"gta|{stamp}|{where or kind}",
                        when, kind, where, units))
    return out


STOEHR_HISTORY = {"survey": 0, "activeTab": 1,
                  "hist": {"units": [{"id": 84, "label": "P231"}]}}


def stoehr():
    """calls.stoehr.ca - the original source."""
    s = requests.Session()
    s.headers.update({**HEADERS, "Accept": "text/html,application/xhtml+xml"})
    s.get("https://calls.stoehr.ca/index.php", timeout=30)
    raw = json.dumps(STOEHR_HISTORY, separators=(",", ":"))
    s.cookies.set("tf_history", urllib.parse.quote(raw),
                  domain="calls.stoehr.ca", path="/")
    r = s.get("https://calls.stoehr.ca/incidents.php", timeout=30,
              allow_redirects=False,
              headers={"Referer": "https://calls.stoehr.ca/index.php"})
    if 300 <= r.status_code < 400:
        raise RuntimeError(f"redirected to {r.headers.get('Location')} (status {r.status_code})")
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    date, out = "", []
    for el in soup.select("span.ms-2, div.row-data"):
        if "ms-2" in (el.get("class") or []):
            date = el.get_text(" ", strip=True)
            continue
        cells = [d.get_text(strip=True) for d in el.select("div.d-lg-none")]
        if len(cells) >= 2 and cells[1] in (NUM, UNIT):
            out.append(call("calls.stoehr.ca", f"stoehr|{date}|{cells[0]}",
                            parse_when(cells[0], date), "Dispatch", "", UNIT))
    if not soup.select("div.row-data"):
        raise RuntimeError("no incident rows - page layout changed")
    return out


# torontofirefan.com loads its map data with JavaScript from an address that
# isn't in the page, so it can't be read here yet. Its incident numbers
# (F26...) come from the same City CAD system as city_feed(), so those calls
# are already covered.

SOURCES = [("toronto.ca", city_feed),
           ("gtaupdate.com", gtaupdate),
           ("calls.stoehr.ca", stoehr)]


# ---------- notifications ----------

def describe(c):
    when = c["when"].strftime("%-I:%M %p") if c["when"] else "time unknown"
    lines = [c["type"] or "Dispatch", c["where"], f"Dispatched {when}",
             f"Units: {c['units']}" if c["units"] else "", f"Source: {c['src']}"]
    return "\n".join(l for l in lines if l)


def notify_ntfy(c):
    requests.post(f"https://ntfy.sh/{TOPIC}", data=describe(c).encode(),
                  headers={"Title": f"{UNIT} dispatched",
                           "Priority": "urgent", "Tags": "rotating_light"},
                  timeout=30).raise_for_status()


def notify_github(c):
    if not (GH_TOKEN and GH_REPO):
        print("GitHub alert skipped: no token")
        return
    api = f"https://api.github.com/repos/{GH_REPO}/issues"
    hdr = {"Authorization": f"Bearer {GH_TOKEN}",
           "Accept": "application/vnd.github+json"}
    when = c["when"].strftime("%b %-d %-I:%M %p") if c["when"] else ""
    body = describe(c) + (f"\n\n@{GH_OWNER}" if GH_OWNER else "")
    r = requests.post(api, headers=hdr, timeout=30,
                      json={"title": f"{UNIT} dispatched {when} - {c['type'] or 'call'}".strip(),
                            "body": body})
    r.raise_for_status()
    # Close it straight away: the notification is already sent, and this
    # keeps the Issues tab from filling up.
    requests.patch(f"{api}/{r.json()['number']}", headers=hdr, timeout=30,
                   json={"state": "closed"})


def alert(c):
    errors = []
    for fn in (notify_ntfy, notify_github):
        try:
            fn(c)
        except Exception as e:
            errors.append(f"{fn.__name__}: {e}")
    if len(errors) == 2:
        raise RuntimeError("; ".join(errors))
    for e in errors:
        print(f"::warning::{e}")
    print("Alerted:", describe(c).replace("\n", " | "))


# ---------- state ----------

def load_state():
    st = {"seen": [], "primed": []}
    if os.path.exists(STATE):
        data = json.load(open(STATE))
        if isinstance(data, dict):
            st.update(data)
    keys = {e["key"] for e in st["seen"]}
    if os.path.exists(OLD_STATE):
        for k in open(OLD_STATE).read().split():
            if k not in keys:
                st["seen"].append({"key": k, "when": None})
        if "toronto.ca" not in st["primed"]:
            st["primed"].append("toronto.ca")
    return st


def main():
    if TEST:
        alert(call("test", "test", NOW, "TEST ALERT", "This is only a test", UNIT))
        return

    if ONLY_ON_SHIFT:
        print("On shift now" if on_shift(NOW) else "Off shift now - calls are recorded but not alerted")
    st = load_state()
    seen = st["seen"]
    working = 0

    for name, fn in SOURCES:
        try:
            calls = fn()
        except Exception as e:
            print(f"::warning::{name} failed: {e}")
            continue
        working += 1
        print(f"{name}: {len(calls)} {UNIT} call(s) listed")
        first_time = name not in st["primed"]

        for c in sorted(calls, key=lambda c: c["when"] or NOW):
            keys = {e["key"] for e in seen}
            if c["key"] in keys:
                continue
            entry = {"key": c["key"],
                     "when": c["when"].isoformat() if c["when"] else None}
            too_old = c["when"] and NOW - c["when"] > MAX_AGE
            dup = c["when"] and any(
                e["when"] and abs(datetime.fromisoformat(e["when"]) - c["when"]) <= SAME_CALL
                for e in seen)
            seen.append(entry)
            if first_time or too_old or dup:
                continue
            if ONLY_ON_SHIFT and not on_shift(c["when"] or NOW):
                print("Off shift, not alerting:", describe(c).replace("\n", " | "))
                continue
            alert(c)

        if first_time:
            st["primed"].append(name)
            print(f"{name}: first run, recorded existing calls without alerting")

    st["seen"] = seen[-500:]
    json.dump(st, open(STATE, "w"), indent=0)

    if working == 0:
        sys.exit("Every source failed - no way to tell if P231 is on a call")
    print(f"{working}/{len(SOURCES)} sources working")


if __name__ == "__main__":
    main()
