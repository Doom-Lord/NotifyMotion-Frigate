# NotifyMotion for Frigate — Code Review

**Date:** 2026-12-19
**Tests:** `python3 -m unittest discover -s tests -t .` — **59/59 passed**

## What's Already Strong

- Clean separation between the pure logic (`rules.py`, `geometry.py`, `alarm.py`), the stdlib-only backend service (`notifymotion/`), and the GTK desktop/tray UI (`nmapp/`).
- Atomic writes for config, state, history, and DVR overlay PNG.
- Config file saved with `0600` permissions and validated by re-parsing before replace.
- Constant-time credential comparisons (`hmac.compare_digest`).
- Thoughtful Frigate/ONVIF integration (including Hikvision's post-200 connection reset quirk and a safe, self-disabling `frigate_label_patch.py`).

---

## Bugs & Edge Cases

### 1. False positives can hold the zone "occupied" for up to an hour
- **File:** `notifymotion/rules.py` (lines 118–126)
- `ZoneRule.handle()` returns early when `obj.get("false_positive")` is true without removing `eid` from `self.occupants`.
- If an object enters the zone and is later marked as a false positive, it prevents `rearm_after_empty_seconds` from clearing the cooldown early until Frigate sends `end` or `FORGET_AFTER` (1 h) expires.

### 2. DVR delivery result isn't persisted to disk
- **File:** `notifymotion/app.py` (lines 273–299)
- `_remember(entry)` appends `entry` to `history.jsonl` immediately with `"dvr": "sent"`.
- When the ONVIF push finishes asynchronously, `done()` mutates `entry["dvr"]` in memory, so the live API shows the real outcome, but after a service restart `history.jsonl` still says `"sent"`.

### 3. Config reload wipes cooldowns and temporarily uses the old zone polygon
- **File:** `notifymotion/app.py` (lines 356–367)
- `apply_config()` recreates `self.rules = Rules(...)` from scratch, clearing active cooldowns, `fired` IDs, and line tracks even for unrelated setting changes (volume, schedule, etc.).
- It also copies the *old* `self.zone_shape` into the new `ZoneRule` until the background `_fetch_zone_shape` thread returns — so changing `zone.name` or `camera` can briefly evaluate against the wrong polygon.

### 4. Hardcoded `"hikvision"` fallback when watching "all cameras"
- **Files:** `notifymotion/app.py` (lines 256–259), `notifymotion/dvr_overlay.py` (line 75)
- When `frigate.camera = ""` (all cameras), both `_dvr_snapshot()` and `DvrOverlay._fetch_zones()` fall back to `"hikvision"`.
- If the camera has a different name, snapshots and overlays silently return nothing. (`notifymotion/app.py` line 182 already implements the safer single-camera fallback.)

### 5. Uncaught `Content-Length` / `MessageLimit` parsing in ONVIF server
- **File:** `notifymotion/onvif.py` (lines 766, 827–832)
- `int(self.headers.get("Content-Length") or 0)` has no `try/except ValueError` and no `n < 0` check (a negative value calls `rfile.read(-1)` until EOF).
- `op_PullMessages` doesn't guard `int(...)` on `MessageLimit` with a SOAP `_Fault`, so invalid input returns HTTP 500 instead of 400.

### 6. Minor UI bugs in `nmapp/`
- **Settings "Save" on close doesn't close** — `nmapp/settings.py` (lines 171–172): clicking *Save* in the "Save the changes?" dialog saves but leaves the window open.
- **Fixed 3.5 s restart timer** — `nmapp/settings.py` (lines 146–147): after a restart-triggering save (e.g. toggling DVR, which auto-generates the password server-side), `reload()` runs once after 3.5 s; if systemd takes longer, the reload fails with a toast.
- **Double filter/render on Library reload** — `nmapp/library.py` (lines 153–155): replacing `day_dd`'s model triggers `notify::selected` → `apply_filter()`, and line 155 calls `apply_filter()` again.
- **Tray dedup key can collide** — `nmapp/tray.py` (line 148): `time + event_id` only has 1-second resolution for events without `event_id` (e.g. camera offline/back online). Adding a monotonic `id` on each history entry avoids this.
- **Partial write on drawing save** — `nmapp/window.py` (lines 478–480): if `set_zones()` succeeds in Frigate but `save_config()` fails, Frigate and NotifyMotion drift out of sync.

### 7. Tests touch the real DVR overlay path
- Running `python3 -m unittest discover -s tests -t .` attempts to write `~/frigate/config/notifymotion/dvr_overlay.png` instead of a temp directory, which could overwrite the live overlay PNG outside a sandbox.
- There are also a few `ResourceWarning`s (unclosed `HTTPError` / socket in `tests/test_onvif.py`).

### 8. Small backend nits
- **Locking** — `notifymotion/onvif.py` (lines 757–778): `_sub()`, `op_PullMessages()`, and `op_Renew()` read/mutate `self.events.subs` without holding `self.events.cond`.
- **XML escaping** — `notifymotion/onvif.py` (lines 432–434): `fault()` does not pass `reason` through `_xml()`.
- **Sink comparison** — `notifymotion/audio.py` (line 175): compares sink *lists* instead of *sets*, so PipeWire reordering triggers unnecessary retarget checks.
- **Volume reset on loops** — `notifymotion/audio.py` (lines 206–210): `prepare()` resets `sink_volume` on *every* loop iteration; if someone manually lowers the volume while an alarm loops, it snaps back to `sink_volume` on the next repeat. Setting it once per playback start is friendlier.
- **Global logger handler during config save** — `notifymotion/web.py` (lines 182–192): attaching `Collect` to the global `notifymotion.config` logger during `POST /api/config` can capture warnings from concurrent threads. Returning warnings directly from `parse()` avoids this.

---

## Security & Hardening (Home-LAN Context)

- **Plaintext HTTP & static ONVIF nonce**: Both port `8090` (Basic auth) and port `8080` (ONVIF WS-Security / Digest) use plaintext HTTP, and `onvif.py` reuses a single `_nonce` without `nc`/timestamp replay checks. Normal for a trusted LAN and Hikvision compatibility — just never expose either port to the internet.
- **Unrestricted `op_Subscribe` callback URL** — `notifymotion/onvif.py` (lines 743–746): accepts any `http://` URL (including `127.0.0.1`), which `_pusher` POSTs to on alarms. Restricting it to the requesting client's IP (or non-loopback LAN IPs) closes this cleanly.
- **Auth sleep holds a thread** — `notifymotion/web.py` (line 59): `time.sleep(1.0)` on bad password blocks a worker thread; minor on a home LAN, easy to replace with lightweight rate limiting if desired.
- **MQTT packet length** — `notifymotion/mqtt.py` (lines 124–135): no upper bound on incoming MQTT packet length.

---

## Feature & UX Suggestions

- **Surface DVR status outside Settings**: Right now if the DVR stops receiving ONVIF alarms (e.g. DVR reboot or DHCP IP change), you only notice in *Settings → DVR*. Showing `dvr` delivery problems in the main window banner, tray tooltip, phone page Health section, and the `dvr` outcome in Alarm Library detail rows makes failures immediately visible.
- **Surface `overlay_error` in the main banner**: Displaying `dvr.overlay_error` alongside `dvr.error` helps catch missing `python3-cairo` or Docker volume/permission mismatches quickly.
- **Schedule / snooze convenience**: A quick "armed by schedule" indicator or one-tap "Mute until morning" button on the phone page and tray works well for daily home alarm use.
- **Frigate label patch checks**: Re-verify `frigate/frigate_label_patch.py` after Frigate upgrades (it already safely aborts if source lines changed).
- **Test isolation**: Point `dvr.overlay_file` to a `TemporaryDirectory` in `tests/test_app.py` and close sockets/responses in `tests/test_onvif.py` so the suite is side-effect-free and warning-free.
