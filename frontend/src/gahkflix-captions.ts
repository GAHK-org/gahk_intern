/**
 * Who draws the GAHKFlix player's subtitles: the player, or the browser.
 *
 * The player draws them itself (gahkflix.ts, .flix-captions) with the track "hidden", so they can
 * move up out of the way of its controls. That only works where the page can be seen. Where the
 * film plays somewhere the page is not — iOS's own fullscreen player, a picture-in-picture window —
 * the track must be "showing" for the browser to draw it there, or there are no subtitles at all.
 * Safari and Firefox draw a showing track in the picture-in-picture window; Chrome draws none there.
 *
 * Kept apart from gahkflix.ts, with no imports, so `npm test` can run it on its own in Node.
 */

/** The parts of a <video> this needs; Safari's own fields are missing in other browsers. */
export type CaptionVideo = {
  webkitDisplayingFullscreen?: boolean;
  webkitPresentationMode?: string;
};

/** Whether the browser must draw `video`'s subtitles: true while it plays where the page is not seen. */
export function browserDrawsCaptions(video: CaptionVideo, pictureInPictureElement: unknown): boolean {
  return (
    Boolean(video.webkitDisplayingFullscreen) ||
    video.webkitPresentationMode === "picture-in-picture" ||
    (pictureInPictureElement != null && pictureInPictureElement === video)
  );
}

/** The mode for one subtitle track: the one shown is "showing" when the browser draws it, else "hidden". */
export function trackMode(shown: boolean, byBrowser: boolean): TextTrackMode {
  if (!shown) return "disabled";
  return byBrowser ? "showing" : "hidden";
}
