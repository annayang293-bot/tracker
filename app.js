const TERM_INDEX_URL = "https://gt-scheduler.github.io/crawler/index.json";
const TERM_DATA_URL = (term) => `https://gt-scheduler.github.io/crawler/${encodeURIComponent(term)}.json`;
const API_TERMS_URL = "/api/terms";
const API_OSCAR_SECTIONS_URL = (term, subject, number) =>
  `/api/oscar-sections?term=${encodeURIComponent(term)}&subject=${encodeURIComponent(subject)}&number=${encodeURIComponent(number)}`;
const API_SEAT_URL = (term, crn, subject = "", number = "") =>
  `/api/seat?term=${encodeURIComponent(term)}&crn=${encodeURIComponent(crn)}&subject=${encodeURIComponent(subject)}&number=${encodeURIComponent(number)}`;
const API_NOTIFY_URL = (title, body) =>
  `/api/notify?title=${encodeURIComponent(title)}&body=${encodeURIComponent(body)}`;

const STORAGE_KEY = "gt-seat-tracker-ui-v2";
const NOTIFICATION_STORAGE_KEY = "gt-seat-tracker-notifications-v1";
const POLL_MS = 60000;
const SUGGEST_MAX = 12;
const NOTIFICATION_WINDOW_MS = 24 * 60 * 60 * 1000;

const state = {
  tracks: [],
  notifications: [],
  intervalId: null,
  catalog: [],
  catalogTerm: null,
  suggestTimer: null,
};

const el = {
  termInput: document.getElementById("termInput"),
  courseInput: document.getElementById("courseInput"),
  sectionFilterInput: document.getElementById("sectionFilterInput"),
  suggestionList: document.getElementById("courseSuggestions"),
  showHiddenInput: document.getElementById("showHiddenInput"),
  hiddenCountText: document.getElementById("hiddenCountText"),
  unhideAllBtn: document.getElementById("unhideAllBtn"),
  addBtn: document.getElementById("addBtn"),
  checkNowBtn: document.getElementById("checkNowBtn"),
  enableNotifBtn: document.getElementById("enableNotifBtn"),
  testNotifBtn: document.getElementById("testNotifBtn"),
  statusText: document.getElementById("statusText"),
  pollText: document.getElementById("pollText"),
  trackRows: document.getElementById("trackRows"),
  emptyText: document.getElementById("emptyText"),
  notifRows: document.getElementById("notifRows"),
  notifEmptyText: document.getElementById("notifEmptyText"),
};

function setStatus(text) {
  el.statusText.textContent = text;
}

function parseTerm(termText) {
  const raw = termText.trim();
  if (/^\d{6}$/.test(raw)) return raw;
  const m = raw.match(/^(\d{4})\s*[-_ ]\s*(spring|summer|fall)$/i);
  if (!m) throw new Error("Term must be like '2026 Fall' or '202608'.");
  const suffix = { spring: "02", summer: "05", fall: "08" }[m[2].toLowerCase()];
  return `${m[1]}${suffix}`;
}

function parseCourseQuery(text) {
  const upper = text.trim().toUpperCase();
  const compact = upper.replace(/\s+/g, "");
  let m = compact.match(/^([A-Z]+)(\d+[A-Z]?)$/);
  if (m) return { subject: m[1], number: m[2] };
  m = upper.match(/^([A-Z]+)\s+(\d+[A-Z]?)$/);
  if (m) return { subject: m[1], number: m[2] };
  throw new Error("Class must look like 'CS 1331' or 'CS1331'.");
}

function parseCourseOrCrn(text) {
  const trimmed = text.trim();
  if (/^\d{5}$/.test(trimmed)) return { type: "crn", crn: trimmed };
  const parsed = parseCourseQuery(trimmed);
  return { type: "course", ...parsed };
}

function normalizeTermForLabel(termCode) {
  const year = termCode.slice(0, 4);
  const season = termCode.slice(4);
  const seasonText = season === "02" ? "Spring" : season === "05" ? "Summer" : season === "08" ? "Fall" : season;
  return `${year} ${seasonText}`;
}

function latestTerm(terms) {
  if (!terms.length) return null;
  return [...terms].sort().at(-1) || null;
}

async function fetchJson(url) {
  let res;
  try {
    res = await fetch(url, { headers: { Accept: "application/json, text/plain, */*" } });
  } catch (err) {
    const hint =
      url.startsWith("/api/")
        ? " API unreachable. Start the app with `python3 server.py` (not `python3 -m http.server`)."
        : "";
    throw new Error(`Failed to fetch ${url}.${hint}`);
  }
  if (!res.ok) {
    let msg = `HTTP ${res.status} for ${url}`;
    try {
      const body = await res.json();
      if (body?.error) msg = body.error;
    } catch (_err) {
      // keep default
    }
    if (url.startsWith("/api/") && res.status === 404) {
      msg += " (API route not found. Start with `python3 server.py`.)";
    }
    throw new Error(msg);
  }
  return res.json();
}

async function checkApiHealth() {
  try {
    await fetchJson(API_TERMS_URL);
    return true;
  } catch (_err) {
    return false;
  }
}

function firstNonEmpty(obj, keys) {
  for (const key of keys) {
    const v = obj?.[key];
    if (v !== undefined && v !== null && String(v).trim()) return String(v).trim();
  }
  return "";
}

function walkSections(node, context, out, term) {
  if (Array.isArray(node)) {
    for (const child of node) walkSections(child, context, out, term);
    return;
  }
  if (node && typeof node === "object") {
    const next = { ...context };
    const subject = firstNonEmpty(node, ["subject", "subj", "subjectCode", "course_subject"]);
    const number = firstNonEmpty(node, [
      "courseNumber",
      "course_number",
      "courseNum",
      "course_num",
      "number",
      "catalogNumber",
      "catalog_number",
    ]);
    const title = firstNonEmpty(node, ["courseTitle", "course_title", "title", "name"]);
    if (subject) next.subject = subject.toUpperCase();
    if (number) next.number = number.toUpperCase();
    if (title) next.title = title;

    const crn = firstNonEmpty(node, ["crn", "CRN"]);
    if (crn) {
      const section = firstNonEmpty(node, ["section", "sectionCode", "section_code", "seq"]);
      out.push({
        term,
        crn,
        subject: next.subject || "",
        number: next.number || "",
        section,
        title: next.title || "",
      });
    }

    for (const value of Object.values(node)) walkSections(value, next, out, term);
  }
}

function dedupeSections(sections) {
  const seen = new Set();
  const deduped = [];
  for (const sec of sections) {
    const key = `${sec.term}-${sec.crn}`;
    if (seen.has(key)) continue;
    seen.add(key);
    deduped.push(sec);
  }
  return deduped;
}

function sectionLabel(sec) {
  const chunks = [`${sec.subject} ${sec.number}`.trim()];
  if (sec.section) chunks.push(sec.section);
  if (sec.title) chunks.push(`- ${sec.title}`);
  chunks.push(`(CRN ${sec.crn})`);
  return chunks.join(" ");
}

function inferCourseFromLabel(label) {
  const m = String(label || "").toUpperCase().match(/\b([A-Z]{2,10})\s+(\d+[A-Z]?)\b/);
  if (!m) return { subject: "", number: "" };
  return { subject: m[1], number: m[2] };
}

function normalizeTrack(raw) {
  const fromLabel = inferCourseFromLabel(raw.label);
  return {
    id: String(raw.id || `${raw.term || ""}-${raw.crn || ""}`),
    term: String(raw.term || ""),
    crn: String(raw.crn || ""),
    label: String(raw.label || `CRN ${raw.crn || ""}`),
    subject: String(raw.subject || fromLabel.subject || ""),
    number: String(raw.number || fromLabel.number || ""),
    section: String(raw.section || ""),
    title: String(raw.title || ""),
    instructor: String(raw.instructor || ""),
    hidden: raw.hidden === true,
    lastOpen: raw.lastOpen === true ? true : raw.lastOpen === false ? false : null,
    lastRemaining: typeof raw.lastRemaining === "number" ? raw.lastRemaining : null,
    waitCapacity: typeof raw.waitCapacity === "number" ? raw.waitCapacity : null,
    waitActual: typeof raw.waitActual === "number" ? raw.waitActual : null,
    waitAvailable: typeof raw.waitAvailable === "number" ? raw.waitAvailable : null,
    lastCheckedAt: raw.lastCheckedAt || null,
    lastError: raw.lastError ? String(raw.lastError) : null,
  };
}

function loadTracks() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY) || localStorage.getItem("gt-seat-tracker-ui-v1");
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.map(normalizeTrack).filter((t) => t.term && t.crn);
  } catch (_err) {
    return [];
  }
}

function saveTracks() {
  localStorage.setItem(STORAGE_KEY, JSON.stringify(state.tracks));
}

function normalizeNotification(raw) {
  return {
    id: String(raw.id || `${raw.timestamp || ""}-${raw.crn || ""}`),
    timestamp: String(raw.timestamp || ""),
    term: String(raw.term || ""),
    classLabel: String(raw.classLabel || ""),
    section: String(raw.section || ""),
    crn: String(raw.crn || ""),
    lecturer: String(raw.lecturer || ""),
    fromRemaining: typeof raw.fromRemaining === "number" ? raw.fromRemaining : null,
    toRemaining: typeof raw.toRemaining === "number" ? raw.toRemaining : null,
  };
}

function loadNotifications() {
  try {
    const raw = localStorage.getItem(NOTIFICATION_STORAGE_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.map(normalizeNotification).filter((n) => n.timestamp && n.crn);
  } catch (_err) {
    return [];
  }
}

function saveNotifications() {
  localStorage.setItem(NOTIFICATION_STORAGE_KEY, JSON.stringify(state.notifications));
}

function pruneNotifications(nowIso = new Date().toISOString()) {
  const nowMs = new Date(nowIso).getTime();
  if (Number.isNaN(nowMs)) return;
  const cutoff = nowMs - NOTIFICATION_WINDOW_MS;
  state.notifications = state.notifications.filter((n) => {
    const ts = new Date(n.timestamp).getTime();
    return !Number.isNaN(ts) && ts >= cutoff;
  });
}

function addSeatChangeNotification(track, fromRemaining, toRemaining, nowIso) {
  const classLabel = track.subject && track.number ? `${track.subject} ${track.number}` : track.label || "Unknown Class";
  const lecturer = track.instructor ? track.instructor : "TBA";
  state.notifications.unshift(
    normalizeNotification({
      id: `${nowIso}-${track.term}-${track.crn}`,
      timestamp: nowIso,
      term: track.term,
      classLabel,
      section: track.section || "-",
      crn: track.crn,
      lecturer,
      fromRemaining,
      toRemaining,
    })
  );
}

function escapeHtml(str) {
  return String(str)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function formatDateTime(iso) {
  if (!iso) return "-";
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? "-" : date.toLocaleString();
}

function badgeHtml(isOpen) {
  if (isOpen === true) return '<span class="badge badge-open">Open</span>';
  if (isOpen === false) return '<span class="badge badge-closed">Closed/Full</span>';
  return '<span class="badge badge-unknown">Unknown</span>';
}

function sectionResultText(track) {
  const sec = track.section ? ` ${track.section}` : "";
  const status = track.lastOpen === true ? "Open" : track.lastOpen === false ? "Closed/Full" : "Unknown";
  const remaining = typeof track.lastRemaining === "number" ? `, remaining ${track.lastRemaining}` : "";
  const error = track.lastError ? `, error: ${track.lastError}` : "";
  const lecturer = track.instructor ? track.instructor : "TBA";
  let waitlist = "Waitlist: TBA";
  if (typeof track.waitAvailable === "number") {
    waitlist = `Waitlist remaining ${track.waitAvailable}`;
    if (typeof track.waitActual === "number" && typeof track.waitCapacity === "number") {
      waitlist += ` (${track.waitActual}/${track.waitCapacity})`;
    }
  } else if (typeof track.waitActual === "number" && typeof track.waitCapacity === "number") {
    waitlist = `Waitlist ${track.waitActual}/${track.waitCapacity}`;
  }
  return `${track.crn}${sec}: ${status}${remaining} | ${waitlist} | Lecturer: ${lecturer}${error}`;
}

function trackGroupKey(t) {
  if (t.subject && t.number) return `${t.term}-${t.subject}-${t.number}`;
  return `${t.term}-CRN-${t.crn}`;
}

function parseFilterTerms(raw) {
  return String(raw || "")
    .toUpperCase()
    .split(",")
    .map((x) => x.trim())
    .filter(Boolean);
}

function trackMatchesFilter(track, terms) {
  if (!terms.length) return true;
  const section = String(track.section || "").toUpperCase();
  const crn = String(track.crn || "").toUpperCase();
  return terms.some((term) => section.includes(term) || crn.includes(term));
}

function buildGroups() {
  const map = new Map();
  for (const track of state.tracks) {
    const key = trackGroupKey(track);
    const existing = map.get(key);
    if (existing) {
      existing.items.push(track);
    } else {
      map.set(key, { key, term: track.term, subject: track.subject, number: track.number, items: [track] });
    }
  }
  return [...map.values()]
    .map((g) => {
      const term = g.term;
      const label = g.subject && g.number ? `${g.subject} ${g.number}` : `CRN ${g.items[0].crn}`;
      const openAny = g.items.some((x) => x.lastOpen === true);
      const known = g.items.filter((x) => x.lastOpen !== null);
      const closedAll = known.length === g.items.length && g.items.length > 0 && g.items.every((x) => x.lastOpen === false);
      const status = openAny ? true : closedAll ? false : null;

      let remaining = null;
      const remainingVals = g.items.map((x) => x.lastRemaining).filter((x) => typeof x === "number");
      if (remainingVals.length) remaining = remainingVals.reduce((a, b) => a + b, 0);

      let lastCheckedAt = null;
      for (const x of g.items) {
        if (!x.lastCheckedAt) continue;
        if (!lastCheckedAt || x.lastCheckedAt > lastCheckedAt) lastCheckedAt = x.lastCheckedAt;
      }

      const errorCount = g.items.filter((x) => x.lastError).length;
      return {
        key: g.key,
        term,
        label,
        status,
        remaining,
        sections: g.items.length,
        lastCheckedAt,
        errorCount,
        items: g.items
          .slice()
          .sort((a, b) => {
            const aKey = `${a.section || ""}-${a.crn}`;
            const bKey = `${b.section || ""}-${b.crn}`;
            return aKey.localeCompare(bKey);
          }),
      };
    })
    .sort((a, b) => a.label.localeCompare(b.label));
}

function render() {
  el.trackRows.innerHTML = "";
  const showHidden = el.showHiddenInput?.checked === true;
  const filterTerms = parseFilterTerms(el.sectionFilterInput?.value || "");
  const groups = buildGroups();
  const hiddenCount = state.tracks.filter((t) => t.hidden).length;
  if (el.hiddenCountText) {
    el.hiddenCountText.textContent = `Hidden sections: ${hiddenCount}`;
  }
  if (!groups.length) {
    el.emptyText.style.display = "block";
    renderNotifications();
    return;
  }
  el.emptyText.style.display = "none";
  let visibleGroups = 0;

  for (const g of groups) {
    const visibleItems = g.items.filter((item) => (showHidden || !item.hidden) && trackMatchesFilter(item, filterTerms));
    if (!visibleItems.length) continue;
    visibleGroups += 1;

    const card = document.createElement("article");
    card.className = "track-card";
    const openAny = visibleItems.some((x) => x.lastOpen === true);
    const known = visibleItems.filter((x) => x.lastOpen !== null);
    const closedAll = known.length === visibleItems.length && visibleItems.length > 0 && visibleItems.every((x) => x.lastOpen === false);
    const visibleStatus = openAny ? true : closedAll ? false : null;
    const remainVals = visibleItems.map((x) => x.lastRemaining).filter((x) => typeof x === "number");
    const remainText = remainVals.length ? String(remainVals.reduce((a, b) => a + b, 0)) : "-";
    const errorCount = visibleItems.filter((x) => x.lastError).length;
    let lastCheckedAt = null;
    for (const item of visibleItems) {
      if (!item.lastCheckedAt) continue;
      if (!lastCheckedAt || item.lastCheckedAt > lastCheckedAt) lastCheckedAt = item.lastCheckedAt;
    }
    const checkedText = errorCount > 0 ? `${formatDateTime(lastCheckedAt)} (${errorCount} errors)` : formatDateTime(lastCheckedAt);
    const sectionSummary = visibleItems
      .map((item) => {
        const text = sectionResultText(item);
        const isNonZeroRemaining = typeof item.lastRemaining === "number" && item.lastRemaining !== 0;
        const isWaitlistBlue =
          typeof item.lastRemaining === "number" &&
          item.lastRemaining === 0 &&
          typeof item.waitAvailable === "number" &&
          item.waitAvailable !== 0;
        let cls = "section-item";
        if (isNonZeroRemaining) cls += " section-item-red";
        else if (isWaitlistBlue) cls += " section-item-blue";
        return `
          <label class="section-line">
            <input
              type="checkbox"
              class="section-hide-toggle"
              data-track-id="${escapeHtml(item.id)}"
              ${item.hidden ? "checked" : ""}
            />
            <span class="${cls}">${escapeHtml(text)}</span>
          </label>
        `;
      })
      .join('<div class="section-sep" aria-hidden="true"></div>');
    card.innerHTML = `
      <div class="track-card-head">
        <div class="track-card-title">${escapeHtml(g.label)}</div>
        <div class="track-card-term">${escapeHtml(g.term)}</div>
        <button class="deleteBtn" data-group="${escapeHtml(g.key)}">Delete</button>
      </div>
      <div class="track-meta">
        <div class="chip">${badgeHtml(visibleStatus)}</div>
        <div class="chip"><strong>Remaining:</strong> ${escapeHtml(remainText)}</div>
        <div class="chip"><strong>Sections:</strong> ${escapeHtml(String(visibleItems.length))}</div>
        <div class="chip"><strong>Last Checked:</strong> ${escapeHtml(checkedText)}</div>
      </div>
      <div class="track-sections">${sectionSummary}</div>
    `;
    el.trackRows.appendChild(card);
  }
  if (visibleGroups === 0) {
    el.emptyText.textContent = "No tracked sections match your filter.";
    el.emptyText.style.display = "block";
  } else {
    el.emptyText.textContent = "No tracked classes yet.";
    el.emptyText.style.display = "none";
  }
  renderNotifications();
}

function renderNotifications() {
  el.notifRows.innerHTML = "";
  if (!state.notifications.length) {
    el.notifEmptyText.style.display = "block";
    return;
  }
  el.notifEmptyText.style.display = "none";

  for (const n of state.notifications) {
    const card = document.createElement("article");
    card.className = "notif-card";
    card.innerHTML = `
      <div class="notif-time">${escapeHtml(formatDateTime(n.timestamp))}</div>
      <div class="notif-main">
        <strong>${escapeHtml(n.classLabel)}</strong>
        <span>Section ${escapeHtml(n.section || "-")} | CRN ${escapeHtml(n.crn)}</span>
      </div>
      <div class="notif-change">${escapeHtml(`${n.fromRemaining} -> ${n.toRemaining}`)}</div>
      <div class="notif-lecturer">${escapeHtml(n.lecturer || "TBA")}</div>
    `;
    el.notifRows.appendChild(card);
  }
}

function deleteTrackGroup(groupKey) {
  const oldLen = state.tracks.length;
  state.tracks = state.tracks.filter((t) => trackGroupKey(t) !== groupKey);
  if (state.tracks.length !== oldLen) {
    saveTracks();
    render();
    const removed = oldLen - state.tracks.length;
    setStatus(`Removed ${removed} section(s) in that class track.`);
  }
}

function setTrackHidden(trackId, hidden) {
  const item = state.tracks.find((t) => t.id === trackId);
  if (!item) return;
  item.hidden = Boolean(hidden);
  saveTracks();
  if (item.hidden) {
    setStatus("Section hidden. Enable 'Show hidden sections' or click 'Unhide All' to restore.");
  }
  render();
}

function unhideAllTracks() {
  let changed = 0;
  for (const track of state.tracks) {
    if (track.hidden) {
      track.hidden = false;
      changed += 1;
    }
  }
  if (changed > 0) {
    saveTracks();
    render();
    setStatus(`Restored ${changed} hidden section(s).`);
  } else {
    setStatus("No hidden sections to restore.");
  }
}

async function getAvailableTerms() {
  try {
    const idx = await fetchJson(API_TERMS_URL);
    return Array.isArray(idx?.terms) ? idx.terms.map(String) : [];
  } catch (_err) {
    const idx = await fetchJson(TERM_INDEX_URL);
    return Array.isArray(idx?.terms) ? idx.terms.map(String) : [];
  }
}

async function loadSuggestionCatalog() {
  try {
    const terms = await getAvailableTerms();
    if (!terms.length) return;

    let selected;
    try {
      selected = parseTerm(el.termInput.value);
    } catch (_err) {
      selected = null;
    }

    const termToUse = selected && terms.includes(selected) ? selected : latestTerm(terms);
    if (!termToUse) return;
    if (state.catalogTerm === termToUse && state.catalog.length) return;

    const data = await fetchJson(TERM_DATA_URL(termToUse));
    const sections = [];
    walkSections(data, {}, sections, termToUse);

    const byCourse = new Map();
    for (const sec of dedupeSections(sections)) {
      if (!sec.subject || !sec.number) continue;
      const key = `${sec.subject}-${sec.number}`;
      if (!byCourse.has(key)) byCourse.set(key, { subject: sec.subject, number: sec.number, title: sec.title || "" });
    }

    state.catalog = [...byCourse.values()].sort((a, b) => {
      const aKey = `${a.subject} ${a.number}`;
      const bKey = `${b.subject} ${b.number}`;
      return aKey.localeCompare(bKey);
    });
    state.catalogTerm = termToUse;
  } catch (_err) {
    // Suggestions are best-effort only.
  }
}

function applySuggestions() {
  const input = el.courseInput.value.trim().toUpperCase();
  if (!input || /^\d{1,5}$/.test(input)) {
    el.suggestionList.innerHTML = "";
    return;
  }

  const m = input.match(/^([A-Z]{1,10})\s*(\d*)$/);
  if (!m) {
    el.suggestionList.innerHTML = "";
    return;
  }

  const subjQuery = m[1];
  const numQuery = m[2] || "";

  const picks = state.catalog
    .filter((c) => c.subject.startsWith(subjQuery) && (!numQuery || c.number.startsWith(numQuery)))
    .slice(0, SUGGEST_MAX);

  el.suggestionList.innerHTML = picks
    .map((c) => {
      const value = `${c.subject} ${c.number}`;
      const title = c.title ? ` - ${c.title}` : "";
      return `<option value="${escapeHtml(value)}">${escapeHtml(value + title)}</option>`;
    })
    .join("");
}

function scheduleSuggestions() {
  if (state.suggestTimer) clearTimeout(state.suggestTimer);
  state.suggestTimer = setTimeout(() => {
    applySuggestions();
  }, 120);
}

async function addCourseTrack() {
  const courseText = el.courseInput.value.trim();
  if (!courseText) {
    setStatus("Enter a class name (CS 1331) or a 5-digit CRN.");
    return;
  }

  let termCode;
  let parsedInput;
  try {
    termCode = parseTerm(el.termInput.value);
    parsedInput = parseCourseOrCrn(courseText);
  } catch (err) {
    setStatus(err.message);
    return;
  }

  if (parsedInput.type === "crn") {
    const exists = state.tracks.some((t) => t.term === termCode && t.crn === parsedInput.crn);
    if (exists) {
      setStatus(`CRN ${parsedInput.crn} is already tracked for ${termCode}.`);
      return;
    }

    state.tracks.push(
      normalizeTrack({
        id: `${termCode}-${parsedInput.crn}`,
        term: termCode,
        crn: parsedInput.crn,
        label: `CRN ${parsedInput.crn}`,
        instructor: "",
      })
    );
    saveTracks();
    render();
    setStatus(`Added CRN ${parsedInput.crn}.`);
    el.courseInput.value = "";
    await checkAllTracks();
    return;
  }

  setStatus(`Searching sections for ${parsedInput.subject} ${parsedInput.number}...`);

  try {
    const terms = await getAvailableTerms();
    let matches = [];

    if (terms.includes(termCode)) {
      const termData = await fetchJson(TERM_DATA_URL(termCode));
      const sections = [];
      walkSections(termData, {}, sections, termCode);
      matches = dedupeSections(sections).filter(
        (s) => s.subject.toUpperCase() === parsedInput.subject && s.number.toUpperCase() === parsedInput.number
      );
    } else {
      const lookup = await fetchJson(API_OSCAR_SECTIONS_URL(termCode, parsedInput.subject, parsedInput.number));
      matches = Array.isArray(lookup?.sections) ? lookup.sections : [];
      const sourceLabel = lookup?.source === "banner" ? "Banner class search" : "OSCAR fallback";
      const latest = latestTerm(terms);
      const latestText = latest ? `${normalizeTermForLabel(latest)} (${latest})` : "unknown";
      setStatus(
        `GT Scheduler term file for ${normalizeTermForLabel(termCode)} (${termCode}) is unavailable; using ${sourceLabel}. Latest listed term: ${latestText}.`
      );
    }

    if (!matches.length) {
      setStatus(`No sections found for ${parsedInput.subject} ${parsedInput.number} in ${termCode}.`);
      return;
    }

    let added = 0;
    for (const sec of matches) {
      const exists = state.tracks.some((t) => t.term === String(sec.term) && t.crn === String(sec.crn));
      if (exists) continue;
      state.tracks.push(
        normalizeTrack({
          id: `${sec.term}-${sec.crn}`,
          term: String(sec.term),
          crn: String(sec.crn),
          label: sectionLabel(sec),
          subject: sec.subject,
          number: sec.number,
          section: sec.section,
          title: sec.title,
          instructor: sec.instructor || "",
        })
      );
      added += 1;
    }

    saveTracks();
    render();

    if (!added) {
      setStatus(`All sections for ${parsedInput.subject} ${parsedInput.number} were already tracked.`);
      return;
    }

    setStatus(`Added ${added} section(s) for ${parsedInput.subject} ${parsedInput.number}.`);
    el.courseInput.value = "";
    await checkAllTracks();
  } catch (err) {
    setStatus(`Failed to add class: ${err.message}`);
  }
}

async function fetchSeatState(term, crn, subject = "", number = "") {
  return fetchJson(API_SEAT_URL(term, crn, subject, number));
}

async function checkAllTracks() {
  if (!state.tracks.length) {
    render();
    return;
  }

  setStatus(`Checking ${state.tracks.length} tracked section(s)...`);
  const now = new Date().toISOString();
  let newlyOpened = 0;
  let failures = 0;

  for (const t of state.tracks) {
    try {
      const prev = t.lastOpen;
      const prevRemaining = typeof t.lastRemaining === "number" ? t.lastRemaining : null;
      const prevWaitCapacity = typeof t.waitCapacity === "number" ? t.waitCapacity : null;
      const prevWaitActual = typeof t.waitActual === "number" ? t.waitActual : null;
      const prevWaitAvailable = typeof t.waitAvailable === "number" ? t.waitAvailable : null;
      const result = await fetchSeatState(t.term, t.crn, t.subject, t.number);
      t.lastOpen = result.isOpen === true ? true : result.isOpen === false ? false : null;
      t.lastRemaining = typeof result.remaining === "number" ? result.remaining : null;
      t.waitCapacity = typeof result.waitCapacity === "number" ? result.waitCapacity : null;
      t.waitActual = typeof result.waitActual === "number" ? result.waitActual : null;
      t.waitAvailable = typeof result.waitAvailable === "number" ? result.waitAvailable : null;
      if (result.instructor && typeof result.instructor === "string") {
        t.instructor = result.instructor;
      }
      t.lastCheckedAt = now;
      t.lastError = null;

      const hadNoSeatsBefore =
        prevRemaining === 0 || (prev === false && (prevRemaining === null || prevRemaining <= 0));
      const hasMoreThanOneSeatNow = typeof t.lastRemaining === "number" && t.lastRemaining > 1;
      if (hadNoSeatsBefore && hasMoreThanOneSeatNow) {
        addSeatChangeNotification(t, 0, t.lastRemaining, now);
      }

      const hasWaitlistNow = typeof t.waitCapacity === "number" && t.waitCapacity > 0;
      const hadNoWaitlistSpotsBefore =
        prevWaitAvailable === 0 ||
        (typeof prevWaitCapacity === "number" &&
          prevWaitCapacity > 0 &&
          typeof prevWaitActual === "number" &&
          prevWaitActual >= prevWaitCapacity);
      const waitlistSpotOpened =
        hasWaitlistNow &&
        hadNoWaitlistSpotsBefore &&
        typeof t.waitAvailable === "number" &&
        t.waitAvailable > 0;

      const noWaitlistNow =
        typeof t.waitCapacity === "number" &&
        typeof t.waitActual === "number" &&
        t.waitCapacity === 0 &&
        t.waitActual === 0;
      const noWaitlistBefore =
        typeof prevWaitCapacity === "number" &&
        typeof prevWaitActual === "number" &&
        prevWaitCapacity === 0 &&
        prevWaitActual === 0;
      const firstSeatOpenedWithoutWaitlist =
        noWaitlistNow &&
        (noWaitlistBefore || (prevWaitCapacity === null && prevWaitActual === null)) &&
        prevRemaining === 0 &&
        typeof t.lastRemaining === "number" &&
        t.lastRemaining > 0;

      if (waitlistSpotOpened) {
        newlyOpened += 1;
        fireNotification("Waitlist Spot Opened", `${t.label} now has waitlist availability.`);
      } else if (firstSeatOpenedWithoutWaitlist) {
        newlyOpened += 1;
        fireNotification("Seat Opened", `${t.label} changed from 0 to ${t.lastRemaining} remaining seat(s).`);
      }
    } catch (err) {
      failures += 1;
      t.lastCheckedAt = now;
      t.lastError = err.message || "Seat check failed";
    }
  }

  pruneNotifications(now);
  saveTracks();
  saveNotifications();
  render();

  if (newlyOpened > 0) {
    setStatus(`Checked. ${newlyOpened} section(s) just opened.${failures ? ` ${failures} failed.` : ""}`);
    return;
  }
  if (failures > 0) {
    setStatus(`Checked ${state.tracks.length} section(s). ${failures} seat check(s) failed.`);
    return;
  }
  setStatus(`Checked ${state.tracks.length} section(s).`);
}

function fireNotification(title, body) {
  // Browser notification path (best effort)
  if ("Notification" in window) {
    if (Notification.permission === "granted") {
      new Notification(title, { body });
    } else if (Notification.permission === "default") {
      Notification.requestPermission().then((permission) => {
        if (permission === "granted") new Notification(title, { body });
      });
    }
  }

  // Native macOS fallback via local server (best effort)
  fetch(API_NOTIFY_URL(title, body)).catch(() => {});
}

function getNotificationPermissionText() {
  if (!("Notification" in window)) return "unsupported";
  return Notification.permission;
}

function updateNotificationButtons() {
  if (!el.enableNotifBtn) return;
  const perm = getNotificationPermissionText();
  if (perm === "granted") {
    el.enableNotifBtn.textContent = "Notifications Enabled";
    el.enableNotifBtn.disabled = true;
  } else if (perm === "denied") {
    el.enableNotifBtn.textContent = "Notifications Blocked";
    el.enableNotifBtn.disabled = true;
  } else if (perm === "unsupported") {
    el.enableNotifBtn.textContent = "Notifications Unsupported";
    el.enableNotifBtn.disabled = true;
  } else {
    el.enableNotifBtn.textContent = "Enable Notifications";
    el.enableNotifBtn.disabled = false;
  }
}

function startPolling() {
  if (state.intervalId) clearInterval(state.intervalId);
  state.intervalId = setInterval(() => {
    checkAllTracks();
  }, POLL_MS);
  el.pollText.textContent = `Polling every ${Math.floor(POLL_MS / 1000)}s.`;
}

function wireEvents() {
  el.addBtn.addEventListener("click", addCourseTrack);
  el.courseInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") addCourseTrack();
  });
  el.courseInput.addEventListener("input", scheduleSuggestions);
  el.sectionFilterInput.addEventListener("input", () => {
    render();
  });
  el.showHiddenInput.addEventListener("change", () => {
    render();
  });
  if (el.unhideAllBtn) {
    el.unhideAllBtn.addEventListener("click", unhideAllTracks);
  }
  el.termInput.addEventListener("change", async () => {
    state.catalog = [];
    state.catalogTerm = null;
    await loadSuggestionCatalog();
    applySuggestions();
  });

  el.checkNowBtn.addEventListener("click", checkAllTracks);
  if (el.enableNotifBtn) {
    el.enableNotifBtn.addEventListener("click", async () => {
      if (!("Notification" in window)) {
        setStatus("This browser does not support notifications.");
        return;
      }
      const perm = await Notification.requestPermission();
      updateNotificationButtons();
      if (perm === "granted") {
        setStatus("Notifications enabled.");
        fireNotification("GT Seat Tracker", "Notifications are enabled.");
      } else if (perm === "denied") {
        setStatus("Notifications blocked. Enable them in browser settings for this site.");
      } else {
        setStatus("Notification permission not granted.");
      }
    });
  }
  if (el.testNotifBtn) {
    el.testNotifBtn.addEventListener("click", () => {
      const perm = getNotificationPermissionText();
      if (perm !== "granted") {
        setStatus(`Notifications are ${perm}. Click Enable Notifications first.`);
        return;
      }
      fireNotification("GT Seat Tracker Test", "Test notification sent.");
      setStatus("Test notification sent.");
    });
  }
  el.trackRows.addEventListener("click", (e) => {
    const btn = e.target.closest("button.deleteBtn");
    if (!btn) return;
    deleteTrackGroup(btn.dataset.group);
  });
  el.trackRows.addEventListener("change", (e) => {
    const box = e.target.closest("input.section-hide-toggle");
    if (!box) return;
    setTrackHidden(box.dataset.trackId, box.checked);
  });
}

async function init() {
  state.tracks = loadTracks();
  state.notifications = loadNotifications();
  pruneNotifications();
  saveNotifications();
  wireEvents();
  updateNotificationButtons();
  render();
  startPolling();
  const apiOk = await checkApiHealth();
  if (!apiOk) {
    setStatus("Data API unreachable. Run `python3 server.py`, then hard refresh.");
  }
  await loadSuggestionCatalog();
  applySuggestions();
  checkAllTracks();
}

init();
