# Simplify Plan: camera → Frigate + DVR, NotifyMotion rings the speakers only

**Status (2026-12-20): done in 1.2.0.** A, A2, B2 (schedule) and B5 (label patch) removed; phone page, Alarm
Library, tray icon and the YOLOv9 tool kept. Frigate now detects on the sub-stream through go2rtc.

## The new setup
```
                ┌──main stream (101)──▶ Hikvision DVR ──HDMI──▶ TV  (live picture, DVR records)
 Hikvision cam ─┤
                ├──main stream (101)──▶ Frigate go2rtc ──▶ record (person in zone, as now) + live view
                └──sub-stream (102)───▶ Frigate detect ──MQTT──▶ NotifyMotion ──▶ Laptop speaker
                                                                    └──────▶ UGREEN USB → speakers downstairs
```
The DVR takes the camera **directly** (Camera → IP Camera → Add, protocol Hikvision, not ONVIF). NotifyMotion no
longer makes a DVR channel, so the whole ONVIF / RTSP / overlay / watchdog part goes. NotifyMotion watches **one
zone only** (`outside_shop`); the crossing line goes too.

### Frigate changes (decided)
1. **Detect on the sub-stream (102)**: less to decode on the GPU. Set `detect` width / height to the
   sub-stream's size (check it on the camera's web page, Configuration → Video, Sub Stream; e.g. 640×360). The
   zone is stored in relative coordinates, so it stays in place, as long as both streams have the same aspect
   ratio (16:9). If a far-away person is missed at that size, go back to 101 for detect.
2. **Recording stays as it is now**: `record` on, kept only around a person in `outside_shop`
   (`review.alerts/detections.required_zones`), 14 days. It stays on the **main stream**.
3. **Fewer camera connections**: today Frigate opens 101 twice (its own input + go2rtc). New camera inputs go
   through go2rtc's local restream:
   - `go2rtc.streams`: `hikvision` (101) and `hikvision_sub` (102); remove `hikvision_dvr` and the `nm_dvr_*`
     templates.
   - camera inputs: `rtsp://127.0.0.1:8554/hikvision` with role `record`, `rtsp://127.0.0.1:8554/hikvision_sub`
     with role `detect`.
   - Camera connections: go2rtc 101 + go2rtc 102 + DVR 101 = 3 (Hikvision cameras allow about 6).
4. Back up `config.yml` first (`config.yml.bak-<date>-before-simplify`), as before.

### Other setup
- **DVR**: delete the old ONVIF "NotifyMotion" channel; add the camera itself.
- **Firewall / ports**: 8080 (ONVIF) and 8556 (RTSP relay) close; 8554 is only needed by Frigate itself and can
  stay on localhost (`127.0.0.1:8554:8554` in docker-compose).

## A. Remove (the DVR channel: no longer used)
| Where | What | Size |
|---|---|---|
| `notifymotion/onvif.py` | ONVIF camera + motion-alarm server | 933 lines |
| `notifymotion/rtsp_server.py`, `rtsp_relay.py` | RTSP relay of go2rtc's stream for the DVR | 739 lines |
| `notifymotion/dvr_watchdog.py` | frozen-picture restart via `docker exec` | 208 lines |
| `notifymotion/dvr_overlay.py`; `render_png` in `overlay.py` | zone/line PNG for the DVR picture (keep `Painter`/`paint`: the app's live view uses them) | ~170 lines |
| `notifymotion/app.py` | `_start_dvr`/`_stop_dvr`, `_send_to_dvr`, `_end_dvr_alarm`, `_dvr_snapshot`, `dvr_warning`, `dvr_stream_port`, DVR part of status and restart checks, overlay flash | ~150 lines |
| `notifymotion/config.py` | `DvrCfg`, `[dvr]` section, `"dvr"` in `OUTPUTS`, the old `send_zone/send_line` migration (`_old_outputs`) | ~80 lines |
| `notifymotion/web.py` | `/api/dvr/test` | small |
| `nmapp/settings.py` | DVR tab, "Output 3 · DVR Beep", the "DVR Beep" tick | ~120 lines |
| `nmapp/library.py`, `window.py`, `tray.py`, `client.py` | DVR row, DVR banner, DVR tooltip, `dvr_test` | ~20 lines |
| `assets/icons/notifymotion-dvr-symbolic.svg` | DVR icon | |
| `tests/test_onvif.py`, `test_rtsp_relay.py`, `test_dvr_watchdog.py`; DVR tests in `test_app.py`, `test_misc.py` | | ~1,000 lines |
| `frigate/config-snippet.yml` | `nm_dvr_in` / `nm_dvr_h264` templates and the `hikvision_dvr` stream | |
| `frigate/docker-compose-snippet.yml` | `8554` port comment for the DVR; the label-patch `entrypoint` | |
| `frigate/frigate_label_patch.py` | readable labels were for the DVR picture (see B5) | 40 lines |
| `README.md` | "The DVR channel", DVR rows in Security, Troubleshooting, Requirements (docker access) | |

About **3,400 lines** out of ~9,000 lines of Python (code + tests), and 5 background threads/servers fewer in
the service (ONVIF HTTP server, RTSP server, relay, watchdog, overlay writer).

**Config migration** (so your current `config.toml` keeps loading without warnings):
- `[dvr]` section: ignored and dropped on the next save.
- `"dvr"` in any `outputs` list: dropped silently.
- Old alarm history entries with a `dvr` field: shown as before, the field ignored.

## A2. Remove the crossing line (decided: the zone is enough)
| Where | What |
|---|---|
| `notifymotion/rules.py` | the line rules: A → B / B → A crossing per tracked object, line cooldowns, `Trigger` source `line` |
| `notifymotion/config.py` | `LineCfg`, `[line]` + `[line.sound]`, `DIRECTIONS`; `DEFAULT_TOML` |
| `notifymotion/app.py`, `web.py`, `__main__.py`, `audio.py` | line wiring, `--test line`, the phone page's line test button and labels |
| `notifymotion/geometry.py`, `overlay.py` | `line_strips`, `offset_from_line`, `side_label_points`; drawing the A/B strips and arrows |
| `nmapp/window.py`, `live.py` | **Draw Line…** (Ctrl+Shift+D), its editor (strip width, direction), the strips on the live picture |
| `nmapp/settings.py`, `library.py`, `tray.py` | line settings and sound, "Line" in filters and labels |
| `tests/test_rules.py`, `test_app.py`, `test_misc.py` | line tests (zone tests stay) |
| `README.md` | crossing line in "What it does", setup step 4, "Alarm rules" |

About 400–500 more lines. Your Frigate config has no `line_a` / `line_b` zones, so nothing to delete there.
**Config migration**: an old `[line]` section is ignored and dropped on the next save; old history entries from
the line still show in the Library as "Line".

## B. Your choice (keep or remove)
| # | Feature | Today in your config | Suggestion |
|---|---|---|---|
| B2 | **Daily arm/disarm schedule** (`[schedule]`) | off | Remove (small) or keep |
| B3 | **Phone page** (the HTML at `/`; the API on 8090 stays: the app and tray use it) | web on | Keep if you stop the alarm from your phone; otherwise remove the page only |
| B4 | **Alarm Library** window | – | Keep (useful to check false alarms) |
| B5 | **Frigate label patch** | in compose | Remove: only matters for boxes drawn on pictures |
| B6 | **YOLOv9 320 tool** (`tools_yolov9_to_320.py`) | – | Keep: it is about detection speed |
| B7 | **Tray icon** | – | Keep (Stop / Mute from the panel) |

## C. Keep
MQTT events from Frigate; zone rules (feet / legs / any, cooldowns, re-arm, moving-only); alarm sounds; the two
outputs **Laptop** and **UGREEN USB** with fallback to the laptop when the USB card is unplugged; arm / mute /
stop; camera-offline warning; desktop app (live picture, Draw Zone, Settings); config file and install script.

## Order of work (one commit each, tests green after each)
1. You: add the camera to the DVR directly; me: Frigate config as above (sub-stream detect, go2rtc inputs,
   recording unchanged), with a backup, then check detection still finds people in the zone.
2. Service: delete the DVR modules, strip `app.py`, `web.py`.
3. Config: drop `[dvr]` and the `"dvr"` output with the migration above; update `DEFAULT_TOML`.
4. App + tray: remove the DVR tab, tick, banners, library row, client call, icon.
5. Tests: delete the DVR test files and cases; add tests for the config migration.
6. Remove the crossing line (A2): service, app, tests.
7. The B items you choose.
8. Frigate snippets, README, `install.sh` notes; version **1.2.0**; reinstall (`./install.sh`) and restart.
9. Check on the real setup: walk into the zone → laptop + downstairs speakers ring; unplug USB → laptop rings;
   Stop works from the app, tray (and phone if kept).
