# -*- coding: utf-8 -*-
"""Streamlit component bridge for the full Dropdex Cloud application."""
from __future__ import annotations

import base64
import csv
import io
import json
import logging
import re
import urllib.parse
from pathlib import Path
from typing import Any

import streamlit as st
import streamlit.components.v1 as components

import dropdex_cloud_core as core
import dropdex_cloud_store as cloud_store
import maintenance

_COMPONENT_DIR = Path(__file__).resolve().parent / "dropdex_component"
_dropdex_component = components.declare_component("dropdex_full_cloud_ui", path=str(_COMPONENT_DIR))
_HTML_CACHE: str | None = None
_HTML_CACHE_USER_VERSION = ""
_PROCESSED_REQUESTS_KEY = "_dropdex_cloud_processed_ids"
_RESPONSES_KEY = "_dropdex_cloud_responses"


def _download(filename: str, content_type: str, raw: bytes) -> dict[str, Any]:
    return {
        "__download": True,
        "filename": filename,
        "content_type": content_type,
        "base64": base64.b64encode(raw).decode("ascii"),
    }


def _build_html(user: dict[str, Any]) -> str:
    global _HTML_CACHE, _HTML_CACHE_USER_VERSION
    user_version = "|".join(str(value or "") for value in (
        user.get("twitch_id") or user.get("id") or "",
        user.get("twitch_username") or "",
        bool(user.get("is_admin")), bool(user.get("is_supporter")),
        bool(user.get("is_approved")), bool(user.get("is_banned")),
        user.get("profile_image_url") or "",
    ))
    if _HTML_CACHE is not None and _HTML_CACHE_USER_VERSION == user_version:
        return _HTML_CACHE

    html = core.build_html()
    # Abfangen eines fehlerhaften älteren HTML-Caches mit einer Klammer am Ende der JS-Deklaration.
    html = html.replace("deckCatalogOfficialTotal=0);", "deckCatalogOfficialTotal=0;")
    # Das umgebettete UI vertraut dem bereits serverseitig geprüften Streamlit-Konto.
    # Ein zweites Login-Overlay mit eigener API-Anfrage könnte bei langsamer Queue die
    # ganze Oberfläche verdecken; Rollen und Freigabe kommen daher direkt vom Server.
    server_user = {
        "id": user.get("id"),
        "twitch_id": user.get("twitch_id"),
        "twitch_username": user.get("twitch_username") or "",
        "profile_image_url": user.get("profile_image_url") or "",
        "is_admin": bool(user.get("is_admin")),
        "is_supporter": bool(user.get("is_supporter")),
        "is_approved": bool(user.get("is_approved")),
        "is_banned": bool(user.get("is_banned")),
    }
    server_user_json = json.dumps(server_user, ensure_ascii=True).replace("<", "\\\\u003c").replace(">", "\\\\u003e").replace("&", "\\\\u0026")
    auth_call = "\n window.refreshDropdexAuth(false);\n"
    auth_bootstrap = (
        "const __dropdexServerAuthBootstrap = " + server_user_json + ";"
        "window.__dropdexAuthReady = true;"
        "window.__dropdexAuthApproved = true;"
        "window.__dropdexCurrentUser = __dropdexServerAuthBootstrap;"
        "window.__dropdexIsAdmin = !!__dropdexServerAuthBootstrap.is_admin;"
        "window.__dropdexIsModerator = !!(__dropdexServerAuthBootstrap.is_admin || __dropdexServerAuthBootstrap.is_supporter);"
        "gate.hidden = true;"
        "login.hidden = true;"
        "retry.hidden = true;"
        "logout.hidden = false;"
        "userBox.hidden = false;"
        "userBox.innerHTML = (__dropdexServerAuthBootstrap.profile_image_url ? '<img src=\\'' + esc(__dropdexServerAuthBootstrap.profile_image_url) + '\\'>' : '<span style=\\\"font-size:30px\\\">👤</span>') + '<b>' + esc(__dropdexServerAuthBootstrap.twitch_username || 'Twitch-Nutzer') + '</b>';"
        "const adminTabs = ['account-access','admin-users','admin-monitor','admin-backup'];"
        "for (const tab of adminTabs) { const b = document.querySelector('.nav button[data-tab=\\\"' + tab + '\\\"]'); if (b) b.style.display = (tab === 'account-access' ? window.__dropdexIsModerator : window.__dropdexIsAdmin) ? '' : 'none'; }"
        "const adminLabel = $('adminNavLabel'); if (adminLabel) adminLabel.style.display = (window.__dropdexIsAdmin || window.__dropdexIsModerator) ? '' : 'none';"
        "const supportLabel = $('supportNavLabel'); if (supportLabel) supportLabel.style.display = '';"
        "['supportDiagnosticsLogPanel','supportDiagnosticsTicketsPanel','supportDiagnosticsRefresh','supportDiagnosticsExport'].forEach(function(id) { const el = $(id); if (el) el.style.display = window.__dropdexIsModerator ? '' : 'none'; });"
        "const mass = $('massRevokePanel'); if (mass) mass.style.display = window.__dropdexIsAdmin ? '' : 'none';"
        "const topActions = document.querySelector('.top .actions');"
        "if (topActions && !$('ddxAccountChip')) { const chip = document.createElement('span'); chip.id = 'ddxAccountChip'; chip.className = 'ddx-account-chip'; chip.textContent = (__dropdexServerAuthBootstrap.is_admin ? '🛡️ Admin' : (__dropdexServerAuthBootstrap.is_supporter ? '🧡 Support' : '👤 ' + (__dropdexServerAuthBootstrap.twitch_username || 'Konto'))); const b = document.createElement('button'); b.textContent = 'Abmelden'; b.addEventListener('click', function() { logout.click(); }); chip.appendChild(b); topActions.appendChild(chip); }"
        "if (new URLSearchParams(location.search).has('auth')) history.replaceState({}, '', location.pathname);"
        "window.refreshDropdexAuth = async function() { return true; };"
    )
    if auth_call not in html:
        raise RuntimeError("Das eingebettete doppelte Login-Gate wurde nicht gefunden.")
    html = html.replace(auth_call, "\n" + auth_bootstrap + "\n", 1)

    # Epischer Aufbau der Dropdex-Oberfläche direkt nach erfolgreichem Login.
    # Der Cloud-UI-Renderer wird erst nach dem serverseitig bestätigten Twitch-Login
    # aufgerufen; die Animation kann daher niemals das Login-Gate ersetzen.
    arrival_style = r"""
<style id="ddx-login-arrival-v1">
html.ddx-entering,html.ddx-entering body{overflow:hidden!important}
html.ddx-entering .app{opacity:0;transform:translateY(28px) scale(.975);filter:blur(12px);animation:ddxEmergencyAppReveal .7s ease 6.8s forwards}
#ddx-launch{position:fixed;inset:0;z-index:2147483000;display:grid;place-items:center;overflow:hidden;background:radial-gradient(ellipse at 50% 42%,#25245b 0%,#11172d 38%,#070b15 76%);color:#f5f7ff;opacity:1;transform:scale(1);transition:opacity .85s ease,transform .85s cubic-bezier(.2,.8,.2,1),filter .85s ease;animation:ddxLaunchFailsafe 8s ease forwards;font-family:Segoe UI,Inter,Arial,sans-serif}
#ddx-launch:before{content:"";position:absolute;inset:-40%;background:repeating-linear-gradient(90deg,transparent 0 59px,#9ca8ff0b 60px),repeating-linear-gradient(0deg,transparent 0 59px,#9ca8ff0b 60px);transform:perspective(500px) rotateX(62deg) scale(1.8);transform-origin:50% 70%;animation:ddxGridRise 7s linear infinite}
#ddx-launch:after{content:"";position:absolute;inset:0;pointer-events:none;background:radial-gradient(ellipse at center,transparent 28%,#030610b9 100%)}
#ddx-launch.ddx-out{opacity:0;transform:scale(1.045);filter:blur(12px);pointer-events:none;animation:none}
.ddx-skip{position:absolute;z-index:5;right:26px;top:24px;border:1px solid #ffffff36;border-radius:999px;background:#ffffff0b;color:#dce4ff;padding:9px 16px;font-size:12px;letter-spacing:.08em;text-transform:uppercase;backdrop-filter:blur(12px);cursor:pointer}
.ddx-skip:hover{background:#ffffff1a;border-color:#a99bff}
.ddx-starfield{position:absolute;inset:0;overflow:hidden}
.ddx-starfield i{position:absolute;width:3px;height:3px;border-radius:50%;background:#d9e3ff;box-shadow:0 0 12px 3px #8e9dff99;animation:ddxStarDrift var(--dur,5s) ease-in-out infinite;animation-delay:var(--delay,0s);opacity:0}
.ddx-orbit{position:absolute;width:min(66vw,650px);aspect-ratio:1;border:1px solid #9a8cff27;border-radius:50%;box-shadow:inset 0 0 70px #6457ff12,0 0 70px #7469ff12;animation:ddxOrbit 24s linear infinite}
.ddx-orbit:before,.ddx-orbit:after{content:"";position:absolute;inset:9%;border:1px dashed #9c92ff30;border-radius:50%}
.ddx-orbit:after{inset:20%;border-style:solid;border-color:#64e4e01d;animation:ddxOrbit 16s linear infinite reverse}
.ddx-launch-content{position:relative;z-index:2;display:flex;flex-direction:column;align-items:center;text-align:center;padding:32px 22px;width:min(760px,94vw)}
.ddx-card-stage{position:relative;width:210px;height:170px;margin-bottom:8px;perspective:900px}
.ddx-float-card{position:absolute;left:50%;top:50%;width:92px;height:128px;margin:-64px 0 0 -46px;border:1px solid #ffffff78;border-radius:14px;background:linear-gradient(145deg,#42447e,#181e39 64%,#11172c);box-shadow:0 18px 55px #03051099,inset 0 0 28px #b4aaff20;display:grid;place-items:center;font-size:39px;transform-style:preserve-3d;animation:ddxCardsAssemble 2.2s cubic-bezier(.2,.8,.2,1) both}
.ddx-float-card:nth-child(1){--rot:-22deg;--x:-77px;--y:5px;animation-delay:.05s}
.ddx-float-card:nth-child(2){--rot:-10deg;--x:-40px;--y:-8px;animation-delay:.16s}
.ddx-float-card:nth-child(3){--rot:0deg;--x:0px;--y:-18px;animation-delay:.27s;border-color:#e4c879;background:linear-gradient(145deg,#79613b,#24213b 70%,#15182b);box-shadow:0 0 38px #f1c56c36,0 18px 55px #03051099}
.ddx-float-card:nth-child(4){--rot:11deg;--x:40px;--y:-8px;animation-delay:.38s}
.ddx-float-card:nth-child(5){--rot:23deg;--x:77px;--y:5px;animation-delay:.49s}
.ddx-emblem{position:absolute;left:50%;top:50%;width:62px;height:62px;margin:-31px;border-radius:20px;display:grid;place-items:center;font-size:31px;background:linear-gradient(135deg,#9c8cff,#4e43a9);box-shadow:0 0 42px #9687ff9c,0 12px 34px #060817aa;animation:ddxEmblemPulse 2.2s ease-in-out infinite alternate}
.ddx-launch-kicker{color:#a7a5ff;font-size:11px;font-weight:800;letter-spacing:.34em;text-transform:uppercase;margin-top:8px}
.ddx-launch-title{margin:13px 0 5px;font-weight:900;line-height:.98;letter-spacing:-.055em;font-size:clamp(38px,7vw,72px);text-shadow:0 8px 45px #9b8cff40}
.ddx-launch-title span{display:block;background:linear-gradient(95deg,#fff 8%,#c2bbff 38%,#68e7de 70%,#fff 94%);background-size:220% auto;color:transparent;background-clip:text;-webkit-background-clip:text;animation:ddxTitleShine 3.2s linear infinite}
.ddx-launch-sub{color:#aeb9d5;font-size:14px;letter-spacing:.04em;margin:12px 0 26px}
.ddx-progress-shell{width:min(390px,78vw);height:5px;border-radius:99px;background:#ffffff18;overflow:hidden;box-shadow:0 0 18px #8274ff22}
.ddx-progress-fill{height:100%;width:0;border-radius:inherit;background:linear-gradient(90deg,#7668ff,#52d9d0,#f1d08a);box-shadow:0 0 18px #9a8cff;transition:width .12s linear}
.ddx-progress-label{display:flex;justify-content:space-between;gap:14px;width:min(390px,78vw);margin-top:12px;color:#95a2c2;font-size:11px;letter-spacing:.06em}
.ddx-progress-label b{color:#e4e9ff;font-weight:700}
.ddx-phases{display:flex;align-items:center;justify-content:center;gap:9px;margin-top:26px;flex-wrap:wrap}
.ddx-phase{display:flex;align-items:center;gap:7px;color:#667390;font-size:10px;letter-spacing:.07em;text-transform:uppercase;transition:color .3s ease}
.ddx-phase i{width:7px;height:7px;border-radius:50%;background:#3a4562;box-shadow:0 0 0 4px #ffffff08}
.ddx-phase.active{color:#d9dcff}.ddx-phase.active i{background:#71e1d7;box-shadow:0 0 12px #71e1d7}
.ddx-phase.done{color:#9eadd0}.ddx-phase.done i{background:#a18fff;box-shadow:0 0 10px #a18fff}
.ddx-phase-line{width:22px;height:1px;background:#53608066}
.ddx-build-in{animation:ddxPanelBuild .8s cubic-bezier(.16,.84,.24,1) both;animation-delay:var(--ddx-delay,0ms)}
.ddx-build-side{animation:ddxSideBuild .9s cubic-bezier(.16,.84,.24,1) both}
@keyframes ddxGridRise{from{background-position:0 0,0 0}to{background-position:0 420px,420px 0}}
@keyframes ddxOrbit{to{transform:rotate(360deg)}}
@keyframes ddxStarDrift{0%,100%{opacity:0;transform:translate3d(0,12px,0) scale(.6)}50%{opacity:.9;transform:translate3d(10px,-20px,0) scale(1.2)}}
@keyframes ddxCardsAssemble{0%{opacity:0;transform:translate3d(calc(var(--x)*2),calc(var(--y) + 100px),-240px) rotateY(80deg) rotateZ(var(--rot)) scale(.5)}65%{opacity:1}100%{opacity:1;transform:translate3d(var(--x),var(--y),0) rotateY(0) rotateZ(var(--rot)) scale(1)}}
@keyframes ddxEmblemPulse{from{transform:scale(.94);box-shadow:0 0 30px #9687ff77,0 12px 34px #060817aa}to{transform:scale(1.06);box-shadow:0 0 58px #9687ffbd,0 12px 34px #060817aa}}
@keyframes ddxTitleShine{to{background-position:220% center}}
@keyframes ddxPanelBuild{from{opacity:0;transform:translateY(24px) scale(.99);filter:blur(7px)}to{opacity:1;transform:translateY(0) scale(1);filter:blur(0)}}
@keyframes ddxSideBuild{from{opacity:0;transform:translateX(-28px);filter:blur(6px)}to{opacity:1;transform:translateX(0);filter:blur(0)}}
@keyframes ddxEmergencyAppReveal{to{opacity:1;transform:none;filter:none}}
@keyframes ddxLaunchFailsafe{0%,70%{opacity:1}100%{opacity:0;visibility:hidden;transform:scale(1.04)}}
@media(max-width:700px){.ddx-launch-sub{font-size:12px}.ddx-phases{gap:7px}.ddx-phase{font-size:9px}.ddx-phase-line{width:12px}.ddx-skip{right:12px;top:12px}.ddx-card-stage{transform:scale(.85);margin-bottom:-6px}}
@media(prefers-reduced-motion:reduce){#ddx-launch:before,.ddx-orbit,.ddx-orbit:after,.ddx-float-card,.ddx-emblem,.ddx-launch-title span,.ddx-starfield i{animation:none!important}.ddx-build-in,.ddx-build-side{animation:none!important}}
</style>
<script>document.documentElement.classList.add('ddx-entering');</script>
"""
    arrival_markup = r"""
<div id="ddx-launch" role="status" aria-live="polite" aria-label="Dropdex TauschBörse wird aufgebaut">
 <div class="ddx-starfield" aria-hidden="true"></div><div class="ddx-orbit" aria-hidden="true"></div>
 <button class="ddx-skip" type="button" id="ddx-skip-intro">Überspringen ↗</button>
 <div class="ddx-launch-content">
  <div class="ddx-card-stage" aria-hidden="true">
   <div class="ddx-float-card">🌌</div><div class="ddx-float-card">✨</div><div class="ddx-float-card">🎴</div><div class="ddx-float-card">💎</div><div class="ddx-float-card">⚡</div>
   <div class="ddx-emblem">🎴</div>
  </div>
  <div class="ddx-launch-kicker">Deine Community. Deine Sammlung.</div>
  <h1 class="ddx-launch-title">Dropdex <span>TauschBörse</span></h1>
  <p class="ddx-launch-sub">Deine Dropdex-Welt wird zum Leben erweckt.</p>
  <div class="ddx-progress-shell"><div class="ddx-progress-fill" id="ddx-progress-fill"></div></div>
  <div class="ddx-progress-label"><b id="ddx-progress-text">Verbindung zur Dropdex-Welt wird aufgebaut …</b><span id="ddx-progress-percent">0%</span></div>
  <div class="ddx-phases" aria-hidden="true">
   <span class="ddx-phase active"><i></i>Verbindung</span><span class="ddx-phase-line"></span>
   <span class="ddx-phase"><i></i>Archiv</span><span class="ddx-phase-line"></span>
   <span class="ddx-phase"><i></i>Community</span><span class="ddx-phase-line"></span>
   <span class="ddx-phase"><i></i>Startklar</span>
  </div>
 </div>
</div>
"""
    arrival_script = r"""
<script>
(function(){
 const layer=document.getElementById('ddx-launch');
 if(!layer)return;
 const root=document.documentElement;
 const fill=document.getElementById('ddx-progress-fill');
 const label=document.getElementById('ddx-progress-text');
 const percent=document.getElementById('ddx-progress-percent');
 const phases=Array.from(layer.querySelectorAll('.ddx-phase'));
 const stars=layer.querySelector('.ddx-starfield');
 for(let i=0;i<42;i++){
  const star=document.createElement('i');
  star.style.left=(Math.random()*100)+'%';
  star.style.top=(Math.random()*100)+'%';
  star.style.setProperty('--delay',(-Math.random()*6)+'s');
  star.style.setProperty('--dur',(3.5+Math.random()*5)+'s');
  stars.appendChild(star);
 }
 const reduced=window.matchMedia&&window.matchMedia('(prefers-reduced-motion: reduce)').matches;
 const duration=reduced?80:5400;
 const stages=[
  [0,'Verbindung zur Dropdex-Welt wird aufgebaut …'],
  [1250,'Karten und Sammlungen werden zusammengeführt …'],
  [2650,'Decks, Profile und Community werden geladen …'],
  [4050,'Die TauschBörse wird startklar gemacht …'],
  [5000,'Alles bereit – willkommen bei Dropdex!']
 ];
 const buildTargets=Array.from(document.querySelectorAll('.app > .side,.app > .main > .top,.app > .main > .stats,.app > .main > #syncBanner,.app > .main > #warningBanner,.app > .main > section'));
 let started=0,finished=false;
 function finish(){
  if(finished)return;
  finished=true;
  fill.style.width='100%';
  percent.textContent='100%';
  label.textContent='Alles bereit – willkommen bei Dropdex!';
  phases.forEach((phase,index)=>{phase.classList.toggle('done',index<4);phase.classList.toggle('active',index===3);});
  buildTargets.forEach((node,index)=>{
   node.classList.add(node.classList.contains('side')?'ddx-build-side':'ddx-build-in');
   if(!node.classList.contains('side'))node.style.setProperty('--ddx-delay',Math.min(index*105,760)+'ms');
  });
  root.classList.remove('ddx-entering');
  root.classList.add('ddx-revealed');
  layer.classList.add('ddx-out');
  window.setTimeout(()=>{if(layer.parentNode)layer.parentNode.removeChild(layer);},900);
 }
 function tick(now){
  if(!started)started=now;
  const elapsed=now-started;
  const pct=Math.min(100,elapsed/duration*100);
  fill.style.width=pct+'%';
  percent.textContent=Math.round(pct)+'%';
  let active=0;
  for(let i=0;i<stages.length;i++){if(elapsed>=stages[i][0])active=i;}
  label.textContent=stages[active][1];
  phases.forEach((phase,index)=>{phase.classList.toggle('done',index<Math.min(active,4));phase.classList.toggle('active',index===Math.min(active,3));});
  if(elapsed>=duration)finish();else window.requestAnimationFrame(tick);
 }
 document.getElementById('ddx-skip-intro').addEventListener('click',finish);
 if(reduced)window.setTimeout(finish,80);else window.requestAnimationFrame(tick);
 window.setTimeout(finish,7600); // Fallback: die Oberfläche wird auch bei einem JS-Fehler freigegeben.
})();
</script>
"""
    if "</head>" not in html or "<body>" not in html or "</body>" not in html:
        raise RuntimeError("Die HTML-Struktur für die Login-Aufbauanimation wurde nicht gefunden.")
    html = html.replace("</head>", arrival_style + "</head>", 1)
    html = html.replace("<body>", "<body>" + arrival_markup, 1)
    html = html.replace("</body>", arrival_script + "</body>", 1)
    original_api = "async function api(url,opts={}){const r=await fetch(url,opts);if(!r.ok)throw new Error('HTTP '+r.status);return r.json();}"
    bridge_api = r"""
const __ddxPending = new Map();
const __ddxQueue = [];
let __ddxNextRequest = 0;
let __ddxInFlight = false;

function __ddxPump() {
  if (__ddxInFlight || !__ddxQueue.length) return;
  const item = __ddxQueue.shift();
  __ddxInFlight = true;
  const timer = setTimeout(() => {
    __ddxPending.delete(item.id);
    __ddxInFlight = false;
    item.reject(new Error('Zeitüberschreitung nach 5 Minuten bei der Cloud-Anfrage: ' + item.url));
    __ddxPump();
  }, 300000);
  __ddxPending.set(item.id, {
    resolve: value => { clearTimeout(timer); __ddxInFlight = false; item.resolve(value); __ddxPump(); },
    reject: error => { clearTimeout(timer); __ddxInFlight = false; item.reject(error); __ddxPump(); }
  });
  window.parent.postMessage({
    type: 'dropdex:api-request',
    request: { id: item.id, url: item.url, method: item.method, body: item.body }
  }, '*');
}

window.addEventListener('message', event => {
  const d = event.data || {};
  if (d.type !== 'dropdex-api-responses' || !Array.isArray(d.responses)) return;
  for (const response of d.responses) {
    const pending = __ddxPending.get(response.id);
    if (!pending) continue;
    __ddxPending.delete(response.id);
    if (!response.ok) pending.reject(new Error(response.error || 'Cloud-Anfrage fehlgeschlagen'));
    else pending.resolve(response.data);
    break; // Exactly one request is in flight; pump starts the next one.
  }
});

async function api(url, opts={}) {
  const id = 'ddx_' + Date.now().toString(36) + '_' + (++__ddxNextRequest).toString(36);
  let body = null;
  if (opts.body) {
    try { body = typeof opts.body === 'string' ? JSON.parse(opts.body) : opts.body; }
    catch (_) { body = opts.body; }
  }
  return new Promise((resolve, reject) => {
    __ddxQueue.push({
      id, url: String(url),
      method: String(opts.method || 'GET').toUpperCase(),
      body, resolve, reject
    });
    __ddxPump();
  });
}
"""
    if original_api not in html:
        raise RuntimeError("Die API-Funktion der Dropdex-Oberfläche wurde nicht gefunden.")
    html = html.replace(original_api, bridge_api, 1)
    html = html.replace(
        "function exportData(){location.href='/api/export';}function downloadExtension(){location.href='/api/extension.zip';}",
        "function exportData(){downloadApi('/api/export');}function downloadExtension(){alert('Die Browser-Erweiterung mit lokalem Loopback ist in der Cloud-Version nicht erforderlich. Nutze die Online-Synchronisierung im Adminbereich.');}"
    )
    html = re.sub(
        r"(?:window\.)?location\.href\s*=\s*([^;]+);",
        lambda match: "downloadApi(" + match.group(1) + ");",
        html,
    )
    html = html.replace("Lokale Kartenbibliothek", "Dropdex Cloud-Archiv")
    html = html.replace("Lokales Kartenarchiv", "Dropdex Cloud-Archiv")
    html = html.replace("lokalen User-Archiv", "öffentlichen User-Archiv")
    html = html.replace("lokal gespeichert", "dauerhaft in Firestore gespeichert")
    html = html.replace("lokal auf diesem PC gespeichert", "dauerhaft in Firestore gespeichert")
    html = html.replace("Supportbericht lokal speichern", "Supportbericht in Cloud speichern")
    html = html.replace("Browser / Sync", "Cloud-Sync")
    html = html.replace("Browser / Synchronisierung", "Cloud-Synchronisierung")
    html = html.replace("Datenquelle, Abgleichstatus und Export.", "Cloud-Synchronisierung, Abgleichstatus und Export.")
    html = html.replace("127.0.0.1:8786", "Streamlit Cloud")
    html = html.replace(
        "Noch keine Kartendaten aus dem Browser empfangen. Erweiterung installieren, neu laden und Dropdex-Sammlung öffnen.",
        "Cloud-Betrieb: Die lokale Browser-Bridge ist nicht verfügbar. Verwende die öffentlichen Cloud-Scraper im Adminbereich."
    )
    html = html.replace("Die Browser-Erweiterung", "Die Cloud-Synchronisierung")
    html = html.replace("Browser-Übertragungen", "Cloud-Scraper-Übertragungen")
    html = html.replace(
        "Lokales Kartenarchiv. Jede Karte wird global nur einmal gespeichert.",
        "Dropdex Cloud-Archiv. Jede Karte wird global nur einmal gespeichert."
    )
    safe_name = core.clean_text(user.get("twitch_username") or user.get("display_name") or "Streamer")
    html = html.replace(
        '<small>Dropdex Cloud-Archiv</small>',
        '<small>Online · angemeldet als ' + safe_name.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;") + '</small>'
    )
    # Letzte Normalisierung vor dem Cachen: keine fehlerhafte Deklaration darf den
    # gesamten Browser-Start durch einen SyntaxError abbrechen.
    html = re.sub(r"(deckCatalogOfficialTotal\s*=\s*0)\s*\);", r"\1;", html)
    _HTML_CACHE = html
    _HTML_CACHE_USER_VERSION = user_version
    return html


def _current_profile_uid(user: dict[str, Any]) -> str:
    value = core.clean_text(user.get("own_profile_url") or "")
    match = re.search(r"/de/u/(c[a-z0-9]{24})", value, re.I)
    if match:
        return match.group(1)
    if re.fullmatch(r"c[a-z0-9]{24}", value, re.I):
        return value
    return ""


def _ensure_current_user_profile(user: dict[str, Any]) -> None:
    uid = _current_profile_uid(user)
    if not uid:
        return
    username = core.clean_text(user.get("own_profile_name") or user.get("twitch_username") or uid)
    core.USER_STATE.setdefault("found_users", {}).setdefault(uid, username)
    token = core.set_current_cloud_account(str(user.get("twitch_id") or user.get("id") or ""))
    try:
        cloud_store.save_scraped_users(core.USER_STATE["found_users"])
        settings = core.get_community_settings()
        if not settings.get("my_profile_uid"):
            core.set_my_profile(uid)
    except Exception:
        logging.exception("Eigenes Profil konnte nicht als Community-Standard übernommen werden")
    finally:
        core.reset_current_cloud_account(token)


def _safe_json_download(filename: str, value: Any) -> dict[str, Any]:
    raw = json.dumps(value, ensure_ascii=False, indent=2, default=str).encode("utf-8")
    return _download(filename, "application/json; charset=utf-8", raw)


def _csv_download(filename: str, headers: list[str], rows: list[list[Any]]) -> dict[str, Any]:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, delimiter=";", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(headers)
    writer.writerows(rows)
    return _download(filename, "text/csv; charset=utf-8", ("\ufeff" + buf.getvalue()).encode("utf-8"))


def _admin_required(user: dict[str, Any]) -> None:
    if not user.get("is_admin"):
        raise PermissionError("Dieser Bereich ist nur für Administratoren freigegeben.")


def _dispatch_api(request: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    raw_url = str(request.get("url") or "")
    method = str(request.get("method") or "GET").upper()
    body = request.get("body") if isinstance(request.get("body"), dict) else {}
    parsed = urllib.parse.urlsplit(raw_url)
    path = parsed.path
    params = urllib.parse.parse_qs(parsed.query)
    q = lambda key, default="": str((params.get(key) or [default])[0])
    uid = core.clean_text(q("uid"))
    is_admin = bool(user.get("is_admin"))
    account = str(user.get("twitch_id") or user.get("id") or "")
    token = core.set_current_cloud_account(account)

    try:
        # ----- GET -----
        if method == "GET":
            if path == "/api/state":
                return {"ok": True, "data": core.api_state()}
            if path == "/api/cards":
                return {"ok": True, "data": core.filtered_cards(params)}
            if path == "/api/decks":
                db = core.read_db_snapshot()
                fields = (
                    "id", "name", "streamer", "expected_cards", "visible_cards", "complete",
                    "page", "site_deck_id", "deck_type", "is_event", "event_id", "event_name", "url",
                )
                stats = db.get("stats", {}) if isinstance(db.get("stats"), dict) else {}
                allowed_raw = stats.get("catalog_primary_deck_ids") if isinstance(stats.get("catalog_primary_deck_ids"), list) else []
                if not allowed_raw:
                    allowed_raw = stats.get("collection_catalog_ids") if isinstance(stats.get("collection_catalog_ids"), list) else []
                allowed_ids = {core.clean_text(value) for value in allowed_raw if core.clean_text(value)}
                catalog_index = core.streamer_catalog_index(db.get("streamer_catalog", []))
                unique: dict[str, dict[str, Any]] = {}
                for deck in db.get("decks", []):
                    if not isinstance(deck, dict) or deck.get("archive_only"):
                        continue
                    site_id = core.extract_site_deck_id(deck)
                    if allowed_ids and site_id not in allowed_ids:
                        continue
                    key = "site:" + site_id if site_id else "legacy:" + core.stable_id(
                        core.clean_text(deck.get("name")), core.clean_text(deck.get("streamer"))
                    )
                    previous = unique.get(key)
                    if previous is None:
                        unique[key] = dict(deck)
                    else:
                        core.merge_deck_metadata(previous, deck)
                        previous["visible_cards"] = max(
                            core.safe_int(previous.get("visible_cards")), core.safe_int(deck.get("visible_cards"))
                        )
                        previous["expected_cards"] = max(
                            core.safe_int(previous.get("expected_cards")), core.safe_int(deck.get("expected_cards"))
                        )
                        previous["complete"] = bool(previous.get("complete") or deck.get("complete"))
                        previous["is_event"] = bool(previous.get("is_event") or deck.get("is_event"))

                items = []
                for deck in unique.values():
                    item = {key: deck.get(key) for key in fields}
                    streamer_meta = catalog_index.get(
                        core.normalize_streamer_match_key(deck.get("streamer")), {}
                    )
                    item["dropdex_decks_reported"] = streamer_meta.get("reported_decks")
                    item["dropdex_count_checked"] = streamer_meta.get("last_checked")
                    item["dropdex_profile_url"] = streamer_meta.get("url", "")
                    item["dropdex_archive_decks_found"] = (
                        core.safe_int(streamer_meta.get("archive_decks_found")) if streamer_meta else 0
                    )
                    items.append(item)
                items.sort(key=lambda deck: (
                    core.clean_text(deck.get("streamer")).casefold(),
                    bool(deck.get("is_event")),
                    core.clean_text(deck.get("name")).casefold(),
                ))
                event_ids = {
                    core.clean_text(item.get("site_deck_id"))
                    for item in items if item.get("is_event") and item.get("site_deck_id")
                }
                return {"ok": True, "data": {
                    "items": items,
                    "total": len(items),
                    "event_decks": len(event_ids),
                    "streamer_profiles": db.get("streamer_catalog", []),
                    "official_total": core.safe_int(db.get("total_decks_reported")),
                    "catalog_ids_available": bool(allowed_ids),
                }}
            if path == "/api/card":
                db = core.read_db_snapshot()
                card_id = q("id")
                card = next((c for c in db.get("cards", []) if str(c.get("id")) == card_id), None)
                return {"ok": True, "data": {"item": card}}
            if path == "/api/extension.zip":
                return {"ok": False, "error": "Die lokale Browser-Erweiterung wird im Streamlit-Cloud-Betrieb nicht verwendet."}
            if path == "/api/export" or path == "/api/backup/export":
                return {"ok": True, "data": _safe_json_download("dropdex_cloud_archive.json", core.load_db())}
            if path == "/api/users/status":
                return {"ok": True, "data": core.user_scraper_status()}
            if path == "/api/collections/status":
                return {"ok": True, "data": core.collection_scraper_status()}
            if path == "/api/users":
                return {"ok": True, "data": core.get_user_page(params)}
            if path == "/api/users/new":
                return {"ok": True, "data": core.get_new_user_rows(core.safe_int(q("limit", "25"), 25))}
            if path == "/api/trade/profiles":
                return {"ok": True, "data": core.get_trade_profiles()}
            if path == "/api/trade/compare":
                return {"ok": True, "data": core.compare_trade_profiles(q("a"), q("b"))}
            if path == "/api/users/collection":
                return {"ok": True, "data": {"item": core.get_user_collection_record(uid)}}
            if path == "/api/users/collection/stats":
                _admin_required(user)
                return {"ok": True, "data": core.user_collection_stats()}
            if path == "/api/users/export.csv":
                _admin_required(user)
                return {"ok": True, "data": _download("dropdex_alle_user.csv", "text/csv; charset=utf-8", core.make_user_csv_bytes(False))}
            if path == "/api/users/new/export.csv":
                _admin_required(user)
                return {"ok": True, "data": _download("dropdex_neue_user.csv", "text/csv; charset=utf-8", core.make_user_csv_bytes(True))}
            if path == "/api/community/safety":
                return {"ok": True, "data": core.community_safety_dashboard(uid)}
            if path == "/api/community/partner-radar":
                return {"ok": True, "data": core.community_partner_radar()}
            if path == "/api/community/trade-history":
                return {"ok": True, "data": core.community_trade_history()}
            if path.startswith("/api/community/export/inventory."):
                dashboard = core.community_safety_dashboard(uid)
                rows = dashboard.get("items", []) if isinstance(dashboard, dict) else []
                headers = ["Karte", "Seltenheit", "Deck", "Streamer", "Platz", "Besitz", "Anzahl", "Status"]
                values = [[x.get("name"), x.get("rarity_label"), x.get("deck"), x.get("streamer"), x.get("index"), x.get("ownership_status"), x.get("quantity"), x.get("note")] for x in rows]
                if path.endswith(".json"):
                    return {"ok": True, "data": _safe_json_download("dropdex_inventar.json", dashboard)}
                if path.endswith(".xlsx"):
                    return {"ok": True, "data": _download("dropdex_inventar.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", core._make_xlsx_bytes(headers, values, "Inventar"))}
                return {"ok": True, "data": _csv_download("dropdex_inventar.csv", headers, values)}
            if path.startswith("/api/community/export/trade-history."):
                history = core.community_trade_history()
                rows = history.get("items", []) if isinstance(history, dict) else []
                headers = ["Datum", "Profil", "Partner", "Karte gegeben", "Karte erhalten", "Seltenheit", "Status", "Plan-ID"]
                values = [[x.get("at"), x.get("my_username"), x.get("partner_username"), x.get("give_card_name"), x.get("want_card_name"), x.get("rarity_label"), x.get("status_label"), x.get("plan_id")] for x in rows]
                if path.endswith(".json"):
                    return {"ok": True, "data": _safe_json_download("dropdex_tauschhistorie.json", history)}
                if path.endswith(".xlsx"):
                    return {"ok": True, "data": _download("dropdex_tauschhistorie.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", core._make_xlsx_bytes(headers, values, "Tauschhistorie"))}
                return {"ok": True, "data": _csv_download("dropdex_tauschhistorie.csv", headers, values)}
            if path == "/api/community/settings":
                return {"ok": True, "data": {"settings": core.get_community_settings()}}
            if path == "/api/community/wishlist":
                return {"ok": True, "data": core.community_wishlist(uid)}
            if path == "/api/community/catalog":
                if not core._valid_uid(uid):
                    return {"ok": True, "data": {"items": [], "error": "Ungültige Profil-ID."}}
                return {"ok": True, "data": {"items": [c for c in core._community_card_catalog(uid) if c.get("available_copies", 0) > 0]}}
            if path == "/api/community/watchlist":
                return {"ok": True, "data": core.community_watchlist()}
            if path == "/api/community/offers":
                return {"ok": True, "data": core.community_offers(q("q"), q("rarity"), q("filter") == "missing", q("filter") == "saved", q("filter") == "mine")}
            if path == "/api/community/trade-plans":
                return {"ok": True, "data": core.community_trade_plans()}
            if path == "/api/community/events":
                return {"ok": True, "data": core.community_events()}
            if path == "/api/community/analytics":
                return {"ok": True, "data": core.collection_analytics(uid)}
            if path == "/api/community/history":
                return {"ok": True, "data": core.collection_history(uid)}
            if path == "/api/community/demand":
                return {"ok": True, "data": core.demand_radar(core.safe_int(q("limit", "100"), 100))}
            if path == "/api/community/deck-options":
                return {"ok": True, "data": core.collection_deck_options(uid)}
            if path == "/api/community/deck-completion":
                return {"ok": True, "data": core.deck_completion_plan(uid, q("deck"))}
            if path == "/api/community/alerts":
                return {"ok": True, "data": core.community_alerts()}
            if path == "/api/trade/chains":
                raw_ids = q("uids")
                selected = [x.strip() for x in raw_ids.split(",") if x.strip()] if raw_ids else None
                return {"ok": True, "data": core.trade_chain_suggestions(selected, core.safe_int(q("max_length", "4"), 4))}
            if path == "/api/trade/group":
                raw_ids = q("uids")
                return {"ok": True, "data": core.group_trade_compare([x.strip() for x in raw_ids.split(",") if x.strip()])}
            if path == "/api/search/settings":
                return {"ok": True, "data": {"settings": core.load_search_settings(), "autostart": False}}
            if path == "/api/admin/maintenance":
                _admin_required(user)
                return {"ok": True, "data": {"enabled": maintenance.is_maintenance_mode()}}
            if path == "/api/admin/auto-search":
                _admin_required(user)
                return {"ok": True, "data": core.auto_search_status()}
            if path == "/api/admin/tasks":
                _admin_required(user)
                return {"ok": True, "data": core.SCRAPER_TASK_MANAGER.snapshot()}
            if path == "/api/admin/access-users":
                actor = user
                if not (actor.get("is_admin") or actor.get("is_supporter")):
                    raise PermissionError("Nur Admins und Supporter dürfen die Zugangsverwaltung öffnen.")
                if core.account_db is None:
                    raise RuntimeError("Die Twitch-Kontoverwaltung ist nicht verfügbar.")
                query = core.clean_text(q("q")).casefold()
                rows = []
                for target in core.account_db.get_all_users():
                    if query and query not in str(target.get("twitch_username", "")).casefold() and query not in str(target.get("twitch_id", "")):
                        continue
                    row = core._public_account_fields(target)
                    row["can_moderate"] = core._account_can_moderate(actor, target)
                    row["can_revoke"] = core._account_can_revoke(actor, target)
                    rows.append(row)
                return {"ok": True, "data": {"items": rows, "total": len(rows)}}
            if path == "/api/admin/users":
                _admin_required(user)
                return {"ok": True, "data": core.admin_user_list(core.clean_text(q("q")))}
            if path == "/api/admin/monitor":
                _admin_required(user)
                return {"ok": True, "data": core.admin_monitor_snapshot()}
            if path == "/api/admin/backup/list":
                _admin_required(user)
                return {"ok": True, "data": core.list_local_backups()}
            if path == "/api/admin/database/check":
                _admin_required(user)
                return {"ok": True, "data": core.database_integrity_check()}
            if path == "/api/admin/database/duplicate-candidates":
                _admin_required(user)
                db = core.read_db_snapshot()
                report = db.get("dedupe_report", {}) if isinstance(db.get("dedupe_report"), dict) else {}
                stats = db.get("stats", {}) if isinstance(db.get("stats"), dict) else {}
                counts = core.catalog_card_counts(db)
                return {"ok": True, "data": {
                    "groups": core.safe_int(report.get("same_name_candidate_groups")),
                    "possible_excess_records": core.safe_int(report.get("same_name_candidate_excess")),
                    "items": report.get("same_name_candidates", []),
                    "note": core.clean_text(report.get("same_name_candidate_note")),
                    "found_cards": counts["catalog_cards"] if (stats.get("catalog_primary_deck_ids") or stats.get("collection_catalog_ids")) else len(db.get("cards", [])),
                    "stored_records": len(db.get("cards", [])),
                    "unassigned_cards": counts["unassigned_cards"],
                    "expected_cards": core.safe_int(db.get("expected_global_cards")),
                }}
            if path == "/api/admin/backup/download":
                _admin_required(user)
                name = core.clean_text(q("name"))
                raw = cloud_store.load_backup(name)
                if raw is None:
                    return {"ok": False, "error": "Cloud-Backup wurde nicht gefunden."}
                return {"ok": True, "data": _download(name, "application/zip", raw)}
            if path == "/api/support/diagnostics":
                return {"ok": True, "data": {
                    "version": core.APP_VERSION,
                    "tickets": core.support_ticket_list(),
                    "log_tail": core._tail_text_file(core.LOG_FILE, 120),
                    "monitor": {
                        "users": len(core._known_user_map()),
                        "collections": core.user_collection_stats(),
                        "user_scraper": core.user_scraper_status(),
                        "collection_scraper": core.collection_scraper_status(),
                    },
                }}
            if path == "/api/support/diagnostics/export":
                payload = {
                    "version": core.APP_VERSION,
                    "created_at": core.datetime.now().astimezone().isoformat(timespec="seconds"),
                    "monitor": core.admin_monitor_snapshot(),
                    "tickets": core.support_ticket_list(),
                }
                return {"ok": True, "data": _safe_json_download("dropdex_diagnose.json", payload)}
            if path == "/api/auth/status":
                # render_cloud_ui() wird ausschließlich nach erfolgreichem Twitch-Login,
                # Datenbankprüfung und Freigabe aufgerufen. Diese Antwort versorgt den
                # zusätzlichen Login-Gate im eingebetteten Frontend mit demselben Status.
                return {"ok": True, "data": {
                    "database_ready": True,
                    "oauth_configured": True,
                    "authenticated": True,
                    "user": {
                        "id": user.get("id"),
                        "twitch_id": user.get("twitch_id"),
                        "twitch_username": user.get("twitch_username"),
                        "profile_image_url": user.get("profile_image_url") or "",
                        "is_admin": bool(user.get("is_admin")),
                        "is_supporter": bool(user.get("is_supporter")),
                        "is_approved": bool(user.get("is_approved")),
                        "is_banned": bool(user.get("is_banned")),
                    },
                }}
            if path == "/health":
                return {"ok": True, "data": {"ok": True, "app": core.APP_NAME, "version": core.APP_VERSION}}
            return {"ok": False, "error": "Nicht gefunden: " + path}

        # ----- POST -----
        if path == "/api/auth/logout":
            try:
                session_token = st.session_state.get("session_token")
                if session_token and core.account_db is not None:
                    core.account_db.delete_session(session_token)
            except Exception:
                logging.exception("Twitch-Session konnte nicht serverseitig widerrufen werden")
            st.session_state.pop("auth_user", None)
            st.session_state.pop("session_token", None)
            st.session_state.pop("current_page", None)
            try:
                st.query_params.clear()
            except Exception:
                pass
            return {"ok": True, "data": {"ok": True, "message": "Du wurdest abgemeldet."}}
        if path == "/api/browser-data":
            return {"ok": False, "error": "Die lokale Browser-Bridge kann nicht auf den Rechner eines Cloud-Servers zugreifen. Bitte den öffentlichen Katalog-Scraper verwenden."}
        if (path.startswith("/api/admin/") and path not in {"/api/admin/access-users", "/api/admin/access-user/update"}) or path in {"/api/sync", "/api/search/settings", "/api/search/start", "/api/users/start", "/api/users/stop", "/api/collections/start", "/api/collections/stop", "/api/collections/scan-all", "/api/scrapers/pause", "/api/scrapers/resume"}:
            _admin_required(user)
        if path == "/api/admin/access-users" or path == "/api/admin/access-user/update":
            if not (user.get("is_admin") or user.get("is_supporter")):
                raise PermissionError("Nur Admins und Supporter dürfen diese Aktion ausführen.")
        if path == "/api/admin/access-approvals/revoke-all":
            _admin_required(user)
        if path == "/api/admin/database/dedupe":
            return {"ok": True, "data": core.run_safe_card_dedupe()}
        if path == "/api/scrapers/pause":
            return {"ok": True, "data": core.SCRAPER_TASK_MANAGER.pause_all()}
        if path == "/api/scrapers/resume":
            return {"ok": True, "data": core.SCRAPER_TASK_MANAGER.resume_all()}
        if path == "/api/admin/maintenance":
            _admin_required(user)
            enabled = bool(body.get("enabled"))
            maintenance.set_maintenance_mode(enabled)
            message = ("Wartungsmodus ist aktiv. Besucher sehen die Wartungsseite; Admins können sich weiterhin anmelden."
                       if enabled else "Wartungsmodus ist ausgeschaltet. Die TauschBörse ist wieder öffentlich erreichbar.")
            return {"ok": True, "data": {"enabled": enabled, "message": message}}
        if path == "/api/admin/auto-search":
            return {"ok": True, "data": core.set_auto_search_enabled(bool(body.get("enabled")))}
        if path == "/api/search/settings":
            settings = core.save_search_settings(body.get("settings", body))
            return {"ok": True, "data": {"ok": True, "settings": settings, "message": "Suchauswahl in Firestore gespeichert."}}
        if path == "/api/search/start":
            settings = core.load_search_settings()
            core.SCRAPER_TASK_MANAGER.resume_all()
            parts = []
            if any(settings.get(k) for k in ("regular_decks", "event_decks", "streamer_profiles")):
                parts.append("Katalog/Decks gestartet" if core.start_sync(settings) else "Katalog läuft bereits oder keine Quelle ausgewählt")
            if settings.get("user_finder"):
                ok, msg = core.start_user_scraper()
                parts.append("User-Finder gestartet" if ok else "User-Finder: " + msg)
            if settings.get("user_collections"):
                ok, msg = core.start_collection_scraper()
                parts.append("Sammlungs-Scraper gestartet" if ok else "Sammlungen: " + msg)
            if not parts:
                return {"ok": False, "error": "Keine Suchbereiche ausgewählt."}
            return {"ok": True, "data": {"started": True, "message": " · ".join(parts), "settings": settings}}
        if path == "/api/sync":
            settings = core.load_search_settings()
            core.SCRAPER_TASK_MANAGER.resume_all()
            started = core.start_sync(settings)
            return {"ok": True, "data": {"started": started, "message": "Katalogsuche wird gestartet." if started else "Keine Katalogbereiche ausgewählt oder Katalogsuche läuft bereits."}}
        if path == "/api/users/start":
            core.SCRAPER_TASK_MANAGER.resume_all()
            started, message = core.start_user_scraper()
            return {"ok": True, "data": {"started": started, "message": message}}
        if path == "/api/users/stop":
            stopped, message = core.stop_user_scraper()
            return {"ok": True, "data": {"stopped": stopped, "message": message}}
        if path == "/api/users/collection/scan":
            core.SCRAPER_TASK_MANAGER.resume_all()
            scan_uid = core.clean_text(q("uid"))
            own_uid = _current_profile_uid(user)
            if not is_admin and (not own_uid or scan_uid != own_uid):
                return {"ok": False, "error": "Du kannst nur deine eigene öffentliche Sammlung neu prüfen."}
            started, message = core.request_user_collection_scan(scan_uid)
            return {"ok": bool(started), "data": {"started": started, "message": message, "state": core.user_scraper_status()}, "error": message if not started else ""}
        if path == "/api/collections/start":
            core.SCRAPER_TASK_MANAGER.resume_all()
            started, message = core.start_collection_scraper()
            return {"ok": True, "data": {"started": started, "message": message}}
        if path == "/api/collections/stop":
            stopped, message = core.stop_collection_scraper()
            return {"ok": True, "data": {"stopped": stopped, "message": message}}
        if path == "/api/collections/scan-all":
            core.SCRAPER_TASK_MANAGER.resume_all()
            queued, message = core.queue_all_user_collections()
            return {"ok": True, "data": {"queued": queued, "message": message, "state": core.collection_scraper_status()}}
        if path == "/api/community/settings/profile":
            selected_uid = core.clean_text(body.get("uid"))
            # Das gewählte Profil wird getrennt pro Twitch-Konto gespeichert.
            # Die UID ist öffentlich; dadurch kann jeder Nutzer sein Profil wählen,
            # ohne die Zuordnung eines anderen Twitch-Kontos zu verändern.
            return _tuple_result(core.set_my_profile(selected_uid), include_third=True, third_name="settings")
        if path == "/api/community/wishlist/add":
            selected_uid = core.clean_text(body.get("uid"))
            own_uid = core.clean_text(core.get_community_settings().get("my_profile_uid"))
            if not is_admin and (not own_uid or selected_uid != own_uid):
                return {"ok": False, "error": "Wähle zuerst dein eigenes Dropdex-Profil aus. Aktionen sind nur für dieses Profil erlaubt."}
            return _tuple_result(core.wishlist_add(core.clean_text(body.get("uid")), core.clean_text(body.get("card_key"))))
        if path == "/api/community/wishlist/remove":
            selected_uid = core.clean_text(body.get("uid"))
            own_uid = core.clean_text(core.get_community_settings().get("my_profile_uid"))
            if not is_admin and (not own_uid or selected_uid != own_uid):
                return {"ok": False, "error": "Wähle zuerst dein eigenes Dropdex-Profil aus. Aktionen sind nur für dieses Profil erlaubt."}
            return _tuple_result(core.wishlist_remove(core.clean_text(body.get("uid")), core.clean_text(body.get("card_key"))))
        if path == "/api/community/watchlist/add":
            return _tuple_result(core.watchlist_change(core.clean_text(body.get("uid")), True))
        if path == "/api/community/watchlist/remove":
            return _tuple_result(core.watchlist_change(core.clean_text(body.get("uid")), False))
        if path == "/api/community/offers/create":
            selected_uid = core.clean_text(body.get("uid"))
            own_uid = core.clean_text(core.get_community_settings().get("my_profile_uid"))
            if not is_admin and (not own_uid or selected_uid != own_uid):
                return {"ok": False, "error": "Wähle zuerst dein eigenes Dropdex-Profil aus. Aktionen sind nur für dieses Profil erlaubt."}
            selected_uid = core.clean_text(body.get("uid"))
            own_uid = _current_profile_uid(user)
            if not is_admin and own_uid and selected_uid != own_uid:
                return {"ok": False, "error": "Du kannst nur Karten aus deiner eigenen Sammlung anbieten."}
            return _tuple_result(core.create_marketplace_offer(selected_uid, core.clean_text(body.get("card_key")), core.safe_int(body.get("quantity"), 1), core.clean_text(body.get("note"))))
        if path == "/api/community/offers/cancel":
            selected_uid = core.clean_text(body.get("uid"))
            own_uid = core.clean_text(core.get_community_settings().get("my_profile_uid"))
            if not is_admin and (not own_uid or selected_uid != own_uid):
                return {"ok": False, "error": "Wähle zuerst dein eigenes Dropdex-Profil aus. Aktionen sind nur für dieses Profil erlaubt."}
            return _tuple_result(core.cancel_marketplace_offer(core.clean_text(body.get("uid")), core.clean_text(body.get("offer_id"))))
        if path == "/api/community/offers/save":
            selected_uid = core.clean_text(body.get("uid"))
            own_uid = core.clean_text(core.get_community_settings().get("my_profile_uid"))
            if not is_admin and (not own_uid or selected_uid != own_uid):
                return {"ok": False, "error": "Wähle zuerst dein eigenes Dropdex-Profil aus. Aktionen sind nur für dieses Profil erlaubt."}
            return _tuple_result(core.save_marketplace_offer(core.clean_text(body.get("uid")), core.clean_text(body.get("offer_id")), bool(body.get("saved", True))))
        if path == "/api/community/trade-plans/create":
            return _tuple_result(core.create_marketplace_trade_plan(core.clean_text(body.get("offer_id")), core.clean_text(body.get("give_card_key"))), include_third=True, third_name="plan")
        if path == "/api/community/trade-plans/update":
            return _tuple_result(core.update_marketplace_trade_plan(core.clean_text(body.get("plan_id")), core.clean_text(body.get("status"))))
        if path == "/api/community/partners/update":
            return _tuple_result(core.update_partner_profile(core.clean_text(body.get("partner_uid")), core.clean_text(body.get("trust_label") or "unknown"), core.clean_text(body.get("note"))))
        if path == "/api/community/alerts/create":
            selected_uid = core.clean_text(body.get("uid"))
            own_uid = core.clean_text(core.get_community_settings().get("my_profile_uid"))
            if not is_admin and (not own_uid or selected_uid != own_uid):
                return {"ok": False, "error": "Wähle zuerst dein eigenes Dropdex-Profil aus. Aktionen sind nur für dieses Profil erlaubt."}
            return _tuple_result(core.create_collection_alert(core.clean_text(body.get("uid")), core.clean_text(body.get("card_key"))), include_third=True, third_name="rule")
        if path == "/api/community/alerts/delete":
            return _tuple_result(core.delete_collection_alert(core.clean_text(body.get("alert_id"))))
        if path == "/api/community/alerts/read":
            return _tuple_result(core.mark_alert_read(core.clean_text(body.get("event_id"))))
        if path == "/api/admin/access-user/update":
            if core.account_db is None:
                raise RuntimeError("Die Twitch-Kontoverwaltung ist nicht verfügbar.")
            actor = user
            target = core.account_db.get_user_by_id(body.get("user_id"))
            action = core.clean_text(body.get("action"))
            if not target:
                return {"ok": False, "error": "Konto nicht gefunden."}
            if action in {"approve", "unban", "revoke", "ban"}:
                if not (actor.get("is_admin") or actor.get("is_supporter")):
                    raise PermissionError("Nur Admins und Supporter dürfen moderieren.")
                if action in {"ban", "unban"} and not core._account_can_moderate(actor, target):
                    raise PermissionError("Du darfst dieses Konto aufgrund seiner Rolle nicht moderieren.")
                if action == "approve" and target.get("is_banned") and not core._account_can_moderate(actor, target):
                    raise PermissionError("Du darfst dieses Konto nicht entsperren.")
                if action == "revoke" and not core._account_can_revoke(actor, target):
                    raise PermissionError("Die Freigabe kann bei diesem Konto nicht entzogen werden.")
                if action == "approve":
                    core.account_db.set_approved(target["id"], True)
                    if target.get("is_banned"):
                        core.account_db.set_banned(target["id"], False)
                elif action == "unban":
                    core.account_db.set_banned(target["id"], False)
                elif action == "revoke":
                    core.account_db.set_approved(target["id"], False)
                elif action == "ban":
                    core.account_db.set_banned(target["id"], True)
                return {"ok": True, "data": {"ok": True, "message": "Kontostatus wurde aktualisiert."}}
            if action in {"make_admin", "remove_admin", "make_supporter", "remove_supporter"}:
                if not actor.get("is_admin"):
                    raise PermissionError("Nur Admins dürfen Rollen vergeben oder entziehen.")
                if str(actor.get("id")) == str(target.get("id")):
                    return {"ok": False, "error": "Die eigene Rolle kann hier nicht geändert werden."}
                if action == "make_admin":
                    core.account_db.set_admin(target["id"], True)
                elif action == "remove_admin":
                    core.account_db.set_admin(target["id"], False)
                elif action == "make_supporter":
                    core.account_db.set_supporter(target["id"], True)
                elif action == "remove_supporter":
                    core.account_db.set_supporter(target["id"], False)
                return {"ok": True, "data": {"ok": True, "message": "Rolle wurde aktualisiert."}}
            return {"ok": False, "error": "Unbekannte Aktion."}
        if path == "/api/admin/access-approvals/revoke-all":
            if core.account_db is None:
                raise RuntimeError("Die Twitch-Kontoverwaltung ist nicht verfügbar.")
            count = core.account_db.revoke_all_approvals_except_admins()
            return {"ok": True, "data": {"ok": True, "count": count, "message": f"Bei {count} Konten wurde die Freigabe entzogen."}}
        if path == "/api/admin/users/update":
            priority = body.get("priority") if isinstance(body.get("priority"), bool) else None
            note = body.get("note") if isinstance(body.get("note"), str) else None
            tags = body.get("tags") if isinstance(body.get("tags"), list) else None
            return _tuple_result(core.update_admin_user(core.clean_text(body.get("uid")), priority, note, tags))
        if path == "/api/admin/backup/create":
            return {"ok": True, "data": {"ok": True, "backup": core.create_local_backup()}}
        if path == "/api/admin/backup/restore":
            return _tuple_result(core.restore_local_backup(core.clean_text(body.get("name"))))
        if path in {"/api/admin/backup/import-preview", "/api/admin/backup/import"}:
            encoded = body.get("file_base64")
            filename = core.clean_text(body.get("filename"))[:180]
            if not isinstance(encoded, str) or not filename:
                return {"ok": False, "error": "Bitte eine JSON- oder ZIP-Backupdatei auswählen."}
            if len(encoded) > 68 * 1024 * 1024:
                return {"ok": False, "error": "Die Upload-Datei ist zu groß (maximal 50 MB)."}
            try:
                raw = base64.b64decode(encoded, validate=True)
            except Exception:
                return {"ok": False, "error": "Die hochgeladene Datei konnte nicht gelesen werden."}
            if path.endswith("import-preview"):
                return {"ok": True, "data": core.preview_uploaded_backup(raw, filename)}
            return _tuple_result(core.import_uploaded_backup(raw, filename), include_third=True, third_name="result")
        if path == "/api/support/tickets":
            ticket_payload = dict(body)
            ticket_payload["twitch_id"] = user.get("twitch_id")
            ticket_payload["twitch_username"] = user.get("twitch_username")
            return _tuple_result(core.create_support_ticket(ticket_payload), include_third=True, third_name="ticket")

        return {"ok": False, "error": "Nicht gefunden: " + path}

    except PermissionError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        logging.exception("Dropdex-Cloud-API: %s %s", method, path)
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        core.reset_current_cloud_account(token)


def _current_profile_uid(user: dict[str, Any]) -> str:
    value = core.clean_text(user.get("own_profile_url") or "")
    match = re.search(r"/de/u/(c[a-z0-9]{24})", value, re.I)
    if match:
        return match.group(1)
    if re.fullmatch(r"c[a-z0-9]{24}", value, re.I):
        return value
    return ""


def _tuple_result(result: Any, include_third: bool = False, third_name: str = "item") -> dict[str, Any]:
    if not isinstance(result, tuple) or len(result) < 2:
        return {"ok": False, "error": "Ungültige Serverantwort."}
    ok, message = bool(result[0]), str(result[1])
    data: dict[str, Any] = {"ok": ok, "message": message}
    if include_third and len(result) > 2:
        data[third_name] = result[2]
    return {"ok": ok, "data": data, "error": "" if ok else message}


def render_cloud_ui(user: dict[str, Any]) -> None:
    """Renders the original Dropdex application UI inside a Streamlit component."""
    # Persistente Automatik nach einem Cloud-Neustart wieder aufnehmen.
    try:
        core.ensure_auto_search_supervisor()
    except Exception:
        logging.exception("Automatik-Supervisor konnte nicht initialisiert werden")
    _ensure_current_user_profile(user)
    html = _build_html(user)
    processed = st.session_state.setdefault(_PROCESSED_REQUESTS_KEY, set())
    responses = st.session_state.setdefault(_RESPONSES_KEY, [])
    value = _dropdex_component(
        html=html,
        responses=responses[-30:],
        height=1100,
        default=None,
        key="dropdex_full_cloud_ui",
    )
    if not isinstance(value, dict) or value.get("kind") != "api":
        return
    request = value.get("request") if isinstance(value.get("request"), dict) else {}
    request_id = str(request.get("id") or "")
    if not request_id or request_id in processed:
        return
    processed.add(request_id)
    response = _dispatch_api(request, user)
    responses.append({
        "id": request_id,
        "ok": bool(response.get("ok")),
        "data": response.get("data"),
        "error": response.get("error") or "",
    })
    if len(responses) > 30:
        del responses[:-30]
    if len(processed) > 2000:
        processed.clear()
        processed.add(request_id)
    st.session_state[_PROCESSED_REQUESTS_KEY] = processed
    st.session_state[_RESPONSES_KEY] = responses
    st.rerun()
