# Plan: acting on "Review by Someone.md"

Every claim was checked against the code on 2026-12-19. Verdicts:
**Valid** = real bug, fix it · **Minor** = true but low impact · **Skip** = intentional or not worth it.

## Verdicts

| # | Claim | Verdict | Notes |
|---|-------|---------|-------|
| 1 | A false positive keeps the zone "occupied" | **Valid** | `rules.py:118` returns before `occupants.pop(eid)`. `LineRule` has the same early return but holds no occupancy, so it's fine. |
| 2 | The DVR result isn't saved to disk | **Valid** | `_remember` writes `"dvr": "sent"`. `done()` only changes the in-memory copy (`app.py:275`). |
| 3 | Config reload wipes cooldowns and uses the stale polygon | **Valid** | `apply_config` always rebuilds `Rules` and reuses the old `zone_shape` (`app.py:358-360`). |
| 4 | `"hikvision"` fallback when watching all cameras | **Valid** | `app.py:257`, `dvr_overlay.py:75`. `_fetch_zone_shape` already does it right (`app.py:182`). |
| 5 | ONVIF `Content-Length` / `MessageLimit` parsing | **Valid** | A bad header raises an uncaught ValueError. A negative value makes `rfile.read(-1)` block until the client closes. A bad `MessageLimit` gets HTTP 500 instead of a 400 fault. |
| 6a | Clicking Save in the close dialog doesn't close the window | **Valid** | `settings.py:171`. |
| 6b | Fixed 3.5 s wait after a restart | **Valid (minor)** | The reload fails with a toast if systemd is slow. |
| 6c | Library filters twice on reload | **Valid (minor)** | `set_model` + `set_selected` both fire `notify::selected`, then `apply_filter()` runs again: up to 3 renders. |
| 6d | Tray dedup key can collide | **Valid (edge case)** | If a new entry has the same `time+event_id` as `_seen` (zone and line hit by one event in the same second), it's never announced. |
| 6e | Drawing save can leave Frigate and NotifyMotion out of sync | **Valid (minor)** | `window.py:478`: there's no rollback if `save_config` fails after `set_zones`. |
| 7 | Tests write the real overlay PNG | **Valid, confirmed** | `tests/test_app.py:145` (`DvrChannelTests`) doesn't redirect `overlay_file`. Running the suite just now overwrote `~/frigate/config/notifymotion/dvr_overlay.png`. ResourceWarnings reproduced. |
| 8a | `subs` accessed without the lock | **Minor** | `dict.get` is atomic under the GIL. Only the `s.expires` writes race the reaper, and that's harmless. Take the lock anyway, it's cheap. |
| 8b | `fault()` doesn't escape `reason` | **Minor** | Today's reasons are constants or `\w+` op names. Escape anyway as defence in depth. |
| 8c | Sink list compared instead of set | **Minor** | `retarget()` already does nothing when the target is unchanged, so the only effect is wasted work. One-line fix. |
| 8d | Volume reset on every loop | **Skip / decide** | For a security alarm, putting the volume back each loop is arguably the point. Keep the unmute on every loop. Only change the volume reset if you want manual turn-downs to stick. |
| 8e | Global logger handler during config save | **Valid (minor)** | Warnings from other threads can show up in the save response. |
| S1 | Plaintext HTTP, static nonce | **Skip** | This is a LAN design choice. Add a "don't port-forward" note to the README. |
| S2 | Subscribe callback URL isn't restricted | **Minor** | It needs DVR credentials first (`onvif.py:492`). Limiting it to the requester's IP is easy. |
| S3 | `sleep(1)` on a wrong password | **Skip** | Fine on a home LAN. |
| S4 | No limit on MQTT packet length | **Minor** | The broker is trusted. A limit (for example 1 MiB) is still cheap. |
| F* | Feature ideas | Optional | Worth doing: DVR and overlay errors in the main banner, tray, and phone page. Mute until morning is nice to have. |

## Implementation order

### Phase 1: correctness (backend)
1. **rules.py**: on `false_positive`, run `self.occupants.pop(eid, None)` and `self._refresh(kind, now)` before returning. Test: an object enters, is marked false positive, and the cooldown clears after `rearm_after_empty_seconds`.
2. **app.py, DVR result saved**: in `done()`, after updating `entry`, append a small update record (`{"update": event key, "dvr": text}`) to `history.jsonl`, or rewrite the file. Simplest: give each entry a monotonic `id` (this also fixes 6d), and on load apply `{"id": n, "dvr": ...}` patch lines to the matching entry. Test: restart the App from the same state dir and see the final DVR text.
3. **app.py, `apply_config`**:
   - Rebuild `Rules` only when `zone`, `line` or `frigate.camera` changed. Otherwise swap the config in and keep the existing state.
   - When the camera or zone name/rule changed, set the shape to `([], 0, 0)` (fall back to Frigate's feet test) until `_fetch_zone_shape` returns, instead of reusing the old polygon.
   - Tests: a volume-only change keeps the cooldown. A zone rename doesn't use the old polygon.
4. **Camera fallback**: add `App._camera_name(cams=None)`, which returns the configured camera, or the only camera Frigate has, or None. Use it in `_dvr_snapshot` (needs a cached camera list, filled in by `_fetch_zone_shape` or `_check_camera` from `/api/stats`) and in `DvrOverlay._fetch_zones` (same logic as `app.py:182`). Remove `"hikvision"`.
5. **onvif.py**:
   - `do_POST`: parse `Content-Length` in try/except. Answer 400 and close the connection when it's invalid or `< 0`.
   - `op_PullMessages`: wrap `int(MessageLimit)` and raise `_Fault("Invalid MessageLimit", "ter:InvalidArgVal")`. Clamp it to `1..MAX`.
   - `fault()`: `_xml(reason)`.
   - `_sub`, `op_PullMessages`, `op_Renew`: read `subs` and set `expires` under `self.events.cond`.
   - `op_Subscribe`: accept the consumer host only if it equals the requesting `ip` (needs the `ip` kwarg, which `_dispatch` already passes). Test this against the real Hikvision first; some DVRs announce another NIC's address. If it does, fall back to "not loopback".
   - Tests for each.

### Phase 2: tests (do this early, since it touches live files)
6. `tests/test_app.py` `DvrChannelTests.setUp`: set `cfg.dvr.overlay_file` to a path in `self.tmp`. Also check the other test classes that build `App` with DVR enabled.
7. `tests/test_onvif.py`: close the `HTTPError` objects (`with e:` / `e.close()`) and the sockets/connections in tearDown. Run with `-W error::ResourceWarning` to confirm.

### Phase 3: desktop app (nmapp)
8. `settings.py`, Save in the close dialog: save with a done-callback that closes the window. Add an `on_saved` parameter to `save()`, or set a `_close_after_save` flag that `done()` checks. Don't close on error.
9. `settings.py`, restart wait: replace the 3.5 s timer with polling `api.status()` every 0.5 s (up to about 20 s), then call `config_changed()`. Show "service didn't come back" only after the timeout.
10. `library.py`: block the handler (`handler_block`) while swapping the model and restoring the selection, then call `apply_filter()` once.
11. `tray.py`: key on the new entry `id` from step 2. Fall back to `time+event_id+source+result` for old entries without an id.
12. `window.py` drawing save: call `save_config` first, then `set_zones`. If `set_zones` fails, save the previous config back. Or the reverse with a Frigate rollback. Either way, report the failure clearly.

### Phase 4: small cleanups
13. `audio.py:175`: compare sets of names.
14. `config.parse()`: return `(cfg, warnings)`, or take a `warnings: list` argument, instead of capturing through the logger. Update `web.py` and its callers.
15. `mqtt.py`: reject packets larger than 1 MiB with a `ProtocolError`.
16. README: a short "security" note (LAN only, never port-forward 8080/8090).

### Phase 5: optional features
17. Show `dvr.error`, `overlay_error` and `delivery_problems()` in the main window banner, tray tooltip and phone page Health section, plus the `dvr` result column in the Library detail rows.
18. "Mute until morning" on the tray and phone page (uses the existing snooze, until `schedule.disarm_at` or 07:00).

### Not doing
- 8d volume reset per loop (intentional). S1 plaintext/nonce and S3 auth sleep (LAN design).

## Verification
- `python3 -W error::ResourceWarning -m unittest discover -s tests -t .` passes, and the mtime of `~/frigate/config/notifymotion/dvr_overlay.png` stays the same.
- Manual: restart the service mid-alarm and check that the Library shows the final DVR result. Change the volume during a cooldown and check that no second alarm fires.
