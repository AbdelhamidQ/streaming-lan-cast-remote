import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest.mock import Mock, patch

SOURCE = Path(__file__).resolve().parents[1] / "helper/streaming-lan-cast-helper.py"


def _req(url, method="GET", headers=None, body=None):
    data = body.encode("utf-8") if isinstance(body, str) else body
    hdrs = dict(headers or {})
    if data is not None and "Content-Type" not in hdrs:
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        with e:
            return e.code, e.headers, e.read()


class PhoneRemoteTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("helper_remote_test", SOURCE)
        self.h = h = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(h)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        h.TOKEN_DIR = tmp.name
        for key in (
            "TOKEN_FILE", "REMOTE_TOKEN_FILE", "HISTORY", "EVENTS", "PREFS",
            "CAPTIONS", "LAST_CAPTIONS", "LAST_CAST_FILE", "LOGFILE",
            "PIDFILE", "STATEFILE", "PROXY_LOG", "PROXY_ERR_FILE",
            "PROXY_CTL_FILE", "PROXY_NOLIVE_FILE", "PROXY_SEEK_FILE", "PROXY_ENDED_FILE",
            "PROXY_STATE_FILE",
        ):
            setattr(h, key, str(Path(tmp.name) / key.lower()))
        h.log = Mock()
        self.ctrl_httpd, self.remote_httpd, self.ctx = h.create_control_servers(0, remote_port=0, start_bg=False)
        self.ctrl_port = self.ctrl_httpd.server_address[1]
        self.remote_port = self.remote_httpd.server_address[1]
        self.ctrl_base = f"http://127.0.0.1:{self.ctrl_port}"
        self.remote_base = f"http://127.0.0.1:{self.remote_port}"
        self.t1 = threading.Thread(target=self.ctrl_httpd.serve_forever, daemon=True)
        self.t2 = threading.Thread(target=self.remote_httpd.serve_forever, daemon=True)
        self.t1.start()
        self.t2.start()

        def _cleanup():
            self.ctx["awake_guard"].release()
            self.ctrl_httpd.shutdown()
            self.ctrl_httpd.server_close()
            self.remote_httpd.shutdown()
            self.remote_httpd.server_close()

        self.addCleanup(_cleanup)

    def test_private_ip_and_host_gates(self):
        h = self.h
        for ip in ("127.0.0.1", "192.168.1.42", "10.0.0.15", "172.16.4.8", "100.88.12.34", "::1"):
            self.assertTrue(h._is_private_client(ip), ip)
        for ip in ("8.8.8.8", "1.1.1.1", "93.184.216.34", "not-an-ip", ""):
            self.assertFalse(h._is_private_client(ip), ip)

        self.assertTrue(h._remote_host_ok("127.0.0.1:9988", allow_lan=False))
        self.assertFalse(h._remote_host_ok("192.168.1.42:9988", allow_lan=False))
        self.assertTrue(h._remote_host_ok("192.168.1.42:9989", allow_lan=True))
        self.assertTrue(h._remote_host_ok("laptop.local:9989", allow_lan=True))
        self.assertTrue(h._remote_host_ok("box.tail123.ts.net:8445", allow_lan=True))
        self.assertFalse(h._remote_host_ok("evil.example.com:9989", allow_lan=True))

    def test_remote_assets_and_isolation(self):
        # Static phone remote assets work on RemoteHandler
        code, hdrs, body = _req(self.remote_base + "/remote")
        self.assertEqual(code, 200)
        self.assertIn("text/html", hdrs.get("Content-Type", ""))
        self.assertIn(b"LAN Cast Remote", body)

        code, _, body = _req(self.remote_base + "/remote/manifest.webmanifest")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["start_url"], "/remote")

        code, _, body = _req(self.remote_base + "/remote/icon.svg")
        self.assertEqual(code, 200)
        self.assertIn(b"<svg", body)

        # Admin / extension endpoints are NOT exposed on RemoteHandler
        for path in ("/quit", "/cast", "/devices", "/remote/info"):
            code, _, _ = _req(self.remote_base + path, headers={"X-LanCast-Token": self.ctx["token"]})
            self.assertEqual(code, 404, path)

        # Unauthenticated remote state is rejected
        code, _, _ = _req(self.remote_base + "/remote/state")
        self.assertEqual(code, 401)

    def test_pin_pairing_rate_limit_and_reset(self):
        # Extension fetches /remote/info using main token
        code, _, raw = _req(self.ctrl_base + "/remote/info", headers={"X-LanCast-Token": self.ctx["token"]})
        self.assertEqual(code, 200)
        info = json.loads(raw)
        self.assertTrue(info["ok"])
        self.assertEqual(len(info["pin"]), 6)
        self.assertTrue(info["pin"].isdigit())
        old_token = info["token"]

        # Valid PIN exchanges for remote token
        code, _, raw = _req(self.remote_base + "/remote/pair", method="POST", body=f"pin={info['pin']}")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["token"], old_token)

        # Authenticated /remote/state works and never leaks private fields
        code, _, raw = _req(self.remote_base + "/remote/state", headers={"X-LanCast-Remote": old_token})
        self.assertEqual(code, 200)
        st = json.loads(raw)
        self.assertTrue(st["ok"])
        self.assertNotIn("headers", st)
        self.assertNotIn("media", st)

        # Resetting token invalidates old phone token
        code, _, raw = _req(self.ctrl_base + "/remote/reset-token", method="POST",
                            headers={"X-LanCast-Token": self.ctx["token"]}, body="")
        self.assertEqual(code, 200)
        new_token = json.loads(raw)["token"]
        self.assertNotEqual(new_token, old_token)

        code, _, _ = _req(self.remote_base + "/remote/state", headers={"X-LanCast-Remote": old_token})
        self.assertEqual(code, 401)

        code, _, _ = _req(self.remote_base + "/remote/state", headers={"X-LanCast-Remote": new_token})
        self.assertEqual(code, 200)

        # Wrong PINs hit rate limit on 7th attempt
        for _ in range(6):
            code, _, _ = _req(self.remote_base + "/remote/pair", method="POST", body="pin=000000")
            self.assertEqual(code, 401)
        code, _, _ = _req(self.remote_base + "/remote/pair", method="POST", body="pin=000000")
        self.assertEqual(code, 429)

    def test_phone_reconnect_resumes_checkpoint_and_captions(self):
        h = self.h
        rtok = self.ctx["remote_token"]["val"]
        # Seed a recent cast snapshot, saved checkpoint, and saved caption sidecar
        self.ctx["last_cast"].update(
            url="https://example.test/movie/42?secret=1",
            device="192.168.1.50",
            name="Living Room TV",
            title="Rocky III",
            quality="best",
            media="https://cdn.example.test/stream.m3u8?sig=abc",
            headers=["Referer=https://example.test/"],
            kind="dlna",
            cast={"control_url": "http://192.168.1.50:9197/upnp/control/AVTransport1"},
            src_kind="hls",
            src_vod=True,
            src_ll=False,
            fallbacks=["https://cdn.example.test/fallback.m3u8"],
            dvr=[],
            meta=False,
            thumb="",
            others=False,
            awake=False,
            has_captions=True,
            started_at=time.time() - 600,
            ended_at=time.time() - 30,
            end_reason="disconnected",
            pos=400.0,
            dur=5400.0,
        )
        h._checkpoint("https://example.test/movie/42?secret=1", 1250.0, 5400.0, "PLAYING", 0)
        Path(h.LAST_CAPTIONS).write_bytes(b"1\n00:00:01,000 --> 00:00:03,000\nHello\n")

        spawned = []
        fake_proc = Mock(pid=424242)

        def _fake_popen(cmd, **kw):
            spawned.append((cmd, kw))
            return fake_proc

        with patch.object(h, "_dlna_control_for", return_value="http://192.168.1.50:9197/upnp/control/AVTransport1"), \
             patch.object(h, "_probe_media_expired", return_value="ok"), \
             patch.object(h, "proxy_alive", return_value=False), \
             patch.object(h, "kill_previous_proxy"), \
             patch.object(h.subprocess, "Popen", side_effect=_fake_popen), \
             patch.object(self.ctx["awake_guard"], "acquire", return_value="logind+lid"):
            code, _, raw = _req(self.remote_base + "/remote/reconnect", method="POST",
                                headers={"X-LanCast-Remote": rtok}, body="")
        self.assertEqual(code, 200)
        resp = json.loads(raw)
        self.assertTrue(resp["ok"])
        self.assertAlmostEqual(resp["pos"], 1247.0)
        self.assertEqual(len(spawned), 1)
        argv = spawned[0][0]
        self.assertIn("--start-at", argv)
        self.assertIn("1247.0", argv)
        self.assertIn("--captions", argv)
        self.assertTrue(Path(h.CAPTIONS).is_file())
        self.assertEqual(Path(h.CAPTIONS).read_bytes(), b"1\n00:00:01,000 --> 00:00:03,000\nHello\n")

        # Also test from_start=1 starts at 0.0
        spawned.clear()
        with patch.object(h, "_dlna_control_for", return_value="http://192.168.1.50:9197/upnp/control/AVTransport1"), \
             patch.object(h, "_probe_media_expired", return_value="ok"), \
             patch.object(h, "proxy_alive", return_value=False), \
             patch.object(h, "kill_previous_proxy"), \
             patch.object(h.subprocess, "Popen", side_effect=_fake_popen), \
             patch.object(self.ctx["awake_guard"], "acquire", return_value="logind+lid"):
            code, _, raw = _req(self.remote_base + "/remote/reconnect", method="POST",
                                headers={"X-LanCast-Remote": rtok}, body="from_start=1")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["pos"], 0.0)

    def test_phone_reconnect_reports_expired_and_tv_unreachable(self):
        h = self.h
        rtok = self.ctx["remote_token"]["val"]
        self.ctx["last_cast"].update(
            url="https://example.test/movie/99",
            device="192.168.1.50",
            name="Living Room TV",
            title="Expired Movie",
            quality="best",
            media="https://cdn.example.test/expired.m3u8",
            headers=[],
            kind="dlna",
            cast={"control_url": "http://192.168.1.50:9197/upnp/control/AVTransport1"},
            fallbacks=["https://cdn.example.test/fallback.m3u8"],
        )

        # Case 1: TV unreachable -> 503 tv_unreachable
        with patch.object(h, "_dlna_control_for", return_value=""), \
             patch.object(h, "_refresh_devices"), \
             patch.object(h, "peek_device_by_host", return_value=None):
            code, _, raw = _req(self.remote_base + "/remote/reconnect", method="POST",
                                headers={"X-LanCast-Remote": rtok}, body="")
        self.assertEqual(code, 503)
        self.assertEqual(json.loads(raw)["reason"], "tv_unreachable")

        # Case 2: All media URLs expired -> 410 source_expired
        with patch.object(h, "_dlna_control_for", return_value="http://192.168.1.50:9197/upnp/control/AVTransport1"), \
             patch.object(h, "_probe_media_expired", return_value="expired"):
            code, _, raw = _req(self.remote_base + "/remote/reconnect", method="POST",
                                headers={"X-LanCast-Remote": rtok}, body="")
        self.assertEqual(code, 410)
        self.assertEqual(json.loads(raw)["reason"], "source_expired")

    def test_phone_control_buffered_dash_and_episode_relay(self):
        h = self.h
        rtok = self.ctx["remote_token"]["val"]
        self.ctx["state"].update(
            url="https://example.test/ep/1",
            device="192.168.1.50",
            name="Living Room TV",
            title="Show S01E01",
            kind="dlna",
            cast={"control_url": "http://192.168.1.50:9197/upnp/control/AVTransport1"},
        )
        Path(h.PROXY_SEEK_FILE).write_text("dash", encoding="utf-8")

        with patch.object(h, "proxy_alive", return_value=True), \
             patch.object(h, "_tv_position_info", return_value={"pos": 100.0, "dur": 3000.0}):
            code, _, raw = _req(self.remote_base + "/remote/control", method="POST",
                                headers={"X-LanCast-Remote": rtok}, body="action=seek&t=245")
        self.assertEqual(code, 200)
        resp = json.loads(raw)
        self.assertTrue(resp["buffered"])
        ctl = json.loads(Path(h.PROXY_CTL_FILE).read_text(encoding="utf-8"))
        self.assertEqual(ctl, {"go": "seek", "t": 245.0})

        # Episode relay: without extension heartbeat -> 503
        code, _, _ = _req(self.remote_base + "/remote/control", method="POST",
                          headers={"X-LanCast-Remote": rtok}, body="action=episode&delta=1")
        self.assertEqual(code, 503)

        # Extension checks in via /tv/info?ext=1
        with patch.object(h, "proxy_alive", return_value=False):
            code, _, _ = _req(self.ctrl_base + "/tv/info?ext=1", headers={"X-LanCast-Token": self.ctx["token"]})
            self.assertEqual(code, 200)

        # Phone queues next episode -> extension receives remote_cmd once
        code, _, raw = _req(self.remote_base + "/remote/control", method="POST",
                            headers={"X-LanCast-Remote": rtok}, body="action=episode&delta=1")
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw)["queued"])

        with patch.object(h, "proxy_alive", return_value=False):
            code, _, raw = _req(self.ctrl_base + "/tv/info?ext=1", headers={"X-LanCast-Token": self.ctx["token"]})
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(raw)["remote_cmd"]["action"], "next_ep")
            # Second poll does not repeat the command
            code, _, raw2 = _req(self.ctrl_base + "/tv/info?ext=1", headers={"X-LanCast-Token": self.ctx["token"]})
            self.assertNotIn("remote_cmd", json.loads(raw2))

    def test_subtitle_import_and_limits(self):
        h = self.h
        hdr = {"X-LanCast-Remote": self.ctx["remote_token"]["val"], "Content-Type":"application/json"}
        for url in (self.ctrl_base, self.remote_base):
            endpoint = url + "/remote/subtitles"
            self.assertEqual(_req(endpoint)[0], 401)
            self.assertEqual(_req(endpoint, "POST", body="{}")[0], 401)
            self.assertEqual(_req(endpoint, "GET", hdr)[0], 409)
            self.assertEqual(_req(endpoint, "POST", hdr, '{"action":"import","track":{"text":"bad"}}')[0], 400)
            self.assertEqual(_req(endpoint, "POST", {**hdr, "Content-Length":str(h.SUBTITLE_BODY_LIMIT+1)}, b"")[0], 413)
            vtt = "\ufeffWEBVTT\r\n\r\nNOTE skip\r\n\r\nline id\r\n00:01.050 --> 00:02.500 align:start\r\n<b>أهلاً</b>\nWorld &amp; me\n"
            req = {"action":"import", "track":{"label":"Arabic", "text":vtt, "url":"private"}}
            code, _, raw = _req(endpoint, "POST", hdr, json.dumps(req))
            self.assertEqual(code, 200, raw)
            self.assertNotIn(b"private", raw)
            self.assertEqual(json.loads(raw)["track"]["cues"], [[1050,2500,"أهلاً\nWorld & me"]])
        self.assertEqual(_req(self.remote_base+"/remote/control","POST",hdr,"x"*16385)[0], 413)
        self.assertEqual(_req(self.ctrl_base+"/cast","POST",hdr,"{}")[0], 401)

    def test_subtitle_cast_edit_switch_and_disable(self):
        h = self.h
        hdr = {"X-LanCast-Remote": self.ctx["remote_token"]["val"], "Content-Type":"application/json"}
        main = {"X-LanCast-Token": self.ctx["token"], "Content-Type":"application/json"}
        endpoint = self.remote_base + "/remote/subtitles"
        movie = "https://example.test/movie?secret=123"
        form = urllib.parse.urlencode(dict(url=movie, device="192.168.1.50", kind="dlna", awake=0))
        data = {"form":form,"subtitles":{"selected":0,"tracks":[
            {"label":"English","cues":[[i*1000,i*1000+975,"Hello"*25] for i in range(2500)]},
            {"label":"Arabic","text":"1\n00:00:01,000 --> 00:00:03,000\nمرحبا\n"}]}}
        self.assertGreater(len(json.dumps(data)),262144)
        with patch.object(h,"proxy_alive",return_value=False) as alive, \
             patch.object(h,"peek_device_by_host",return_value=None), \
             patch.object(h,"_dlna_control_for",return_value="ctrl"), \
             patch.object(h,"fetch_stream_title",return_value=""), \
             patch.object(h,"_tv_position_info",return_value={"pos":123.5}), \
             patch.object(h,"soap") as soap, patch.object(h,"kill_previous_proxy"), \
             patch.object(self.ctx["awake_guard"],"acquire"), \
             patch.object(h.subprocess,"Popen",return_value=Mock(pid=112233)) as launch:
            code, _, raw = _req(self.ctrl_base+"/cast","POST",main,json.dumps(data))
            self.assertEqual(code,200,raw)
            self.assertIn("--captions",launch.call_args.args[0])
            self.assertGreater(os.stat(h.CAPTIONS).st_size,262144)
            if os.name != "nt":
                self.assertEqual(os.stat(h.CAPTIONS).st_mode & 0o777, 0o600)
            code, _, raw = _req(endpoint,"GET",hdr)
            self.assertEqual(code,200)
            self.assertNotIn(b"secret",raw)
            catalog = json.loads(raw)["subtitles"]
            self.assertEqual(len(catalog["tracks"]),2)
            alive.return_value = True
            catalog["selected"] = 1
            catalog["tracks"][1].update(delay=-1500,cues=[[1000,3500,"تصحيح"]])
            def apply():
                code,_,raw = _req(endpoint, "POST", hdr, json.dumps({"action":"apply","subtitles":catalog}))
                return code,json.loads(raw)
            code, result = apply()
            self.assertEqual(code,200,result)
            self.assertEqual(result["pos"],123.5)
            self.assertIn("123.5",launch.call_args.args[0])
            self.assertEqual(soap.call_args.args[1],"Stop")
            self.assertIn("00:00:00,000 --> 00:00:02,000\nتصحيح",Path(h.CAPTIONS).read_text(encoding="utf-8-sig"))
            self.assertEqual(h.load_last_cast()["subtitles"]["tracks"][1]["cues"][0][0],1000)
            self.assertEqual(apply()[0],409)
            catalog["revision"] = result["revision"]
            catalog["mode"] = "burn"
            self.assertEqual(apply()[0],400)
            catalog["mode"] = "native"
            catalog["tracks"][1]["cues"][0][1] = 900
            self.assertEqual(apply()[0],400)
            self.assertEqual(launch.call_count,2)
            catalog["tracks"][1]["cues"][0][1] = 3500
            catalog["selected"] = -1
            self.assertEqual(apply()[0],200)
            self.assertNotIn("--captions", launch.call_args.args[0])
            self.assertFalse(Path(h.LAST_CAPTIONS).exists())
            self.assertEqual(len(h.load_last_cast()["subtitles"]["tracks"]),2)

    def test_subtitle_failed_apply_preserves_track(self):
        h = self.h
        hdr = {"X-LanCast-Remote": self.ctx["remote_token"]["val"]}
        self.ctx["last_cast"].update(url="https://example.test",media="https://example.test/expired",
                                     device="tv",kind="dlna",subtitles=h._subtitle_catalog({}))
        old = self.ctx["last_cast"]["subtitles"]["revision"]
        draft = dict(revision=old,selected=0,tracks=[dict(label="A",cues=[[0,2000,"New"]])])
        with patch.object(h,"_dlna_control_for",return_value="ctrl"), patch.object(h,"proxy_alive",return_value=True), \
             patch.object(h,"_probe_media_expired",return_value="expired"), patch.object(h,"soap") as soap:
            code,_,raw = _req(self.ctrl_base+"/remote/subtitles","POST",hdr,json.dumps({"action":"apply","subtitles":draft}))
        self.assertEqual(code,410,raw)
        self.assertEqual(self.ctx["last_cast"]["subtitles"]["revision"],old)
        self.assertFalse(Path(h.LAST_CAPTIONS).exists())
        self.assertFalse(any(c.args[1] == "Stop" for c in soap.call_args_list))

    def test_subtitles_save_for_resume_without_contacting_tv(self):
        h = self.h
        hdr = {"X-LanCast-Remote": self.ctx["remote_token"]["val"]}
        self.ctx["last_cast"].update(url="https://example.test", kind="cast", device="tv")
        endpoint = self.remote_base+"/remote/subtitles"
        with patch.object(h,"proxy_alive",return_value=False), patch.object(h,"soap") as soap, \
             patch.object(h,"_probe_media_expired") as probe, patch.object(h.subprocess,"Popen") as launch:
            catalog = json.loads(_req(endpoint,"GET",hdr)[2])["subtitles"]
            catalog.update(selected=0, tracks=[{"label":"French", "cues":[[1000,2000,"A & B"]]}])
            body = json.dumps({"action":"save", "subtitles":catalog})
            self.assertEqual(_req(endpoint,"POST",hdr,body)[0],200)
            self.assertEqual(_req(endpoint,"POST",hdr,body)[0],409)
            self.assertIn(b"00:00:01.000 --> 00:00:02.000\r\nA &amp; B",Path(h.LAST_CAPTIONS).read_bytes())
            self.assertEqual(h.load_last_cast()["subtitles"]["tracks"][0]["label"],"French")
            for mock in (soap,probe,launch):
                mock.assert_not_called()

    def test_subtitle_media_endpoints(self):
        h = self.h
        track = h._subtitle_track({"text":"[Events]\nDialogue: 0,0:00:00.50,0:00:02.03,Default,,0,0,0,,{\\i1}Text\\NMore, text"})
        self.assertEqual(track["cues"],[[500,2030,"Text\nMore, text"]])
        h._caption = h._subtitle_bytes(track)
        vtt = h._subtitle_bytes(track, vtt=True)
        handler = h._cast_subtitle_handler(h.make_handler("stream","best",[]),"tv","/chosen.vtt",vtt)
        server = h.ThreadingHTTPServer(("127.0.0.1",0), handler)
        server.caption_base = base = f"http://127.0.0.1:{server.server_port}/live.ts"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            code, headers, _ = _req(base,"HEAD")
            self.assertEqual(code,200)
            url = headers["CaptionInfo.sec"]
            self.assertIn(url,h.didl(base,"Test"))
            self.assertEqual(_req(url)[2],h._caption)
            self.assertEqual(int(_req(url,"HEAD")[1]["Content-Length"]),len(h._caption))
            h._caption = b"changed"
            self.assertNotEqual(url,h._caption_url(base))
            code,headers,data = _req(base.replace("live.ts","chosen.vtt"))
            self.assertEqual(code,200)
            self.assertEqual(headers["Access-Control-Allow-Origin"],"*")
            self.assertTrue(data.startswith(b"WEBVTT"))
        finally:
            server.shutdown()
            server.server_close()

    def test_burn_in_keeps_movie_time_and_avoids_sidecar(self):
        h = self.h
        cmd = h._ffmpeg_hls_cmd("ffmpeg","http://example.test/a.m3u8",start_at=120.5,
                                encoder="libx264",burn="large")
        vf = cmd[cmd.index("-vf")+1]
        self.assertIn("setpts=PTS+120.500/TB,subtitles=",vf)
        self.assertIn("FontSize=26",vf)
        self.assertIn("setpts=PTS-120.500/TB",vf)
        self.assertIn("-output_ts_offset",cmd)
        self.assertNotIn("-vf",h._ffmpeg_hls_cmd("ffmpeg","http://example.test/a.m3u8"))
        extra = []
        h._stage_subtitles(extra,{"mode":"burn","size":"large"},b"example")
        self.assertEqual(extra,["--burn-subtitles","large"])
        self.assertFalse(Path(h.CAPTIONS).exists())

    def test_awake_guard_sleep_release(self):
        rtok = self.ctx["remote_token"]["val"]
        guard = self.ctx["awake_guard"]
        mode = guard.acquire("Test phone remote")
        if sys.platform.startswith("linux") and os.path.exists("/usr/bin/systemd-inhibit"):
            self.assertIn(mode, ("logind+lid", "logind"))
            self.assertTrue(guard.status()["active"])
        self.ctx["standby"]["until"] = time.time() + 600
        code, _, raw = _req(self.remote_base + "/remote/control", method="POST",
                            headers={"X-LanCast-Remote": rtok}, body="action=sleep")
        self.assertEqual(code, 200)
        self.assertFalse(json.loads(raw)["awake"]["active"])
        self.assertEqual(self.ctx["standby"]["until"], 0.0)


if __name__ == "__main__":
    unittest.main()
