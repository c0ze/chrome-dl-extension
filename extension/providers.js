export const TWITTER_HOSTS = [
  "twitter.com",
  "www.twitter.com",
  "mobile.twitter.com",
  "x.com",
  "www.x.com",
];

export const FACEBOOK_HOSTS = [
  "facebook.com",
  "www.facebook.com",
  "m.facebook.com",
  "web.facebook.com",
];

export const RESERVED_PROFILE_USERNAMES = [
  "home",
  "explore",
  "notifications",
  "messages",
  "i",
  "settings",
  "search",
  "compose",
  "jobs",
  "lists",
  "bookmarks",
  "communities",
  "premium",
  "tos",
  "privacy",
  "login",
  "signup",
  "logout",
  "account",
  "intent",
  "share",
  "hashtag",
  "topics",
  "verified-choose",
  "download",
];

// The tabs of a profile page that all belong to the same profile.
const TWITTER_PROFILE_TABS = ["media", "with_replies", "reposts", "highlights", "articles", "likes"];

/**
 * The handle of the X/Twitter profile a URL shows: the profile itself or one of
 * its tabs (/<handle>, /<handle>/media, /<handle>/with_replies, ...). A post,
 * an unknown sub-page or a reserved route is not a profile.
 */
export function twitterProfileUsername(rawUrl) {
  try {
    const url = new URL(rawUrl);
    if (!TWITTER_HOSTS.includes(url.hostname)) {
      return null;
    }
    // Exactly one leading slash, a single separator before an optional tab and
    // an optional trailing slash: empty segments (//alice, /alice//likes) are
    // other paths, not the profile.
    const match = url.pathname.match(/^\/([^/]+)(?:\/([^/]+))?\/?$/);
    if (!match) {
      return null;
    }
    const [, candidate, tab] = match;
    if (tab !== undefined && !TWITTER_PROFILE_TABS.includes(tab.toLowerCase())) {
      return null;
    }
    if (!/^[A-Za-z0-9_]{1,15}$/.test(candidate)) {
      return null;
    }
    return RESERVED_PROFILE_USERNAMES.includes(candidate.toLowerCase()) ? null : candidate;
  } catch (_error) {
    return null;
  }
}

/**
 * The page a Twitter profile scan reads: the Posts tab. X's Videos tab
 * (/<handle>/media) only lists posts holding exactly one video and nothing
 * else, so a post with two videos, or a video and photos, never shows there.
 */
export function twitterPostsUrl(username) {
  return `https://x.com/${username}`;
}

/**
 * Which of the two pages a scan reads a URL is for this profile: "posts"
 * (/<handle>) or "media" (/<handle>/media), else null. A query or fragment does
 * not matter; another tab of the profile, or another page, is null.
 */
export function scanPageTab(rawUrl, username) {
  try {
    const url = new URL(rawUrl);
    if (!username || !TWITTER_HOSTS.includes(url.hostname)) {
      return null;
    }
    const match = url.pathname.match(/^\/([^/]+)(\/media)?\/?$/i);
    if (!match || match[1].toLowerCase() !== String(username).toLowerCase()) {
      return null;
    }
    return match[2] ? "media" : "posts";
  } catch (_error) {
    return null;
  }
}

/** Whether a URL is the profile's Posts or Media tab (see scanPageTab). */
export function isScanPageUrl(rawUrl, username) {
  return scanPageTab(rawUrl, username) !== null;
}

/**
 * The one URL a Twitter profile batch is always started with, whichever tab
 * the profile was seen on, so the host validates a single shape.
 */
export function twitterMediaUrl(handle) {
  return `https://x.com/${handle}/media`;
}

export const FACEBOOK_RESERVED_SEGMENTS = [
  "reel", "reels", "watch", "groups", "marketplace", "events", "pages",
  "profile.php", "story.php", "photo", "share", "people", "login",
  "settings", "messages", "notifications",
];

export function facebookProfileReelsKey(rawUrl) {
  try {
    const url = new URL(rawUrl);
    if (!FACEBOOK_HOSTS.includes(url.hostname)) {
      return null;
    }
    const parts = url.pathname.split("/").filter(Boolean);

    if (parts.length === 1 && parts[0] === "profile.php") {
      if (url.searchParams.get("sk") !== "reels_tab") {
        return null;
      }
      const id = url.searchParams.get("id") || "";
      return /^\d+$/.test(id) ? id : null;
    }

    // /people/<name-segment>/<digits> — the numeric id is the key, matching
    // profile.php?id=<digits> so the same profile keys the same batch however
    // it is reached. Checked before the two-segment vanity rule below since it
    // is a structurally different (three-segment) form.
    if (parts.length === 3 && parts[0].toLowerCase() === "people") {
      if (url.searchParams.get("sk") !== "reels_tab") {
        return null;
      }
      const id = parts[2];
      return /^\d+$/.test(id) ? id : null;
    }

    if (parts.length === 2 && parts[1].toLowerCase() === "reels") {
      const candidate = parts[0];
      if (FACEBOOK_RESERVED_SEGMENTS.includes(candidate.toLowerCase())) {
        return null;
      }
      return /^(?=[A-Za-z0-9.\-]{1,60}$)(?=.*[A-Za-z0-9])[A-Za-z0-9.\-]+$/.test(candidate)
        ? candidate
        : null;
    }

    return null;
  } catch (_error) {
    return null;
  }
}

/**
 * The percent-decoded name segment from a /people/<name>/<digits> URL, or
 * null for any other URL shape. Never throws on malformed percent-encoding —
 * callers fall back to the numeric id in that case.
 */
export function facebookPeopleUrlName(rawUrl) {
  try {
    const url = new URL(rawUrl);
    if (!FACEBOOK_HOSTS.includes(url.hostname)) {
      return null;
    }
    const parts = url.pathname.split("/").filter(Boolean);
    if (parts.length !== 3 || parts[0].toLowerCase() !== "people") {
      return null;
    }
    const decoded = decodeURIComponent(parts[1]).trim();
    return decoded || null;
  } catch (_error) {
    return null;
  }
}

export function batchTargetForUrl(rawUrl) {
  const twitterKey = twitterProfileUsername(rawUrl);
  if (twitterKey) {
    return { provider: "twitter", key: twitterKey };
  }

  const facebookKey = facebookProfileReelsKey(rawUrl);
  if (facebookKey) {
    return { provider: "facebook", key: facebookKey };
  }

  return null;
}

// The larger of two post ids (X ids grow over time). Compared as BigInt: the
// ids are longer than a double holds exactly.
function newerPostId(a, b) {
  const ids = [a, b].filter((id) => /^\d+$/.test(String(id ?? "")));
  if (!ids.length) {
    return null;
  }
  return ids.reduce((newest, id) => (BigInt(id) > BigInt(newest) ? id : newest));
}

/**
 * Joins the two reads of a Twitter profile, its Posts tab and its Media tab,
 * into one result. Each pass is { ok, gone?, error?, urls, partial, complete,
 * newestId }; `media` is null when it was never read (the Posts pass failed, or
 * the tab would not open).
 *
 * The Posts pass decides whether there is a result at all. A Media pass that
 * fails costs completeness only, since the Posts videos are still good; a
 * profile that is gone stops the scan whichever pass noticed.
 */
export function mergeScanPasses(posts, media) {
  const postUrls = Array.isArray(posts.urls) ? posts.urls : [];
  if (!posts.ok) {
    return {
      ok: false,
      gone: Boolean(posts.gone),
      error: posts.error || null,
      urls: postUrls,
      partial: Boolean(posts.partial),
      complete: false,
      newestId: posts.newestId ?? null,
    };
  }

  if (media && !media.ok && media.gone) {
    return {
      ok: false,
      gone: true,
      error: media.error || null,
      urls: postUrls,
      partial: true,
      complete: false,
      newestId: posts.newestId ?? null,
    };
  }

  const mediaRead = Boolean(media && media.ok);
  const mediaUrls = mediaRead && Array.isArray(media.urls) ? media.urls : [];
  return {
    ok: true,
    gone: false,
    error: null,
    urls: [...new Set([...postUrls, ...mediaUrls])],
    // Which tab is only part read, so a later pass over one tab cannot clear
    // the other's: Media counts when it could not be opened at all.
    partialTabs: [posts.partial ? "posts" : null, !mediaRead || media.partial ? "media" : null].filter(Boolean),
    partial: Boolean(posts.partial) || !mediaRead || Boolean(media.partial),
    complete: Boolean(posts.complete) && mediaRead && Boolean(media.complete),
    newestId: newerPostId(posts.newestId, mediaRead ? media.newestId : null),
  };
}

/**
 * Runs in the scanned page. Must stay closure-free: everything it needs arrives
 * through `options` because chrome.scripting serialises the function source.
 *
 * One call scans for at most `options.budgetMs` so the service worker keeps
 * getting API responses (and therefore stays alive) while a long scan runs.
 *
 * The page must be in front while it is read: X and Facebook load and draw more
 * of a timeline only in a page the browser is drawing. In a tab behind another
 * one, or a minimised window, a scroll moves the offset and nothing else, so
 * such a page is not scrolled and its scan ends as part read (`capped`).
 */
export async function profileScanChunk(options) {
  // Whether the browser draws a frame of this page within `ms`. A page with no
  // frame clock at all (a test DOM) counts as drawn.
  const drawsWithin = (ms) =>
    new Promise((resolve) => {
      if (typeof window.requestAnimationFrame !== "function") {
        resolve(true);
        return;
      }
      const timer = window.setTimeout(() => resolve(false), ms);
      window.requestAnimationFrame(() => {
        window.clearTimeout(timer);
        resolve(true);
      });
    });
  const frameWaitMs = options.frameWaitMs || 1000;
  // Looks in a row that found the page undrawn before the scan gives it up.
  const maxUndrawn = 3;

  if (options.provider === "facebook") {
    const fbHosts = new Set(options.hosts || []);

    function facebookReelsKeyFromLocation() {
      try {
        const url = new URL(window.location.href);
        if (!fbHosts.has(url.hostname)) {
          return null;
        }
        const parts = url.pathname.split("/").filter(Boolean);

        if (parts.length === 1 && parts[0] === "profile.php") {
          if (url.searchParams.get("sk") !== "reels_tab") {
            return null;
          }
          const id = url.searchParams.get("id") || "";
          return /^\d+$/.test(id) ? id : null;
        }

        // /people/<name-segment>/<digits> — the numeric id is the key, matching
        // profile.php?id=<digits> so the same profile keys the same batch
        // however it is reached. Checked before the two-segment vanity rule
        // below since it is a structurally different (three-segment) form.
        // Kept in exact behavioural agreement with facebookProfileReelsKey and
        // its host-side counterpart facebook_profile_reels_key.
        if (parts.length === 3 && parts[0].toLowerCase() === "people") {
          if (url.searchParams.get("sk") !== "reels_tab") {
            return null;
          }
          const id = parts[2];
          return /^\d+$/.test(id) ? id : null;
        }

        if (parts.length === 2 && parts[1].toLowerCase() === "reels") {
          const candidate = parts[0];
          const reservedSegments = [
            "reel", "reels", "watch", "groups", "marketplace", "events", "pages",
            "profile.php", "story.php", "photo", "share", "people", "login",
            "settings", "messages", "notifications",
          ];
          if (reservedSegments.includes(candidate.toLowerCase())) {
            return null;
          }
          return /^(?=[A-Za-z0-9.\-]{1,60}$)(?=.*[A-Za-z0-9])[A-Za-z0-9.\-]+$/.test(candidate)
            ? candidate
            : null;
        }

        return null;
      } catch (_error) {
        return null;
      }
    }

    const facebookKey = facebookReelsKeyFromLocation();
    if (!facebookKey) {
      return { ok: false, error: "Open a Facebook profile reels page first." };
    }

    const expectedFacebookUsername = options.expectedUsername || "";
    if (expectedFacebookUsername && expectedFacebookUsername.toLowerCase() !== facebookKey.toLowerCase()) {
      return {
        ok: false,
        error: "Open the matching Facebook profile reels page before starting a profile download.",
      };
    }

    // Multilingual "this is not the profile's own content" wording. Substring
    // match, case-insensitive. Facebook class names are randomised per build
    // and per locale, so wording + ARIA structure are the only signals left.
    const suggestionWords = [
      "suggested", "suggestions", "people also watched", "reels for you", "for you",
      "you might like", "recommended",
      "おすすめ", "あなたへのおすすめ", "関連",
      "sugerencias", "para ti",
      "sugestões", "para você",
      "pour vous",
      "vorschläge", "für dich",
    ];

    // True when `node` sits inside a nested/embedded/quoted-post wrapper, i.e.
    // shared or repost content that does not belong to the scanned profile.
    function isEmbeddedFacebookContent(node, root) {
      let element = node.parentElement;
      while (element && element !== root) {
        if (element.getAttribute("role") === "article") {
          return true;
        }
        const testId = (element.getAttribute("data-testid") || "").toLowerCase();
        if (testId.includes("attachment") || testId.includes("quoted")) {
          return true;
        }
        if (element.getAttribute("role") === "link") {
          return true;
        }
        element = element.parentElement;
      }
      return false;
    }

    // True when `node` looks like a labelled content section: a `<section>`,
    // an explicit region/complementary role, or anything carrying its own
    // aria-label(ledby). These are the nodes whose label we inspect for
    // suggestion wording.
    function isSectionLike(element) {
      if (element.tagName === "SECTION") {
        return true;
      }
      const role = element.getAttribute("role");
      if (role === "region" || role === "complementary") {
        return true;
      }
      if (element.hasAttribute("aria-label") || element.hasAttribute("aria-labelledby")) {
        return true;
      }
      return false;
    }

    // First h1/h2/h3 within `element`'s own subtree, without descending into
    // a nested section-like boundary (other than `element` itself) - so a
    // high-level ancestor never inherits headings that belong to a more
    // specific nested section.
    function ownHeadingText(element) {
      const stack = Array.from(element.children);
      while (stack.length) {
        const child = stack.shift();
        if (/^H[123]$/.test(child.tagName)) {
          return (child.textContent || "").trim();
        }
        if (isSectionLike(child)) {
          continue;
        }
        stack.unshift(...Array.from(child.children));
      }
      return "";
    }

    function sectionLabel(element) {
      const ariaLabel = element.getAttribute("aria-label");
      if (ariaLabel && ariaLabel.trim()) {
        return ariaLabel.trim();
      }
      const labelledBy = element.getAttribute("aria-labelledby");
      if (labelledBy) {
        const labelNode = document.getElementById(labelledBy);
        const labelText = (labelNode?.textContent || "").trim();
        if (labelText) {
          return labelText;
        }
      }
      return ownHeadingText(element);
    }

    function looksLikeSuggestion(text) {
      const lower = text.toLowerCase();
      return suggestionWords.some((word) => lower.includes(word));
    }

    // Bias toward under-collection: any ambiguity here means "exclude".
    function isSuggestedOrUnscoped(anchor, root) {
      let node = anchor.parentElement;
      while (node && node !== root) {
        if (isSectionLike(node)) {
          const label = sectionLabel(node);
          if (label && looksLikeSuggestion(label)) {
            return true;
          }
        }
        node = node.parentElement;
      }
      return false;
    }

    function collectFacebookReels() {
      const root = document.querySelector("[role='main']");
      if (!root) {
        return [];
      }
      const found = [];
      root.querySelectorAll("a[href*='/reel/']").forEach((anchor) => {
        let resolved;
        try {
          resolved = new URL(anchor.href, window.location.href);
        } catch (_error) {
          return;
        }
        if (!fbHosts.has(resolved.hostname)) {
          return;
        }
        if (anchor.closest("[role='complementary']")) {
          return;
        }
        if (isEmbeddedFacebookContent(anchor, root)) {
          return;
        }
        if (isSuggestedOrUnscoped(anchor, root)) {
          return;
        }
        const match = /^\/reel\/(\d+)\/?$/.exec(resolved.pathname);
        if (match) {
          found.push(`https://www.facebook.com/reel/${match[1]}`);
        }
      });
      return found;
    }

    function isPlausibleProfileName(name) {
      if (!name) {
        return false;
      }
      return name.toLowerCase() !== "facebook";
    }

    // Strips a single trailing " | Facebook" suffix (any surrounding
    // whitespace), case-insensitive. Applied to every scraped source
    // (og:title, h1, document.title) since Facebook appends it inconsistently
    // across surfaces rather than only in the tab title.
    function stripTrailingFacebookSuffix(name) {
      return name.replace(/\s*\|\s*Facebook\s*$/i, "").trim();
    }

    // Facebook appends the active profile tab's name to the page/og title,
    // e.g. og:title "鈴木 Reels" on a reels tab for a profile actually named
    // "鈴木". Strip one trailing whole-word occurrence of a known tab name,
    // case-insensitive, so a name that merely ends in a word containing one
    // of these (e.g. "Prereels") is left untouched, and a profile legitimately
    // named exactly one of these tokens (e.g. "Reels") is not reduced to "".
    // English plus the languages already handled by suggestionWords above
    // (Japanese, Spanish, Portuguese, French, German). Facebook's own
    // multi-locale help articles keep "Reels" as an untranslated loanword in
    // es/pt/fr/de, so no separate token is needed for those; "About" is
    // omitted for every non-English language because Facebook's ja help
    // content resolves it to two different, hard-to-disambiguate strings
    // (概要 vs 基本データ) and the other locales could not be confirmed
    // against the actual og:title/h1 label rather than a help-article title
    // — better to under-strip than guess. "Live" has no verifiable
    // translation for any of these locales, so it is English-only too.
    const facebookTabNameTokens = [
      "reels",
      "リール",
      "videos", "動画", "vídeos", "vidéos",
      "photos", "写真", "fotos",
      "about",
      "friends", "友達", "amigos", "amis", "freunde",
      "posts", "投稿", "publicaciones", "publicações", "publications", "beiträge",
      "live",
    ];

    function stripTrailingTabToken(name) {
      let result = name;
      for (const token of facebookTabNameTokens) {
        const pattern = new RegExp(`(^|\\s)${token}$`, "iu");
        const match = pattern.exec(result);
        if (match && match[1]) {
          result = result.slice(0, match.index).trim();
          break;
        }
      }
      return result;
    }

    // Percent-decoded name segment from a /people/<name>/<digits> URL, or ""
    // for any other URL shape or on malformed percent-encoding. Kept in exact
    // behavioural agreement with the module-level facebookPeopleUrlName.
    function facebookPeopleUrlNameFromLocation() {
      try {
        const url = new URL(window.location.href);
        const parts = url.pathname.split("/").filter(Boolean);
        if (parts.length !== 3 || parts[0].toLowerCase() !== "people") {
          return "";
        }
        const decoded = decodeURIComponent(parts[1]).trim();
        return decoded;
      } catch (_error) {
        return "";
      }
    }

    function facebookProfileName() {
      const urlName = facebookPeopleUrlNameFromLocation();

      function preferUrlNameIfItMatches(scrapedName) {
        if (urlName && scrapedName.toLowerCase().startsWith(urlName.toLowerCase())) {
          return urlName;
        }
        return scrapedName;
      }

      const og = document.querySelector("meta[property='og:title']");
      const ogName = stripTrailingTabToken(
        stripTrailingFacebookSuffix((og?.content || "").replace(/\s+/g, " ").trim())
      );
      if (isPlausibleProfileName(ogName)) {
        return preferUrlNameIfItMatches(ogName);
      }
      const heading = document.querySelector("[role='main'] h1");
      const headingName = stripTrailingTabToken(
        stripTrailingFacebookSuffix((heading?.textContent || "").replace(/\s+/g, " ").trim())
      );
      if (isPlausibleProfileName(headingName)) {
        return preferUrlNameIfItMatches(headingName);
      }
      const title = stripTrailingTabToken(
        stripTrailingFacebookSuffix(
          (document.title || "")
            .replace(/^\(\d+\+?\)\s*/, "")
            .replace(/\s+/g, " ")
            .trim()
        )
      );
      if (isPlausibleProfileName(title)) {
        return preferUrlNameIfItMatches(title);
      }
      return isPlausibleProfileName(urlName) ? urlName : "";
    }

    const fbSleep = (ms) => new Promise((resolve) => window.setTimeout(resolve, ms));

    const fbProgress = Object.assign(
      {
        urls: [],
        passes: 0,
        stablePasses: 0,
        lastCount: 0,
        lastScrollY: -1,
        originalScrollY: null,
        profileName: "",
      },
      options.progress || {}
    );

    if (typeof fbProgress.originalScrollY !== "number") {
      fbProgress.originalScrollY = window.scrollY;
    }

    const fbLinks = new Map();
    (fbProgress.urls || []).forEach((url) => fbLinks.set(url, url));

    function collectFacebookRound() {
      collectFacebookReels().forEach((url) => fbLinks.set(url, url));
      const name = facebookProfileName();
      if (name && !fbProgress.profileName) {
        fbProgress.profileName = name;
      }
    }

    const fbStartedAt = Date.now();
    const fbMaxPasses = options.maxPasses || 36;
    const fbBudgetMs = options.budgetMs || 4000;
    let fbDone = false;
    let fbCapped = false;

    collectFacebookRound();

    while (true) {
      if (fbProgress.stablePasses >= 4) {
        fbDone = true;
        break;
      }
      if (fbProgress.passes >= fbMaxPasses) {
        // The page was still growing, so this is only part of the profile.
        fbDone = true;
        fbCapped = true;
        break;
      }
      if (Date.now() - fbStartedAt >= fbBudgetMs) {
        break;
      }

      if (!(await drawsWithin(frameWaitMs))) {
        // Scrolling now would pass reels the page never shows.
        fbProgress.undrawn = (fbProgress.undrawn || 0) + 1;
        if (fbProgress.undrawn >= maxUndrawn) {
          fbDone = true;
          fbCapped = true;
          break;
        }
        continue;
      }
      fbProgress.undrawn = 0;

      window.scrollBy(0, Math.max(700, Math.floor(window.innerHeight * 0.86)));
      await fbSleep(900);
      // The tab may have moved on during the wait; another profile's reels
      // must not be collected under this one's name.
      if ((facebookReelsKeyFromLocation() || "").toLowerCase() !== facebookKey.toLowerCase()) {
        return {
          ok: false,
          error: "The page changed during the scan. Open the profile reels page again and rescan.",
        };
      }
      collectFacebookRound();

      fbProgress.passes += 1;
      const didGrow = fbLinks.size > fbProgress.lastCount;
      const didMove = window.scrollY !== fbProgress.lastScrollY;
      fbProgress.stablePasses = didGrow || didMove ? 0 : fbProgress.stablePasses + 1;
      fbProgress.lastCount = fbLinks.size;
      fbProgress.lastScrollY = window.scrollY;
    }

    fbProgress.urls = Array.from(fbLinks.values());

    return {
      ok: true,
      username: facebookKey,
      urls: fbProgress.urls,
      profileName: fbProgress.profileName,
      done: fbDone,
      capped: fbCapped,
      progress: fbProgress,
    };
  }

  const sleep = (ms) => new Promise((resolve) => window.setTimeout(resolve, ms));
  const hosts = new Set(options.hosts || []);
  const reserved = new Set(options.reserved || []);
  const usernamePattern = /^[A-Za-z0-9_]{1,15}$/;
  // A video that is playing or has played is a player with a <video>; one nobody
  // has played yet is only a preview picture with a play button.
  const videoSelector =
    "video,[data-testid='videoPlayer'],[data-testid='videoComponent']," +
    "[data-testid='previewInterstitial'],[data-testid='playButton']";

  // The profile's Posts tab (/<handle>), which the scan reads, or its
  // Videos tab (/<handle>/media), the page a scan is started from.
  function profileUsername(rawUrl) {
    try {
      const url = new URL(rawUrl);
      if (!hosts.has(url.hostname)) {
        return null;
      }

      const parts = url.pathname.split("/").filter(Boolean);
      if (parts.length === 0 || parts.length > 2 || (parts.length === 2 && parts[1].toLowerCase() !== "media")) {
        return null;
      }

      const candidate = parts[0];
      if (!usernamePattern.test(candidate) || reserved.has(candidate.toLowerCase())) {
        return null;
      }

      return candidate;
    } catch (_error) {
      return null;
    }
  }

  const username = profileUsername(window.location.href);
  if (!username) {
    return { ok: false, error: "Open an X/Twitter profile page first." };
  }

  const expectedUsername = options.expectedUsername || "";
  if (expectedUsername && expectedUsername.toLowerCase() !== username.toLowerCase()) {
    return {
      ok: false,
      error: "Open the matching X/Twitter profile media page before starting a profile download.",
    };
  }

  // A profile that no longer exists (deleted, suspended, or renamed away)
  // shows X's empty-state block and no profile header. Both are found by test
  // id, so this works whatever language the page is in.
  const emptyState = document.querySelector("[data-testid='emptyState']");
  if (emptyState && !document.querySelector("[data-testid='UserName']")) {
    // X shows the same block for a profile it keeps from this viewer (an
    // age-restricted one, to an account with no birthdate), and there it sends
    // the viewer to their own settings. That account is not gone.
    if (emptyState.querySelector("a[href*='/settings']")) {
      return {
        ok: false,
        error: `X does not show @${username} to the account signed in here; the profile page says what it asks for.`,
      };
    }
    return { ok: false, gone: true, error: `@${username} does not exist any more, or is suspended.` };
  }

  const progress = Object.assign(
    {
      urls: [],
      passes: 0,
      stablePasses: 0,
      lastCount: 0,
      lastScrollY: -1,
      originalScrollY: null,
    },
    options.progress || {}
  );

  if (typeof progress.originalScrollY !== "number") {
    progress.originalScrollY = window.scrollY;
  }

  const links = new Map();
  (progress.urls || []).forEach((url) => links.set(url, url));

  // True when `node` sits inside a quoted post or an embedded article, i.e. it
  // belongs to a different author than the post `root` represents.
  function isEmbeddedContent(node, root) {
    let element = node.parentElement;
    while (element && element !== root) {
      if (element.tagName === "ARTICLE") {
        return true;
      }
      if (element.tagName === "DIV" && element.getAttribute("role") === "link") {
        return true;
      }
      element = element.parentElement;
    }
    return false;
  }

  function hasOwnVideoElement(root) {
    const nodes = root.querySelectorAll(videoSelector);
    for (const node of nodes) {
      if (!isEmbeddedContent(node, root)) {
        return true;
      }
    }
    return false;
  }

  function statusFromHref(href) {
    try {
      const url = new URL(href, window.location.href);
      if (!hosts.has(url.hostname)) {
        return null;
      }

      const parts = url.pathname.split("/").filter(Boolean);
      const statusIndex = parts.indexOf("status");
      if (statusIndex < 1 || statusIndex + 1 >= parts.length) {
        return null;
      }

      const owner = parts[statusIndex - 1];
      const id = parts[statusIndex + 1];
      if (!usernamePattern.test(owner) || !/^\d+$/.test(id)) {
        return null;
      }

      return {
        owner,
        id,
        url: `https://x.com/${owner}/status/${id}`,
        isVideoPath: (parts[statusIndex + 2] || "").toLowerCase() === "video",
      };
    } catch (_error) {
      return null;
    }
  }

  function ownedByProfile(status) {
    return Boolean(status) && status.owner.toLowerCase() === username.toLowerCase();
  }

  function ownAnchors(root) {
    const anchors = [];
    root.querySelectorAll("a[href*='/status/']").forEach((anchor) => {
      if (isEmbeddedContent(anchor, root)) {
        return;
      }
      const status = statusFromHref(anchor.getAttribute("href") || anchor.href);
      if (ownedByProfile(status)) {
        anchors.push({ anchor, status });
      }
    });
    return anchors;
  }

  // One canonical permalink per post: the timestamp anchor when present,
  // otherwise the first non-embedded status anchor owned by this profile.
  function canonicalPermalink(entries) {
    let fallback = null;
    for (const entry of entries) {
      if (entry.anchor.querySelector("time")) {
        return entry.status;
      }
      if (!fallback) {
        fallback = entry.status;
      }
    }
    return fallback;
  }

  // Where the scan has got to in the timeline, by post id (X ids grow over
  // time). A pinned post or a repost sits out of date order, so it says
  // nothing about where the scan is; both carry a social-context line.
  const stopAtId = /^\d+$/.test(String(options.stopAtId || "")) ? BigInt(options.stopAtId) : null;
  function notePostId(id) {
    if (!/^\d+$/.test(id)) {
      return;
    }
    if (!progress.newestId || BigInt(id) > BigInt(progress.newestId)) {
      progress.newestId = id;
    }
    if (stopAtId !== null && BigInt(id) <= stopAtId) {
      progress.reachedStop = true;
    }
  }

  function notePostPosition(article, id) {
    if (article.querySelector("[data-testid='socialContext']")) {
      return;
    }
    notePostId(id);
  }

  // On the Media tab (/<handle>/media) the grid cells are the timeline; on the
  // Posts tab a status link outside an article (a sidebar suggestion, say) is not.
  function onMediaTab() {
    const parts = window.location.pathname.split("/").filter(Boolean);
    return parts.length === 2 && parts[1].toLowerCase() === "media";
  }

  // Which of the profile's two scanned tabs this page is, read from the page
  // itself so the caller can label a pass with what it really read.
  const pageTab = () => (onMediaTab() ? "media" : "posts");
  const startTab = pageTab();

  // The timeline is X's primary column: a link to some other post in the
  // sidebar column ("who to follow", trends) is not a place in it, even on the
  // Media tab and even though X puts both columns inside `main`. Only a page
  // with no primary column falls back to `main`.
  function inTimeline(node) {
    if (node.closest("[data-testid='sidebarColumn']")) {
      return false;
    }
    const primary = document.querySelector("[data-testid='primaryColumn']");
    if (primary) {
      return primary.contains(node);
    }
    return Boolean(node.closest("main, [role='main']"));
  }

  function collectVisibleLinks() {
    document.querySelectorAll("article").forEach((article) => {
      // Posts the sidebar suggests are not the profile's: not read, not a place.
      if (isEmbeddedContent(article, document.body) || article.closest("[data-testid='sidebarColumn']")) {
        return;
      }

      const entries = ownAnchors(article);
      const permalink = canonicalPermalink(entries);
      if (!permalink) {
        return;
      }
      if (inTimeline(article)) {
        notePostPosition(article, permalink.id);
      }

      const hasVideoAnchor = entries.some(
        (entry) => entry.status.isVideoPath && entry.status.id === permalink.id
      );
      if (!hasVideoAnchor && !hasOwnVideoElement(article)) {
        return;
      }

      links.set(permalink.url, permalink.url);
    });

    // Media-grid cells are plain anchors rather than articles. The grid is in
    // date order and has no pinned posts or reposts, so on the Media tab every
    // cell is a position.
    const mediaTab = onMediaTab();
    document.querySelectorAll("a[href*='/status/']").forEach((anchor) => {
      if (anchor.closest("article") || anchor.closest("[data-testid='sidebarColumn']")) {
        return;
      }

      const status = statusFromHref(anchor.getAttribute("href") || anchor.href);
      if (!ownedByProfile(status)) {
        return;
      }
      if (mediaTab && inTimeline(anchor)) {
        notePostId(status.id);
      }
      if (!status.isVideoPath && !hasOwnVideoElement(anchor)) {
        return;
      }

      links.set(status.url, status.url);
    });
  }

  const startedAt = Date.now();
  const maxPasses = options.maxPasses || 36;
  const budgetMs = options.budgetMs || 4000;
  let done = false;
  let capped = false;

  collectVisibleLinks();

  while (true) {
    if (progress.reachedStop) {
      // Everything from here down was looked at by the previous check.
      done = true;
      break;
    }
    if (progress.stablePasses >= 4) {
      done = true;
      break;
    }
    if (progress.passes >= maxPasses) {
      // The page was still growing, so this is only part of the profile.
      done = true;
      capped = true;
      break;
    }
    if (Date.now() - startedAt >= budgetMs) {
      break;
    }

    if (!(await drawsWithin(frameWaitMs))) {
      // Scrolling now would pass posts the page never shows.
      progress.undrawn = (progress.undrawn || 0) + 1;
      if (progress.undrawn >= maxUndrawn) {
        done = true;
        capped = true;
        break;
      }
      continue;
    }
    progress.undrawn = 0;

    window.scrollBy(0, Math.max(700, Math.floor(window.innerHeight * 0.86)));
    await sleep(900);
    // The tab may have moved on during the wait, to another profile or to the
    // profile's other tab.
    if ((profileUsername(window.location.href) || "").toLowerCase() !== username.toLowerCase() || pageTab() !== startTab) {
      return {
        ok: false,
        error: "The page changed during the scan. Open the profile again and rescan.",
      };
    }
    collectVisibleLinks();

    progress.passes += 1;
    const didGrow = links.size > progress.lastCount;
    const didMove = window.scrollY !== progress.lastScrollY;
    progress.stablePasses = didGrow || didMove ? 0 : progress.stablePasses + 1;
    progress.lastCount = links.size;
    progress.lastScrollY = window.scrollY;
  }

  progress.urls = Array.from(links.values());

  return {
    ok: true,
    username,
    tab: startTab,
    done,
    capped,
    progress,
    urls: progress.urls,
    newestId: progress.newestId || null,
    reachedStop: Boolean(progress.reachedStop),
  };
}
