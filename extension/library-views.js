// The two library views that take over the dashboard panel: a group's
// favorites (shared with Haruna's vtag) and the videos you removed.

import {
  OUTSIDE_LIBRARY_NOTE,
  formatBytes,
  formatDuration,
  isTwitterUrl,
  jobHandle,
  playableFavorites,
  twitterProfileUrl,
} from "./grouping.js";

const PAGE_SIZE = 60;
const THUMBNAIL_BATCH = 24;
// Matches the host's MAX_THUMBNAILS_MADE_PER_CALL so a batch of failing videos
// never leaves untried items past the cap falsely marked missing.
const FAVORITE_THUMBNAIL_BATCH = 8;
// vtag files videos that sit outside any group under "other".
export const UNGROUPED_FAVORITES = "other";

export function favoritesGroupFor(handleGroup) {
  return handleGroup || UNGROUPED_FAVORITES;
}

export function initLibraryViews({
  callHost,
  showMessage,
  elements,
  onChanged,
  getPlayer,
  getPlayerName,
  closePlayer = () => {},
}) {
  let mode = null; // { kind: "favorites", group } or { kind: "removed" }
  let renderedMode = null;
  let items = [];
  let total = 0;
  let removedQuery = "";
  let loadedQuery = "";
  let loadingList = false;
  let removedSearchTimer = null;
  // The newest load: an answer to an older one is dropped, so a slow response
  // for the view that was left can never become the one on screen.
  let loadTicket = 0;
  let thumbnailsInFlight = false;
  let thumbnailsPending = false;
  const thumbnails = new Map();
  const missing = new Set();

  let barSummary = null;
  let playAllButton = null;
  let viewBody = null;
  let showMoreButton = null;
  const removedSearch = document.createElement("input");
  removedSearch.type = "search";
  removedSearch.className = "removed-search";
  removedSearch.placeholder = "Search removed by handle, group or file";
  removedSearch.autocomplete = "off";
  removedSearch.spellcheck = false;
  removedSearch.addEventListener("input", () => {
    removedQuery = removedSearch.value;
    if (showMoreButton) {
      showMoreButton.disabled = true;
    }
    window.clearTimeout(removedSearchTimer);
    removedSearchTimer = window.setTimeout(() => {
      removedSearchTimer = null;
      if (mode?.kind === "removed") {
        void load();
      }
    }, 180);
  });

  async function hostAction(payload, failure) {
    const response = await callHost(payload);
    if (!response?.ok) {
      throw new Error(response?.error || failure);
    }
    return response;
  }

  function button(label, title, extraClass, onClick) {
    const element = document.createElement("button");
    element.type = "button";
    element.className = `download-action-button ${extraClass}`.trim();
    element.textContent = label;
    element.title = title;
    element.addEventListener("click", onClick);
    return element;
  }

  function setVisible(open) {
    elements.libraryView.classList.toggle("hidden", !open);
    elements.downloadList.classList.toggle("hidden", open);
    elements.downloadControls.classList.toggle("hidden", open);
    elements.downloadTools?.classList.toggle("hidden", open);
    elements.dashboardSummary.classList.toggle("hidden", open);
    elements.removedButton.classList.toggle("active", open && mode?.kind === "removed");
  }

  function thumbKey(item) {
    return mode?.kind === "removed" ? item.id : item.thumb;
  }

  function makeHandleMeta(handle, profileUrl) {
    const safeUrl = profileUrl && isTwitterUrl(profileUrl) ? profileUrl : null;
    const node = document.createElement(safeUrl ? "a" : "span");
    node.textContent = `@${handle}`;
    if (safeUrl) {
      node.className = "handle-link";
      node.href = safeUrl;
      node.target = "_blank";
      node.rel = "noreferrer";
      node.title = `Open @${handle} on X`;
    }
    return node;
  }

  function makeTile(item) {
    const tile = document.createElement("article");
    tile.className = "download-tile";

    const picture = document.createElement("div");
    picture.className = "tile-picture";
    const data = thumbnails.get(thumbKey(item));
    if (data) {
      const image = document.createElement("img");
      image.src = `data:image/jpeg;base64,${data}`;
      image.alt = "";
      picture.append(image);
    } else {
      picture.textContent = "No preview";
    }

    const body = document.createElement("div");
    body.className = "tile-body";
    const title = document.createElement("p");
    title.className = "download-title";
    title.textContent = item.name;
    title.title = item.relative || item.path || item.name;
    const meta = document.createElement("div");
    meta.className = "download-meta";
    const actions = document.createElement("div");
    actions.className = "download-actions";

    if (mode.kind === "favorites") {
      // A favorite outside the library folder has no path the host can act on
      // (it is not in the library), so it only plays here.
      const managed = Boolean(item.relative);
      const profileUrl = managed && item.profile_url && isTwitterUrl(item.profile_url) ? item.profile_url : null;
      meta.append(makeHandleMeta(item.handle, profileUrl));
      const added = document.createElement("span");
      added.textContent = item.added.slice(0, 10);
      meta.append(added);
      if (!item.exists) {
        const badge = document.createElement("span");
        badge.className = "download-status failed";
        badge.textContent = "File missing";
        picture.append(badge);
      } else {
        picture.classList.add("playable");
        picture.addEventListener("click", () => play(item));
        actions.append(button("Play", "Play this video here", "", () => play(item)));
        if (managed) {
          actions.append(
            button(getPlayerName(), "Open this video in the configured player", "button-muted-small", () => {
              void fileAction("play_library_file", item.relative);
            }),
            button("Folder", "Open the containing folder", "button-muted-small", () => {
              void fileAction("open_library_folder", item.relative);
            })
          );
        }
      }
      if (managed) {
        actions.append(
          button("★", "Remove from favorites", "favorite-button active", () => {
            void unfavorite(item);
          })
        );
        if (item.exists) {
          actions.append(
            button("Remove", "Delete this video from disk and keep it under Removed", "button-danger", () => {
              void removeFromTile(item);
            })
          );
        }
      } else {
        const note = document.createElement("span");
        note.className = "tile-note";
        note.textContent = OUTSIDE_LIBRARY_NOTE;
        actions.append(note);
      }
    } else {
      const profileUrl =
        item.url && isTwitterUrl(item.url) ? twitterProfileUrl(jobHandle({ url: item.url }) || item.handle) : null;
      meta.append(makeHandleMeta(item.handle, profileUrl));
      const parts = [item.group, formatBytes(item.size)];
      if (item.duration) parts.push(formatDuration(item.duration));
      parts.push(`removed ${item.removed_at.slice(0, 10)}`);
      if (item.reason !== "removed") parts.push(item.reason);
      for (const text of parts) {
        const part = document.createElement("span");
        part.textContent = text;
        meta.append(part);
      }
      if (item.favorite) {
        const badge = document.createElement("span");
        badge.className = "download-status complete";
        badge.textContent = "Was a favorite";
        picture.append(badge);
      }
      if (item.url) {
        const link = document.createElement("a");
        link.className = "download-action-button button-muted-small";
        link.href = item.url;
        link.target = "_blank";
        link.rel = "noreferrer";
        link.textContent = "Post";
        actions.append(link);
      }
      actions.append(
        button("Allow Again", "Let this video be downloaded again", "", () => {
          void allowAgain(item);
        })
      );
    }

    body.append(title, meta, actions);
    tile.append(picture, body);
    return tile;
  }

  function ensureViewShell() {
    if (renderedMode === mode && viewBody && elements.libraryView.contains(viewBody)) {
      return;
    }
    renderedMode = mode;
    const view = elements.libraryView;
    view.textContent = "";

    const bar = document.createElement("div");
    bar.className = "group-head";
    barSummary = document.createElement("span");
    barSummary.className = "group-summary";
    bar.append(
      button("← Downloads", "Back to the download list", "button-muted-small", () => close()),
      barSummary
    );
    playAllButton = null;
    if (mode.kind === "favorites") {
      elements.dashboardLabel.textContent = `Favorites in ${mode.group}`;
      playAllButton = button(
        "Play All",
        "Open this group's favorites as a playlist in the configured player",
        "group-check hidden",
        () => {
          void hostAction({ type: "play_favorites", group: mode.group }, "Could not play the favorites.").catch(
            (error) => showMessage("error", error.message)
          );
        }
      );
      bar.append(playAllButton);
      view.append(bar);
    } else {
      elements.dashboardLabel.textContent = "Removed Videos";
      view.append(bar, removedSearch);
    }
    viewBody = document.createElement("div");
    viewBody.className = "library-view-body";
    view.append(viewBody);
  }

  function render() {
    if (!mode) {
      return;
    }
    ensureViewShell();
    if (mode.kind === "favorites") {
      barSummary.textContent = `${total} ${total === 1 ? "video" : "videos"}`;
      playAllButton?.classList.toggle("hidden", !items.some((item) => item.exists));
    } else {
      barSummary.textContent = removedQuery.trim()
        ? `${total} matching removed ${total === 1 ? "video" : "videos"}.`
        : `${total} removed. They are deleted from disk and will not be downloaded again.`;
    }

    viewBody.textContent = "";
    if (!items.length) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent =
        mode.kind === "favorites"
          ? "No favorites in this group."
          : removedQuery.trim()
            ? "No removed videos match the search."
            : "Nothing removed yet.";
      viewBody.append(empty);
      return;
    }

    const grid = document.createElement("div");
    grid.className = "group-items tiles";
    items.forEach((item) => grid.append(makeTile(item)));
    viewBody.append(grid);

    showMoreButton = null;
    if (items.length < total) {
      showMoreButton = button(
        `Show More (${total - items.length} left)`,
        "Load more removed videos",
        "button-muted-small",
        () => {
          void load(true);
        }
      );
      showMoreButton.disabled = loadingList || (mode.kind === "removed" && removedQuery !== loadedQuery);
      viewBody.append(showMoreButton);
    }
  }

  async function loadThumbnails() {
    if (!mode) {
      return;
    }
    if (thumbnailsInFlight) {
      thumbnailsPending = true;
      return;
    }
    const current = mode;
    const isRemoved = current.kind === "removed";
    const batchSize = isRemoved ? THUMBNAIL_BATCH : FAVORITE_THUMBNAIL_BATCH;
    const wanted = items
      .filter((item) => (isRemoved ? item.thumb : item.exists && item.relative))
      .map((item) => [thumbKey(item), isRemoved ? item.id : item.relative])
      .filter(([key]) => !thumbnails.has(key) && !missing.has(key))
      .slice(0, batchSize);
    if (!wanted.length) {
      return;
    }

    thumbnailsInFlight = true;
    let received = 0;
    try {
      const response = isRemoved
        ? await callHost({ type: "get_removed_thumbnails", ids: wanted.map(([, id]) => id) })
        : await callHost({ type: "get_favorite_thumbnails", paths: wanted.map(([, path]) => path) });
      for (const [key, data] of Object.entries(response?.thumbs || {})) {
        thumbnails.set(key, data);
        received += 1;
      }
    } catch (_error) {
      // Tiles stay without a picture.
    } finally {
      thumbnailsInFlight = false;
    }
    if (current !== mode) {
      if (mode && thumbnailsPending) {
        thumbnailsPending = false;
        void loadThumbnails();
      }
      return;
    }
    thumbnailsPending = false;
    if (!received) {
      wanted.forEach(([key]) => missing.add(key));
    }
    render();
    void loadThumbnails();
  }

  async function load(append = false) {
    const current = mode;
    if (!current) {
      return;
    }
    const query = current.kind === "removed" ? removedQuery : "";
    if (append && (loadingList || (current.kind === "removed" && query !== loadedQuery))) {
      return;
    }
    const ticket = ++loadTicket;
    const stale = () => current !== mode || ticket !== loadTicket;
    loadingList = true;
    if (showMoreButton) {
      showMoreButton.disabled = true;
    }
    // The answer stays in these until it is known to be for the view on screen.
    let loaded = [];
    let loadedTotal = 0;
    try {
      if (current.kind === "favorites") {
        const response = await hostAction({ type: "get_favorites", group: current.group }, "Could not load the favorites.");
        loaded = response.items;
        loadedTotal = loaded.length;
      } else {
        const response = await hostAction(
          { type: "get_removed", offset: append ? items.length : 0, limit: PAGE_SIZE, query },
          "Could not load the removed videos."
        );
        loaded = append ? [...items, ...response.items] : response.items;
        loadedTotal = response.total;
      }
    } catch (error) {
      if (!stale()) {
        loadingList = false;
        if (!append) {
          items = [];
          total = 0;
        }
        showMessage("error", error.message);
        render();
      }
      return;
    }
    if (stale()) {
      return;
    }
    loadingList = false;
    loadedQuery = query;
    items = loaded;
    total = loadedTotal;
    render();
    void loadThumbnails();
  }

  async function fileAction(type, path) {
    try {
      await hostAction({ type, path }, "That did not work.");
    } catch (error) {
      showMessage("error", error.message);
    }
  }

  // Resolves to the favorite's new state. Throws when the host refused: the
  // caller says where the failure shows (the page's message, or the player).
  async function setFavorite(item, favorite) {
    const response = await hostAction(
      { type: "set_favorite", relative: item.relative, favorite },
      "Could not change the favorite."
    );
    onChanged();
    return Boolean(response.favorite);
  }

  // Resolves to true once the file is deleted, false when the confirmation was
  // declined. Throws when the host refused, like setFavorite.
  async function removeFavorite(item) {
    if (!window.confirm(`Delete ${item.name} from disk? It stays listed under Removed and will not be downloaded again.`)) {
      return false;
    }
    await hostAction({ type: "remove_library_files", paths: [item.relative], reason: "removed" }, "Could not remove the video.");
    showMessage("success", `Deleted ${item.name}.`);
    onChanged();
    return true;
  }

  // The tile's star and Remove report a failure in the page's message.
  async function unfavorite(item) {
    try {
      await setFavorite(item, false);
    } catch (error) {
      showMessage("error", error.message);
    }
    await load();
  }

  async function removeFromTile(item) {
    try {
      if (!(await removeFavorite(item))) {
        return;
      }
    } catch (error) {
      showMessage("error", error.message);
    }
    await load();
  }

  // Opens the player over this group's favorites that are still on disk. The
  // player reports a failed Favorite or Remove itself, so those handlers throw
  // instead of using the page's message; the view reloads once it closes.
  function play(item) {
    const queue = playableFavorites(items);
    const index = queue.findIndex((entry) => entry.item === item);
    if (index < 0) {
      return;
    }
    const shown = mode;
    getPlayer().open(queue, index, {
      toggleFavorite: (entry) => setFavorite(entry.item, !entry.favorite),
      getTags: (entry) => hostAction({ type: "get_video_tags", relative: entry.item.relative }, "Could not load tags."),
      setTags: (entry, tags) =>
        hostAction({ type: "set_video_tags", relative: entry.item.relative, tags }, "Could not save tags."),
      remove: (entry) => removeFavorite(entry.item),
      external: (entry) => {
        void fileAction("play_library_file", entry.item.relative);
      },
      closed: () => {
        if (mode === shown) {
          void load();
        }
      },
    });
  }

  async function allowAgain(item) {
    try {
      await hostAction({ type: "allow_removed", id: item.id }, "Could not allow the video again.");
      showMessage("success", `${item.name} can be downloaded again.`);
    } catch (error) {
      showMessage("error", error.message);
    }
    await load();
  }

  function open(next) {
    // A player left open would cover the view that is about to replace this one.
    closePlayer();
    window.clearTimeout(removedSearchTimer);
    removedSearchTimer = null;
    removedQuery = "";
    loadedQuery = "";
    loadingList = false;
    showMoreButton = null;
    removedSearch.value = "";
    mode = next;
    renderedMode = null;
    items = [];
    total = 0;
    setVisible(true);
    render();
    void load();
  }

  function close() {
    closePlayer();
    window.clearTimeout(removedSearchTimer);
    removedSearchTimer = null;
    removedQuery = "";
    loadedQuery = "";
    loadingList = false;
    showMoreButton = null;
    removedSearch.value = "";
    mode = null;
    renderedMode = null;
    setVisible(false);
    elements.dashboardLabel.textContent = "Download Dashboard";
    elements.libraryView.textContent = "";
  }

  elements.removedButton.addEventListener("click", () => {
    if (mode?.kind === "removed") {
      close();
    } else {
      open({ kind: "removed" });
    }
  });

  return {
    showFavorites: (group) => open({ kind: "favorites", group: favoritesGroupFor(group) }),
    refresh: () => (mode ? load() : undefined),
  };
}
