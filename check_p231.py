import os, sys, urllib.request
import xml.etree.ElementTree as ET

FEED = "https://www.toronto.ca/data/fire/livecad.xml"
UNIT = os.environ.get("UNIT", "P231").upper()
TOPIC = os.environ["NTFY_TOPIC"]
STATE = "seen.txt"

def notify(title, body):
    req = urllib.request.Request(f"https://ntfy.sh/{TOPIC}", data=body.encode(),
        headers={"Title": title, "Priority": "high", "Tags": "fire_engine"})
    urllib.request.urlopen(req, timeout=30)

def main():
    seen = set(open(STATE).read().split()) if os.path.exists(STATE) else set()
    req = urllib.request.Request(FEED, headers={"User-Agent": "p231-alerts/1.0"})
    root = ET.fromstring(urllib.request.urlopen(req, timeout=30).read())
    new = False
    for ev in root.iter("event"):
        units = [u.strip().upper() for u in (ev.findtext("units_disp") or "").split(",")]
        num = (ev.findtext("event_num") or "").strip()
        if UNIT in units and num and num not in seen:
            t = lambda k: (ev.findtext(k) or "").strip()
            where = t("prime_street") + (f" / {t('cross_streets')}" if t("cross_streets") else "")
            notify(f"{UNIT} dispatched", f"{t('event_type')}\n{where}\n"
                   f"Alarm {t('alarm_lev') or '0'} · {t('dispatch_time')}\nUnits: {t('units_disp')}")
            seen.add(num); new = True; print("Alerted", num)
    if new:
        open(STATE, "w").write("\n".join(sorted(seen)[-500:]) + "\n")
    else:
        print("No new", UNIT, "dispatches")

try:
    main()
except Exception as e:
    print("Check failed:", e, file=sys.stderr)
