import test from "node:test";
import assert from "node:assert/strict";
import { JSDOM } from "jsdom";
import { initLibraryViews } from "../extension/library-views.js";

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
const settle = async () => {
  for (let i = 0; i < 6; i += 1) await tick();
};

const FAVORITES = () => [
  { path: "/srv/archive/group a/alice/1.mp4", relative: "group a/alice/1.mp4", name: "1.mp4", handle: "alice",
    profile_url: "https://x.com/alice", exists: true, added: "2026-01-01 10:00:00", thumb: "k1" },
  { path: "/srv/archive/group a/bob/2.mp4", relative: "group a/bob/2.mp4", name: "2.mp4", handle: "bob",
    profile_url: "https://x.com/bob", exists: false, added: "2026-01-02 10:00:00", thumb: "k2" },
  { path: "/srv/archive/group a/bob/3.mp4", relative: "group a/bob/3.mp4", name: "3.mp4", handle: "bob",
    profile_url: "https://x.com/bob", exists: true, added: "2026-01-03 10:00:00", thumb: "k3" },
];

// The favorites view over a fake host and a fake player that records how it
// was opened. `fail` maps a host message type to the error it answers with.
async function setup({ confirm = true, fail = {}, hold = {}, favorites = {} } = {}) {
  const dom = new JSDOM(
    `<!doctype html><p id="label"></p><p id="summary"></p><div id="controls"></div>
     <div id="list"></div><div id="view" class="hidden"></div><button id="removed"></button>`,
    { url: "http://localhost/" }
  );
  global.window = dom.window;
  global.document = dom.window.document;
  dom.window.confirm = () => confirm;
  const $ = (id) => dom.window.document.getElementById(id);

  const host = [];
  const messages = [];
  const opened = [];
  let changed = 0;
  let playersClosed = 0;
  const callHost = async (payload) => {
    host.push(payload);
    if (fail[payload.type]) return { ok: false, error: fail[payload.type] };
    if (payload.type === "get_favorites") {
      // `hold[group]` keeps that group's answer back until the promise settles.
      if (hold[payload.group]) await hold[payload.group];
      return { ok: true, items: favorites[payload.group] || FAVORITES() };
    }
    if (payload.type === "get_favorite_thumbnails") return { ok: true, thumbs: {} };
    if (payload.type === "get_removed") return { ok: true, items: [], total: 0 };
    if (payload.type === "set_favorite") return { ok: true, favorite: payload.favorite };
    return { ok: true, removed: 1 };
  };
  const views = initLibraryViews({
    callHost,
    showMessage: (kind, text) => messages.push([kind, text]),
    elements: {
      libraryView: $("view"),
      downloadList: $("list"),
      downloadControls: $("controls"),
      dashboardSummary: $("summary"),
      dashboardLabel: $("label"),
      removedButton: $("removed"),
    },
    onChanged: () => { changed += 1; },
    getPlayer: () => ({ open: (items, index, handlers) => opened.push({ items, index, handlers }) }),
    getPlayerName: () => "Haruna",
    closePlayer: () => { playersClosed += 1; host.push({ type: "closePlayer" }); },
  });
  views.showFavorites("group a");
  await settle();

  const view = $("view");
  const tiles = () => [...view.querySelectorAll(".download-tile")];
  const button = (tile, label) => [...tile.querySelectorAll("button")].find((b) => b.textContent === label);
  const count = (type) => host.filter((payload) => payload.type === type).length;
  return { view, views, tiles, button, host, messages, opened, count, changed: () => changed, settle, playersClosed: () => playersClosed };
}

test("Play on a favorite opens the player over the favorites whose file is there", async () => {
  const page = await setup();
  const [first, , third] = page.tiles();
  page.button(third, "Play").click();
  assert.equal(page.opened.length, 1);
  const { items, index } = page.opened[0];
  assert.deepEqual(items.map((item) => [item.path, item.title, item.favorite]), [
    ["/srv/archive/group a/alice/1.mp4", "alice", true],
    ["/srv/archive/group a/bob/3.mp4", "bob", true],
  ]);
  assert.equal(index, 1);
  page.button(first, "Play").click();
  assert.equal(page.opened[1].index, 0);
});

test("clicking a favorite's picture opens the player; a missing file has nothing to open", async () => {
  const page = await setup();
  const [first, missing] = page.tiles();
  first.querySelector(".tile-picture").click();
  assert.equal(page.opened.length, 1);
  assert.equal(page.opened[0].index, 0);
  missing.querySelector(".tile-picture").click();
  assert.equal(page.opened.length, 1);
});

test("the external player's button is named after the player and plays the file there", async () => {
  const page = await setup();
  const [first] = page.tiles();
  page.button(first, "Haruna").click();
  await page.settle();
  assert.equal(page.opened.length, 0);
  assert.deepEqual(page.host.filter((p) => p.type === "play_library_file"), [
    { type: "play_library_file", path: "group a/alice/1.mp4" },
  ]);
});

test("the player's own external button plays the file there too", async () => {
  const page = await setup();
  page.button(page.tiles()[2], "Play").click();
  const { items, handlers } = page.opened[0];
  handlers.external(items[1]);
  await page.settle();
  assert.deepEqual(page.host.filter((p) => p.type === "play_library_file"), [
    { type: "play_library_file", path: "group a/bob/3.mp4" },
  ]);
});

test("the player's Favorite unfavorites a favorite and favorites it again", async () => {
  const page = await setup();
  page.button(page.tiles()[0], "Play").click();
  const { items, handlers } = page.opened[0];
  assert.equal(await handlers.toggleFavorite(items[0]), false);
  items[0].favorite = false; // the player keeps this up to date
  assert.equal(await handlers.toggleFavorite(items[0]), true);
  assert.deepEqual(page.host.filter((p) => p.type === "set_favorite").map((p) => [p.relative, p.favorite]), [
    ["group a/alice/1.mp4", false],
    ["group a/alice/1.mp4", true],
  ]);
  assert.equal(page.changed(), 2);
});

test("a favorite the host could not change is reported by the player, not the page", async () => {
  const page = await setup({ fail: { set_favorite: "The video file is not there any more." } });
  page.button(page.tiles()[0], "Play").click();
  const { items, handlers } = page.opened[0];
  await assert.rejects(handlers.toggleFavorite(items[0]), /not there any more/);
  assert.deepEqual(page.messages, []);
});

test("the player's Remove deletes the file once confirmed", async () => {
  const page = await setup();
  page.button(page.tiles()[0], "Play").click();
  const { items, handlers } = page.opened[0];
  assert.equal(await handlers.remove(items[0]), true);
  assert.deepEqual(page.host.filter((p) => p.type === "remove_library_files"), [
    { type: "remove_library_files", paths: ["group a/alice/1.mp4"], reason: "removed" },
  ]);
  assert.deepEqual(page.messages, [["success", "Deleted 1.mp4."]]);
  assert.equal(page.changed(), 1);
});

test("declining the confirmation keeps the file and is not a failure", async () => {
  const page = await setup({ confirm: false });
  page.button(page.tiles()[0], "Play").click();
  const { items, handlers } = page.opened[0];
  assert.equal(await handlers.remove(items[0]), false);
  assert.equal(page.count("remove_library_files"), 0);
  assert.deepEqual(page.messages, []);
});

test("a Remove the host refused is reported by the player, not the page", async () => {
  const page = await setup({ fail: { remove_library_files: "A library scan is running." } });
  page.button(page.tiles()[0], "Play").click();
  const { items, handlers } = page.opened[0];
  await assert.rejects(handlers.remove(items[0]), /library scan is running/);
  assert.deepEqual(page.messages, []);
});

test("the view reloads when the player closes", async () => {
  const page = await setup();
  page.button(page.tiles()[0], "Play").click();
  assert.equal(page.count("get_favorites"), 1);
  page.opened[0].handlers.closed();
  await page.settle();
  assert.equal(page.count("get_favorites"), 2);
});

test("a player that closes after the view was left reloads nothing", async () => {
  const page = await setup();
  page.button(page.tiles()[0], "Play").click();
  [...page.view.querySelectorAll("button")].find((b) => b.textContent === "← Downloads").click();
  page.opened[0].handlers.closed();
  await page.settle();
  assert.equal(page.count("get_favorites"), 1);
  assert.deepEqual(page.messages, []);
});

test("the star on a tile still unfavorites on the page and reports a failure there", async () => {
  const page = await setup({ fail: { set_favorite: "Could not change the favorite." } });
  page.button(page.tiles()[0], "★").click();
  await page.settle();
  assert.deepEqual(page.messages, [["error", "Could not change the favorite."]]);
  assert.equal(page.count("get_favorites"), 2);
});

test("Remove on a tile still deletes on the page and reports a failure there", async () => {
  const page = await setup({ fail: { remove_library_files: "Could not remove the video." } });
  page.button(page.tiles()[0], "Remove").click();
  await page.settle();
  assert.deepEqual(page.messages, [["error", "Could not remove the video."]]);
  assert.equal(page.count("get_favorites"), 2);
});

const OTHER = [
  { path: "/srv/archive/group b/carol/9.mp4", relative: "group b/carol/9.mp4", name: "9.mp4", handle: "carol",
    exists: true, added: "2026-01-04 10:00:00", thumb: "k9" },
];

test("an answer for a view that was left cannot replace the one on screen", async () => {
  let release;
  const slow = new Promise((resolve) => (release = resolve));
  // Group a's answer is held; group b is opened and answers first.
  const page = await setup({ hold: { "group a": slow }, favorites: { "group b": OTHER } });
  page.views.showFavorites("group b");
  await page.settle();
  assert.deepEqual(page.tiles().map((tile) => tile.querySelector(".download-title").textContent), ["9.mp4"]);

  release();
  await page.settle();

  assert.deepEqual(
    page.tiles().map((tile) => tile.querySelector(".download-title").textContent),
    ["9.mp4"],
    "group a's late answer did not take over"
  );
  page.button(page.tiles()[0], "Play").click();
  assert.equal(page.opened.length, 1, "Play finds the tile that is shown");
  assert.equal(page.opened[0].items[0].path, "/srv/archive/group b/carol/9.mp4");
});

test("a failed answer for a view that was left shows no message", async () => {
  const dom = new JSDOM(
    `<!doctype html><p id="label"></p><p id="summary"></p><div id="controls"></div>
     <div id="list"></div><div id="view" class="hidden"></div><button id="removed"></button>`,
    { url: "http://localhost/" }
  );
  global.window = dom.window;
  global.document = dom.window.document;
  const $ = (id) => dom.window.document.getElementById(id);
  let failGroupA;
  const groupAGate = new Promise((_resolve, reject) => (failGroupA = reject));
  const messages = [];
  const views = initLibraryViews({
    callHost: async (payload) => {
      if (payload.type === "get_favorites" && payload.group === "group a") {
        await groupAGate;
      }
      if (payload.type === "get_favorites") return { ok: true, items: OTHER };
      return { ok: true, thumbs: {} };
    },
    showMessage: (kind, text) => messages.push([kind, text]),
    elements: {
      libraryView: $("view"),
      downloadList: $("list"),
      downloadControls: $("controls"),
      dashboardSummary: $("summary"),
      dashboardLabel: $("label"),
      removedButton: $("removed"),
    },
    onChanged: () => {},
    getPlayer: () => ({ open: () => {} }),
    getPlayerName: () => "Haruna",
  });
  views.showFavorites("group a");
  views.showFavorites("group b");
  await settle();
  failGroupA(new Error("boom"));
  await settle();
  assert.deepEqual(messages, []);
});

test("opening a favorites view closes an open player first", async () => {
  const page = await setup();
  assert.equal(page.playersClosed(), 1, "the first view closed any player too");
  const before = page.host.length;

  page.views.showFavorites("group b");

  assert.equal(page.playersClosed(), 2);
  assert.deepEqual(
    page.host.slice(before).map((message) => message.type),
    ["closePlayer", "get_favorites"],
    "closed before the new view asked the host for anything"
  );
});

test("a favorite outside the library only plays: no Favorite, Remove, Folder or external player", async () => {
  const outside = {
    path: "/elsewhere/clips/c.mp4", relative: "", name: "c.mp4", handle: "clips", profile_url: null,
    exists: true, added: "2026-01-05 10:00:00", thumb: "k5",
  };
  const fbManaged = {
    path: "/srv/archive/group a/fbpage/fb.mp4", relative: "group a/fbpage/fb.mp4", name: "fb.mp4", handle: "fbpage",
    profile_url: null, exists: true, added: "2026-01-06 10:00:00", thumb: "k6",
  };
  const page = await setup({ favorites: { "group a": [outside, fbManaged, ...FAVORITES().slice(0, 1)] } });
  const [loose, fb, inside] = page.tiles();

  assert.deepEqual([...loose.querySelectorAll("button")].map((b) => b.textContent), ["Play"]);
  assert.match(loose.textContent, /Manage this video in its own folder\./);
  assert.ok([...inside.querySelectorAll("button")].map((b) => b.textContent).includes("Remove"));
  assert.equal(inside.textContent.includes("Manage this video"), false);

  page.button(loose, "Play").click();
  assert.equal(page.opened[0].items[0].managed, false);
  assert.equal(page.opened[0].items[1].managed, true);
  assert.equal(page.opened[0].items[1].profileUrl, null, "non-X library favorite passes null profileUrl to player");
  assert.equal(page.opened[0].items[2].profileUrl, "https://x.com/alice");
  const thumbPaths = page.host
    .filter((payload) => payload.type === "get_favorite_thumbnails")
    .flatMap((payload) => payload.paths);
  assert.deepEqual(thumbPaths, ["group a/fbpage/fb.mp4", "group a/alice/1.mp4"], "unmanaged favorite with empty relative path is not requested");
  assert.equal(loose.querySelector(".download-meta a"), null, "outside-library favorite handle is not linked to X");
  assert.equal(fb.querySelector(".download-meta a"), null, "managed non-X favorite handle is not linked to X");
  const insideLink = inside.querySelector(".download-meta a");
  assert.ok(insideLink, "managed X favorite handle links to X profile");
  assert.equal(insideLink.textContent, "@alice");
  assert.equal(insideLink.href, "https://x.com/alice");
});

test("Removed view links only items with verified X URLs and disables Show More while searching", async () => {
  const dom = new JSDOM(
    `<!doctype html><p id="label"></p><p id="summary"></p><div id="controls"></div>
     <div id="list"></div><div id="view" class="hidden"></div><button id="removed"></button>`,
    { url: "http://localhost/" }
  );
  global.window = dom.window;
  global.document = dom.window.document;
  const $ = (id) => dom.window.document.getElementById(id);

  const calls = [];
  let releaseBob;
  const bobGate = new Promise((resolve) => (releaseBob = resolve));
  const views = initLibraryViews({
    callHost: async (payload) => {
      calls.push(payload);
      if (payload.type === "get_removed") {
        if (payload.query === "bob") {
          await bobGate;
          return {
            ok: true,
            total: 1,
            items: [
              { id: "b".repeat(32), handle: "bob", group: "group a", name: "bob.mp4",
                size: 100, duration: 5, removed_at: "2026-01-02 10:00:00", reason: "removed", url: "https://x.com/bob/status/2" },
            ],
          };
        }
        return {
          ok: true,
          total: 2,
          items: [
            { id: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", handle: "alice", group: "group a", name: "alice.mp4",
              size: 100, duration: 5, removed_at: "2026-01-01 10:00:00", reason: "removed", url: null },
          ],
        };
      }
      return { ok: true, thumbs: {} };
    },
    showMessage: () => {},
    elements: {
      libraryView: $("view"),
      downloadList: $("list"),
      downloadControls: $("controls"),
      dashboardSummary: $("summary"),
      dashboardLabel: $("label"),
      removedButton: $("removed"),
    },
    onChanged: () => {},
    getPlayer: () => ({ open: () => {} }),
    getPlayerName: () => "Haruna",
  });

  $("removed").click();
  await settle();

  const view = $("view");
  assert.equal(view.querySelector(".download-meta a"), null, "removed item without URL is not linked to X");
  const showMore = [...view.querySelectorAll("button")].find((b) => b.textContent.startsWith("Show More"));
  assert.ok(showMore, "Show More button shown when more pages exist");
  assert.equal(showMore.disabled, false);

  const search = view.querySelector(".removed-search");
  search.value = "bob";
  search.dispatchEvent(new dom.window.Event("input", { bubbles: true }));
  assert.equal(showMore.disabled, true, "Show More disables immediately while new query is debouncing");
  showMore.click();

  await new Promise((resolve) => setTimeout(resolve, 220));
  showMore.click(); // Still loading bob page 0; must not cancel it or request offset 1.

  releaseBob();
  await settle();

  const removedCalls = calls.filter((c) => c.type === "get_removed");
  assert.deepEqual(
    removedCalls.map((c) => [c.query, c.offset]),
    [["", 0], ["bob", 0]],
    "Show More did not issue a mixed-query offset call or cancel the first page of the new query"
  );
  const bobLink = view.querySelector(".download-meta a");
  assert.ok(bobLink, "removed item with verified X URL links to X profile");
  assert.equal(bobLink.href, "https://x.com/bob");
  void views;
});

test("Removed view search sends query to get_removed without tearing down the search input", async () => {
  const page = await setup();
  const removedBtn = global.document.getElementById("removed");
  removedBtn.click();
  await page.settle();

  const search = page.view.querySelector(".removed-search");
  assert.ok(search, "removed search input is rendered");
  search.value = "alice";
  search.dispatchEvent(new global.window.Event("input", { bubbles: true }));
  await new Promise((resolve) => setTimeout(resolve, 220));
  await page.settle();

  const queries = page.host.filter((msg) => msg.type === "get_removed").map((msg) => msg.query);
  assert.equal(queries.at(-1), "alice");
  assert.equal(page.view.querySelector(".removed-search"), search, "same input node kept across re-render");
});
