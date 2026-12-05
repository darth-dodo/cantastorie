import { describe, expect, it } from "vitest";
import { createStore, CHOICE_PAGE, PAGE_COUNT } from "../../src/static/js/store.js";

function playThrough(store, pages) {
  for (let i = 0; i < pages; i++) store.advance();
}

describe("story state machine", () => {
  it("a fresh story plays from page 0", () => {
    const store = createStore();
    store.openStory();
    expect(store.state).toMatchObject({ screen: "player", page: 0, playing: true });
  });

  it("advance turns pages until the choice page, then opens the choice", () => {
    const store = createStore();
    store.openStory();
    playThrough(store, CHOICE_PAGE);
    expect(store.state.page).toBe(CHOICE_PAGE);
    expect(store.state.choiceOpen).toBe(false);
    store.advance();
    expect(store.state.choiceOpen).toBe(true);
    expect(store.state.page).toBe(CHOICE_PAGE); // the page did NOT turn
  });

  it("choosing closes the overlay and lands on the next page", () => {
    const store = createStore({ screen: "player", page: CHOICE_PAGE, choiceOpen: true });
    store.choose();
    expect(store.state).toMatchObject({ choiceOpen: false, page: CHOICE_PAGE + 1 });
  });

  it("choose records the option index (default 0) for the chosen branch", () => {
    const store = createStore({ screen: "player", choiceOpen: true, choicePage: 3, page: 3 });
    store.choose(1);
    expect(store.state.choices).toEqual([1]);
    expect(store.state.page).toBe(4);
    expect(store.state.choiceOpen).toBe(false);

    const zero = createStore({ screen: "player", choiceOpen: true, choicePage: 2, page: 2 });
    zero.choose();
    expect(zero.state.choices).toEqual([0]);
  });

  it("leaving a story keeps its page and picks for the resume offer", () => {
    const exiting = createStore({ screen: "player", page: 7, choices: [1] });
    exiting.exitStory();
    expect(exiting.state.page).toBe(7);
    expect(exiting.state.choices).toEqual([1]);
  });

  it("opening a different story drops the other story's progress", () => {
    const store = createStore({ storyId: "a/story.json", page: 4, choices: [1] });
    store.selectStory("a/story.json");
    expect(store.state.page).toBe(4);
    store.selectStory("b/story.json");
    expect(store.state).toMatchObject({ storyId: "b/story.json", page: 0, choices: [] });
    store.openStory({ pageCount: 8, choicePage: null });
    expect(store.state.resumeOpen).toBe(false);
  });

  it("replaying or restarting a story clears recorded choices", () => {
    const replaying = createStore({ screen: "end", page: PAGE_COUNT - 1, choices: [0, 1] });
    replaying.replay();
    expect(replaying.state.choices).toEqual([]);

    const restarting = createStore({ screen: "player", page: 4, resumeOpen: true, choices: [1] });
    restarting.resumeRestart();
    expect(restarting.state.choices).toEqual([]);
  });

  it("the final page ends the story", () => {
    const store = createStore({ screen: "player", page: PAGE_COUNT - 1, playing: true });
    store.advance();
    expect(store.state.screen).toBe("end");
  });

  it("advance is inert while paused or while an overlay is open", () => {
    const paused = createStore({ screen: "player", page: 4, playing: false });
    paused.advance();
    expect(paused.state.page).toBe(4);

    const choosing = createStore({ screen: "player", page: CHOICE_PAGE, choiceOpen: true });
    choosing.advance();
    expect(choosing.state.page).toBe(CHOICE_PAGE);
  });

  it("reopening an unfinished story offers resume instead of restarting", () => {
    const store = createStore({ screen: "player", page: 4, playing: true });
    store.exitStory();
    expect(store.state.screen).toBe("shelf");
    store.openStory();
    expect(store.state).toMatchObject({ resumeOpen: true, playing: false, page: 4 });
  });

  it("resume continues from the exact page; restart begins again", () => {
    const store = createStore({ screen: "player", page: 4, resumeOpen: true, playing: false });
    store.resumeContinue();
    expect(store.state).toMatchObject({ resumeOpen: false, playing: true, page: 4 });

    const other = createStore({ screen: "player", page: 4, resumeOpen: true, playing: false });
    other.resumeRestart();
    expect(other.state).toMatchObject({ resumeOpen: false, playing: true, page: 0 });
  });

  it("a finished story reopens from the start, not the resume offer", () => {
    const store = createStore({ screen: "end", page: 0 });
    store.toShelf();
    store.openStory();
    expect(store.state).toMatchObject({ screen: "player", page: 0, resumeOpen: false });
  });

  it("replay from the end screen starts the story over", () => {
    const store = createStore({ screen: "end", page: PAGE_COUNT - 1 });
    store.replay();
    expect(store.state).toMatchObject({ screen: "player", page: 0, playing: true });
  });
});

describe("story-configured playback (a loaded story.json sets the shape)", () => {
  it("a linear story never opens the choice overlay: pages turn straight to the end", () => {
    // Given a loaded linear story (every page's choice is null)...
    const store = createStore();
    store.openStory({ pageCount: 8, choicePage: null });
    // ...when narration ends on every page in turn...
    playThrough(store, PAGE_COUNT - 1);
    // ...then no choice ever opened and the last turn reaches the end screen.
    expect(store.state.choiceOpen).toBe(false);
    expect(store.state.page).toBe(PAGE_COUNT - 1);
    store.advance();
    expect(store.state.screen).toBe("end");
  });

  it("a story with a choice page still opens the choice there (AI-370 stays possible)", () => {
    const store = createStore();
    store.openStory({ pageCount: 8, choicePage: 4 });
    playThrough(store, 5);
    expect(store.state).toMatchObject({ page: 4, choiceOpen: true });
    store.choose();
    expect(store.state).toMatchObject({ page: 5, choiceOpen: false });
  });

  it("a shorter story ends after its own page count, not the mock's", () => {
    const store = createStore();
    store.openStory({ pageCount: 3, choicePage: null });
    playThrough(store, 3);
    expect(store.state.screen).toBe("end");
  });

  it("opening without a config keeps the design-shell mock shape", () => {
    const store = createStore();
    store.openStory();
    playThrough(store, CHOICE_PAGE + 1);
    expect(store.state.choiceOpen).toBe(true);
  });
});

describe("manual page navigation (next/prev)", () => {
  it("next turns the page and keeps playing", () => {
    const store = createStore({ screen: "player", page: 3, playing: true });
    store.nextPage();
    expect(store.state).toMatchObject({ page: 4, playing: true });
  });

  it("next works while paused, staying paused", () => {
    const store = createStore({ screen: "player", page: 3, playing: false });
    store.nextPage();
    expect(store.state).toMatchObject({ page: 4, playing: false });
  });

  it("next on the choice page opens the choice instead of passing it", () => {
    const store = createStore({ screen: "player", page: CHOICE_PAGE, choiceOpen: false });
    store.nextPage();
    expect(store.state).toMatchObject({ page: CHOICE_PAGE, choiceOpen: true });
  });

  it("next on the last page ends the story", () => {
    const store = createStore({ screen: "player", page: PAGE_COUNT - 1 });
    store.nextPage();
    expect(store.state.screen).toBe("end");
  });

  it("prev turns back, and page 0 is its floor", () => {
    const store = createStore({ screen: "player", page: 5 });
    store.prevPage();
    expect(store.state.page).toBe(4);
    store.prevPage();
    store.prevPage();
    store.prevPage();
    store.prevPage();
    expect(store.state.page).toBe(0);
    store.prevPage();
    expect(store.state.page).toBe(0); // the no-op: nothing to go back to
  });

  it("navigation is inert off the player and under overlays or an audio error", () => {
    const onShelf = createStore({ screen: "shelf", page: 4 });
    onShelf.nextPage();
    expect(onShelf.state.page).toBe(4);

    const choosing = createStore({ screen: "player", page: CHOICE_PAGE, choiceOpen: true });
    choosing.prevPage();
    expect(choosing.state.page).toBe(CHOICE_PAGE);
    choosing.nextPage();
    expect(choosing.state.choiceOpen).toBe(true);

    const resuming = createStore({ screen: "player", page: 4, resumeOpen: true });
    resuming.nextPage();
    expect(resuming.state.page).toBe(4);

    const errored = createStore({ screen: "player", page: 4, audioError: true });
    errored.nextPage();
    expect(errored.state.page).toBe(4);
  });
});

describe("audio-error state (AI-367)", () => {
  it("audioError() marks the player errored; it is a no-op off the player", () => {
    const store = createStore();
    store.audioError(); // still on the shelf
    expect(store.state.audioError).toBe(false);
    store.openStory();
    store.audioError();
    expect(store.state.audioError).toBe(true);
  });

  it("retryAudio() clears the error and plays", () => {
    const store = createStore();
    store.openStory();
    store.togglePlay(); // paused when the failure hit
    store.audioError();
    store.retryAudio();
    expect(store.state.audioError).toBe(false);
    expect(store.state.playing).toBe(true);
  });

  it("leaving or restarting the story clears the error", () => {
    const store = createStore();
    store.openStory();
    store.audioError();
    store.exitStory();
    expect(store.state.audioError).toBe(false);

    store.openStory();
    store.audioError();
    store.replay();
    expect(store.state.audioError).toBe(false);

    store.audioError();
    store.toShelf();
    expect(store.state.audioError).toBe(false);
  });

  it("a fresh openStory() never starts errored", () => {
    const store = createStore();
    store.openStory();
    store.audioError();
    store.exitStory();
    store.openStory();
    expect(store.state.audioError).toBe(false);
  });
});
