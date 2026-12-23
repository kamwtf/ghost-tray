import json
import re
import shutil
import subprocess
import threading
import time
import unittest

import requests
from helpers import ROOT, TOKEN, LOG, app, wait_for

SPOTIFY = "https://xpui.app.spotify.com"


class BridgeSecurityTest(unittest.TestCase):
    def setUp(self):
        self.bridge = app.BridgeClient("http://127.0.0.1:9100", LOG, TOKEN)
        self.bridge.port = 0
        self.bridge.start()
        self.addCleanup(self.bridge.close)
        self.base = f"http://127.0.0.1:{self.bridge._server.server_address[1]}"

    def get(self, path, **headers):
        return requests.get(self.base + path, headers={k.replace("_", "-"): v for k, v in headers.items()}, timeout=5)

    def test_spotify_is_let_in(self):
        r = self.get(f"/poll?wait=0&token={TOKEN}", Origin=SPOTIFY)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["Access-Control-Allow-Origin"], SPOTIFY)

    def test_web_pages_are_kept_out(self):
        for path in ("/health", "/show", f"/poll?wait=0&token={TOKEN}"):
            for headers in (
                {"Origin": "https://evil.example"},
                {"Origin": "null"},
                {"Origin": "https://evilspotify.com"},
                {"Sec_Fetch_Site": "cross-site"},
                {"Host": "evil.example"},
            ):
                with self.subTest(path=path, headers=headers):
                    r = self.get(path, **headers)
                    self.assertEqual(r.status_code, 403)
                    self.assertNotIn("Access-Control-Allow-Origin", r.headers)

    def test_poll_and_reply_need_the_token(self):
        self.assertEqual(self.get("/poll?wait=0").status_code, 403)
        r = requests.post(self.base + "/reply?token=wrong", json={"id": 1}, timeout=5)
        self.assertEqual(r.status_code, 403)
        with self.assertRaises(app.BridgeError) as caught:
            self.bridge.CONNECTED_GRACE = 0.1
            self.bridge.state()
        self.assertEqual(caught.exception.kind, "rejected")

    def test_local_tools_still_work(self):
        self.assertTrue(self.get("/health").json()["ok"])

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_real_extension(self):
        """Runs ghost-bridge.js itself against a stand-in Spicetify."""
        source = (ROOT / "linux-mint" / "ghost-bridge.js").read_text(encoding="utf-8")
        source = re.sub(r'const BASE = "[^"]*"', f"const BASE = {json.dumps(self.base)}", source)
        source = re.sub(r'const TOKEN = "[^"]*"', f"const TOKEN = {json.dumps(TOKEN)}", source)
        fake = """
        globalThis.window = { addEventListener() {} };
        const P = { data: { item: { uri: "spotify:track:old", name: "Old" } }, on: true, vol: 0.7,
          isPlaying: () => P.on, getProgress: () => P.pos || 0, getVolume: () => P.vol,
          setVolume: (v) => { P.vol = v; }, seek: (ms) => { P.pos = ms; },
          pause: () => { setTimeout(() => { P.on = false; }, 100); },
          playUri: async (uri) => { setTimeout(() => { P.data = { item: { uri, name: "Nights",
            artists: [{ name: "Frank Ocean" }] } }; P.pos = 0; }, 600); } };
        let ok = true;
        globalThis.Spicetify = { Player: P, GraphQL: { Definitions: {}, Request: async () => {
          if (!ok) return { errors: [{ message: "PersistedQueryNotFound" }], data: null };
          ok = false;
          return { data: { searchV2: { tracksV2: { items: [{ item: { data: { uri: "spotify:track:1",
            name: "Nights", artists: { items: [{ profile: { name: "Frank Ocean" } }] },
            duration: { totalMilliseconds: 300000 } } } }] } } } }; } } };
        """
        node = subprocess.Popen(["node", "-e", fake + source], stdout=subprocess.DEVNULL)
        self.addCleanup(node.wait)
        self.addCleanup(node.kill)
        wait_for(self.bridge.extension_connected)
        self.assertEqual(self.bridge.state()["volume"], 70)
        found = self.bridge.search_track("Nights", "Frank Ocean")
        self.assertEqual(found["uri"], "spotify:track:1")
        self.assertTrue(self.bridge.play(found["uri"], 2000)["loaded"])
        self.assertEqual(self.bridge.state()["progress"], 2000)  # the seek hit the new track
        self.assertTrue(self.bridge.play(found["uri"], 5000)["loaded"])
        time.sleep(0.7)
        self.assertEqual(self.bridge.state()["progress"], 5000)  # also when it restarts
        self.bridge.set_volume(0)
        self.bridge.pause()
        state = self.bridge.state()
        self.assertEqual((state["playing"], state["volume"]), (False, 0))
        with self.assertRaises(app.BridgeError) as caught:
            self.bridge.search_track("x", "y")
        self.assertEqual(caught.exception.kind, "search")


class EditionsTest(unittest.TestCase):
    def test_both_editions_carry_the_same_app(self):
        for path in ("ghost-bridge.js", "ghost-tray.service", "requirements.txt",
                     *(f"ghost_tray/{p.name}" for p in (ROOT / "linux-mint/ghost_tray").glob("*.py"))):
            self.assertEqual(
                (ROOT / "linux-mint" / path).read_bytes(),
                (ROOT / "endeavouros" / path).read_bytes(),
                f"{path} differs; run tools/sync-editions.sh",
            )


if __name__ == "__main__":
    unittest.main()
