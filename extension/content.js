// Star Cineplex ticket watcher: runs inside your own signed-in Chrome.
// Find show -> pick middle seats -> Continue -> payment page. Never enters payment details, never pays.

const POLL_MINUTES = 3;                               // be polite to the site
const TO_PAYMENT = /^\s*(proceed|checkout|check out|go to payment|make payment|continue to payment|next)\b/i;
const NEVER_CLICK = /pay now|confirm pay|place order|cancel|back|remove/i;
const PAYMENT_URL = /payment|checkout|gateway|sslcommerz|bkash|nagad/i;

const sleep = ms => new Promise(r => setTimeout(r, ms));
const norm = s => (s || "").toLowerCase().replace(/[^a-z0-9]/g, "");
const visible = el => el && el.offsetParent !== null;
const text = el => (el.innerText || el.value || el.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim();

// ---------- on-page status box ----------
let box;
function say(msg, done = false) {
  console.log("[ticket watcher]", msg);
  if (!box) {
    box = document.createElement("div");
    box.style.cssText = "position:fixed;right:12px;bottom:12px;z-index:2147483647;max-width:360px;padding:10px 12px;" +
      "font:13px system-ui;color:#fff;background:#1f2328;border-radius:8px;box-shadow:0 4px 16px #0006;white-space:pre-wrap";
    document.documentElement.appendChild(box);
  }
  box.textContent = "Ticket watcher: " + msg;
  box.style.background = done ? "#1a7f37" : "#1f2328";
  chrome.storage.local.set({ status: msg });
}
function beep() {
  try {
    const ctx = new AudioContext();
    [0, 0.4, 0.8].forEach(t => {
      const o = ctx.createOscillator(); o.frequency.value = 880; o.connect(ctx.destination);
      o.start(ctx.currentTime + t); o.stop(ctx.currentTime + t + 0.25);
    });
  } catch (e) {}
}
async function finish(msg) {
  await chrome.storage.local.set({ armed: false });
  say(msg, true);
  beep();
}

async function waitFor(fn, timeout = 20000) {
  const end = Date.now() + timeout;
  while (Date.now() < end) {
    const v = fn();
    if (v) return v;
    await sleep(300);
  }
  return null;
}

function toMinutes(s) {
  const m = (s || "").toUpperCase().match(/(\d{1,2}):(\d{2})\s*(AM|PM)?/);
  if (!m) return -1;
  let h = +m[1]; const mi = +m[2];
  if (m[3] === "PM" && h !== 12) h += 12;
  if (m[3] === "AM" && h === 12) h = 0;
  return h * 60 + mi;
}

// ---------- step 1: showtimes ----------
async function findShow(cfg) {
  const branchBtn = await waitFor(() =>
    [...document.querySelectorAll("button")].find(b => visible(b) && text(b).toLowerCase().includes(cfg.branch.toLowerCase())));
  if (!branchBtn) return say(`couldn't find the "${cfg.branch}" branch button`), null;
  branchBtn.click();
  await sleep(1200);

  const dates = [...document.querySelectorAll("button[aria-pressed]")]
    .filter(b => /(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)/.test(text(b)));
  const from = toMinutes(cfg.from);

  for (const d of dates) {
    const dateText = text(d);
    d.click();
    await sleep(1200);
    const cands = [];
    for (const h3 of document.querySelectorAll("main h3")) {
      if (!norm(h3.innerText).startsWith(norm(cfg.movie))) continue;
      const row = h3.closest("li") || h3.parentElement;
      for (const a of row.querySelectorAll('a[href*="/shows/"]')) {
        const label = text(a);
        const start = toMinutes(label);
        if (start < from) continue;
        if (cfg.format !== "any" && !label.toUpperCase().includes(cfg.format.toUpperCase())) continue;
        cands.push({ start, label, href: a.href });
      }
    }
    if (cands.length) {
      cands.sort((a, b) => a.start - b.start);
      return { ...cands[0], dateText };
    }
    say(`${dateText}: no ${cfg.movie} show yet`);
  }
  return null;
}

// ---------- step 2: seats ----------
function pickSeats(count) {
  // Take the `count` best free seats: middle rows first, then closest to the centre. Not necessarily side by side.
  const seats = [...document.querySelectorAll("[data-seat-id]")].map(b => {
    const r = b.getBoundingClientRect();
    return { el: b, id: b.dataset.seatId, state: b.dataset.seatState || b.dataset.status,
             x: r.left + r.width / 2, w: r.width, row: b.dataset.seatId.replace(/\d+$/, "") };
  });
  if (!seats.length) return null;
  const xs = seats.map(s => s.x);
  const hallMid = (Math.min(...xs) + Math.max(...xs)) / 2;
  const rows = [...new Set(seats.map(s => s.row))].sort();
  const mid = (rows.length - 1) / 2;
  const free = seats.filter(s => s.state === "available")
    .map(s => ({ s, score: Math.abs(rows.indexOf(s.row) - mid) * 1000 + Math.abs(s.x - hallMid) / Math.max(s.w, 1) }))
    .sort((a, b) => a.score - b.score).map(o => o.s);
  if (!free.length) return null;
  return free.slice(0, count);   // fewer than `count` free: take all that are left
}

// ---------- step 3: towards payment ----------
function clickable(re) {
  return [...document.querySelectorAll("button, a, [role=button], input[type=submit]")]
    .find(b => visible(b) && !b.disabled && re.test(text(b)) && !NEVER_CLICK.test(text(b)));
}

// ---------- router ----------
let busy = false;
async function run() {
  if (busy) return;
  const { armed, stage, cfg } = await chrome.storage.local.get(["armed", "stage", "cfg"]);
  if (!armed || !cfg) return;
  busy = true;
  try {
    const path = location.pathname;

    if (/\/login/.test(path)) {
      say("the site asked you to sign in. Sign in; the watcher carries on afterwards.");
      return;
    }

    if (PAYMENT_URL.test(location.href) && stage === "payment") {
      return finish("you're on the payment page. Check the seats and pay yourself.");
    }

    if (stage === "search") {
      if (!path.startsWith("/showtimes")) { location.href = "/showtimes"; return; }
      say(`looking for ${cfg.movie} at ${cfg.branch}…`);
      const show = await findShow(cfg);
      if (!show) {
        say(`no show yet. Checking again in ${POLL_MINUTES} min (keep this tab open).`);
        setTimeout(() => location.reload(), POLL_MINUTES * 60000);
        return;
      }
      await chrome.storage.local.set({ stage: "seats" });
      say(`found ${show.dateText} ${show.label}`);
      location.href = show.href;
      return;
    }

    if (stage === "seats" && /\/shows\//.test(path)) {
      say("waiting for the seat map…");
      if (!(await waitFor(() => document.querySelector("[data-seat-id]")))) return finish("seat map didn't load. Pick seats yourself.");
      await sleep(800);
      const blk = pickSeats(cfg.seats);
      if (!blk) return finish("no free seats left for this show.");
      for (const s of blk) { s.el.click(); await sleep(300); }
      const ids = blk.map(s => s.id).join(", ");
      say(`selected ${ids}. Pressing Continue…`);
      const cont = await waitFor(() => clickable(/^\s*continue\b/i), 15000);
      if (!cont) return finish(`selected ${ids}, but couldn't find Continue. Press it yourself.`);
      await chrome.storage.local.set({ stage: "payment" });
      cont.click();
      setTimeout(run, 2000);   // in case Continue opens a step without changing the URL
      return;
    }

    if (stage === "payment") {
      for (let i = 0; i < 3; i++) {
        await sleep(1500);
        if (PAYMENT_URL.test(location.href)) return finish("you're on the payment page. Check the seats and pay yourself.");
        const next = await waitFor(() => clickable(TO_PAYMENT), 8000);
        if (!next) break;
        for (const cb of document.querySelectorAll("input[type=checkbox]:not(:checked)")) {
          const lbl = ((cb.closest("label") || cb.parentElement).innerText || "").toLowerCase();
          if (visible(cb) && /term|agree|condition/.test(lbl)) cb.click();
        }
        say(`pressing "${text(next)}"…`);
        next.click();
      }
      return finish("this is as far as I go. Carry on to payment yourself.");
    }
  } catch (e) {
    say("error: " + e.message);
  } finally {
    busy = false;
  }
}

// The site may change pages without a full reload, so re-run whenever the URL changes.
let lastUrl = location.href;
setInterval(() => { if (location.href !== lastUrl) { lastUrl = location.href; run(); } }, 500);
run();
