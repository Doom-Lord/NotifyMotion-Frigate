# SPDX-License-Identifier: GPL-3.0-or-later
"""The control page for a phone on the home Wi-Fi: arm / disarm, mute, stop the sound, test the speaker,
health and the latest alarms with Frigate's thumbnails. HTTP Basic auth (web.username / web.password);
actions are POSTs with a JSON body, which a page on another site cannot send without the browser asking first."""
from __future__ import annotations

import base64
import hmac
import json
import logging
import os
import re
import secrets
import signal
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .audio import default_sink, list_sinks
from .config import SOUNDS, SPEAKERS, parse, save, to_dict

log = logging.getLogger("notifymotion.web")

EVENT_ID = re.compile(r"^[A-Za-z0-9.\-]{1,64}$")
MUTES = {"15": 15, "60": 60, "rearm": None, "morning": "morning"}


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Handler(BaseHTTPRequestHandler):
    server_version = "NotifyMotion"
    protocol_version = "HTTP/1.1"

    @property
    def app(self):
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, fmt, *args):  # no access log in the journal (and never the Authorization header)
        log.debug("%s %s", self.address_string(), fmt % args)

    def _authorized(self) -> bool:
        cfg = self.app.cfg.web
        want = f"{cfg.username}:{cfg.password}".encode()
        got = self.headers.get("Authorization", "")
        ok = False
        if got.startswith("Basic "):
            try:
                ok = hmac.compare_digest(base64.b64decode(got[6:], validate=True), want)
            except ValueError:
                ok = False
        if not ok:
            if got:
                log.warning("wrong control-page password from %s", self.client_address[0])
                time.sleep(1.0)
            self._send(401, b"Sign in to NotifyMotion.", "text/plain; charset=utf-8",
                       {"WWW-Authenticate": 'Basic realm="NotifyMotion", charset="UTF-8"'})
        return ok

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, data, code: int = 200) -> None:
        self._send(code, json.dumps(data).encode(), "application/json")

    def do_GET(self):
        if not self._authorized():
            return
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send(200, PAGE.encode(), "text/html; charset=utf-8",
                       {"Content-Security-Policy": "default-src 'self'; img-src 'self'; style-src 'unsafe-inline'; "
                                                   "script-src 'unsafe-inline'; frame-ancestors 'none'"})
        elif path == "/api/status":
            st = self.app.status()
            if not st["frigate_ui"]:
                host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
                st["frigate_ui"] = f"https://{host}:8971" if host else ""
            self._json(st)
        elif path == "/api/config":
            self._json(to_dict(self.app.cfg))
        elif path == "/api/history":
            self._json(self.app.history_all())
        elif path == "/api/speakers":
            p = self.app.player
            usb = p.target_for("usb")
            self._json({"sinks": list_sinks(), "default": default_sink(), "configured": self.app.cfg.audio.speaker,
                        "resolved": usb or None, "laptop": p.laptop_target()})
        elif m := re.fullmatch(r"/api/(thumb|snapshot)/([^/]+)", path):
            self._frigate_image(m.group(1), m.group(2))
        else:
            self._send(404, b"Not found", "text/plain")

    def _frigate_image(self, what: str, event_id: str) -> None:
        if not EVENT_ID.match(event_id):
            self._send(404, b"Not found", "text/plain")
            return
        name = "thumbnail.jpg" if what == "thumb" else "snapshot.jpg?bbox=1"
        url = f"{self.app.cfg.frigate.api_url}/api/events/{event_id}/{name}"
        try:
            with urllib.request.urlopen(url, timeout=8) as r:
                data = r.read(8_000_000)
                ctype = r.headers.get("Content-Type", "image/jpeg")
        except (OSError, urllib.error.URLError):
            self._send(404, b"No picture", "text/plain")
            return
        if not ctype.startswith("image/"):
            self._send(404, b"No picture", "text/plain")
            return
        self._send(200, data, ctype, {"Cache-Control": "private, max-age=86400"})

    def do_POST(self):
        if not self._authorized():
            return
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            self._json({"error": "JSON only"}, 415)
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}") if 0 <= n <= 65536 else None
        except ValueError:
            body = None
        if not isinstance(body, dict):
            self._json({"error": "bad request"}, 400)
            return
        app, path = self.app, self.path.split("?", 1)[0]
        if path == "/api/arm":
            app.set_armed(bool(body.get("on")))
        elif path == "/api/mute":
            key = str(body.get("for", ""))
            if key not in MUTES:
                self._json({"error": "for must be 15, 60, morning or rearm"}, 400)
                return
            if key == "morning":
                app.mute_until_morning()
            else:
                app.mute(MUTES[key])
        elif path == "/api/unmute":
            app.unmute()
        elif path == "/api/stop":
            app.stop_sound()
        elif path == "/api/dvr/test":
            err = app.dvr_test()
            if err:
                self._json({"error": err}, 409)
                return
        elif path == "/api/config":
            self._save_config(body)
            return
        elif path == "/api/test" and "sound" in body:
            vol = body.get("volume", 0.8)
            if body.get("sound") not in SOUNDS or not isinstance(vol, (int, float)) or not 0 <= vol <= 1:
                self._json({"error": "bad sound or volume"}, 400)
                return
            outputs = body.get("outputs", ["usb"])
            if not isinstance(outputs, list) or not all(o in SPEAKERS for o in outputs):
                self._json({"error": "outputs must be a list of laptop / usb"}, 400)
                return
            app.test_custom(body["sound"], float(vol), outputs)
        elif path == "/api/test":
            src = body.get("source")
            if src not in ("zone", "line", "offline"):
                self._json({"error": "source must be zone, line or offline"}, 400)
                return
            app.test_sound(src)
        else:
            self._json({"error": "not found"}, 404)
            return
        self._json(app.status())


    def _save_config(self, body: dict) -> None:
        warnings: list[str] = []
        new = parse(body, warnings)
        if new.web.enabled and not new.web.password:
            self._json({"error": "The control page needs a password."}, 400)
            return
        if new.dvr.enabled and not new.dvr.password:
            new.dvr.password = secrets.token_urlsafe(9)  # a DVR takes any password; the app shows it
        if new.dvr.enabled and new.web.enabled and new.dvr.port == new.web.port:
            self._json({"error": f"The DVR port can't be the control page's port ({new.web.port})."}, 400)
            return
        if new.dvr.enabled and new.dvr.relay and new.dvr.relay_port in (
                new.dvr.port, new.dvr.rtsp_port, new.web.port if new.web.enabled else None):
            self._json({"error": f"The DVR's RTSP port ({new.dvr.relay_port}) is already used by another part."}, 400)
            return
        try:
            save(new, self.app.cfg.path)
        except (OSError, ValueError, TypeError) as e:
            self._json({"error": f"Could not save the settings: {e}"}, 500)
            return
        restart = self.app.apply_config(new)
        if restart:  # systemd starts it again (Restart=always); scheduled before the reply goes out
            threading.Timer(0.5, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
        self._json({"ok": True, "warnings": warnings, "restart": restart,
                    "started": self.app.started_at.isoformat(timespec="microseconds")})  # to see the restart end


def serve(app) -> _Server:
    cfg = app.cfg.web
    srv = _Server((cfg.listen, cfg.port), Handler)
    srv.app = app  # type: ignore[attr-defined]
    threading.Thread(target=srv.serve_forever, name="web", daemon=True).start()
    log.info("control page on http://%s:%d", cfg.listen, cfg.port)
    return srv


PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#111418">
<title>NotifyMotion</title>
<style>
:root{color-scheme:dark;--bg:#111418;--card:#1a1f26;--line:#2a313b;--text:#e8ecf1;--dim:#8d97a5;
--green:#2fb36d;--red:#e5484d;--amber:#e9a23b;--blue:#3e8ef7}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:16px/1.4 system-ui,sans-serif}
main{max-width:560px;margin:0 auto;padding:16px 14px 40px}
h1{font-size:15px;color:var(--dim);font-weight:600;margin:0 0 10px;display:flex;justify-content:space-between}
h1 a{color:var(--blue);text-decoration:none}
.state{border-radius:14px;padding:18px;text-align:center;margin-bottom:12px;background:var(--card);border:1px solid var(--line)}
.state b{display:block;font-size:30px;letter-spacing:.04em}.state span{color:var(--dim);font-size:14px}
.state.armed b{color:var(--green)}.state.disarmed b{color:var(--dim)}.state.muted b{color:var(--amber)}
button{font:inherit;border:0;border-radius:12px;padding:14px 10px;background:var(--card);color:var(--text);
border:1px solid var(--line);width:100%;cursor:pointer}button:active{transform:scale(.98)}
.stop{background:var(--red);border-color:var(--red);font-size:22px;font-weight:700;padding:20px;margin-bottom:12px;display:none}
.stop.on{display:block;animation:p 1s infinite alternate}@keyframes p{to{opacity:.75}}
.row{display:grid;grid-template-columns:repeat(auto-fit,minmax(0,1fr));gap:8px;margin-bottom:8px}
.primary{background:var(--green);border-color:var(--green);font-weight:700}.primary.dis{background:#3a414c;border-color:#3a414c}
section{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:12px 14px;margin-top:12px}
section h2{font-size:13px;color:var(--dim);margin:0 0 8px;text-transform:uppercase;letter-spacing:.06em}
.kv{display:flex;justify-content:space-between;padding:5px 0;border-top:1px solid var(--line);font-size:15px}
.kv:first-of-type{border-top:0}.ok{color:var(--green)}.bad{color:var(--red)}.warn{color:var(--amber)}
.ev{display:flex;gap:10px;align-items:center;padding:8px 0;border-top:1px solid var(--line)}.ev:first-of-type{border-top:0}
.ev img{width:84px;height:56px;object-fit:cover;border-radius:8px;background:#000;flex:none}
.ev .ph{width:84px;height:56px;border-radius:8px;background:#0b0e12;flex:none;display:grid;place-items:center;color:var(--dim);font-size:12px}
.ev div{min-width:0}.ev small{color:var(--dim);display:block}.err{color:var(--red);min-height:1.2em;font-size:14px;margin-top:8px}
</style></head><body><main>
<h1><span>NotifyMotion</span><a id="fr" href="#" target="_blank" rel="noopener">Frigate ↗</a></h1>
<button class="stop" id="stop" onclick="post('/api/stop')">■ STOP SOUND</button>
<div class="state" id="state"><b>…</b><span>connecting</span></div>
<div class="row"><button class="primary" id="arm" onclick="post('/api/arm',{on:!S.armed})">…</button></div>
<div class="row"><button onclick="post('/api/mute',{for:'15'})">Mute 15 min</button>
<button onclick="post('/api/mute',{for:'60'})">Mute 1 h</button></div>
<div class="row"><button onclick="post('/api/mute',{for:'morning'})">Mute until morning</button>
<button onclick="post('/api/mute',{for:'rearm'})">Mute until armed</button></div>
<div class="row" id="unmuteRow" style="display:none"><button onclick="post('/api/unmute')">Unmute</button></div>
<div class="err" id="err"></div>
<section><h2>Health</h2><div id="health"></div></section>
<section><h2>Test the sounds</h2><div class="row">
<button onclick="post('/api/test',{source:'zone'})">Zone sound</button>
<button onclick="post('/api/test',{source:'line'})">Line sound</button>
<button onclick="post('/api/test',{source:'offline'})">Offline sound</button></div></section>
<section><h2>Latest alarms</h2><div id="hist"></div></section>
</main><script>
let S={};const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const DIR={a_to_b:'A → B',b_to_a:'B → A'};
const RES={'played':'alarm played','disarmed':'disarmed: silent','muted':'muted: silent','already playing':'already ringing','another zone is playing':'another alarm ringing','DVR only':'DVR beep only','no speaker':'nothing ticked'};
const OUT={laptop:'Laptop',usb:'UGREEN',dvr:'DVR'};const outs=o=>(o||[]).map(x=>OUT[x]).join(' + ')||'nothing';
function when(t){const d=new Date(t),n=new Date();const hm=d.toLocaleTimeString([], {hour:'2-digit',minute:'2-digit'});
return d.toDateString()===n.toDateString()?hm:d.toLocaleDateString([], {day:'numeric',month:'short'})+' '+hm}
function kv(k,v,c){return `<div class="kv"><span>${esc(k)}</span><span class="${c||''}">${esc(v)}</span></div>`}
function render(s){S=s;const st=$('state');
 if(!s.armed){st.className='state disarmed';st.innerHTML='<b>DISARMED</b><span>Detection keeps running, no sound</span>'}
 else if(s.muted){st.className='state muted';st.innerHTML='<b>MUTED</b><span>'+(s.mute_until_rearmed?'until you arm again':'until '+esc(when(s.mute_until)))+'</span>'}
 else{st.className='state armed';st.innerHTML='<b>ARMED</b><span>'+esc([s.zone.enabled?'zone '+s.zone.name+' → '+outs(s.zone.outputs):'',s.line.enabled?'line → '+outs(s.line.outputs):''].filter(Boolean).join(' · '))+'</span>'}
 $('arm').textContent=s.armed?'Disarm':'Arm';$('arm').className='primary'+(s.armed?' dis':'');
 $('unmuteRow').style.display=s.muted?'grid':'none';$('stop').className='stop'+(s.playing.length?' on':'');
 $('fr').href=s.frigate_ui||'#';
 const c=s.camera,sp=s.speaker,lp=(s.outputs||{}).laptop;let h='';
 h+=kv('Camera '+c.name,c.online===false?'offline':c.online?(c.fps!=null?c.fps.toFixed(1)+' fps':'online'):'checking…',c.online===false?'bad':c.online?'ok':'');
 if(c.error&&c.online!==false)h+=kv('',c.error,'warn');
 h+=kv('Frigate',s.frigate===false?'offline':s.frigate?'online':'—',s.frigate===false?'bad':s.frigate?'ok':'');
 h+=kv('Event link (MQTT)',s.mqtt?'connected':'disconnected',s.mqtt?'ok':'bad');
 h+=kv('UGREEN USB',sp.connected?sp.name:'UNPLUGGED → '+sp.name,sp.connected?'ok':'bad');
 if(lp)h+=kv('Laptop speakers',lp.connected?lp.name:'NOT FOUND → '+lp.name,lp.connected?'ok':'warn');
 const d=s.dvr||{};
 if(d.enabled)h+=kv('DVR channel',d.warning?'problem':d.subscribers+(d.subscribers===1?' DVR':' DVRs')+' subscribed',d.warning?'bad':'ok');
 if(d.warning)h+=kv('',d.warning,'warn');
 if(s.schedule.enabled)h+=kv('Schedule','arms '+s.schedule.arm_at+', disarms '+s.schedule.disarm_at);
 $('health').innerHTML=h;
 $('hist').innerHTML=s.history.length?s.history.map(e=>{
  if(e.source==='camera')return `<div class="ev"><span class="ph">camera</span><div>${esc(e.result)}<small>${esc(when(e.time))}</small></div></div>`;
  const what=e.source==='zone'?`${esc(e.label)} in ${esc(s.zone.name)}`:`${esc(e.label)} crossed ${esc(DIR[e.direction]||'')}`;
  const img=e.event_id?`<a href="/api/snapshot/${encodeURIComponent(e.event_id)}" target="_blank"><img loading="lazy" src="/api/thumb/${encodeURIComponent(e.event_id)}" alt=""></a>`:'<span class="ph"></span>';
  return `<div class="ev">${img}<div>${what} · ${Math.round(e.score*100)}%<small>${esc(when(e.time))} · ${esc(RES[e.result]||e.result)}${e.speaker?' on '+esc(e.speaker):''}${e.dvr?' · DVR: '+esc(e.dvr):''}</small></div></div>`}).join(''):'<small style="color:var(--dim)">None yet</small>';
}
async function post(p,b){try{const r=await fetch(p,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b||{})});
 if(!r.ok)throw new Error((await r.json()).error||r.status);render(await r.json());$('err').textContent=''}catch(e){$('err').textContent='Failed: '+e.message}}
async function poll(){try{const r=await fetch('/api/status');if(r.ok){render(await r.json());$('err').textContent=''}}
 catch(e){$('err').textContent='NotifyMotion is not answering'}}
poll();setInterval(poll,2000);
</script></body></html>
"""
