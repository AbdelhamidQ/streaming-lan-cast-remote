"""Optional end-to-end render check. Uses synthetic black video on loopback only."""
import functools
import http.server
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


@unittest.skipUnless(os.environ.get("SLC_TEST_FFMPEG") == "1", "requires FFmpeg with libass and libx264")
class SubtitleRender(unittest.TestCase):
    def test_seek_preserves_burned_text(self):
        source = Path(__file__).resolve().parents[1] / "helper/streaming-lan-cast-helper.py"
        spec = importlib.util.spec_from_file_location("helper", source)
        h = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(h)
        with tempfile.TemporaryDirectory(prefix="slc video ") as root:
            h.TOKEN_DIR = root
            h.LAST_CAPTIONS = os.path.join(root, "last-captions.srt")
            h.CAPTIONS = os.path.join(root, "captions.srt")
            ff = h._ffmpeg_bin()
            movie = [ff, "-hide_banner", "-v", "error", "-f", "lavfi", "-i", "color=black:s=320x180:r=10:d=6",
                     "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo:d=6", "-c:v", "libx264", "-g", "10", "-c:a", "aac"]
            subprocess.run(movie + ["-f", "hls", "-hls_time", "1", "-hls_list_size", "0", "movie.m3u8"],
                           cwd=root, check=True, timeout=20)
            subprocess.run(movie + ["-f", "dash", "-seg_duration", "1", "movie.mpd"],
                           cwd=root, check=True, timeout=20)
            handler = functools.partial(QuietHandler, directory=root)
            with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
                threading.Thread(target=server.serve_forever, daemon=True).start()
                try:
                    catalog = h._subtitle_catalog({"mode":"burn", "size":"large", "selected":0,
                                                   "tracks":[{"cues":[[3000,4000,"Testing subtitles"]]}]})
                    base = f"http://127.0.0.1:{server.server_port}/movie."
                    data = h._subtitle_output(catalog, "dlna", base + "m3u8", "hls", True)
                    h._stage_subtitles([], catalog, data)
                    for enc in dict.fromkeys(["libx264", h._dash_encoder(ff)]):
                        for dash in (False, True):
                            for seek in (0, 2):
                                with self.subTest(encoder=enc, dash=dash, seek=seek):
                                    cmd = h._ffmpeg_hls_cmd(ff, base + ("mpd" if dash else "m3u8"),
                                                            start_at=seek, burn="large", encoder=enc,
                                                            dash=dash, tracks=(0, 0, False, False))
                                    ts = subprocess.run(cmd, stdout=subprocess.PIPE, timeout=20, check=True)
                                    decoded = subprocess.run([ff, "-v", "error", "-i", "pipe:0", "-an",
                                                              "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"],
                                                             input=ts.stdout, stdout=subprocess.PIPE, timeout=20, check=True)
                                    # At 10 fps only the 10 frames from 3.0 to 3.9 s contain white text.
                                    buf, frame = decoded.stdout, 320 * 180
                                    visible = [i for i in range(len(buf)//frame) if max(buf[i*frame:(i+1)*frame]) > 140]
                                    self.assertTrue(visible)
                                    self.assertAlmostEqual(visible[0], (3-seek)*10, delta=2)
                                    self.assertAlmostEqual(visible[-1], (4-seek)*10-1, delta=2)
                finally:
                    server.shutdown()
