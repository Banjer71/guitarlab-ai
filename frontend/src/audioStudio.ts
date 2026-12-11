export type TrackMix = { muted: boolean; volume: number };

export type DiscoveredStem = { name: string; silent: boolean; bytes: number | null };

export type StudioTrack = DiscoveredStem & {
  audioUrl: string;
  loadState: "loading" | "ready" | "error";
  error: string;
};

export function formatDisbandRejection(error?: {
  status_code?: number;
  problem_type?: string;
  request_id?: string;
} | null): string {
  const statusCode = error?.status_code;
  if (typeof statusCode !== "number" || !Number.isInteger(statusCode) || statusCode < 400 || statusCode >= 500) {
    return "Disband rejected this separation. Check the audio file and try again.";
  }
  const problemType = error?.problem_type;
  const safeProblemType = typeof problemType === "string" && /^[a-z0-9-]{1,80}$/.test(problemType)
    ? `, ${problemType}`
    : "";
  const requestId = typeof error?.request_id === "string" && /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/.test(error.request_id)
    ? ` Request ID: ${error.request_id}.`
    : "";
  return `Disband rejected this separation (HTTP ${statusCode}${safeProblemType}). Check the audio file and try again.${requestId}`;
}

export const INSTRUMENT_NAMES: Record<string, string> = {
  vocals: "Vocals",
  "instrumental.drums": "Drums",
  "instrumental.bass": "Bass",
  "instrumental.guitar": "Guitar",
  "instrumental.piano": "Piano",
  "instrumental.other": "Other",
};

const allowedStems = new Set(Object.keys(INSTRUMENT_NAMES));

export function discoverStudioTracks(
  stems: DiscoveredStem[],
  apiBase: string,
  songId: string,
  separationId: string,
): StudioTrack[] {
  if (!Array.isArray(stems)) return [];
  return stems
    .filter((stem) => allowedStems.has(stem.name) && typeof stem.silent === "boolean")
    .map((stem) => ({
      ...stem,
      audioUrl: `${apiBase}/songs/${encodeURIComponent(songId)}/separations/${encodeURIComponent(separationId)}/stems/${encodeURIComponent(stem.name)}/audio`,
      loadState: stem.silent ? "ready" : "loading",
      error: "",
    }));
}

export function applyTrackMix(audio: HTMLAudioElement, mix: TrackMix, solo: boolean): void {
  audio.muted = mix.muted || !solo;
  audio.volume = mix.volume;
}

export function alignTrack(audio: HTMLAudioElement, position: number, playbackRate: number, threshold = 0.14): void {
  audio.playbackRate = playbackRate;
  audio.preservesPitch = true;
  if (audio.readyState >= 1 && Math.abs(audio.currentTime - position) > threshold) {
    try { audio.currentTime = position; } catch { /* Not seekable yet. */ }
  }
}

export function seekTogether(master: HTMLAudioElement, tracks: HTMLAudioElement[], position: number): void {
  master.currentTime = position;
  for (const track of tracks) {
    if (track.readyState >= 1) {
      try { track.currentTime = position; } catch { /* Not seekable yet. */ }
    }
  }
}

export function setRateTogether(master: HTMLAudioElement, tracks: HTMLAudioElement[], rate: number): void {
  for (const audio of [master, ...tracks]) {
    audio.playbackRate = rate;
    audio.preservesPitch = true;
  }
}

export function pauseTogether(tracks: HTMLAudioElement[]): void {
  for (const track of tracks) track.pause();
}

export function unloadTogether(tracks: HTMLAudioElement[]): void {
  for (const track of tracks) {
    track.pause();
    track.removeAttribute("src");
    track.load();
  }
}

export function resetAtLoopEnd(position: number, start: number | null, end: number | null): number | null {
  return start !== null && end !== null && position >= end ? start : null;
}

export async function playTogether(
  tracks: Array<{ audio: HTMLAudioElement; position: number; rate: number }>,
  onFailure: (audio: HTMLAudioElement) => void,
): Promise<void> {
  await Promise.all(tracks.map(async ({ audio, position, rate }) => {
    alignTrack(audio, position, rate);
    try { await audio.play(); } catch { onFailure(audio); }
  }));
}
