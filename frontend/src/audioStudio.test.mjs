import assert from "node:assert/strict";
import test from "node:test";
import {
  alignTrack,
  applyTrackMix,
  discoverStudioTracks,
  formatDisbandRejection,
  pauseTogether,
  playTogether,
  resetAtLoopEnd,
  seekTogether,
  setRateTogether,
  unloadTogether,
} from "./audioStudio.ts";

function fakeAudio({ currentTime = 0, readyState = 1, rejected = false } = {}) {
  return {
    currentTime,
    readyState,
    playbackRate: 1,
    preservesPitch: false,
    muted: false,
    volume: 1,
    paused: true,
    plays: 0,
    pauses: 0,
    removed: false,
    loads: 0,
    async play() {
      this.plays += 1;
      if (rejected) throw new Error("blocked");
      this.paused = false;
    },
    pause() { this.pauses += 1; this.paused = true; },
    removeAttribute(name) { if (name === "src") this.removed = true; },
    load() { this.loads += 1; },
  };
}

test("discovers supported stems while retaining silent stems and skipping missing/unknown parts", () => {
  const tracks = discoverStudioTracks([
    { name: "vocals", silent: false, bytes: 100 },
    { name: "instrumental.drums", silent: true, bytes: null },
    { name: "instrumental.violin", silent: false, bytes: 20 },
  ], "http://api", "song id", "remote/id");
  assert.equal(tracks.length, 2);
  assert.equal(tracks[1].loadState, "ready");
  assert.match(tracks[0].audioUrl, /song%20id\/separations\/remote%2Fid/);
});

test("mix state preserves independent mute and volume while solo silences other tracks", () => {
  const guitar = fakeAudio();
  const bass = fakeAudio();
  applyTrackMix(guitar, { muted: false, volume: 0.35 }, true);
  applyTrackMix(bass, { muted: true, volume: 0.8 }, false);
  assert.equal(guitar.muted, false);
  assert.equal(guitar.volume, 0.35);
  assert.equal(bass.muted, true);
  assert.equal(bass.volume, 0.8);
  applyTrackMix(bass, { muted: false, volume: 0.8 }, true);
  assert.equal(bass.muted, false);
});

test("shared play, pause, seek, playback rate, and pitch preservation stay aligned", async () => {
  const master = fakeAudio();
  const guitar = fakeAudio();
  const bass = fakeAudio();
  await playTogether([
    { audio: guitar, position: 12, rate: 0.75 },
    { audio: bass, position: 12, rate: 0.75 },
  ], () => assert.fail("unexpected playback failure"));
  assert.equal(guitar.currentTime, 12);
  assert.equal(bass.currentTime, 12);
  assert.equal(guitar.paused, false);
  seekTogether(master, [guitar, bass], 18.5);
  assert.equal(master.currentTime, 18.5);
  assert.equal(guitar.currentTime, 18.5);
  setRateTogether(master, [guitar, bass], 0.5);
  assert.deepEqual([master.playbackRate, guitar.playbackRate, bass.playbackRate], [0.5, 0.5, 0.5]);
  assert.equal(bass.preservesPitch, true);
  pauseTogether([guitar, bass]);
  assert.equal(guitar.paused, true);
  assert.equal(bass.paused, true);
});

test("drift correction only seeks when outside the sync threshold", () => {
  const audio = fakeAudio({ currentTime: 10.1 });
  alignTrack(audio, 10, 1);
  assert.equal(audio.currentTime, 10.1);
  alignTrack(audio, 11, 1);
  assert.equal(audio.currentTime, 11);
});

test("A–B loop returns to A after B and otherwise leaves playback untouched", () => {
  assert.equal(resetAtLoopEnd(9.9, 5, 10), null);
  assert.equal(resetAtLoopEnd(10, 5, 10), 5);
  assert.equal(resetAtLoopEnd(12, null, 10), null);
});

test("a rejected track is reported without stopping other tracks", async () => {
  const failed = fakeAudio({ rejected: true });
  const working = fakeAudio();
  const failures = [];
  await playTogether([
    { audio: failed, position: 0, rate: 1 },
    { audio: working, position: 0, rate: 1 },
  ], (audio) => failures.push(audio));
  assert.deepEqual(failures, [failed]);
  assert.equal(working.paused, false);
});

test("song switching unloads the previous stem sources", () => {
  const oldStem = fakeAudio();
  unloadTogether([oldStem]);
  assert.equal(oldStem.paused, true);
  assert.equal(oldStem.removed, true);
  assert.equal(oldStem.loads, 1);
});

test("rejection messages show safe Disband diagnostics with actionable guidance", () => {
  assert.equal(
    formatDisbandRejection({ status_code: 422, problem_type: "unsupported-audio" }),
    "Disband rejected this separation (HTTP 422, unsupported-audio). Check the audio file and try again.",
  );
  assert.equal(
    formatDisbandRejection({ status_code: 415, problem_type: "unsupported-audio", request_id: "8a1f2c3d4e5f6a7b" }),
    "Disband rejected this separation (HTTP 415, unsupported-audio). Check the audio file and try again. Request ID: 8a1f2c3d4e5f6a7b.",
  );
  assert.equal(
    formatDisbandRejection({ status_code: 422, problem_type: "Bearer secret", request_id: "Bearer secret" }),
    "Disband rejected this separation (HTTP 422). Check the audio file and try again.",
  );
  assert.equal(
    formatDisbandRejection(null),
    "Disband rejected this separation. Check the audio file and try again.",
  );
});
