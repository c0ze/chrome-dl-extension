import test from "node:test";
import assert from "node:assert/strict";
import { JSDOM } from "jsdom";
import { createPlayer, fileUrl, playerLabel } from "../extension/player.js";

const PATHS = ["/srv/archive/a.mp4", "/srv/archive/b.mp4", "/srv/archive/c.mp4"];

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

// A fresh page with the overlay container; pause() and load() are the
// media methods jsdom does not implement, so they are counted no-ops.
function setup({ items = PATHS, index = 0, handlers = {}, playerName = "haruna" } = {}) {
  const dom = new JSDOM(`<!doctype html><div id="player" class="hidden"></div>`, {
    url: "http://localhost/",
  });
  const { window } = dom;
  const calls = { pause: 0, load: 0 };
  window.HTMLMediaElement.prototype.pause = () => { calls.pause += 1; };
  window.HTMLMediaElement.prototype.load = () => { calls.load += 1; };

  const root = window.document.getElementById("player");
  const player = createPlayer({ root, playerName });
  const list = items.map((path, i) => ({ path, title: "alice", favorite: i === 0 }));
  const allHandlers = {
    toggleFavorite: async (item) => !item.favorite,
    remove: async () => true,
    external: () => {},
    ...handlers,
  };
  player.open(list, index, allHandlers);

  const q = (selector) => root.querySelector(selector);
  return {
    window,
    root,
    player,
    list,
    calls,
    video: q("video"),
    header: () => q(".player-title").textContent,
    notice: () => q(".player-notice"),
    failure: () => q(".player-failure"),
    button: (action) => q(`[data-action="${action}"]`),
  };
}

test("the external player's button is named after its program", () => {
  assert.equal(playerLabel("haruna"), "Haruna");
  assert.equal(playerLabel("mpv --fs"), "Mpv");
  assert.equal(playerLabel("/usr/bin/haruna"), "Haruna");
  assert.equal(playerLabel('"/opt/my player/vlc" --fullscreen'), "Vlc");
  assert.equal(playerLabel("'/opt/my player/vlc'"), "Vlc");
});

test("with no usable player command the button is just Player", () => {
  for (const command of ["", "   ", "/", undefined, null]) {
    assert.equal(playerLabel(command), "Player", String(command));
  }
});

test("fileUrl encodes each segment", () => {
  assert.equal(fileUrl("/srv/a b/#1 ?.mp4"), "file:///srv/a%20b/%231%20%3F.mp4");
  assert.equal(fileUrl("/srv/山田/x%.mp4"), "file:///srv/%E5%B1%B1%E7%94%B0/x%25.mp4");
});

test("the player starts muted on the chosen item", () => {
  const { video, header, root } = setup({ index: 1 });
  assert.equal(video.muted, true);
  assert.equal(video.controls, true);
  assert.equal(video.autoplay, true);
  assert.ok(video.src.endsWith("/srv/archive/b.mp4"), video.src);
  assert.ok(header().includes("2 of 3"), header());
  assert.ok(header().includes("@alice"), header());
  assert.equal(root.classList.contains("hidden"), false);
});

test("next and prev step through and stop at the ends", () => {
  const { button, header, video } = setup();
  assert.equal(button("prev").disabled, true);
  assert.equal(button("next").disabled, false);

  button("next").click();
  assert.ok(header().includes("2 of 3"), header());
  assert.ok(video.src.endsWith("/srv/archive/b.mp4"), video.src);
  assert.equal(button("prev").disabled, false);

  button("next").click();
  assert.ok(header().includes("3 of 3"), header());
  assert.equal(button("next").disabled, true);

  button("prev").click();
  assert.ok(header().includes("2 of 3"), header());
});

// The viewer turning the sound on or off with the video's own control.
function setSound(window, video, on) {
  video.muted = !on;
  video.dispatchEvent(new window.Event("volumechange"));
}

test("sound turned on stays on for the next and previous videos", () => {
  const { window, button, video } = setup();
  setSound(window, video, true);

  button("next").click();
  assert.equal(video.muted, false);
  button("prev").click();
  assert.equal(video.muted, false);
});

test("sound turned off again keeps the next videos muted", () => {
  const { window, button, video } = setup();
  setSound(window, video, true);
  setSound(window, video, false);

  button("next").click();
  assert.equal(video.muted, true);
});

test("the sound choice carries over to the next video opened from the list", () => {
  const { window, button, video, player, list } = setup();
  setSound(window, video, true);
  button("close").click();

  player.open(list, 2, { toggleFavorite: async () => true, remove: async () => true, external: () => {} });
  assert.equal(video.muted, false);
});

test("removing a middle video shows the next one; removing the last closes", async () => {
  const removed = [];
  const middle = setup({
    index: 1,
    handlers: { remove: async (item) => { removed.push(item.path); return true; } },
  });
  middle.button("remove").click();
  await tick();
  assert.deepEqual(removed, ["/srv/archive/b.mp4"]);
  assert.ok(middle.header().includes("2 of 2"), middle.header());
  assert.ok(middle.video.src.endsWith("/srv/archive/c.mp4"), middle.video.src);
  assert.equal(middle.root.classList.contains("hidden"), false);

  // At the end of the list the previous video is shown.
  middle.button("remove").click();
  await tick();
  assert.ok(middle.header().includes("1 of 1"), middle.header());
  assert.ok(middle.video.src.endsWith("/srv/archive/a.mp4"), middle.video.src);

  const last = setup({ items: [PATHS[0]] });
  last.button("remove").click();
  await tick();
  assert.equal(last.root.classList.contains("hidden"), true);
  assert.equal(last.video.hasAttribute("src"), false);
});

test("removing the last item of a longer list shows the one before it", async () => {
  const { button, header, video } = setup({ index: 2 });
  button("remove").click();
  await tick();
  assert.ok(header().includes("2 of 2"), header());
  assert.ok(video.src.endsWith("/srv/archive/b.mp4"), video.src);
});

test("a declined remove keeps the video", async () => {
  const { button, header, video, root } = setup({
    index: 1,
    handlers: { remove: async () => false },
  });
  button("remove").click();
  await tick();
  assert.ok(header().includes("2 of 3"), header());
  assert.ok(video.src.endsWith("/srv/archive/b.mp4"), video.src);
  assert.equal(root.classList.contains("hidden"), false);
  assert.equal(button("remove").disabled, false);
});

test("favorite reflects the handler's answer", async () => {
  let asked = null;
  const { button, list } = setup({
    index: 1,
    handlers: { toggleFavorite: async (item) => { asked = item; return true; } },
  });
  assert.ok(button("favorite").textContent.includes("☆"), button("favorite").textContent);
  button("favorite").click();
  await tick();
  assert.equal(asked, list[1]);
  assert.ok(button("favorite").textContent.includes("★"), button("favorite").textContent);
  assert.equal(button("favorite").classList.contains("active"), true);
  assert.equal(list[1].favorite, true);

  // The star is the item's own: stepping away and back keeps it.
  button("prev").click();
  assert.ok(button("favorite").textContent.includes("★"), "first item starts a favorite");
  button("next").click();
  assert.ok(button("favorite").textContent.includes("★"));
});

test("a favorite the handler turns off shows the empty star", async () => {
  const { button } = setup({ handlers: { toggleFavorite: async () => false } });
  assert.ok(button("favorite").textContent.includes("★"));
  button("favorite").click();
  await tick();
  assert.ok(button("favorite").textContent.includes("☆"));
  assert.equal(button("favorite").classList.contains("active"), false);
});

test("the external button carries the player's name and opens the current video", () => {
  let opened = null;
  const { button, list } = setup({
    index: 2,
    playerName: "mpv",
    handlers: { external: (item) => { opened = item; } },
  });
  assert.equal(button("external").textContent, "mpv");
  button("external").click();
  assert.equal(opened, list[2]);
});

test("the external button is renamed once the configured player is known", () => {
  // The overlay can be opened before the host's config has answered.
  const { button, player } = setup({ playerName: "" });
  assert.equal(button("external").textContent, "Player");
  player.setPlayerName("Haruna");
  assert.equal(button("external").textContent, "Haruna");
  player.setPlayerName("");
  assert.equal(button("external").textContent, "Player");
});

test("closing pauses, unloads the video and hides the overlay", () => {
  const { button, video, root, calls, player } = setup();
  const pausesBefore = calls.pause;
  const loadsBefore = calls.load;
  button("close").click();
  assert.equal(calls.pause, pausesBefore + 1);
  assert.equal(calls.load, loadsBefore + 1);
  assert.equal(video.hasAttribute("src"), false);
  assert.equal(root.classList.contains("hidden"), true);

  // A second close is a no-op.
  player.close();
  assert.equal(calls.pause, pausesBefore + 1);
});

test("Escape closes the player and only while it is open", () => {
  const { window, root, player, list } = setup();
  const press = () => window.document.dispatchEvent(new window.KeyboardEvent("keydown", { key: "Escape" }));
  press();
  assert.equal(root.classList.contains("hidden"), true);

  // Once closed, Escape does nothing; reopening works again.
  player.open(list, 0, { toggleFavorite: async () => true, remove: async () => true, external: () => {} });
  assert.equal(root.classList.contains("hidden"), false);
  press();
  assert.equal(root.classList.contains("hidden"), true);
});

test("other keys leave the player alone", () => {
  const { window, root } = setup();
  window.document.dispatchEvent(new window.KeyboardEvent("keydown", { key: "ArrowRight" }));
  assert.equal(root.classList.contains("hidden"), false);
});

test("the closed handler runs once when the player closes", async () => {
  let closed = 0;
  const { button, window } = setup({
    items: [PATHS[0], PATHS[1]],
    handlers: { closed: () => { closed += 1; } },
  });
  button("close").click();
  window.document.dispatchEvent(new window.KeyboardEvent("keydown", { key: "Escape" }));
  assert.equal(closed, 1);
});

test("a video that fails to load shows the error and keeps the buttons", () => {
  const { video, window, notice, button } = setup();
  assert.equal(notice().classList.contains("hidden"), true);
  video.dispatchEvent(new window.Event("error"));
  assert.equal(notice().classList.contains("hidden"), false);
  assert.equal(notice().textContent, "Could not play this file.");
  assert.equal(video.classList.contains("hidden"), true);
  assert.equal(button("external").hidden, false);

  // The next video clears the error.
  button("next").click();
  assert.equal(notice().classList.contains("hidden"), true);
  assert.equal(video.classList.contains("hidden"), false);
});

test("an error after closing is ignored", () => {
  const { video, window, notice, button } = setup();
  button("close").click();
  video.dispatchEvent(new window.Event("error"));
  assert.equal(notice().classList.contains("hidden"), true);
});

test("without file access the overlay explains how to turn it on", async () => {
  globalThis.chrome = { extension: { isAllowedFileSchemeAccess: async () => false } };
  try {
    const { video, notice, button, header } = setup();
    await tick();
    assert.equal(
      notice().textContent,
      "Turn on “Allow access to file URLs” for this extension in chrome://extensions."
    );
    assert.equal(notice().classList.contains("hidden"), false);
    assert.equal(video.hasAttribute("src"), false);
    assert.equal(button("external").disabled, false);
    assert.ok(header().includes("1 of 3"), header());
  } finally {
    delete globalThis.chrome;
  }
});

test("with file access the video loads once the check has answered", async () => {
  let asked = 0;
  globalThis.chrome = {
    extension: { isAllowedFileSchemeAccess: async () => { asked += 1; return true; } },
  };
  try {
    const { video, button, player, list } = setup();
    await tick();
    assert.ok(video.src.endsWith("/srv/archive/a.mp4"), video.src);
    assert.equal(video.muted, true);

    // The answer is kept for the next open, which loads at once.
    button("close").click();
    player.open(list, 1, { toggleFavorite: async () => true, remove: async () => true, external: () => {} });
    assert.ok(video.src.endsWith("/srv/archive/b.mp4"), video.src);
    assert.equal(asked, 1);
  } finally {
    delete globalThis.chrome;
  }
});

// A handler promise the test settles by hand, so the player can be closed
// while its Favorite or Remove is still pending.
function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

test("a rejected remove shows the failure, keeps the video and can be retried", async () => {
  let attempts = 0;
  const { button, header, video, failure } = setup({
    index: 1,
    handlers: {
      remove: async () => {
        attempts += 1;
        if (attempts === 1) throw new Error("permission denied");
        return true;
      },
    },
  });
  assert.equal(failure().classList.contains("hidden"), true);

  button("remove").click();
  await tick();
  assert.equal(failure().classList.contains("hidden"), false);
  assert.equal(failure().textContent, "Could not remove this file: permission denied");
  assert.ok(header().includes("2 of 3"), header());
  assert.ok(video.src.endsWith("/srv/archive/b.mp4"), video.src);
  assert.equal(video.classList.contains("hidden"), false, "the video keeps playing");
  assert.equal(button("remove").disabled, false);
  assert.equal(button("favorite").disabled, false);

  // The retry clears the failure and goes through.
  button("remove").click();
  await tick();
  assert.equal(attempts, 2);
  assert.equal(failure().classList.contains("hidden"), true);
  assert.ok(header().includes("2 of 2"), header());
  assert.ok(video.src.endsWith("/srv/archive/c.mp4"), video.src);
});

test("a rejected favorite shows the failure, keeps the star and can be retried", async () => {
  let attempts = 0;
  const { button, failure, list } = setup({
    handlers: {
      toggleFavorite: async () => {
        attempts += 1;
        if (attempts === 1) throw new Error("host not responding");
        return false;
      },
    },
  });
  assert.ok(button("favorite").textContent.includes("★"));

  button("favorite").click();
  await tick();
  assert.equal(failure().textContent, "Could not update the favorite: host not responding");
  assert.ok(button("favorite").textContent.includes("★"), "the star did not change");
  assert.equal(list[0].favorite, true);
  assert.equal(button("favorite").disabled, false);

  button("favorite").click();
  await tick();
  assert.equal(failure().classList.contains("hidden"), true);
  assert.ok(button("favorite").textContent.includes("☆"));
});

test("a failure without a message still says what failed, and the next video clears it", async () => {
  const { button, failure } = setup({
    handlers: { remove: () => Promise.reject(undefined) },
  });
  button("remove").click();
  await tick();
  assert.equal(failure().textContent, "Could not remove this file.");

  button("next").click();
  assert.equal(failure().classList.contains("hidden"), true);
});

test("closing while a favorite is pending closes at once and reports closed after it settles", async () => {
  const pending = deferred();
  const seen = [];
  const { window, root, video, list } = setup({
    handlers: {
      toggleFavorite: () => pending.promise,
      closed: () => { seen.push(list[0].favorite); },
    },
  });
  const favoriteButton = root.querySelector('[data-action="favorite"]');
  favoriteButton.click();
  window.document.dispatchEvent(new window.KeyboardEvent("keydown", { key: "Escape" }));

  assert.equal(root.classList.contains("hidden"), true, "the overlay closes at once");
  assert.equal(video.hasAttribute("src"), false);
  assert.deepEqual(seen, [], "closed waits for the pending favorite");

  pending.resolve(false);
  await tick();
  assert.deepEqual(seen, [false], "closed runs once, after the new state is on the item");
});

test("closing while a remove is pending reports closed after it settles", async () => {
  const pending = deferred();
  let closed = 0;
  const { button, root, header } = setup({
    handlers: { remove: () => pending.promise, closed: () => { closed += 1; } },
  });
  button("remove").click();
  button("close").click();
  assert.equal(root.classList.contains("hidden"), true);
  assert.equal(closed, 0);

  pending.resolve(true);
  await tick();
  assert.equal(closed, 1);
  assert.equal(root.classList.contains("hidden"), true, "a remove after close does not reopen it");
  assert.ok(header().includes("1 of 3"), "the closed player is left as it was");
});

test("closed also runs when the pending action fails after the player closed", async (t) => {
  t.mock.method(console, "error", () => {});
  const pending = deferred();
  let closed = 0;
  const { button } = setup({
    handlers: { remove: () => pending.promise, closed: () => { closed += 1; } },
  });
  button("remove").click();
  button("close").click();
  pending.reject(new Error("gone"));
  await tick();
  assert.equal(closed, 1);
});

test("removing the last video reports closed once, after the remove", async () => {
  const order = [];
  const { button } = setup({
    items: [PATHS[0]],
    handlers: {
      remove: async () => { order.push("removed"); return true; },
      closed: () => { order.push("closed"); },
    },
  });
  button("remove").click();
  await tick();
  assert.deepEqual(order, ["removed", "closed"]);
});

test("a video the host cannot act on plays with no Favorite, Remove or external player", () => {
  const page = setup({ items: [] });
  const list = [
    { path: "/elsewhere/a.mp4", title: "alice", favorite: true, managed: false },
    { path: "/srv/archive/b.mp4", title: "bob", favorite: true },
  ];
  page.player.open(list, 0, { toggleFavorite: async () => true, remove: async () => true, external: () => {} });
  const hidden = (action) => page.button(action).classList.contains("hidden");

  assert.deepEqual(["favorite", "remove", "external"].map(hidden), [true, true, true]);
  assert.equal(page.root.querySelector(".player-note").classList.contains("hidden"), false);
  assert.match(page.root.querySelector(".player-note").textContent, /Manage this video in its own folder/);
  assert.equal(page.button("prev").classList.contains("hidden"), false, "Prev and Next still work");
  assert.ok(page.video.src.endsWith("/elsewhere/a.mp4"), page.video.src);

  page.button("next").click();
  assert.deepEqual(["favorite", "remove", "external"].map(hidden), [false, false, false]);
  assert.equal(page.root.querySelector(".player-note").classList.contains("hidden"), true);
});

test("opening over an open player ends the first session and clears its failure", async () => {
  const closed = [];
  const page = setup({
    handlers: { toggleFavorite: async () => { throw new Error("The host said no."); }, closed: () => closed.push("first") },
  });
  page.button("favorite").click();
  await tick();
  assert.equal(page.failure().classList.contains("hidden"), false, "the failure is showing");

  page.player.open([{ path: "/srv/archive/z.mp4", title: "zed", favorite: false }], 0, {
    toggleFavorite: async () => true, remove: async () => true, external: () => {}, closed: () => closed.push("second"),
  });

  assert.deepEqual(closed, ["first"], "the first session settled when the second opened");
  assert.equal(page.failure().classList.contains("hidden"), true, "the old failure is gone");
  assert.ok(page.header().includes("@zed"), page.header());
  assert.ok(page.video.src.endsWith("/srv/archive/z.mp4"), page.video.src);

  page.button("close").click();
  assert.deepEqual(closed, ["first", "second"]);
});

test("the player header links only items with a verified X profileUrl, leaving non-X and unmanaged titles plain", () => {
  const page = setup({ items: [] });
  page.player.open(
    [
      { path: "/srv/archive/a.mp4", title: "alice", profileUrl: "https://x.com/alice", favorite: false },
      { path: "/srv/archive/fb.mp4", title: "fbpage", favorite: false },
      { path: "/elsewhere/b.mp4", title: "carol", profileUrl: "https://x.com/carol", favorite: true, managed: false },
    ],
    0,
    { toggleFavorite: async () => true, remove: async () => true, external: () => {} }
  );

  const link = page.root.querySelector(".player-title a");
  assert.ok(link, "verified managed X item is a link");
  assert.equal(link.textContent, "@alice");
  assert.equal(link.href, "https://x.com/alice");
  assert.equal(page.header(), "@alice · 1 of 3");

  page.button("next").click();
  assert.equal(page.root.querySelector(".player-title a"), null, "managed item without verified profileUrl is not linked");
  assert.equal(page.header(), "@fbpage · 2 of 3");

  page.button("next").click();
  assert.equal(page.root.querySelector(".player-title a"), null, "outside-library title is not linked to X");
  assert.equal(page.header(), "@carol · 3 of 3");
});

test("auto-next advances on ended when enabled and stops when toggled off", () => {
  const { window, video, button, header } = setup({ index: 0 });
  assert.equal(button("auto-next").classList.contains("active"), true);

  video.dispatchEvent(new window.Event("ended"));
  assert.ok(header().includes("2 of 3"), "auto-next advances to video 2");

  button("auto-next").click();
  assert.equal(button("auto-next").classList.contains("active"), false);
  video.dispatchEvent(new window.Event("ended"));
  assert.ok(header().includes("2 of 3"), "stays on video 2 when auto-next is off");
});

test("loop control cycles Off -> Loop 1 -> Loop All and wraps the playlist", () => {
  const { window, video, button, header } = setup({ index: 2 });
  assert.equal(button("loop").textContent, "Loop");
  assert.equal(video.loop, false);

  // Off -> Loop 1
  button("loop").click();
  assert.equal(button("loop").textContent, "Loop 1");
  assert.equal(video.loop, true);
  video.dispatchEvent(new window.Event("ended"));
  assert.ok(header().includes("3 of 3"), "Loop 1 stays on the current video");

  // Loop 1 -> Loop All
  button("loop").click();
  assert.equal(button("loop").textContent, "Loop All");
  assert.equal(video.loop, false);
  video.dispatchEvent(new window.Event("ended"));
  assert.ok(header().includes("1 of 3"), "Loop All wraps from the last video back to the first");

  // Loop All -> Off
  button("loop").click();
  assert.equal(button("loop").textContent, "Loop");
  assert.equal(video.loop, false);
});

test("keyboard triage shortcuts navigate, favorite, mute, toggle playback modes, and ignore inputs", async () => {
  const favCalls = [];
  const removeCalls = [];
  const { window, video, button, header, root } = setup({
    index: 0,
    handlers: {
      toggleFavorite: async (item) => {
        favCalls.push(item.path);
        return !item.favorite;
      },
      remove: async (item) => {
        removeCalls.push(item.path);
        return true;
      },
      getTags: async () => ({ tags: ["dance"], known: ["dance", "outdoor"] }),
      setTags: async (_item, tags) => ({ tags, known: ["dance", "outdoor", ...tags] }),
    },
  });
  await tick();

  const press = (key, target = window.document) =>
    target.dispatchEvent(new window.KeyboardEvent("keydown", { key, bubbles: true }));

  press("ArrowRight");
  assert.ok(header().includes("2 of 3"));
  press("ArrowLeft");
  assert.ok(header().includes("1 of 3"));

  press("m");
  assert.equal(video.muted, false);
  press("M");
  assert.equal(video.muted, true);

  press("l");
  assert.equal(button("loop").textContent, "Loop 1");
  press("a");
  assert.equal(button("auto-next").classList.contains("active"), false);

  press("f");
  await tick();
  assert.deepEqual(favCalls, [PATHS[0]]);

  // Typing inside the tag input must not trigger player shortcuts.
  const tagInput = root.querySelector(".player-tag-input");
  assert.ok(tagInput, "tag bar is visible when tag handlers are provided");
  press("Delete", tagInput);
  await tick();
  assert.deepEqual(removeCalls, []);

  press("Delete");
  await tick();
  assert.deepEqual(removeCalls, [PATHS[0]]);
  assert.ok(header().includes("1 of 2"));
});

test("tag bar renders known tags, toggles tags, and adds new comma-separated tags", async () => {
  const saved = [];
  const { root } = setup({
    index: 0,
    handlers: {
      getTags: async () => ({ tags: ["dance"], known: ["dance", "outdoor"], favorite: true }),
      setTags: async (_item, tags) => {
        saved.push(tags);
        return { tags, known: [...new Set(["dance", "outdoor", ...tags])] };
      },
    },
  });
  await tick();

  const chips = () => [...root.querySelectorAll(".player-tag-chip")];
  assert.deepEqual(chips().map((c) => [c.textContent, c.classList.contains("active")]), [
    ["dance", true],
    ["outdoor", false],
  ]);

  chips()[1].click();
  await tick();
  assert.deepEqual(saved[0], ["dance", "outdoor"]);

  const input = root.querySelector(".player-tag-input");
  input.value = "night, slow";
  root.querySelector(".player-tag-form").dispatchEvent(new root.ownerDocument.defaultView.Event("submit", { cancelable: true }));
  await tick();
  assert.deepEqual(saved[1], ["dance", "outdoor", "night", "slow"]);
  assert.equal(input.value, "", "input clears after successful tag save");
});

test("tag bar stays disabled while getTags is pending or failed so early edits cannot wipe existing tags", async () => {
  const pendingTags = deferred();
  const saved = [];
  const { root, window } = setup({
    index: 0,
    handlers: {
      getTags: () => pendingTags.promise,
      setTags: async (_item, tags) => {
        saved.push(tags);
        return { tags, known: tags };
      },
    },
  });

  const input = root.querySelector(".player-tag-input");
  const submit = root.querySelector(".player-tag-form button[type='submit']");
  assert.equal(input.disabled, true, "tag input disabled while getTags is in flight");
  assert.equal(submit.disabled, true, "tag submit disabled while getTags is in flight");

  input.value = "fresh";
  root.querySelector(".player-tag-form").dispatchEvent(new window.Event("submit", { cancelable: true }));
  await tick();
  assert.deepEqual(saved, [], "submitting before getTags settles does not overwrite existing tags");

  pendingTags.resolve({ tags: ["existing"], known: ["existing"] });
  await tick();
  assert.equal(input.disabled, false, "tag input enabled after getTags succeeds");

  input.value = "fresh";
  root.querySelector(".player-tag-form").dispatchEvent(new window.Event("submit", { cancelable: true }));
  await tick();
  assert.deepEqual(saved, [["existing", "fresh"]], "existing tags preserved when saving after load");
});

test("ended during a busy favorite save advances once the save finishes, without double-advancing on remove", async () => {
  const favGate = deferred();
  const removeGate = deferred();
  const { window, video, button, header } = setup({
    index: 0,
    handlers: {
      toggleFavorite: () => favGate.promise,
      remove: () => removeGate.promise,
    },
  });

  button("favorite").click();
  video.dispatchEvent(new window.Event("ended"));
  assert.ok(header().includes("1 of 3"), "waits while favorite save is in flight");

  favGate.resolve(false);
  await tick();
  assert.ok(header().includes("2 of 3"), "advances to video 2 once favorite save finishes");

  // If the video ends while Remove is in flight, removing it moves to the next video once (no extra step).
  button("remove").click();
  video.dispatchEvent(new window.Event("ended"));
  removeGate.resolve(true);
  await tick();
  assert.ok(header().includes("2 of 2"), "shows the replacement item without skipping past it");
});

test("an in-flight tag save from a closed session does not clear a newly opened session's tag draft", async () => {
  const saveGate = deferred();
  let call = 0;
  const page = setup({
    index: 0,
    handlers: {
      getTags: async () => ({ tags: ["dance"], known: ["dance"] }),
      setTags: () => {
        call += 1;
        return call === 1 ? saveGate.promise : Promise.resolve({ tags: ["dance"], known: ["dance"] });
      },
    },
  });
  await tick();

  const input = page.root.querySelector(".player-tag-input");
  input.value = "first";
  page.root.querySelector(".player-tag-form").dispatchEvent(new page.window.Event("submit", { cancelable: true }));

  page.button("close").click();
  page.player.open(page.list, 1, {
    toggleFavorite: async () => true,
    remove: async () => true,
    external: () => {},
    getTags: async () => ({ tags: ["outdoor"], known: ["outdoor"] }),
    setTags: async (_item, tags) => ({ tags, known: tags }),
  });
  await tick();

  input.value = "second-draft";
  saveGate.resolve({ tags: ["dance", "first"], known: ["dance", "first"] });
  await tick();
  assert.equal(input.value, "second-draft", "old session save did not clear the new session's draft");
});
