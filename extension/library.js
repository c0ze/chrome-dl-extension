// The Library Check page: starts a scan of the download folder and shows what
// it found: broken videos and sets of duplicates, with removal of files.

import { findHandleEntry, formatBytes, formatDuration, scanSummary, twitterProfileUrl } from "./grouping.js";
import { createPlayer, playerLabel } from "./player.js";

const HOST_NAME = "dev.arda.ytdlp_host";
// A duplicate is only deleted while another copy of it stays: this page may
// show a set whose other copies were removed since the scan.
const KEPT_LAST_COPY = "No other copy is left, so this is not a duplicate any more. Scan the library again.";
const PAGE_SIZE = 40;
const POLL_MS = 2000;
const THUMBNAIL_BATCH = 24;

const TABS = {
  broken: "Files that are empty, unreadable or cut short. Check one before removing it; a broken file is usually worth downloading again.",
  identical: "Byte-for-byte the same video saved more than once. The first copy of each set is kept.",
  similar: "The same length and the same pictures, so most likely one video at different qualities. The largest picture is listed first. Play them before removing anything.",
};

const elements = Object.fromEntries(
  [
    "message", "player", "scan-summary", "library-root", "scan-button", "scan-progress", "scan-fill",
    "tab-broken", "tab-identical", "tab-similar", "bulk-button", "tab-hint", "report-list", "more-button",
  ].map((id) => [id, document.getElementById(id)])
);

let status = { state: "never" };
let tab = "identical";
let items = [];
let total = 0;
let pollTimer = null;
let loadTicket = 0;
let loadingMore = false;
let thumbnailsInFlight = false;
let thumbnailsPending = false;
let playerName = playerLabel("");
let inlinePlayer = null;
let knownHandles = [];
const thumbnails = new Map();
const missingThumbnails = new Set();

function showMessage(kind, text) {
  elements.message.className = `message ${kind}`;
  elements.message.textContent = text;
}

function callHost(payload) {
  return new Promise((resolve, reject) => {
    chrome.runtime.sendNativeMessage(HOST_NAME, payload, (response) => {
      if (chrome.runtime.lastError) {
        reject(new Error(chrome.runtime.lastError.message));
        return;
      }
      resolve(response);
    });
  });
}

async function hostAction(payload, failure) {
  const response = await callHost(payload);
  if (!response?.ok) {
    throw new Error(response?.error || failure);
  }
  return response;
}

function makeButton(label, title, extraClass, onClick) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = `download-action-button ${extraClass}`.trim();
  button.textContent = label;
  button.title = title;
  button.addEventListener("click", onClick);
  return button;
}

function getPlayer() {
  inlinePlayer ??= createPlayer({ root: elements.player, playerName });
  return inlinePlayer;
}

function libraryHandle(relative) {
  const parts = String(relative || "").split("/").filter(Boolean);
  return parts.length >= 2 ? parts[parts.length - 2] : "";
}

function knownProfileUrl(relative) {
  const rel = String(relative || "").replace(/^\/+/, "");
  for (const entry of knownHandles) {
    for (const folder of entry.folders || []) {
      const prefix = folder.group ? `${folder.group}/${folder.name}` : folder.name;
      if (prefix && rel.startsWith(`${prefix}/`)) {
        return twitterProfileUrl(entry.handle);
      }
    }
  }
  const entry = findHandleEntry(knownHandles, libraryHandle(rel));
  return entry ? twitterProfileUrl(entry.handle) : null;
}

function playFiles(paths, index) {
  const root = String(status.library_root || "").replace(/\/+$/, "");
  if (!root || !elements.player) {
    void fileAction("play_library_file", paths[index]);
    return;
  }
  const queue = paths.map((relative) => ({
    path: `${root}/${relative}`,
    title: libraryHandle(relative),
    profileUrl: knownProfileUrl(relative),
    favorite: false,
    relative,
  }));
  let removedAny = false;
  const openedTab = tab;
  getPlayer().open(queue, index, {
    toggleFavorite: async (entry) => {
      const response = await hostAction(
        { type: "set_favorite", relative: entry.relative, favorite: !entry.favorite },
        "Could not change the favorite."
      );
      return Boolean(response.favorite);
    },
    getTags: (entry) => hostAction({ type: "get_video_tags", relative: entry.relative }, "Could not load tags."),
    setTags: (entry, tags) =>
      hostAction({ type: "set_video_tags", relative: entry.relative, tags }, "Could not save tags."),
    remove: async (entry) => {
      if (!window.confirm("Delete this video from disk? Removed videos are listed on the downloads screen.")) {
        return false;
      }
      const response = await hostAction(
        { type: "remove_library_files", reason: openedTab === "broken" ? "broken" : "duplicate", paths: [entry.relative] },
        "The file could not be removed."
      );
      if (response.kept) {
        throw new Error(KEPT_LAST_COPY);
      }
      removedAny = true;
      showMessage("success", "Deleted 1 file. It is listed under Removed on the downloads screen.");
      return true;
    },
    external: (entry) => {
      void fileAction("play_library_file", entry.relative);
    },
    closed: () => {
      if (removedAny) {
        void refreshStatus({ reload: false }).then(() => loadReport());
      }
    },
  });
}

function fileActions(path, onPlay) {
  const actions = document.createElement("div");
  actions.className = "download-actions";
  actions.append(
    makeButton("Play", "Play this video here", "", onPlay),
    makeButton(playerName, "Open this video in the configured player", "button-muted-small", () => {
      void fileAction("play_library_file", path);
    }),
    makeButton("Folder", "Open the containing folder", "button-muted-small", () => {
      void fileAction("open_library_folder", path);
    }),
    makeButton("Remove", "Delete this video from disk; it is listed under Removed", "button-danger", () => {
      void remove([path]);
    })
  );
  return actions;
}

function makeBrokenItem(item, index) {
  const row = document.createElement("article");
  row.className = "download-item";
  const main = document.createElement("div");
  main.className = "download-main";
  const title = document.createElement("p");
  title.className = "download-title";
  title.textContent = item.path;
  main.append(
    title,
    fileActions(item.path, () => playFiles(items.map((entry) => entry.path), index))
  );
  const error = document.createElement("p");
  error.className = "download-error";
  error.textContent = `${formatBytes(item.size)}: ${item.error}`;
  row.append(main, error);
  return row;
}

function makeFileTile(file, keep, groupPaths, index) {
  const tile = document.createElement("article");
  tile.className = "download-tile";

  const picture = document.createElement("div");
  picture.className = "tile-picture playable";
  const data = thumbnails.get(file.thumb);
  if (data) {
    const image = document.createElement("img");
    image.src = `data:image/jpeg;base64,${data}`;
    image.alt = "";
    picture.append(image);
  } else {
    picture.textContent = "No preview";
  }
  picture.addEventListener("click", () => playFiles(groupPaths, index));
  if (keep) {
    const badge = document.createElement("span");
    badge.className = "download-status complete";
    badge.textContent = "Keep";
    picture.append(badge);
  }

  const body = document.createElement("div");
  body.className = "tile-body";
  const title = document.createElement("p");
  title.className = "download-title file-path";
  title.textContent = file.path;
  title.title = file.path;
  const meta = document.createElement("div");
  meta.className = "download-meta";
  for (const text of [formatBytes(file.size), `${file.width}×${file.height}`, formatDuration(file.duration)]) {
    const part = document.createElement("span");
    part.textContent = text;
    meta.append(part);
  }
  body.append(title, meta, fileActions(file.path, () => playFiles(groupPaths, index)));
  tile.append(picture, body);
  return tile;
}

function makeGroup(group) {
  const card = document.createElement("section");
  card.className = "download-group";
  const head = document.createElement("div");
  head.className = "group-head";
  const extras = group.files.slice(1);
  const summary = document.createElement("span");
  summary.className = "group-summary";
  summary.textContent = `${group.files.length} copies, ${formatBytes(extras.reduce((sum, file) => sum + file.size, 0))} extra`;
  head.append(
    summary,
    makeButton(
      extras.length === 1 ? "Remove the Other" : `Remove the Other ${extras.length}`,
      "Keep the first copy and delete the rest from disk",
      "button-danger group-check",
      () => {
        void remove(extras.map((file) => file.path));
      }
    )
  );
  const files = document.createElement("div");
  files.className = "group-items tiles";
  const groupPaths = group.files.map((file) => file.path);
  group.files.forEach((file, index) => files.append(makeFileTile(file, index === 0, groupPaths, index)));
  card.append(head, files);
  return card;
}

function render() {
  const running = status.state === "running";
  elements["scan-summary"].textContent = scanSummary(status);
  elements["library-root"].textContent = status.library_root || "";
  elements["scan-button"].disabled = running;
  elements["scan-button"].textContent = running ? "Scanning…" : "Scan Library";
  elements["scan-progress"].classList.toggle("hidden", !running);
  elements["scan-fill"].style.width = running && status.total ? `${(100 * status.done) / status.total}%` : "0%";

  for (const name of Object.keys(TABS)) {
    elements[`tab-${name}`].classList.toggle("active", name === tab);
  }
  const similar = (status.group_count || 0) - (status.identical_count || 0);
  elements["tab-broken"].textContent = `Broken (${status.broken_count || 0})`;
  elements["tab-identical"].textContent = `Identical (${status.identical_count || 0})`;
  elements["tab-similar"].textContent = `Similar (${similar})`;
  elements["tab-hint"].textContent = TABS[tab];

  const bulk = tab === "identical" && total > 0 && !running;
  elements["bulk-button"].classList.toggle("hidden", !bulk);
  elements["bulk-button"].textContent = "Remove All Extra Copies";

  elements["report-list"].textContent = "";
  if (!items.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = status.finished_at ? "Nothing here." : "Scan the library to fill this in.";
    elements["report-list"].append(empty);
  }
  items.forEach((item, index) => {
    elements["report-list"].append(tab === "broken" ? makeBrokenItem(item, index) : makeGroup(item));
  });
  elements["more-button"].classList.toggle("hidden", items.length >= total);
  elements["more-button"].disabled = loadingMore;
  elements["more-button"].textContent = `Show More (${total - items.length} left)`;
}

async function loadThumbnails() {
  if (thumbnailsInFlight) {
    thumbnailsPending = true;
    return;
  }
  const currentTab = tab;
  const wanted = [
    ...new Set(
      items
        .flatMap((item) => item.files || [])
        .map((file) => file.thumb)
        .filter((key) => !thumbnails.has(key) && !missingThumbnails.has(key))
    ),
  ].slice(0, THUMBNAIL_BATCH);
  if (!wanted.length) {
    return;
  }

  thumbnailsInFlight = true;
  let received = 0;
  try {
    const response = await callHost({ type: "get_library_thumbnails", keys: wanted });
    for (const [key, data] of Object.entries(response?.thumbs || {})) {
      thumbnails.set(key, data);
      received += 1;
    }
  } catch (_error) {
    // Tiles stay without a picture.
  } finally {
    thumbnailsInFlight = false;
  }
  if (currentTab !== tab) {
    if (thumbnailsPending) {
      thumbnailsPending = false;
      void loadThumbnails();
    }
    return;
  }
  thumbnailsPending = false;
  if (!received) {
    wanted.forEach((key) => missingThumbnails.add(key));
  }
  render();
  void loadThumbnails();
}

async function loadReport(append = false) {
  if (append && loadingMore) {
    return;
  }
  const requestedTab = tab;
  const ticket = ++loadTicket;
  const stale = () => requestedTab !== tab || ticket !== loadTicket;
  if (append) {
    loadingMore = true;
    elements["more-button"].disabled = true;
  } else {
    loadingMore = false;
  }
  let loaded = [];
  let loadedTotal = 0;
  try {
    const response = await hostAction(
      { type: "get_library_report", kind: requestedTab, offset: append ? items.length : 0, limit: PAGE_SIZE },
      "The report could not be loaded."
    );
    loaded = append ? [...items, ...response.items] : response.items;
    loadedTotal = response.total;
  } catch (error) {
    if (stale()) {
      return;
    }
    if (!append) {
      items = [];
      total = 0;
    }
    showMessage("error", error.message);
    loadingMore = false;
    render();
    return;
  }
  if (stale()) {
    return;
  }
  loadingMore = false;
  items = loaded;
  total = loadedTotal;
  render();
  void loadThumbnails();
}

async function refreshStatus({ reload = true } = {}) {
  const wasRunning = status.state === "running";
  try {
    status = await hostAction({ type: "get_library_scan" }, "The scan status could not be read.");
  } catch (error) {
    status = { state: "failed", error: error.message };
  }

  window.clearTimeout(pollTimer);
  if (status.state === "running") {
    pollTimer = window.setTimeout(() => void refreshStatus(), POLL_MS);
    render();
  } else if (reload && (wasRunning || !items.length)) {
    await loadReport();
  } else {
    render();
  }
}

async function startScan() {
  try {
    await hostAction({ type: "start_library_scan" }, "The scan could not be started.");
    elements.message.className = "message hidden";
  } catch (error) {
    showMessage("error", error.message);
  }
  await refreshStatus();
}

async function fileAction(type, path) {
  try {
    await hostAction({ type, path }, "That did not work.");
  } catch (error) {
    showMessage("error", error.message);
  }
}

async function remove(paths, payload = { paths }) {
  const count = payload.all_identical ? "these" : paths.length === 1 ? "this video" : `these ${paths.length} videos`;
  if (!payload.all_identical && !window.confirm(`Delete ${count} from disk? Removed videos are listed on the downloads screen.`)) {
    return;
  }
  try {
    const response = await hostAction(
      { type: "remove_library_files", reason: tab === "broken" ? "broken" : "duplicate", ...payload },
      "The files could not be removed."
    );
    const deleted = `Deleted ${response.removed} ${response.removed === 1 ? "file" : "files"}. They are listed under Removed on the downloads screen.`;
    // The host leaves a duplicate that has no other copy left (see KEPT_LAST_COPY).
    const kept = response.kept
      ? `Kept ${response.kept} ${response.kept === 1 ? "file" : "files"}. ${KEPT_LAST_COPY}`
      : "";
    showMessage(response.removed ? "success" : "info", [response.removed || !kept ? deleted : "", kept].filter(Boolean).join(" "));
  } catch (error) {
    showMessage("error", error.message);
  }
  await refreshStatus({ reload: false });
  await loadReport();
}

elements["scan-button"].addEventListener("click", () => void startScan());
elements["more-button"].addEventListener("click", () => void loadReport(true));
elements["bulk-button"].addEventListener("click", () => {
  const sets = status.identical_count || 0;
  if (window.confirm(`Keep one copy of each of the ${sets} sets of identical videos and delete the rest from disk?`)) {
    void remove([], { all_identical: true });
  }
});
for (const name of Object.keys(TABS)) {
  elements[`tab-${name}`].addEventListener("click", () => {
    inlinePlayer?.close();
    tab = name;
    items = [];
    void loadReport();
  });
}

async function loadStartupMetadata() {
  try {
    const response = await callHost({ type: "get_config" });
    if (response?.ok && response.config) {
      playerName = playerLabel(response.config.player);
      inlinePlayer?.setPlayerName(playerName);
      render();
    }
  } catch (_error) {
    // Keep default Player label.
  }
  try {
    const response = await callHost({ type: "get_handles" });
    if (response?.ok && Array.isArray(response.handles)) {
      knownHandles = response.handles;
    }
  } catch (_error) {
    // Leave profile links unlinked until handles are available.
  }
}

void loadStartupMetadata();
void refreshStatus();
