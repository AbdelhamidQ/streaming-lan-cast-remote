import importlib.util
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, Mock

SOURCE = Path(__file__).resolve().parents[1] / "helper/streaming-lan-cast-helper.py"


class Recovery(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("helper", SOURCE)
        self.h = h = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(h)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        h.TOKEN_DIR = tmp.name
        for key in ("HISTORY", "EVENTS", "PREFS", "LOGFILE", "PIDFILE", "PROXY_SEEK_FILE",
                    "PROXY_CTL_FILE", "PROXY_ENDED_FILE", "STATEFILE"):
            setattr(h, key, str(Path(tmp.name) / key))
        h.log = Mock()

    def simulate(self, states, positions, fault=False, same=True):
        h = self.h
        h._PUSH.update(failed=fault, last=1, closed=2)
        h._dlna_control_for = lambda *a: "ctrl"
        h._arm_pidfile_cleanup = h.clear_cast_state = lambda: None
        h.lan_ip = lambda tv: "127.0.0.1"
        h._ffmpeg_bin = lambda: "ffmpeg"
        h._hls_duration = lambda *a: 1000
        h.ThreadingHTTPServer = Mock()
        h.transport_state = Mock(side_effect=states)
        h._tv_position_info = Mock(side_effect=[{"pos":p} for p in positions])
        h._same_track = lambda *a: same
        h.set_and_play = Mock()
        h.soap = Mock()
        args = SimpleNamespace(tv="tv",managed=True, captions=False, port=8088, live_edge=1,
            threads=2, ringbuffer="8M", src_kind="hls", src_vod=True, media_url="https://test/movie.m3u8",
            add_header=[], insecure=False, url="https://test/?token=private", quality="best",
            title="title",no_awake=True,start_at=-1)
        with patch.object(h.os, "_exit", side_effect=SystemExit), patch.object(h.time, "sleep"), self.assertRaises(SystemExit):
            h.run_proxy(args)
        return h.set_and_play.call_count

    def test_external_stop_and_backward_seek(self):
        self.assertEqual(self.simulate(["PLAYING"]*2+["STOPPED"]*3,[999,100]),1)
        self.assertFalse(Path(self.h.PROXY_ENDED_FILE).exists())
        self.assertEqual(next(iter(self.h._load(self.h.HISTORY).values()))["pos"],100)
        for file in (self.h.EVENTS, self.h.HISTORY):
            self.assertNotIn("private",Path(file).read_text())

    def test_recover(self):
        states = ["PLAYING"] + ["STOPPED"]*4 + ["PLAYING"] + ["PAUSED_PLAYBACK"] + ["STOPPED"]*3
        self.assertEqual(self.simulate(states,[125,123],True),2)
        self.assertIn("0:02:02",self.h.soap.call_args.args[2])

    def test_other_track(self):
        self.assertEqual(self.simulate(["PLAYING"]+["STOPPED"]*3,[250],True,False),1)

    def test_disabled(self):
        self.h._save(self.h.PREFS,{"auto":False})
        self.assertEqual(self.simulate(["PLAYING"]+["STOPPED"]*3,[250],True),1)

    def test_end(self):
        self.assertEqual(self.simulate(["PLAYING"]+["STOPPED"]*3,[999],True),1)
        self.assertTrue(Path(self.h.PROXY_ENDED_FILE).exists())

    def test_caption(self):
        self.h._caption = b"example"
        self.assertIn("http://tv/captions.srt",self.h.didl("http://tv/live.ts","test",100))

    def test_cached_manifest(self):
        import urllib.request
        import xml.etree.ElementTree as ET
        source = "https://example.test/films/movie.mpd?sig=private"
        for content, expected in (("", "https://example.test/films/"),
                                  ("<BaseURL>/video/</BaseURL>", "https://example.test/video/")):
            server, url = self.h._serve_dash_manifest(
                f'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011">{content}<Period/></MPD>', source)
            try:
                self.assertEqual(server.server_address[0], "127.0.0.1")
                with urllib.request.urlopen(url, timeout=2) as response:
                    data = response.read()
                    self.assertEqual(int(response.headers["Content-Length"]), len(data))
                    self.assertEqual(ET.fromstring(data).find("{*}BaseURL").text, expected)
                with self.assertRaises(urllib.error.HTTPError) as err:
                    urllib.request.urlopen(url + "bad", timeout=2)
                self.assertEqual(err.exception.code, 404)
                err.exception.close()
            finally:
                server.shutdown()
                server.server_close()

    def test_dash(self):
        manifest = """<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT1H39M37.958S">
        <Period><AdaptationSet contentType="video" codecs="vp09.00">
        <Representation height="360"/><Representation height="1080"/>
        </AdaptationSet><AdaptationSet mimeType="audio/webm" codecs="opus">
        <Representation/></AdaptationSet></Period></MPD>"""
        h = self.h
        self.assertAlmostEqual(h._dash_duration(manifest),5977.958)
        self.assertEqual(h._dash_duration(manifest.replace("<Period>",'<Period><ContentProtection/>')),0)
        self.assertEqual(h._dash_duration(manifest.replace("<MPD ", '<MPD type="dynamic" ')),0)
        tracks = h._dash_tracks(manifest,"best")
        self.assertEqual(tracks,(1,0,True,True))
        cmd = h._ffmpeg_hls_cmd("ffmpeg","https://example.test/a.mpd",start_at=45,
                                dash=True,tracks=tracks,encoder="h264_qsv")
        for value in ("h264_qsv","aac","0:v:1","-ss","-output_ts_offset"):
            self.assertIn(value,cmd)
        self.assertNotIn("-seg_max_retry", cmd)

    def test_dash_buffer_replays_initial_packets(self):
        import io
        import sys
        h = self.h
        buf = h._DashBuffer([sys.executable,"-c","import sys;sys.stdout.buffer.write(b'x'*500000)"])
        self.addCleanup(buf.close)
        self.assertTrue(buf.prime())
        for stream in (1,2):
            h._PUSH["stream"] = stream
            output = io.BytesIO()
            buf.send(output,stream)
            self.assertEqual(output.getvalue(),b'x'*500000)

    def test_progress_only_reports_current_proxy(self):
        import os
        h = self.h
        h.event("completed")
        h.event("proxy-start")
        h.event("source-check")
        h.event("stream-open", duration=90, url="private")
        h.event("source-empty")
        trace = h._cast_events(os.getpid())
        self.assertEqual([x["event"] for x in trace],
                         ["proxy-start","source-check","stream-open","source-empty"])
        self.assertNotIn("url",trace[2])
        self.assertEqual(h._cast_events(-1),[])

    def test_pruned_manifest(self):
        import urllib.request
        import xml.etree.ElementTree as ET
        mpd = """<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT10M">
        <Period>
          <AdaptationSet contentType="video" mimeType="video/webm">
            <SegmentTemplate media="$RepresentationID$-$Number$.m4s" initialization="$RepresentationID$-init.m4s"/>
            <Representation id="v360" height="360" bandwidth="500000" codecs="vp09.00"/>
            <Representation id="v1080" height="1080" bandwidth="2500000" codecs="vp09.00"/>
            <Representation id="v720" height="720" bandwidth="1200000" codecs="vp09.00"/>
          </AdaptationSet>
          <AdaptationSet contentType="audio" mimeType="audio/webm" lang="en">
            <SegmentTemplate media="$RepresentationID$-$Number$.m4s"/>
            <Representation id="a1" bandwidth="128000" codecs="opus"/>
            <Representation id="a2" bandwidth="64000" codecs="opus"/>
          </AdaptationSet>
        </Period></MPD>"""
        source = "https://example.test/watch/movie.mpd?sig=abc"
        srv, url = self.h._serve_dash_manifest(mpd, source, track_indices=(1, 0))
        try:
            self.assertTrue(srv.pruned)
            with urllib.request.urlopen(url, timeout=2) as r:
                data = r.read()
            root = ET.fromstring(data)
            self.assertEqual(root.find("{*}BaseURL").text, "https://example.test/watch/")
            reps = [e.get("id") for e in root.findall(".//{*}Representation")]
            self.assertEqual(reps, ["v1080", "a1"])
            # Inherited SegmentTemplate and lang preserved
            self.assertEqual(len(root.findall(".//{*}SegmentTemplate")), 2)
            audio_set = [g for g in root.findall(".//{*}AdaptationSet") if g.get("contentType") == "audio"][0]
            self.assertEqual(audio_set.get("lang"), "en")
        finally:
            srv.shutdown()
            srv.server_close()

        # Multi-period MPD must NOT be pruned
        mpd2 = '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period/><Period/></MPD>'
        srv2, _ = self.h._serve_dash_manifest(mpd2, source, track_indices=(0, 0))
        try:
            self.assertFalse(srv2.pruned)
        finally:
            srv2.shutdown()
            srv2.server_close()

    def test_vaapi_and_wifi_preset_cmd(self):
        h = self.h
        tracks = (0, 0, True, True)
        cmd_1080 = h._ffmpeg_hls_cmd("ffmpeg", "http://127.0.0.1/a.mpd", start_at=30,
                                     dash=True, tracks=tracks, encoder="h264_vaapi",
                                     quality="best", src_height=1080)
        self.assertIn("-vaapi_device", cmd_1080)
        self.assertIn("h264_vaapi", cmd_1080)
        self.assertIn("-probesize", cmd_1080)
        self.assertIn("-output_ts_offset", cmd_1080)
        # Already 1080p -> skip scale_vaapi
        vf_1080 = cmd_1080[cmd_1080.index("-vf") + 1]
        self.assertNotIn("scale_vaapi", vf_1080)

        cmd_wifi = h._ffmpeg_hls_cmd("ffmpeg", "http://127.0.0.1/a.mpd", start_at=30,
                                     dash=True, tracks=tracks, encoder="h264_vaapi",
                                     quality="wifi", src_height=1080)
        vf_wifi = cmd_wifi[cmd_wifi.index("-vf") + 1]
        self.assertIn("scale_vaapi=w=min(1280\\,iw):h=-2", vf_wifi)
        self.assertEqual(cmd_wifi[cmd_wifi.index("-b:v") + 1], "1800k")

    def test_ram_ring_buffer_keyframe_seek(self):
        import io
        import shutil
        import subprocess
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg not installed")
        h = self.h
        cmd = [
            "ffmpeg", "-v", "error", "-nostdin",
            "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=5",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
            "-c:v", "libx264", "-preset", "ultrafast", "-g", "24", "-b:v", "800k",
            "-c:a", "aac", "-ac", "2", "-b:a", "96k",
            "-f", "mpegts", "-mpegts_flags", "+resend_headers",
            "-muxdelay", "0", "-muxpreload", "0", "-flush_packets", "1", "pipe:1"
        ]
        buf = h._DashBuffer(cmd, start_sec=0.0)
        self.addCleanup(buf.close)
        self.assertTrue(buf.prime())
        # Wait briefly for all 5 seconds to buffer into RAM
        with buf.cv:
            buf.cv.wait_for(lambda: buf.finished, timeout=8)
        hit = buf.find_ram_seek(2.5)
        self.assertIsNotNone(hit)
        kf_pts, blk_idx, blk_off, hdrs = hit
        self.assertGreaterEqual(kf_pts, 1.5)
        self.assertLessEqual(kf_pts, 3.5)
        self.assertEqual(len(hdrs), 376)  # PAT (188) + PMT (188)
        h._PUSH["stream"] = 77
        out = io.BytesIO()
        buf.send(out, 77, start_index=blk_idx, start_offset=blk_off, prefix=hdrs, seek_sec=2.5)
        sliced = out.getvalue()
        self.assertGreater(len(sliced), 50000)
        # Verify the RAM-sliced MPEG-TS decodes cleanly with zero FFmpeg errors
        chk = subprocess.run(["ffmpeg", "-v", "error", "-i", "pipe:0", "-f", "null", "-"],
                             input=sliced, capture_output=True, timeout=10)
        self.assertEqual(chk.returncode, 0, chk.stderr.decode("utf-8", "replace"))

    def test_encoder_cache(self):
        import subprocess
        h = self.h
        fake_ff = str(Path(h.TOKEN_DIR) / "fake_ffmpeg")
        Path(fake_ff).write_text("x")
        calls = []
        def fake_run(cmd, **kw):
            calls.append(cmd)
            return SimpleNamespace(returncode=0)
        with patch.object(subprocess, "run", side_effect=fake_run):
            enc1 = h._dash_encoder(fake_ff)
            enc2 = h._dash_encoder(fake_ff)
        self.assertEqual(enc1, enc2)
        self.assertEqual(len(calls), 1)
