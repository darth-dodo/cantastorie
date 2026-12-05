// Boot: theme, manifest, store, audio unlock, render loop, and the
// playback loop that lets narration drive the story. The page timer only
// stands in for covers whose stories the pipeline hasn't produced yet.

import { createStore, PAGE_COUNT, CHOICE_PAGE } from "./store.js";
import { load, save } from "./storage.js";
import { createAudioEngine } from "./audio-engine.js";
import { createPlayback } from "./playback.js";
import { createPrefetcher } from "./prefetch.js";
import { createWaker } from "./wake.js";
import { STORY_FETCH_TIMEOUT_MS, loadStory, shelf as fallbackShelf } from "./story.js";
import { VALID_PALETTES, resolveTheme, loadThemeMode } from "./palette-resolve.js";
import {
  buildShelf,
  buildPlayer,
  updatePlayer,
  buildChoiceOverlay,
  buildResumeOverlay,
  buildAudioError,
  buildOffline,
  buildEnd,
  buildSettingsOverlay,
  playerView,
  focusDialog,
  pageAnnouncement,
} from "./screens.js";

const PALETTE_LABELS = {
  warm: "Warm",
  indigo: "Indigo",
  seaglass: "Seaglass",
  plum: "Plum",
};

const PAGE_SECONDS = 3.8;

export const LANGS = [
  { code: "it", label: "Italiano" },
  { code: "es", label: "Español" },
  { code: "en", label: "English" },
  { code: "el", label: "Ελληνικά" },
  { code: "de", label: "Deutsch" },
  { code: "bg", label: "Български" },
  { code: "ru", label: "Русский" },
  { code: "mr", label: "मराठी" },
  { code: "hi", label: "हिन्दी" },
  { code: "ja", label: "日本語" },
];

const GREETINGS = { it: "Ciao!", es: "¡Hola!", en: "Hello!", el: "Γεια σου!", de: "Hallo!", bg: "Здравей!", ru: "Привет!", mr: "नमस्कार!", hi: "नमस्ते!", ja: "こんにちは！" };
const SUBS = { it: "Quale storia oggi?", es: "¿Qué historia hoy?", en: "Which story today?", el: "Ποια ιστορία σήμερα;", de: "Welche Geschichte heute?", bg: "Коя история днес?", ru: "Какую историю сегодня?", mr: "आज कोणती गोष्ट?", hi: "आज कौन-सी कहानी?", ja: "きょうは どの おはなし？" };
const RESUMES = { it: "Continua o ricomincia?", es: "¿Continuar o empezar de nuevo?", en: "Continue or start over?", el: "Συνέχεια ή από αρχή;", de: "Weiter oder von vorne?", bg: "Продължи или започни отначало?", ru: "Продолжить или начать заново?", mr: "पुढे चालू ठेवायचे की पुन्हा सुरू करायचे?", hi: "आगे सुनें या फिर से शुरू करें?", ja: "つづきから？ はじめから？" };
const ENDS = { it: { title: "Fine!", again: "Di nuovo!", prompt: "Un'altra storia?" }, es: { title: "¡Fin!", again: "¡Otra vez!", prompt: "¿Otra historia?" }, en: { title: "The End!", again: "Again!", prompt: "Another story?" }, el: { title: "Τέλος!", again: "Ξανά!", prompt: "Άλλη ιστορία;" }, de: { title: "Ende!", again: "Nochmal!", prompt: "Eine andere Geschichte?" }, bg: { title: "Край!", again: "Отново!", prompt: "Друга история?" }, ru: { title: "Конец!", again: "Ещё раз!", prompt: "Другая история?" }, mr: { title: "समाप्त!", again: "पुन्हा!", prompt: "आणखी एक गोष्ट?" }, hi: { title: "समाप्त!", again: "फिर से!", prompt: "एक और कहानी?" }, ja: { title: "おしまい！", again: "もういちど！", prompt: "べつの おはなし？" } };

function pickLang(params, saved) {
  const lang = params.get("lang") ?? saved ?? "";
  return /^[a-z]{2}$/.test(lang) ? lang : "en";
}

// A manifest that never answers is treated like one that failed: the clouds
// screen (or, for the family overlay, the shared shelf alone). The signal
// bounds the body read too, not just the headers.
export const MANIFEST_FETCH_TIMEOUT_MS = 8000;

async function fetchManifest(assetBase, fetchFn, lang, timeoutMs) {
  try {
    const res = await fetchFn(`${assetBase}/${lang}/manifest.json`, {
      signal: AbortSignal.timeout(timeoutMs),
    });
    if (!res.ok) throw new Error(`manifest fetch failed (${res.status})`);
    return await res.json();
  } catch (err) {
    // Cold-load failure: the clouds screen (AI-367) holds the boot until
    // a tap retries and the manifest answers.
    console.warn("manifest unavailable", err);
    return null;
  }
}

// Canonical family token: 32 lowercase hex chars (secrets.token_hex(16)),
// mirroring src/api/routes/parent.py. A malformed token must never be built
// into an overlay URL.
const FAMILY_TOKEN_RE = /^[0-9a-f]{32}$/;

// The family's private overlay shelf, additive on top of the shared shelf.
// Anonymous, bucket-direct, no credentials, no auth SDK — the child player
// stays sign-in-free. Any failure (404, network, bad token) resolves to null:
// the shared shelf must still render, never blocking bedtime.
async function fetchOverlayManifest(assetBase, fetchFn, token, lang, timeoutMs) {
  if (!token || !FAMILY_TOKEN_RE.test(token)) return null;
  try {
    const res = await fetchFn(`${assetBase}/families/${token}/${lang}/manifest.json`, {
      signal: AbortSignal.timeout(timeoutMs),
    });
    if (!res.ok) return null;
    return await res.json();
  } catch (err) {
    console.warn("overlay manifest unavailable", err);
    return null;
  }
}

// Merge a family overlay onto the shared shelf. Shared wins on an id collision
// (lanes don't collide by design, but the shared shelf is authoritative), and
// shared prompts win — an overlay only fills a prompt the shared set lacks.
function mergeOverlay(manifest, overlay) {
  if (!manifest || !overlay) return manifest;
  const merged = {
    ...manifest,
    prompts: { ...(overlay.prompts ?? {}), ...(manifest.prompts ?? {}) },
  };
  const seen = new Set((manifest.stories ?? []).map((s) => s.id));
  const extra = (overlay.stories ?? []).filter((s) => !seen.has(s.id)).map((s) => ({ ...s, isFamily: true }));
  merged.stories = [...(manifest.stories ?? []), ...extra];
  return merged;
}

// Default token reader: the child's own IndexedDB (same-origin, no auth SDK,
// no network). Returns null on any absence or error so the shared shelf
// renders regardless.
function readFamilyTokenFromIndexedDB(win = globalThis) {
  const idb = win?.indexedDB;
  if (!idb) return Promise.resolve(null);
  return new Promise((resolve) => {
    let open;
    try {
      open = idb.open("cantastorie", 1);
    } catch {
      resolve(null);
      return;
    }
    open.onupgradeneeded = () => {
      try {
        open.result.createObjectStore("family");
      } catch {
        // store may already exist on a bumped version — ignore
      }
    };
    open.onerror = () => resolve(null);
    open.onsuccess = () => {
      const db = open.result;
      try {
        if (!db.objectStoreNames.contains("family")) {
          db.close();
          resolve(null);
          return;
        }
        const req = db.transaction("family", "readonly").objectStore("family").get("token");
        req.onerror = () => {
          db.close();
          resolve(null);
        };
        req.onsuccess = () => {
          db.close();
          const value = req.result;
          resolve(typeof value === "string" ? value : null);
        };
      } catch {
        try {
          db.close();
        } catch {
          // already closed
        }
        resolve(null);
      }
    };
  });
}

function loadLang(storage = globalThis.localStorage) {
  try {
    return storage?.getItem("cantastorie-lang") ?? null;
  } catch {
    return null;
  }
}

function saveLang(lang, storage = globalThis.localStorage) {
  try {
    storage?.setItem("cantastorie-lang", lang);
  } catch {
  }
}

// Fold recorded branch picks over a freshly loaded story so a resumed path is
// rebuilt exactly as the child left it. For each pick, find the next choice
// page still ahead on the path and append the chosen arm — mirroring
// playback.extendPath's "first choice at or after the arm's start" walk, so a
// story that branches again is followed correctly. Mutating loaded.pages here
// (before it becomes playback's story) is what extendPath does mid-run — safe
// because openCover hands in a per-open copy, never the cached story; the
// unfinished check then sees the full rebuilt length. Returns where the last
// replayed arm starts (0 with no picks): playback looks for the next branch
// from there, as extendPath would have (M28). Returns null, leaving the path
// untouched, when a pick no longer fits the graph (choice page gone, option
// index out of range, or a dangling next_page) so the caller can discard the
// save.
function replayResume(loaded, choices) {
  let pages = loaded.pages;
  let searchFrom = 0;
  for (const optionIndex of choices) {
    const choicePageIndex = pages.findIndex((page, i) => i >= searchFrom && page.choice);
    if (choicePageIndex === -1) return null;
    const option = pages[choicePageIndex].choice.options?.[optionIndex];
    if (!option) return null;
    const arm = loaded.pagesFrom(option.next_page);
    if (arm.length === 0) return null;
    searchFrom = pages.length; // the next branch must be inside the new arm
    pages = [...pages, ...arm];
  }
  loaded.pages = pages;
  return searchFrom;
}

export async function init(
  root = document,
  {
    fetchFn = globalThis.fetch?.bind(globalThis),
    engine = null,
    readFamilyToken = () => readFamilyTokenFromIndexedDB(root.defaultView ?? globalThis),
    manifestTimeoutMs = MANIFEST_FETCH_TIMEOUT_MS,
    storyTimeoutMs = STORY_FETCH_TIMEOUT_MS,
  } = {},
) {
  const app = root.querySelector("#app");
  if (!app) return null;

  const params = new URLSearchParams(root.defaultView?.location.search ?? "");
  root.documentElement.dataset.theme = resolveTheme(params.toString(), undefined, loadThemeMode());

  const assetBase =
    root.querySelector('meta[name="asset-base"]')?.getAttribute("content") ?? "content";
  let lang = pickLang(params, loadLang());
  // Screen readers pick voice and pronunciation from <html lang>.
  root.documentElement.lang = lang;

  const store = createStore(load());
  engine ??= createAudioEngine();

  // Read the family token once. Never throws — a null token means shared-only.
  let familyToken = null;
  try {
    familyToken = fetchFn ? await readFamilyToken() : null;
  } catch (err) {
    console.warn("family token read failed", err);
  }

  async function fetchShelf(targetLang) {
    if (!fetchFn) return null;
    // The overlay is fetched alongside the shared manifest, so a slow
    // overlay never adds its own wait on top of the shared one.
    const overlayPending = familyToken // no token → zero overlay requests
      ? fetchOverlayManifest(assetBase, fetchFn, familyToken, targetLang, manifestTimeoutMs)
      : null;
    const shared = await fetchManifest(assetBase, fetchFn, targetLang, manifestTimeoutMs);
    if (shared === null) return null; // cold-load: let the clouds screen handle it
    if (!overlayPending) return shared;
    return mergeOverlay(shared, await overlayPending);
  }

  let manifest = await fetchShelf(lang);

  // Same-origin on purpose — NOT assetBase. assetBase is the R2 bucket in
  // prod, which is unreachable in the very offline case this screen handles;
  // the offline prompt must come from the origin that served this page.
  // A function, not a constant: the cover-load clouds speak in the current
  // language after a switch.
  const offlinePromptUrl = () => `/static/content/${lang}/prompts/offline.wav`;

  while (fetchFn && manifest === null) {
    await new Promise((resolve) => {
      app.replaceChildren(
        buildOffline(() => {
          // The tap is also the wake gesture: unlock, speak, retry.
          engine
            .unlock()
            .then(() => engine.playPrompt(offlinePromptUrl()))
            .catch((err) => console.warn("offline prompt skipped", err));
          resolve();
        }),
      );
    });
    manifest = await fetchShelf(lang);
  }

  let stories = manifest?.stories ?? fallbackShelf;
  // The spoken prompts stay decoded across story switches; any other
  // story's buffers are dropped when a cover opens (M19).
  const makePrefetcher = () =>
    createPrefetcher({
      engine,
      fetchFn,
      keepAudio: [...Object.values(manifest?.prompts ?? {}), offlinePromptUrl()],
    });
  let prefetcher = makePrefetcher();
  // The idle choice (M31): the cards nudge on screen beside the spoken nudge,
  // and the auto-continue follows the first option exactly as a tap would.
  const makePlayback = () =>
    createPlayback({
      store,
      engine,
      prefetcher,
      prompts: manifest?.prompts ?? {},
      onChoiceNudge: () => app.querySelector(".overlay .options")?.classList.add("nudge"),
      onChoiceActivity: () => app.querySelector(".overlay .options")?.classList.remove("nudge"),
      onAutoChoose: (i) => onChoose(i),
    });
  let playback = makePlayback();

  let activeStory = null;
  let activePristinePages = null; // the open story's original, unextended path
  const storyCache = new Map();

  // Every cover open (and a language switch) bumps the sequence. An open
  // that returns from its load to a stale sequence was superseded (a double
  // tap, a second cover, a new language) and must do nothing.
  let openSeq = 0;

  // A published story that won't load never plays the silent mock: the
  // child stays on the shelf and the clouds speak (the cover tap already
  // woke the sound). Tapping the clouds retries that same story.
  function showStoryOffline(entry) {
    shown = { ...shown, screen: null }; // the next render rebuilds whatever is due
    // The clouds stand in for the cover: openCover shimmers them
    // (.offline.loading) while the retry is pending, so the tap is answered.
    const clouds = buildOffline(() => {
      engine.unlock().catch((err) => console.warn("unlock failed", err));
      openCover(entry, clouds).catch((err) => console.warn("cover retry failed", err));
    });
    app.replaceChildren(clouds);
    if (engine.unlocked) {
      engine
        .playPrompt(offlinePromptUrl())
        .catch((err) => console.warn("offline prompt skipped", err));
    }
  }

  // coverEl is the tapped button: it shimmers (.cover.loading) while the
  // story.json is on its way, so a slow network is never an inert tap.
  async function openCover(entry, coverEl = null) {
    const seq = ++openSeq;
    const superseded = () => seq !== openSeq || store.state.screen !== "shelf";
    if (entry?.story && fetchFn) {
      coverEl?.classList.add("loading");
      let loaded;
      try {
        let pending = storyCache.get(entry.story);
        if (!pending) {
          // A timeout rejects like any failure and the cached promise is
          // evicted, so the next tap fetches afresh.
          pending = loadStory(entry.story, fetchFn, { timeoutMs: storyTimeoutMs });
          storyCache.set(entry.story, pending);
          pending.catch(() => storyCache.delete(entry.story));
        }
        // The cache holds the pristine story; every open plays its own copy.
        // replayResume and playback.extendPath grow `pages` on the played
        // path, and that must never leak into the next open — a child who
        // picked arm a, went home and reopened would otherwise get arm b
        // appended after arm a (AI-482). allPages and pagesFrom are read-only
        // and shared.
        const pristine = await pending;
        loaded = { ...pristine, pages: [...pristine.pages] };
      } catch (err) {
        if (superseded()) return;
        console.warn("story unavailable, showing the clouds", err);
        showStoryOffline(entry);
        return;
      } finally {
        coverEl?.classList.remove("loading");
      }
      if (superseded()) return;
      activeStory = loaded;
      activePristinePages = loaded.pages;
      store.selectStory(entry.story);
      // A save left mid-branch replays here: fold the recorded picks over the
      // loaded story so the arm the child chose is back on the played path
      // BEFORE playback.openStory runs — its unfinished check (page <
      // pageCount) must see the rebuilt path, and the restored page index must
      // point into it. A pick that no longer fits the graph (republished
      // story) discards the save and starts fresh; never a crash.
      const armStart = replayResume(loaded, store.state.choices ?? []);
      await playback.openStory(loaded, { choiceSearchFrom: armStart ?? 0 });
      if (armStart === null) store.resumeRestart();
      return;
    }
    // Only a cover with no story.json at all (the dev/mock shelf) runs on
    // the page timer.
    activeStory = null;
    activePristinePages = null;
    playback.clearStory();
    store.selectStory(entry?.id ?? null);
    store.openStory({ pageCount: PAGE_COUNT, choicePage: CHOICE_PAGE });
  }

  async function switchLanguage(newLang) {
    if (newLang === lang) return;
    lang = newLang;
    saveLang(lang);
    root.documentElement.lang = lang;
    openSeq += 1; // a cover still loading in the old language is dropped
    storyCache.clear();
    activeStory = null;
    activePristinePages = null;
    playback.clearStory();
    manifest = await fetchShelf(lang);
    stories = manifest?.stories ?? fallbackShelf;
    prefetcher = makePrefetcher();
    // Retire the old instance before its replacement subscribes: left
    // subscribed, it would still react to the store and speak the old
    // language's prompts (M23).
    playback.dispose();
    playback = makePlayback();
    store.toShelf();
    shown = { screen: null, choiceOpen: false, resumeOpen: false, audioError: false, settingsOpen };
    render(store.state);
  }

  const doc = root.ownerDocument ?? root;
  const waker = createWaker({
    engine,
    root,
    doc,
    onFirstUnlock: (event) => {
      const url = manifest?.prompts?.greeting;
      if (!url || event.target.closest(".cover") || event.target.closest(".settings-gear")) {
        return;
      }
      // Bank the buffer first and greet only if the child is still on the
      // shelf, like the end prompt. A greeting landing after a cover tap
      // would silence "Si parte!" — a silenced prompt never fires its
      // onEnded, so the story would never be released to start.
      engine
        .load(url)
        .then(() => {
          if (store.state.screen !== "shelf") return undefined;
          return engine.playPrompt(url);
        })
        .catch((err) => console.warn("greeting skipped", err));
    },
  });

  let settingsOpen = false;
  let shown = { screen: null, choiceOpen: false, resumeOpen: false, audioError: false, settingsOpen: false };
  let playerScreen = null;

  // Page turns are announced from a polite live region that sits beside
  // #app, so it outlives the structural renders that rebuild the player.
  let announcer = doc.querySelector(".page-announcer");
  if (!announcer) {
    announcer = doc.createElement("div");
    announcer.className = "page-announcer visually-hidden";
    announcer.setAttribute("aria-live", "polite");
    app.after(announcer);
  }
  let announcedPage = null;

  // A structural render rebuilds the control that opened an overlay, so
  // focus is handed back to its rebuilt twin, found by its stable class.
  const OPENERS = [".settings-gear", ".nav-next", ".nav-prev", ".play-pause", ".exit"];
  let returnFocus = null;
  const openerOf = (node) => OPENERS.find((sel) => node?.matches?.(sel)) ?? null;

  function openSettings() {
    settingsOpen = true;
    render(store.state);
  }

  function closeSettings() {
    settingsOpen = false;
    render(store.state);
  }

  // The next_page the tapped branch option leads to. The choice sits on the
  // current choicePage of the (possibly already-extended) played path.
  function optionTarget(i) {
    return activeStory.pages[store.state.choicePage].choice.options[i].next_page;
  }

  // A branch option was tapped: extend the played path with the chosen arm,
  // THEN advance. Order matters — store.choose() moves page to choicePage + 1,
  // which must already be the arm's first page. A story-less cover (the page
  // timer's mock choice) just records the pick.
  function onChoose(i) {
    if (activeStory) playback.extendPath(activeStory.pagesFrom(optionTarget(i)));
    store.choose(i);
  }

  // "Start over" on the resume offer: the rebuilt branching path is dropped
  // for the story's original pages BEFORE the store restarts, so page 0 opens
  // on the unextended path and its first choice comes round again (#189).
  function resetToPristinePath() {
    if (activeStory && activePristinePages) playback.resetPath([...activePristinePages]);
  }

  function onRestart() {
    resetToPristinePath();
    store.resumeRestart();
  }

  // "Again" on the end screen starts over the same way: the choice comes
  // round again instead of the old arm playing straight on (#208).
  function onAgain() {
    resetToPristinePath();
    store.replay();
  }

  function render(state) {
    save(state);

    const structural =
      state.screen !== shown.screen ||
      state.choiceOpen !== shown.choiceOpen ||
      state.resumeOpen !== shown.resumeOpen ||
      state.audioError !== shown.audioError ||
      settingsOpen !== shown.settingsOpen;

    const view = activeStory ? playerView(activeStory) : undefined;

    const overlayWas = shown.settingsOpen || shown.choiceOpen || shown.resumeOpen || shown.audioError;
    const overlayNow = settingsOpen || state.choiceOpen || state.resumeOpen || state.audioError;

    if (structural) {
      if (overlayNow && !overlayWas) returnFocus = openerOf(doc.activeElement);
      app.replaceChildren();
      if (state.screen === "shelf") {
        playerScreen = null;
        app.appendChild(
          buildShelf(
            store,
            GREETINGS[lang] ?? "Hello!",
            SUBS[lang] ?? "Which story today?",
            stories,
            () => openSettings(),
            (entry, coverEl) => {
              openCover(entry, coverEl).catch((err) => console.warn("cover tap failed", err));
            },
            lang,
            (newLang) => switchLanguage(newLang),
          ),
        );
        if (settingsOpen) {
          app.appendChild(
            buildSettingsOverlay({
              currentLang: lang,
              onLangChange: (newLang) => switchLanguage(newLang),
              onPaletteChange: (name) => {
                if (globalThis.cantastoriePalette) globalThis.cantastoriePalette.set(name);
                else root.documentElement.setAttribute("data-palette", name);
              },
              onClose: () => closeSettings(),
              // Past the grown-up gate: the parent area (it handles its own sign-in).
              onWorkshop: () => root.defaultView?.location.assign("/parent"),
              doc: root,
            }),
          );
        }
      } else if (state.screen === "player") {
        playerScreen = buildPlayer(store, view);
        app.appendChild(playerScreen);
        if (state.choiceOpen) {
          // The published choice (resolved card images and labels) sits on the
          // current choicePage of the played path; a story-less cover falls back
          // to the mock choice inside buildChoiceOverlay.
          const choiceView = activeStory
            ? activeStory.pages[store.state.choicePage].choice
            : undefined;
          const choiceOverlay = buildChoiceOverlay(choiceView, store, onChoose);
          // Any touch on the overlay means the child is awake: the idle
          // clock before the nudge starts again.
          choiceOverlay.addEventListener("pointerdown", () => playback.choiceActivity());
          playerScreen.appendChild(choiceOverlay);
        }
        if (state.resumeOpen) playerScreen.appendChild(buildResumeOverlay(store, RESUMES[lang] ?? RESUMES.en, onRestart));
        if (state.audioError) playerScreen.appendChild(buildAudioError(store));
      } else {
        playerScreen = null;
        app.appendChild(buildEnd(store, ENDS[lang] ?? ENDS.en, onAgain));
      }
      shown = { screen: state.screen, choiceOpen: state.choiceOpen, resumeOpen: state.resumeOpen, audioError: state.audioError, settingsOpen };

      // Focus follows the overlay: into it while one is up (the sleeping
      // bird is itself the one control), back to its opener once it closes.
      if (overlayNow) {
        const top = app.querySelector(".audio-error") ?? app.querySelector('[role="dialog"]');
        if (top?.matches(".audio-error")) top.focus();
        else focusDialog(top);
      } else if (overlayWas) {
        const fallback = state.screen === "player" ? ".play-pause" : ".settings-gear";
        app.querySelector(returnFocus ?? fallback)?.focus();
        if (doc.activeElement === doc.body) app.querySelector(fallback)?.focus();
        returnFocus = null;
      }
    }

    if (state.screen === "player" && playerScreen) {
      updatePlayer(playerScreen, state, view);
      if (state.page !== announcedPage) {
        announcedPage = state.page;
        announcer.textContent = pageAnnouncement(lang, state.page, state.pageCount);
      }
    } else if (announcedPage !== null) {
      announcedPage = null;
      announcer.textContent = "";
    }
  }

  store.subscribe(render);
  render(store.state);

  const seconds = Number(params.get("speed")) || PAGE_SECONDS;
  const timer = setInterval(() => {
    if (!playback.hasStory()) store.advance();
  }, seconds * 1000);

  const shell = {
    store,
    engine,
    playback,
    prefetcher,
    manifestLoaded: manifest !== null,
    lang,
    switchLanguage,
    stop: () => {
      clearInterval(timer);
      waker.dispose();
    },
  };
  if (root.defaultView) root.defaultView.__shell = shell;
  return shell;
}

if (typeof document !== "undefined" && document.querySelector("#app")) {
  init();
}
