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
