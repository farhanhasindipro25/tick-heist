"""
tick-heist: Star Cineplex auto-booker. Run it in a terminal and leave it running:

    python3 script.py

While watching it opens nothing: it asks the site's public API (api.kichole.com) every few seconds
whether a night show of the film is on sale at your branches. Keep ONE starcineplex.com tab open in your
Google Chrome (signed in); the script never opens tabs. When a show appears it switches that tab to the
seat page (in-site navigation, no reload), selects 4 middle seats and alerts you to click Continue.
The site's security check only accepts a real click, so that one click is yours; the site then holds the
seats and opens the payment page.

Branch priority:  Centrepoint Uttara > SKS Tower > Shimanto Shambhar
Seats:            4 side by side, no aisle between them:
                    1. middle of the middle semi-recliner row, if the hall has semi-recliners and 4 are free
                    2. otherwise middle of the middle row of the whole hall
                  (if the exact middle is taken: nearest row / most central block that fits)

One-time Chrome setting (lets the script click in your Chrome; no extension needed):
    Chrome menu bar > View > Developer > Allow JavaScript from Apple Events

The site holds seats ~2 minutes: pay right away. If the hold runs out unpaid, it watches again.
It never enters payment details and never pays.

    python3 script.py --dry-run     # does everything except clicking seats, then goes back
    python3 script.py --movie "Dune: Part Three" --night-from 19:00
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

# ---------------- settings (most can be overridden on the command line) ----------------
MOVIE_TITLE = "Avengers: Doomsday"
BRANCHES = ["centrepoint-uttara", "sks-tower", "shimanto-shambhar"]   # priority order (site slugs)
NIGHT_FROM = "18:00"             # a "night show" starts at or after this time
SEAT_COUNT = 4
PREFERRED_CATEGORY = "semi-recliner"
POLL_SECONDS = 5                 # one ~13 KB request per check
# ----------------------------------------------------------------------------------------

BASE = "https://starcineplex.com"
API = "https://api.kichole.com"
TZ = ZoneInfo("Asia/Dhaka")

http = requests.Session()
http.headers.update({"Accept": "application/json", "Accept-Encoding": "gzip",
                     "Origin": BASE, "Referer": BASE + "/"})


# ---------------------------------------------------------------- small helpers
def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def notify(title, msg, sound="Glass"):
    log(f">>> {title}: {msg}")
    script = f'display notification {json.dumps(msg)} with title {json.dumps(title)} sound name {json.dumps(sound)}'
    subprocess.Popen(["osascript", "-e", script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.Popen(["afplay", f"/System/Library/Sounds/{sound}.aiff"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def hhmm(s):
    h, m = s.split(":")[:2]
    return int(h) * 60 + int(m)


def get_json(path):
    r = http.get(API + path, timeout=4)
    r.raise_for_status()
    return r.json()


def _safe(fn, *a):
    try:
        return fn(*a)
    except Exception as e:
        log(f"  request failed: {e}")
        return None


# ---------------------------------------------------------------- finding shows and seats (API only)
class Catalog:
    """Venue and movie ids, looked up once (and again if the movie isn't listed yet)."""

    def __init__(self, movie_title):
        self.movie_title = movie_title
        self.venues = {}       # slug -> (id, name)
        self.movie_id = None
        self.seatmaps = {}     # seatMapId -> {rowLabel: rowIndex}

    def refresh(self):
        if not self.venues:
            for v in get_json("/catalog/api/venues"):
                self.venues[v["slug"]] = (v["id"], v["name"]["en"])
            missing = [b for b in BRANCHES if b not in self.venues]
            if missing:
                log(f"WARNING: branch slugs not found on the site: {missing}. Known: {sorted(self.venues)}")
        if not self.movie_id:
            want = norm(self.movie_title)
            for m in get_json("/catalog/api/movies"):
                if norm(m["title"]["en"]) == want or m.get("slug") == self.movie_title:
                    self.movie_id = m["id"]
                    log(f"Movie: {m['title']['en']}, release {m.get('releaseDate')}")
                    break
            else:
                log(f"'{self.movie_title}' is not in the site's movie list yet; will keep looking.")

    def branch_name(self, venue_id):
        return next((n for i, n in self.venues.values() if i == venue_id), venue_id)

    def row_order(self, seatmap_id):
        if seatmap_id not in self.seatmaps:
            try:
                sm = get_json(f"/inventory/api/seat-maps/{seatmap_id}")
                self.seatmaps[seatmap_id] = {r["rowLabel"]: r["rowIndex"]
                                             for sec in sm["sections"] for r in sec["rows"]}
            except Exception:
                return {}
        return self.seatmaps[seatmap_id]


def night_shows(cat, shows, night_from, seats):
    """Selling night shows of the movie at our branches, still open for online sale, in priority order."""
    now = datetime.now(TZ)
    venue_rank = {cat.venues[b][0]: i for i, b in enumerate(BRANCHES) if b in cat.venues}
    out = []
    for s in shows:
        if s.get("movieId") != cat.movie_id or s.get("venueId") not in venue_rank:
            continue
        if (s.get("status") or "").lower() != "selling" or hhmm(s["time"]) < night_from:
            continue
        if (s.get("availableSeats") or 0) < seats:
            continue
        start = datetime.fromisoformat(f"{s['date']}T{s['time']}").replace(tzinfo=TZ)
        cutoff = s.get("effectiveOnlineSalesCutoffMinutes") or 0
        if start - timedelta(minutes=cutoff) <= now:
            continue
        has_pref = any(norm(p["category"]) == norm(PREFERRED_CATEGORY) for p in s.get("pricing") or [])
        out.append((venue_rank[s["venueId"]], s["date"], not has_pref, s["time"], s))
    out.sort(key=lambda t: t[:4])
    return [t[-1] for t in out]


def pick_block(avail_seats, row_index, count, category=None):
    """Middle row -> its middle section (between aisles) -> the `count` middle seats of that section.
    `category` limits the rows to that seat type (e.g. semi-recliner); None = the whole hall.
    If that is taken: the middle section of the nearest rows first, then side sections. Returns (seat_ids, row) or None."""
    def free(s):
        return (s.get("status") or "").lower() == "available" and not s.get("onlineLocked") and not s.get("onlineHold")

    def width(s):
        return s.get("width") or 1

    if not avail_seats:
        return None
    hall_mid = (min(s["column"] for s in avail_seats) + max(s["column"] + width(s) - 1 for s in avail_seats)) / 2

    pool = avail_seats if category is None else [s for s in avail_seats if norm(s.get("category")) == norm(category)]
    rows = sorted({s["row"] for s in pool}, key=lambda r: (row_index.get(r, 999), r))
    if not rows:
        return None
    mid_row = (len(rows) - 1) / 2
    best = None
    for i, r in enumerate(rows):
        row = sorted((s for s in pool if s["row"] == r), key=lambda s: s["column"])
        # split the row into sections at the aisles (gaps in the column numbers)
        sections, cur = [], [row[0]]
        for s in row[1:]:
            if s["column"] == cur[-1]["column"] + width(cur[-1]):
                cur.append(s)
            else:
                sections.append(cur)
                cur = [s]
        sections.append(cur)

        def centre(seg):
            return (seg[0]["column"] + seg[-1]["column"] + width(seg[-1]) - 1) / 2

        # middle section = the one nearest the middle of the hall that can seat `count` (bigger one wins a tie)
        by_middle = sorted((seg for seg in sections if len(seg) >= count),
                           key=lambda seg: (abs(centre(seg) - hall_mid), -len(seg)))
        for rank, seg in enumerate(by_middle):
            seg_mid = centre(seg)
            for j in range(len(seg) - count + 1):
                block = seg[j:j + count]
                if not all(free(s) for s in block):
                    continue
                score = (rank > 0, abs(i - mid_row), rank, abs(centre(block) - seg_mid))
                if best is None or score < best[0]:
                    best = (score, [s["seatId"] for s in block], r)
    return (best[1], best[2]) if best else None


def plan(cat, candidates, count, skip=()):
    """Choose the show and seats, one branch at a time in priority order: if Centrepoint has seats,
    the other branches are never looked at. A branch's shows are fetched in parallel (~0.1 s per branch)."""
    by_branch = {}
    for s in candidates:
        if s["id"] not in skip:
            by_branch.setdefault(s["venueId"], []).append(s)    # candidates are already in priority order
    for venue_id, shows in by_branch.items():
        shows = shows[:12]
        with ThreadPoolExecutor(max_workers=len(shows) * 2) as ex:
            avail = ex.map(lambda s: _safe(get_json, f"/inventory/api/shows/{s['id']}/availability"), shows)
            orders = ex.map(lambda s: cat.row_order(s.get("seatMapId")), shows)
            data = {s["id"]: (a, o) for s, a, o in zip(shows, avail, orders)}
        # earliest date first; on each date semi-recliner in any night show first, then middle of the hall
        for date in sorted({s["date"] for s in shows}):
            for category in (PREFERRED_CATEGORY, None):
                for s in (x for x in shows if x["date"] == date):
                    a, order = data[s["id"]]
                    got = a and pick_block(a.get("seats") or [], order or {}, count, category)
                    if got:
                        return s, got[0], got[1], category or "whole hall"
        log(f"  {cat.branch_name(venue_id)}: no {count} seats together free; trying the next branch")
    return None


# ---------------------------------------------------------------- driving your own Chrome (AppleScript)
# Nothing is ever opened: the script uses a starcineplex.com tab that you keep open in Chrome.

OSA_FIND = """
tell application "Google Chrome"
  repeat with w in windows
    repeat with t in tabs of w
      if URL of t contains "starcineplex.com" then return (id of t) as text
    end repeat
  end repeat
end tell
return ""
"""

OSA_TAB = """
on run argv
  set tabId to (item 1 of argv)
  set action to item 2 of argv
  tell application "Google Chrome"
    repeat with wi from 1 to (count of windows)
      set w to window wi
      repeat with ti from 1 to (count of tabs of w)
        set t to tab ti of w
        if ((id of t) as text) is tabId then
          if action is "url" then return URL of t
          if action is "poll" then
            if loading of t then return (URL of t) & linefeed & "__loading__"
            return (URL of t) & linefeed & (execute t javascript "JSON.stringify(window.__tb || null)")
          end if
          if action is "front" or action is "front+js" then
            set active tab index of w to ti
            set index of w to 1
            activate
            if action is "front" then return "ok"
          end if
          if loading of t then return "__loading__"
          return execute t javascript (item 3 of argv)
        end if
      end repeat
    end repeat
  end tell
  return "__gone__"
end run
"""

# Runs inside your Star Cineplex tab: goes to the seat page without reloading the site (instant),
# selects the seats and presses Continue. Progress is kept in window.__tb for the script to read.
SEAT_JS = r"""
(() => {
  const PATH = __PATH__, IDS = __IDS__, DRY = __DRY__, RUN = __RUN__, t0 = Date.now();
  if (window.__tb && window.__tb.run === RUN) return 'already';
  const tb = window.__tb = {run: RUN, path: PATH, step: 'navigating', ms: 0};
  const set = (step, extra) => Object.assign(tb, {step, ms: Date.now() - t0}, extra || {});
  const tick = () => new Promise(r => setTimeout(r, 20));
  const q = id => document.querySelector(`[data-seat-id="${CSS.escape(id)}"]`);
  const missing = () => IDS.filter(id => !q(id));
  const until = async (fn, ms) => { const end = Date.now() + ms; while (Date.now() < end) { const v = fn(); if (v) return v; await tick(); } return null; };

  if (location.pathname !== PATH) {
    const r = window.next && window.next.router;
    if (r && r.push && !/\/seats/.test(location.pathname)) r.push(PATH);
    else { location.href = PATH; return 'reloading'; }      // the script re-runs this after the load
  }

  (async () => {
    while (location.pathname !== PATH) await tick();
    set('waiting-for-seats');
    while (!document.querySelector('[data-seat-id]')) {
      if (/queue|waiting|সারি|অপেক্ষা/i.test(document.body.innerText.slice(0, 3000))) set('queue');
      await tick();
    }
    set('finding-seats');
    if (missing().length) {          // the grid only renders seats near the viewport: scroll until ours exist
      const scrollers = [];
      for (let e = document.querySelector('[data-seat-id]').parentElement; e; e = e.parentElement) {
        const st = getComputedStyle(e);
        if ((/(auto|scroll)/.test(st.overflowY) && e.scrollHeight > e.clientHeight + 1) ||
            (/(auto|scroll)/.test(st.overflowX) && e.scrollWidth > e.clientWidth + 1)) scrollers.push(e);
      }
      scrollers.push(document.scrollingElement);
      outer: for (const sc of scrollers) {
        const sy = Math.max(120, sc.clientHeight * 0.6), sx = Math.max(120, sc.clientWidth * 0.6);
        for (let y = 0; y <= sc.scrollHeight; y += sy)
          for (let x = 0; x <= Math.max(0, sc.scrollWidth - sc.clientWidth); x += sx) {
            sc.scrollTo(x, y); await tick();
            if (!missing().length) break outer;
          }
      }
    }
    if (missing().length) return set('error', {error: 'seats not on page: ' + missing().join(',')});
    q(IDS[0]).scrollIntoView({block: 'center', inline: 'center'});
    const isSel = id => q(id) && q(id).getAttribute('aria-selected') === 'true';
    const states = IDS.map(id => isSel(id) ? 'available' : q(id).dataset.seatState);
    if (states.some(s => s !== 'available')) return set('taken', {error: IDS.map((id, i) => id + '=' + states[i]).join(' ')});
    if (DRY) { set('dry-ok'); history.back(); return; }

    // one seat at a time: the site registers a click only after the previous one has been applied
    set('selecting');
    for (const el of [...document.querySelectorAll('[data-seat-id][aria-selected=true]')]) {
      const id = el.dataset.seatId;            // left over from an earlier attempt: unselect it
      if (IDS.includes(id)) continue;
      el.click();
      await until(() => !isSel(id), 10000);
    }
    for (const id of IDS) {
      if (isSel(id)) continue;
      q(id).click();
      if (!await until(() => isSel(id), 120000)) return set('error', {error: 'seat ' + id + ' did not get selected'});
      set('selecting', {done: IDS.filter(isSel).join(',')});
    }
    set('ready');   // the site's security check needs YOUR click on Continue; the script waits for checkout
  })().catch(e => set('error', {error: String(e)}));
  return 'started';
})()
"""

# Asks the site (in your tab) whether you're signed in; the answer is read on the next check.
SESSION_JS = """(() => { fetch('/api/auth/me', {credentials: 'include', cache: 'no-store'})
  .then(r => window.__me = r.status).catch(() => {}); return String(window.__me || ''); })()"""


def osa(script, *args, timeout=10):
    r = subprocess.run(["osascript", "-e", script, *args], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip())
    return r.stdout.strip()


class Tab:
    """Your open starcineplex.com tab in Chrome."""

    def __init__(self):
        self.id = ""
        self.warned = 0.0
        self.last_session = 0.0

    def ensure(self):
        """Find the tab (again, if it was closed). Returns False, with a reminder now and then, if there is none."""
        try:
            if self.id and osa(OSA_TAB, self.id, "url") != "__gone__":
                return True
            self.id = osa(OSA_FIND)
        except Exception as e:
            self.id = ""
            if "turned off" in str(e) or "Apple Events" in str(e):
                log("Chrome blocks the script: View > Developer > Allow JavaScript from Apple Events")
                return False
        if self.id:
            log("Using your open Star Cineplex tab in Chrome.")
            self.last_session = 0
            return True
        if time.time() - self.warned > 600:
            notify("Star Cineplex", "Open starcineplex.com in a Chrome tab (signed in) and leave it open.")
            self.warned = time.time()
        return False

    def js(self, code, front=False):
        return osa(OSA_TAB, self.id, "front+js" if front else "js", code)

    def check_session(self):
        """Every 10 min: are you still signed in? (The open tab also keeps the sign-in fresh.)"""
        if time.time() - self.last_session < 600:
            return
        self.last_session = time.time()
        try:
            status = self.js(SESSION_JS)
            if status == "401":
                notify("Star Cineplex", "You're signed out: sign in again in the Star Cineplex tab.")
        except Exception:
            pass


def grab(tab, show_id, seat_ids, dry_run, t0):
    """Select the seats in your tab. Returns 'checkout', 'login', 'taken', 'dry-ok' or 'error: ...'."""
    path = f"/shows/{show_id}/seats"
    js = (SEAT_JS.replace("__PATH__", json.dumps(path)).replace("__IDS__", json.dumps(seat_ids))
          .replace("__DRY__", "true" if dry_run else "false").replace("__RUN__", json.dumps(str(t0))))
    first = tab.js(js, front=True)      # front: Chrome slows down hidden tabs
    log(f"  seat page requested in your tab ({first}) +{time.time() - t0:.2f}s")

    last_step, nudged = None, False
    deadline = time.time() + 15 * 60          # also how long it waits for your Continue click          # long, because of a possible waiting queue
    while time.time() < deadline:
        out = osa(OSA_TAB, tab.id, "poll")
        cur, _, raw = out.partition("\n")
        if cur == "__gone__":
            return "error: the tab was closed"
        if re.search(r"/checkout|payment", cur, re.I):
            log(f"  CHECKOUT reached +{time.time() - t0:.2f}s  {cur}")
            return "checkout"
        if re.search(r"/login|/sign-?in", cur, re.I):
            return "login"
        if raw == "null" and path in cur:
            tab.js(js)                        # the page was reloaded: carry on there
        elif raw not in ("null", "missing value", "__loading__", ""):
            st = json.loads(raw)
            if st["step"] != last_step:
                log(f"  {st['step']} +{time.time() - t0:.2f}s" + (f"  {st.get('error')}" if st.get("error") else ""))
                last_step = st["step"]
                if st["step"] == "queue":
                    notify("Star Cineplex", "In the site's waiting queue; it will continue by itself.")
            if st["step"] in ("dry-ok", "taken"):
                return st["step"]
            if st["step"] == "error":
                return "error: " + st.get("error", "")
            if st["step"] == "ready" and not nudged:
                notify("Star Cineplex: CLICK CONTINUE", "4 seats are selected. Click Continue in Chrome now.", sound="Hero")
                nudged = True
        time.sleep(0.05)
    return "error: timed out"


def wait_for_outcome(show, seat_ids, hold_minutes):
    """'paid' when the seats show as booked, 'lost' when the hold ran out (seats free again)."""
    time.sleep(hold_minutes * 60 + 30)
    while True:
        a = _safe(get_json, f"/inventory/api/shows/{show['id']}/availability")
        if a:
            st = {s["seatId"]: (s.get("status") or "").lower() for s in a.get("seats") or []}
            mine = [st.get(i, "") for i in seat_ids]
            if any(s == "available" for s in mine):
                return "lost"
            if all(re.search(r"book|sold|paid|confirm", s) for s in mine):
                return "paid"
        time.sleep(10)


# ---------------------------------------------------------------- main loop
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--movie", default=MOVIE_TITLE)
    ap.add_argument("--seats", type=int, default=SEAT_COUNT)
    ap.add_argument("--night-from", default=NIGHT_FROM)
    ap.add_argument("--poll", type=float, default=POLL_SECONDS, help="seconds between checks")
    ap.add_argument("--dry-run", action="store_true", help="everything except clicking seats; then goes back")
    args = ap.parse_args()

    tab = Tab()
    # keep the Mac from idle-sleeping while this runs (ends when the script ends)
    subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])

    night_from = hhmm(args.night_from)
    cat = Catalog(args.movie)
    log(f"{'[DRY RUN] ' if args.dry_run else ''}Watching {args.movie}: {' > '.join(BRANCHES)}, "
        f"night shows from {args.night_from}, {args.seats} seats, every {args.poll:g}s. Ctrl+C to stop.")

    misses, skip = 0, set()
    while True:
        loop_start = time.time()
        try:
            if not tab.ensure():
                time.sleep(args.poll)
                continue
            tab.check_session()
            if not cat.movie_id or not cat.venues:
                cat.refresh()
            if cat.movie_id:
                t0 = time.time()
                cands = night_shows(cat, get_json("/inventory/api/shows"), night_from, args.seats)
                choice = plan(cat, cands, args.seats, skip) if cands else None
                if not choice:
                    if misses % 120 == 0:   # every ~10 min
                        log(f"No night show with {args.seats} free seats together yet "
                            f"({len(cands)} night show(s) listed at your branches).")
                    misses += 1
                else:
                    show, seat_ids, row, how = choice
                    summary = (f"{cat.branch_name(show['venueId'])}, {show['date']} {show['time']} {show['format']}, "
                               f"row {row}: {', '.join(seat_ids)} ({how})")
                    log(f"FOUND {summary}  [+{time.time() - t0:.2f}s]")
                    result = grab(tab, show["id"], seat_ids, args.dry_run, t0)

                    if result == "dry-ok":
                        log(f"[DRY RUN] all good: seats found and free +{time.time() - t0:.2f}s. Nothing clicked.")
                        return
                    if result == "checkout":
                        hold = show.get("holdDurationMinutes") or 2
                        notify("Star Cineplex: PAY NOW", f"{summary}. Seats held ~{hold} min.", sound="Hero")
                        outcome = wait_for_outcome(show, seat_ids, hold)
                        if outcome == "paid":
                            notify("Star Cineplex", f"Booked: {summary}")
                            return
                        notify("Star Cineplex", "Hold ran out before payment; watching again.")
                    elif result == "login":
                        notify("Star Cineplex", "The site wants you to sign in: sign in in Chrome, it will retry.")
                        time.sleep(30)
                    elif result == "taken":
                        log("  seats were taken meanwhile; picking again")
                        continue
                    elif "tab was closed" in result:
                        tab.id = ""             # find the tab again and retry the same show at once
                        continue
                    else:
                        notify("Star Cineplex", f"Couldn't finish ({result}). Finish in the Chrome tab; still watching.")
                        skip.add(show["id"])
        except KeyboardInterrupt:
            raise
        except Exception as e:
            log(f"Error: {e.__class__.__name__}: {e}")
        time.sleep(max(0.5, args.poll - (time.time() - loop_start)))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
