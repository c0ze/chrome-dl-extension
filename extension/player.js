// The inline player: an overlay over the downloads or library column that plays
// one video through a <video> pointing at its file:// URL, with Prev, Next,
// Auto-next, Loop (off/1/all), Favorite, vtag tags, Remove, keyboard triage,
// and the external player next to it. Callers own what the buttons do.

import { OUTSIDE_LIBRARY_NOTE, isTwitterUrl } from "./grouping.js";
import { createPlayerTags } from "./player-tags.js";

const NO_FILE_ACCESS =
  "Turn on “Allow access to file URLs” for this extension in chrome://extensions.";
const PLAY_ERROR = "Could not play this file.";
const AUTO_NEXT_KEY = "playerAutoNext";
const LOOP_MODE_KEY = "playerLoopMode";
const LOOP_MODES = ["off", "one", "all"];

// Each path segment is encoded on its own so `#`, `?` and `%` in a file name
// stay part of the name while the separators stay separators.
export function fileUrl(path) {
  return "file://" + path.split("/").map(encodeURIComponent).join("/");
}

// The external player's button label: the program the configured command
// runs, without its path or arguments, capitalised ("mpv --fs" -> "Mpv").
export function playerLabel(command) {
  const program = String(command ?? "").match(/^\s*(?:"([^"]*)"|'([^']*)'|(\S+))/);
  const name = (program?.[1] ?? program?.[2] ?? program?.[3] ?? "").split("/").pop();
  return name ? name[0].toUpperCase() + name.slice(1) : "Player";
}

async function checkFileAccess() {
  try {
    return Boolean(await globalThis.chrome.extension.isAllowedFileSchemeAccess());
  } catch {
    return true;
  }
}

function readStored(doc, key, fallback) {
  try {
    const value = doc.defaultView?.localStorage?.getItem(key);
    return value === null || value === undefined ? fallback : value;
  } catch {
    return fallback;
  }
}

function writeStored(doc, key, value) {
  try {
    doc.defaultView?.localStorage?.setItem(key, value);
  } catch {
    // Preference stays for this session only.
  }
}

function isEditableTarget(target) {
  if (!target || typeof target.tagName !== "string") return false;
  return ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName) || Boolean(target.isContentEditable);
}

export function createPlayer({ root, playerName }) {
  const doc = root.ownerDocument;

  function element(tag, className, text) {
    const node = doc.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function actionButton(action, label, title, extraClass, onClick) {
    const button = element("button", `download-action-button ${extraClass}`.trim(), label);
    button.type = "button";
    button.title = title;
    button.dataset.action = action;
    button.addEventListener("click", onClick);
    return button;
  }

  const heading = element("span", "player-title");
  const closeButton = element("button", "icon-button player-close", "✕");
  closeButton.type = "button";
  closeButton.title = "Close (Esc)";
  closeButton.setAttribute("aria-label", "Close");
  closeButton.dataset.action = "close";
  const head = element("div", "player-head");
  head.append(heading, closeButton);

  const notice = element("p", "message error player-notice hidden");
  notice.setAttribute("role", "alert");

  const failure = element("p", "message error player-notice player-failure hidden");
  failure.setAttribute("role", "alert");

  const video = element("video", "player-video");
  video.controls = true;
  video.autoplay = true;
  let muted = true;
  let autoNext = readStored(doc, AUTO_NEXT_KEY, "1") !== "0";
  const savedLoop = readStored(doc, LOOP_MODE_KEY, "off");
  let loopMode = LOOP_MODES.includes(savedLoop) ? savedLoop : "off";
  video.muted = muted;
  video.loop = loopMode === "one";
  video.addEventListener("volumechange", () => {
    muted = video.muted;
  });

  const prev = actionButton("prev", "‹ Prev", "Previous video (←)", "button-muted-small", () => step(-1));
  const autoNextButton = actionButton("auto-next", "Auto-next", "", "button-muted-small", () => toggleAutoNext());
  const loopButton = actionButton("loop", "Loop", "", "button-muted-small", () => cycleLoopMode());
  const favorite = actionButton("favorite", "", "", "favorite-button", () => toggleFavorite());
  const remove = actionButton(
    "remove",
    "Remove",
    "Delete this video from disk and keep it under Removed (Del)",
    "button-danger",
    () => removeCurrent()
  );
  const external = actionButton(
    "external",
    playerName || "Player",
    "Open this video in the configured player",
    "button-muted-small",
    () => session?.handlers.external(current())
  );
  const next = actionButton("next", "Next ›", "Next video (→)", "button-muted-small", () => step(1));
  const actions = element("div", "player-actions");
  actions.append(prev, autoNextButton, loopButton, favorite, remove, external, next);

  const tagBar = createPlayerTags(doc, {
    onToggle: (tag) => void toggleTag(tag),
    onAdd: (newTags) => void addTags(newTags),
  });

  const unmanaged = element("p", "player-note hidden", OUTSIDE_LIBRARY_NOTE);

  const box = element("div", "player-box");
  box.append(head, notice, video, failure, unmanaged, actions, tagBar.element);
  root.setAttribute("role", "dialog");
  root.setAttribute("aria-label", "Video player");
  root.replaceChildren(box);

  let session = null;
  let tagTicket = 0;
  let fileAccess = typeof globalThis.chrome?.extension?.isAllowedFileSchemeAccess === "function" ? null : true;
  let fileAccessCheck = null;

  const current = () => session.items[session.index];

  function showNotice(text) {
    notice.textContent = text;
    notice.classList.remove("hidden");
    video.classList.add("hidden");
  }

  function clearNotice() {
    notice.classList.add("hidden");
    video.classList.remove("hidden");
  }

  function showFailure(what, error) {
    const reason = typeof error === "string" ? error : error?.message;
    failure.textContent = reason ? `Could not ${what}: ${reason}` : `Could not ${what}.`;
    failure.classList.remove("hidden");
  }

  function updatePlaybackButtons() {
    autoNextButton.classList.toggle("active", autoNext);
    autoNextButton.setAttribute("aria-pressed", String(autoNext));
    autoNextButton.title = autoNext
      ? "Auto-play next video is on (A)"
      : "Auto-play next video is off (A)";

    const labels = { off: "Loop", one: "Loop 1", all: "Loop All" };
    const titles = {
      off: "Loop off — click for Loop 1 (L)",
      one: "Looping current video — click for Loop All (L)",
      all: "Looping playlist — click to turn Loop off (L)",
    };
    loopButton.textContent = labels[loopMode];
    loopButton.title = titles[loopMode];
    loopButton.classList.toggle("active", loopMode !== "off");
    loopButton.setAttribute("aria-pressed", String(loopMode !== "off"));
  }

  function updateControls() {
    const { items, index, busy } = session;
    const item = items[index];
    const position = `${index + 1} of ${items.length}`;
    const managed = item.managed !== false;
    const profileUrl = managed && item.profileUrl && isTwitterUrl(item.profileUrl) ? item.profileUrl : null;
    if (profileUrl) {
      const link = element("a", "handle-link", `@${item.title}`);
      link.href = profileUrl;
      link.target = "_blank";
      link.rel = "noreferrer";
      link.title = `Open @${item.title} on X`;
      heading.replaceChildren(link, ` · ${position}`);
    } else {
      heading.textContent = item.title ? `@${item.title} · ${position}` : position;
    }
    prev.disabled = busy || index === 0;
    next.disabled = busy || index === items.length - 1;
    favorite.disabled = busy;
    remove.disabled = busy;
    for (const control of [favorite, remove, external]) {
      control.classList.toggle("hidden", !managed);
    }
    unmanaged.classList.toggle("hidden", managed);
    favorite.textContent = `${item.favorite ? "★" : "☆"} Favorite`;
    favorite.title = item.favorite ? "Remove from favorites (F)" : "Add to this group's favorites (F)";
    favorite.classList.toggle("active", Boolean(item.favorite));
    updatePlaybackButtons();

    const canTag = managed && typeof session.handlers.getTags === "function" && typeof session.handlers.setTags === "function";
    tagBar.render({
      visible: canTag,
      tags: session.tags,
      known: session.knownTags,
      disabled: busy || !session.tagsLoaded,
    });
  }

  function loadCurrent() {
    if (fileAccess === null) return;
    if (fileAccess === false) {
      showNotice(NO_FILE_ACCESS);
      return;
    }
    clearNotice();
    video.muted = muted;
    video.loop = loopMode === "one";
    video.src = fileUrl(current().path);
  }

  function loadCurrentTags() {
    const s = session;
    if (!s) return;
    const item = s.items[s.index];
    s.tagsLoaded = false;
    if (item.managed === false || typeof s.handlers.getTags !== "function") {
      s.tags = [];
      return;
    }
    const ticket = ++tagTicket;
    Promise.resolve(s.handlers.getTags(item))
      .then((result) => {
        if (session !== s || ticket !== tagTicket || !result) return;
        s.tags = Array.isArray(result.tags) ? result.tags : [];
        s.knownTags = Array.isArray(result.known) ? result.known : s.knownTags;
        s.tagsLoaded = true;
        if (typeof result.favorite === "boolean") {
          item.favorite = result.favorite;
        }
        updateControls();
      })
      .catch(() => {
        // Leave tagsLoaded false so mutations stay disabled until a lookup succeeds.
      });
  }

  function show() {
    failure.classList.add("hidden");
    session.tags = [];
    session.tagsLoaded = false;
    session.endedPending = false;
    updateControls();
    loadCurrent();
    loadCurrentTags();
  }

  function step(delta) {
    if (!session || session.busy) return;
    const target = session.index + delta;
    if (target < 0 || target >= session.items.length) return;
    session.index = target;
    show();
  }

  function toggleAutoNext() {
    autoNext = !autoNext;
    writeStored(doc, AUTO_NEXT_KEY, autoNext ? "1" : "0");
    if (session) updatePlaybackButtons();
  }

  function cycleLoopMode() {
    loopMode = LOOP_MODES[(LOOP_MODES.indexOf(loopMode) + 1) % LOOP_MODES.length];
    writeStored(doc, LOOP_MODE_KEY, loopMode);
    video.loop = loopMode === "one";
    if (session) updatePlaybackButtons();
  }

  async function whileBusy(what, work) {
    const s = session;
    if (!s || s.busy) return;
    const itemBefore = s.items[s.index];
    failure.classList.add("hidden");
    s.busy = true;
    updateControls();
    try {
      await work(s);
    } catch (error) {
      if (session === s) showFailure(what, error);
      else console.error(error);
    } finally {
      s.busy = false;
      if (session === s) {
        updateControls();
        if (s.endedPending && s.items[s.index] === itemBefore) {
          s.endedPending = false;
          advanceAfterEnded();
        }
      } else if (s.notifyWhenIdle) {
        s.handlers.closed?.();
      }
    }
  }

  function toggleFavorite() {
    return whileBusy("update the favorite", async (s) => {
      const item = s.items[s.index];
      item.favorite = Boolean(await s.handlers.toggleFavorite(item));
    });
  }

  function saveTags(nextTags, { clearOnSuccess = false } = {}) {
    return whileBusy("update tags", async (s) => {
      const targetItem = s.items[s.index];
      tagTicket += 1;
      const result = await s.handlers.setTags(targetItem, nextTags);
      if (session === s && s.items[s.index] === targetItem) {
        if (result) {
          s.tags = Array.isArray(result.tags) ? result.tags : nextTags;
          s.knownTags = Array.isArray(result.known) ? result.known : s.knownTags;
        }
        if (clearOnSuccess) {
          tagBar.clearInput();
        }
      }
    });
  }

  function toggleTag(tag) {
    if (!session || session.busy || !session.tagsLoaded) return;
    const nextTags = session.tags.includes(tag)
      ? session.tags.filter((existing) => existing !== tag)
      : [...session.tags, tag];
    return saveTags(nextTags);
  }

  function addTags(newTags) {
    if (!session || session.busy || !session.tagsLoaded) return;
    return saveTags([...session.tags, ...newTags], { clearOnSuccess: true });
  }

  function removeCurrent() {
    return whileBusy("remove this file", async (s) => {
      if (!(await s.handlers.remove(s.items[s.index]))) return;
      if (session !== s) return;
      s.items.splice(s.index, 1);
      if (!s.items.length) {
        close();
        return;
      }
      s.index = Math.min(s.index, s.items.length - 1);
      show();
    });
  }

  function advanceAfterEnded() {
    if (!session || session.busy || loopMode === "one") return;
    if (loopMode === "all") {
      if (session.index < session.items.length - 1) {
        step(1);
      } else if (session.items.length > 1) {
        session.index = 0;
        show();
      } else {
        video.currentTime = 0;
        void Promise.resolve(video.play?.()).catch(() => {});
      }
      return;
    }
    if (autoNext && session.index < session.items.length - 1) {
      step(1);
    }
  }

  function onEnded() {
    if (!session || loopMode === "one") return;
    if (session.busy) {
      session.endedPending = true;
      return;
    }
    advanceAfterEnded();
  }

  function onKeydown(event) {
    if (!session || event.ctrlKey || event.metaKey || event.altKey) return;
    if (event.key === "Escape" && !doc.fullscreenElement) {
      close();
      return;
    }
    if (isEditableTarget(event.target)) return;

    const key = event.key;
    if (key === "ArrowLeft") {
      event.preventDefault();
      step(-1);
    } else if (key === "ArrowRight") {
      event.preventDefault();
      step(1);
    } else if (key === " ") {
      event.preventDefault();
      if (video.paused) {
        void Promise.resolve(video.play?.()).catch(() => {});
      } else {
        video.pause();
      }
    } else if (key === "m" || key === "M") {
      event.preventDefault();
      video.muted = !video.muted;
      muted = video.muted;
    } else if (key === "l" || key === "L") {
      event.preventDefault();
      cycleLoopMode();
    } else if (key === "a" || key === "A") {
      event.preventDefault();
      toggleAutoNext();
    } else if ((key === "f" || key === "F") && current().managed !== false) {
      event.preventDefault();
      void toggleFavorite();
    } else if ((key === "Delete" || key === "Backspace") && current().managed !== false) {
      event.preventDefault();
      void removeCurrent();
    }
  }

  video.addEventListener("ended", onEnded);
  video.addEventListener("error", () => {
    if (session && video.hasAttribute("src")) showNotice(PLAY_ERROR);
  });
  closeButton.addEventListener("click", () => close());

  function open(items, index, handlers) {
    if (!items.length) return;
    if (session) close();
    session = {
      items: items.slice(),
      index: Math.min(Math.max(index, 0), items.length - 1),
      handlers,
      busy: false,
      notifyWhenIdle: false,
      endedPending: false,
      tags: [],
      knownTags: [],
      tagsLoaded: false,
    };
    root.classList.remove("hidden");
    doc.addEventListener("keydown", onKeydown);
    updateControls();
    loadCurrentTags();
    if (fileAccess !== null) {
      loadCurrent();
      return;
    }
    const opened = session;
    fileAccessCheck ??= checkFileAccess().then((allowed) => {
      fileAccess = allowed;
    });
    fileAccessCheck.then(() => {
      if (session === opened) loadCurrent();
    });
  }

  function close() {
    const s = session;
    if (!s) return;
    session = null;
    tagTicket += 1;
    video.pause();
    video.removeAttribute("src");
    video.load();
    clearNotice();
    failure.classList.add("hidden");
    tagBar.reset();
    root.classList.add("hidden");
    doc.removeEventListener("keydown", onKeydown);
    if (s.busy) s.notifyWhenIdle = true;
    else s.handlers.closed?.();
  }

  function setPlayerName(name) {
    external.textContent = name || "Player";
  }

  return { open, close, setPlayerName };
}
