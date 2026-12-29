// ghost-bridge.js — local control door between Spicetify and the ghost-tray app.
// Install: cp to ~/.config/spicetify/Extensions/, then
//   spicetify config extensions ghost-bridge.js
//   spicetify apply
// Restart Spotify.
//
// Spotify's renderer has no Node.js `require`, so this extension cannot open a
// listening socket itself. Instead it polls the ghost-tray app's local HTTP
// server on 127.0.0.1:9100 and executes playback commands through
// Spicetify.Player / Spicetify.GraphQL. Works on FREE Spotify accounts: no
// Spotify Web API playback calls are made from the tray app.
//
// Search uses Spotify's own internal "searchTracks" persisted GraphQL query,
// the same one the desktop client uses, so it does not hit the Web API rate
// limit. The hash below is replaced with the current one by setup.sh; if
// Spotify updates and search stops matching, rerun setup.sh or reinstall.

(async function () {
  // setup.sh fills these two in from ~/.config/ghost-tray/config.json.
  const BASE = "http://127.0.0.1:9100";
  const TOKEN = "";
  // /poll is a long-poll: ghost-tray holds it open until it has a command, so
  // the extension is idle between commands. RETRY_MS is only the back-off
  // after an error, or after a quick empty answer from an older ghost-tray.
  const POLL_WAIT_S = 20;
  const RETRY_MS = 1000;
  const MIN_GAP_MS = 200;
  const MAX_RESULTS = 8; // default; ghost-tray asks for more when it wants them
  const MAX_LIMIT = 30;

  // Current Spotify 1.2.63 (xpui-routes-search.js). setup.sh refreshes this.
  const DEFAULT_SEARCH_TRACKS_HASH =
    "bc1ca2fcd0ba1013a0fc88e6cc4f190af501851e3dafd3e1ef85840297694428";

  function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  // Extensions can load before Spicetify has finished initialising; wait for
  // the APIs instead of giving up for the whole Spotify session.
  for (let i = 0; ; i++) {
    if (
      typeof Spicetify !== "undefined" &&
      Spicetify.Player &&
      typeof Spicetify.Player.playUri === "function" &&
      Spicetify.GraphQL &&
      typeof Spicetify.GraphQL.Request === "function"
    ) {
      break;
    }
    if (i === 300) {
      console.warn("ghost-bridge: still waiting for Spicetify.Player / Spicetify.GraphQL");
    }
    await sleep(i < 300 ? 100 : 1000);
  }

  // Album cover closest to 640 px (shown at 352 px).
  function pickImage(sources) {
    let best = null;
    for (const s of sources || []) {
      if (!s || !s.url) continue;
      const w = Number(s.width) || 300;
      if (!best || Math.abs(w - 640) < Math.abs(best.w - 640)) best = { url: s.url, w };
    }
    return best ? best.url : "";
  }

  function imageUrl(uri) {
    // "spotify:image:<id>" -> https://i.scdn.co/image/<id>
    if (typeof uri !== "string") return "";
    if (uri.startsWith("https://")) return uri;
    return uri.startsWith("spotify:image:")
      ? "https://i.scdn.co/image/" + uri.slice("spotify:image:".length)
      : "";
  }

  function trackFromSearch(entry) {
    const t = entry && entry.item && entry.item.data;
    if (!t || !t.uri) return null;
    const album = t.albumOfTrack || {};
    return {
      uri: t.uri,
      name: t.name || "",
      artist: ((t.artists && t.artists.items) || [])
        .map((a) => a && a.profile && a.profile.name)
        .filter(Boolean)
        .join(", "),
      duration_ms:
        Number(t.duration && t.duration.totalMilliseconds) || 0,
      image: pickImage(album.coverArt && album.coverArt.sources),
      album: album.name || "",
      playable: !(t.playability && t.playability.playable === false),
    };
  }

  function isPlaying() {
    try {
      return Boolean(Spicetify.Player.isPlaying());
    } catch (err) {
      return false;
    }
  }

  function currentUri() {
    try {
      return ((Spicetify.Player.data || {}).item || {}).uri || "";
    } catch (err) {
      return "";
    }
  }

  // Percent, or null if this Spicetify build can't tell.
  function getVolume() {
    try {
      const v = Spicetify.Player.getVolume();
      return Number.isFinite(v) ? Math.round(v * 100) : null;
    } catch (err) {
      return null;
    }
  }

  async function waitFor(check, ms) {
    const end = Date.now() + ms;
    while (!check()) {
      if (Date.now() >= end) return false;
      await sleep(50);
    }
    return true;
  }

  function getProgress() {
    try {
      return Number(Spicetify.Player.getProgress()) || 0;
    } catch (err) {
      return 0;
    }
  }

  function getState() {
    let d = {};
    try {
      d = Spicetify.Player.data || {};
    } catch (err) {
      d = {};
    }
    const item = d.item || {};
    const dur = item.duration || {};
    return {
      playing: isPlaying(),
      volume: getVolume(),
      uri: item.uri || null,
      name: item.name || null,
      artist: (item.artists || []).map((a) => a.name).filter(Boolean).join(", ") || null,
      progress: getProgress(),
      duration: Number(dur.milliseconds || item.duration_ms || 0),
    };
  }

  function searchTracks(searchTerm, limit) {
    const defs = (Spicetify.GraphQL && Spicetify.GraphQL.Definitions) || {};
    const def = defs.searchTracks || {
      name: "searchTracks",
      operation: "query",
      sha256Hash: DEFAULT_SEARCH_TRACKS_HASH,
      value: null,
    };
    return Spicetify.GraphQL.Request(def, {
      searchTerm,
      offset: 0,
      limit,
      includeAudiobooks: true,
      includePreReleases: true,
    });
  }

  async function handle(cmd) {
    const params = cmd.params || {};

    if (cmd.cmd === "state") {
      return { ok: true, data: getState() };
    }

    if (cmd.cmd === "search") {
      const q = params.q || "";
      if (!q) return { ok: false, error: "missing q" };
      const asked = Number(params.limit);
      const limit = Number.isFinite(asked) && asked > 0
        ? Math.min(MAX_LIMIT, Math.round(asked))
        : MAX_RESULTS;
      const r = await searchTracks(q, limit);
      // A rejected query (e.g. an outdated hash after a Spotify update) must
      // not look like "no such track".
      const errors = (r && r.errors) || [];
      if (!r || !r.data || !r.data.searchV2) {
        const why = errors[0] && errors[0].message;
        return { ok: false, error: "Spotify rejected the search" + (why ? ": " + why : "") };
      }
      const raw =
        (r &&
          r.data &&
          r.data.searchV2 &&
          r.data.searchV2.tracksV2 &&
          r.data.searchV2.tracksV2.items) ||
        [];
      const items = raw
        .slice(0, limit)
        .map(trackFromSearch)
        .filter(Boolean);
      return { ok: true, data: { items } };
    }

    if (cmd.cmd === "play") {
      const uri = params.uri;
      const position = Number(params.position_ms || 0);
      if (!uri) return { ok: false, error: "missing uri" };
      const before = currentUri();
      const progress = getProgress();
      await Promise.resolve(Spicetify.Player.playUri(uri));
      // Seek only once the new track is loaded, or the old one gets the seek.
      // Spotify may load a regional copy under another URI.
      const loaded = await waitFor(() => {
        const now = currentUri();
        return now === uri || (now !== before && now.startsWith("spotify:track:"));
      }, 4000);
      if (before === uri) {
        // The same song again: its URI doesn't change, so wait for it to restart.
        await waitFor(() => getProgress() + 1000 < progress, 1500);
      }
      if (loaded && Number.isFinite(position) && position > 0) {
        await waitFor(isPlaying, 1500);
        try {
          Spicetify.Player.seek(Math.round(position));
        } catch (err) {
          console.error("ghost-bridge: seek failed", err);
        }
      }
      // Fallback cover for the window if search had none.
      let image = "";
      try {
        const item = (Spicetify.Player.data || {}).item || {};
        const meta = item.metadata || {};
        if (item.uri === uri) image = imageUrl(meta.image_large_url || meta.image_url);
      } catch (err) {
        image = "";
      }
      return { ok: true, data: { uri, image, loaded } };
    }

    if (cmd.cmd === "pause") {
      Spicetify.Player.pause();
      if (!(await waitFor(() => !isPlaying(), 1500))) {
        return { ok: false, error: "Spotify kept playing" };
      }
      return { ok: true, data: {} };
    }

    if (cmd.cmd === "volume") {
      const percent = Number(params.percent);
      if (params.percent === undefined || !Number.isFinite(percent)) {
        return { ok: false, error: "missing or invalid percent" };
      }
      const clamped = Math.max(0, Math.min(100, percent));
      Spicetify.Player.setVolume(clamped / 100);
      return { ok: true, data: { percent: clamped } };
    }

    return { ok: false, error: "unknown command: " + String(cmd.cmd) };
  }

  let connected = false;
  let stopped = false;

  async function sendReply(reply) {
    try {
      await fetch(BASE + "/reply?token=" + encodeURIComponent(TOKEN), {
        method: "POST",
        headers: { "Content-Type": "text/plain;charset=UTF-8" },
        body: JSON.stringify(reply),
      });
    } catch (err) {
      console.error("ghost-bridge: reply failed", err);
    }
  }

  async function pollLoop() {
    while (!stopped) {
      const started = Date.now();
      let delay = 0;
      try {
        const res = await fetch(
          BASE + "/poll?wait=" + POLL_WAIT_S + "&token=" + encodeURIComponent(TOKEN),
          { cache: "no-store" }
        );
        if (!res.ok) throw new Error("HTTP " + res.status);
        if (!connected) {
          connected = true;
          console.log("ghost-bridge: connected to ghost-tray on " + BASE);
        }
        const cmd = await res.json();
        if (cmd && cmd.id) {
          let reply;
          try {
            reply = await handle(cmd);
          } catch (err) {
            reply = {
              ok: false,
              error: String(err && err.message ? err.message : err),
            };
          }
          reply.id = cmd.id;
          await sendReply(reply);
        } else if (Date.now() - started < MIN_GAP_MS) {
          delay = MIN_GAP_MS; // server answered at once: don't spin
        }
      } catch (err) {
        if (connected) {
          connected = false;
          console.log("ghost-bridge: lost ghost-tray, retrying");
        }
        delay = RETRY_MS;
      }
      if (delay) await sleep(delay);
    }
  }

  // Clean up if Spotify ever unloads/reloads the extension page.
  window.addEventListener("beforeunload", () => {
    stopped = true;
  });

  pollLoop();
})();
