// The GAHKFlix player's subtitles in picture-in-picture (NET-118). Run with `npm test` (Node's own
// test runner; Node strips the types).
import assert from "node:assert/strict";
import { test } from "node:test";
import { browserDrawsCaptions, trackMode } from "../src/gahkflix-captions.ts";

test("the player draws the subtitles while the film plays in the page", () => {
  const video = {};
  assert.equal(browserDrawsCaptions(video, null), false);
  assert.equal(trackMode(true, browserDrawsCaptions(video, null)), "hidden");
});

test("the browser draws them in picture-in-picture, where the page's own are not seen", () => {
  const video = {};
  assert.equal(browserDrawsCaptions(video, video), true);
  assert.equal(trackMode(true, browserDrawsCaptions(video, video)), "showing");
});

test("Safari's picture-in-picture, also after its own fullscreen player went there", () => {
  const video = { webkitDisplayingFullscreen: false, webkitPresentationMode: "picture-in-picture" };
  assert.equal(browserDrawsCaptions(video, null), true);
});

test("iOS's own fullscreen player", () => {
  assert.equal(browserDrawsCaptions({ webkitDisplayingFullscreen: true, webkitPresentationMode: "fullscreen" }, null), true);
  assert.equal(browserDrawsCaptions({ webkitDisplayingFullscreen: false, webkitPresentationMode: "inline" }, null), false);
});

test("another video in picture-in-picture is not this one", () => {
  assert.equal(browserDrawsCaptions({}, {}), false);
});

test("a track not shown is off", () => {
  assert.equal(trackMode(false, true), "disabled");
  assert.equal(trackMode(false, false), "disabled");
});
