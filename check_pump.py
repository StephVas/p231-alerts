import json, os, re, sys, urllib.parse
import requests
from bs4 import BeautifulSoup

URL = "https://calls.stoehr.ca/incidents.php"
APPARATUS = os.environ.get("APPARATUS", "231")
TOPIC = os.environ["NTFY_TOPIC"]
STATE = "seen.json"
TEST = os.environ.get("TEST_NOTIFY") == "true"

# Same cookie the site sets in your browser; id 84 = P231
HISTORY = {"survey": 0, "activeTab": 1,
           "hist": {"units": [{"id": 84, "label": "P231"}]}}


def fetch():
    ua = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) "
          "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 "
          "Mobile/15E148 Safari/604.1")
    raw = json.dumps(HISTORY, separators=(",", ":"))
    s = requests.Session()
    s.headers.update({"User-Agent": ua,
                      "Accept": "text/html,application/xhtml+xml",
                      "Accept-Language": "en-CA,en;q=0.9"})
    s.get("https://calls.stoehr.ca/index.php", timeout=30)
    s.cookies.set("tf_history", urllib.parse.quote(raw),
                  domain="calls.stoehr.ca", path="/")
    r = s.get(URL, timeout=30, allow_redirects=False,
              headers={"Referer": "https://calls.stoehr.ca/index.php"})
    print("status", r.status_code, "location", r.headers.get("Location"))
    print("cookies", list(s.cookies.keys()))
    print("bytes", len(r.text), "rows", r.text.count("row-data"))
    return "" if 300 <= r.status_code < 400 else r.text


def parse(html):
    soup = BeautifulSoup(html, "html.parser")
    date, calls = "", []
    for el in soup.select("span.ms-2, div.row-data"):
        if "ms-2" in (el.get("class") or []):
            date = el.get_text(" ", strip=True)
        else:
            cells = [d.get_text(strip=True) for d in el.select("div.d-lg-none")]
            if len(cells) >= 2:
                calls.append({"date": date, "time": cells[0], "app": cells[1]})
    return calls


def notify(call):
    requests.post(
        f"https://ntfy.sh/{TOPIC}",
        data=f"P{call['app']} dispatched at {call['time']}\n{call['date']}".encode(),
        headers={"Title": f"Pump {call['app']} dispatched",
                 "Priority": "urgent", "Tags": "rotating_light"},
        timeout=30,
    ).raise_for_status()


def main():
    calls = parse(fetch())
    if not calls:
        sys.exit("No incident rows found - cookie or page layout may have changed")

    mine = [c for c in calls if c["app"] == APPARATUS]

    if TEST:
        notify(mine[0] if mine else {"app": APPARATUS, "time": "TEST", "date": "no calls today"})
        return

    key = lambda c: f"{c['date']}|{c['time']}|{c['app']}"
    first_run = not os.path.exists(STATE)
    seen = [] if first_run else json.load(open(STATE))

    for c in reversed(mine):
        if key(c) not in seen:
            if not first_run:
                notify(c)
            seen.append(key(c))

    json.dump(seen[-300:], open(STATE, "w"))


if __name__ == "__main__":
    main()
