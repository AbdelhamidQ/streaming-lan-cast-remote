# Streaming LAN Cast — TV Remote Edition

A modified, self-contained edition of [Streaming LAN Cast](https://github.com/fabriziosantidev/streaming-lan-cast) (based on `v0.5.17`) tailored for **DLNA Smart TVs** (tested on Samsung Tizen UHD TVs) with full remote playback controls, VOD seeking, disguised-extension HLS support, and binge-watching episode controls right inside Chrome / Edge / Brave.

> **Required Notice:** Copyright 2026 Fabrizio Santi (https://github.com/fabriziosantidev/streaming-lan-cast)
> Licensed under the [PolyForm Noncommercial License 1.0.0](LICENSE) (noncommercial & personal use only).

---

## Subtitles and phone editing · Remote 0.5.17.6

Update the helper, phone page and unpacked extension together. Restart the helper, reload the extension and refresh the phone page. The phone needs a connection to the paired helper even when the TV is off.

1. Before or during playback, open **Subtitles** in the extension and choose a player track or a UTF-8 SRT, WebVTT, ASS or SSA file. For a site's OpenSubtitles menu, select a language in the player first, then reopen the popup and use **Scan again**. This checks recently downloaded subtitle files and the tab's HLS and DASH manifests. During playback, select **Apply to TV** to switch tracks. There is no separate subtitle search account or service.
2. Open **More tracks for the phone** to check extra languages for this video. **Always include loaded player tracks** also copies readable tracks from accessible videos in the tab on future casts. You can start with **Off** and choose a copied track later. Automatic episode navigation tries to match the preferred player label among tracks already loaded on the next page.
3. In the paired phone remote, open **Subtitles** below the skip buttons. When only **Off** is listed, use **Add file** or send a track from the extension. Choose a language, **Off**, **Add file** or **New**. Negative delay shows text earlier and positive delay shows it later. Under **Edit lines**, find text or tap **At TV time**, change text and start/end seconds, and add or delete lines. Times are measured from the beginning of the video before the track delay. **Save SRT** downloads a copy including the delay.
4. **Apply to TV** restarts playback and requests the current position. Seekable movies can take a few seconds to resume. Live and non-seekable sources can restart at the live edge or beginning. **Reload** discards your draft. If playback has stopped, **Save for resume** stores edits without contacting the TV. With no previous cast, use **Save SRT** before leaving the page.

**Movy on desktop** — Enable a language in the movie player and wait for captions to appear. In the extension on that tab, open **Subtitles** and choose the language marked **Movy**. This reads the timed lines already loaded by the player. If the site changes its player, recent subtitle downloads can still appear as files or numbered **OpenSubtitles** options. Switch captions off and back on in Movy and use **Scan again** if needed.

**Testing on a TV** — Start a short HLS or DASH movie and select **TV native**. Samsung DLNA gets a separate SRT file and Google Cast gets WebVTT. The phone can report **TV requested file** when the receiver fetches it. Only the screen can confirm that the TV actually displays the text. If the DLNA TV ignores the file, select **Burn into video** on the phone and apply. This requires an on-demand HLS or static DASH source, FFmpeg with libass, and an H.264 encoder. It re-encodes the video and can reduce resolution or change HDR and image quality. Test a seek, a delay change, and switching back to **Off**.

**Limits and privacy** — The helper stores the latest video's tracks in the private reconnect snapshot. Paired phones can read and edit them. A new cast replaces that collection, so export edits you want to keep. Up to 12 tracks, 2 MiB per track, 15,000 cues per track and 5 MiB total after normalization. Subtitle downloads run in the browser without replaying cookies. Some sites require enabling captions in the player or using a file. Playlist support covers simple unencrypted on-demand HLS WebVTT playlists up to 300 segments and standalone text files linked from DASH. Embedded image captions, protected tracks and advanced ASS styling are unsupported.

## Phone Remote & Lid-Closed Casting · Remote 0.5.17.4

Start a movie or video from your laptop, scan the QR code in the extension popup, close the laptop lid, and control playback from your phone.

- **Instant QR pairing & 6-digit PIN:** Click **Control from phone** (or the phone icon in the popup header) to show an offline QR code and a 6-digit pairing PIN. The phone remote uses its own per-install token (`~/.streaming-lan-cast/remote-token`), separate from the main extension token, and can be reset anytime from the popup.
- **Works over local Wi-Fi or Tailscale Serve HTTPS:** The helper serves the mobile web app on your LAN at `http://<laptop-ip>:9989/remote` (restricted to private/LAN/Tailscale IPs and remote-only endpoints; disable with `--no-remote` or change via `--remote-port` / `SLC_REMOTE_PORT`) AND at `/remote` on your configured `SLC_SERVE_HOST` Tailscale Serve HTTPS URL. Add it to your phone's home screen as a PWA.
- **Reconnect from your phone:** The helper keeps the last cast's server-side launch snapshot (`~/.streaming-lan-cast/last-cast.json`, `0600`) and caption sidecar (`last-captions.srt`). If the TV drops or freezes while the laptop lid is closed, tap **Reconnect & resume** on your phone to re-verify the TV, check stream freshness, and resume 3 seconds before the last confirmed position (or **Start from 0:00**). If a site's signed media link expired upstream (401/403/410), the phone tells you directly.
- **Closing the laptop lid:**
  - **Linux (systemd-logind):** The helper automatically inhibits `sleep:handle-lid-switch` while casting AND keeps a **20-minute reconnect standby window** after an unexpected disconnect so the laptop does not suspend before you tap Reconnect on your phone. Tapping **Stop casting** or **Let sleep** releases the lock immediately.
  - **Windows / macOS:** Operating system lid-close sleep cannot be overridden from user space; keep the laptop plugged in with lid-close set to *Do nothing* (Windows) or clamshell mode (macOS).
- **Episode navigation from phone:** When the laptop browser extension is running, **Previous ep** / **Next ep** buttons appear on the phone remote as well.

## Playback and recovery · Remote 0.5.17.3

The popup tracks source detection, preparation, TV connection and playback. Click the status bar to see details. After playback starts, the buffer reading shows data queued on the laptop. If the TV goes quiet, the popup shows the last confirmed position when available. A closed connection alone cannot distinguish a TV remote stop from an interruption.

On Windows, **Playback & diagnostics → Cast with the lid closed** explains the optional plugged-in lid setting. Closing the lid can work while the laptop stays awake. Sleeping or shutting down the laptop stops the local relay.

Static, unprotected DASH movies with a known duration now use the DLNA movie timeline. The helper prefers H.264 and AAC, and converts incompatible tracks such as VP9 and Opus when a supported encoder is available. Intel Quick Sync is preferred on Windows. Software fallback needs libx264 or libopenh264 and can increase CPU and battery use. The helper uses a bounded playback buffer and shares the opening packets between the Samsung probe and playback requests. A jump can take several seconds to prepare.

Repeated skip taps are combined into one seek. When a player offers no timeline the remote disables time controls. The extension supports generic HTML video players and accessible embedded frames. Sites that hide video data, live sources and DRM-protected content have different limitations.

Use the matching unpacked extension and helper. Reload the extension after updating its files. The Remote build checks the local pair instead of advertising the stock installer.

- For DLNA HLS and DASH movies with a known duration the helper records the last valid TV time about every two seconds, even with the popup closed. Open the same page, select your TV and use **Reconnect & resume** to start three seconds earlier. The page URL must match exactly. Multiple videos on one URL share a checkpoint.
- **Playback & diagnostics** includes auto reconnect (on by default), history clearing and a local event export. Recovery requires evidence of a source failure, starvation or lost TV contact, and the TV must still identify the same stream. The helper tries up to three times per cast. Stop cancels the cast. Expired URLs can require refreshing the page and playing briefly to detect a fresh source.
- Browser sync is opt-in. **Paused standby** follows the TV with a paused video. **Two-way** plays both, including audio, and sends detected browser seeks and playback changes to the TV. It can drift or buffer. The original tab must contain a single matching HTML video, including accessible frames. Players with inaccessible internals or several matching videos are skipped.
- Local files under `~/.streaming-lan-cast/` include `progress.json` (50 hashed page keys), `recovery.json` and `events.jsonl` (2 MB plus one rotated copy). **Export events** includes up to 2,000 recent events without page URLs or headers. Keep the older raw system-temp logs private. Clearing history during playback allows the next sample to record the active video again.

Run `python -m unittest discover -s tests` for simulated TV tests and `node tests/subtitles.cjs` for browser track handling. To render synthetic HLS and DASH clips and verify subtitle frames before and after a seek, run `SLC_TEST_FFMPEG=1 python -m unittest discover -s tests` with FFmpeg, libass and libx264 installed.

## What's Added Over Upstream (`v0.5.17`)

### 1. Better DLNA Stream Compatibility & VOD Seeking
- **Disguised-extension & fMP4 HLS fix for DLNA:** Many web players disguise HLS playlists and fMP4 segments as `.jpg`, `.png`, or `.jpeg`. The helper pulls sniffed HLS VODs and non-`.m3u8` HLS streams through `ffmpeg` (`-f hls -allowed_extensions ALL -extension_picky 0 -c copy -f mpegts`) with queue backpressure so they play smoothly on DLNA TVs with zero re-encoding.
- **True DLNA VOD playback (Pause & Seek enabled):** Computes exact playlist duration and sends `object.item.videoItem.movie` DIDL-Lite metadata with `DLNA.ORG_OP=10` (time-based seeking) and connection-stalling flags (`01700000...`), handles `TimeSeekRange.dlna.org` seek requests via `ffmpeg -ss` + `-output_ts_offset`, and keeps the session alive while `PAUSED_PLAYBACK`.
- **Automatic timestamp pickup:** Casting a video already partway through in Chrome automatically sends a UPnP `Seek` to jump the TV to your current browser timestamp (or start at any explicit timestamp you type).

### 2. Full TV Remote in the Browser Extension
- **Live timeline scrub bar** (`MM:SS / MM:SS` from UPnP `GetPositionInfo`) — drag and release to jump in one hop.
- **Play / Pause** and **Stop** directly from the popup.
- **Quick skip buttons:** `-30s`, `-10s`, `+10s`, `+30s`, and **`+1:30`** *(Skip Intro)*.
- **Exact timestamp box:** Type `12:45` or `1:05:20` **before casting** (*Start at*) or **while casting** (*Go*), plus **`↻ Tab`** to sync the TV to your browser player's current time.
- **TV Volume slider & Mute toggle** (`🔊` / `🔇`) via UPnP `RenderingControl1`.
- **Keyboard shortcuts** when the popup is open: `Space` (Play/Pause), `←` / `→` (±10s), `M` (Mute).

### 3. Episode Navigation & Auto-Play Next
- **`⏮ Prev Ep` / `Next Ep ⏭` buttons:** Advances or rewinds episodes using URL pattern matching (e.g. `/watch/tv/<id>/<season>/<ep>`, `s04e16`, `episode-16`, `?ep=16`) or in-page Next/Prev button detection, waits for the new stream to be sniffed automatically, and casts the next episode starting from `0:00`.
- **Auto-play next episode toggle:** Watches for natural end-of-episode playback in the background service worker (works even when the popup is closed) and automatically loads and casts the next episode. Manual **Stop** never triggers auto-next.

---

## Project Layout

```text
streaming-lan-cast-remote/
├── helper/
│   ├── remote.html                   # Paired phone remote and subtitle editor
│   └── streaming-lan-cast-helper.py   # Patched local helper (127.0.0.1:9988 + DLNA proxy)
├── extension/                         # Unpacked Chrome / Edge / Brave MV3 extension
├── scripts/
│   ├── install-windows.ps1            # One-command Windows installer
│   ├── uninstall-windows.ps1          # Clean Windows uninstaller
│   └── install-unix.sh                # One-command Linux / macOS installer
├── requirements.txt                   # streamlink, pychromecast, curl_cffi
└── LICENSE                            # PolyForm Noncommercial License 1.0.0
```

---

## Quick Start

### Prerequisites
- **Chrome, Edge, or Brave** (102+)
- **Python 3.10+** or **[uv](https://docs.astral.sh/uv/)**
- **FFmpeg** *(auto-installed via `winget` on Windows if missing; on Linux `apt`/`pacman install ffmpeg`; on macOS `brew install ffmpeg`)*
- Laptop and Smart TV on the **same local network** *(on Windows, set your Wi-Fi network profile to **Private**)*

### 1. Install the Local Helper

**Windows (PowerShell):**
```powershell
git clone https://github.com/AbdelhamidQ/streaming-lan-cast-remote.git
cd streaming-lan-cast-remote
powershell -ExecutionPolicy Bypass -File .\scripts\install-windows.ps1
```

**Linux / macOS:**
```bash
git clone https://github.com/AbdelhamidQ/streaming-lan-cast-remote.git
cd streaming-lan-cast-remote
chmod +x scripts/install-unix.sh
./scripts/install-unix.sh
```

The installer sets up an isolated virtual environment, registers auto-start on login, starts the helper on `http://127.0.0.1:9988`, and prints your **32-character pairing token**.

### 2. Load the Custom Chrome Extension
1. Open `chrome://extensions` and turn **Developer mode** ON (top-right).
2. Click **Load unpacked** and select the installed `custom-extension` folder printed by the installer (or the `extension/` folder directly from this repo).
3. Pin **Streaming LAN Cast (TV Remote)** to your toolbar → click it → **Open options** → paste your 32-character token → **Save**.
4. Open a video in Chrome, pick your TV, and click **Cast this tab**.
   - Allow **Windows Firewall** if prompted on the first cast (for Private networks).
   - Click **Allow** on your Samsung TV remote if prompted on the first connection.

---

## Privacy & Security
- Everything runs locally on your machine and LAN—zero analytics, zero cloud accounts, zero telemetry.
- The control API binds exclusively to `127.0.0.1:9988` with a random per-install `X-LanCast-Token`, loopback `Host` validation, and extension-only CORS.
- The DLNA stream server only opens while casting and refuses requests from any IP other than the target TV and `127.0.0.1`.

## License & Credits
- Upstream project: **[fabriziosantidev/streaming-lan-cast](https://github.com/fabriziosantidev/streaming-lan-cast)** by Fabrizio Santi.
- License: **[PolyForm Noncommercial License 1.0.0](LICENSE)**.

## Always-on Linux server

The server runs the Python helper. Chrome supplies the selected media address and any captured request headers to that server. Use only a trusted machine. The active video can continue after Chrome closes, subject to source expiry. Browser sync and fetching the next episode still need Chrome.

- The sample [user service](scripts/lan-cast.service) expects this repository in `~/.t3/projects/streaming-lan-cast-remote` with a `.venv` containing the requirements and yt-dlp. Install FFmpeg separately. Enable lingering to run without a desktop session.
- Set `SLC_SERVE_HOST` to the server's full Tailscale DNS name without a port, `SLC_RENDERER_URL` to the TV's DLNA description URL and `SLC_RENDERER_ID` to its UDN in `~/.streaming-lan-cast/server.env`. Keep the pairing token and environment file outside Git.
- Proxy loopback port 9988 with Tailscale Serve HTTPS. Allow the TV's IP alone to connect to the server's Wi-Fi interface on TCP 8088. If the TV changes address, verify its UDN and update both the URL and the firewall rule.
- In the deployed unpacked extension copy, set `globalThis.LAN_CAST_SERVER = "https://your-server.your-tailnet.ts.net:8445";` in `server-config.js`. Reload the extension and pair it with the server token. Keep the Git copy on its local default.
- Check `systemctl --user status lan-cast` and `~/.streaming-lan-cast/events.jsonl` on the server. Restarting the service interrupts active playback.
