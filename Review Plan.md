# Plan: acting on "Review by Someone.md" (Round 2)

Every claim was checked against the code at `0d905fd` on 2026-12-20 (tests: 102/102 pass, as the review says).
Round 1's plan is done; it's in git history (`git show 0d905fd:"Review Plan.md"`).
**Valid** = real bug, fix it · **Minor** = true but low impact · **Skip** = intentional or not worth it.

## Verdicts

| # | Claim | Verdict | Notes |
|---|-------|---------|-------|
| 1a | `rtsp_server.py`: `Content-Length` not range-checked | **Valid** | `rtsp_server.py:308`. Negative → `buf[clen:]` slices from the end; huge → unbounded `recv` loop (the 1 MiB cap at :291 only guards the header phase). A non-numeric value raises ValueError, which is caught and just ends the connection — fine. |
| 1b | `rtsp_relay.py`: same for go2rtc replies | **Valid (minor)** | `rtsp_relay.py:288`. go2rtc is local and trusted, but a cap is one line. |
| 2 | `_start_dvr()` leaves overlay/watchdog (and RTSP/relay) running on a bind failure | **Valid** | `app.py:317-345`. They aren't leaked forever (`stop()` still stops them), but they keep working (overlay PNG, watchdog `docker exec`) while the banner says the DVR channel is off. |
| 3 | Truncated STAP-A NAL accepted | **Valid** | `rtsp_relay.py:103-107`: a length past the end yields a short slice. Mark `broken` and stop. |
| 4a | Second UDP `SETUP` leaks the old socket | **Valid (minor)** | `rtsp_server.py:356`: `viewer.udp` is overwritten without `close()`. |
| 4b | No cap on concurrent RTSP connections | **Valid (minor)** | `_accept_loop` has no limit. Each connection is a thread + up to 1 MiB buffer. A cap of ~32 matches ONVIF's 16 subscriptions in spirit. |
| 5a | Volume re-applied on every loop repeat | **Skip / decide** | Same call as round 1 (8d): for a security alarm, re-asserting the volume is arguably the point. Leave unless you want manual turn-downs to stick. |
| 5b | Overlapping alarms: early restore race | **Valid (minor)** | `_Playback.sink` is `None` until its thread reaches `audio.py:115`, so `_give_back` from a finishing alarm can restore mute/volume for a moment. Fix: work out the sink in `play()` (it already has `targets`) and pass it to `_Playback` before `start()`. |
| 5c | Laptop speaker always reports `connected` | **Valid (minor)** | `audio.py:238`. If `laptop_speaker` is set but not found, it says connected while playing on the default. Report `not spec` for both outputs; check the main-window banner only uses USB's status (it does: `st["speaker"]`), so no new banner appears unexpectedly — decide whether a mis-named laptop speaker should warn. |
| 6a | Watchdog false positive on a flat/black picture | **Valid (minor)** | `dvr_watchdog.py` compares two 64×36 grey frames; a covered lens gives identical frames. Restarts are rate-limited by `BACKOFF`, so the cost is pointless restarts + a "frozen" warning. Fix: skip the frozen check when the frame's pixel spread is tiny (e.g. max−min < 8), and say "picture is blank" instead. |
| 6b | `pkill -f` substring match | **Skip** | `ere_escape` already escapes it; the producer URL always ends in `#input=…`. Note only. |
| 7a | Schedule UI unreachable | **Valid** | Removed in `897e5e3`; `[schedule]` still drives arming and "Mute until morning". Decide: restore a small Schedule group (on the General or Alarm tab), or document it as config-file-only in the README. |
| 7b | `Ctrl+S` on General does nothing | **Valid (minor)** | General has no `page_paths`, so `save("general")` returns early. Fix: when the visible page has no edits, `Ctrl+S` saves all tabs (`save(None)`). |
| 7c | `pkill -f nmapp.tray` too broad | **Valid (minor)** | `settings.py:428`. Use `python3 -m nmapp.tray` like `install.sh:95`. (Unreaped `Popen` at :403/:425: the restart one is short-lived; harmless zombie until exit — reap with a `GLib.child_watch_add` or just ignore.) |
| 7d | `web.py` `do_POST` doesn't strip `?…` | **Valid (minor)** | `web.py:141`: `POST /api/arm?x=1` → 404. One-line fix. |
| 7e | `OnvifServer.clients` unlocked | **Skip** | `set.add` is atomic under the GIL; worst case a "first request" line logged twice. |
| 7f | `consumer_allowed()` allows public IPs | **Minor / decide** | `onvif.py:819`. Only reachable after DVR auth. Requiring `is_private` is safe for a LAN-only setup. Recommend doing it. |
| 7g | Banner says "on this camera" for the alarm camera | **Valid (minor)** | `window.py:387,396`: when `frigate.camera` is set it checks that camera, but the text implies the one on screen. Say "on camera X". |
| 7h | `PAUSE` returns 200 without pausing | **Skip** | Harmless; DVRs use TEARDOWN. Could return 501 but some clients probe it. |

## README drift (all confirmed)

| Line | Fix |
|---|---|
| 263 | `59 tests` → `102 tests` (or drop the number so it can't go stale) |
| 269 | add `rtsp_server.py`, `rtsp_relay.py`, `dvr_watchdog.py` to the file table |
| 181-182 | DVR alarm routing is now the tickable **Rings on** outputs (Laptop, UGREEN USB, DVR Beep), not a Settings → DVR zone toggle |
| 188 | "go2rtc encodes the stream on the Intel GPU" → libx264 on the CPU (~5% of a core) |
| 85 *(missed by the review)* | Requirements row "DVR channel: an Intel GPU with VAAPI" is stale for the same reason |
| 202-204 | SecuritySpy: RTSP port **8556** (relay, what ONVIF advertises when `dvr.relay` is on), 8554 only without the relay |
| 226 | `[schedule]`: mark as config-file only (or match 7a's decision) |
| Requirements / Troubleshooting | the DVR watchdog runs `docker exec`: the user must be in the `docker` group |

## Implementation order

1. **RTSP hardening** (`rtsp_server.py`, `rtsp_relay.py`) — items 1a, 1b, 3, 4a, 4b.
   - `clen` must be `0 <= clen <= 65536`, else reply 400 and close (server) / raise ValueError (relay).
   - STAP-A: `if i + 2 + n > len(p): self.broken = True; break`.
   - Close the old `viewer.udp` before replacing it.
   - `MAX_CONNECTIONS = 32` in `_accept_loop`: over it, close the new socket and log once.
   - Tests in `tests/test_rtsp_relay.py`: truncated STAP-A → access unit dropped; negative/huge Content-Length → connection closed; repeated UDP SETUP closes the first socket.
2. **`_start_dvr()` cleanup** (`app.py`) — item 2. Extract `_stop_dvr()` (onvif, overlay, watchdog, relay, rtsp; set each to `None`), call it from `stop()` and from both failure branches. Test: bind a port first, start the app, assert overlay/watchdog/rtsp are stopped and `dvr_error` is set.
3. **Small backend fixes** — 5b (sink known before `start()`), 5c, 6a (blank-picture check), 7d (`do_POST` path), 7f (`is_private`). Add a test each where cheap (7d, 7f, 6a).
4. **App fixes** (`nmapp/`) — 7b, 7c, 7g; 7a once you choose restore-or-document.
5. **README** — every row above.
6. Run `python3 -m unittest discover -s tests -t .`; check the DVR channel still plays on the DVR and SecuritySpy.

## Decisions for you
- **5a** volume re-asserted each loop: keep (recommended) or let manual turn-downs stick?
- **7a** Schedule: restore a small UI group, or document as config-file only?
- **7f** limit ONVIF push targets to private addresses? (recommended: yes)
