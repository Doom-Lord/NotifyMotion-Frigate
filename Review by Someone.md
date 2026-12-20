# NotifyMotion for Frigate — Code Review (Round 2)

**Date:** 2026-12-20
**Commit:** `0d905fd` (`HEAD -> main`)
**Tests:** `python3 -m unittest discover -s tests -t .` — **102/102 passed** (no warnings, no writes to `~/frigate`)

---

## Status of Round 1 Findings

Every major item from the first review has been addressed:

- **False positive holding zone "occupied"** — fixed in `notifymotion/rules.py` (lines 118–121).
- **DVR result not persisted to disk** — fixed via `_amend()` patch records in `history.jsonl` (`notifymotion/app.py`, lines 151–158, 177–182, 370–372).
- **Config reload wiping cooldowns / stale polygon** — fixed via `Rules.reconfigure()` and the `self.cfg is not cfg` guard in `_fetch_zone_shape()` (`notifymotion/rules.py`, lines 220–243; `notifymotion/app.py`, lines 271–272, 458–461).
- **Hardcoded `"hikvision"` fallback** — fixed via `pick_camera()` / `_only_camera` (`notifymotion/config.py`, lines 165–170; `notifymotion/app.py`, lines 256–257, 348–350, 406; `notifymotion/dvr_overlay.py`, lines 76–77).
- **ONVIF `Content-Length`, `MessageLimit`, lock discipline, XML escaping, `op_Subscribe` URL check** — all fixed in `notifymotion/onvif.py`.
- **UI fixes** — Settings close-after-save (`close_after=True`), `after_restart()` polling instead of fixed 3.5 s timer, Library double-filter guard (`_quiet`), Tray monotonic `#id` dedup, and drawing-save rollback of Frigate zones are all in place.
- **Backend hygiene** — `ContextVar` warnings in `config.py`, sink *set* comparison in `audio.py`, `MAX_PACKET = 1 MB` in `mqtt.py`, test isolation & clean sockets.
- **UX additions** — DVR warnings surfaced across main banner, tray tooltip, phone page Health, and Library detail view; "Mute until morning" added; three tickable outputs (`Laptop`, `UGREEN USB`, `DVR Beep`); dedicated RTSP relay (`rtsp_server.py`, `rtsp_relay.py`) and frozen-picture watchdog (`dvr_watchdog.py`).

---

## New & Remaining Findings

### Bugs & Edge Cases

#### 1. Unbounded / negative `Content-Length` in RTSP server and relay
- **Files:** `notifymotion/rtsp_server.py` (lines 308–314), `notifymotion/rtsp_relay.py` (lines 288–290)
- In `rtsp_server.py`, `clen = int(hdrs.get("content-length", "0") or 0)` is neither range-checked nor capped. A negative value skips the read loop and causes `buf = buf[clen:]` to slice from the end of `buf`, corrupting framing; a huge value buffers memory without bound.
- `rtsp_relay.py` has the same unguarded `content-length` parse when reading replies from go2rtc.

#### 2. Partial startup leak in `_start_dvr()` when a port fails to bind
- **File:** `notifymotion/app.py` (lines 317–345)
- `_start_dvr()` starts `self.overlay` and `self.watchdog`, then `self.rtsp` and `self.relay`, then `OnvifServer`.
- If `rtsp.start()` fails (port 8556 taken), `self.overlay` and `self.watchdog` keep running in the background.
- If `OnvifServer.start()` fails (port 8080 taken), `self.overlay`, `self.watchdog`, `self.rtsp`, and `self.relay` all remain running even though `dvr_error` marks the DVR channel as off.

#### 3. Truncated STAP-A NAL units are accepted instead of dropped
- **File:** `notifymotion/rtsp_relay.py` (lines 103–108)
- In `Depacketizer._payload()`, if a STAP-A entry's length extends past `len(p)` (`i + 2 + n > len(p)`), `p[i + 2:i + 2 + n]` silently yields a truncated NAL instead of setting `self.broken = True`.
- Checking `if i + 2 + n > len(p): self.broken = True; break` prevents corrupt SPS/PPS/IDR bytes from reaching `ParamSets` or the DVR.

#### 4. UDP `SETUP` socket leak & missing connection limit in RTSP server
- **File:** `notifymotion/rtsp_server.py` (lines 245–256, 356–367)
- If a client sends `SETUP` twice over UDP on the same TCP connection, the previous `viewer.udp` socket is overwritten without calling `close()`.
- `_accept_loop()` also has no cap on concurrent client connections (unlike ONVIF's `MAX_SUBSCRIPTIONS = 16`).

#### 5. Minor audio volume / status races
- **File:** `notifymotion/audio.py`
  - **Volume resets on every loop repeat** (lines 116, 258–261): `prepare()` runs inside the `while` loop, so if someone manually lowers the volume while an alarm is looping, the next repeat snaps it back to `sink_volume` / `laptop_volume`.
  - **Early restore race on overlapping alarms** (lines 115, 263–273, 304–318): `_give_back()` checks `p.sink == sink` across active playbacks, but a newly started `_Playback` leaves `self.sink = None` until its thread executes line 115. Alarm 1 ending right as alarm 2 starts can briefly restore mute/volume before alarm 2 unmutes again.
  - **Laptop `connected` status** (line 238): `speaker_status("laptop")` always reports `"connected": output == "laptop" or not spec`, even if a user-configured `laptop_speaker` name doesn't match any sink and fell back to default.

#### 6. Watchdog false-positive risk on static dark frames
- **File:** `notifymotion/dvr_watchdog.py` (lines 125–145)
- `frigate/config-snippet.yml` passes `timestamp=0` to Frigate's annotated MJPEG stream. If the camera itself does not burn a live timestamp into the image and the scene is completely flat/black for a check interval (e.g. covered lens or IR off), two 64×36 grayscale frames can hash identically and trigger unnecessary ffmpeg restarts (rate-limited by backoff).
- **Also:** `pkill -f` (`dvr_watchdog.py`, line 181) matches a literal substring; safe with query strings like `/api/hikvision?height=...`, though worth keeping in mind if a custom producer URL lacks a trailing delimiter.

#### 7. Remaining small nits
- **Unreachable `[schedule]` UI** — `nmapp/settings.py`: commit `897e5e3` removed the Schedule tab, though `[schedule]` is still active in `config.py`, `app.py`, `web.py`, and drives "Mute until morning". Users can only configure it by editing `config.toml` directly.
- **`Ctrl+S` on General tab** — `nmapp/settings.py` (line 83): `General` has no `page_paths`, so `Ctrl+S` silently does nothing when viewing General even if another tab has unsaved edits.
- **`pkill -f nmapp.tray` & unreaped `Popen`** — `nmapp/settings.py` (lines 403, 428) and `install.sh` (line 95): matching `python3 -m nmapp.tray` is more specific than `nmapp.tray`.
- **`do_POST` query string** — `notifymotion/web.py` (line 141): still doesn't strip `?…` from `self.path` (unlike `do_GET`).
- **`OnvifServer.clients` locking** — `notifymotion/onvif.py` (lines 875–877): mutated from HTTP handler threads without a lock (minor).
- **`consumer_allowed()` allows public IPs** — `notifymotion/onvif.py` (lines 819–829): blocks hostnames, loopback, link-local, multicast, unspecified, and reserved addresses, but still allows raw public IPv4/IPv6 literals (not just `a.is_private`). Very low risk on a home LAN.
- **Misleading banner wording when viewing another camera** — `nmapp/window.py` (line 396): `"Frigate has no zone “…” on this camera"` is shown even if the selected live-view camera isn't the configured alarm camera.
- **Dead/legacy `PAUSE` handling** — `notifymotion/rtsp_server.py` (lines 384–385): `PAUSE` returns `200 OK` without pausing delivery (harmless for DVRs that only use `TEARDOWN`).

---

## Documentation Drift (`README.md`)

Several sections of `README.md` are now out of date after the recent commits:

- **Line 263:** still says `# 59 tests` (now **102 tests**).
- **Line 269:** omits `rtsp_server.py`, `rtsp_relay.py`, and `dvr_watchdog.py`.
- **Lines 181–182:** still describes DVR routing as a *Settings → DVR* zone toggle rather than the three tickable `Rings on` outputs (`Laptop`, `UGREEN USB`, `DVR Beep`).
- **Line 188:** still says go2rtc encodes *on the Intel GPU* — `frigate/config-snippet.yml` now uses `libx264` CPU encoding (`nm_dvr_h264`).
- **Lines 202–204:** SecuritySpy instructions only mention RTSP port `8554` (go2rtc) and don't mention the relay port `8556`.
- **Line 226:** still lists `[schedule]` alongside the app's Settings tabs even though the Schedule tab was removed.
- **Requirement note:** `dvr_watchdog.py` calls `docker exec`, so `docker` CLI access (user in the `docker` group) should be noted under Requirements / Troubleshooting for the DVR watchdog.

---

## Suggestions

1. **Tighten RTSP bounds** (`rtsp_server.py`, `rtsp_relay.py`): validate `0 <= clen <= 65536`, cap concurrent RTSP connections, close an existing `viewer.udp` on repeat `SETUP`, and mark truncated STAP-A packets `broken`.
2. **Clean up on partial `_start_dvr()` failure** (`app.py`): call `self.stop()`'s DVR teardown helper (stopping overlay, watchdog, relay, and RTSP server) if either `rtsp.start()` or `OnvifServer.start()` raises `OSError`.
3. **Sync `README.md` with the new architecture** (102 tests, `libx264`, relay port `8556`, 3 tickable outputs, `docker` group requirement, and either document or restore the Schedule UI).
4. **Optionally tighten `consumer_allowed()`** (`onvif.py`) to require `a.is_private` for non-`client` addresses if you only ever expect LAN DVRs.
5. **Re-check `frigate_label_patch.py`** after Frigate image updates (it already safely no-ops when source text changes).
