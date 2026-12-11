import test, { afterEach } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { JSDOM } from "jsdom";

const ROOT = new URL("..", import.meta.url);
const HTML = readFileSync(new URL("extension/library.html", ROOT), "utf8");
const LIBRARY = "/srv/archive/media/twitter";

const openWindows = [];
afterEach(() => openWindows.splice(0).forEach((window) => window.close()));

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
const settle = async () => {
  for (let i = 0; i < 15; i += 1) await tick();
};

async function bootLibrary({ broken = [], identical = [], similar = [], holdBroken = null } = {}) {
  const dom = new JSDOM(HTML, { url: "http://localhost/library.html", pretendToBeVisual: true });
  const { window } = dom;
  openWindows.push(window);
  window.confirm = () => true;
  window.HTMLMediaElement.prototype.pause = () => {};
  window.HTMLMediaElement.prototype.load = () => {};
  globalThis.window = window;
  globalThis.document = window.document;

  const log = [];
  const hostReply = async (payload) => {
    log.push(payload);
    switch (payload.type) {
      case "get_config":
        return { ok: true, config: { player: "haruna" } };
      case "get_handles":
        return {
          ok: true,
          handles: [
            {
              handle: "alice",
              aliases: [],
              folders: [{ group: "group a", name: "alice", base_dir: `${LIBRARY}/group a` }],
            },
          ],
        };
      case "get_library_scan":
        return {
          ok: true,
          state: "done",
          library_root: LIBRARY,
          scanned: 4,
          finished_at: "2026-12-01 10:00:00",
          broken_count: broken.length,
          group_count: identical.length + similar.length,
          identical_count: identical.length,
          duplicate_bytes: 1024,
        };
      case "get_library_report": {
        if (payload.kind === "broken" && holdBroken) await holdBroken;
        const map = { broken, identical, similar };
        const list = map[payload.kind] || [];
        return { ok: true, kind: payload.kind, total: list.length, offset: payload.offset, items: list };
      }
      case "get_video_tags":
        return { ok: true, tags: ["dance"], known: ["dance"], favorite: true };
      case "set_video_tags":
        return { ok: true, tags: payload.tags, known: payload.tags, favorite: true };
      case "get_library_thumbnails":
        return { ok: true, thumbs: {} };
      default:
        return { ok: true, removed: 1 };
    }
  };

  globalThis.chrome = {
    runtime: {
      lastError: undefined,
      sendNativeMessage: (_name, payload, callback) => {
        hostReply(payload).then((response) => setTimeout(() => callback(response), 0));
      },
    },
  };

  await import(`../extension/library.js?run=${bootLibrary.count++}`);
  await settle();
  const $ = (selector) => window.document.querySelector(selector);
  const $$ = (selector) => [...window.document.querySelectorAll(selector)];
  return { window, $, $$, log };
}
bootLibrary.count = 0;

test("Library Check Play button opens the inline player over a duplicate group", async () => {
  const page = await bootLibrary({
    identical: [
      {
        kind: "identical",
        files: [
          { path: "group a/alice/a.mp4", size: 2048, width: 640, height: 360, duration: 5, thumb: "t1" },
          { path: "group b/bob/b.mp4", size: 2048, width: 640, height: 360, duration: 5, thumb: "t1" },
        ],
      },
    ],
  });

  const playButton = page.$$("#report-list button").find((b) => b.textContent === "Play");
  assert.ok(playButton, "tile has inline Play button");
  playButton.click();
  await settle();

  assert.equal(page.$("#player").classList.contains("hidden"), false, "inline player opened");
  assert.match(page.$(".player-title").textContent, /@alice · 1 of 2/);
  const aliceLink = page.$(".player-title a");
  assert.ok(aliceLink, "known X handle in Library Check links to X");
  assert.equal(aliceLink.href, "https://x.com/alice");
  assert.equal(page.$(".player-video").src, `file://${encodeURI(`${LIBRARY}/group a/alice/a.mp4`)}`);
  assert.ok(page.$(".player-tag-chip"), "vtag tags loaded into Library Check player");

  page.$(".player [data-action='next']").click();
  await settle();
  assert.match(page.$(".player-title").textContent, /@bob · 2 of 2/);
  assert.equal(page.$(".player-title a"), null, "folder not in known X handles is not linked to X");
});

test("switching Library Check tabs drops a stale Broken response without crashing", async () => {
  let releaseBroken;
  const holdBroken = new Promise((resolve) => (releaseBroken = resolve));
  const page = await bootLibrary({
    holdBroken,
    broken: [{ path: "group a/alice/bad.mp4", size: 100, error: "cut short" }],
    identical: [
      {
        kind: "identical",
        files: [
          { path: "group a/alice/a.mp4", size: 2048, width: 640, height: 360, duration: 5, thumb: "t1" },
          { path: "group a/alice/b.mp4", size: 2048, width: 640, height: 360, duration: 5, thumb: "t1" },
        ],
      },
    ],
  });

  page.$("#tab-broken").click();
  page.$("#tab-identical").click();
  await settle();
  releaseBroken();
  await settle();

  assert.equal(page.$$("#report-list .download-tile").length, 2, "identical tiles stayed intact");
});
