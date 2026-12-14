const DEFAULTS = { movie: "Spider-Man: Brand New Day", branch: "Centrepoint", seats: 10, from: "00:00", format: "any" };
const $ = id => document.getElementById(id);

chrome.storage.local.get(["cfg", "armed", "status"], ({ cfg, armed, status }) => {
  cfg = { ...DEFAULTS, ...(cfg || {}) };
  for (const k of Object.keys(DEFAULTS)) $(k).value = cfg[k];
  $("status").textContent = armed ? "Running: " + (status || "") : (status || "Stopped");
});

$("start").onclick = async () => {
  const cfg = {};
  for (const k of Object.keys(DEFAULTS)) cfg[k] = k === "seats" ? +$(k).value : $(k).value.trim();
  await chrome.storage.local.set({ cfg, armed: true, stage: "search", status: "starting" });
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  await chrome.tabs.update(tab.id, { url: "https://starcineplex.com/showtimes" });
  window.close();
};

$("stop").onclick = async () => {
  await chrome.storage.local.set({ armed: false, status: "Stopped" });
  $("status").textContent = "Stopped";
};
