# -*- coding: utf-8 -*-
"""Dropdex Kartenarchiv – vollständige Windows-Desktop-Anwendung mit pywebview.

Installation:
    py -m pip install -r requirements.txt

Start:
    py app.py

Die Anwendung betreibt das lokale HTTP-Backend auf 127.0.0.1:8786 und zeigt
seine WebUI in einem nativen Windows-Fenster (Microsoft Edge WebView2) an.
Der angemeldete Dropdex-Browser bleibt für die optionale Browser-Erweiterung
separat verfügbar. Cookies, Passwörter und Zugangsdaten werden nicht übertragen.
"""
from __future__ import annotations

import copy
import asyncio
import csv
import random
import hashlib
import hmac
import io
import json
import logging
import math
import os
import re
import secrets
import shutil
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zipfile
from datetime import datetime
from collections import deque
from contextlib import contextmanager, asynccontextmanager
from urllib.robotparser import RobotFileParser
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

try:
    from bs4 import BeautifulSoup
except ImportError:
    print("Fehlendes Paket: beautifulsoup4")
    print("Bitte ausführen: py -m pip install -r requirements.txt")
    try:
        input("Enter zum Beenden ...")
    except EOFError:
        pass
    raise SystemExit(1)

try:
    import webview
except ImportError:
    webview = None

try:
    from playwright.async_api import async_playwright
except ImportError:
    async_playwright = None

try:
    import db as account_db
    import twitch_auth as twitch_auth
    AUTH_IMPORT_ERROR = ""
except Exception as _auth_import_exc:  # noqa: BLE001
    account_db = None
    twitch_auth = None
    AUTH_IMPORT_ERROR = str(_auth_import_exc)


APP_NAME = "Dropdex Tauschbörse"
APP_VERSION = "6.5.0-desktop-auth"
BASE_URL = "https://dropdex.de"
DECKS_URL = BASE_URL + "/de/decks"
EVENT_DECKS_URL = DECKS_URL + "?tab=events"
APP_DIR = Path(__file__).resolve().parent
DATA_DIR = APP_DIR / "dropdex_archiv_daten"
TASK_QUEUE_FILE = DATA_DIR / "dropdex_task_queue.json"
DB_FILE = DATA_DIR / "kartenarchiv.json"
LOG_FILE = DATA_DIR / "dropdex_archiv.log"
BRIDGE_DIR = DATA_DIR / "dropdex_browser_bridge"
BRIDGE_KEY_FILE = DATA_DIR / "browser_bridge.key"
HOST = "127.0.0.1"
PORT = 8786
PAGE_DELAY_SECONDS = 0.65
REQUEST_TIMEOUT_SECONDS = 25
USER_AGENT = "DropdexKartenarchiv/3.0 (read-only catalog indexer)"
MAX_CATALOG_PAGES = 100
MAX_STREAMER_PROFILES = 500
MAX_REQUEST_BYTES = 15 * 1024 * 1024

BOOTSTRAP_ADMIN_TWITCH_IDS = {"171478372", "133037208"}
BOOTSTRAP_SUPPORTER_TWITCH_IDS = {"564392933"}
AUTH_COOKIE_NAME = "dropdex_session"
AUTH_SESSION_MAX_AGE = 30 * 24 * 60 * 60
AUTH_DB_LOCK = threading.RLock()
AUTH_DB_READY = False
AUTH_DB_ERROR = ""

DATA_DIR.mkdir(parents=True, exist_ok=True)


def ensure_auth_database() -> tuple[bool, str]:
    global AUTH_DB_READY, AUTH_DB_ERROR
    with AUTH_DB_LOCK:
        if AUTH_DB_READY:
            return True, ""
        if account_db is None:
            AUTH_DB_ERROR = "Login-Module konnten nicht geladen werden: " + (AUTH_IMPORT_ERROR or "unbekannter Importfehler")
            return False, AUTH_DB_ERROR
        try:
            account_db.init_db()
            account_db.delete_expired_sessions()
            AUTH_DB_READY = True
            AUTH_DB_ERROR = ""
            return True, ""
        except Exception as exc:  # noqa: BLE001
            AUTH_DB_ERROR = str(exc)
            logging.exception("Dropdex-Accountdatenbank konnte nicht initialisiert werden")
            return False, AUTH_DB_ERROR


def _account_rank(user: dict[str, Any]) -> int:
    if user.get("is_admin"):
        return 3
    if user.get("is_supporter"):
        return 2
    return 1


def _account_can_moderate(actor: dict[str, Any], target: dict[str, Any]) -> bool:
    if str(actor.get("id")) == str(target.get("id")):
        return False
    if actor.get("is_admin"):
        return True
    return bool(actor.get("is_supporter") and _account_rank(target) < _account_rank(actor))


def _account_can_revoke(actor: dict[str, Any], target: dict[str, Any]) -> bool:
    if not target.get("is_approved") or target.get("is_banned") or target.get("is_admin"):
        return False
    return _account_can_moderate(actor, target)


def _public_account_fields(user: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": user.get("id"), "twitch_id": user.get("twitch_id"),
        "twitch_username": user.get("twitch_username"),
        "profile_image_url": user.get("profile_image_url"),
        "is_admin": bool(user.get("is_admin")),
        "is_supporter": bool(user.get("is_supporter")),
        "is_approved": bool(user.get("is_approved")),
        "is_banned": bool(user.get("is_banned")),
        "last_login": user.get("last_login"), "last_seen": user.get("last_seen"),
        "created_at": user.get("created_at"),
    }


def load_bridge_key() -> str:
    try:
        if BRIDGE_KEY_FILE.exists():
            value = BRIDGE_KEY_FILE.read_text(encoding="utf-8").strip()
            if len(value) >= 32:
                return value
        value = secrets.token_urlsafe(36)
        BRIDGE_KEY_FILE.write_text(value, encoding="utf-8")
        return value
    except Exception:
        logging.exception("Browser-Bridge-Schlüssel konnte nicht gespeichert werden")
        return secrets.token_urlsafe(36)


BRIDGE_KEY = load_bridge_key()


def extension_files() -> dict[str, str]:
    """Erzeugt die lokale Chromium-Erweiterung zur datensparsamen Browser-Bridge."""
    manifest = {
        "manifest_version": 3,
        "name": "Dropdex Kartenarchiv – Vollscan",
        "version": "3.0.0",
        "description": "Erfasst Kartendaten aus angemeldeten Dropdex-Ansichten.",
        "permissions": [],
        "host_permissions": ["https://dropdex.de/*", f"http://127.0.0.1:{PORT}/*"],
        "background": {"service_worker": "background.js"},
        "content_scripts": [
            {"matches": ["https://dropdex.de/*"], "js": ["main_hook.js"], "run_at": "document_start", "world": "MAIN"},
            {"matches": ["https://dropdex.de/*"], "js": ["content.js"], "run_at": "document_idle"},
        ],
    }
    background = r'''const ARCHIVE_URL = "http://127.0.0.1:8786/api/browser-data";
const ARCHIVE_KEY = "__ARCHIVE_KEY__";
chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!message || message.type !== "DROPDEX_ARCHIVE_CAPTURE") return;
  fetch(ARCHIVE_URL, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Archive-Key": ARCHIVE_KEY },
    body: JSON.stringify(message.payload)
  }).then(async r => {
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || ("HTTP " + r.status));
    sendResponse({ ok: true, data });
  }).catch(error => sendResponse({ ok: false, error: String(error) }));
  return true;
});
'''.replace("__ARCHIVE_KEY__", BRIDGE_KEY)

    main_hook = r'''(() => {
  if (window.__dropdexArchiveMainHookInstalled) return;
  window.__dropdexArchiveMainHookInstalled = true;
  const NAME_KEYS = ["name","title","card_name","cardName","display_name","displayName","card_title","cardTitle"];
  const ID_KEYS = ["card_id","cardId","id","uuid","uid"];
  const IMAGE_KEYS = ["image_url","imageUrl","image_path","imagePath","card_image","cardImage","thumbnail_url","thumbnailUrl","image","thumbnail","artwork","picture","src"];
  const RARITY_KEYS = ["rarity","rarity_name","rarityName","tier"];
  const pick = (o, keys) => {
    for (const k of keys) {
      const v=o?.[k];
      if (typeof v === "string" && v.trim()) return v.trim();
      if (typeof v === "number") return String(v);
      if (v && typeof v === "object") { const u=v.url||v.src||v.path; if(typeof u==="string" && u) return u; }
    }
    return "";
  };
  function extract(root) {
    const out=[]; const seen=new Set();
    const walk=(node, ctx={}, depth=0)=>{
      if (!node || depth>18 || out.length>=5000) return;
      if (Array.isArray(node)) { for (const v of node) walk(v,ctx,depth+1); return; }
      if (typeof node !== "object") return;
      const c={...ctx};
      const dn=pick(node,["deck_name","deckName","deck_title","deckTitle"]);
      const owner=pick(node,["streamer","owner","creator","username","channel"]);
      const did=pick(node,["deck_id","deckId"]);
      if(dn)c.deck_name=dn; if(owner)c.streamer=owner; if(did)c.deck_id=did;
      const name=pick(node,NAME_KEYS), id=pick(node,ID_KEYS), image=pick(node,IMAGE_KEYS), rarity=pick(node,RARITY_KEYS);
      const imageLooksCard = image && (/(?:card|media)/i.test(image) || /\.thumb\.(?:webp|png|jpe?g|avif)(?:\?|$)/i.test(image));
      const hasCardContext = !!(node.card_id||node.cardId||node.deck_id||node.deckId||node.position!==undefined||node.number!==undefined||node.index!==undefined);
      if (name && (imageLooksCard || (!!id && (rarity || hasCardContext)))) {
        const key=(id||"")+"|"+(image||"")+"|"+name+"|"+(c.deck_id||"");
        if(!seen.has(key)){seen.add(key); out.push({
          id: id, name, image_url: image, rarity, deck_id: c.deck_id || pick(node,["deck_id","deckId"]),
          deck_name: c.deck_name || "", streamer: c.streamer || "",
          index: Number(node.index||node.position||node.number||0)||0,
          expected_in_deck: Number(node.deck_size||node.deckSize||0)||0,
          quantity: Number(node.quantity??node.count??node.owned??node.amount??0)||0,
          is_ai: !!(node.is_ai||node.isAI||node.ai_generated),
          is_18_plus: !!(node.is_18_plus||node.is18Plus||node.adult), source: "Dropdex Browser-Netzwerk"
        });}
      }
      for (const [k,v] of Object.entries(node)) {
        const lower=k.toLowerCase();
        if (["password","token","access_token","refresh_token","authorization","email","session","cookie"].some(x=>lower.includes(x))) continue;
        walk(v,c,depth+1);
      }
    };
    walk(root); return out;
  }
  function publish(url, payload) {
    try { const records=extract(payload); if(!records.length) return;
      window.postMessage({__dropdex_archive_bridge__:true,url:String(url||location.href),records}, location.origin);
    } catch (_) {}
  }
  window.addEventListener("message", async event => {
    if (event.source !== window || event.origin !== location.origin) return;
    const d=event.data;
    if (!d || d.__dropdex_archive_fetch_request__ !== true || !d.request_id) return;
    try {
      const url = new URL(String(d.path || "/"), location.origin);
      if (url.origin !== location.origin) throw new Error("Fremde Domain gesperrt");
      const response = await fetch(url.href, {credentials:"include", cache:"no-store", headers:{"Accept":"text/html,application/xhtml+xml"}});
      const text = await response.text();
      window.postMessage({__dropdex_archive_fetch_response__:true, request_id:d.request_id, ok:response.ok, status:response.status, url:url.href, text:text.slice(0,18000000)}, location.origin);
    } catch (error) {
      window.postMessage({__dropdex_archive_fetch_response__:true, request_id:d.request_id, ok:false, status:0, error:String(error)}, location.origin);
    }
  });
  const originalFetch=window.fetch;
  if(originalFetch) window.fetch=function(...args){
    const result=originalFetch.apply(this,args);
    result.then(response=>{
      try { const arg=args[0]; const raw=(arg && typeof arg==="object" && arg.url)?arg.url:arg; const u=new URL(response.url || raw, location.href); if(u.origin!==location.origin) return;
        const ct=response.headers.get("content-type")||""; if(!/(json|javascript|text\/plain)/i.test(ct)) return;
        response.clone().text().then(text=>{if(!text||text.length>18000000)return;let data;try{data=JSON.parse(text);}catch(_){return;}publish(u.href,data);}).catch(()=>{});
      } catch(_){}
    }).catch(()=>{});
    return result;
  };
  const XHR=window.XMLHttpRequest;
  if(XHR){const open=XHR.prototype.open, send=XHR.prototype.send;XHR.prototype.open=function(method,url,...rest){this.__dropdexArchiveUrl=url;return open.call(this,method,url,...rest);};XHR.prototype.send=function(...args){this.addEventListener("load",()=>{try{const u=new URL(this.responseURL||this.__dropdexArchiveUrl,location.href);if(u.origin!==location.origin)return;let data=this.responseType==="json"?this.response:JSON.parse(this.responseText);publish(u.href,data);}catch(_){}} ,{once:true});return send.apply(this,args);};}
})();
'''

    content = r'''(() => {
  if (window.__dropdexArchiveContentInstalled) return;
  window.__dropdexArchiveContentInstalled = true;
  const pending = new Map();
  let lastDomSignature = "";
  let crawlStarted = false;
  let crawlStats = { profiles_total:0, profiles_done:0, profiles_reported:0, decks_total:0, decks_done:0, decks_incomplete:0, cards_expected_in_decks:0, cards_found_in_decks:0, failed_pages:0, expected_global:0, cards_seen:0, active_deck:"", active_deck_id:"", active_deck_expected:0, active_deck_found:0, phase:"Bereit" };
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  const clean = s => String(s || "").replace(/\s+/g," ").trim();
  function send(payload) {
    try { chrome.runtime.sendMessage({ type:"DROPDEX_ARCHIVE_CAPTURE", payload }, () => { void chrome.runtime.lastError; }); } catch (_) {}
  }
  function sendRecords(records, meta={}) {
    const list = Array.isArray(records) ? records : [];
    if (!list.length) { send({source_url:meta.source_url||location.href,page_url:location.href,kind:meta.kind||"crawl-progress",records:[],crawl:{...crawlStats,...(meta.crawl||{})}}); return; }
    for (let i=0;i<list.length;i+=180) {
      send({source_url:meta.source_url||location.href,page_url:location.href,kind:meta.kind||"deep-crawl",records:list.slice(i,i+180),crawl:{...crawlStats,...(meta.crawl||{})}});
    }
  }
  function pageFetch(path) {
    return new Promise((resolve,reject) => {
      const id = "ddx_" + Date.now().toString(36) + "_" + Math.random().toString(36).slice(2);
      const timer = setTimeout(() => { pending.delete(id); reject(new Error("Zeitüberschreitung beim Abruf: "+path)); }, 45000);
      pending.set(id, {resolve,reject,timer});
      window.postMessage({__dropdex_archive_fetch_request__:true,request_id:id,path:String(path)}, location.origin);
    });
  }
  window.addEventListener("message", event => {
    if (event.source !== window || event.origin !== location.origin) return;
    const d=event.data;
    if (d?.__dropdex_archive_fetch_response__ && d.request_id) {
      const item=pending.get(d.request_id); if(!item) return;
      clearTimeout(item.timer); pending.delete(d.request_id);
      if(d.ok) item.resolve({text:d.text||"",url:d.url||"",status:d.status||200});
      else item.reject(new Error(d.error||("HTTP "+d.status)));
      return;
    }
    if (d?.__dropdex_archive_bridge__===true && Array.isArray(d.records)) {
      sendRecords(d.records,{source_url:String(d.url||location.href),kind:"network-capture"});
    }
  });

  function absoluteImage(img, baseUrl) {
    const candidates=[img.currentSrc,img.src,img.getAttribute("src"),img.getAttribute("data-src"),img.getAttribute("data-original"),img.getAttribute("data-lazy-src"),img.getAttribute("data-image")];
    const srcset=img.getAttribute("srcset")||img.getAttribute("data-srcset");
    if(srcset) candidates.push(srcset.split(",").map(x=>x.trim().split(/\s+/)[0]).pop());
    const baseTag=img.ownerDocument?.querySelector?.("base[href]")?.getAttribute("href");
    let effectiveBase=baseTag?new URL(baseTag,baseUrl).href:(img.ownerDocument?.baseURI||baseUrl);
    if(!effectiveBase || effectiveBase==="about:blank") effectiveBase=baseUrl;
    for(const raw of candidates){
      if(!raw) continue;
      try { const u=new URL(raw,effectiveBase); if(u.protocol==="https:" && (/\.thumb\.(?:webp|png|jpe?g|avif)(?:$|\?)/i.test(u.href) || /\/media\/cards?\//i.test(u.pathname))) return u.href; } catch(_) {}
    }
    return "";
  }
  function cardContext(img) {
    let node=img, singleImageFallback="";
    for(let depth=0;node && depth<8;depth++,node=node.parentElement){
      const text=clean(node.textContent);
      const imgs=node.querySelectorAll ? node.querySelectorAll("img").length : 0;
      if(imgs===1 && text && text.length<900) return text;
      if(imgs===1 && text && !singleImageFallback) singleImageFallback=text;
    }
    return singleImageFallback || clean(img.parentElement?.textContent||"");
  }
  function parseDeckCards(html, pageUrl, deck) {
    const doc=new DOMParser().parseFromString(html,"text/html");
    if(!doc.querySelector("base[href]") && doc.head){const base=doc.createElement("base");base.href=pageUrl;doc.head.prepend(base);}
    const pageTitle=clean(doc.querySelector("h1,h2")?.textContent||"");
    if(pageTitle && pageTitle.length<180 && (!deck.name || /^Deck\s+[a-z0-9]/i.test(deck.name) || deck.name===deck.id) && !/dropdex|entdecken|übersicht/i.test(pageTitle)) deck.name=pageTitle;
    const bodyText=clean(doc.body?.textContent||"");
    const images=[...doc.querySelectorAll("img")];
    const cardImages=images.map(img=>({img,url:absoluteImage(img,pageUrl)})).filter(x=>x.url && clean(x.img.getAttribute("alt")||x.img.getAttribute("title")));
    const out=[]; const seenInDeck=new Set(); const positionTotals=new Map();
    for(const item of cardImages){
      const img=item.img, name=clean(img.getAttribute("alt")||img.getAttribute("title"));
      if(!name || name.length>240) continue;
      const context=cardContext(img);
      const pos=context.match(/(\d{1,3})\s*\/\s*(\d{1,3})/);
      const index=pos?Number(pos[1]):0;
      const total=pos?Number(pos[2]):0;
      if(total>0 && total<=200) positionTotals.set(total,(positionTotals.get(total)||0)+1);
      // Nur den kleinsten Kartencontainer verwenden. Der übergeordnete Deck-Wrapper
      // enthält oft andere Karten-Badges und darf niemals Menge/Seltenheit vererben.
      const allContext=context;
      const rarity=(allContext.match(/\b(Shiny|Legendary|Epic|Rare|Uncommon|Common)\b/i)||[])[1]||"Unbekannt";
      const srcPath=new URL(item.url).pathname.split("/").pop()||item.url;
      const hash=srcPath.replace(/\.thumb\.(?:webp|png|jpe?g|avif)$/i,"").replace(/\.(?:webp|png|jpe?g|avif)$/i,"");
      let siteId="", ancestor=img;
      for(let depth=0;ancestor && depth<6;depth++,ancestor=ancestor.parentElement){
        const imageCount=ancestor.querySelectorAll?ancestor.querySelectorAll("img").length:1;
        if(imageCount>1) break;
        for(const attr of ["data-card-id","data-cardid","data-card-uuid","data-uuid","data-id"]){
          const value=ancestor.getAttribute?.(attr);
          if(value && String(value).length<180){siteId=String(value).trim();break;}
        }
        if(siteId) break;
      }
      const assetKey=(hash||name.toLocaleLowerCase()).toLocaleLowerCase();
      const slotKey=siteId?"site:"+siteId:(index?"slot:"+index:"asset:"+assetKey);
      if(seenInDeck.has(slotKey)) continue;
      seenInDeck.add(slotKey);
      // Multiplikator nur als eigenes Badge erkennen. Das x am Ende eines Namens
      // wie "Annix18" ist KEINE Mengenangabe.
      const quantityMatch=allContext.match(/(?:×|(?:^|\s)x)\s*(\d+)(?=\s|$)/i);
      out.push({
        id:siteId||("asset:"+assetKey), site_id:siteId, asset_id:hash, name, image_url:item.url, rarity,
        deck_id:deck.id, site_deck_id:deck.id, deck_name:deck.name, streamer:deck.streamer,
        index, expected_in_deck:total||0,
        quantity:quantityMatch?Number(quantityMatch[1]):0,
        is_ai:/🤖|\bKI\b/i.test(allContext), is_18_plus:/18\s*\+|18-plus/i.test(allContext),
        source:"Dropdex Deck-Detailseite"
      });
    }
    let expected=0, bestCount=0;
    for(const [total,count] of positionTotals){if(count>bestCount || (count===bestCount && total>expected)){expected=total;bestCount=count;}}
    if(!expected){
      const counts=[...bodyText.matchAll(/\b(\d{1,3})\s+Karten?\b/gi)].map(m=>Number(m[1])).filter(n=>n>0&&n<=200);
      if(counts.length) expected=counts[0];
    }
    if(!expected) expected=out.reduce((m,r)=>Math.max(m,r.expected_in_deck||0),0);
    for(const record of out) record.expected_in_deck=expected||record.expected_in_deck||0;
    const positions=new Set(out.map(r=>r.index).filter(n=>n>0));
    const foundSlots=positions.size||out.length;
    return {records:out,expected,foundSlots,complete:!!expected&&foundSlots>=expected,htmlTitle:pageTitle||clean(doc.querySelector("h3")?.textContent||"")};
  }
  function getProfileLinks(doc) {
    const map=new Map();
    for(const a of doc.querySelectorAll('a[href*="/de/u/"]')){
      try {
        const u=new URL(a.getAttribute("href"),location.origin);
        const match=u.pathname.match(/^\/de\/u\/([^/]+)\/?$/i); if(!match) continue;
        const slug=decodeURIComponent(match[1]); if(!slug) continue;
        const key=slug.toLowerCase();
        if(!map.has(key)) map.set(key,{slug,url:`/de/u/${encodeURIComponent(slug)}?tab=discover&view=visitor`});
      } catch(_) {}
    }
    return [...map.values()];
  }
  function getDeckLinks(doc, streamer) {
    const map=new Map();
    for(const a of doc.querySelectorAll('a[href*="deck="],a[href*="/de/decks/"]')){
      try {
        const u=new URL(a.getAttribute("href"),location.origin);
        const pathMatch=u.pathname.match(/^\/de\/decks\/([a-z0-9_-]+)\/?$/i);
        const id=(pathMatch&&pathMatch[1])||u.searchParams.get("deck"); if(!id) continue;
        const text=clean(a.textContent||a.getAttribute("aria-label")||a.getAttribute("title"));
        const old=map.get(id)||{id,name:"",streamer,expected_cards:0};
        if(text && text.length<160 && !/\d+\s*\/\s*\d+/.test(text) && !/\bKarten\b/i.test(text)) old.name=text;
        old.url=`/de/decks/${encodeURIComponent(id)}`; map.set(id,old);
      } catch(_) {}
    }
    return [...map.values()].map(d=>({...d,name:d.name||"Deck "+d.id.slice(0,8)}));
  }
  function expectedGlobalFrom(text) {
    const m=clean(text).match(/[\d.,]+\s*\/\s*([\d.,]+)\s*Karten\s+gesammelt/i);
    if(!m) return 0;
    return Number(m[1].replace(/[.,]/g,""))||0;
  }
  async function runPool(items, concurrency, fn) {
    let cursor=0;
    const workers=Array.from({length:Math.min(concurrency,items.length)},async()=>{
      while(cursor<items.length){const i=cursor++; try{await fn(items[i],i);}catch(error){crawlStats.failed_pages++;sendRecords([],{kind:"crawl-progress",crawl:{phase:"Warnung: "+String(error).slice(0,130)}});} }
    });
    await Promise.all(workers);
  }
  async function deepScanCollection() {
    if(crawlStarted || !location.pathname.startsWith("/de/sammlung")) return;
    crawlStarted=true; crawlStats.phase="Lese Streamerübersicht"; sendRecords([],{kind:"crawl-start"});
    try {
      const originalPageText=clean(document.body?.textContent||"");
      let pageText=originalPageText; let profiles=getProfileLinks(document);
      try {
        const res=await pageFetch("/de/sammlung?view=all");
        if(res.status>=200 && res.status<300){
          const parsed=new DOMParser().parseFromString(res.text,"text/html");
          const fromFetch=getProfileLinks(parsed);
          const merged=new Map([...profiles,...fromFetch].map(x=>[x.slug.toLowerCase(),x])); profiles=[...merged.values()];
          pageText=clean(parsed.body?.textContent||pageText);
        }
      } catch(_) {}
      try {
        const streamerPage=await pageFetch("/de/decks?tab=streamers");
        if(streamerPage.status>=200 && streamerPage.status<300){
          const streamerDoc=new DOMParser().parseFromString(streamerPage.text,"text/html");
          const extra=getProfileLinks(streamerDoc);
          const merged=new Map([...profiles,...extra].map(x=>[x.slug.toLowerCase(),x])); profiles=[...merged.values()];
        }
      } catch(_) {}
      crawlStats.expected_global=expectedGlobalFrom(pageText)||expectedGlobalFrom(originalPageText);
      const reportedProfiles=(pageText.match(/(\d{1,4})\s+Streamer(?:innen)?/i)||originalPageText.match(/(\d{1,4})\s+Streamer(?:innen)?/i)||[])[1];
      crawlStats.profiles_reported=Number(reportedProfiles||0); crawlStats.profiles_total=profiles.length;
      if(!profiles.length) throw new Error("Keine Streamerprofile in der Sammlung gefunden. Bitte die angemeldete Dropdex-Sammlung öffnen.");
      crawlStats.phase="Lese Streamerprofile"; sendRecords([],{kind:"crawl-progress"});
      const allDecks=new Map();
      await runPool(profiles,3,async profile=>{
        const res=await pageFetch(profile.url);
        if(res.status<200 || res.status>=300) throw new Error(profile.slug+" Profil HTTP "+res.status);
        const doc=new DOMParser().parseFromString(res.text,"text/html");
        const decks=getDeckLinks(doc,profile.slug);
        for(const deck of decks){
          const old=allDecks.get(deck.id);
          if(!old || ((!old.name || /^Deck\s+/i.test(old.name)) && deck.name && !/^Deck\s+/i.test(deck.name))) allDecks.set(deck.id,deck);
        }
        crawlStats.profiles_done++; crawlStats.decks_total=allDecks.size;
        crawlStats.phase=`Streamer ${crawlStats.profiles_done}/${crawlStats.profiles_total} · ${allDecks.size} Decks entdeckt`;
        sendRecords([],{kind:"crawl-progress",source_url:res.url});
      });
      crawlStats.decks_total=allDecks.size;
      if(!allDecks.size) throw new Error("In den gelesenen Profilen wurden keine Deck-Links gefunden. Der Tiefenscan kann daher keine Vollständigkeit bestätigen.");
      crawlStats.phase="Lese einzelne Deckkarten"; sendRecords([],{kind:"crawl-progress"});
      const decks=[...allDecks.values()].sort((a,b)=>a.id.localeCompare(b.id));
      for(let deckIndex=0;deckIndex<decks.length;deckIndex++){
        const deck=decks[deckIndex]; crawlStats.active_deck=deck.name; crawlStats.active_deck_id=deck.id;
        crawlStats.active_deck_expected=Number(deck.expected_cards||0); crawlStats.active_deck_found=0;
        crawlStats.phase=`Deck ${deckIndex+1}/${decks.length}: ${deck.name} · Detailseite wird geöffnet`; sendRecords([],{kind:"crawl-progress"});
        let best=null, lastError="";
        for(let attempt=1;attempt<=3;attempt++){
          try{
            const res=await pageFetch(`/de/decks/${encodeURIComponent(deck.id)}`);
            if(res.status<200 || res.status>=300) throw new Error("HTTP "+res.status);
            const parsed=parseDeckCards(res.text,res.url,deck);
            if(!best || parsed.records.length>best.records.length) best=parsed;
            crawlStats.active_deck_found=best.records.length; crawlStats.active_deck_expected=best.expected||crawlStats.active_deck_expected;
            crawlStats.phase=`Deck ${deckIndex+1}/${decks.length}: ${deck.name} · ${best.records.length}/${best.expected||"?"} Karten · Versuch ${attempt}/3`;
            sendRecords(best.records,{kind:"deep-deck",source_url:res.url,crawl:{...crawlStats}});
            if(best.complete) break;
            lastError=`nur ${parsed.foundSlots||parsed.records.length}/${parsed.expected||"?"} Karten erkannt`;
          }catch(error){lastError=String(error).slice(0,180);}
          if(attempt<3) await sleep(900*attempt);
        }
        if(!best || !best.complete){
          try{
            const fallback=`/de/u/${encodeURIComponent(deck.streamer)}?tab=discover&deck=${encodeURIComponent(deck.id)}&view=visitor`;
            const res=await pageFetch(fallback);
            if(res.status>=200&&res.status<300){
              const parsed=parseDeckCards(res.text,res.url,deck);
              if(!best||parsed.records.length>best.records.length) best=parsed;
              if(parsed.records.length) sendRecords(parsed.records,{kind:"deep-deck",source_url:res.url,crawl:{...crawlStats}});
            }
          }catch(error){lastError=lastError||String(error).slice(0,180);}
        }
        const expected=best?best.expected||crawlStats.active_deck_expected:crawlStats.active_deck_expected;
        const found=best?(best.foundSlots||best.records.length):0;
        if(expected>0){crawlStats.cards_expected_in_decks+=expected; crawlStats.cards_found_in_decks+=Math.min(found,expected); if(found<expected)crawlStats.decks_incomplete++;}
        else{crawlStats.decks_incomplete++; lastError=lastError||"Soll-Kartenzahl der Deckseite nicht lesbar";}
        if(best&&best.records.length){crawlStats.cards_seen+=best.records.length; sendRecords(best.records,{kind:"deep-deck-final",source_url:`${location.origin}/de/decks/${encodeURIComponent(deck.id)}`,crawl:{...crawlStats}});}
        crawlStats.decks_done++;
        crawlStats.phase=expected&&found>=expected?`Deck ${deckIndex+1}/${decks.length} vollständig: ${deck.name} (${found}/${expected})`:`Deck ${deckIndex+1}/${decks.length} unvollständig: ${deck.name} (${found}/${expected||"?"})${lastError?" · "+lastError:""}`;
        sendRecords([],{kind:"crawl-progress"}); await sleep(220);
      }
      const profileGap=crawlStats.profiles_reported>0 && crawlStats.profiles_total<crawlStats.profiles_reported;
      const problems=crawlStats.failed_pages+crawlStats.decks_incomplete+(profileGap?1:0);
      crawlStats.phase=problems?`Tiefenscan mit Fehlern beendet: ${crawlStats.failed_pages} Seitenfehler, ${crawlStats.decks_incomplete} unvollständige Decks${profileGap?`, ${crawlStats.profiles_total}/${crawlStats.profiles_reported} Streamerprofile gefunden`:""}`:"Tiefenscan abgeschlossen";
      sendRecords([],{kind:"crawl-complete",crawl:{...crawlStats,completed_at:new Date().toISOString()}});
    } catch(error) {
      crawlStats.phase="Tiefenscan mit Fehlern beendet: "+String(error).slice(0,160); crawlStats.failed_pages++; sendRecords([],{kind:"crawl-error"});
    }
  }
  function scanDom() {
    const records=[]; const seen=new Set();
    for(const img of document.querySelectorAll("img")){
      const image_url=absoluteImage(img,location.href); const name=clean(img.getAttribute("alt")||img.getAttribute("title"));
      if(!image_url||!name||name.length>240) continue;
      const context=cardContext(img); const position=context.match(/(\d{1,3})\s*\/\s*(\d{1,3})/);
      const rarity=(context.match(/\b(Shiny|Legendary|Epic|Rare|Common)\b/i)||[])[1]||"Unbekannt";
      const key=image_url+"|"+name; if(seen.has(key)) continue; seen.add(key);
      const file=new URL(image_url).pathname.split("/").pop()||image_url;
      records.push({id:file.replace(/\.thumb\..*$/i,""),name,image_url,rarity,index:position?Number(position[1]):0,expected_in_deck:position?Number(position[2]):0,source:"Dropdex Seiteninhalt"});
    }
    if(records.length){const signature=records.map(x=>x.image_url).join("|"); if(signature!==lastDomSignature){lastDomSignature=signature;sendRecords(records,{kind:"dom-visible"});}}
  }
  scanDom();
  const observer=new MutationObserver(()=>{clearTimeout(window.__dropdexArchiveTimer);window.__dropdexArchiveTimer=setTimeout(scanDom,850);});
  observer.observe(document.documentElement,{childList:true,subtree:true,attributes:true,attributeFilter:["src","srcset","data-src"]});
  setInterval(scanDom,6000);
  if(location.pathname.startsWith("/de/sammlung")) setTimeout(deepScanCollection,1800);
  const canonicalDeckMatch=location.pathname.match(/^\/de\/decks\/([a-z0-9_-]+)\/?$/i);
  if(canonicalDeckMatch){
    setTimeout(()=>{
      try{
        const id=canonicalDeckMatch[1]; const heading=clean(document.querySelector("h1,h2")?.textContent||document.title||("Deck "+id));
        const body=clean(document.body?.textContent||""); const ownerMatch=body.match(/\bvon\s+([A-Za-z0-9_.$-]+)/i);
        const deck={id,name:heading,streamer:ownerMatch?ownerMatch[1]:"Unbekannt"};
        const parsed=parseDeckCards(document.documentElement.outerHTML,location.href,deck);
        crawlStats.decks_total=1; crawlStats.decks_done=parsed.complete?1:0; crawlStats.decks_incomplete=parsed.complete?0:1;
        crawlStats.active_deck=heading; crawlStats.active_deck_id=id; crawlStats.active_deck_expected=parsed.expected; crawlStats.active_deck_found=parsed.foundSlots||parsed.records.length;
        crawlStats.cards_expected_in_decks=parsed.expected; crawlStats.cards_found_in_decks=parsed.foundSlots||parsed.records.length;
        crawlStats.phase=parsed.complete?`Deck vollständig: ${heading} (${parsed.foundSlots}/${parsed.expected})`:`Deck unvollständig: ${heading} (${parsed.foundSlots}/${parsed.expected||"?"})`;
        sendRecords(parsed.records,{kind:"deep-deck-direct",source_url:location.href,crawl:{...crawlStats}});
      }catch(error){sendRecords([],{kind:"crawl-error",crawl:{phase:"Deckdetail-Scan fehlgeschlagen: "+String(error)}});}
    },900);
  }
  if(/^\/de\/u\//i.test(location.pathname) && !location.pathname.endsWith("/freeschok")){
    setTimeout(async()=>{
      try {
        const decks=getDeckLinks(document,location.pathname.split("/").pop());
        for(const deck of decks){
          const profile=location.pathname; const url=new URL(profile,location.origin);
          url.searchParams.set("tab","discover"); url.searchParams.set("deck",deck.id); url.searchParams.set("view","visitor");
          const res=await pageFetch(url.pathname+url.search); if(res.status<200||res.status>=300)continue;
          const parsed=parseDeckCards(res.text,res.url,deck); if(parsed.records.length)sendRecords(parsed.records,{kind:"profile-deck",source_url:res.url});
        }
      }catch(_){}
    },1500);
  }
})();
'''

    readme = (
        "Dropdex Kartenarchiv – Browser-Verbindung\n\n"
        "Installation in Chrome oder Edge:\n"
        "1. ZIP entpacken.\n"
        "2. chrome://extensions oder edge://extensions öffnen.\n"
        "3. Entwicklermodus einschalten.\n"
        "4. 'Entpackte Erweiterung laden' wählen und den Ordner dropdex_browser_bridge auswählen.\n"
        "5. Dropdex anmelden und /de/sammlung öffnen.\n\n"
        "Die Erweiterung überträgt erkannte Kartendaten an 127.0.0.1. Passwörter, Cookies und Tokens werden nicht übertragen.\n"
    )
    return {
        "manifest.json": json.dumps(manifest, ensure_ascii=False, indent=2),
        "background.js": background,
        "content.js": content,
        "main_hook.js": main_hook,
        "README.txt": readme,
    }


def ensure_browser_extension() -> None:
    BRIDGE_DIR.mkdir(parents=True, exist_ok=True)
    for name, content in extension_files().items():
        (BRIDGE_DIR / name).write_text(content, encoding="utf-8")


def make_extension_zip() -> bytes:
    ensure_browser_extension()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in BRIDGE_DIR.iterdir():
            if path.is_file():
                zf.write(path, arcname=f"dropdex_browser_bridge/{path.name}")
    return buffer.getvalue()

logging.basicConfig(
    filename=str(LOG_FILE),
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    encoding="utf-8",
)

STATE_LOCK = threading.RLock()
DB_LOCK = threading.RLock()
STATE: dict[str, Any] = {
    "status": "Bereit", "running": False, "progress": 0, "page": 0, "pages": 0,
    "message": "Bereit für die erste Synchronisierung.", "error": "", "last_sync": None,
    "new_cards": 0, "new_decks": 0, "total_decks": 0, "total_streamers": 0,
    "found_cards": 0, "expected_cards": 0, "coverage": 0,
    "source": "Öffentliche Dropdex-Übersicht", "deep_scan": False,
    "browser_login_required": False, "reported_card_total": 0,
    "browser_connected": False, "browser_capture_count": 0, "browser_received_cards": 0,
    "browser_last_capture": None, "browser_last_url": "", "deep_crawl": {},
    "expected_global_cards": 0,
}

EMPTY_DB: dict[str, Any] = {
    "version": 3, "last_sync": None, "total_decks_reported": 0,
    "total_streamers_reported": 0, "decks": [], "cards": [],
    "new_card_ids": [], "new_deck_ids": [], "warnings": [],
    "browser_last_capture": None, "browser_capture_count": 0,
    "browser_received_cards": 0, "deep_crawl": {}, "expected_global_cards": 0,
    "streamer_catalog": [],
    "stats": {},
}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def stable_id(*parts: Any) -> str:
    raw = "|".join(str(p or "") for p in parts)
    return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()[:16]


def safe_int(value: Any, default: int = 0) -> int:
    try:
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, str):
            value = value.strip().replace(".", "").replace(",", "") if re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", value.strip()) else value
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def clean_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def extract_site_deck_id(deck: dict[str, Any]) -> str:
    for key in ("site_deck_id", "deck_id"):
        value = clean_text(deck.get(key))
        if value and re.fullmatch(r"[A-Za-z0-9_-]{8,100}", value):
            return value
    for key in ("site_deck_href", "url"):
        value = clean_text(deck.get(key))
        if value:
            path = urllib.parse.urlparse(value).path
            match = re.search(r"/de/decks/([A-Za-z0-9_-]{8,100})/?$", path, re.I)
            if match:
                return match.group(1)
    return ""


def asset_fingerprint(value: Any) -> str:
    raw = clean_text(value)
    if not raw:
        return ""
    try:
        name = urllib.parse.urlparse(raw).path.rsplit("/", 1)[-1]
    except Exception:
        name = raw.rsplit("/", 1)[-1]
    name = re.sub(r"\.thumb(?=\.)", "", name, flags=re.I)
    name = re.sub(r"\.(?:webp|png|jpe?g|avif|gif)$", "", name, flags=re.I)
    return name.casefold() if name else ""


def _normalize_card_label(value: Any) -> str:
    """Normalize card names for conservative fallback matching only."""
    import unicodedata
    raw = unicodedata.normalize("NFKC", clean_text(value)).casefold()
    return re.sub(r"[^\w]+", "", raw, flags=re.UNICODE)


def card_asset_aliases(card: dict[str, Any]) -> set[str]:
    """Return every independently observed asset key, not just the first one.

    Different Dropdex endpoints can report different asset_id values for the same
    image URL. Keeping both keys prevents those cross-source entries becoming two
    global cards.
    """
    aliases: set[str] = set()
    for value in (card.get("asset_id"), card.get("assetId")):
        value = clean_text(value)
        if value:
            aliases.add("asset:" + value.casefold())
    for value in (card.get("asset_ids") if isinstance(card.get("asset_ids"), list) else []):
        value = clean_text(value)
        if value:
            aliases.add("asset:" + value.casefold())
    for value in (card.get("image_url"), card.get("imageUrl")):
        fp = asset_fingerprint(value)
        if fp:
            aliases.add("image:" + fp.casefold())
    for value in (card.get("image_fingerprints") if isinstance(card.get("image_fingerprints"), list) else []):
        value = clean_text(value)
        if value:
            aliases.add("image:" + value.casefold())
    return aliases


def card_site_aliases(card: dict[str, Any]) -> set[str]:
    aliases: set[str] = set()
    for value in (card.get("site_card_id"), card.get("site_id"), card.get("card_id")):
        value = clean_text(value)
        if value:
            aliases.add("site:" + value.casefold())
    for value in (card.get("site_card_ids") if isinstance(card.get("site_card_ids"), list) else []):
        value = clean_text(value)
        if value:
            aliases.add("site:" + value.casefold())
    return aliases


def card_archive_aliases(card: dict[str, Any]) -> set[str]:
    aliases = card_site_aliases(card) | card_asset_aliases(card)
    stored = card.get("_dedupe_aliases")
    if isinstance(stored, list):
        aliases.update(clean_text(x) for x in stored if clean_text(x))
    if not aliases:
        old_id = clean_text(card.get("id"))
        if old_id:
            aliases.add("legacy-id:" + old_id.casefold())
        else:
            name_key = _normalize_card_label(card.get("name"))
            rarity_key = normalize_rarity(card.get("rarity")) if "normalize_rarity" in globals() else clean_text(card.get("rarity"))
            if name_key and rarity_key:
                aliases.add("weak-label:" + name_key + "|" + rarity_key.casefold())
    return aliases


def card_archive_identity(card: dict[str, Any]) -> str:
    """Stable preferred key; global migration also reconciles all aliases."""
    site_ids = sorted(card_site_aliases(card))
    if site_ids:
        return stable_id("dropdex-site-card", site_ids[0])
    assets = sorted(card_asset_aliases(card))
    if assets:
        return stable_id("dropdex-card-asset", assets[0])
    return clean_text(card.get("id")) or stable_id("dropdex-card-fallback", _normalize_card_label(card.get("name")), card.get("rarity"))


def card_same_name_duplicate_candidates(cards: list[dict[str, Any]], limit: int = 100) -> dict[str, Any]:
    """Listiert gleichnamige Karten gleicher Seltenheit mit unterschiedlichen IDs.

    Das sind Prüf-Kandidaten, keine automatischen Lösch-/Merge-Kandidaten: zwei
    Dropdex-Karten können denselben Namen und dieselbe Seltenheit haben, aber
    unterschiedliche Editionen/Artwork besitzen. Ohne gleiche offizielle ID,
    Asset-ID oder Bild-Fingerprint werden sie deshalb nur zur Kontrolle angezeigt.
    """
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for card in cards:
        if not isinstance(card, dict):
            continue
        label = _normalize_card_label(card.get("name"))
        rarity = normalize_rarity(card.get("rarity"))
        if not label or not rarity or rarity == "Unbekannt":
            continue
        groups.setdefault((label, rarity.casefold()), []).append(card)

    candidates = []
    excess_records = 0
    for (label, rarity_key), records in groups.items():
        unique_ids = {clean_text(c.get("id")) for c in records if clean_text(c.get("id"))}
        if len(unique_ids) <= 1:
            continue
        rarity = normalize_rarity(records[0].get("rarity"))
        excess_records += max(0, len(unique_ids) - 1)
        variants = []
        for card in records[:12]:
            refs = card.get("deck_refs") if isinstance(card.get("deck_refs"), list) else []
            variants.append({
                "id": clean_text(card.get("id")),
                "name": clean_text(card.get("name")),
                "rarity": normalize_rarity(card.get("rarity")),
                "site_card_ids": sorted(card_site_aliases(card)),
                "asset_aliases": sorted(card_asset_aliases(card)),
                "image_url": clean_text(card.get("image_url")),
                "deck_count": len({clean_text(r.get("deck_id")) for r in refs if isinstance(r, dict) and clean_text(r.get("deck_id"))}),
                "decks": list(dict.fromkeys(clean_text(r.get("deck_name")) for r in refs if isinstance(r, dict) and clean_text(r.get("deck_name"))))[:6],
            })
        candidates.append({
            "name": clean_text(records[0].get("name")),
            "normalized_name": label,
            "rarity": rarity,
            "record_count": len(unique_ids),
            "possible_excess": max(0, len(unique_ids) - 1),
            "variants": variants,
            "review_reason": "Gleicher Kartenname und gleiche Seltenheit, aber keine gemeinsame starke Karten-ID/Asset-/Bildkennung.",
        })
    candidates.sort(key=lambda x: (-x["possible_excess"], x["name"].casefold(), x["rarity"].casefold()))
    return {
        "groups": len(candidates),
        "possible_excess_records": excess_records,
        "items": candidates[:max(1, min(500, limit))],
        "note": "Diese Treffer sind nur Verdachtsfälle. Sie werden nicht automatisch zusammengeführt. Sichere automatische Zusammenführungen erfolgen nur bei gleicher offizieller ID, konfliktfreier Asset-/Bildkennung oder exakt gleicher Deck-ID + Kartenposition + Name + Seltenheit.",
    }


def normalize_archive_db(db: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Migriert alte Datensätze zu global eindeutigen Karten und Deck-Referenzen."""
    changed = False
    raw_decks = db.get("decks") if isinstance(db.get("decks"), list) else []
    merged_decks: list[dict[str, Any]] = []
    by_site: dict[str, dict[str, Any]] = {}
    by_label: dict[tuple[str, str], dict[str, Any]] = {}
    deck_id_map: dict[str, str] = {}
    by_legacy: dict[str, dict[str, Any]] = {}

    for source in raw_decks:
        if not isinstance(source, dict):
            changed = True
            continue
        d = dict(source)
        old_id = clean_text(d.get("id"))
        site_id = extract_site_deck_id(d)
        title_key = clean_text(d.get("name")).casefold()
        owner_key = clean_text(d.get("streamer")).casefold()
        label_key = (title_key, owner_key) if title_key and owner_key else None
        key = "site:" + site_id if site_id else "legacy:" + (old_id or stable_id("legacy-deck", d.get("name"), d.get("streamer")))
        existing = by_site.get(key)
        if existing is None and label_key:
            candidate = by_label.get(label_key)
            if candidate is not None:
                candidate_site_id = extract_site_deck_id(candidate)
                if not site_id or not candidate_site_id:
                    existing = candidate
        if existing is None:
            if not old_id:
                d["id"] = stable_id("dropdex-deck", site_id) if site_id else stable_id("legacy-deck", d.get("name"), d.get("streamer"))
            merged_decks.append(d)
            by_site[key] = d
            existing = d
        else:
            changed = True
            for field in ("name", "streamer", "url", "site_deck_href", "scan_source", "deck_type", "is_event", "event_id", "event_name"):
                if d.get(field) and (not existing.get(field) or len(str(d.get(field))) > len(str(existing.get(field)))):
                    existing[field] = d[field]
            if site_id:
                existing["site_deck_id"] = site_id
                existing["site_deck_href"] = f"{BASE_URL}/de/decks/{urllib.parse.quote(site_id)}"
            existing["expected_cards"] = max(safe_int(existing.get("expected_cards")), safe_int(d.get("expected_cards")))
            existing["visible_cards"] = max(safe_int(existing.get("visible_cards")), safe_int(d.get("visible_cards")))
            existing["complete"] = bool(existing.get("complete") or d.get("complete"))
            existing["card_ids"] = list(dict.fromkeys((existing.get("card_ids") or []) + (d.get("card_ids") or [])))
        canonical_id = clean_text(existing.get("id"))
        if old_id:
            deck_id_map[old_id] = canonical_id
        if site_id:
            by_legacy[site_id] = existing
            by_site["site:" + site_id] = existing
            deck_id_map[site_id] = canonical_id
        if label_key:
            by_label[label_key] = existing

    raw_cards = db.get("cards") if isinstance(db.get("cards"), list) else []
    raw_card_count = len(raw_cards)
    prepared: list[dict[str, Any]] = []
    old_card_ids_by_index: list[str] = []
    alias_sets: list[set[str]] = []

    # First normalize every card's deck references, then join records by ALL known
    # stable aliases (site card ID, explicit asset ID, and image filename fingerprint).
    for source in raw_cards:
        if not isinstance(source, dict):
            changed = True
            continue
        c = dict(source)
        old_id = clean_text(c.get("id"))
        refs = c.get("deck_refs") if isinstance(c.get("deck_refs"), list) else []
        refs = [dict(x) for x in refs if isinstance(x, dict)]
        if "deck_refs" not in source:
            changed = True
        legacy_deck_id = clean_text(c.get("deck_id"))
        legacy_site_id = clean_text(c.get("site_deck_id"))
        if legacy_deck_id or legacy_site_id or c.get("deck_name"):
            refs.append({
                "deck_id": deck_id_map.get(legacy_deck_id, legacy_deck_id),
                "site_deck_id": legacy_site_id,
                "deck_name": clean_text(c.get("deck_name")),
                "streamer": clean_text(c.get("streamer")),
                "index": safe_int(c.get("index")),
                "expected_in_deck": safe_int(c.get("expected_in_deck")),
                "quantity": safe_int(c.get("quantity")),
            })
        normalized_refs: list[dict[str, Any]] = []
        ref_seen: set[tuple[str, int]] = set()
        for ref in refs:
            did = clean_text(ref.get("deck_id"))
            sid = clean_text(ref.get("site_deck_id"))
            if sid and sid in deck_id_map:
                did = deck_id_map[sid]
            elif did:
                did = deck_id_map.get(did, did)
            if not did and sid and sid in by_legacy:
                did = clean_text(by_legacy[sid].get("id"))
            ref["deck_id"] = did
            if did:
                key = (did, safe_int(ref.get("index")))
                if key not in ref_seen:
                    ref_seen.add(key)
                    normalized_refs.append(ref)
        if normalized_refs != (source.get("deck_refs") if isinstance(source.get("deck_refs"), list) else []):
            changed = True
        c["deck_refs"] = normalized_refs
        c["deck_ids"] = list(dict.fromkeys(clean_text(r.get("deck_id")) for r in normalized_refs if r.get("deck_id")))
        c["_legacy_ids"] = list(dict.fromkeys([old_id] + (source.get("_legacy_ids", []) if isinstance(source.get("_legacy_ids"), list) else [])))
        prepared.append(c)
        old_card_ids_by_index.append(old_id)
        alias_sets.append(card_archive_aliases(c))

    # Union-find verbindet nur belastbare Identitäten. Unterschiedliche offizielle
    # Dropdex-Karten-IDs dürfen nicht allein wegen eines gleichen Bildes verschmelzen.
    parent = list(range(len(prepared)))
    rank = [0] * len(prepared)
    component_site_ids: list[set[str]] = [
        {value.split(":", 1)[1] for value in card_site_aliases(card)}
        for card in prepared
    ]

    def find_root(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def safe_union(a: int, b: int) -> bool:
        ra, rb = find_root(a), find_root(b)
        if ra == rb:
            return False
        # Zwei verschiedene explizite Dropdex-Karten-IDs sind ein Konflikt.
        # Ein Datensatz ohne site-ID darf hingegen mit einem eindeutig passenden
        # Datensatz zusammengeführt werden.
        ids_a, ids_b = component_site_ids[ra], component_site_ids[rb]
        if ids_a and ids_b and ids_a.isdisjoint(ids_b):
            return False
        if rank[ra] < rank[rb]:
            ra, rb = rb, ra
        parent[rb] = ra
        component_site_ids[ra].update(component_site_ids[rb])
        component_site_ids[rb].clear()
        if rank[ra] == rank[rb]:
            rank[ra] += 1
        return True

    # Zuerst nach offizieller Karten-ID zusammenführen.
    alias_members: dict[str, list[int]] = {}
    for i, aliases in enumerate(alias_sets):
        for alias in aliases:
            if alias.startswith("weak-label:"):
                # Name + Seltenheit allein ist kein sicherer Dublettennachweis.
                continue
            alias_members.setdefault(alias, []).append(i)

    def merge_alias_bucket(alias: str, members: list[int]) -> None:
        if len(members) < 2:
            return
        if alias.startswith(("site:", "legacy-id:")):
            for item in members[1:]:
                safe_union(members[0], item)
            return
        # Assets/Bilddateien dürfen nur dann verbinden, wenn in der Gruppe nicht
        # mehrere verschiedene offizielle Karten-IDs vorkommen. Sonst könnten
        # unterschiedliche Dropdex-Karten dasselbe Artwork verwenden.
        explicit_ids = {site_id for item in members for site_id in component_site_ids[find_root(item)]}
        if len(explicit_ids) <= 1:
            for item in members[1:]:
                safe_union(members[0], item)
            return
        # Bei widersprüchlichen offiziellen IDs nur Datensätze derselben ID-Gruppe
        # zusammenführen; ID-lose Datensätze bleiben zur manuellen Prüfung separat.
        by_site: dict[tuple[str, ...], list[int]] = {}
        for item in members:
            site_ids = tuple(sorted(component_site_ids[find_root(item)]))
            if site_ids:
                by_site.setdefault(site_ids, []).append(item)
        for same_id_members in by_site.values():
            for item in same_id_members[1:]:
                safe_union(same_id_members[0], item)

    # Deterministische Reihenfolge: offizielle IDs vor Asset-/Bild-Aliassen.
    for alias in sorted(alias_members, key=lambda x: (0 if x.startswith("site:") else 1 if x.startswith("legacy-id:") else 2, x)):
        merge_alias_bucket(alias, alias_members[alias])

    # Zusätzliche sichere Regel: derselbe bestätigte Deck-Slot mit identischem
    # Kartennamen und derselben Seltenheit ist derselbe Katalogeintrag, auch wenn
    # zwei Dropdex-Endpunkte unterschiedliche Bild-/Asset-Dateinamen liefern.
    # Bei mehreren widersprüchlichen offiziellen Karten-IDs wird NICHT gemerged.
    slot_members: dict[tuple[str, int, str, str], list[int]] = {}
    for i, card in enumerate(prepared):
        name_key = _normalize_card_label(card.get("name"))
        rarity_key = normalize_rarity(card.get("rarity")).casefold()
        if not name_key or not rarity_key or rarity_key == "unbekannt":
            continue
        refs = card.get("deck_refs") if isinstance(card.get("deck_refs"), list) else []
        seen_slots: set[tuple[str, int, str, str]] = set()
        for ref in refs:
            if not isinstance(ref, dict):
                continue
            deck_key = clean_text(ref.get("site_deck_id") or ref.get("deck_id"))
            index = safe_int(ref.get("index"))
            if not deck_key or index <= 0:
                continue
            slot_key = (deck_key, index, name_key, rarity_key)
            if slot_key not in seen_slots:
                slot_members.setdefault(slot_key, []).append(i)
                seen_slots.add(slot_key)

    roots_before_slot_merge = len({find_root(i) for i in range(len(prepared))})
    for _slot_key, members in slot_members.items():
        unique_members = list(dict.fromkeys(members))
        if len(unique_members) < 2:
            continue
        ids_by_member = {item: tuple(sorted(component_site_ids[find_root(item)])) for item in unique_members}
        explicit_ids = {sid for ids in ids_by_member.values() for sid in ids}
        if len(explicit_ids) <= 1:
            for item in unique_members[1:]:
                safe_union(unique_members[0], item)
        else:
            # Unterschiedliche explizite IDs bleiben getrennt. Nur Datensätze,
            # die dieselbe explizite ID tragen, dürfen innerhalb des Slots mergen.
            buckets: dict[tuple[str, ...], list[int]] = {}
            for item, ids in ids_by_member.items():
                if ids:
                    buckets.setdefault(ids, []).append(item)
            for bucket in buckets.values():
                for item in bucket[1:]:
                    safe_union(bucket[0], item)
    roots_after_slot_merge = len({find_root(i) for i in range(len(prepared))})
    slot_duplicates_collapsed = max(0, roots_before_slot_merge - roots_after_slot_merge)

    groups: dict[int, list[int]] = {}
    for i in range(len(prepared)):
        groups.setdefault(find_root(i), []).append(i)

    merged_cards: list[dict[str, Any]] = []
    old_card_id_map: dict[str, str] = {}
    merged_record_count = 0

    for members in groups.values():
        records = [prepared[i] for i in members]
        if len(records) > 1:
            changed = True
            merged_record_count += len(records) - 1

        # Keep the richest representation as the base record.
        def richness(c: dict[str, Any]) -> tuple[int, int, str]:
            score = sum(bool(c.get(k)) for k in ("site_card_id", "asset_id", "image_url", "rarity", "deck_name", "streamer"))
            score += 2 if clean_text(c.get("rarity")) not in ("", "Unbekannt") else 0
            score += min(80, len(clean_text(c.get("name"))))
            return (score, len(c.get("deck_refs", [])), clean_text(c.get("id")))

        base = dict(max(records, key=richness))
        all_aliases: set[str] = set()
        all_site_ids: set[str] = set()
        all_asset_ids: set[str] = set()
        all_image_fps: set[str] = set()
        all_refs: list[dict[str, Any]] = []
        ref_by_key: dict[tuple[str, int], dict[str, Any]] = {}
        legacy_ids: set[str] = set()
        for c in records:
            all_aliases.update(card_archive_aliases(c))
            for sid in card_site_aliases(c):
                all_site_ids.add(sid.split(":", 1)[1])
            for asset_alias in card_asset_aliases(c):
                value = asset_alias.split(":", 1)[1]
                if asset_alias.startswith("asset:"):
                    all_asset_ids.add(value)
                elif asset_alias.startswith("image:"):
                    all_image_fps.add(value)
            legacy_ids.update(clean_text(x) for x in c.get("_legacy_ids", []) if clean_text(x))
            old = clean_text(c.get("id"))
            if old:
                legacy_ids.add(old)
            for ref in c.get("deck_refs", []) if isinstance(c.get("deck_refs"), list) else []:
                if not isinstance(ref, dict):
                    continue
                did = clean_text(ref.get("deck_id"))
                sid = clean_text(ref.get("site_deck_id"))
                idx = safe_int(ref.get("index"))
                key = (did, idx)
                previous_ref = ref_by_key.get(key)
                if previous_ref is None:
                    ref_by_key[key] = dict(ref)
                else:
                    # Fehlende Metadaten aus einem zweiten Datensatz ergänzen.
                    for field, value in ref.items():
                        if value not in (None, "", 0, "Unbekannt") and previous_ref.get(field) in (None, "", 0, "Unbekannt"):
                            previous_ref[field] = value
            # Fill gaps without overwriting an established non-empty value.
            for key, value in c.items():
                if key in {"id", "deck_refs", "deck_ids", "_legacy_ids", "_dedupe_aliases"}:
                    continue
                if value not in (None, "", 0, "Unbekannt") and base.get(key) in (None, "", 0, "Unbekannt"):
                    base[key] = value

        all_refs = list(ref_by_key.values())

        # The canonical ID is deterministic and independent of deck appearances.
        # Prefer the official card ID; otherwise use the normalized image asset.
        if all_site_ids:
            canonical_id = stable_id("dropdex-site-card", sorted(all_site_ids)[0])
        elif all_image_fps:
            canonical_id = stable_id("dropdex-card-asset", sorted(all_image_fps)[0])
        elif all_asset_ids:
            canonical_id = stable_id("dropdex-card-asset", sorted(all_asset_ids)[0])
        else:
            label = _normalize_card_label(base.get("name"))
            rarity = normalize_rarity(base.get("rarity"))
            canonical_id = stable_id("dropdex-card-fallback", label, rarity)

        base["id"] = canonical_id
        base["deck_refs"] = all_refs
        base["deck_ids"] = list(dict.fromkeys(clean_text(r.get("deck_id")) for r in all_refs if clean_text(r.get("deck_id"))))
        base["_legacy_ids"] = sorted(legacy_ids)
        base["_dedupe_aliases"] = sorted(all_aliases)
        if all_site_ids:
            base["site_card_id"] = sorted(all_site_ids)[0]
            base["site_card_ids"] = sorted(all_site_ids)
        if all_asset_ids:
            base["asset_id"] = sorted(all_asset_ids)[0]
            base["asset_ids"] = sorted(all_asset_ids)
        if all_image_fps:
            base["image_fingerprints"] = sorted(all_image_fps)
        merged_cards.append(base)
        for old_id in legacy_ids:
            if old_id:
                old_card_id_map[old_id] = canonical_id
        if clean_text(records[0].get("id")) != canonical_id or len(records) > 1:
            changed = True

    merged_cards.sort(key=lambda c: ((clean_text(c.get("name"))).casefold(), clean_text(c.get("rarity")).casefold(), clean_text(c.get("id"))))
    deck_by_id = {clean_text(d.get("id")): d for d in merged_decks}
    for d in merged_decks:
        d["card_ids"] = []
    deck_slots: dict[str, set[int]] = {}
    deck_card_ids: dict[str, set[str]] = {}
    for c in merged_cards:
        cid = clean_text(c.get("id"))
        for ref in c.get("deck_refs", []):
            if not isinstance(ref, dict):
                continue
            did = clean_text(ref.get("deck_id"))
            if did not in deck_by_id:
                continue
            deck_card_ids.setdefault(did, set()).add(cid)
            idx = safe_int(ref.get("index"))
            if idx > 0:
                deck_slots.setdefault(did, set()).add(idx)
    for did, d in deck_by_id.items():
        ids = sorted(deck_card_ids.get(did, set()))
        slots = deck_slots.get(did, set())
        visible = max(len(slots), len(ids))
        d["card_ids"] = ids
        if ids:
            d["visible_cards"] = visible
        d["complete"] = bool(safe_int(d.get("expected_cards")) > 0 and visible >= safe_int(d.get("expected_cards")))

    old_new_cards = db.get("new_card_ids", []) if isinstance(db.get("new_card_ids"), list) else []
    db["new_card_ids"] = list(dict.fromkeys(old_card_id_map.get(clean_text(x), clean_text(x)) for x in old_new_cards))
    old_new_decks = db.get("new_deck_ids", []) if isinstance(db.get("new_deck_ids"), list) else []
    db["new_deck_ids"] = list(dict.fromkeys(deck_id_map.get(clean_text(x), clean_text(x)) for x in old_new_decks))
    db["decks"] = merged_decks
    db["cards"] = merged_cards
    stats = db.setdefault("stats", {})
    if isinstance(stats, dict):
        stats["found_cards"] = len(merged_cards)
        stats["complete_decks"] = sum(1 for d in merged_decks if d.get("complete"))
        stats["partial_decks"] = sum(1 for d in merged_decks if not d.get("complete"))
    prior_report = db.get("dedupe_report") if isinstance(db.get("dedupe_report"), dict) else {}
    if merged_record_count > 0 or not prior_report:
        db["dedupe_report"] = {
            "input_records": raw_card_count,
            "unique_cards": len(merged_cards),
            "duplicates_collapsed": merged_record_count,
            "slot_duplicates_collapsed": slot_duplicates_collapsed,
            "updated_at": now_iso(),
            "method": "site-card-id + conflict-safe asset/image aliases + exact deck-slot/name/rarity; name-only matching excluded",
        }
        if merged_record_count > 0:
            changed = True
    else:
        db["dedupe_report"] = prior_report

    # Gleichnamige, gleich seltene Datensätze mit unterschiedlichen starken IDs
    # werden für die manuelle Prüfung ausgewiesen, aber niemals blind gemerged.
    candidate_report = card_same_name_duplicate_candidates(merged_cards, limit=100)
    dedupe = db.get("dedupe_report") if isinstance(db.get("dedupe_report"), dict) else {}
    for key in ("same_name_candidate_groups", "same_name_candidate_excess", "same_name_candidates", "same_name_candidate_note"):
        value = {
            "same_name_candidate_groups": candidate_report["groups"],
            "same_name_candidate_excess": candidate_report["possible_excess_records"],
            "same_name_candidates": candidate_report["items"],
            "same_name_candidate_note": candidate_report["note"],
        }[key]
        if dedupe.get(key) != value:
            dedupe[key] = value
            changed = True
    db["dedupe_report"] = dedupe
    return db, changed


def run_safe_card_dedupe() -> dict[str, Any]:
    """Führt die sichere Karten-Deduplizierung aus und sichert den Rohstand vorher."""
    with DB_LOCK:
        if not DB_FILE.exists():
            return {"ok": True, "before": 0, "after": 0, "removed": 0, "expected": 0, "over_expected": 0, "backup": "", "message": "Noch kein Kartenarchiv vorhanden."}
        raw = json.loads(DB_FILE.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("Die Kartenarchiv-Datei enthält kein gültiges JSON-Objekt.")
        before = len(raw.get("cards", [])) if isinstance(raw.get("cards"), list) else 0
        normalized, changed = normalize_archive_db(raw)
        after = len(normalized.get("cards", [])) if isinstance(normalized.get("cards"), list) else 0
        removed = max(0, before - after)
        backup_name = ""
        if changed and removed > 0:
            backup_path = DB_FILE.with_name(f"kartenarchiv.vor-sicherem-dedupe-{datetime.now():%Y%m%d-%H%M%S}.json")
            shutil.copy2(DB_FILE, backup_path)
            backup_name = backup_path.name
        if changed:
            temp = DB_FILE.with_suffix(".dedupe.tmp")
            temp.write_text(json.dumps(normalized, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            temp.replace(DB_FILE)
            rebuild = globals().get("schedule_search_index_rebuild")
            if callable(rebuild):
                rebuild()
        expected = safe_int(normalized.get("expected_global_cards"))
        remaining = normalized.get("dedupe_report", {}) if isinstance(normalized.get("dedupe_report"), dict) else {}
        candidates = safe_int(remaining.get("same_name_candidate_excess"))
        counts = catalog_card_counts(normalized)
        normalized_stats = normalized.get("stats", {}) if isinstance(normalized.get("stats"), dict) else {}
        catalog_after = counts["catalog_cards"] if (normalized_stats.get("catalog_primary_deck_ids") or normalized_stats.get("collection_catalog_ids")) else after
        unassigned = counts["unassigned_cards"]
        logging.info("Manuelle sichere Deduplizierung: %s -> %s Datensätze; %s Katalogkarten, %s nicht zugeordnet; %s zusammengeführt; Soll=%s", before, after, catalog_after, unassigned, removed, expected)
        return {
            "ok": True, "before": before, "after": after, "removed": removed,
            "catalog_after": catalog_after, "unassigned": unassigned,
            "expected": expected, "over_expected": max(0, catalog_after - expected) if expected else 0,
            "remaining_candidates": candidates, "backup": backup_name,
            "method": clean_text(remaining.get("method")),
            "message": (f"{removed} nachweisbare Dubletten zusammengeführt. " if removed else "Keine weiteren sicher nachweisbaren Dubletten gefunden. ")
                       + (f"Noch {max(0, after-expected)} über Soll; diese Datensätze brauchen eine genauere Prüfung." if expected and after > expected else "Der Bestand liegt jetzt nicht mehr über dem gemeldeten Sollbestand." if expected else "Kein offizieller Sollbestand verfügbar."),
        }


def load_db() -> dict[str, Any]:
    with DB_LOCK:
        if not DB_FILE.exists():
            return copy.deepcopy(EMPTY_DB)
        try:
            data = json.loads(DB_FILE.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Die Datenbank enthält kein JSON-Objekt.")
            for key, value in EMPTY_DB.items():
                if key not in data:
                    data[key] = copy.deepcopy(value)
            if not isinstance(data.get("decks"), list):
                data["decks"] = []
            if not isinstance(data.get("cards"), list):
                data["cards"] = []
            raw_card_count = len(data.get("cards", []))
            data, normalized = normalize_archive_db(data)
            if normalized:
                # Vor einer automatischen Bereinigung einmal den unveränderten Stand sichern.
                if len(data.get("cards", [])) < raw_card_count:
                    backup = DB_FILE.with_name(f"kartenarchiv.vor-dedupe-{datetime.now():%Y%m%d-%H%M%S}.json")
                    if not backup.exists():
                        shutil.copy2(DB_FILE, backup)
                temp = DB_FILE.with_suffix(".migrating.tmp")
                temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                temp.replace(DB_FILE)
                logging.info(
                    "Archivdaten normalisiert: %s eindeutige Karten, %s zusammengeführte Mehrfachdatensätze, %s eindeutige Decks",
                    len(data.get("cards", [])), safe_int(dedupe_report.get("duplicates_collapsed")), len(data.get("decks", []))
                )
            return data
        except Exception as exc:
            logging.exception("Datenbank konnte nicht gelesen werden")
            broken = DB_FILE.with_name(f"kartenarchiv.broken-{datetime.now():%Y%m%d-%H%M%S}.json")
            try:
                DB_FILE.replace(broken)
            except OSError:
                pass
            db = copy.deepcopy(EMPTY_DB)
            db["warnings"].append(f"Alte Datenbank war beschädigt: {exc}")
            return db


def save_db(db: dict[str, Any]) -> None:
    with DB_LOCK:
        temp = DB_FILE.with_suffix(".tmp")
        # Kompaktes JSON reduziert Schreibzeit und Dateigröße bei häufigen Scanner-Updates.
        temp.write_text(json.dumps(db, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        temp.replace(DB_FILE)


def read_db_snapshot() -> dict[str, Any]:
    """Schneller, nur lesender DB-Snapshot. Aufrufende Funktionen dürfen ihn nicht verändern."""
    provider = globals().get("_DB_READ_SNAPSHOT_PROVIDER")
    if callable(provider):
        return provider()
    return load_db()


def set_state(**kwargs: Any) -> None:
    with STATE_LOCK:
        STATE.update(kwargs)


def canonical_url(value: str | None, base: str = BASE_URL) -> str | None:
    if not value:
        return None
    value = value.strip()
    if not value or value.startswith(("data:", "javascript:", "blob:")):
        return None
    try:
        url = urllib.parse.urljoin(base, value)
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return None
        return url
    except Exception:
        return None


class ScraperTaskManager:
    """Gemeinsamer Abruf-Koordinator für Katalog-, User- und Sammlungs-Scraper.

    Die einzelnen Scraper behalten ihre eigenen Warteschlangen und Lebenszyklen.
    Dieser Manager begrenzt aber global gleichzeitige Dropdex-Abrufe und taktet
    deren Start, damit mehrere Worker sich nicht gegenseitig überlasten.
    """
    def __init__(self, max_concurrent: int = 2, min_start_interval: float = 0.45) -> None:
        self.max_concurrent = max(1, int(max_concurrent))
        self.min_start_interval = max(0.0, float(min_start_interval))
        self._slots = threading.BoundedSemaphore(self.max_concurrent)
        self._lock = threading.RLock()
        self._pace_lock = threading.Lock()
        self._last_start = 0.0
        self._queued = 0
        self._active: dict[str, int] = {}
        self._completed: dict[str, int] = {}
        self._errors: dict[str, int] = {}
        self._last_task = ""
        self._last_started_at: str | None = None
        self._last_duration_ms = 0
        self._total = 0
        self._jobs: list[dict[str, Any]] = []
        self._recovered_jobs = 0
        # Global pause: laufende HTTP-Anfragen dürfen sauber enden; neue Abrufe warten.
        self._resume_event = threading.Event()
        self._resume_event.set()
        self._paused = False
        self._paused_at: str | None = None
        self.reload_jobs()

    def _persist_jobs_locked(self) -> None:
        TASK_QUEUE_FILE.parent.mkdir(parents=True, exist_ok=True)
        temp = TASK_QUEUE_FILE.with_suffix(TASK_QUEUE_FILE.suffix + ".tmp")
        temp.write_text(json.dumps({"version": 1, "updated_at": now_iso(), "jobs": self._jobs[-1500:]}, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, TASK_QUEUE_FILE)

    def reload_jobs(self) -> None:
        """Lädt offene Aufgaben; vor einem früheren Absturz laufende Aufgaben werden erneut eingereiht."""
        with self._lock:
            loaded: list[dict[str, Any]] = []
            if TASK_QUEUE_FILE.exists():
                try:
                    data = json.loads(TASK_QUEUE_FILE.read_text(encoding="utf-8"))
                    raw_jobs = data.get("jobs", []) if isinstance(data, dict) else []
                    for raw in raw_jobs[-1500:]:
                        if not isinstance(raw, dict) or not raw.get("id") or not raw.get("category"):
                            continue
                        job = dict(raw)
                        if job.get("status") in {"queued", "running"}:
                            if job.get("status") == "running":
                                self._recovered_jobs += 1
                            job["status"] = "queued"
                            job["recovered"] = True
                            job.pop("started_at", None)
                        loaded.append(job)
                except Exception:
                    logging.exception("Persistente Scraper-Aufgaben konnten nicht geladen werden")
            pending = [job for job in loaded if job.get("status") in {"queued", "running"}]
            completed = [job for job in loaded if job.get("status") not in {"queued", "running"}]
            self._jobs = pending + completed[-500:]
            self._persist_jobs_locked()

    def enqueue_job(self, category: str, payload: str, priority: bool = False) -> dict[str, Any] | None:
        """Persistiert eine Aufgabe; manuelle Profilprüfungen erhalten Vorrang vor Routine-Scans."""
        category = clean_text(category)[:48] or "unknown"
        payload = clean_text(payload)[:1800]
        if not payload:
            return None
        with self._lock:
            existing = next((job for job in self._jobs if job.get("category") == category and job.get("payload") == payload and job.get("status") in {"queued", "running"}), None)
            if existing:
                if priority and existing.get("status") == "queued" and not existing.get("priority"):
                    existing["priority"] = True
                    existing["requested_manually"] = True
                    existing["priority_at"] = now_iso()
                    self._persist_jobs_locked()
                return dict(existing)
            job = {"id": secrets.token_urlsafe(12), "category": category, "payload": payload,
                   "status": "queued", "created_at": now_iso(), "recovered": False,
                   "priority": bool(priority), "requested_manually": bool(priority)}
            self._jobs.append(job)
            pending = [entry for entry in self._jobs if entry.get("status") in {"queued", "running"}]
            # Priorisierte Aufgaben stehen vor Routineaufgaben; die Reihenfolge innerhalb
            # derselben Priorität bleibt stabil und nachvollziehbar.
            pending.sort(key=lambda entry: (not bool(entry.get("priority")), entry.get("priority_at") or entry.get("created_at") or ""))
            completed = [entry for entry in self._jobs if entry.get("status") not in {"queued", "running"}]
            self._jobs = pending + completed[-500:]
            self._persist_jobs_locked()
            return dict(job)

    def claim_job(self, category: str) -> dict[str, Any] | None:
        with self._lock:
            candidates = [(index, entry) for index, entry in enumerate(self._jobs)
                          if entry.get("category") == category and entry.get("status") == "queued"]
            if not candidates:
                return None
            index, job = min(candidates, key=lambda pair: (
                not bool(pair[1].get("priority")),
                pair[1].get("priority_at") or pair[1].get("created_at") or "",
                pair[0],
            ))
            job["status"] = "running"
            job["started_at"] = now_iso()
            self._persist_jobs_locked()
            return dict(job)

    def complete_job(self, job_id: str, success: bool = True, message: str = "") -> None:
        with self._lock:
            job = next((entry for entry in self._jobs if entry.get("id") == job_id), None)
            if not job:
                return
            job["status"] = "completed" if success else "failed"
            job["completed_at"] = now_iso()
            if message:
                job["message"] = clean_text(message)[:240]
            self._persist_jobs_locked()

    def pending_jobs(self, category: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(job) for job in self._jobs if job.get("status") == "queued" and (category is None or job.get("category") == category)]

    def pause_all(self) -> dict[str, Any]:
        with self._lock:
            self._paused = True
            self._paused_at = now_iso()
            self._resume_event.clear()
            return {"paused": True, "active": sum(self._active.values()), "queued": self._queued}

    def resume_all(self) -> dict[str, Any]:
        with self._lock:
            self._paused = False
            self._paused_at = None
            self._resume_event.set()
            return {"paused": False, "active": sum(self._active.values()), "queued": self._queued}

    def _acquire(self, category: str) -> float:
        category = clean_text(category)[:48] or "unknown"
        with self._lock:
            self._queued += 1
        self._slots.acquire()
        with self._lock:
            self._queued = max(0, self._queued - 1)
        try:
            # Ein laufender Abruf wird nicht abgebrochen. Neue Seiten warten,
            # bis der Nutzer die Suche ausdrücklich fortsetzt.
            self._resume_event.wait()
            with self._pace_lock:
                self._resume_event.wait()
                now = time.monotonic()
                wait = self.min_start_interval - (now - self._last_start)
                if wait > 0:
                    time.sleep(wait)
                self._resume_event.wait()
                self._last_start = time.monotonic()
            with self._lock:
                self._active[category] = self._active.get(category, 0) + 1
                self._last_task = category
                self._last_started_at = datetime.now().astimezone().isoformat(timespec="seconds")
                self._total += 1
            return time.monotonic()
        except Exception:
            self._slots.release()
            raise

    def _release(self, category: str, started: float, failed: bool = False) -> None:
        category = clean_text(category)[:48] or "unknown"
        duration = max(0, int((time.monotonic() - started) * 1000))
        with self._lock:
            self._active[category] = max(0, self._active.get(category, 1) - 1)
            if self._active[category] == 0:
                self._active.pop(category, None)
            target = self._errors if failed else self._completed
            target[category] = target.get(category, 0) + 1
            self._last_duration_ms = duration
        self._slots.release()

    @contextmanager
    def task(self, category: str):
        started = self._acquire(category)
        failed = False
        try:
            yield
        except Exception:
            failed = True
            raise
        finally:
            self._release(category, started, failed)

    @asynccontextmanager
    async def async_task(self, category: str):
        started = await asyncio.to_thread(self._acquire, category)
        failed = False
        try:
            yield
        except Exception:
            failed = True
            raise
        finally:
            self._release(category, started, failed)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            categories = sorted(set(self._active) | set(self._completed) | set(self._errors))
            return {
                "max_concurrent": self.max_concurrent, "min_start_interval": self.min_start_interval,
                "queued": self._queued, "active": sum(self._active.values()),
                "active_by_category": dict(self._active),
                "completed_by_category": dict(self._completed), "errors_by_category": dict(self._errors),
                "total_started": self._total, "last_task": self._last_task,
                "last_started_at": self._last_started_at, "last_duration_ms": self._last_duration_ms,
                "persistent_pending": len([job for job in self._jobs if job.get("status") == "queued"]),
                "persistent_pending_by_category": {category: sum(1 for job in self._jobs if job.get("status") == "queued" and job.get("category") == category) for category in sorted({job.get("category") for job in self._jobs if job.get("status") == "queued"})},
                "recovered_jobs": self._recovered_jobs,
                "paused": self._paused,
                "paused_at": self._paused_at,
                "categories": categories,
            }


SCRAPER_TASK_MANAGER = ScraperTaskManager(max_concurrent=2, min_start_interval=0.45)


def fetch_html(url: str) -> str:
    request = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "de-DE,de;q=0.9,en;q=0.7",
        "Cache-Control": "no-cache",
    })
    with SCRAPER_TASK_MANAGER.task("catalog"):
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            content_type = response.headers.get("Content-Type", "")
            if "text/html" not in content_type and "application/xhtml" not in content_type:
                raise RuntimeError(f"Unerwarteter Inhaltstyp von Dropdex: {content_type}")
            raw = response.read(12 * 1024 * 1024)
            charset_match = re.search(r"charset=([\w.-]+)", content_type, re.I)
            charset = charset_match.group(1) if charset_match else "utf-8"
            return raw.decode(charset, errors="replace")


def parse_total_counts(soup: BeautifulSoup) -> tuple[int, int]:
    text = clean_text(soup.get_text(" ", strip=True))
    streamer = decks = 0
    m = re.search(r"([\d.,]+)\s*Streamer\s*[·|]\s*([\d.,]+)\s*Decks", text, re.I)
    if m:
        streamer = safe_int(m.group(1))
        decks = safe_int(m.group(2))
    if not decks:
        m = re.search(r"Alle\s+([\d.,]+)\s+Decks", text, re.I)
        if m:
            decks = safe_int(m.group(1))
    return streamer, decks


def find_card_images(container: Any) -> list[Any]:
    found = []
    seen: set[str] = set()
    for img in container.find_all("img"):
        candidates = [img.get("src"), img.get("data-src"), img.get("data-original"), img.get("data-lazy-src"), img.get("data-image")]
        srcset = img.get("srcset") or img.get("data-srcset")
        if srcset:
            candidates.extend(part.strip().split(" ")[0] for part in str(srcset).split(","))
        for candidate in candidates:
            url = canonical_url(candidate)
            if url and "/media/cards/" in urllib.parse.urlparse(url).path and url not in seen:
                found.append((img, url)); seen.add(url); break
    for anchor in container.find_all("a", href=True):
        url = canonical_url(anchor.get("href"))
        if url and "/media/cards/" in urllib.parse.urlparse(url).path and url not in seen:
            found.append((anchor.find("img"), url)); seen.add(url)
    return found


def rarity_from_node(node: Any) -> str:
    """Liest Seltenheit aus der nächsten Einzelkarten-Hülle, nie aus Nachbarkarten."""
    known = ("Shiny", "Legendary", "Epic", "Rare", "Uncommon", "Common")
    if node is None:
        return "Unbekannt"
    current = node
    for depth in range(7):
        if current is None:
            break
        attrs = getattr(current, "attrs", {}) or {}
        try:
            image_count = len(current.find_all("img")) + (1 if getattr(current, "name", None) == "img" else 0)
        except Exception:
            image_count = 0
        # Ab einem Container mit mehreren Karten ist der Kontext nicht mehr eindeutig.
        if depth > 0 and image_count > 1:
            break
        if isinstance(attrs, dict):
            for key in ("data-rarity", "data-card-rarity", "rarity", "aria-label", "title"):
                value = clean_text(attrs.get(key, ""))
                if value:
                    for word in known:
                        if re.search(rf"(?<!\w){word}(?!\w)", value, re.I):
                            return word
            classes = attrs.get("class", [])
            if not isinstance(classes, list):
                classes = [classes]
            class_text = " ".join(clean_text(x) for x in classes)
            for word in known:
                if re.search(rf"(?:^|[-_\s]){word}(?:$|[-_\s])", class_text, re.I):
                    return word
        try:
            txt = clean_text(current.get_text(" ", strip=True))
        except Exception:
            txt = ""
        for word in known:
            if re.search(rf"(?<!\w){word}(?!\w)", txt, re.I):
                return word
        current = getattr(current, "parent", None)
    return "Unbekannt"

def find_card_index(node: Any) -> tuple[int, int]:
    current = node
    for _ in range(4):
        if current is None:
            break
        match = re.search(r"(\d{1,3})\s*/\s*(\d{1,3})", clean_text(current.get_text(" ", strip=True)))
        if match:
            return safe_int(match.group(1)), safe_int(match.group(2))
        current = getattr(current, "parent", None)
    return 0, 0


def card_flags(node: Any) -> tuple[bool, bool]:
    current = node
    combined = ""
    for _ in range(4):
        if current is None:
            break
        combined += " " + clean_text(current.get_text(" ", strip=True))
        current = getattr(current, "parent", None)
    return ("🤖" in combined or re.search(r"\bKI\b", combined) is not None,
            "18+" in combined.lower() or "18-plus" in combined.lower())


def parse_decks_from_page(html: str, page_number: int, *, deck_type: str = "regular", event_id: str = "", event_name: str = "", streamer_name: str = "") -> tuple[list[dict[str, Any]], int, int, list[str]]:
    soup = BeautifulSoup(html, "html.parser")
    total_streamers, total_decks = parse_total_counts(soup)
    decks: list[dict[str, Any]] = []
    warnings: list[str] = []
    seen_decks: set[str] = set()
    for heading in soup.find_all(["h1", "h2", "h3", "h4"]):
        name = clean_text(heading.get_text(" ", strip=True))
        # Auf /de/s/<slug> ist h1 der Streamername, kein Decktitel. Nur
        # die darunterliegenden Decküberschriften gehören in die Deckliste.
        if streamer_name and name.casefold() == clean_text(streamer_name).casefold():
            continue
        if not name or len(name) > 160:
            continue
        container = None
        expected = 0
        images: list[Any] = []
        for parent in list(heading.parents)[:7]:
            text = clean_text(parent.get_text(" ", strip=True))
            count_match = re.search(r"(\d{1,3})\s*Karten?\b", text, re.I)
            if count_match:
                # Nie einen übergeordneten Profil-/Gridcontainer verwenden, der
                # mehrere Decküberschriften enthält. Sonst könnten Vorschaukarten
                # verschiedener Streamer-Decks dem ersten Deck zugeordnet werden.
                contained_headings = parent.find_all(["h1", "h2", "h3", "h4"])
                if len(contained_headings) > 1:
                    continue
                maybe_images = find_card_images(parent)
                if maybe_images and len(maybe_images) <= 40:
                    container, expected, images = parent, safe_int(count_match.group(1)), maybe_images
                    break
        if container is None or not images or len(images) > 40 or expected < 1 or expected > 100:
            continue
        owner = clean_text(streamer_name) or "Unbekannt"
        detected_event_name = clean_text(event_name)
        has_event_marker = deck_type == "event"
        for line in container.stripped_strings:
            line = clean_text(line)
            event_match = re.search(r"🎪\s*(.+)$", line)
            if event_match:
                has_event_marker = True
                detected_event_name = detected_event_name or clean_text(event_match.group(1))
            if line.lower().startswith("von "):
                owner_line = line[4:].strip()
                # Dropdex kennzeichnet Eventdecks direkt hinter dem Streamernamen:
                # z. B. "von Streamer🎪 Weihnachten 2026".
                owner_event_match = re.search(r"🎪\s*(.+)$", owner_line)
                if owner_event_match:
                    has_event_marker = True
                    detected_event_name = detected_event_name or clean_text(owner_event_match.group(1))
                    owner_line = owner_line[:owner_event_match.start()].strip()
                owner_line = re.split(r"\s+[·•|]\s+", owner_line, maxsplit=1)[0].strip()
                owner = owner_line or owner
        deck_id = stable_id("deck", name.casefold(), owner.casefold())
        site_deck_id = ""
        site_deck_href = ""
        for anchor in container.find_all("a", href=True):
            href = canonical_url(anchor.get("href")) or ""
            parsed_href = urllib.parse.urlsplit(href)
            query = urllib.parse.parse_qs(parsed_href.query)
            deck_match = re.search(r"/de/decks/([a-z0-9_-]+)", parsed_href.path, re.I)
            candidate_id = deck_match.group(1) if deck_match else clean_text((query.get("deck") or [""])[0])
            if candidate_id and re.fullmatch(r"[A-Za-z0-9_-]{8,100}", candidate_id) and not site_deck_id:
                site_deck_id = candidate_id
                site_deck_href = f"{BASE_URL}/de/decks/{urllib.parse.quote(candidate_id)}"
        if not site_deck_id:
            # Einige Dropdex-Ansichten halten die kanonische ID nur in data-Attributen.
            for element in [container, *container.find_all(True)]:
                for attr in ("data-deck-id", "data-deckid", "data-deck", "data-collection-id"):
                    candidate_id = clean_text(element.get(attr)) if hasattr(element, "get") else ""
                    if candidate_id and re.fullmatch(r"[A-Za-z0-9_-]{8,100}", candidate_id):
                        site_deck_id = candidate_id
                        site_deck_href = f"{BASE_URL}/de/decks/{urllib.parse.quote(candidate_id)}"
                        break
                if site_deck_id:
                    break
        if site_deck_id:
            deck_id = stable_id("dropdex-site-deck", site_deck_id)
        if deck_id in seen_decks:
            continue
        seen_decks.add(deck_id)
        deck_cards: list[dict[str, Any]] = []
        seen_cards: set[str] = set()
        for img_node, image_url in images:
            card_name = ""
            if img_node is not None:
                card_name = clean_text(img_node.get("alt") or img_node.get("title") or "")
                if not card_name:
                    parent_a = img_node.find_parent("a")
                    if parent_a:
                        card_name = clean_text(parent_a.get("aria-label") or parent_a.get("title") or "")
            if not card_name:
                anchor = container.find("a", href=image_url)
                card_name = clean_text(anchor.get_text(" ", strip=True)) if anchor else ""
            if not card_name:
                card_name = "Unbenannte Karte"
            node = img_node if img_node is not None else container.find("a", href=image_url)
            rarity = rarity_from_node(node) if node is not None else "Unbekannt"
            card_index, _ = find_card_index(node) if node is not None else (0, 0)
            is_ai, is_18 = card_flags(node) if node is not None else (False, False)
            card_id = stable_id("card", image_url, card_name.casefold())
            if card_id in seen_cards:
                continue
            seen_cards.add(card_id)
            asset_id = asset_fingerprint(image_url)
            deck_cards.append({
                "id": card_id, "asset_id": asset_id, "name": card_name, "rarity": rarity,
                "image_url": image_url, "deck_id": deck_id, "site_deck_id": site_deck_id,
                "deck_name": name, "streamer": owner, "index": card_index,
                "expected_in_deck": expected, "is_ai": is_ai, "is_18_plus": is_18,
                "source": "Öffentlicher Katalog",
            })
        decks.append({
            "id": deck_id, "site_deck_id": site_deck_id, "site_deck_href": site_deck_href,
            "name": name, "streamer": owner, "expected_cards": expected,
            "visible_cards": len(deck_cards), "complete": len(deck_cards) >= expected,
            "page": page_number, "cards": deck_cards,
            "url": site_deck_href or f"{DECKS_URL}?tab=all&page={page_number}",
            "deck_type": "event" if has_event_marker else deck_type,
            "is_event": bool(has_event_marker),
            "event_id": clean_text(event_id),
            "event_name": detected_event_name,
        })
    if not decks:
        warnings.append(f"Auf Seite {page_number} wurde kein Deck-Container erkannt. Möglicherweise hat Dropdex die Seitenstruktur geändert.")
    return decks, total_streamers, total_decks, warnings


def parse_catalog_deck_targets(html: str, page_number: int, *, deck_type: str = "regular",
                               event_id: str = "", event_name: str = "") -> list[dict[str, Any]]:
    """Fallback-Parser: sammelt kanonische Deck-IDs auch dann, wenn Kartencontainer nicht parsebar sind."""
    soup = BeautifulSoup(html, "html.parser")
    found: dict[str, dict[str, Any]] = {}
    for anchor in soup.find_all("a", href=True):
        href = canonical_url(str(anchor.get("href") or ""), DECKS_URL)
        if not href:
            continue
        parsed = urllib.parse.urlsplit(href)
        query = urllib.parse.parse_qs(parsed.query)
        match = re.search(r"/de/decks/([A-Za-z0-9_-]{8,100})/?$", parsed.path, re.I)
        deck_id = match.group(1) if match else clean_text((query.get("deck") or [""])[0])
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", deck_id or ""):
            continue

        container = anchor
        heading_name = ""
        for parent in list(anchor.parents)[:9]:
            headings = [h for h in parent.find_all(["h1", "h2", "h3", "h4"]) if clean_text(h.get_text(" ", strip=True))]
            if len(headings) == 1:
                container = parent
                heading_name = clean_text(headings[0].get_text(" ", strip=True))
                break
        context = clean_text(container.get_text(" ", strip=True))
        name = heading_name or clean_text(anchor.get("aria-label") or anchor.get("title") or anchor.get_text(" ", strip=True))
        name = re.sub(r"\s+\d{1,3}\s*/\s*\d{1,3}.*$", "", name).strip()
        name = re.sub(r"\s+\d{1,3}\s+Karten?.*$", "", name, flags=re.I).strip()
        owner = "Unbekannt"
        for line in container.stripped_strings:
            line = clean_text(line)
            if line.casefold().startswith("von "):
                owner_raw = line[4:].strip()
                owner_raw = re.split(r"🎪|\s+[·•|]\s+", owner_raw, maxsplit=1)[0].strip()
                owner = owner_raw or owner
                break
        if owner == "Unbekannt":
            owner_match = re.search(r"\bvon\s+([^·•🎪]+)", context, re.I)
            if owner_match:
                owner = clean_text(owner_match.group(1))[:120] or owner
        is_event = deck_type == "event" or "🎪" in context
        event_label = clean_text(event_name)
        if not event_label:
            event_match = re.search(r"🎪\s*(.+?)(?:\s+\d+\s+Decks?|$)", context, re.I)
            if event_match:
                event_label = clean_text(event_match.group(1))
        total_match = re.search(r"(\d{1,3})\s+Karten?\b", context, re.I)
        expected = safe_int(total_match.group(1)) if total_match else 0
        item = {
            "id": stable_id("dropdex-site-deck", deck_id),
            "site_deck_id": deck_id,
            "site_deck_href": f"{BASE_URL}/de/decks/{urllib.parse.quote(deck_id)}",
            "name": name[:180] or ("Deck " + deck_id[:8]),
            "streamer": owner[:160],
            "expected_cards": expected,
            "visible_cards": 0,
            "complete": False,
            "page": page_number,
            "cards": [],
            "url": f"{BASE_URL}/de/decks/{urllib.parse.quote(deck_id)}",
            "deck_type": "event" if is_event else deck_type,
            "is_event": bool(is_event),
            "event_id": clean_text(event_id),
            "event_name": event_label,
        }
        old = found.get(deck_id)
        if old is None or (old.get("streamer") == "Unbekannt" and owner != "Unbekannt"):
            found[deck_id] = item
    return list(found.values())


def image_url_from_value(value: Any) -> str | None:
    if isinstance(value, dict):
        value = next((value.get(k) for k in ("url", "src", "path", "image_url", "imageUrl") if value.get(k)), None)
    if not isinstance(value, str):
        return None
    url = canonical_url(value)
    if not url:
        return None
    path = urllib.parse.urlparse(url).path.lower()
    if "/media/cards/" in path or ("/cards/" in path and path.endswith((".webp", ".png", ".jpg", ".jpeg", ".avif"))):
        return url
    return None


def cards_from_json_payload(payload: Any, source_url: str = "") -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    name_keys = ("name", "title", "card_name", "cardName", "card_title", "cardTitle", "display_name", "displayName")
    image_keys = ("image_url", "imageUrl", "img_url", "image_path", "card_image", "cardImage", "image", "thumbnail_url", "thumbnailUrl", "thumbnail", "thumb", "art", "artwork", "front_image", "frontImage", "picture")
    rarity_keys = ("rarity", "rarity_name", "rarityName", "tier")

    def walk(node: Any, inherited: dict[str, Any] | None = None, depth: int = 0) -> None:
        if depth > 24:
            return
        if isinstance(node, dict):
            context = dict(inherited or {})
            for k in ("deck_name", "deckName", "streamer", "owner", "deck_id", "deckId"):
                if node.get(k) is not None:
                    context[k] = node.get(k)
            name = next((node.get(k) for k in name_keys if isinstance(node.get(k), (str, int)) and str(node.get(k)).strip()), None)
            image = next((image_url_from_value(node.get(k)) for k in image_keys if image_url_from_value(node.get(k))), None)
            if name is not None and image:
                key = str(node.get("id") or node.get("card_id") or node.get("cardId") or image)
                card_id = stable_id("dropdex-json-card", key, image)
                if card_id not in seen:
                    seen.add(card_id)
                    rarity = clean_text(next((node.get(k) for k in rarity_keys if node.get(k)), "Unbekannt"))
                    if rarity.upper() in {"LEGENDARY", "EPIC", "RARE", "COMMON"}:
                        rarity = rarity.title()
                    found.append({
                        "id": card_id, "name": clean_text(name), "rarity": rarity, "image_url": image,
                        "deck_id": str(node.get("deck_id") or node.get("deckId") or context.get("deck_id") or ""),
                        "deck_name": clean_text(node.get("deck_name") or node.get("deckName") or context.get("deck_name") or "Katalog / Sammlung"),
                        "streamer": clean_text(node.get("streamer") or node.get("owner") or context.get("streamer") or context.get("owner") or "Unbekannt"),
                        "index": safe_int(node.get("index") or node.get("position") or node.get("number")),
                        "expected_in_deck": safe_int(node.get("deck_size") or node.get("deckSize")),
                        "is_ai": bool(node.get("is_ai") or node.get("isAI") or node.get("ai_generated")),
                        "is_18_plus": bool(node.get("is_18_plus") or node.get("is18Plus") or node.get("adult")),
                        "source": "Dropdex-Datenantwort (JSON)", "source_url": source_url,
                    })
            for value in node.values():
                walk(value, context, depth + 1)
        elif isinstance(node, list):
            for value in node:
                walk(value, inherited, depth + 1)
    walk(payload)
    return found


def json_payloads_from_html(html: str) -> list[Any]:
    soup = BeautifulSoup(html, "html.parser")
    payloads: list[Any] = []
    decoder = json.JSONDecoder()
    markers = ("__NEXT_DATA__", "__NUXT__", "__INITIAL_STATE__", "initialState", "window.__DATA__")
    for script in soup.find_all("script"):
        content = (script.string or script.get_text("", strip=False) or "").strip()
        if not content or len(content) > 25_000_000:
            continue
        script_type = clean_text(script.get("type", "")).lower()
        parsed = False
        if "json" in script_type or content[:1] in "{[":
            try:
                payloads.append(json.loads(content)); parsed = True
            except Exception:
                pass
        if not parsed:
            for marker in markers:
                marker_at = content.find(marker)
                if marker_at < 0:
                    continue
                assign_at = content.find("=", marker_at + len(marker))
                if assign_at < 0:
                    continue
                start_at = min((p for p in (content.find("{", assign_at + 1), content.find("[", assign_at + 1)) if p >= 0), default=-1)
                if start_at < 0:
                    continue
                try:
                    value, _end = decoder.raw_decode(content[start_at:]); payloads.append(value); parsed = True; break
                except Exception:
                    continue
    return payloads


def parse_pagination_total(html: str, fallback_decks: int = 0, page_size: int = 20) -> int:
    text = clean_text(BeautifulSoup(html, "html.parser").get_text(" ", strip=True))
    match = re.search(r"Seite\s+\d+\s*/\s*(\d+)", text, re.I)
    if match:
        return max(1, min(MAX_CATALOG_PAGES, safe_int(match.group(1), 1)))
    if fallback_decks and page_size:
        return max(1, min(MAX_CATALOG_PAGES, math.ceil(fallback_decks / page_size)))
    return 1


def normalize_rarity(value: Any) -> str:
    raw = clean_text(value).upper()
    mapping = {
        "COMMON": "Common", "NORMAL": "Common", "GEWÖHNLICH": "Common",
        "UNCOMMON": "Uncommon", "UNGEWÖHNLICH": "Uncommon",
        "RARE": "Rare", "SELTEN": "Rare", "EPIC": "Epic", "EPISCH": "Epic",
        "LEGENDARY": "Legendary", "LEGENDÄR": "Legendary", "LEGENDARY_CARD": "Legendary",
        "SHINY": "Shiny", "GLÄNZEND": "Shiny",
    }
    return mapping.get(raw, clean_text(value) or "Unbekannt")


def merge_browser_capture(payload: Any) -> dict[str, Any]:
    """Speichert jede Karte nur einmal global und verwaltet Deck-Auftritte separat."""
    if not isinstance(payload, dict):
        raise ValueError("Ungültiger Browser-Datensatz")
    source_url = clean_text(payload.get("source_url"))[:1800]
    page_url = clean_text(payload.get("page_url"))[:1800]
    if source_url and not source_url.startswith("https://dropdex.de/"):
        source_url = ""
    if page_url and not page_url.startswith("https://dropdex.de/"):
        page_url = ""
    raw_records = payload.get("records")
    if not isinstance(raw_records, list):
        raise ValueError("Der Browser hat keine Kartenliste übermittelt")

    db = load_db()
    crawl = payload.get("crawl") if isinstance(payload.get("crawl"), dict) else {}
    if crawl:
        previous = db.get("deep_crawl") if isinstance(db.get("deep_crawl"), dict) else {}
        previous.update({k: v for k, v in crawl.items() if isinstance(v, (str, int, float, bool)) or v is None})
        db["deep_crawl"] = previous
        expected_global = safe_int(crawl.get("expected_global"))
        if expected_global > 0:
            db["expected_global_cards"] = expected_global

    cards: list[dict[str, Any]] = db.setdefault("cards", [])
    decks: list[dict[str, Any]] = db.setdefault("decks", [])
    decks_by_site = {extract_site_deck_id(d): d for d in decks if extract_site_deck_id(d)}
    decks_by_id = {clean_text(d.get("id")): d for d in decks if d.get("id")}
    decks_by_label = {}
    for d in decks:
        title = clean_text(d.get("name")).casefold()
        owner = clean_text(d.get("streamer")).casefold()
        if title and owner and not extract_site_deck_id(d):
            decks_by_label[(title, owner)] = d

    def resolve_deck(site_deck_id: str, deck_title: str, owner: str, expected_count: int) -> str:
        if not site_deck_id:
            return ""
        existing = decks_by_site.get(site_deck_id)
        title_key, owner_key = deck_title.casefold(), owner.casefold()
        if existing is None and title_key and owner_key:
            existing = decks_by_label.get((title_key, owner_key))
        if existing is None:
            internal_id = stable_id("dropdex-site-deck", site_deck_id)
            existing = {
                "id": internal_id, "site_deck_id": site_deck_id,
                "site_deck_href": f"{BASE_URL}/de/decks/{urllib.parse.quote(site_deck_id)}",
                "name": deck_title or ("Deck " + site_deck_id[:8]), "streamer": owner or "Unbekannt",
                "expected_cards": expected_count, "visible_cards": 0, "complete": False,
                "page": 0, "card_ids": [], "cards": [],
                "url": f"{BASE_URL}/de/decks/{urllib.parse.quote(site_deck_id)}",
                "scan_source": "Angemeldeter Standardbrowser",
            }
            decks.append(existing)
        else:
            existing["site_deck_id"] = site_deck_id
            existing["site_deck_href"] = f"{BASE_URL}/de/decks/{urllib.parse.quote(site_deck_id)}"
            existing["url"] = existing["site_deck_href"]
            if deck_title:
                existing["name"] = deck_title
            if owner:
                existing["streamer"] = owner
            existing["expected_cards"] = max(safe_int(existing.get("expected_cards")), expected_count)
            existing["scan_source"] = "Angemeldeter Standardbrowser"
        decks_by_site[site_deck_id] = existing
        decks_by_id[clean_text(existing.get("id"))] = existing
        if title_key and owner_key:
            decks_by_label[(title_key, owner_key)] = existing
        return clean_text(existing.get("id"))

    by_id = {clean_text(c.get("id")): c for c in cards if c.get("id")}
    by_site_card = {clean_text(c.get("site_card_id")): c for c in cards if c.get("site_card_id")}
    by_asset = {}
    by_image = {}
    for c in cards:
        asset = clean_text(c.get("asset_id")) or asset_fingerprint(c.get("image_url"))
        if asset:
            by_asset[asset.casefold()] = c
        if c.get("image_url"):
            fp = asset_fingerprint(c.get("image_url"))
            if fp:
                by_image[fp] = c

    received = added = updated = 0
    new_ids = set(db.get("new_card_ids", []))
    batch_seen: set[tuple[str, str, int]] = set()
    for raw in raw_records[:2000]:
        if not isinstance(raw, dict):
            continue
        name = clean_text(raw.get("name") or raw.get("title") or raw.get("card_name"))[:240]
        if not name or name.casefold() in {"dropdex", "karten", "sammlung"}:
            continue
        image_url = canonical_url(raw.get("image_url") or raw.get("imageUrl") or raw.get("image"))
        site_card_id = clean_text(raw.get("site_id") or raw.get("card_id") or raw.get("cardId"))[:160]
        asset_id = clean_text(raw.get("asset_id"))[:180] or asset_fingerprint(image_url)
        site_deck_id = clean_text(raw.get("site_deck_id") or raw.get("deck_id") or raw.get("deckId"))[:160]
        if not site_deck_id:
            for candidate_url in (source_url, page_url):
                path = urllib.parse.urlparse(candidate_url).path
                match = re.search(r"/de/decks/([A-Za-z0-9_-]{8,100})/?$", path, re.I)
                if match:
                    site_deck_id = match.group(1)
                    break
        deck_name = clean_text(raw.get("deck_name") or raw.get("deckName"))[:240]
        streamer = clean_text(raw.get("streamer") or raw.get("owner"))[:160]
        rarity = normalize_rarity(raw.get("rarity"))
        index = safe_int(raw.get("index") or raw.get("position") or raw.get("number"))
        expected = safe_int(raw.get("expected_in_deck") or raw.get("deck_size") or raw.get("deckSize"))
        quantity = safe_int(raw.get("quantity") or raw.get("count") or raw.get("owned") or raw.get("amount"))
        deck_id = resolve_deck(site_deck_id, deck_name, streamer, expected) if site_deck_id else ""
        if not site_card_id and not asset_id and (rarity == "Unbekannt" or not deck_id or not index):
            continue
        if site_card_id:
            identity = stable_id("dropdex-site-card", site_card_id)
        elif asset_id:
            identity = stable_id("dropdex-card-asset", asset_id.casefold())
        else:
            identity = stable_id("dropdex-card-slot", site_deck_id or deck_id, index, name.casefold(), rarity)
        batch_key = (identity, deck_id, index)
        if batch_key in batch_seen:
            continue
        batch_seen.add(batch_key)

        card = by_id.get(identity) or (by_site_card.get(site_card_id) if site_card_id else None)
        if card is None and asset_id:
            card = by_asset.get(asset_id.casefold())
        if card is None and image_url:
            card = by_image.get(asset_fingerprint(image_url))
        if card is None and deck_id and not asset_id and not site_card_id:
            card = next((c for c in cards if clean_text(c.get("deck_id")) == deck_id and clean_text(c.get("name")).casefold() == name.casefold()), None)

        ref = {
            "deck_id": deck_id, "site_deck_id": site_deck_id,
            "deck_name": deck_name, "streamer": streamer,
            "index": index, "expected_in_deck": expected, "quantity": quantity,
        }
        record = {
            "id": identity, "site_card_id": site_card_id, "asset_id": asset_id,
            "name": name, "rarity": rarity, "image_url": image_url or "",
            "deck_id": deck_id, "site_deck_id": site_deck_id,
            "deck_name": deck_name or "Dropdex-Katalog", "streamer": streamer or "Unbekannt",
            "index": index, "expected_in_deck": expected, "quantity": quantity,
            "is_ai": bool(raw.get("is_ai") or raw.get("isAI")),
            "is_18_plus": bool(raw.get("is_18_plus") or raw.get("is18Plus")),
            "source": "Angemeldeter Standardbrowser", "source_url": source_url or page_url,
            "captured_at": now_iso(),
        }
        if card is None:
            card = record
            card["deck_refs"] = []
            card["deck_ids"] = []
            cards.append(card)
            by_id[identity] = card
            added += 1
            new_ids.add(identity)
        else:
            for key, value in record.items():
                if key in {"id", "deck_id", "deck_name", "streamer", "index", "quantity", "site_deck_id"}:
                    continue
                if value not in (None, "", 0, "Unbekannt") and card.get(key) in (None, "", 0, "Unbekannt"):
                    card[key] = value
            if not card.get("image_url") and image_url:
                card["image_url"] = image_url
            if not card.get("rarity") or card.get("rarity") == "Unbekannt":
                card["rarity"] = rarity
            if site_card_id and not card.get("site_card_id"):
                card["site_card_id"] = site_card_id
            if asset_id and not card.get("asset_id"):
                card["asset_id"] = asset_id
            updated += 1

        refs = card.setdefault("deck_refs", [])
        if not isinstance(refs, list):
            refs = []
            card["deck_refs"] = refs
        ref_key = (deck_id, index)
        if deck_id and not any((clean_text(r.get("deck_id")), safe_int(r.get("index"))) == ref_key for r in refs if isinstance(r, dict)):
            refs.append(ref)
        ids = card.setdefault("deck_ids", [])
        if deck_id and deck_id not in ids:
            ids.append(deck_id)
        if deck_id and not card.get("deck_id"):
            card.update({"deck_id": deck_id, "deck_name": deck_name, "streamer": streamer, "index": index, "site_deck_id": site_deck_id})
        if site_card_id:
            by_site_card[site_card_id] = card
        if asset_id:
            by_asset[asset_id.casefold()] = card
        if image_url:
            fp = asset_fingerprint(image_url)
            if fp:
                by_image[fp] = card
        by_id[clean_text(card.get("id"))] = card
        received += 1

    deck_cards: dict[str, set[str]] = {}
    deck_slots: dict[str, set[int]] = {}
    deck_expected: dict[str, int] = {}
    for card in cards:
        for ref in card.get("deck_refs", []) if isinstance(card.get("deck_refs"), list) else []:
            if not isinstance(ref, dict):
                continue
            did = clean_text(ref.get("deck_id"))
            if not did:
                continue
            deck_cards.setdefault(did, set()).add(clean_text(card.get("id")))
            slot = safe_int(ref.get("index"))
            if slot > 0:
                deck_slots.setdefault(did, set()).add(slot)
            deck_expected[did] = max(deck_expected.get(did, 0), safe_int(ref.get("expected_in_deck")))
    for did, deck in decks_by_id.items():
        ids = deck_cards.get(did, set())
        slots = deck_slots.get(did, set())
        expected_count = max(safe_int(deck.get("expected_cards")), deck_expected.get(did, 0))
        if expected_count:
            deck["expected_cards"] = expected_count
        deck["card_ids"] = sorted(ids)
        deck["visible_cards"] = max(len(slots), len(ids))
        deck["complete"] = bool(expected_count and deck["visible_cards"] >= expected_count)
        if deck.get("site_deck_id"):
            deck["site_deck_href"] = f"{BASE_URL}/de/decks/{urllib.parse.quote(deck['site_deck_id'])}"
            deck["url"] = deck["site_deck_href"]

    db["cards"] = cards
    db["new_card_ids"] = sorted(new_ids)
    db["browser_last_capture"] = now_iso()
    if received or raw_records:
        db["browser_capture_count"] = safe_int(db.get("browser_capture_count")) + 1
    db["browser_received_cards"] = safe_int(db.get("browser_received_cards")) + received
    db["browser_last_url"] = page_url or source_url
    db["browser_kind"] = clean_text(payload.get("kind"))[:40]
    stats = db.setdefault("stats", {})
    stats["found_cards"] = len(cards)
    stats["complete_decks"] = sum(1 for d in decks if d.get("complete"))
    stats["partial_decks"] = sum(1 for d in decks if not d.get("complete"))
    stats["browser_capture_count"] = db.get("browser_capture_count", 0)
    stats["browser_received_cards"] = db.get("browser_received_cards", 0)
    stats["expected_global_cards"] = safe_int(db.get("expected_global_cards"))
    db["last_sync"] = db.get("last_sync") or now_iso()
    db, _ = normalize_archive_db(db)
    save_db(db)

    deep_crawl = db.get("deep_crawl", {}) if isinstance(db.get("deep_crawl"), dict) else {}
    phase = clean_text(deep_crawl.get("phase"))
    set_state(
        browser_connected=True, browser_capture_count=db.get("browser_capture_count", 0),
        browser_received_cards=db.get("browser_received_cards", 0), browser_last_capture=db["browser_last_capture"],
        browser_last_url=db["browser_last_url"], found_cards=len(db.get("cards", [])),
        new_cards=len(db.get("new_card_ids", [])), deep_crawl=deep_crawl,
        expected_global_cards=safe_int(db.get("expected_global_cards")),
        message=(f"Dropdex-Tiefenscan: {phase}" if phase else f"Browser-Verbindung: {received} Karteneinträge empfangen ({added} neu, {updated} ergänzt)."),
    )
    logging.info("Browser-Capture: %s empfangen, %s global neu, %s ergänzt; Quelle=%s", received, added, updated, source_url)
    return {"received": received, "added": added, "updated": updated, "total": len(db.get("cards", [])), "deep_crawl": deep_crawl}




def parse_streamer_profile_links(html: str) -> list[dict[str, Any]]:
    """Liest Streamerlinks und ihren nicht verbindlichen Listen-Zähler.

    Der Streamer-Tab kann weniger Decks ausweisen als das individuelle Profil,
    weil die Profilseite zusätzlich Eventdecks meldet. Der Listen-Zähler dient
    deshalb nur zur Diagnose, nicht als veröffentlichte Gesamtzahl.
    """
    soup = BeautifulSoup(html, "html.parser")
    found: dict[str, dict[str, Any]] = {}
    for anchor in soup.find_all("a", href=True):
        href = urllib.parse.urljoin(DECKS_URL, str(anchor.get("href") or ""))
        parsed = urllib.parse.urlsplit(href)
        match = re.fullmatch(r"/de/s/([A-Za-z0-9_.-]{1,100})/?", parsed.path, re.I)
        if not match:
            continue
        slug = match.group(1)
        label = clean_text(anchor.get_text(" ", strip=True))
        count_match = re.search(r"([\d.,]+)\s+Decks?\b", label, re.I)
        listed_decks = safe_int(count_match.group(1)) if count_match else None
        streamer_name = re.split(r"\s+\d+\s+Decks?\b", label, maxsplit=1, flags=re.I)[0].strip()
        streamer_name = re.sub(r"\s*[·•].*$", "", streamer_name).strip() or slug
        found.setdefault(slug.casefold(), {
            "slug": slug,
            "name": streamer_name[:160],
            "url": f"{BASE_URL}/de/s/{urllib.parse.quote(slug)}",
            "listed_decks": listed_decks,
        })
    return list(found.values())


def parse_streamer_profile_summary(html: str, profile: dict[str, Any] | None = None) -> dict[str, Any]:
    """Liest den offiziellen Zähler "N veröffentlichte Decks" im Profilkopf.

    Dieser Zähler wird als maßgeblicher Profil-Gesamtwert verwendet; lokale
    Parser-Funde und die kleinere Zahl aus dem Streamer-Index bleiben getrennte
    Diagnosewerte. Eventdecks sind enthalten, sofern Dropdex sie veröffentlicht.
    """
    soup = BeautifulSoup(html, "html.parser")
    text = clean_text(soup.get_text(" ", strip=True))
    heading_node = soup.find(["h1", "h2"])
    heading = clean_text(heading_node.get_text(" ", strip=True)) if heading_node else ""
    match = re.search(
        r"([\d.,]+)\s+veröffentlicht\w*\s+Decks?\b(?:\s*[·|•]\s*([\d.,]+)\s+Karten?\b)?",
        text, re.I,
    )
    if not match:
        match = re.search(r"([\d.,]+)\s+veröffentlich\w*\s+Decks?\b", text, re.I)
    return {
        "name": heading or clean_text((profile or {}).get("name")),
        "reported_decks": safe_int(match.group(1)) if match else None,
        "reported_cards": safe_int(match.group(2)) if match and match.lastindex and match.lastindex >= 2 and match.group(2) else None,
        "count_source": "Dropdex-Profilkopf" if match else "unbekannt",
    }


def normalize_streamer_match_key(value: Any) -> str:
    """Normalisiert Streamername/Slug für exakte, vorsichtige Zuordnung."""
    return re.sub(r"[^a-z0-9]+", "", clean_text(value).casefold())


def streamer_catalog_index(records: Any) -> dict[str, dict[str, Any]]:
    """Indexiert Streamer-Metadaten nach Slug und Anzeigename, ohne fuzzy matches."""
    result: dict[str, dict[str, Any]] = {}
    if not isinstance(records, list):
        return result
    for item in records:
        if not isinstance(item, dict):
            continue
        for candidate in (item.get("slug"), item.get("name")):
            key = normalize_streamer_match_key(candidate)
            if key and key not in result:
                result[key] = item
    return result


def merge_collected_deck(collected: dict[str, dict[str, Any]], incoming: dict[str, Any]) -> None:
    """Führt Deck-Vorkommen aus Katalog-, Streamer- und Eventansichten verlustfrei zusammen."""
    deck_id = clean_text(incoming.get("id"))
    if not deck_id:
        return
    existing = collected.get(deck_id)
    if existing is None:
        collected[deck_id] = incoming
        return
    old_cards = existing.get("cards", []) if isinstance(existing.get("cards"), list) else []
    new_cards = incoming.get("cards", []) if isinstance(incoming.get("cards"), list) else []
    merge_deck_metadata(existing, incoming)
    if len(new_cards) > len(old_cards):
        keep_cards = new_cards
        incoming.update(existing)
        incoming["cards"] = keep_cards
        collected[deck_id] = incoming
    else:
        # Fehlende Felder aus der neuen Ansicht ergänzen, ohne bessere Daten zu überschreiben.
        for key, value in incoming.items():
            if key == "cards":
                continue
            if value not in (None, "", 0, "Unbekannt") and existing.get(key) in (None, "", 0, "Unbekannt"):
                existing[key] = value
    if incoming.get("is_event") or incoming.get("deck_type") == "event":
        target = collected[deck_id]
        target["is_event"] = True
        target["deck_type"] = "event"
        target["event_id"] = clean_text(incoming.get("event_id")) or clean_text(target.get("event_id"))
        target["event_name"] = clean_text(incoming.get("event_name")) or clean_text(target.get("event_name"))


def parse_event_groups(html: str) -> list[dict[str, str]]:
    """Liest die offiziellen Eventgruppen aus /de/decks?tab=events."""
    soup = BeautifulSoup(html, "html.parser")
    groups: dict[str, dict[str, str]] = {}
    for anchor in soup.find_all("a", href=True):
        href = urllib.parse.urljoin(EVENT_DECKS_URL, str(anchor.get("href") or ""))
        parsed = urllib.parse.urlsplit(href)
        query = urllib.parse.parse_qs(parsed.query)
        event_id = clean_text((query.get("event") or [""])[0])
        if not event_id or not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", event_id):
            continue
        label = clean_text(anchor.get_text(" ", strip=True))
        label = re.sub(r"^🎪\s*", "", label)
        label = re.sub(r"\s+\d{1,5}\s*$", "", label).strip()
        groups.setdefault(event_id, {
            "event_id": event_id,
            "event_name": label or ("Event " + event_id[:8]),
            "url": DECKS_URL + "?" + urllib.parse.urlencode({"event": event_id, "tab": "events", "page": 1}),
        })
    return list(groups.values())


def merge_deck_metadata(existing: dict[str, Any], incoming: dict[str, Any]) -> None:
    """Erhält Event-/Streamer-Metadaten, wenn dasselbe Deck aus mehreren Quellen kommt."""
    for key in ("name", "streamer", "site_deck_id", "site_deck_href", "url"):
        value = clean_text(incoming.get(key))
        if value and (not existing.get(key) or existing.get(key) in {"Unbekannt", "Deck"}):
            existing[key] = value
    if incoming.get("is_event") or incoming.get("deck_type") == "event":
        existing["is_event"] = True
        existing["deck_type"] = "event"
        existing["event_id"] = clean_text(incoming.get("event_id")) or clean_text(existing.get("event_id"))
        existing["event_name"] = clean_text(incoming.get("event_name")) or clean_text(existing.get("event_name"))


def sync_catalog(selection: dict[str, Any] | None = None) -> None:
    selected = normalize_search_settings(selection if selection is not None else load_search_settings())
    scan_regular = selected.get("regular_decks", True)
    scan_events = selected.get("event_decks", True)
    scan_streamers = selected.get("streamer_profiles", True)
    # Event- und Streameransichten sind Filter auf dem globalen Deckbestand.
    # Auch wenn nur diese Bereiche gewählt sind, wird deshalb der kanonische
    # Deck-ID-Index als Grundlage geladen, aber keine normale Kartendetailanalyse erzwungen.
    index_regular_catalog = bool(scan_regular or scan_events or scan_streamers)
    with STATE_LOCK:
        if STATE.get("running"):
            return
        STATE.update({
            "running": True, "status": "Synchronisiere", "progress": 0,
            "page": 0, "pages": 0, "message": "Starte öffentliche Katalogsuche …", "error": "",
            "browser_login_required": False,
        })
    old_db = load_db()
    old_card_ids = {c.get("id") for c in old_db.get("cards", [])}
    old_deck_ids = {d.get("id") for d in old_db.get("decks", [])}
    collected: dict[str, dict[str, Any]] = {}
    extra_cards: list[dict[str, Any]] = []
    warnings: list[str] = []
    total_streamers = 0
    total_decks = 0
    total_pages = 1
    try:
        set_state(source="Öffentlicher Dropdex-Katalog", deep_scan=False, message="Lese öffentliche Dropdex-Katalogseiten …")
        first_url = DECKS_URL + "?tab=all&page=1"
        first_html = fetch_html(first_url)
        first_decks, total_streamers, total_decks, page_warnings = parse_decks_from_page(first_html, 1)
        warnings.extend(page_warnings)
        primary_deck_ids: set[str] = set()
        regular_catalog_pages_done = 0
        regular_catalog_page_failures = 0
        if index_regular_catalog:
            first_targets = parse_catalog_deck_targets(first_html, 1)
            first_by_site: dict[str, dict[str, Any]] = {}
            first_source_decks = (first_decks if scan_regular else []) + first_targets
            for deck in first_source_decks:
                sid = extract_site_deck_id(deck)
                if not sid:
                    continue
                deck = dict(deck)
                deck["site_deck_id"] = sid
                deck["id"] = stable_id("dropdex-site-deck", sid)
                if sid in first_by_site:
                    current = first_by_site[sid]
                    merge_deck_metadata(current, deck)
                    if len(deck.get("cards", [])) > len(current.get("cards", [])):
                        deck["cards"] = deck.get("cards", [])
                        first_by_site[sid] = deck
                else:
                    first_by_site[sid] = deck
            for sid, deck in first_by_site.items():
                primary_deck_ids.add(sid)
                merge_collected_deck(collected, deck)
            if primary_deck_ids:
                regular_catalog_pages_done = 1
            else:
                regular_catalog_page_failures += 1
                warnings.append("Katalogseite 1 lieferte keine kanonischen Deck-IDs.")
        total_pages = parse_pagination_total(first_html, total_decks, max(1, len(first_decks)))
        if not scan_regular:
            total_pages = max(1, total_pages)
        set_state(total_decks=total_decks, total_streamers=total_streamers, pages=total_pages,
                  page=1, progress=int(1 / max(1, total_pages) * 65),
                  message=(f"Öffentliche Seite 1/{total_pages}: {len(primary_deck_ids)} eindeutige Deck-IDs erkannt." if scan_regular else "Offiziellen Sollbestand gelesen; normale Decksuche laut Auswahl übersprungen."))
        old_signatures = {tuple(sorted(primary_deck_ids))}
        for page_number in (range(2, total_pages + 1) if index_regular_catalog else []):
            time.sleep(PAGE_DELAY_SECONDS)
            url = DECKS_URL + "?" + urllib.parse.urlencode({"tab": "all", "page": page_number})
            set_state(page=page_number, progress=int(page_number / max(1, total_pages) * 65), message=f"Lese öffentliche Katalogseite {page_number}/{total_pages} …")
            try:
                html = fetch_html(url)
                if scan_regular:
                    page_decks, streamers_on_page, decks_on_page, page_warnings = parse_decks_from_page(html, page_number)
                    warnings.extend(page_warnings)
                else:
                    page_decks, streamers_on_page, decks_on_page, page_warnings = [], 0, 0, []
                if streamers_on_page:
                    total_streamers = streamers_on_page
                if decks_on_page:
                    total_decks = decks_on_page
                page_targets = parse_catalog_deck_targets(html, page_number)
                page_by_site: dict[str, dict[str, Any]] = {}
                for deck in page_decks + page_targets:
                    sid = extract_site_deck_id(deck)
                    if not sid:
                        continue
                    deck = dict(deck)
                    deck["site_deck_id"] = sid
                    deck["id"] = stable_id("dropdex-site-deck", sid)
                    if sid in page_by_site:
                        current = page_by_site[sid]
                        merge_deck_metadata(current, deck)
                        if len(deck.get("cards", [])) > len(current.get("cards", [])):
                            keep_refs = current.get("cards", [])
                            current.update(deck)
                            current["cards"] = deck.get("cards", []) or keep_refs
                    else:
                        page_by_site[sid] = deck
                signature = tuple(sorted(page_by_site))
                if not signature:
                    regular_catalog_page_failures += 1
                    warnings.append(f"Katalogseite {page_number} lieferte keine kanonischen Deck-IDs; die restlichen Seiten werden trotzdem geprüft.")
                    continue
                if signature in old_signatures:
                    regular_catalog_page_failures += 1
                    warnings.append(f"Katalogseite {page_number} wiederholte eine bereits gelesene Deckseite; sie wird nicht als neue Seite gezählt.")
                    continue
                old_signatures.add(signature)
                regular_catalog_pages_done += 1
                for sid, deck in page_by_site.items():
                    primary_deck_ids.add(sid)
                    merge_collected_deck(collected, deck)
                for payload in json_payloads_from_html(html):
                    extra_cards.extend(cards_from_json_payload(payload, url))
            except Exception as exc:
                regular_catalog_page_failures += 1
                warnings.append(f"Katalogseite {page_number} konnte nicht gelesen werden: {exc}")
                logging.exception("Fehler auf Katalogseite %s", page_number)

        # Event-Decks sind in Dropdex eine gefilterte Ansicht des globalen 270er-Katalogs.
        # Eventtreffer dürfen daher niemals als zusätzliche Decks angelegt werden.
        event_orphans: list[dict[str, Any]] = []
        if scan_events:
            try:
                set_state(progress=68, message="Entdecke Dropdex-Eventgruppen …")
                event_index_html = fetch_html(EVENT_DECKS_URL)
                event_groups = parse_event_groups(event_index_html)
                if not event_groups:
                    warnings.append("Dropdex hat im Event-Tab keine Eventgruppen geliefert.")
                event_pages_total = 0
                event_pages_done = 0
                event_jobs: list[tuple[dict[str, str], int, str | None]] = []
                for event in event_groups:
                    first_event_url = f"{DECKS_URL}?{urllib.parse.urlencode({'event': event['event_id'], 'tab': 'events', 'page': 1})}"
                    try:
                        first_event_html = fetch_html(first_event_url)
                        pages_for_event = parse_pagination_total(first_event_html, 0, 20)
                        event_pages_total += pages_for_event
                        event_jobs.append((event, pages_for_event, first_event_html))
                    except Exception as exc:
                        warnings.append(f"Event {event['event_name']} konnte nicht geladen werden: {exc}")
                for event, pages_for_event, first_event_html in event_jobs:
                    for event_page in range(1, pages_for_event + 1):
                        try:
                            if event_page == 1:
                                event_html = first_event_html or ""
                            else:
                                event_url = f"{DECKS_URL}?{urllib.parse.urlencode({'event': event['event_id'], 'tab': 'events', 'page': event_page})}"
                                time.sleep(PAGE_DELAY_SECONDS)
                                event_html = fetch_html(event_url)
                            parsed_decks, _event_streamers, _event_total, event_warnings = parse_decks_from_page(
                                event_html, -event_page, deck_type="event",
                                event_id=event["event_id"], event_name=event["event_name"],
                            )
                            fallback_decks = parse_catalog_deck_targets(
                                event_html, -event_page, deck_type="event",
                                event_id=event["event_id"], event_name=event["event_name"],
                            )
                            warnings.extend(event_warnings)
                            page_by_site: dict[str, dict[str, Any]] = {}
                            for deck in parsed_decks + fallback_decks:
                                sid = extract_site_deck_id(deck)
                                if not sid:
                                    continue
                                deck = dict(deck)
                                deck["site_deck_id"] = sid
                                deck["id"] = stable_id("dropdex-site-deck", sid)
                                deck["is_event"] = True
                                deck["deck_type"] = "event"
                                deck["event_id"] = event["event_id"]
                                deck["event_name"] = event["event_name"]
                                if sid not in page_by_site or len(deck.get("cards", [])) > len(page_by_site[sid].get("cards", [])):
                                    prior = page_by_site.get(sid, {})
                                    if prior:
                                        deck["cards"] = deck.get("cards", []) or prior.get("cards", [])
                                    page_by_site[sid] = deck
                            for sid, deck in page_by_site.items():
                                target = collected.get(stable_id("dropdex-site-deck", sid))
                                if target is not None:
                                    merge_deck_metadata(target, deck)
                                    target["is_event"] = True
                                    target["deck_type"] = "event"
                                    target["event_id"] = event["event_id"]
                                    target["event_name"] = event["event_name"]
                                else:
                                    # Never inflate the official /tab=all total with a second view.
                                    event_orphans.append({"site_deck_id": sid, "name": deck.get("name"), "streamer": deck.get("streamer"), "event_name": event["event_name"]})
                            for payload in json_payloads_from_html(event_html):
                                extra_cards.extend(cards_from_json_payload(payload, first_event_url))
                        except Exception as exc:
                            warnings.append(f"Event {event['event_name']} – Seite {event_page} fehlgeschlagen: {exc}")
                            logging.exception("Event-Deckseite %s/%s fehlgeschlagen", event['event_name'], event_page)
                        event_pages_done += 1
                        progress = 68 + int(27 * event_pages_done / max(1, event_pages_total))
                        set_state(progress=progress, message=f"Eventdecks: {event['event_name']} · Seite {event_page}/{pages_for_event}")
                if event_orphans:
                    warnings.append(f"{len(event_orphans)} Event-Ansichtseinträge konnten keiner der offiziellen Deck-IDs aus Alle Decks zugeordnet werden. Sie wurden nicht zusätzlich gezählt.")
            except Exception as exc:
                warnings.append(f"Event-Deck-Suche fehlgeschlagen: {exc}")
                logging.exception("Event-Deck-Suche fehlgeschlagen")
        else:
            set_state(progress=68, message="Event-Decksuche laut Suchauswahl übersprungen.")

        # Streamerprofile sind eine zweite Ansicht derselben globalen Deckliste, keine neuen Decks.
        streamer_profiles_total = 0
        streamer_profiles_done = 0
        streamer_profiles_with_decks = 0
        previous_streamer_catalog = old_db.get("streamer_catalog", []) if isinstance(old_db.get("streamer_catalog"), list) else []
        streamer_catalog_by_slug: dict[str, dict[str, Any]] = {
            clean_text(item.get("slug")).casefold(): dict(item)
            for item in previous_streamer_catalog
            if isinstance(item, dict) and clean_text(item.get("slug"))
        }
        if scan_streamers:
            try:
                set_state(progress=96, message="Lese alle öffentlichen Streamerprofile …")
                streamer_index_html = fetch_html(DECKS_URL + "?tab=streamers")
                streamer_profiles = parse_streamer_profile_links(streamer_index_html)
                if len(streamer_profiles) > MAX_STREAMER_PROFILES:
                    streamer_profiles = streamer_profiles[:MAX_STREAMER_PROFILES]
                    warnings.append(f"Streamerprofil-Limit erreicht: höchstens {MAX_STREAMER_PROFILES} Profile wurden geprüft.")
                streamer_profiles_total = len(streamer_profiles)
                if not streamer_profiles:
                    warnings.append("Im offiziellen Streamer-Tab wurden keine /de/s/-Profile erkannt.")
                for profile in streamer_profiles:
                    try:
                        time.sleep(PAGE_DELAY_SECONDS)
                        profile_html = fetch_html(profile["url"])
                        profile_summary = parse_streamer_profile_summary(profile_html, profile)
                        profile_decks, _profile_streamers, _profile_total, profile_warnings = parse_decks_from_page(
                            profile_html, 0, deck_type="regular", streamer_name=profile["name"]
                        )
                        if profile_decks:
                            streamer_profiles_with_decks += 1
                        streamer_catalog_by_slug[clean_text(profile.get("slug")).casefold()] = {
                            "slug": clean_text(profile.get("slug")),
                            "name": clean_text(profile_summary.get("name") or profile.get("name")),
                            "url": clean_text(profile.get("url")),
                            "reported_decks": profile_summary.get("reported_decks"),
                            "reported_cards": profile_summary.get("reported_cards"),
                            "count_source": profile_summary.get("count_source"),
                            "listed_decks": profile.get("listed_decks"),
                            "archive_decks_found": len(profile_decks),
                            "event_decks_found": sum(1 for item in profile_decks if item.get("is_event")),
                            "last_checked": now_iso(),
                        }
                        if profile_summary.get("reported_decks") is None:
                            warnings.append(f"Streamerprofil {profile.get('name')}: offizieller Deckzähler im Profilkopf nicht lesbar.")
                        for payload in json_payloads_from_html(profile_html):
                            extra_cards.extend(cards_from_json_payload(payload, profile["url"]))
                        for deck in profile_decks:
                            sid = extract_site_deck_id(deck)
                            target = collected.get(stable_id("dropdex-site-deck", sid)) if sid else None
                            if target is None:
                                # Exact name+owner fallback is allowed only as a metadata bridge;
                                # it never creates another catalog record.
                                name_key = clean_text(deck.get("name")).casefold()
                                owner_key = clean_text(deck.get("streamer") or profile.get("name")).casefold()
                                matches = [item for item in collected.values()
                                           if clean_text(item.get("name")).casefold() == name_key
                                           and clean_text(item.get("streamer")).casefold() == owner_key]
                                target = matches[0] if len(matches) == 1 else None
                            if target is not None:
                                merge_deck_metadata(target, deck)
                            else:
                                event_orphans.append({"site_deck_id": sid, "name": deck.get("name"), "streamer": deck.get("streamer"), "source": "streamer-profile"})
                    except Exception as exc:
                        warnings.append(f"Streamerprofil {profile['name']} konnte nicht vollständig gelesen werden: {type(exc).__name__}.")
                        logging.warning("Streamerprofil konnte nicht gelesen werden: %s (%s)", profile["url"], exc)
                    finally:
                        streamer_profiles_done += 1
                        pct = 96 + int(3 * streamer_profiles_done / max(1, streamer_profiles_total))
                        set_state(progress=pct, message=f"Streamer-Decks: {streamer_profiles_done}/{streamer_profiles_total} Profile geprüft · {len(collected)} eindeutige Katalogdecks")
                if streamer_profiles_total and streamer_profiles_with_decks < streamer_profiles_total:
                    warnings.append(
                        f"Deckcontainer konnten bei {streamer_profiles_total - streamer_profiles_with_decks} von "
                        f"{streamer_profiles_total} Streamerprofilen nicht erkannt werden."
                    )
            except Exception as exc:
                warnings.append(f"Streamerprofil-Liste konnte nicht gelesen werden: {type(exc).__name__}: {exc}")
                logging.exception("Streamerprofil-Katalog konnte nicht gelesen werden")
        else:
            set_state(progress=96, message="Streamerprofil-Suche laut Suchauswahl übersprungen.")

        warnings.append("Der Katalogabgleich verwendet ausschließlich eindeutige Deck-IDs aus der offiziellen Alle-Decks-Liste als Gesamtbestand. Event- und Streameransichten ergänzen diese Decks nur und werden nicht zusätzlich gezählt.")
        all_decks = list(collected.values())
        all_cards: list[dict[str, Any]] = []
        for deck in all_decks:
            all_cards.extend(deck.pop("cards", []))
        all_cards.extend(c for c in extra_cards if c.get("image_url"))

        dedup: dict[str, dict[str, Any]] = {}
        for card in all_cards:
            identity = card_archive_identity(card)
            card["id"] = identity
            deck_ref = {
                "deck_id": clean_text(card.get("deck_id")), "site_deck_id": clean_text(card.get("site_deck_id")),
                "deck_name": clean_text(card.get("deck_name")), "streamer": clean_text(card.get("streamer")),
                "index": safe_int(card.get("index")), "expected_in_deck": safe_int(card.get("expected_in_deck")),
                "quantity": safe_int(card.get("quantity")),
            }
            card["deck_refs"] = [deck_ref] if deck_ref.get("deck_id") or deck_ref.get("site_deck_id") else []
            card["deck_ids"] = [deck_ref["deck_id"]] if deck_ref.get("deck_id") else []
            existing = dedup.get(identity)
            if not existing:
                dedup[identity] = card
            else:
                refs = existing.setdefault("deck_refs", [])
                ref_key = (deck_ref["deck_id"], deck_ref["index"])
                if (deck_ref.get("deck_id") or deck_ref.get("site_deck_id")) and not any((clean_text(r.get("deck_id")), safe_int(r.get("index"))) == ref_key for r in refs):
                    refs.append(deck_ref)
                existing["deck_ids"] = list(dict.fromkeys(clean_text(r.get("deck_id")) for r in refs if r.get("deck_id")))
                score = sum(bool(card.get(k)) for k in ("rarity", "index", "deck_name", "streamer", "is_ai", "is_18_plus"))
                old_score = sum(bool(existing.get(k)) for k in ("rarity", "index", "deck_name", "streamer", "is_ai", "is_18_plus"))
                generic_old = (existing.get("deck_name") or "").casefold() in {"sammlung", "katalog / sammlung", "unbekanntes deck"}
                generic_new = (card.get("deck_name") or "").casefold() in {"sammlung", "katalog / sammlung", "unbekanntes deck"}
                if score > old_score or (generic_old and not generic_new):
                    card["deck_refs"] = refs
                    card["deck_ids"] = existing["deck_ids"]
                    dedup[identity] = card
        all_cards = list(dedup.values())

        for deck in all_decks:
            matched = [c for c in all_cards if
                       (c.get("deck_id") and str(c.get("deck_id")) in {str(deck.get("site_deck_id") or ""), str(deck.get("id") or "")}) or
                       (c.get("deck_name") and clean_text(c.get("deck_name")).casefold() == clean_text(deck.get("name")).casefold())]
            if len(matched) > safe_int(deck.get("visible_cards")):
                deck["visible_cards"] = len(matched)
            deck["complete"] = bool(safe_int(deck.get("expected_cards")) and safe_int(deck.get("visible_cards")) >= safe_int(deck.get("expected_cards")))
            deck["scan_source"] = "Öffentlicher Katalog – alle erkannten Karten sichtbar" if deck["complete"] else "Öffentliche Vorschau / teilweise"

        # Neueste DB unmittelbar vor dem Schreiben erneut lesen, damit parallel eingehende Browser-Funde erhalten bleiben.
        latest_db = load_db()
        by_image = {asset_fingerprint(c.get("image_url")): c for c in all_cards if c.get("image_url") and asset_fingerprint(c.get("image_url"))}
        by_site_id = {str(c.get("site_card_id")): c for c in all_cards if c.get("site_card_id")}
        by_card_id = {str(c.get("id")): c for c in all_cards if c.get("id")}
        by_deck_name = {(str(c.get("deck_id") or ""), clean_text(c.get("name")).casefold()): c for c in all_cards if c.get("name")}
        for old_card in latest_db.get("cards", []):
            target = None
            if old_card.get("site_card_id"):
                target = by_site_id.get(str(old_card.get("site_card_id")))
            if target is None and old_card.get("image_url"):
                target = by_image.get(asset_fingerprint(old_card.get("image_url")))
            if target is None:
                target = by_card_id.get(str(old_card.get("id")))
            if target is None and old_card.get("deck_id") and old_card.get("name"):
                target = by_deck_name.get((str(old_card.get("deck_id")), clean_text(old_card.get("name")).casefold()))
            if target is None:
                clone = dict(old_card)
                all_cards.append(clone)
                if clone.get("image_url"):
                    by_image[asset_fingerprint(clone.get("image_url"))] = clone
                if clone.get("site_card_id"):
                    by_site_id[str(clone.get("site_card_id"))] = clone
                if clone.get("id"):
                    by_card_id[str(clone.get("id"))] = clone
                if clone.get("deck_id") and clone.get("name"):
                    by_deck_name[(str(clone.get("deck_id")), clean_text(clone.get("name")).casefold())] = clone
            else:
                target_refs = target.setdefault("deck_refs", [])
                ref_keys = {(clean_text(x.get("deck_id")), safe_int(x.get("index"))) for x in target_refs if isinstance(x, dict)}
                for ref in old_card.get("deck_refs", []) if isinstance(old_card.get("deck_refs"), list) else []:
                    if isinstance(ref, dict):
                        key = (clean_text(ref.get("deck_id")), safe_int(ref.get("index")))
                        if key not in ref_keys:
                            target_refs.append(dict(ref)); ref_keys.add(key)
                target["deck_ids"] = list(dict.fromkeys(clean_text(r.get("deck_id")) for r in target_refs if isinstance(r, dict) and r.get("deck_id")))
                for key, value in old_card.items():
                    if key in {"deck_refs", "deck_ids"}:
                        continue
                    if value not in (None, "", 0, "Unbekannt") and target.get(key) in (None, "", 0, "Unbekannt"):
                        target[key] = value

        known_site_decks = {extract_site_deck_id(d) for d in all_decks if extract_site_deck_id(d)}
        known_deck_names = {(clean_text(d.get("name")).casefold(), clean_text(d.get("streamer")).casefold()) for d in all_decks}
        regular_catalog_complete = bool(
            index_regular_catalog and total_decks > 0
            and len(primary_deck_ids) == total_decks
            and regular_catalog_pages_done >= total_pages
            and regular_catalog_page_failures == 0
        )
        for old_deck in latest_db.get("decks", []):
            sid = extract_site_deck_id(old_deck)
            signature = (clean_text(old_deck.get("name")).casefold(), clean_text(old_deck.get("streamer")).casefold())
            if sid and sid in known_site_decks:
                target = next((d for d in all_decks if extract_site_deck_id(d) == sid), None)
                if target is not None:
                    merge_deck_metadata(target, old_deck)
                continue
            if signature in known_deck_names:
                # The current official catalogue already has this deck by exact title+owner.
                continue
            if not regular_catalog_complete:
                archived = dict(old_deck)
                archived["catalog_verified"] = False
                archived["archive_only"] = True
                all_decks.append(archived)
                if sid:
                    known_site_decks.add(sid)
                known_deck_names.add(signature)

        new_card_ids = sorted(set(latest_db.get("new_card_ids", [])) | {c["id"] for c in all_cards if c.get("id") not in old_card_ids})
        new_deck_ids = sorted(set(latest_db.get("new_deck_ids", [])) | {d["id"] for d in all_decks if d.get("id") not in old_deck_ids})
        deck_expected_cards = sum(safe_int(d.get("expected_cards")) for d in all_decks)
        expected_global_cards = safe_int(latest_db.get("expected_global_cards"))
        with STATE_LOCK:
            reported_card_total = safe_int(STATE.get("reported_card_total"))
        expected_cards = expected_global_cards or max(deck_expected_cards, reported_card_total)
        complete_count = sum(1 for d in all_decks if d.get("complete"))
        coverage = round((len(all_cards) / expected_cards) * 100, 1) if expected_cards else 0
        db = {
            "version": 3, "last_sync": now_iso(),
            "total_decks_reported": total_decks if total_decks > 0 else safe_int(latest_db.get("total_decks_reported")),
            "total_streamers_reported": total_streamers,
            "decks": sorted(all_decks, key=lambda x: (x.get("name") or "").casefold()),
            "cards": sorted(all_cards, key=lambda x: ((x.get("deck_name") or "").casefold(), safe_int(x.get("index")), (x.get("name") or "").casefold())),
            "new_card_ids": new_card_ids, "new_deck_ids": new_deck_ids, "warnings": warnings,
            "browser_last_capture": latest_db.get("browser_last_capture"),
            "browser_capture_count": latest_db.get("browser_capture_count", 0),
            "browser_received_cards": latest_db.get("browser_received_cards", 0),
            "browser_last_url": latest_db.get("browser_last_url", ""),
            "deep_crawl": latest_db.get("deep_crawl", {}), "expected_global_cards": expected_global_cards,
            "streamer_catalog": sorted(
                streamer_catalog_by_slug.values(),
                key=lambda item: clean_text(item.get("name") or item.get("slug")).casefold(),
            ),
            "stats": {
                "found_cards": len(all_cards), "expected_cards": expected_cards, "coverage": coverage,
                "complete_decks": complete_count, "partial_decks": sum(1 for d in all_decks if not d.get("complete")),
                "event_decks": sum(1 for d in all_decks if d.get("is_event") and not d.get("archive_only")),
                "catalog_primary_unique_decks": len(primary_deck_ids) if index_regular_catalog else safe_int((latest_db.get("stats") or {}).get("catalog_primary_unique_decks")),
                "catalog_primary_deck_ids": sorted(primary_deck_ids) if index_regular_catalog else (latest_db.get("stats") or {}).get("catalog_primary_deck_ids", []),
                "catalog_primary_scan_complete": regular_catalog_complete if index_regular_catalog else bool((latest_db.get("stats") or {}).get("catalog_primary_scan_complete")),
                "catalog_primary_pages_done": regular_catalog_pages_done if index_regular_catalog else safe_int((latest_db.get("stats") or {}).get("catalog_primary_pages_done")),
                "catalog_primary_pages_total": total_pages if index_regular_catalog else safe_int((latest_db.get("stats") or {}).get("catalog_primary_pages_total")),
                "catalog_primary_page_failures": regular_catalog_page_failures if index_regular_catalog else safe_int((latest_db.get("stats") or {}).get("catalog_primary_page_failures")),
                "catalog_event_unmatched": len(event_orphans),
                "collection_catalog_total": safe_int((latest_db.get("stats") or {}).get("collection_catalog_total")),
                "collection_catalog_ids": (latest_db.get("stats") or {}).get("collection_catalog_ids", []),
                "collection_catalog_event_found": safe_int((latest_db.get("stats") or {}).get("collection_catalog_event_found")),
                "collection_catalog_event_unmatched": safe_int((latest_db.get("stats") or {}).get("collection_catalog_event_unmatched")),
                "streamer_profiles_scanned": streamer_profiles_done,
                "streamer_profiles_total": streamer_profiles_total,
                "deep_scan": False, "json_cards": len(extra_cards), "reported_total_cards": reported_card_total,
                "expected_global_cards": expected_global_cards, "browser_capture_count": latest_db.get("browser_capture_count", 0),
                "browser_received_cards": latest_db.get("browser_received_cards", 0),
            },
        }
        db, _ = normalize_archive_db(db)
        for deck in db.get("decks", []):
            site_id = extract_site_deck_id(deck)
            if site_id:
                deck["site_deck_href"] = f"{BASE_URL}/de/decks/{urllib.parse.quote(site_id)}"
        save_db(db)
        set_state(
            running=False, status="Fertig", progress=100, page=total_pages, pages=total_pages,
            message=f"Fertig: {len(primary_deck_ids) if scan_regular else len([d for d in all_decks if not d.get('archive_only')])} eindeutige Decks aus der offiziellen Katalogliste; {sum(1 for d in all_decks if d.get('is_event') and not d.get('archive_only'))} davon Eventdecks (keine Zusatz-Zählung). {len(all_cards)} Karten-Datensätze gespeichert.",
            last_sync=db["last_sync"], new_cards=len(new_card_ids), new_decks=len(new_deck_ids),
            total_decks=db["total_decks_reported"], total_streamers=total_streamers,
            found_cards=len(all_cards), expected_cards=expected_cards, coverage=coverage,
            deep_scan=False, browser_login_required=False, error="",
        )
        logging.info("Sync fertig: %s Decks, %s Kartendatensätze, %s%% Abdeckung", len(all_decks), len(all_cards), coverage)
    except Exception as exc:
        logging.exception("Synchronisierung fehlgeschlagen")
        set_state(running=False, status="Fehler", error=str(exc), message="Dropdex konnte nicht vollständig synchronisiert werden. Der letzte lokale Stand bleibt erhalten.")


def start_sync(selection: dict[str, Any] | None = None) -> bool:
    selected = normalize_search_settings(selection if selection is not None else load_search_settings())
    if not any(selected.get(key) for key in ("regular_decks", "event_decks", "streamer_profiles")):
        return False
    with STATE_LOCK:
        if STATE.get("running"):
            return False
        threading.Thread(target=sync_catalog, args=(selected,), daemon=True, name="DropdexSync").start()
        return True


def catalog_card_counts(db: dict[str, Any]) -> dict[str, int]:
    """Zählt nur eindeutige Karten mit Zuordnung zu einem aktuellen Katalogdeck.

    Alte Browser-/Profilfunde ohne gültige Deckzuordnung bleiben im Archiv erhalten,
    erhöhen aber nicht die Katalog-Abdeckung. Das verhindert, dass verwaiste oder
    aus früheren Scans stammende Datensätze den globalen Sollbestand übersteigen.
    """
    cards = db.get("cards", []) if isinstance(db.get("cards"), list) else []
    decks = db.get("decks", []) if isinstance(db.get("decks"), list) else []
    stats = db.get("stats", {}) if isinstance(db.get("stats"), dict) else {}
    primary = stats.get("catalog_primary_deck_ids") if isinstance(stats.get("catalog_primary_deck_ids"), list) else []
    collection = stats.get("collection_catalog_ids") if isinstance(stats.get("collection_catalog_ids"), list) else []
    known_site_ids = {clean_text(x) for x in (primary or collection) if clean_text(x)}
    site_to_internal: dict[str, str] = {}
    for deck in decks:
        if not isinstance(deck, dict) or deck.get("archive_only"):
            continue
        sid = extract_site_deck_id(deck)
        did = clean_text(deck.get("id"))
        if sid and did:
            site_to_internal[sid] = did
    if not known_site_ids:
        known_site_ids = set(site_to_internal)
    active_internal_ids = {site_to_internal[sid] for sid in known_site_ids if sid in site_to_internal}
    active_site_ids = known_site_ids

    catalog_count = 0
    unassigned_count = 0
    for card in cards:
        if not isinstance(card, dict):
            unassigned_count += 1
            continue
        refs = card.get("deck_refs") if isinstance(card.get("deck_refs"), list) else []
        candidate_refs = [r for r in refs if isinstance(r, dict)]
        if not candidate_refs and (card.get("deck_id") or card.get("site_deck_id")):
            candidate_refs = [{"deck_id": card.get("deck_id"), "site_deck_id": card.get("site_deck_id")}]
        linked = False
        for ref in candidate_refs:
            sid = clean_text(ref.get("site_deck_id"))
            did = clean_text(ref.get("deck_id"))
            if sid and sid in active_site_ids:
                linked = True
                break
            if did and (did in active_internal_ids or did in active_site_ids):
                linked = True
                break
        if linked:
            catalog_count += 1
        else:
            unassigned_count += 1
    return {"catalog_cards": catalog_count, "unassigned_cards": unassigned_count, "stored_records": len(cards)}


def api_state(db_snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    db = db_snapshot if isinstance(db_snapshot, dict) else read_db_snapshot()
    cards = db.get("cards", [])
    decks = db.get("decks", [])
    stats = db.get("stats", {}) if isinstance(db.get("stats"), dict) else {}
    with STATE_LOCK:
        result = dict(STATE)
    expected_global = safe_int(db.get("expected_global_cards"))
    expected_cards_value = expected_global or safe_int(stats.get("expected_cards"), sum(safe_int(d.get("expected_cards")) for d in decks))
    card_counts = catalog_card_counts(db)
    count_for_catalog = card_counts["catalog_cards"] if (stats.get("catalog_primary_deck_ids") or stats.get("collection_catalog_ids")) else len(cards)
    raw_coverage = (count_for_catalog / max(1, expected_cards_value) * 100) if expected_cards_value else 0
    crawl = db.get("deep_crawl", {}) if isinstance(db.get("deep_crawl"), dict) else {}
    crawl_ok = bool(
        crawl.get("phase") == "Tiefenscan abgeschlossen"
        and safe_int(crawl.get("profiles_done")) >= safe_int(crawl.get("profiles_total")) > 0
        and safe_int(crawl.get("decks_done")) >= safe_int(crawl.get("decks_total")) > 0
        and safe_int(crawl.get("failed_pages")) == 0
        and safe_int(crawl.get("decks_incomplete")) == 0
        and (not safe_int(crawl.get("profiles_reported")) or safe_int(crawl.get("profiles_total")) >= safe_int(crawl.get("profiles_reported")))
        and (not expected_global or safe_int(crawl.get("cards_found_in_decks")) >= expected_global)
    )
    verified_complete = bool(expected_global and count_for_catalog >= expected_global and crawl_ok)
    shown_coverage = min(100.0, round(raw_coverage, 1))
    if shown_coverage >= 100.0 and not verified_complete:
        shown_coverage = 99.9
    primary_ids_raw = stats.get("catalog_primary_deck_ids") if isinstance(stats.get("catalog_primary_deck_ids"), list) else []
    collection_ids_raw = stats.get("collection_catalog_ids") if isinstance(stats.get("collection_catalog_ids"), list) else []
    canonical_ids = {clean_text(x) for x in (primary_ids_raw or collection_ids_raw) if clean_text(x)}
    if not canonical_ids:
        canonical_ids = {extract_site_deck_id(d) for d in decks if extract_site_deck_id(d) and not d.get("archive_only")}
    catalog_ids_verified = bool(primary_ids_raw or collection_ids_raw)
    catalog_unique_decks = len(canonical_ids) if catalog_ids_verified else 0
    official_deck_total = safe_int(db.get("total_decks_reported")) or safe_int(result.get("total_decks"))
    deck_count_over_expected = max(0, catalog_unique_decks - official_deck_total) if official_deck_total else 0
    deck_catalog_complete = bool(
        official_deck_total > 0 and catalog_unique_decks == official_deck_total
        and (stats.get("catalog_primary_scan_complete") or stats.get("collection_catalog_checked_at") or db.get("collection_catalog_checked_at"))
    )
    archived_only_decks = sum(1 for d in decks if d.get("archive_only"))
    unique_event_ids = {
        extract_site_deck_id(d) for d in decks
        if isinstance(d, dict) and d.get("is_event") and extract_site_deck_id(d)
        and (not canonical_ids or extract_site_deck_id(d) in canonical_ids)
    }
    result.update({
        "last_sync": db.get("last_sync") or result.get("last_sync"),
        "total_decks": db.get("total_decks_reported") or result.get("total_decks") or catalog_unique_decks,
        "total_streamers": db.get("total_streamers_reported") or result.get("total_streamers"),
        "found_cards": count_for_catalog,
        "unassigned_cards": card_counts["unassigned_cards"],
        "stored_cards": card_counts["stored_records"],
        "expected_cards": expected_cards_value,
        "coverage": shown_coverage,
        "expected_global_cards": expected_global,
        "complete_catalog": verified_complete,
        "deep_crawl": crawl,
        "complete_decks": stats.get("complete_decks", sum(1 for d in decks if d.get("complete"))),
        "partial_decks": stats.get("partial_decks", sum(1 for d in decks if not d.get("complete"))),
        "event_decks": len(unique_event_ids),
        "streamer_profiles_scanned": safe_int(stats.get("streamer_profiles_scanned")),
        "streamer_profiles_total": safe_int(stats.get("streamer_profiles_total")),
        "stored_decks": catalog_unique_decks,
        "catalog_ids_available": catalog_ids_verified,
        "deck_catalog_complete": bool(deck_catalog_complete),
        "deck_count_over_expected": deck_count_over_expected,
        "archived_only_decks": archived_only_decks, "raw_deck_records": len(decks),
        "dedupe_report": db.get("dedupe_report", {}),
        "card_count_over_expected": max(0, count_for_catalog - expected_cards_value) if expected_cards_value else 0,
        "warning_count": len(db.get("warnings", [])),
        "new_cards": len(db.get("new_card_ids", [])), "new_decks": len(db.get("new_deck_ids", [])),
        "deep_scan": stats.get("deep_scan", result.get("deep_scan", False)),
        "reported_card_total": stats.get("reported_total_cards", result.get("reported_card_total", 0)),
        "browser_capture_count": db.get("browser_capture_count", result.get("browser_capture_count", 0)),
        "browser_received_cards": db.get("browser_received_cards", result.get("browser_received_cards", 0)),
        "browser_last_capture": db.get("browser_last_capture", result.get("browser_last_capture")),
        "browser_last_url": db.get("browser_last_url", result.get("browser_last_url", "")),
        "browser_connected": bool(db.get("browser_last_capture")),
        "bridge_folder": str(BRIDGE_DIR), "warnings": db.get("warnings", []),
    })
    return result


def filtered_cards(params: dict[str, list[str]]) -> dict[str, Any]:
    db = read_db_snapshot()
    cards = db.get("cards", [])
    q = clean_text((params.get("q") or [""])[0]).casefold()
    rarity = clean_text((params.get("rarity") or [""])[0])
    deck = clean_text((params.get("deck") or [""])[0])
    streamer = clean_text((params.get("streamer") or [""])[0])
    new_only = (params.get("new") or [""])[0] == "1"
    sort = (params.get("sort") or ["name"])[0]
    page = max(1, safe_int((params.get("page") or ["1"])[0], 1))
    limit = min(200, max(12, safe_int((params.get("limit") or ["60"])[0], 60)))
    new_ids = set(db.get("new_card_ids", []))
    results = []
    for card in cards:
        refs = card.get("deck_refs") if isinstance(card.get("deck_refs"), list) else []
        searchable = " ".join([
            str(card.get("name", "")), str(card.get("deck_name", "")),
            str(card.get("streamer", "")), str(card.get("rarity", "")),
            " ".join(clean_text(r.get("deck_name")) + " " + clean_text(r.get("streamer")) for r in refs if isinstance(r, dict)),
        ]).casefold()
        if q and q not in searchable:
            continue
        if rarity and card.get("rarity") != rarity:
            continue
        if deck and card.get("deck_id") != deck and deck not in (card.get("deck_ids") or []) and not any(clean_text(r.get("deck_id")) == deck for r in refs if isinstance(r, dict)):
            continue
        if streamer and card.get("streamer") != streamer and not any(clean_text(r.get("streamer")) == streamer for r in refs if isinstance(r, dict)):
            continue
        if new_only and card.get("id") not in new_ids:
            continue
        item = dict(card)
        item["is_new"] = item.get("id") in new_ids
        results.append(item)
    if sort == "rarity":
        order = {"Legendary": 0, "Epic": 1, "Rare": 2, "Common": 3}
        results.sort(key=lambda c: (order.get(c.get("rarity"), 4), c.get("name", "").casefold()))
    elif sort == "recent":
        results.sort(key=lambda c: (not c.get("is_new"), c.get("name", "").casefold()))
    elif sort == "deck":
        results.sort(key=lambda c: (c.get("deck_name", "").casefold(), safe_int(c.get("index"))))
    else:
        results.sort(key=lambda c: c.get("name", "").casefold())
    total = len(results)
    start = (page - 1) * limit
    return {"items": results[start:start + limit], "total": total, "page": page, "limit": limit, "pages": max(1, math.ceil(total / limit))}


def _build_cards_html() -> str:
    """Desktop-optimierte Kartenarchiv-WebUI."""
    return r'''<!doctype html>
<html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#0b0e16"><title>Dropdex Kartenarchiv</title>
<style>
:root{color-scheme:dark;--bg:#0b0e16;--panel:#131927;--panel2:#192235;--line:#28344b;--text:#edf2ff;--muted:#93a1bb;--accent:#8b7cff;--accent2:#39c6b0;--gold:#e5b85c;--red:#f07878;--blue:#77b7ff}
*{box-sizing:border-box}html{min-width:760px;background:var(--bg)}body{margin:0;background:radial-gradient(ellipse at 20% 0%,#1d2142 0,#0b0e16 52%);font-family:Segoe UI,Inter,Arial,sans-serif;color:var(--text);min-height:100vh}
button,input,select{font:inherit}button{cursor:pointer;border:1px solid var(--line);border-radius:11px;padding:10px 14px;color:var(--text);background:#202a3f;transition:.15s}button:hover{border-color:var(--accent);background:#293553}button:disabled{opacity:.5;cursor:default}
.app{display:grid;grid-template-columns:244px minmax(0,1fr);min-height:100vh}.side{background:rgba(12,17,29,.92);border-right:1px solid var(--line);padding:24px 16px;display:flex;flex-direction:column;gap:22px;position:sticky;top:0;height:100vh}.brand{display:flex;align-items:center;gap:12px;padding:5px 8px}.logo{width:42px;height:42px;border-radius:13px;background:linear-gradient(140deg,#9b8cff,#5148b5);display:grid;place-items:center;font-size:23px;box-shadow:0 10px 26px #6b5bff45}.brand strong{display:block;font-size:16px;letter-spacing:.2px}.brand small{color:var(--muted);font-size:11px}.nav{display:grid;gap:7px}.nav button{background:transparent;text-align:left;border-color:transparent;color:#aab6cb;padding:12px 13px}.nav button.active,.nav button:hover{background:#1b2440;border-color:#343b65;color:white}.side-note{margin-top:auto;border:1px solid var(--line);border-radius:14px;padding:13px;color:var(--muted);font-size:12px;line-height:1.55;background:#121a2a}
.main{min-width:0;padding:24px 28px 40px}.top{display:flex;justify-content:space-between;align-items:center;gap:14px;margin-bottom:22px}.top h1{font-size:25px;margin:0 0 5px}.sub{color:var(--muted);font-size:13px}.actions{display:flex;gap:9px;align-items:center}.primary{background:linear-gradient(135deg,#8274ff,#6456d7);border:0;font-weight:650}.stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:13px;margin-bottom:18px}.stat{background:linear-gradient(145deg,#172135,#121a2a);border:1px solid var(--line);border-radius:15px;padding:16px 17px;min-width:0}.stat .label{font-size:12px;color:var(--muted)}.stat .value{font-size:27px;font-weight:750;margin:7px 0 2px;letter-spacing:-.7px}.stat .hint{font-size:11px;color:#8593ad}.progress-wrap{height:6px;border-radius:8px;background:#27314a;overflow:hidden;margin-top:10px}.progress{height:100%;background:linear-gradient(90deg,var(--accent),var(--accent2));width:0;transition:width .25s}
.panel{background:rgba(19,25,39,.94);border:1px solid var(--line);border-radius:16px;padding:16px;margin-bottom:16px}.toolbar{display:flex;gap:9px;flex-wrap:wrap;align-items:center}.toolbar input,.toolbar select{background:#0e1524;border:1px solid var(--line);border-radius:10px;padding:10px 12px;color:var(--text);outline:none}.toolbar input{flex:1;min-width:220px}.toolbar select{min-width:145px}.resultline{display:flex;justify-content:space-between;gap:12px;align-items:center;color:var(--muted);font-size:12px;margin:13px 2px 0}.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:14px}.card{background:linear-gradient(180deg,#1c263a,#141d2d);border:1px solid #2a3750;border-radius:14px;overflow:hidden;min-width:0;transition:transform .15s,border-color .15s;cursor:pointer}.card:hover{transform:translateY(-3px);border-color:#786cff}.art{width:100%;aspect-ratio:5/7;object-fit:cover;display:block;background:linear-gradient(135deg,#28334b,#171e2e)}.art-empty{width:100%;aspect-ratio:5/7;display:grid;place-items:center;color:#71809b;font-size:36px}.card-body{padding:10px 11px 12px}.card-title{font-size:13px;font-weight:700;line-height:1.35;min-height:34px;overflow-wrap:anywhere}.meta{font-size:11px;color:var(--muted);margin-top:5px;line-height:1.4}.badges{display:flex;flex-wrap:wrap;gap:5px;margin-top:8px}.badge{display:inline-flex;align-items:center;border-radius:99px;padding:3px 7px;font-size:10px;font-weight:700;border:1px solid #44506a;color:#cbd6eb;background:#26334a}.badge.Common{color:#c3d0e7}.badge.Rare{color:#7dc4ff;background:#152c43;border-color:#2b5b80}.badge.Epic{color:#d39dff;background:#2c1f42;border-color:#66488b}.badge.Legendary{color:#ffd777;background:#3a2b18;border-color:#82602b}.badge.new{color:#72e0c7;background:#14362f;border-color:#286b5b}.badge.partial{color:#f4c578;background:#352b1b;border-color:#765b2e}
.deck-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:12px}.streamer-deck-group{grid-column:1/-1;border:1px solid var(--line);border-radius:15px;padding:14px;background:rgba(19,25,39,.45);margin-bottom:4px}.streamer-deck-heading{display:flex;justify-content:space-between;align-items:center;gap:12px;margin:0 0 12px}.streamer-deck-heading h2{font-size:17px;margin:0 0 4px}.streamer-deck-heading small{color:var(--muted)}.streamer-deck-heading a{color:var(--blue);font-size:12px;text-decoration:none}.streamer-deck-heading a:hover{text-decoration:underline}.deck{border:1px solid var(--line);border-radius:13px;background:#172135;padding:14px}.deck h3{margin:0 0 5px;font-size:15px}.deck .owner{font-size:12px;color:var(--muted)}.deck .deck-count{display:flex;justify-content:space-between;gap:8px;margin-top:13px;font-size:12px}.deck .mini-bar{height:6px;background:#2b354c;border-radius:8px;margin-top:8px;overflow:hidden}.deck .mini-bar span{display:block;height:100%;background:linear-gradient(90deg,#8b7cff,#39c6b0)}
.warning{border:1px solid #775d30;background:#2d261a;color:#f5d69c;border-radius:12px;padding:12px 14px;font-size:12px;line-height:1.5;margin-bottom:14px}.info{border:1px solid #294c69;background:#14283a;color:#b9daf5;border-radius:12px;padding:12px 14px;font-size:12px;line-height:1.5;margin-bottom:14px}.status{display:flex;align-items:center;gap:8px;font-size:12px;color:var(--muted)}.dot{width:8px;height:8px;border-radius:20px;background:#76839b}.dot.live{background:#48d0a6;box-shadow:0 0 12px #48d0a688}.dot.err{background:#f07878}.empty{padding:50px 20px;text-align:center;color:var(--muted);border:1px dashed #34425c;border-radius:14px}.empty strong{display:block;color:#dbe4f5;font-size:16px;margin-bottom:7px}.pagination{display:flex;justify-content:center;align-items:center;gap:8px;margin:20px 0}.hidden{display:none!important}.modal{position:fixed;inset:0;background:#050812d9;display:grid;place-items:center;padding:20px;z-index:10}.modal-card{max-width:780px;width:100%;background:#151e30;border:1px solid #3a4763;border-radius:18px;padding:18px;display:grid;grid-template-columns:minmax(180px,300px) 1fr;gap:20px;max-height:90vh;overflow:auto}.modal-card img{width:100%;border-radius:12px}.modal-close{float:right}.footer{margin-top:24px;color:#75829b;font-size:11px;text-align:center}.btn-row{display:flex;gap:8px;flex-wrap:wrap}.list-text{line-height:1.8}.separator{border:0;border-top:1px solid var(--line);margin:18px 0}
@media(max-width:1100px){.app{grid-template-columns:205px minmax(0,1fr)}.main{padding:20px}.stats{grid-template-columns:repeat(2,minmax(0,1fr))}}
</style></head>
<body><div class="app">
<aside class="side"><div class="brand"><div class="logo">🎴</div><div><strong>Dropdex Archiv</strong><small>Lokale Kartenbibliothek</small></div></div>
<nav class="nav"><button class="active" data-tab="cards">🃏 <span>Alle Karten</span></button><button data-tab="decks">▤ <span>Decks & Streamer</span></button><button data-tab="new">✨ <span>Neue Karten</span></button><button data-tab="about">ⓘ <span>Synchronisierung</span></button></nav>
<div class="side-note">Lokales Kartenarchiv. Jede Karte wird global nur einmal gespeichert. Mehrere Deck-Vorkommen bleiben als separate Zuordnungen erhalten.</div></aside>
<main class="main"><header class="top"><div><h1 id="pageTitle">Kartenarchiv</h1><div class="sub" id="pageSub">Alle Karten genau einmal im Archiv; Deck-Zuordnungen bleiben separat erhalten.</div></div><div class="actions"><div class="status"><i id="statusDot" class="dot"></i><span id="statusText">Verbinde …</span></div><button id="refreshBtn" class="primary" onclick="syncNow()">↻ Jetzt aktualisieren</button></div></header>
<section class="stats"><div class="stat"><div class="label">Eindeutige Katalogkarten</div><div class="value" id="statCards">–</div><div class="hint">nur Karten mit aktueller Deck-Zuordnung</div></div><div class="stat"><div class="label">Gefundene Decks</div><div class="value" id="statDecks">–</div><div class="hint" id="statDeckHint">Dropdex-Gesamtbestand</div></div><div class="stat"><div class="label">Neue Karten</div><div class="value" id="statNew">–</div><div class="hint">seit dem letzten erfolgreichen Abgleich</div></div><div class="stat"><div class="label">Katalog-Abdeckung</div><div class="value" id="statCoverage">–</div><div class="hint" id="statCoverageHint">gefunden / erwartet</div><div class="progress-wrap"><div id="coverageBar" class="progress"></div></div></div></section>
<div id="syncBanner" class="info hidden"><div id="syncMessage">Synchronisierung läuft …</div><div class="progress-wrap"><div id="syncProgress" class="progress"></div></div></div><div id="warningBanner" class="warning hidden"></div>
<section id="cardsView"><div class="panel"><div class="toolbar"><input id="searchBox" placeholder="Karte, Deck oder Streamer suchen …" oninput="debouncedLoad()"><select id="rarityFilter" onchange="loadCards(1)"><option value="">Alle Seltenheiten</option><option>Common</option><option>Rare</option><option>Epic</option><option>Legendary</option></select><select id="deckFilter" onchange="loadCards(1)"><option value="">Alle Decks</option></select><select id="sortFilter" onchange="loadCards(1)"><option value="name">Name A–Z</option><option value="rarity">Seltenheit</option><option value="deck">Deck</option><option value="recent">Neue zuerst</option></select></div><div class="resultline"><span id="resultCount">Lade Karten …</span><span>Quelle und Status je Karte</span></div></div><div id="cardGrid" class="cards"></div><div class="pagination" id="pagination"></div></section>
<section id="decksView" class="hidden"><div class="panel"><div class="toolbar"><input id="deckSearch" placeholder="Deck oder Streamer suchen …" oninput="renderDecks()"><select id="deckStatus" onchange="renderDecks()"><option value="">Alle Erfassungsstände</option><option value="complete">Vollständig erfasst</option><option value="partial">Teilweise erfasst</option></select><select id="deckKindFilter" onchange="renderDecks()"><option value="">Alle Deckarten</option><option value="regular">Normale Decks</option><option value="event">Event-Decks</option></select></div><div class="resultline"><span id="deckCount">–</span><span>Alle Streamer-Decks inklusive Event-Decks</span></div></div><div id="deckGrid" class="deck-grid"></div></section>
<section id="newView" class="hidden"><div class="info">Hier erscheinen Karten, die beim letzten erfolgreichen Abgleich neu entdeckt wurden.</div><div id="newGrid" class="cards"></div></section>
<section id="aboutView" class="hidden"><div class="panel"><h2 style="margin-top:0">Browser-Verbindung & Vollscan</h2><p class="sub">Der angemeldete Standardbrowser scannt die Sammlung, Streamerprofile und einzelne Deck-Detailseiten. Die Karten werden global dedupliziert; ihre Deck-Zuordnungen bleiben erhalten.</p><div id="bridgeStatus" class="info">Browser-Erweiterung noch nicht verbunden. Einmalig herunterladen und in Chrome/Edge laden.</div><div class="btn-row"><button class="primary" onclick="downloadExtension()">↓ Browser-Erweiterung herunterladen</button><button onclick="openCollection()">♻ Dropdex-Sammlung im Browser öffnen</button><button onclick="openSource()">↗ Alle Decks öffnen</button><button onclick="exportData()">↓ Archiv als JSON exportieren</button></div><ol class="sub list-text"><li>ZIP herunterladen und entpacken.</li><li>In Chrome <b>chrome://extensions</b> oder in Edge <b>edge://extensions</b> öffnen.</li><li>„Entwicklermodus“ einschalten und „Entpackte Erweiterung laden“ wählen.</li><li>Den entpackten Ordner <b>dropdex_browser_bridge</b> auswählen.</li><li>Dropdex im angemeldeten Browser öffnen und zur Sammlung wechseln.</li><li>Der Tiefenscan startet automatisch, sobald die Sammlung geladen ist.</li></ol><div id="bridgePath" class="sub"></div><hr class="separator"><h2>Öffentlicher Katalog-Abgleich</h2><p class="sub">Der öffentliche Listenabruf ergänzt öffentlich sichtbare Daten. Er ersetzt nicht den angemeldeten Browser-Vollscan.</p><div class="btn-row"><button onclick="syncNow()">↻ Öffentlichen Katalog erneut prüfen</button></div><hr class="separator"><div id="aboutStats" class="sub">Noch keine Daten vorhanden.</div><h3>Hinweise</h3><div id="warningList" class="sub">Keine Hinweise.</div><p class="sub">Die Erweiterung liest keine Passwörter, Cookies oder Tokens und führt keine Kauf-, Tausch- oder Kontoaktionen aus. Übertragen werden nur erkannte Kartendaten an 127.0.0.1. Die Datenbank bleibt lokal auf diesem PC.</p></div></section>
<section id="tradeView" class="hidden">
 <div class="panel">
  <div class="user-state-line"><div><h2 style="margin:0 0 5px">🔄 Tausch-Finder</h2><div class="sub">Wähle zwei Profile. Der Finder prüft gegenseitige Fehlkarten und Dubletten und stellt passende 1:1-Tausche nach identischer Seltenheit zusammen.</div></div><div class="status"><i id="tradeStatusDot" class="dot"></i><span id="tradeStatusLabel">Bereit</span></div></div>
  <div class="trade-select-grid" style="margin-top:14px">
   <div class="trade-select-card"><label for="tradeProfileA">Profil A – gibt Dubletten ab</label><label for="tradeProfileASearch">Dropdex-Namen direkt eingeben oder suchen</label><input id="tradeProfileASearch" type="search" autocomplete="off" placeholder="Username eingeben, z. B. FreeSchok …" oninput="filterTradeProfiles('A')" onkeydown="if(event.key==='Enter'){selectTopTradeProfile('A');}"><div class="trade-search-hint" id="tradeProfileASearchInfo">Du kannst den Namen direkt eintippen oder unten ein Profil auswählen.</div><select id="tradeProfileA" onchange="tradeProfileSelected('A')"><option value="">Profile werden geladen …</option></select><div class="trade-card-sub" id="tradeProfileAInfo">Sammlungsstatus wird geladen.</div></div>
   <div class="trade-select-card"><label for="tradeProfileB">Profil B – gibt Dubletten ab</label><label for="tradeProfileBSearch">Dropdex-Namen direkt eingeben oder suchen</label><input id="tradeProfileBSearch" type="search" autocomplete="off" placeholder="Username eingeben, z. B. Tank192 …" oninput="filterTradeProfiles('B')" onkeydown="if(event.key==='Enter'){selectTopTradeProfile('B');}"><div class="trade-search-hint" id="tradeProfileBSearchInfo">Du kannst den Namen direkt eintippen oder unten ein Profil auswählen.</div><select id="tradeProfileB" onchange="tradeProfileSelected('B')"><option value="">Profile werden geladen …</option></select><div class="trade-card-sub" id="tradeProfileBInfo">Sammlungsstatus wird geladen.</div></div>
  </div>
  <div class="user-actions" style="margin-top:14px"><button class="primary" id="tradeCompareBtn" onclick="runTradeCompare()">🔍 Profile vergleichen</button><button onclick="refreshTradeCollections()">↻ Beide Sammlungen neu prüfen</button><button onclick="loadTradeProfiles()">Profile aktualisieren</button></div>
  <div class="sub" id="tradeMessage" style="margin-top:10px">Es werden ausschließlich Kartenplätze verglichen, die in beiden gespeicherten Profil-Sammlungen bekannt sind.</div>
 </div>
 <div id="tradeResults" class="hidden">
  <div class="trade-kpis">
   <div class="trade-kpi"><span>Direkt passende 1:1-Tausche</span><b id="tradeDirectCount">0</b></div>
   <div class="trade-kpi"><span id="tradeACanGiveLabel">Profil A kann geben</span><b id="tradeACanGive">0</b></div>
   <div class="trade-kpi"><span id="tradeBCanGiveLabel">Profil B kann geben</span><b id="tradeBCanGive">0</b></div>
   <div class="trade-kpi"><span>Gemeinsam geprüfte Karten</span><b id="tradeCommonCount">0</b></div>
  </div>
  <div id="tradeWarnings"></div>
  <div class="panel"><div class="trade-column-title"><h3 style="margin:0">🧮 Dubletten-Erkennung</h3><span class="badge new">Mengen geprüft</span></div><div class="sub" style="margin-bottom:10px">Eine Karte zählt nur dann als Dublette, wenn die Profil-Sammlung mehr als eine Kopie für denselben Deck-Kartenplatz ausweist. Dieselbe Archivkarte in mehreren Decks wird nicht automatisch mehrfach gezählt.</div><div class="trade-kpis" style="margin:0"><div class="trade-kpi"><span id="tradeDupALabel">Profil A – Extra-Kopien</span><b id="tradeDupA">0</b></div><div class="trade-kpi"><span id="tradeDupBLabel">Profil B – Extra-Kopien</span><b id="tradeDupB">0</b></div><div class="trade-kpi"><span>Kartenplätze mit Dubletten (A/B)</span><b id="tradeDupSlots">0 / 0</b></div><div class="trade-kpi"><span>Für diesen 1:1-Tausch nutzbar</span><b id="tradeUsablePairs">0</b></div></div></div>
  <div class="toolbar" style="margin:12px 0"><label class="sub" style="display:flex;align-items:center;gap:8px"><input type="checkbox" id="tradeStrictOneToOne" checked onchange="applyTradeDisplayMode()"> Nur direkte 1:1-Tauschpaare anzeigen (genau 1 Karte gegen genau 1 Karte)</label></div>
  <div class="panel" id="tradeBundlePanel"><h3 style="margin-top:0">📦 Mehrkarten-Angebote</h3><div class="sub" style="margin-bottom:10px">Mehrere gleiche Seltenheitsstufen können als Paket zusammen angeboten werden. Die App fasst nur bereits passende 1:1-Paare zu gleich großen Paketen zusammen.</div><div id="tradeBundleList" class="community-list"><div class="sub">Keine Mehrkarten-Pakete verfügbar.</div></div></div>
  <div class="panel"><div class="trade-column-title"><h3 style="margin:0">✅ Sofort mögliche Tauschpaare</h3><span class="badge new" id="tradeDirectBadge">0 Paare</span></div><div class="sub" style="margin-bottom:12px">Jedes Paar ist ein 1:1-Tausch. Die Seltenheitsstufe ist auf beiden Seiten identisch – Epic nur gegen Epic, Rare nur gegen Rare usw.</div><div id="tradeDirectList" class="trade-match-list"></div></div>
  <div class="panel"><h3 style="margin-top:0">Tauschmöglichkeiten nach Seltenheit</h3><div class="user-table-wrap"><table class="trade-summary-table"><thead><tr><th>Seltenheit</th><th>A kann B geben</th><th>B kann A geben</th><th>1:1-Paare</th></tr></thead><tbody id="tradeRarityRows"></tbody></table></div></div>
  <div class="trade-open-grid" id="tradeOpenPanels">
   <div class="panel"><h3 style="margin-top:0" id="tradeOpenATitle">Offene Angebote von A</h3><div class="sub" style="margin-bottom:10px">A besitzt diese Karten doppelt und B fehlt sie. Für einen direkten 1:1-Tausch fehlt aktuell ein passendes Gegenangebot derselben Seltenheit.</div><div id="tradeOpenA" class="trade-open-list"></div></div>
   <div class="panel"><h3 style="margin-top:0" id="tradeOpenBTitle">Offene Angebote von B</h3><div class="sub" style="margin-bottom:10px">B besitzt diese Karten doppelt und A fehlt sie. Für einen direkten 1:1-Tausch fehlt aktuell ein passendes Gegenangebot derselben Seltenheit.</div><div id="tradeOpenB" class="trade-open-list"></div></div>
  </div>
 </div>
</section>
<div class="footer">Dropdex Kartenarchiv · Version 6.2.4 Desktop · Lokale Datenbank · Nur lesender Katalogabgleich</div>
</main></div><div id="modal" class="modal hidden" onclick="closeModal(event)"><div class="modal-card" id="modalContent"></div></div>
<script>
let currentPage=1,decksCache=[],debounceTimer=null,lastLoadedSync=null,deckCatalogVerified=false,deckCatalogOfficialTotal=0;
const $=id=>document.getElementById(id);
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function fmt(n){return Number(n||0).toLocaleString('de-DE');}
async function api(url,opts={}){const r=await fetch(url,opts);if(!r.ok)throw new Error('HTTP '+r.status);return r.json();}
async function openExternal(url){try{const u=new URL(String(url||''),location.href);if(!['http:','https:'].includes(u.protocol))return;if(window.pywebview?.api?.open_external){await window.pywebview.api.open_external(u.href);}else{window.open(u.href,'_blank','noopener');}}catch(e){console.error(e);}}
async function refreshState(){try{
 const s=await api('/api/state');$('statCards').textContent=fmt(s.found_cards);$('statDecks').textContent=(s.catalog_ids_available?fmt(s.stored_decks):'–')+' / '+fmt(s.total_decks);$('statDeckHint').textContent=fmt(s.total_streamers)+' Streamer · '+fmt(s.event_decks||0)+' Eventdecks (im Gesamtbestand)'+(s.deck_catalog_complete?' · Katalog vollständig':(s.catalog_ids_available?' · Teilprüfung':' · noch nicht verifiziert'));$('statNew').textContent=fmt(s.new_cards);$('statCoverage').textContent=s.card_count_over_expected>0?'Über Soll':(s.complete_catalog?'100% ✓':(s.coverage||0).toLocaleString('de-DE')+'%');$('coverageBar').style.width=Math.max(0,Math.min(100,s.coverage||0))+'%';$('statCoverageHint').textContent=fmt(s.found_cards)+' / '+fmt(s.expected_cards)+' eindeutige Katalogkarten'+(s.unassigned_cards?' · '+fmt(s.unassigned_cards)+' nicht zugeordnet':'')+(s.card_count_over_expected>0?' · '+fmt(s.card_count_over_expected)+' über Soll':'');
 const dc=s.deep_crawl||{};const deepActive=!!(dc.phase&&dc.phase!=='Tiefenscan abgeschlossen'&&!String(dc.phase).startsWith('Tiefenscan mit Fehlern beendet'));
 $('statusText').textContent=s.running?'Öffentlicher Abgleich …':(deepActive?'Tiefenscan: '+dc.phase:(s.status==='Fehler'?'Fehler':(s.complete_catalog?'Vollständiger Sollbestand erreicht':(s.last_sync?'Zuletzt: '+new Date(s.last_sync).toLocaleString('de-DE'):'Noch nicht synchronisiert'))));$('statusDot').className='dot '+((s.running||deepActive)?'live':(s.status==='Fehler'?'err':''));$('refreshBtn').disabled=!!s.running;$('refreshBtn').textContent=s.running?'⏳ Läuft …':'↻ Jetzt aktualisieren';
 if(s.running||deepActive){$('syncBanner').classList.remove('hidden');$('syncMessage').textContent=s.running?s.message+' ('+s.page+'/'+s.pages+')':(dc.phase+' · '+fmt(dc.profiles_done||0)+'/'+fmt(dc.profiles_total||0)+' Streamer · '+fmt(dc.decks_done||0)+'/'+fmt(dc.decks_total||0)+' Decks');const den=Number(dc.profiles_total||0)+Number(dc.decks_total||0);const pct=den?Math.round(((dc.profiles_done||0)+(dc.decks_done||0))/Math.max(1,den)*100):0;$('syncProgress').style.width=(s.running?(s.progress||0):pct)+'%';}else{$('syncBanner').classList.add('hidden');}
 if(s.error){$('warningBanner').textContent='Synchronisierungsfehler: '+s.error+' Der letzte lokale Stand bleibt erhalten.';$('warningBanner').classList.remove('hidden');}else if(s.card_count_over_expected>0){const dr=s.dedupe_report||{};$('warningBanner').textContent='Datenprüfung erforderlich: '+fmt(s.found_cards)+' eindeutige Kartendatensätze stehen '+fmt(s.expected_cards)+' Dropdex-Karten gegenüber ('+fmt(s.card_count_over_expected)+' über Soll). Beim letzten Deduplizieren wurden '+fmt(dr.duplicates_collapsed||0)+' Mehrfacheinträge zusammengeführt. Bitte im Admin-Bereich die Dublettenprüfung ausführen.';$('warningBanner').classList.remove('hidden');}else if(s.warning_count){$('warningBanner').textContent='Hinweis: '+s.warning_count+' Einträge konnten nicht vollständig ausgewertet werden. Öffne „Synchronisierung“ für Details.';$('warningBanner').classList.remove('hidden');}else{$('warningBanner').classList.add('hidden');}
 const crawlText=(dc.phase||'wartet')+' · Streamer '+fmt(dc.profiles_done||0)+'/'+fmt(dc.profiles_total||0)+(dc.profiles_reported?' (gemeldet '+fmt(dc.profiles_reported)+')':'')+' · Decks '+fmt(dc.decks_done||0)+'/'+fmt(dc.decks_total||0)+' · unvollständig '+fmt(dc.decks_incomplete||0)+' · Karten '+fmt(dc.cards_found_in_decks||0)+'/'+fmt(dc.cards_expected_in_decks||0)+' · globaler Sollwert '+fmt(dc.expected_global||0)+' · Seitenfehler '+fmt(dc.failed_pages||0);
 const dedupe=s.dedupe_report||{};$('aboutStats').textContent=`Status: ${s.status} · Letzter Katalogabgleich: ${s.last_sync?new Date(s.last_sync).toLocaleString('de-DE'):'noch keiner'} · Decks: ${fmt(s.stored_decks)} von ${fmt(s.total_decks)} · Kartendatensätze (stark dedupliziert): ${fmt(s.found_cards)} · Eventdecks: ${fmt(s.event_decks||0)} · Streamerprofile geprüft: ${fmt(s.streamer_profiles_scanned||0)}/${fmt(s.streamer_profiles_total||0)} · Globaler Sollbestand: ${fmt(s.expected_global_cards||s.expected_cards)} · Beim letzten Dedupe zusammengeführt: ${fmt(dedupe.duplicates_collapsed||0)} Mehrfacheinträge aus ${fmt(dedupe.input_records||0)} Datensätzen · Tiefenscan: ${crawlText} · Browser-Übertragungen: ${fmt(s.browser_capture_count)} · Kartendatensätze empfangen: ${fmt(s.browser_received_cards)}`;
 $('bridgeStatus').textContent=s.browser_connected?'Browser-Verbindung aktiv · '+crawlText+' · '+fmt(s.browser_received_cards)+' Kartendatensätze empfangen.':'Noch keine Kartendaten aus dem Browser empfangen. Erweiterung installieren, neu laden und Dropdex-Sammlung öffnen.';$('bridgePath').textContent='Erweiterungsordner (für „Entpackte Erweiterung laden“): '+(s.bridge_folder||'wird erstellt');$('warningList').innerHTML=(s.warnings&&s.warnings.length)?s.warnings.map(x=>'• '+esc(x)).join('<br>'):'Keine Hinweise.';
 if(!s.running&&s.last_sync&&s.last_sync!==lastLoadedSync){lastLoadedSync=s.last_sync;loadDecks();loadCards(currentPage);loadNewCards();}
 }catch(e){$('statusText').textContent='Lokale Verbindung nicht verfügbar';$('statusDot').className='dot err';}}
async function syncNow(){try{const d=await api('/api/sync',{method:'POST'});if(!d.started&&d.state?.running)return;refreshState();}catch(e){alert('Synchronisierung konnte nicht gestartet werden: '+e.message);}}
function debouncedLoad(){clearTimeout(debounceTimer);debounceTimer=setTimeout(()=>loadCards(1),250);}
async function loadCards(page=1){currentPage=page;const p=new URLSearchParams({page:String(page),limit:'60',q:$('searchBox').value,rarity:$('rarityFilter').value,deck:$('deckFilter').value,sort:$('sortFilter').value});try{const d=await api('/api/cards?'+p);$('resultCount').textContent=fmt(d.total)+' Karten gefunden';$('cardGrid').innerHTML=d.items.length?d.items.map(cardHtml).join(''):'<div class="empty" style="grid-column:1/-1"><strong>Keine Karten gefunden</strong>Ändere deine Suche oder starte eine Synchronisierung.</div>';renderPagination(d.pages,d.page);}catch(e){$('cardGrid').innerHTML='<div class="empty">Lokale Daten konnten nicht geladen werden.</div>';}}
function cardHtml(c){const rarity=['Common','Rare','Epic','Legendary'].includes(c.rarity)?c.rarity:'Common';return `<article class="card" onclick="showCard('${esc(c.id)}')">${c.image_url?`<img class="art" loading="lazy" src="${esc(c.image_url)}" alt="${esc(c.name)}" onerror="this.outerHTML='<div class=art-empty>🎴</div>'">`:'<div class="art-empty">🎴</div>'}<div class="card-body"><div class="card-title">${esc(c.name)}</div><div class="meta">${esc(c.deck_name)}<br>${esc(c.streamer)}</div><div class="badges"><span class="badge ${rarity}">${esc(c.rarity)}</span>${c.is_new?'<span class="badge new">NEU</span>':''}<span class="badge partial">${esc((c.source||'').includes('Browser')?'Browser':((c.source||'').includes('JSON')?'Datenquelle':'Katalog'))}</span>${c.is_ai?'<span class="badge">🤖 KI</span>':''}${c.is_18_plus?'<span class="badge">18+</span>':''}</div></div></article>`;}
function renderPagination(pages,page){if(pages<=1){$('pagination').innerHTML='';return;}$('pagination').innerHTML=`<button ${page<=1?'disabled':''} onclick="loadCards(${page-1})">←</button><span class="sub">Seite ${page} / ${pages}</span><button ${page>=pages?'disabled':''} onclick="loadCards(${page+1})">→</button>`;}
async function loadDecks(){try{const d=await api('/api/decks');decksCache=d.items||[];deckCatalogVerified=!!d.catalog_ids_available;deckCatalogOfficialTotal=Number(d.official_total||0);$('deckFilter').innerHTML='<option value="">Alle Decks</option>'+decksCache.map(x=>`<option value="${esc(x.id)}">${esc(x.name)}${x.is_event?' · Event':''}</option>`).join('');renderDecks();}catch(e){console.error(e);}}
function renderDecks(){
 if(!deckCatalogVerified){$('deckCount').textContent='Katalog noch nicht verifiziert';$('deckGrid').innerHTML=`<div class="empty" style="grid-column:1/-1"><strong>Offizielle Deckliste wurde noch nicht vollständig eingelesen.</strong>Dropdex meldet aktuell ${fmt(deckCatalogOfficialTotal)} Decks. Öffne Admin → Scraper & Monitoring, wähle den globalen Deckindex (oder Event-/Streamerindex) und starte die Suche manuell. Alte lokale Funddatensätze werden bis dahin nicht als gültige Gesamtzahl ausgegeben.</div>`;return;}
 const q=$('deckSearch').value.toLowerCase(),status=$('deckStatus').value,kind=$('deckKindFilter')?.value||'';
 const list=decksCache.filter(d=>(!q||(d.name+' '+d.streamer+' '+(d.event_name||'')).toLowerCase().includes(q))&&(!status||(status==='complete'?d.complete:!d.complete))&&(!kind||(kind==='event'?!!d.is_event:!d.is_event)));
 const eventCount=list.filter(d=>d.is_event).length;
 $('deckCount').textContent=fmt(list.length)+' Decks · '+fmt(eventCount)+' Event-Decks · '+fmt(new Set(list.map(d=>d.streamer||'Unbekannt')).size)+' Streamer';
 const groups=new Map();
 list.sort((a,b)=>(a.streamer||'Unbekannt').localeCompare(b.streamer||'Unbekannt','de')||(!!a.is_event-!!b.is_event)||String(a.name||'').localeCompare(String(b.name||''),'de'));
 for(const deck of list){const owner=deck.streamer||'Unbekannt';if(!groups.has(owner))groups.set(owner,[]);groups.get(owner).push(deck);}
 const deckCard=d=>{const pct=d.expected_cards?Math.min(100,d.visible_cards/d.expected_cards*100):0;return `<article class="deck"><h3>${esc(d.name)}</h3>${d.is_event?`<div class="badges"><span class="badge event">🎪 Eventdeck${d.event_name?' · '+esc(d.event_name):''}</span></div>`:''}<div class="deck-count"><span>${fmt(d.visible_cards)} von ${fmt(d.expected_cards)} Karten sichtbar</span><span>${pct.toFixed(0)}%</span></div><div class="mini-bar"><span style="width:${pct}%"></span></div><div class="badges"><span class="badge ${d.complete?'new':'partial'}">${d.complete?'Vollständig':'Teilweise'}</span><span class="badge">${esc(d.is_event?'Eventdeck':'Streamer-Deck')}</span></div><button style="width:100%;margin-top:12px" onclick="filterDeck('${esc(d.id)}')">Karten anzeigen</button></article>`;};
 $('deckGrid').innerHTML=groups.size?[...groups.entries()].map(([owner,items])=>`<section class="streamer-deck-group"><div class="streamer-deck-heading"><div><h2>${esc(owner)}</h2><small>${items[0]?.dropdex_decks_reported!==null&&items[0]?.dropdex_decks_reported!==undefined?'Dropdex-Profil: '+fmt(items[0].dropdex_decks_reported)+' veröffentlichte Decks · Archiv: '+fmt(items[0].dropdex_archive_decks_found??items.length)+' erkannt':'Archiv: '+fmt(items.length)+' Decks erkannt (Dropdex-Profilzahl noch nicht synchronisiert)'} · ${fmt(items.filter(d=>d.is_event).length)} Eventdecks lokal erfasst</small></div><a href="https://dropdex.de/de/decks?tab=streamers" target="_blank" rel="noopener">Streamer auf Dropdex ↗</a></div><div class="deck-grid">${items.map(deckCard).join('')}</div></section>`).join(''):'<div class="empty" style="grid-column:1/-1">Keine passenden Decks.</div>';
}
function filterDeck(id){$('deckFilter').value=id;switchTab('cards');loadCards(1);}
async function loadNewCards(){try{const d=await api('/api/cards?new=1&limit=200&sort=recent');$('newGrid').innerHTML=d.items.length?d.items.map(cardHtml).join(''):'<div class="empty" style="grid-column:1/-1"><strong>Keine neuen Karten</strong>Beim letzten Abgleich wurden keine neuen Karten gefunden.</div>';}catch(e){console.error(e);}}
async function showCard(id){try{const d=await api('/api/card?id='+encodeURIComponent(id));const c=d.item;if(!c)return;const rarity=['Common','Rare','Epic','Legendary'].includes(c.rarity)?c.rarity:'Common';const refs=Array.isArray(c.deck_refs)?c.deck_refs:[];$('modalContent').innerHTML=`<div>${c.image_url?`<img src="${esc(c.image_url)}" alt="${esc(c.name)}">`:'<div class="art-empty">🎴</div>'}</div><div><button class="modal-close" onclick="$('modal').classList.add('hidden')">✕</button><h2>${esc(c.name)}</h2><div class="badges"><span class="badge ${rarity}">${esc(c.rarity)}</span>${c.is_new?'<span class="badge new">NEU</span>':''}${c.is_ai?'<span class="badge">🤖 KI</span>':''}${c.is_18_plus?'<span class="badge">18+</span>':''}</div><p class="sub">Haupt-Deck: ${esc(c.deck_name)}<br>Streamer: ${esc(c.streamer)}<br>Kartennummer: ${c.index||'–'} / ${c.expected_in_deck||'–'}<br>Weitere Deck-Zuordnungen: ${Math.max(0,refs.length-1)}</p><p class="sub">Quelle: ${esc(c.source||'Öffentlicher Dropdex-Katalog')}</p>${refs.length?'<h3>Deck-Zuordnungen</h3><div class="sub list-text">'+refs.map(r=>esc(r.deck_name||'Deck')+' – '+esc(r.streamer||'Unbekannt')+(r.index?' · Nr. '+r.index:'')).join('<br>')+'</div>':''}<button onclick="openExternal('${esc(c.image_url||'https://dropdex.de/de/decks')}')">In Dropdex öffnen ↗</button></div>`;$('modal').classList.remove('hidden');}catch(e){console.error(e);}}
function closeModal(e){if(e.target.id==='modal')$('modal').classList.add('hidden');}
function switchTab(tab){document.querySelectorAll('.nav button').forEach(b=>b.classList.toggle('active',b.dataset.tab===tab));$('cardsView').classList.toggle('hidden',tab!=='cards');$('decksView').classList.toggle('hidden',tab!=='decks');$('newView').classList.toggle('hidden',tab!=='new');$('aboutView').classList.toggle('hidden',tab!=='about');const titles={cards:['Kartenarchiv','Alle öffentlich auffindbaren Dropdex-Karten an einem Ort.'],decks:['Decks & Streamer','Übersicht über Deckgrößen und tatsächlich gefundene Karten.'],new:['Neue Karten','Beim letzten Abgleich neu entdeckte Karten.'],about:['Synchronisierung','Datenquelle, Abgleichstatus und Export.']};$('pageTitle').textContent=titles[tab][0];$('pageSub').textContent=titles[tab][1];if(tab==='decks')loadDecks();if(tab==='new')loadNewCards();}
function exportData(){location.href='/api/export';}function downloadExtension(){location.href='/api/extension.zip';}
function openSource(){openExternal('https://dropdex.de/de/decks?tab=all');}function openCollection(){openExternal('https://dropdex.de/de/sammlung');}
document.querySelectorAll('.nav button').forEach(b=>b.addEventListener('click',()=>switchTab(b.dataset.tab)));
let statePollBusy=false;
async function guardedRefreshState(){if(statePollBusy||document.visibilityState==='hidden')return;statePollBusy=true;try{await refreshState();}finally{statePollBusy=false;}}
guardedRefreshState();loadCards(1);
// Große Deckliste erst nach dem ersten sichtbaren UI-Aufbau nachladen.
window.setTimeout(()=>{if(document.visibilityState!=='hidden')loadDecks();},1800);
setInterval(guardedRefreshState,9000);
</script></body></html>'''


# ---------------------------------------------------------------------------
# Integrierter Dropdex-User-Scraper (läuft im selben Desktop-Prozess)
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Manuelle Suchsteuerung – beim Programmstart werden KEINE Web-Suchen gestartet.
# Die Auswahl wird lokal gespeichert und erst durch einen ausdrücklichen Start verwendet.
# ---------------------------------------------------------------------------
SEARCH_SETTINGS_FILE = DATA_DIR / "dropdex_suchauswahl.json"
SEARCH_SETTINGS_LOCK = threading.RLock()
SEARCH_SETTINGS_DEFAULT: dict[str, Any] = {
    "regular_decks": False,
    "event_decks": False,
    "streamer_profiles": False,
    "user_finder": False,
    "user_source_stats": False,
    "user_source_leaderboard": False,
    "user_source_home": False,
    "user_profile_crawl": False,
    "user_collections": False,
}
SEARCH_SETTINGS: dict[str, Any] = dict(SEARCH_SETTINGS_DEFAULT)


def normalize_search_settings(value: Any) -> dict[str, bool]:
    incoming = value if isinstance(value, dict) else {}
    return {key: bool(incoming.get(key, default)) for key, default in SEARCH_SETTINGS_DEFAULT.items()}


def load_search_settings() -> dict[str, bool]:
    global SEARCH_SETTINGS
    with SEARCH_SETTINGS_LOCK:
        try:
            if SEARCH_SETTINGS_FILE.exists():
                raw = json.loads(SEARCH_SETTINGS_FILE.read_text(encoding="utf-8"))
                SEARCH_SETTINGS = normalize_search_settings(raw)
            else:
                SEARCH_SETTINGS = dict(SEARCH_SETTINGS_DEFAULT)
                save_search_settings(SEARCH_SETTINGS)
        except Exception:
            logging.exception("Suchauswahl konnte nicht geladen werden; verwende Standardauswahl.")
            SEARCH_SETTINGS = dict(SEARCH_SETTINGS_DEFAULT)
        return dict(SEARCH_SETTINGS)


def save_search_settings(value: Any) -> dict[str, bool]:
    global SEARCH_SETTINGS
    normalized = normalize_search_settings(value)
    with SEARCH_SETTINGS_LOCK:
        SEARCH_SETTINGS = normalized
        temp = SEARCH_SETTINGS_FILE.with_suffix(SEARCH_SETTINGS_FILE.suffix + ".tmp")
        temp.write_text(json.dumps(normalized, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, SEARCH_SETTINGS_FILE)
    return dict(normalized)


load_search_settings()

USER_SOURCE_URLS = [
    BASE_URL + "/de/bestenliste?tab=stats",
    BASE_URL + "/de/bestenliste",
    BASE_URL + "/de",
]
USER_TARGET_DEFAULT = 1200
USER_CSV_FILE = APP_DIR / "dropdex_alle_user.csv"
NEW_USER_CSV_FILE = APP_DIR / "dropdex_neue_user.csv"
USER_SCRAPER_AUTOSTART = False
USER_HTTP_WORKERS = 2
USER_BASE_DELAY = (3.0, 6.0)
USER_IDLE_DELAY = (60.0, 120.0)
USER_IDLE_AFTER_SECONDS = 1800
USER_MAX_SLOWDOWN = 16.0
USER_FALLBACK_AFTER = 3
USER_DISABLE_AFTER = 3
USER_PROFILE_CRAWL = True
USER_CRAWL_GIVE_UP_AFTER = 60
USER_MAX_DYNAMIC_SOURCES = 60
USER_BROWSER_DELAY = (5.0, 10.0)
USER_SCROLL_MAX = 15
USER_RESTART_BROWSER_AFTER = 200
USER_STATS_EVERY_SECONDS = 60
USER_SAVE_EVERY_SECONDS = 10
USER_INITIAL_FILL_SECONDS = 120
USER_SCRAPER_USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
USER_DISCORD_WEBHOOK = os.environ.get("DISCORD_NEWUSER_WEBHOOK", "").strip()
USER_ID_PATTERN = r"c[a-z0-9]{24}"
USER_ID_ANY_RE = re.compile(r"de[\\/]+u[\\/]+(" + USER_ID_PATTERN + r")", re.I)
USER_TOTAL_RE = re.compile(r"([\d.]{1,7})\s*(?:<[^>]*>\s*)*registrierte\s+Accounts", re.I)
USER_BAD_TITLES = {"dropdex", "dropdex.de", "profil", "profile"}
USER_LOCK = threading.RLock()
USER_STATE: dict[str, Any] = {
    "is_scraping": False,
    "found_users": {},
    "stop_requested": False,
    "last_error": None,
    "target": USER_TARGET_DEFAULT,
}
USER_NEW_LOG: list[tuple[str, str, str]] = []
USER_CRAWLER_REF: dict[str, Any] = {"crawler": None}
USER_SCRAPER_THREAD: threading.Thread | None = None

# ---------------------------------------------------------------------------
# Öffentliche Dropdex-Profil-Sammlungen (?tab=collection)
# ---------------------------------------------------------------------------
USER_COLLECTION_FILE = DATA_DIR / "dropdex_user_sammlungen.json"
USER_COLLECTION_RESCAN_HOURS = 168       # vollständige Sammlungen höchstens wöchentlich neu prüfen
USER_COLLECTION_PARTIAL_RESCAN_HOURS = 24
USER_COLLECTION_MAX_DECKS_PER_PROFILE = 1000  # globaler Katalog (270+) inklusive Eventdecks
USER_COLLECTION_DELAY = (0.75, 1.45)
USER_COLLECTION_LOCK = threading.RLock()
USER_COLLECTION_DATA: dict[str, Any] = {"version": 1, "updated_at": None, "users": {}}
USER_COLLECTION_FORCE_QUEUE: set[str] = set()  # legacy import compatibility; new scanner owns its own queue

# Eigenständiger Sammlungs-Scraper: vollständig getrennt vom User-Finder.
COLLECTION_SCRAPER_AUTOSTART = False
COLLECTION_SCRAPER_POLL_SECONDS = 12.0
COLLECTION_SCRAPER_STATE: dict[str, Any] = {
    "is_running": False,
    "stop_requested": False,
    "last_error": None,
    "message": "Sammlungs-Scraper wartet auf Start.",
    "current_profile": "",
    "current_uid": "",
    "current_deck": "",
    "current_deck_index": 0,
    "current_deck_total": 0,
    "queue_size": 0,
    "profiles_known": 0,
    "profiles_scanned_session": 0,
    "last_profile": "",
    "last_scan": None,
    "requests": 0,
}
COLLECTION_SCRAPER_LOCK = threading.RLock()
COLLECTION_SCRAPER_FORCE_QUEUE: deque[str] = deque()
COLLECTION_SCRAPER_FORCE_SET: set[str] = set()
COLLECTION_SCRAPER_REF: dict[str, Any] = {"scanner": None}
COLLECTION_SCRAPER_THREAD: threading.Thread | None = None


def _repair_embedded_x_quantity_false_positives(users: dict[str, Any]) -> int:
    """Korrigiert falsche Dubletten, wenn das x+Zahl-Suffix Teil des Kartennamens ist.

    Beispiel von Dropdex: "Annix18" steht als Kartenname an Position 3/16.
    Auf der Original-Sammlungsseite gibt es bei dieser Karte KEIN ×18-Badge.
    Ältere Parser-Versionen haben das x im Namen trotzdem als Multiplikator gelesen.

    Nur ein explizites, kartenbezogenes Datenattribut bleibt als Mengenbeweis bestehen.
    Alle schwächeren Text-/Legacy-Quellen werden bei passendem Namenssuffix korrigiert.
    """
    repaired = 0
    trusted_sources = {"data-attribute", "dropdex-quantity-field", "structured-quantity"}
    for record in users.values() if isinstance(users, dict) else []:
        if not isinstance(record, dict):
            continue
        for deck in record.get("decks", []) if isinstance(record.get("decks"), list) else []:
            if not isinstance(deck, dict):
                continue
            for card in deck.get("cards", []) if isinstance(deck.get("cards"), list) else []:
                if not isinstance(card, dict):
                    continue
                quantity = max(0, safe_int(card.get("quantity")))
                source = clean_text(card.get("quantity_source")).casefold()
                name = clean_text(card.get("name"))
                match = re.search(r"x(\d{1,5})$", name, re.I)
                if (quantity > 1 and match and safe_int(match.group(1)) == quantity
                        and source not in trusted_sources):
                    card["quantity"] = 1
                    card["duplicate_copies"] = 0
                    card["quantity_source"] = "corrected-card-name-x-suffix"
                    card["quantity_verified"] = False
                    card["quantity_warning"] = (
                        "Das x+Zahl-Suffix gehört zum Kartennamen; keine Dublette. "
                        "Eine Mehrfachmenge wird nur aus einem kartenbezogenen Dropdex-Datenattribut übernommen."
                    )
                    repaired += 1

        # Kennzahlen direkt aus den bereinigten Kartendaten neu aufbauen.
        duplicate_slots = duplicate_copies = owned_copies = 0
        for deck in record.get("decks", []) if isinstance(record.get("decks"), list) else []:
            if not isinstance(deck, dict):
                continue
            deck_owned = [c for c in deck.get("cards", [])
                          if isinstance(c, dict) and (c.get("ownership_status") == "owned" or c.get("owned"))]
            deck_duplicate_slots = sum(1 for c in deck_owned if safe_int(c.get("quantity"), 1) > 1)
            deck_duplicate_copies = sum(max(0, safe_int(c.get("quantity"), 1) - 1) for c in deck_owned)
            deck["duplicate_card_slots"] = deck_duplicate_slots
            deck["duplicate_copies"] = deck_duplicate_copies
            duplicate_slots += deck_duplicate_slots
            duplicate_copies += deck_duplicate_copies
            owned_copies += sum(max(1, safe_int(c.get("quantity"), 1)) for c in deck_owned)
        record["duplicate_card_slots"] = duplicate_slots
        record["duplicate_copies"] = duplicate_copies
        record["owned_card_copies"] = owned_copies
    return repaired


def load_user_collection_data() -> None:
    """Lädt lokal gespeicherte Profil-Alben, ohne bestehende Daten zu verlieren."""
    global USER_COLLECTION_DATA
    with USER_COLLECTION_LOCK:
        if not USER_COLLECTION_FILE.exists():
            USER_COLLECTION_DATA = {"version": 1, "updated_at": None, "users": {}}
            return
        try:
            data = json.loads(USER_COLLECTION_FILE.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Ungültiges Sammlungsformat")
            users = data.get("users") if isinstance(data.get("users"), dict) else {}
            USER_COLLECTION_DATA = {"version": 1, "updated_at": data.get("updated_at"), "users": users}
            repaired_quantities = _repair_embedded_x_quantity_false_positives(users)
            if repaired_quantities:
                # Vor der automatischen Korrektur eine unveränderte Kopie behalten.
                backup = USER_COLLECTION_FILE.with_name(
                    f"{USER_COLLECTION_FILE.stem}.vor-mengen-fix-{datetime.now():%Y%m%d-%H%M%S}.json"
                )
                try:
                    shutil.copy2(USER_COLLECTION_FILE, backup)
                except OSError:
                    logging.exception("Sicherung vor Mengen-Korrektur fehlgeschlagen")
                    raise
                temp = USER_COLLECTION_FILE.with_suffix(USER_COLLECTION_FILE.suffix + ".tmp")
                temp.write_text(json.dumps(USER_COLLECTION_DATA, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(temp, USER_COLLECTION_FILE)
                logging.warning(
                    "Sammlungs-Mengen korrigiert: %s mögliche x+Zahl-Kartennamen nicht mehr als Dubletten gewertet. Sicherung: %s",
                    repaired_quantities, backup.name
                )
        except Exception:
            logging.exception("Dropdex-Profil-Sammlungen konnten nicht geladen werden")
            backup = USER_COLLECTION_FILE.with_name(
                f"{USER_COLLECTION_FILE.stem}.broken-{datetime.now():%Y%m%d-%H%M%S}.json"
            )
            try:
                USER_COLLECTION_FILE.replace(backup)
            except OSError:
                pass
            USER_COLLECTION_DATA = {"version": 1, "updated_at": None, "users": {}}


def save_user_collection_data() -> None:
    with USER_COLLECTION_LOCK:
        USER_COLLECTION_DATA["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        temp = USER_COLLECTION_FILE.with_suffix(USER_COLLECTION_FILE.suffix + ".tmp")
        temp.write_text(json.dumps(USER_COLLECTION_DATA, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, USER_COLLECTION_FILE)


def _collection_duplicate_metrics(record: dict[str, Any]) -> dict[str, int]:
    """Nutzt dieselbe vorsichtige Identitäts- und Besitzlogik wie der Tausch-Finder."""
    inventory = _trade_inventory(record)
    owned = [item for item in inventory.values()
             if item.get("ownership_status") == "owned" and not item.get("identity_conflict")]
    duplicate_items = [item for item in owned if safe_int(item.get("quantity")) > 1]
    return {
        "duplicate_card_slots": len(duplicate_items),
        "duplicate_copies": sum(max(0, safe_int(item.get("quantity")) - 1) for item in duplicate_items),
        "owned_card_copies_calculated": sum(max(1, safe_int(item.get("quantity"), 1)) for item in owned),
        "unknown_card_slots": sum(1 for item in inventory.values() if item.get("ownership_status") == "unknown"),
    }

def get_user_collection_record(uid: str) -> dict[str, Any] | None:
    if not re.fullmatch(USER_ID_PATTERN, str(uid or ""), re.I):
        return None
    with USER_COLLECTION_LOCK:
        record = USER_COLLECTION_DATA.get("users", {}).get(uid)
        result = copy.deepcopy(record) if isinstance(record, dict) else None
    if result is not None:
        # Auch ältere 6.0-Datensätze erhalten die Dubletten-Anzeige ohne erneuten Webscan.
        metrics = _collection_duplicate_metrics(result)
        result["duplicate_card_slots"] = metrics["duplicate_card_slots"]
        result["duplicate_copies"] = metrics["duplicate_copies"]
        result.setdefault("owned_card_copies", metrics["owned_card_copies_calculated"])
    return result


def put_user_collection_record(uid: str, record: dict[str, Any]) -> None:
    if not re.fullmatch(USER_ID_PATTERN, str(uid or ""), re.I):
        return
    previous_snapshot = None
    updated_snapshot = None
    with USER_COLLECTION_LOCK:
        users = USER_COLLECTION_DATA.setdefault("users", {})
        previous = users.get(uid) if isinstance(users.get(uid), dict) else {}
        previous_snapshot = copy.deepcopy(previous) if previous.get("decks") else None
        # Ein fehlgeschlagener Abruf darf eine zuvor gespeicherte Sammlung nicht löschen.
        if record.get("status") in {"unavailable", "error"} and previous.get("decks"):
            previous.update({k: v for k, v in record.items() if k not in {"decks", "owned_cards", "missing_cards"}})
            previous["status"] = "stale"
            previous.setdefault("warnings", []).append(clean_text(record.get("message"))[:240])
            users[uid] = previous
        else:
            users[uid] = copy.deepcopy(record)
        USER_COLLECTION_DATA["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        temp = USER_COLLECTION_FILE.with_suffix(USER_COLLECTION_FILE.suffix + ".tmp")
        temp.write_text(json.dumps(USER_COLLECTION_DATA, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, USER_COLLECTION_FILE)
        updated_snapshot = copy.deepcopy(users.get(uid))
    if updated_snapshot and updated_snapshot.get("status") not in {"error", "unavailable", "stale"}:
        try:
            record_collection_history(uid, previous_snapshot, updated_snapshot)
            record_watchlist_collection_changes(uid, previous_snapshot or {}, updated_snapshot)
            evaluate_collection_alerts(uid)
        except Exception:
            logging.exception("Sammlungsverlauf/Alarme für %s konnten nicht gespeichert werden", uid)
    schedule_search_index_rebuild()


def user_collection_stats() -> dict[str, Any]:
    with USER_COLLECTION_LOCK:
        records = [r for r in USER_COLLECTION_DATA.get("users", {}).values() if isinstance(r, dict)]
        complete = sum(1 for r in records if r.get("status") == "complete")
        partial = sum(1 for r in records if r.get("status") in {"partial", "stale"})
        owned = sum(safe_int(r.get("owned_card_slots")) for r in records)
        missing = sum(safe_int(r.get("missing_card_slots")) for r in records)
        decks = sum(safe_int(r.get("decks_scanned")) for r in records)
        duplicate_slots = duplicate_copies = 0
        for record in records:
            metrics = _collection_duplicate_metrics(record)
            duplicate_slots += safe_int(metrics.get("duplicate_card_slots"))
            duplicate_copies += safe_int(metrics.get("duplicate_copies"))
        return {
            "profiles_scanned": len(records), "profiles_complete": complete,
            "profiles_partial": partial, "decks_scanned": decks,
            "owned_card_slots": owned, "missing_card_slots": missing,
            "duplicate_card_slots": duplicate_slots, "duplicate_copies": duplicate_copies,
            "updated_at": USER_COLLECTION_DATA.get("updated_at"),
            "file": str(USER_COLLECTION_FILE),
        }



# ---------------------------------------------------------------------------
# 1:1-Tausch-Finder zwischen zwei öffentlichen Dropdex-Profil-Sammlungen
# ---------------------------------------------------------------------------
TRADE_RARITY_ORDER = {
    "SHINY": 0, "LEGENDARY": 1, "EPIC": 2,
    "RARE": 3, "UNCOMMON": 4, "COMMON": 5,
}
TRADE_RARITY_LABELS = {
    "SHINY": "Shiny", "LEGENDARY": "Legendary", "EPIC": "Epic",
    "RARE": "Rare", "UNCOMMON": "Uncommon", "COMMON": "Common",
    "UNKNOWN": "Unbekannt",
}


def normalize_trade_rarity(value: Any) -> str:
    """Kanonisiert Dropdex-Seltenheiten; unbekannte Werte werden nicht gematcht."""
    raw = clean_text(value).upper().replace("Ä", "AE").replace("Ö", "OE").replace("Ü", "UE")
    aliases = {
        "COMMON": "COMMON", "NORMAL": "COMMON", "GEWOEHNLICH": "COMMON",
        "UNCOMMON": "UNCOMMON", "UNGEWOEHNLICH": "UNCOMMON",
        "RARE": "RARE", "SELTEN": "RARE",
        "EPIC": "EPIC", "EPISCH": "EPIC",
        "LEGENDARY": "LEGENDARY", "LEGENDAER": "LEGENDARY",
        "SHINY": "SHINY", "GLAENZEND": "SHINY",
    }
    return aliases.get(raw, "UNKNOWN")



def _trade_card_identity(deck_id: str, card: dict[str, Any]) -> str:
    """Exakte Profilidentität: Dropdex-Deck-ID + Kartenplatz, danach starke Karten-ID."""
    index = safe_int(card.get("index"))
    if deck_id and index > 0:
        return f"slot:{deck_id}:{index}"
    site_id = clean_text(card.get("site_card_id") or card.get("site_id") or card.get("card_id"))
    if site_id:
        return "site:" + site_id.casefold()
    asset = clean_text(card.get("asset_id")) or asset_fingerprint(card.get("image_url"))
    if asset:
        return "asset:" + asset.casefold()
    return ""


def _trade_site_ids(card: dict[str, Any]) -> set[str]:
    values = [card.get("site_card_id"), card.get("site_id"), card.get("card_id")]
    if isinstance(card.get("site_card_ids"), list):
        values.extend(card["site_card_ids"])
    return {clean_text(value).casefold() for value in values if clean_text(value)}


def _trade_asset_ids(card: dict[str, Any]) -> set[str]:
    values = [card.get("asset_id"), card.get("assetId"), asset_fingerprint(card.get("image_url"))]
    for key in ("asset_ids", "image_fingerprints"):
        if isinstance(card.get(key), list):
            values.extend(card[key])
    return {clean_text(value).casefold() for value in values if clean_text(value)}


def _trade_identity_compatible(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Prüft Kartenidentität konservativ; widersprüchliche Datensätze dürfen nie gehandelt werden."""
    if left.get("identity_conflict") or right.get("identity_conflict"):
        return False
    left_sites, right_sites = _trade_site_ids(left), _trade_site_ids(right)
    if left_sites and right_sites:
        return bool(left_sites & right_sites)
    left_assets, right_assets = _trade_asset_ids(left), _trade_asset_ids(right)
    if left_assets and right_assets:
        return bool(left_assets & right_assets)
    left_name = re.sub(r"\s+", " ", clean_text(left.get("name"))).casefold()
    right_name = re.sub(r"\s+", " ", clean_text(right.get("name"))).casefold()
    if left_name and right_name and left_name != right_name:
        return False
    left_fallback = clean_text(left.get("fallback_key") or left.get("id"))
    right_fallback = clean_text(right.get("fallback_key") or right.get("id"))
    return bool(left_fallback and left_fallback == right_fallback)

def _raw_ownership_state(raw: dict[str, Any], deck: dict[str, Any], record: dict[str, Any]) -> str:
    """Liefert owned/missing/unknown. Unsichtbare Slots alter Scans werden nie als fehlend geraten."""
    if raw.get("identity_conflict"):
        return "unknown"
    quantity = max(0, safe_int(raw.get("quantity")))
    if bool(raw.get("owned")) or quantity > 0:
        return "owned"
    state = clean_text(raw.get("ownership_status")).lower()
    if state in {"owned", "missing", "unknown"}:
        return state
    # Alte 6.1.x-Datensätze berechneten missing_indices aus allen unsichtbaren Slots.
    # Nur der neue Abdeckungsmarker beweist, dass der gesamte Deckslotbestand geprüft wurde.
    if deck.get("ownership_page_complete"):
        return "missing"
    return "unknown"

def _trade_inventory(record: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Eine Position je Deckslot; Besitzstatus und Kartendaten werden quellenübergreifend geprüft."""
    inventory: dict[str, dict[str, Any]] = {}
    for deck in record.get("decks", []) if isinstance(record.get("decks"), list) else []:
        if not isinstance(deck, dict):
            continue
        deck_id = clean_text(deck.get("site_deck_id"))
        deck_name = clean_text(deck.get("name")) or ("Deck " + deck_id[:8] if deck_id else "Unbekanntes Deck")
        for raw in deck.get("cards", []) if isinstance(deck.get("cards"), list) else []:
            if not isinstance(raw, dict):
                continue
            key = _trade_card_identity(deck_id, raw)
            if not key:
                continue
            rarity = normalize_trade_rarity(raw.get("rarity"))
            state = _raw_ownership_state(raw, deck, record)
            quantity = max(0, safe_int(raw.get("quantity")))
            if state == "owned":
                quantity = max(1, quantity)
            else:
                quantity = 0
            item = {
                "id": key,
                "fallback_key": f"slot:{deck_id}:{safe_int(raw.get('index'))}" if deck_id and safe_int(raw.get("index")) > 0 else key,
                "site_deck_id": deck_id,
                "deck": deck_name,
                "index": safe_int(raw.get("index")),
                "name": clean_text(raw.get("name")) or "Unbekannte Karte",
                "rarity": rarity,
                "rarity_label": TRADE_RARITY_LABELS.get(rarity, "Unbekannt"),
                "image_url": clean_text(raw.get("image_url")),
                "site_card_id": clean_text(raw.get("site_card_id") or raw.get("site_id") or raw.get("card_id")),
                "site_card_ids": sorted(_trade_site_ids(raw)),
                "asset_id": clean_text(raw.get("asset_id")) or asset_fingerprint(raw.get("image_url")),
                "asset_aliases": sorted(_trade_asset_ids(raw)),
                "owned": state == "owned",
                "missing": state == "missing",
                "ownership_status": state,
                "quantity": quantity,
                "available_copies": max(0, quantity - 1) if state == "owned" else 0,
                "duplicate_copies": max(0, quantity - 1) if state == "owned" else 0,
                "quantity_source": clean_text(raw.get("quantity_source")) or ("legacy-owned-default" if state == "owned" and safe_int(raw.get("quantity")) < 1 else "stored"),
                "quantity_evidence": clean_text(raw.get("quantity_evidence") or raw.get("quantity_source_detail") or raw.get("quantity_source")),
                "quantity_observed_at": clean_text(raw.get("quantity_observed_at") or raw.get("observed_at") or record.get("last_checked") or record.get("updated_at")),
                "source_page_url": clean_text(raw.get("source_page_url") or raw.get("page_url") or deck.get("url") or record.get("profile_url")),
                "identity_conflict": bool(raw.get("identity_conflict")),
            }
            previous = inventory.get(key)
            if previous is None:
                inventory[key] = item
                continue
            previous_sites, current_sites = set(previous.get("site_card_ids", [])), set(item.get("site_card_ids", []))
            previous_assets, current_assets = set(previous.get("asset_aliases", [])), set(item.get("asset_aliases", []))
            identity_conflict = bool(previous.get("identity_conflict") or item.get("identity_conflict"))
            if previous_sites and current_sites:
                identity_conflict = identity_conflict or not bool(previous_sites & current_sites)
            elif previous_assets and current_assets:
                identity_conflict = identity_conflict or not bool(previous_assets & current_assets)
            previous_name = re.sub(r"\s+", " ", clean_text(previous.get("name"))).casefold()
            current_name = re.sub(r"\s+", " ", clean_text(item.get("name"))).casefold()
            if not previous_sites and not current_sites and not previous_assets and not current_assets and previous_name and current_name and previous_name != current_name:
                identity_conflict = True
            previous["identity_conflict"] = identity_conflict
            states = {previous.get("ownership_status"), item.get("ownership_status")}
            if identity_conflict:
                merged_state = "unknown"
            elif "owned" in states:
                merged_state = "owned"
            elif states == {"missing"}:
                merged_state = "missing"
            else:
                merged_state = "unknown"
            previous["ownership_status"] = merged_state
            previous["owned"] = merged_state == "owned"
            previous["missing"] = merged_state == "missing"
            if merged_state == "owned":
                previous["quantity"] = max(1, safe_int(previous.get("quantity")), quantity)
                previous["available_copies"] = max(0, previous["quantity"] - 1)
                previous["duplicate_copies"] = previous["available_copies"]
            else:
                previous["quantity"] = 0
                previous["available_copies"] = 0
                previous["duplicate_copies"] = 0
            if previous.get("rarity") == "UNKNOWN" and rarity != "UNKNOWN":
                previous["rarity"] = rarity
                previous["rarity_label"] = TRADE_RARITY_LABELS.get(rarity, "Unbekannt")
            for field in ("name", "image_url", "site_card_id", "asset_id"):
                if not previous.get(field) and item.get(field):
                    previous[field] = item[field]
            previous["site_card_ids"] = sorted(previous_sites | current_sites)
            previous["asset_aliases"] = sorted(previous_assets | current_assets)
    return inventory

def trade_duplicate_summary(record: dict[str, Any]) -> dict[str, Any]:
    """Zählt nur bestätigte, widerspruchsfreie Extra-Kopien; eine letzte Kopie bleibt geschützt."""
    inventory = _trade_inventory(record)
    owned = [item for item in inventory.values()
             if item.get("ownership_status") == "owned" and not item.get("identity_conflict")]
    duplicate_items = [item for item in owned if safe_int(item.get("quantity")) > 1]
    extra_copies = sum(max(0, safe_int(item.get("quantity")) - 1) for item in duplicate_items)
    return {
        "owned_slots": len(owned),
        "missing_slots": sum(1 for item in inventory.values() if item.get("ownership_status") == "missing"),
        "unknown_slots": sum(1 for item in inventory.values() if item.get("ownership_status") == "unknown"),
        "duplicate_slots": len(duplicate_items),
        "duplicate_copies": extra_copies,
        "owned_copies": sum(max(1, safe_int(item.get("quantity"), 1)) for item in owned),
        "items": sorted(duplicate_items, key=lambda item: (
            TRADE_RARITY_ORDER.get(item.get("rarity"), 99),
            clean_text(item.get("deck")).casefold(), safe_int(item.get("index")),
            clean_text(item.get("name")).casefold(),
        )),
    }

def get_community_settings() -> dict[str, Any]:
    """Liefert das einmalig hinterlegte eigene Dropdex-Profil."""
    with COMMUNITY_LOCK:
        settings = dict(COMMUNITY_DATA.get("settings", {}))
    uid = clean_text(settings.get("my_profile_uid"))
    users = _known_user_map()
    if uid and uid not in users:
        # Profile können aus der Sammlung bekannt sein, obwohl der User-CSV-Eintrag fehlt.
        record = get_user_collection_record(uid)
        if record:
            users[uid] = clean_text(record.get("username")) or uid
        else:
            uid = ""
    return {
        "my_profile_uid": uid,
        "my_profile_username": users.get(uid, "") if uid else "",
        "is_configured": bool(uid),
    }


def set_my_profile(uid: str) -> tuple[bool, str, dict[str, Any]]:
    """Speichert das eigene Profil als Standard für Tausch-Finder und Community-Funktionen."""
    uid = clean_text(uid)
    if not uid or not _valid_uid(uid):
        return False, "Bitte wähle ein gültiges Dropdex-Profil aus.", get_community_settings()
    users = _known_user_map()
    record = get_user_collection_record(uid)
    if uid not in users and not record:
        return False, "Dieses Profil ist noch nicht im lokalen User-Archiv. Bitte zuerst den User erfassen.", get_community_settings()
    username = users.get(uid) or clean_text((record or {}).get("username")) or uid
    with COMMUNITY_LOCK:
        settings = COMMUNITY_DATA.setdefault("settings", {})
        settings["my_profile_uid"] = uid
        settings["my_profile_username"] = username
    save_community_data()
    return True, f"Dein Dropdex-Profil wurde auf {username} gesetzt.", get_community_settings()


def get_trade_profiles() -> dict[str, Any]:
    """Gibt alle bekannten Profile samt Sammlungsstatus für die zwei Auswahlfelder zurück."""
    with USER_LOCK:
        users = dict(USER_STATE.get("found_users", {}))
    with USER_COLLECTION_LOCK:
        stored = {
            uid: dict(record) for uid, record in USER_COLLECTION_DATA.get("users", {}).items()
            if isinstance(record, dict)
        }
    for uid, record in stored.items():
        users.setdefault(uid, clean_text(record.get("username")) or uid)
    items = []
    catalog_index = streamer_catalog_index(load_db().get("streamer_catalog", []))
    for uid, username in users.items():
        collection = stored.get(uid, {})
        streamer_meta = catalog_index.get(normalize_streamer_match_key(username), {})
        metrics = _collection_metrics(collection) if collection else {"unknown_slots": 0}
        duplicate_metrics = _collection_duplicate_metrics(collection) if collection else {}
        items.append({
            "uid": uid,
            "username": clean_text(username) or uid,
            "collection_status": collection.get("status", "pending"),
            "last_checked": collection.get("last_checked"),
            "decks_scanned": safe_int(collection.get("decks_scanned")),
            "decks_found": safe_int(collection.get("decks_found")),
            "dropdex_decks_reported": safe_int(streamer_meta.get("reported_decks")) if streamer_meta.get("reported_decks") is not None else None,
            "dropdex_profile_url": clean_text(streamer_meta.get("url")) if streamer_meta else "",
            "owned_card_slots": safe_int(collection.get("owned_card_slots")),
            "missing_card_slots": safe_int(collection.get("missing_card_slots")),
            "unknown_card_slots": safe_int(metrics.get("unknown_slots")),
            "duplicate_card_slots": safe_int(duplicate_metrics.get("duplicate_card_slots")),
            "duplicate_copies": safe_int(duplicate_metrics.get("duplicate_copies")),
            "is_my_profile": uid == clean_text(COMMUNITY_DATA.get("settings", {}).get("my_profile_uid")),
        })
    items.sort(key=lambda item: (item["username"].casefold(), item["uid"]))
    return {"items": items, "total": len(items)}


def compare_trade_profiles(uid_a: str, uid_b: str) -> dict[str, Any]:
    """Erstellt nur bestätigte Tauschvorschläge: Dublette gegen explizit fehlende Karte gleicher Seltenheit."""
    if not re.fullmatch(USER_ID_PATTERN, uid_a or "", re.I) or not re.fullmatch(USER_ID_PATTERN, uid_b or "", re.I):
        return {"ready": False, "message": "Bitte zwei gültige Dropdex-Profile auswählen."}
    if uid_a == uid_b:
        return {"ready": False, "message": "Bitte zwei unterschiedliche Profile auswählen."}
    record_a = get_user_collection_record(uid_a)
    record_b = get_user_collection_record(uid_b)
    if not record_a or not record_b or not record_a.get("decks") or not record_b.get("decks"):
        missing = [uid for uid, record in ((uid_a, record_a), (uid_b, record_b)) if not record or not record.get("decks")]
        return {
            "ready": False,
            "message": "Für beide Profile wird eine gespeicherte Sammlung benötigt. Bitte die Sammlungen zuerst separat prüfen.",
            "scan_required": missing or [uid_a, uid_b],
            "profiles": {
                "a": {"uid": uid_a, "username": (record_a or {}).get("username") or uid_a, "status": (record_a or {}).get("status", "pending")},
                "b": {"uid": uid_b, "username": (record_b or {}).get("username") or uid_b, "status": (record_b or {}).get("status", "pending")},
            },
        }

    inv_a = _trade_inventory(record_a)
    inv_b = _trade_inventory(record_b)
    duplicates_a = trade_duplicate_summary(record_a)
    duplicates_b = trade_duplicate_summary(record_b)
    common_keys = set(inv_a) & set(inv_b)
    comparable: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    excluded_rarity = 0
    identity_conflicts = 0
    unknown_ownership = 0
    offers_a: list[dict[str, Any]] = []
    offers_b: list[dict[str, Any]] = []

    for key in sorted(common_keys):
        card_a, card_b = inv_a[key], inv_b[key]
        if not _trade_identity_compatible(card_a, card_b):
            identity_conflicts += 1
            continue
        state_a = card_a.get("ownership_status", "unknown")
        state_b = card_b.get("ownership_status", "unknown")
        if state_a == "unknown" or state_b == "unknown":
            unknown_ownership += 1
            continue
        rarity_a, rarity_b = card_a.get("rarity"), card_b.get("rarity")
        if rarity_a == "UNKNOWN" or rarity_b == "UNKNOWN" or rarity_a != rarity_b:
            excluded_rarity += 1
            continue
        comparable.append((key, card_a, card_b))
        if state_a == "owned" and safe_int(card_a.get("quantity")) > 1 and state_b == "missing":
            offers_a.append({**card_a, "offerer_count": card_a["quantity"], "available_copies": card_a["quantity"] - 1})
        if state_b == "owned" and safe_int(card_b.get("quantity")) > 1 and state_a == "missing":
            offers_b.append({**card_b, "offerer_count": card_b["quantity"], "available_copies": card_b["quantity"] - 1})

    sort_key = lambda card: (
        TRADE_RARITY_ORDER.get(card.get("rarity"), 99),
        clean_text(card.get("deck")).casefold(), safe_int(card.get("index")),
        clean_text(card.get("name")).casefold(),
    )
    offers_a.sort(key=sort_key)
    offers_b.sort(key=sort_key)
    pool_a: dict[str, list[dict[str, Any]]] = {}
    pool_b: dict[str, list[dict[str, Any]]] = {}
    for card in offers_a:
        pool_a.setdefault(card["rarity"], []).append(card)
    for card in offers_b:
        pool_b.setdefault(card["rarity"], []).append(card)

    direct_matches: list[dict[str, Any]] = []
    open_a: list[dict[str, Any]] = []
    open_b: list[dict[str, Any]] = []
    rarity_summary: list[dict[str, Any]] = []
    for rarity in sorted(TRADE_RARITY_ORDER, key=lambda value: TRADE_RARITY_ORDER[value]):
        left, right = pool_a.get(rarity, []), pool_b.get(rarity, [])
        pair_count = min(len(left), len(right))
        for index in range(pair_count):
            direct_matches.append({
                "rarity": rarity, "rarity_label": TRADE_RARITY_LABELS[rarity],
                "trade_type": "1:1", "a_quantity": 1, "b_quantity": 1,
                "a_gives": left[index], "b_gives": right[index],
            })
        open_a.extend(left[pair_count:])
        open_b.extend(right[pair_count:])
        if left or right:
            rarity_summary.append({
                "rarity": rarity, "label": TRADE_RARITY_LABELS[rarity],
                "a_can_give": len(left), "b_can_give": len(right),
                "direct_trades": pair_count,
            })

    bundle_suggestions: list[dict[str, Any]] = []
    for rarity in sorted(TRADE_RARITY_ORDER, key=lambda value: TRADE_RARITY_ORDER[value]):
        rarity_pairs = [pair for pair in direct_matches if pair.get("rarity") == rarity]
        cursor = 0
        while len(rarity_pairs) - cursor >= 2:
            bundle_size = min(3, len(rarity_pairs) - cursor)
            chunk = rarity_pairs[cursor:cursor + bundle_size]
            bundle_suggestions.append({
                "rarity": rarity, "rarity_label": TRADE_RARITY_LABELS[rarity],
                "count": bundle_size,
                "a_gives": [entry["a_gives"] for entry in chunk],
                "b_gives": [entry["b_gives"] for entry in chunk],
            })
            cursor += bundle_size

    profile_a = {
        "uid": uid_a, "username": clean_text(record_a.get("username")) or uid_a,
        "status": record_a.get("status", "unknown"), "last_checked": record_a.get("last_checked"),
        "decks_scanned": safe_int(record_a.get("decks_scanned")), "decks_found": safe_int(record_a.get("decks_found")),
    }
    profile_b = {
        "uid": uid_b, "username": clean_text(record_b.get("username")) or uid_b,
        "status": record_b.get("status", "unknown"), "last_checked": record_b.get("last_checked"),
        "decks_scanned": safe_int(record_b.get("decks_scanned")), "decks_found": safe_int(record_b.get("decks_found")),
    }
    warnings: list[str] = []
    if record_a.get("status") != "complete":
        warnings.append(f"Sammlung von {profile_a['username']} ist {record_a.get('status', 'unbekannt')} – es können Tauschmöglichkeiten fehlen.")
    if record_b.get("status") != "complete":
        warnings.append(f"Sammlung von {profile_b['username']} ist {record_b.get('status', 'unbekannt')} – es können Tauschmöglichkeiten fehlen.")
    if unknown_ownership:
        warnings.append(f"{unknown_ownership} gemeinsame Kartenplätze haben einen unbekannten Besitzstatus. Sie wurden NICHT als fehlend gewertet. Bitte beide Sammlungen erneut prüfen.")
    if excluded_rarity:
        warnings.append(f"{excluded_rarity} gemeinsame Kartenplätze hatten unbekannte oder abweichende Seltenheitsangaben und wurden nicht als Tausch gewertet.")
    if identity_conflicts:
        warnings.append(f"{identity_conflicts} gemeinsame Deckplätze hatten widersprüchliche Karten-IDs/Bilddaten und wurden sicherheitshalber ausgeschlossen.")
    if not comparable:
        warnings.append("Es wurden noch keine eindeutig vergleichbaren Kartenplätze mit bestätigtem Besitzstatus gefunden.")

    return {
        "ready": True,
        "profiles": {"a": profile_a, "b": profile_b},
        "collection_status": "complete" if record_a.get("status") == record_b.get("status") == "complete" and unknown_ownership == 0 else "partial",
        "common_cards": len(comparable),
        "a_offers": offers_a, "b_offers": offers_b,
        "duplicates": {"a": {k: v for k, v in duplicates_a.items() if k != "items"},
                       "b": {k: v for k, v in duplicates_b.items() if k != "items"}},
        "duplicate_items": {"a": duplicates_a["items"], "b": duplicates_b["items"]},
        "direct_matches": direct_matches,
        "bundle_suggestions": bundle_suggestions,
        "open_a": open_a, "open_b": open_b,
        "counts": {
            "direct_trades": len(direct_matches),
            "a_can_give": len(offers_a), "b_can_give": len(offers_b),
            "a_can_receive": len(offers_b), "b_can_receive": len(offers_a),
            "common_cards": len(comparable),
            "ownership_unknown_slots": unknown_ownership,
            "identity_conflicts": identity_conflicts,
            "rarity_excluded_slots": excluded_rarity,
            "a_duplicate_slots": duplicates_a["duplicate_slots"],
            "b_duplicate_slots": duplicates_b["duplicate_slots"],
            "a_duplicate_copies": duplicates_a["duplicate_copies"],
            "b_duplicate_copies": duplicates_b["duplicate_copies"],
        },
        "rarity_summary": rarity_summary,
        "warnings": warnings,
    }

def _image_url_from_img(img: Any, base_url: str) -> str:
    candidates = [
        img.get("src"), img.get("data-src"), img.get("data-original"),
        img.get("data-lazy-src"), img.get("data-image"), img.get("data-card-image"),
    ]
    srcset = img.get("srcset") or img.get("data-srcset")
    if srcset:
        candidates.extend(part.strip().split()[0] for part in str(srcset).split(",") if part.strip())
    for value in candidates:
        url = canonical_url(str(value), base_url) if value else None
        if not url:
            continue
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme in {"http", "https"} and parsed.path.lower().endswith((
            ".webp", ".png", ".jpg", ".jpeg", ".avif", ".gif"
        )):
            return url
    return ""


def _card_context_and_position(node: Any) -> tuple[str, int, int]:
    """Findet Position nur innerhalb eines Containers mit genau einer Karte."""
    current = node
    for depth in range(9):
        if current is None:
            break
        try:
            image_count = len(current.find_all("img")) + (1 if getattr(current, "name", None) == "img" else 0)
        except Exception:
            image_count = 0
        if depth > 0 and image_count > 1:
            break
        try:
            context = clean_text(current.get_text(" ", strip=True))
        except Exception:
            context = ""
        match = re.search(r"(?<!\d)(\d{1,3})\s*/\s*(\d{1,3})(?!\d)", context)
        if match:
            return context, safe_int(match.group(1)), safe_int(match.group(2))
        current = getattr(current, "parent", None)
    return "", 0, 0

def parse_user_collection_overview(html: str, uid: str) -> dict[str, Any]:
    """Extrahiert öffentliche Deck-Links und Sammel-Statistiken einer Profilseite."""
    soup = BeautifulSoup(html, "html.parser")
    text = clean_text(soup.get_text(" ", strip=True))
    # Der Profilkopf meldet die Gesamtzahl (z. B. „92 Streamer entdeckt“).
    # „Alle 91 Streamer durchblättern“ zählt dagegen oft nur die zusätzlich
    # aufklappbaren Gruppen und darf deshalb nicht als Gesamtzahl gelten.
    discovered_match = re.search(r"([\d.,]+)\s+Streamer\s+entdeckt", text, re.I)
    streamers_button_match = re.search(r"Alle\s+([\d.,]+)\s+Streamer", text, re.I)
    header_cards_match = re.search(r"@[^\s·]+\s*[·•]\s*([\d.,]+)\s*Karten", text, re.I)
    profile_cards = safe_int(header_cards_match.group(1).replace(".", "").replace(",", "")) if header_cards_match else 0
    expected_streamers = (
        safe_int(discovered_match.group(1).replace(".", "").replace(",", ""))
        if discovered_match else
        safe_int(streamers_button_match.group(1).replace(".", "").replace(",", "")) if streamers_button_match else 0
    )
    links: dict[str, dict[str, Any]] = {}
    base = f"{BASE_URL}/de/u/{uid}"
    for anchor in soup.find_all("a", href=True):
        href = urllib.parse.urljoin(base, str(anchor.get("href") or ""))
        parsed = urllib.parse.urlsplit(href)
        query = urllib.parse.parse_qs(parsed.query)
        deck_id = (query.get("deck") or [""])[0]
        if not deck_id:
            match = re.search(r"/de/decks/([A-Za-z0-9_-]{8,100})/?$", parsed.path, re.I)
            if match:
                deck_id = match.group(1)
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", deck_id or ""):
            continue
        label = clean_text(anchor.get_text(" ", strip=True))
        deck_name = re.sub(r"\s+\d{1,3}\s*/\s*\d{1,3}.*$", "", label).strip()
        deck_name = re.sub(r"\s+\d{1,3}\s+Karten?.*$", "", deck_name, flags=re.I).strip()
        owner = ""
        current = anchor
        for _ in range(6):
            current = getattr(current, "parent", None)
            if current is None:
                break
            group_text = clean_text(current.get_text(" ", strip=True))
            owner_match = re.search(r"(?:^|\s)([A-Za-z0-9_.-]{2,40})\s+\d+\s+Decks?\s*[·•]", group_text, re.I)
            if owner_match:
                owner = owner_match.group(1)
                break
        # Eventdecks sind auf Dropdex getrennt kategorisiert und im Text hinter
        # dem Streamernamen als 🎪 Eventname markiert.
        event_name = ""
        event_context = anchor
        for _ in range(6):
            if event_context is None:
                break
            group_text = clean_text(event_context.get_text(" ", strip=True))
            event_match = re.search(r"🎪\s*(.+?)(?:\s+\d+\s+Decks?|$)", group_text, re.I)
            if event_match:
                event_name = clean_text(event_match.group(1))
                break
            event_context = getattr(event_context, "parent", None)
        links.setdefault(deck_id, {
            "site_deck_id": deck_id,
            "name": deck_name[:180] or ("Deck " + deck_id[:8]),
            "streamer": owner or "Unbekannt",
            "is_event": bool(event_name), "deck_type": "event" if event_name else "regular",
            "event_name": event_name, "event_id": "",
            "collection_url": f"{base}?{urllib.parse.urlencode({'deck': deck_id, 'tab': 'collection'})}",
            "deck_url": f"{BASE_URL}/de/decks/{urllib.parse.quote(deck_id)}",
        })
    return {
        "profile_cards_reported": profile_cards,
        "expected_streamers": expected_streamers,
        "deck_links": list(links.values()),
        "page_text_length": len(text),
    }


def _card_quantity_details(node: Any, fallback_context: str = "") -> tuple[int, str]:
    """Liest Kopienzahl nur aus dem einzelnen Kartencontainer, nie aus einem Deck-Gesamtcontainer.

    Ein sichtbares Kartenbild beweist mindestens eine Kopie. Mengen > 1 werden nur dann
    angenommen, wenn Dropdex sie explizit als Badge/Text/Attribut ausliefert.
    """
    attr_names = ("data-quantity", "data-count", "data-copies", "data-card-count",
                  "data-owned-count", "data-owned-quantity", "data-amount")
    text_patterns = (
        # Das ASCII-x muss ein eigenes Mengenzeichen sein. Ohne diese Grenze wurde
        # z. B. "Annix18" als "x18" gelesen und fälschlich zu 18 Kopien.
        re.compile(r"(?:×|(?:^|\s)x)\s*(\d{1,5})(?=\s|$)", re.I),
        # Mengenwörter benötigen einen Trenner; Namen wie "Copies18" sind kein Zähler.
        re.compile(r"\b(?:quantity|anzahl|menge|kopien|copies|besitzt)(?:\s*[:=]\s*|\s+)(\d{1,5})\b", re.I),
        re.compile(r"\b(\d{1,5})\s*(?:kopien|copies|stück|stueck)\b", re.I),
    )
    current = node
    for depth in range(8):
        if current is None:
            break
        try:
            image_count = len(current.find_all("img")) + (1 if getattr(current, "name", None) == "img" else 0)
        except Exception:
            image_count = 0
        # Vor jeder Auswertung stoppen: Attribute oder Texte eines Deck-Wrappers
        # dürfen nicht als Kopienzahl dieser einen Karte übernommen werden.
        if depth > 0 and image_count > 1:
            break
        # Prüfe kartenbezogene strukturierte Zähler zuerst.
        attrs = getattr(current, "attrs", {}) or {}
        for attr in attr_names:
            value = attrs.get(attr) if isinstance(attrs, dict) else None
            if isinstance(value, list):
                value = value[0] if value else None
            count = safe_int(value, 0)
            if count > 0:
                return min(count, 99999), "data-attribute"
        for attr in ("aria-label",):  # alt/title enthalten meist den Kartennamen, keine Mengenangabe.
            label = clean_text(attrs.get(attr, "")) if isinstance(attrs, dict) else ""
            for pattern in text_patterns:
                match = pattern.search(label)
                if match and safe_int(match.group(1), 0) > 0:
                    return min(safe_int(match.group(1)), 99999), "accessibility-label"
        try:
            context = clean_text(current.get_text(" ", strip=True))
        except Exception:
            context = ""
        for pattern in text_patterns:
            match = pattern.search(context)
            if match:
                count = safe_int(match.group(1), 0)
                if count > 0:
                    return min(count, 99999), "visible-badge"
        current = getattr(current, "parent", None)

    # Keine Menge aus einem mehrkartenhaltigen Deck-Wrapper übernehmen: das könnte
    # versehentlich den Zähler einer Nachbarkarte als eigene Dublette interpretieren.
    return 1, "single-owned-card"


def parse_user_collection_deck_page(html: str, base_url: str, deck_id: str,
                                    fallback_name: str = "Deck") -> dict[str, Any]:
    """Liest Besitz- und Fehlstatus positionsgenau. Nicht geladene Plätze bleiben unbekannt."""
    soup = BeautifulSoup(html, "html.parser")
    body_text = clean_text(soup.get_text(" ", strip=True))
    heading = ""
    for item in soup.find_all(["h1", "h2", "h3", "h4"]):
        candidate = clean_text(item.get_text(" ", strip=True))
        if candidate and candidate.casefold() not in {"album", "sammlung", "trophäenschrank", "normale decks", "eventdecks"}:
            heading = candidate
            if candidate.casefold() != fallback_name.casefold():
                break

    owned: list[dict[str, Any]] = []
    seen_positions: set[int] = set()
    denominators: list[int] = []
    missing: set[int] = set()

    # Dropdex rendert fehlende Positionen häufig als ❔ 4/18. Mehrfach vorkommende
    # Platzhalter werden als ein Platz gezählt.
    for match in re.finditer(r"❔\s*(\d{1,3})\s*/\s*(\d{1,3})", body_text):
        index, total = safe_int(match.group(1)), safe_int(match.group(2))
        if index > 0 and total > 0:
            missing.add(index)
            denominators.append(total)

    for img in soup.find_all("img"):
        name = clean_text(img.get("alt") or img.get("title") or "")
        context, index, total = _card_context_and_position(img)
        if not index or not total or not name or name.casefold() in {"image", "dropdex", "profil", "avatar"}:
            continue
        denominators.append(total)
        image_url = _image_url_from_img(img, base_url)
        image_path = urllib.parse.urlsplit(image_url).path.casefold() if image_url else ""
        if not image_url or not ("/media/cards/" in image_path or "/cards/" in image_path):
            continue
        if index in seen_positions:
            continue
        seen_positions.add(index)
        quantity, quantity_source = _card_quantity_details(img, context)
        site_card_id = ""
        current = img
        for _ in range(7):
            if current is None:
                break
            for attr in ("data-card-id", "data-cardid", "data-card-uuid", "data-uuid", "data-id"):
                value = current.get(attr) if hasattr(current, "get") else None
                if value and len(str(value)) < 180:
                    site_card_id = str(value).strip()
                    break
            if site_card_id:
                break
            current = getattr(current, "parent", None)
        owned.append({
            "site_card_id": site_card_id,
            "asset_id": asset_fingerprint(image_url),
            "name": name[:240],
            "image_url": image_url,
            "rarity": rarity_from_node(img),
            "index": index,
            "expected_in_deck": total,
            "quantity": max(1, quantity),
            "quantity_source": quantity_source,
            "duplicate_copies": max(0, quantity - 1),
            "is_ai": "🤖" in context or bool(re.search(r"\bKI\b", context)),
            "is_18_plus": bool(re.search(r"18\s*\+|18-plus|🔞", context, re.I)),
            "owned": True,
            "ownership_status": "owned",
        })

    expected = 0
    if denominators:
        counts: dict[int, int] = {}
        for total in denominators:
            counts[total] = counts.get(total, 0) + 1
        expected = max(counts, key=lambda value: (counts[value], value))
    if not expected:
        total_match = re.search(r"\b(\d{1,3})\s+Karten?\b", body_text, re.I)
        expected = safe_int(total_match.group(1)) if total_match else 0

    if expected:
        missing = {n for n in missing if 0 < n <= expected and n not in seen_positions}
    covered = seen_positions | missing
    required = set(range(1, expected + 1)) if expected > 0 else set()
    complete_page = bool(required and required.issubset(covered))
    unknown_indices = sorted(required - covered) if required else []

    return {
        "site_deck_id": deck_id,
        "name": heading or fallback_name,
        "expected_cards": expected,
        "owned_cards": owned,
        "owned_indices": sorted(seen_positions),
        "missing_indices": sorted(missing),
        "covered_indices": sorted(covered),
        "unknown_indices": unknown_indices,
        "owned_count_reported": len(seen_positions),
        "missing_count_reported": len(missing),
        "verified_count": len(covered),
        "complete_page": complete_page,
        "coverage_percent": round(len(covered) / expected * 100, 1) if expected else 0.0,
    }

def parse_public_deck_catalog_page(html: str, deck_id: str,
                                   fallback_name: str = "Deck",
                                   fallback_streamer: str = "Unbekannt") -> dict[str, Any]:
    """Liest alle öffentlich sichtbaren Kartenpositionen eines Dropdex-Deckdetails."""
    soup = BeautifulSoup(html, "html.parser")
    body_text = clean_text(soup.get_text(" ", strip=True))
    name = fallback_name
    for heading in soup.find_all(["h1", "h2", "h3"]):
        value = clean_text(heading.get_text(" ", strip=True))
        if value and value.casefold() not in {"dropdex", "entdecken", "alle decks"}:
            name = value
            break
    owner = fallback_streamer
    owner_match = re.search(r"\bvon\s+([A-Za-z0-9_.-]{2,80})", body_text, re.I)
    if owner_match:
        owner = owner_match.group(1)
    cards: list[dict[str, Any]] = []
    seen: set[int] = set()
    totals: list[int] = []
    for img in soup.find_all("img"):
        card_name = clean_text(img.get("alt") or img.get("title") or "")
        context, index, total = _card_context_and_position(img)
        if not index or not total or not card_name or card_name.casefold() in {"image", "dropdex", "avatar"}:
            continue
        image_url = _image_url_from_img(img, BASE_URL + f"/de/decks/{deck_id}")
        image_path = urllib.parse.urlsplit(image_url).path.casefold() if image_url else ""
        if not image_url or not ("/media/cards/" in image_path or "/cards/" in image_path) or index in seen:
            continue
        seen.add(index)
        totals.append(total)
        site_card_id = ""
        current = img
        for _ in range(7):
            if current is None:
                break
            for attr in ("data-card-id", "data-cardid", "data-card-uuid", "data-uuid", "data-id"):
                value = current.get(attr) if hasattr(current, "get") else None
                if value and len(str(value)) < 180:
                    site_card_id = str(value).strip()
                    break
            if site_card_id:
                break
            current = getattr(current, "parent", None)
        cards.append({
            "site_card_id": site_card_id,
            "asset_id": asset_fingerprint(image_url),
            "name": card_name[:240],
            "image_url": image_url,
            "rarity": rarity_from_node(img),
            "index": index,
            "expected_in_deck": total,
            "quantity": 0,
            "is_ai": "🤖" in context or bool(re.search(r"\bKI\b", context)),
            "is_18_plus": bool(re.search(r"18\s*\+|18-plus|🔞", context, re.I)),
        })
    expected = max(totals, default=0)
    if not expected:
        total_match = re.search(r"\b(\d{1,3})\s+Karten?\b", body_text, re.I)
        expected = safe_int(total_match.group(1)) if total_match else 0
    return {
        "site_deck_id": deck_id, "name": name, "streamer": owner,
        "expected_cards": expected, "cards": sorted(cards, key=lambda c: c["index"]),
    }


def archive_catalog_for_site_deck(site_deck_id: str) -> dict[int, dict[str, Any]]:
    """Gibt bekannte Katalogkarten eines Decks nach Positionsnummer zurück."""
    try:
        db = read_db_snapshot()
    except Exception:
        return {}
    found: dict[int, dict[str, Any]] = {}
    deck = next((d for d in db.get("decks", []) if extract_site_deck_id(d) == site_deck_id), None)
    internal_id = clean_text(deck.get("id")) if deck else ""
    for card in db.get("cards", []):
        if not isinstance(card, dict):
            continue
        refs = card.get("deck_refs") if isinstance(card.get("deck_refs"), list) else []
        for ref in refs:
            if not isinstance(ref, dict):
                continue
            if clean_text(ref.get("site_deck_id")) == site_deck_id or (internal_id and clean_text(ref.get("deck_id")) == internal_id):
                index = safe_int(ref.get("index") or card.get("index"))
                if index > 0:
                    found[index] = {
                        "site_card_id": clean_text(card.get("site_card_id")),
                        "asset_id": clean_text(card.get("asset_id")) or asset_fingerprint(card.get("image_url")),
                        "name": clean_text(card.get("name")), "image_url": clean_text(card.get("image_url")),
                        "rarity": clean_text(card.get("rarity")) or "Unbekannt", "index": index,
                        "expected_in_deck": safe_int(ref.get("expected_in_deck") or card.get("expected_in_deck")),
                        "is_ai": bool(card.get("is_ai")), "is_18_plus": bool(card.get("is_18_plus")),
                    }
    return found


def merge_user_collection_catalog_batch(catalogs: list[tuple[str, dict[str, Any]]]) -> None:
    """Übernimmt mehrere öffentliche Deckkataloge mit nur einem DB-Load, Dedupe und Save."""
    prepared = [(clean_text(site_id), catalog) for site_id, catalog in catalogs
                if re.fullmatch(r"[A-Za-z0-9_-]{8,100}", clean_text(site_id))
                and isinstance(catalog, dict) and isinstance(catalog.get("cards"), list) and catalog.get("cards")]
    if not prepared:
        return

    db = load_db()  # eine beschreibbare Kopie für das gesamte Profil
    decks = db.setdefault("decks", [])
    cards = db.setdefault("cards", [])
    decks_by_site = {extract_site_deck_id(deck): deck for deck in decks
                     if isinstance(deck, dict) and extract_site_deck_id(deck)}
    by_identity = {clean_text(card.get("id")): card for card in cards
                   if isinstance(card, dict) and clean_text(card.get("id"))}
    by_site_card = {clean_text(card.get("site_card_id") or card.get("site_id")): card for card in cards
                    if isinstance(card, dict) and clean_text(card.get("site_card_id") or card.get("site_id"))}
    by_asset: dict[str, dict[str, Any]] = {}
    for card in cards:
        if not isinstance(card, dict):
            continue
        asset = clean_text(card.get("asset_id")) or asset_fingerprint(card.get("image_url"))
        if asset:
            by_asset[asset.casefold()] = card

    deck_slot_ids: dict[str, set[str]] = {}
    deck_slots: dict[str, set[int]] = {}
    deck_records: dict[str, dict[str, Any]] = {}
    added_total = 0

    for site_deck_id, catalog in prepared:
        internal_id = stable_id("dropdex-site-deck", site_deck_id)
        deck = decks_by_site.get(site_deck_id)
        if deck is None:
            deck = {
                "id": internal_id, "site_deck_id": site_deck_id,
                "site_deck_href": f"{BASE_URL}/de/decks/{urllib.parse.quote(site_deck_id)}",
                "name": clean_text(catalog.get("name")) or ("Deck " + site_deck_id[:8]),
                "streamer": clean_text(catalog.get("streamer")) or "Unbekannt",
                "expected_cards": safe_int(catalog.get("expected_cards")), "visible_cards": 0,
                "complete": False, "page": 0, "card_ids": [],
                "url": f"{BASE_URL}/de/decks/{urllib.parse.quote(site_deck_id)}",
                "scan_source": "Öffentliche Deckdetails via Profil-Sammlung",
                "is_event": bool(catalog.get("is_event")),
                "deck_type": clean_text(catalog.get("deck_type")) or ("event" if catalog.get("is_event") else "regular"),
                "event_id": clean_text(catalog.get("event_id")),
                "event_name": clean_text(catalog.get("event_name")),
            }
            decks.append(deck)
            decks_by_site[site_deck_id] = deck
        else:
            if catalog.get("name"):
                deck["name"] = clean_text(catalog.get("name"))[:180]
            if catalog.get("streamer") and catalog.get("streamer") != "Unbekannt":
                deck["streamer"] = clean_text(catalog.get("streamer"))[:120]
            deck["expected_cards"] = max(safe_int(deck.get("expected_cards")), safe_int(catalog.get("expected_cards")))
            if catalog.get("is_event") or catalog.get("deck_type") == "event":
                deck["is_event"] = True
                deck["deck_type"] = "event"
                deck["event_id"] = clean_text(catalog.get("event_id")) or clean_text(deck.get("event_id"))
                deck["event_name"] = clean_text(catalog.get("event_name")) or clean_text(deck.get("event_name"))

        deck_records[site_deck_id] = deck
        slot_ids = deck_slot_ids.setdefault(site_deck_id, set())
        slots = deck_slots.setdefault(site_deck_id, set())
        for raw in catalog.get("cards", []):
            if not isinstance(raw, dict):
                continue
            card = dict(raw)
            card["deck_id"] = internal_id
            card["site_deck_id"] = site_deck_id
            card["deck_name"] = clean_text(deck.get("name"))
            card["streamer"] = clean_text(deck.get("streamer"))
            card["source"] = "Öffentliche Deckdetails via Profil-Sammlung"
            card["id"] = card_archive_identity(card)
            site_card_id = clean_text(card.get("site_card_id") or card.get("site_id"))
            asset = clean_text(card.get("asset_id")) or asset_fingerprint(card.get("image_url"))
            existing = (by_site_card.get(site_card_id) if site_card_id else None) or by_identity.get(card["id"]) or (by_asset.get(asset.casefold()) if asset else None)
            index = safe_int(card.get("index"))
            ref = {
                "deck_id": internal_id, "site_deck_id": site_deck_id,
                "deck_name": card["deck_name"], "streamer": card["streamer"],
                "index": index, "expected_in_deck": safe_int(card.get("expected_in_deck")),
                "quantity": 0,
            }
            if existing is None:
                existing = card
                existing["deck_refs"] = [ref]
                existing["deck_ids"] = [internal_id]
                cards.append(existing)
                added_total += 1
            else:
                refs = existing.setdefault("deck_refs", [])
                ref_key = (site_deck_id, index)
                if not any((clean_text(item.get("site_deck_id")), safe_int(item.get("index"))) == ref_key
                           for item in refs if isinstance(item, dict)):
                    refs.append(ref)
                ids = existing.setdefault("deck_ids", [])
                if internal_id not in ids:
                    ids.append(internal_id)
                for key, value in card.items():
                    if value not in (None, "", 0, "Unbekannt") and existing.get(key) in (None, "", 0, "Unbekannt"):
                        existing[key] = value
                if site_card_id and not existing.get("site_card_id"):
                    existing["site_card_id"] = site_card_id
                if asset and not existing.get("asset_id"):
                    existing["asset_id"] = asset
            canonical_id = clean_text(existing.get("id"))
            by_identity[canonical_id] = existing
            if site_card_id:
                by_site_card[site_card_id] = existing
            if asset:
                by_asset[asset.casefold()] = existing
            if index > 0:
                slot_ids.add(canonical_id)
                slots.add(index)

    for site_deck_id, deck in deck_records.items():
        deck["card_ids"] = sorted(deck_slot_ids.get(site_deck_id, set()))
        deck["visible_cards"] = max(len(deck_slots.get(site_deck_id, set())), len(deck["card_ids"]))
        expected = safe_int(deck.get("expected_cards"))
        deck["complete"] = bool(expected and deck["visible_cards"] >= expected)
        deck["site_deck_href"] = f"{BASE_URL}/de/decks/{urllib.parse.quote(site_deck_id)}"
        deck["url"] = deck["site_deck_href"]

    db["stats"] = db.setdefault("stats", {})
    db["stats"]["found_cards"] = len(cards)
    db["stats"]["complete_decks"] = sum(1 for item in decks if item.get("complete"))
    db["stats"]["partial_decks"] = sum(1 for item in decks if not item.get("complete"))
    db, _ = normalize_archive_db(db)  # genau eine globale Normalisierung pro Profil
    save_db(db)                       # genau ein JSON-Schreibvorgang pro Profil
    logging.info("Profil-Sammlung: %s Deckkataloge gebündelt übernommen (%s neue Kartendatensätze)", len(prepared), added_total)


def merge_user_collection_catalog(site_deck_id: str, catalog: dict[str, Any]) -> None:
    """Kompatibilitäts-Wrapper für einzelne Deckkataloge."""
    merge_user_collection_catalog_batch([(site_deck_id, catalog)])


load_user_collection_data()


class UserSource:
    def __init__(self, url: str, dynamic: bool = False):
        self.url = url
        self.dynamic = dynamic
        self.needs_browser = False
        self.disabled = False
        self.bad_streak = 0
        self.browser_bad_streak = 0
        self.runs = 0
        self.ids = 0
        self.new = 0


def load_existing_user_data() -> None:
    """Importiert vorhandene CSV-Dateien beim App-Start, ohne Daten zu überschreiben."""
    with USER_LOCK:
        if USER_CSV_FILE.exists():
            try:
                with USER_CSV_FILE.open("r", encoding="utf-8", newline="") as handle:
                    reader = csv.reader(handle, delimiter=" ", quotechar='"')
                    next(reader, None)
                    for row in reader:
                        if len(row) >= 2 and row[-1].strip():
                            uid = row[-1].strip()
                            name = " ".join(row[:-1]).strip() or "Unbekannt"
                            USER_STATE["found_users"].setdefault(uid, name)
                logging.info("User-CSV geladen: %s Profile", len(USER_STATE["found_users"]))
            except Exception:
                logging.exception("Vorhandene User-CSV konnte nicht geladen werden")
        if NEW_USER_CSV_FILE.exists():
            try:
                with NEW_USER_CSV_FILE.open("r", encoding="utf-8-sig", newline="") as handle:
                    reader = csv.reader(handle, delimiter=";")
                    next(reader, None)
                    for row in reader:
                        if len(row) >= 3:
                            USER_NEW_LOG.append((row[0], row[1], row[2]))
                logging.info("Neuer-User-Protokoll geladen: %s Einträge", len(USER_NEW_LOG))
            except Exception:
                logging.exception("Neuer-User-Protokoll konnte nicht geladen werden")


def save_user_csv() -> None:
    with USER_LOCK:
        rows = sorted(USER_STATE["found_users"].items(), key=lambda item: item[1].casefold())
        if not rows:
            return
        tmp = USER_CSV_FILE.with_suffix(USER_CSV_FILE.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, delimiter=" ", quotechar='"')
            writer.writerow(["Username", "ID"])
            for uid, name in rows:
                writer.writerow([name, uid])
        os.replace(tmp, USER_CSV_FILE)


def append_new_user_log(entries: list[tuple[str, str, str]]) -> None:
    if not entries:
        return
    with USER_LOCK:
        is_new = not NEW_USER_CSV_FILE.exists()
        with NEW_USER_CSV_FILE.open("a", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle, delimiter=";")
            if is_new:
                writer.writerow(["Zeitpunkt", "Username", "ID"])
            writer.writerows(entries)
        USER_NEW_LOG.extend(entries)


def notify_new_users_discord(names: list[str]) -> None:
    if not USER_DISCORD_WEBHOOK or not names:
        return
    try:
        shown = ", ".join(names[:10])
        if len(names) > 10:
            shown += f" (+{len(names) - 10} weitere)"
        body = json.dumps({"content": f"👤 Neue Dropdex-User entdeckt: {shown}"}).encode("utf-8")
        request = urllib.request.Request(
            USER_DISCORD_WEBHOOK,
            data=body,
            headers={"Content-Type": "application/json", "User-Agent": "dropdex-user-scraper"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=8) as response:
            response.read(256)
    except Exception:
        logging.exception("Discord-Benachrichtigung für neue User fehlgeschlagen")


def merge_found_users(found: dict[str, str], initial_fill: bool) -> list[tuple[str, str, str]]:
    now = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    new_entries: list[tuple[str, str, str]] = []
    changed = False
    with USER_LOCK:
        users = USER_STATE["found_users"]
        for uid, name in found.items():
            if not re.fullmatch(USER_ID_PATTERN, str(uid), re.I):
                continue
            name = clean_text(name)[:160] or "Unbekannt"
            old = users.get(uid)
            if old is None:
                users[uid] = name
                new_entries.append((now, name, uid))
                changed = True
            elif old == "Unbekannt" and name != "Unbekannt":
                users[uid] = name
                changed = True
    if changed:
        save_user_csv()
    if new_entries and not initial_fill:
        append_new_user_log(new_entries)
        threading.Thread(
            target=notify_new_users_discord,
            args=([entry[1] for entry in new_entries],),
            daemon=True,
            name="DropdexUserDiscord",
        ).start()
    return new_entries


def parse_user_html(html: str) -> dict[str, str]:
    """Erkennt /de/u/<25-stellige-ID> Links sowie IDs in eingebetteten Daten."""
    found: dict[str, str] = {}
    try:
        soup = BeautifulSoup(html, "html.parser")
        for anchor in soup.find_all("a", href=True):
            href = str(anchor.get("href") or "")
            match = re.search(r"/de/u/(" + USER_ID_PATTERN + r")(?:[/?#]|$)", href, re.I)
            if not match:
                continue
            uid = match.group(1)
            lines = [clean_text(line) for line in anchor.get_text("\n", strip=True).splitlines()]
            lines = [line for line in lines if line]
            name = lines[0][:160] if lines else "Unbekannt"
            if found.get(uid, "Unbekannt") == "Unbekannt":
                found[uid] = name
    except Exception:
        logging.debug("HTML-Linkauswertung fehlgeschlagen", exc_info=True)
    for match in USER_ID_ANY_RE.finditer(html):
        found.setdefault(match.group(1), "Unbekannt")
    return found


def parse_user_target(html: str) -> int | None:
    match = USER_TOTAL_RE.search(html)
    if not match:
        try:
            visible = clean_text(BeautifulSoup(html, "html.parser").get_text(" ", strip=True))
            match = re.search(r"([\d.]{1,7})\s+registrierte\s+Accounts", visible, re.I)
        except Exception:
            match = None
    if not match:
        return None
    try:
        return int(match.group(1).replace(".", ""))
    except (ValueError, AttributeError):
        return None


def parse_user_profile_name(html: str) -> str | None:
    raw = None
    try:
        soup = BeautifulSoup(html, "html.parser")
        meta = soup.find("meta", attrs={"property": re.compile(r"^og:title$", re.I)})
        if meta:
            raw = meta.get("content")
        if raw is None and soup.title:
            raw = soup.title.get_text(" ", strip=True)
    except Exception:
        raw = None
    if not raw:
        return None
    name = clean_text(unescape(str(raw)))
    name = re.split(r"\s+[|•–—-]\s+", name)[0].strip()
    name = re.sub(r"^(Profil von|Profile of)\s+", "", name, flags=re.I).strip()
    if not name or name.casefold() in USER_BAD_TITLES:
        return None
    return name[:160]


def load_user_robots() -> RobotFileParser:
    parser = RobotFileParser()
    url = BASE_URL + "/robots.txt"
    parser.set_url(url)
    request = urllib.request.Request(url, headers={"User-Agent": USER_SCRAPER_USER_AGENT})
    with urllib.request.urlopen(request, timeout=12) as response:
        text = response.read(512 * 1024).decode("utf-8", "replace")
    parser.parse(text.splitlines())
    return parser


async def user_interruptible_sleep(seconds: float) -> None:
    end = time.monotonic() + max(0.0, seconds)
    while True:
        with USER_LOCK:
            stop = bool(USER_STATE["stop_requested"])
        if stop:
            return
        remaining = end - time.monotonic()
        if remaining <= 0:
            return
        await asyncio.sleep(min(1.0, remaining))


class DropdexUserCrawler:
    def __init__(self):
        search_options = load_search_settings()
        selected_urls = []
        if search_options.get("user_source_stats", True):
            selected_urls.append(USER_SOURCE_URLS[0])
        if search_options.get("user_source_leaderboard", True):
            selected_urls.append(USER_SOURCE_URLS[1])
        if search_options.get("user_source_home", True):
            selected_urls.append(USER_SOURCE_URLS[2])
        self.sources = [UserSource(url) for url in selected_urls]
        self.source_by_url = {source.url: source for source in self.sources}
        self.rr = 0
        self.task_counter = 0
        self.slowdown = 1.0
        self.ok_streak = 0
        self.name_queue = deque()
        self.crawl_queue = deque()
        self.collection_queue = deque()
        self.collection_queued: set[str] = set()
        self.collection_queue_lock = threading.RLock()
        self.collections_scanned = 0
        self.queued: set[str] = set()
        self.crawled: set[str] = set()
        self.crawl_enabled = bool(search_options.get("user_profile_crawl", USER_PROFILE_CRAWL))
        self.profiles_allowed = True
        self.robots: RobotFileParser | None = None
        self.crawl_fetched = 0
        self.crawl_new = 0
        self.requests_done = 0
        self.dirty = False
        self.last_save = time.monotonic()
        self.started = time.monotonic()
        self.last_new = time.monotonic()
        with USER_LOCK:
            is_empty = not USER_STATE["found_users"]
        self.fill_until = time.monotonic() + USER_INITIAL_FILL_SECONDS if is_empty else 0.0
        self.api = None
        self.playwright = None
        self.collection_browser = None
        self.collection_context = None
        self.collection_page = None
        self.collection_browser_lock = asyncio.Lock()

    @property
    def initial_fill(self) -> bool:
        return time.monotonic() < self.fill_until

    def is_idle(self) -> bool:
        with USER_LOCK:
            users = len(USER_STATE["found_users"])
            target = safe_int(USER_STATE.get("target"), USER_TARGET_DEFAULT)
        return bool(users and (users >= target or time.monotonic() - self.last_new > USER_IDLE_AFTER_SECONDS))

    async def apply_robots(self) -> None:
        try:
            self.robots = await asyncio.to_thread(load_user_robots)
        except Exception as exc:
            # Ein nicht erreichbares robots.txt wird als Warnung protokolliert. Es wird
            # nicht stillschweigend behauptet, dass die Seiten geprüft wurden.
            with USER_LOCK:
                USER_STATE["last_error"] = f"robots.txt konnte nicht gelesen werden: {type(exc).__name__}"
            logging.warning("User-Scraper: robots.txt nicht lesbar: %s", exc)
            return
        for source in self.sources:
            if not self.robots.can_fetch("*", source.url):
                source.disabled = True
                logging.info("User-Scraper: Quelle laut robots.txt übersprungen: %s", source.url)
        if not self.robots.can_fetch("*", BASE_URL + "/de/u/" + ("c" * 25)):
            self.profiles_allowed = False
            self.crawl_enabled = False
            logging.info("User-Scraper: Profilseiten laut robots.txt gesperrt.")

    def slow_down(self) -> None:
        self.ok_streak = 0
        if self.slowdown < USER_MAX_SLOWDOWN:
            self.slowdown = min(USER_MAX_SLOWDOWN, self.slowdown * 2)
            logging.warning("User-Scraper: Drosselung x%.1f", self.slowdown)

    def speed_up(self) -> None:
        self.ok_streak += 1
        if self.ok_streak >= 15 and self.slowdown > 1.0:
            self.ok_streak = 0
            self.slowdown = max(1.0, self.slowdown * 0.8)

    def enqueue_profile(self, uid: str, unknown_name: bool) -> None:
        if not self.profiles_allowed or uid in self.crawled or uid in self.queued:
            return
        self.queued.add(uid)
        if unknown_name:
            self.name_queue.append(uid)
        elif self.crawl_enabled:
            self.crawl_queue.append(uid)

    def seed_queues(self) -> None:
        with USER_LOCK:
            users = list(USER_STATE["found_users"].items())
        for uid, name in users:
            self.enqueue_profile(uid, name == "Unbekannt")

    def maybe_save(self) -> None:
        if self.dirty and time.monotonic() - self.last_save >= USER_SAVE_EVERY_SECONDS:
            save_user_csv()
            self.dirty = False
            self.last_save = time.monotonic()

    def set_name(self, uid: str, name: str) -> None:
        with USER_LOCK:
            USER_STATE["found_users"][uid] = name
        self.dirty = True

    def absorb(self, found: dict[str, str], source: UserSource | None = None) -> list[tuple[str, str, str]]:
        new_entries = merge_found_users(found, self.initial_fill)
        if source is not None:
            source.ids += len(found)
            source.new += len(new_entries)
        with USER_LOCK:
            users = USER_STATE["found_users"]
            snapshot = {uid: users.get(uid, "Unbekannt") for uid in found}
        for uid, name in snapshot.items():
            self.enqueue_profile(uid, name == "Unbekannt")
        if new_entries:
            self.last_new = time.monotonic()
            logging.info("User-Scraper: %s neue Profile entdeckt; Stand %s", len(new_entries), len(users))
        return new_entries

    def discover_pages(self, source: UserSource, html: str) -> None:
        for match in re.finditer(r'href\s*=\s*["\']([^"\']*[?&]page=\d+[^"\']*)["\']', html, re.I):
            if len(self.sources) >= len(USER_SOURCE_URLS) + USER_MAX_DYNAMIC_SOURCES:
                return
            url = urllib.parse.urljoin(source.url, unescape(match.group(1)))
            parsed = urllib.parse.urlsplit(url)
            if parsed.scheme != "https" or parsed.hostname != "dropdex.de" or url in self.source_by_url:
                continue
            if self.robots is not None and not self.robots.can_fetch("*", url):
                continue
            dynamic = UserSource(url, dynamic=True)
            self.sources.append(dynamic)
            self.source_by_url[url] = dynamic
            logging.info("User-Scraper: dynamische Seite entdeckt: %s", url)

    def stats(self) -> dict[str, Any]:
        with USER_LOCK:
            target = safe_int(USER_STATE.get("target"), USER_TARGET_DEFAULT)
        return {
            "requests": self.requests_done,
            "slowdown": round(self.slowdown, 2),
            "idle": self.is_idle(),
            "profile_crawl": self.crawl_enabled,
            "queue_names": len(self.name_queue),
            "queue_crawl": len(self.crawl_queue),
            "profiles_crawled": self.crawl_fetched,
            "sources": [{
                "url": source.url,
                "runs": source.runs,
                "ids": source.ids,
                "new": source.new,
                "mode": "Browser-Fallback" if source.needs_browser else "HTTP",
                "disabled": source.disabled,
            } for source in self.sources],
            "target": target,
        }

    def next_task(self):
        self.task_counter += 1
        if self.name_queue and self.task_counter % 2 == 0:
            return "profile", self.name_queue.popleft()
        if self.crawl_enabled and self.crawl_queue and self.task_counter % 3 == 0:
            return "profile", self.crawl_queue.popleft()
        active = [source for source in self.sources if not source.disabled and not source.needs_browser]
        if active:
            self.rr = (self.rr + 1) % len(active)
            return "source", active[self.rr]
        if self.name_queue:
            return "profile", self.name_queue.popleft()
        if self.crawl_enabled and self.crawl_queue:
            return "profile", self.crawl_queue.popleft()
        return None

    async def fetch(self, url: str) -> tuple[int, str]:
        category = "collection" if "?tab=collection" in url or "&tab=collection" in url else "user"
        async with SCRAPER_TASK_MANAGER.async_task(category):
            response = await self.api.get(url, timeout=20000)
            self.requests_done += 1
            return response.status, await response.text()

    async def discover_all_collection_decks(self, overview_decks: list[dict[str, Any]],
                                            warnings: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Ermittelt alle eindeutigen Deck-IDs des globalen Dropdex-Bestands.

        Dropdex meldet aktuell 270 Decks insgesamt. Die Eventansicht (Halloween,
        Weihnachten usw.) ist eine gefilterte Ansicht dieses Gesamtbestands; dieselbe
        Deck-ID wird deshalb nur einmal gezählt. Alte lokale Decks werden nicht blind
        als aktuelle IDs übernommen: ein Cache darf nur bei frischem Zeitstempel und
        passender offizieller Gesamtzahl verwendet werden.
        """
        db = load_db()
        db_decks = [d for d in db.get("decks", []) if isinstance(d, dict)]
        db_by_site = {extract_site_deck_id(d): d for d in db_decks if extract_site_deck_id(d)}
        targets: dict[str, dict[str, Any]] = {}

        def add_target(item: dict[str, Any]) -> None:
            sid = clean_text(item.get("site_deck_id")) or extract_site_deck_id(item)
            if not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", sid or ""):
                return
            normalized = dict(item)
            normalized["site_deck_id"] = sid
            normalized["id"] = clean_text(normalized.get("id")) or stable_id("dropdex-site-deck", sid)
            normalized["name"] = clean_text(normalized.get("name")) or ("Deck " + sid[:8])
            normalized["streamer"] = clean_text(normalized.get("streamer")) or "Unbekannt"
            normalized["is_event"] = bool(normalized.get("is_event") or normalized.get("deck_type") == "event")
            normalized["deck_type"] = "event" if normalized["is_event"] else "regular"
            old = targets.get(sid)
            if old is None:
                targets[sid] = normalized
            else:
                merge_deck_metadata(old, normalized)
                if old.get("streamer") in {"", "Unbekannt"} and normalized.get("streamer") not in {"", "Unbekannt"}:
                    old["streamer"] = normalized["streamer"]
                if normalized.get("is_event"):
                    old["is_event"] = True
                    old["deck_type"] = "event"
                    old["event_id"] = normalized.get("event_id") or old.get("event_id", "")
                    old["event_name"] = normalized.get("event_name") or old.get("event_name", "")
                if not safe_int(old.get("expected_cards")) and safe_int(normalized.get("expected_cards")):
                    old["expected_cards"] = safe_int(normalized.get("expected_cards"))

        official_total = safe_int(db.get("total_decks_reported"))
        catalog_pages_total = 0
        catalog_pages_done = 0
        catalog_page_failures = 0
        live_total_source = "lokale Katalogdatenbank"
        first_html = ""
        first_status = 0
        try:
            first_status, first_html = await self.fetch(f"{DECKS_URL}?tab=all&page=1")
        except Exception as exc:
            warnings.append(f"Globaler Deckkatalog konnte nicht aktualisiert werden: {type(exc).__name__}.")
            catalog_page_failures += 1

        cache_fresh = False
        if first_status == 200 and first_html:
            _live_streamers, live_total = parse_total_counts(BeautifulSoup(first_html, "html.parser"))
            if live_total > 0:
                official_total = live_total
                live_total_source = "Dropdex-Gesamtkatalog"
            catalog_pages_total = parse_pagination_total(first_html, official_total, 20)

            cached_at = clean_text(db.get("collection_catalog_checked_at"))
            cached_stats = db.get("stats") if isinstance(db.get("stats"), dict) else {}
            cached_catalog_total = safe_int(cached_stats.get("collection_catalog_total"))
            cached_ids_raw = cached_stats.get("collection_catalog_ids") if isinstance(cached_stats.get("collection_catalog_ids"), list) else []
            cached_id_set = {clean_text(x) for x in cached_ids_raw if clean_text(x)}
            cached_unique_ids = len(cached_id_set) if cached_id_set else len({sid for sid, item in db_by_site.items() if not item.get("archive_only")})
            if cached_at and official_total > 0 and cached_catalog_total == official_total and cached_unique_ids == official_total:
                try:
                    cached_stamp = datetime.fromisoformat(cached_at)
                    if cached_stamp.tzinfo is None:
                        cached_stamp = cached_stamp.astimezone()
                    cache_fresh = (datetime.now().astimezone() - cached_stamp.astimezone()).total_seconds() <= 6 * 3600
                except Exception:
                    cache_fresh = False

            if cache_fresh:
                # Ein zuvor vollständig geprüfter globaler Deck-ID-Pool darf sechs
                # Stunden wiederverwendet werden, damit nicht pro User 12 Katalog- und
                # sämtliche Eventseiten erneut geladen werden.
                for item in db_decks:
                    sid = extract_site_deck_id(item)
                    if sid and (not cached_id_set or sid in cached_id_set) and not item.get("archive_only"):
                        add_target(item)
                # Ein gespeicherter Katalogcache wird nur akzeptiert, wenn er exakt den Sollbestand enthält.
                if len(targets) != official_total:
                    cache_fresh = False
                    targets.clear()
                    warnings.append("Gespeicherter Deckkatalogcache war inkonsistent und wird live neu eingelesen.")
                else:
                    catalog_pages_done = catalog_pages_total
            else:
                # Alte Archive enthalten oft nur die sichtbaren Profil-Decks (z. B. 20).
                # Dann die gesamten 12 Katalogseiten neu lesen, nicht nur den Profil-Tab.
                for page_number in range(1, max(1, catalog_pages_total) + 1):
                    if page_number == 1:
                        page_html = first_html
                        page_status = first_status
                    else:
                        try:
                            page_status, page_html = await self.fetch(
                                f"{DECKS_URL}?{urllib.parse.urlencode({'tab': 'all', 'page': page_number})}"
                            )
                        except Exception as exc:
                            page_status, page_html = 0, ""
                            warnings.append(f"Dropdex-Deckkatalog Seite {page_number}: {type(exc).__name__}.")
                    if page_status != 200 or not page_html:
                        catalog_page_failures += 1
                        continue
                    parsed_decks, _page_streamers, _page_total, _page_warnings = parse_decks_from_page(page_html, page_number)
                    parsed_targets = parse_catalog_deck_targets(page_html, page_number)
                    page_items: dict[str, dict[str, Any]] = {}
                    for deck in parsed_decks:
                        sid = extract_site_deck_id(deck)
                        if sid:
                            page_items[sid] = deck
                    for deck in parsed_targets:
                        sid = clean_text(deck.get("site_deck_id"))
                        if sid not in page_items:
                            page_items[sid] = deck
                        else:
                            merge_deck_metadata(page_items[sid], deck)
                    if not page_items:
                        catalog_page_failures += 1
                        warnings.append(f"Dropdex-Deckkatalog Seite {page_number}/{catalog_pages_total}: keine kanonischen Deck-IDs erkannt.")
                    for item in page_items.values():
                        # Event-Markierungen aus dem A-Z-Katalog erhalten, falls vorhanden.
                        add_target(item)
                    catalog_pages_done += 1
                    with COLLECTION_SCRAPER_LOCK:
                        COLLECTION_SCRAPER_STATE["current_deck"] = f"Dropdex-Katalog Seite {page_number}/{catalog_pages_total}"
                        COLLECTION_SCRAPER_STATE["current_deck_index"] = page_number
                        COLLECTION_SCRAPER_STATE["current_deck_total"] = catalog_pages_total
                        COLLECTION_SCRAPER_STATE["message"] = (
                            f"Lese globalen Deckkatalog: {len(targets)}/{official_total} eindeutige Deck-IDs · "
                            f"Seite {page_number}/{catalog_pages_total}"
                        )
                    if page_number < catalog_pages_total:
                        await asyncio.sleep(0.15)
        elif first_status:
            warnings.append(f"Globaler Dropdex-Deckkatalog antwortete mit HTTP {first_status}; vorhandener lokaler Bestand wird nur als Fallback verwendet.")
            catalog_page_failures += 1

        primary_catalog_ids = set(targets.keys())
        event_entries_unmatched = 0
        event_pages_expected = 0
        event_pages_done = 0
        event_page_failures = 0
        event_index_ok = False
        if cache_fresh:
            # Event-Kennzeichnungen wurden mit demselben Deck-ID-Pool gespeichert.
            event_index_ok = True
        else:
            try:
                event_index_status, event_index_html = await self.fetch(EVENT_DECKS_URL)
                if event_index_status == 200:
                    event_index_ok = True
                    event_groups = parse_event_groups(event_index_html)
                    for event in event_groups:
                        first_event_url = f"{DECKS_URL}?{urllib.parse.urlencode({'event': event['event_id'], 'tab': 'events', 'page': 1})}"
                        try:
                            event_status, event_first_html = await self.fetch(first_event_url)
                        except Exception as exc:
                            warnings.append(f"Event {event.get('event_name', event['event_id'])}: {type(exc).__name__}.")
                            event_page_failures += 1
                            continue
                        if event_status != 200:
                            warnings.append(f"Event {event.get('event_name', event['event_id'])}: HTTP {event_status}.")
                            event_page_failures += 1
                            continue
                        page_total = parse_pagination_total(event_first_html, 0, 20)
                        event_pages_expected += page_total
                        for page_number in range(1, page_total + 1):
                            if page_number == 1:
                                page_html = event_first_html
                                page_status = event_status
                            else:
                                try:
                                    event_url = f"{DECKS_URL}?{urllib.parse.urlencode({'event': event['event_id'], 'tab': 'events', 'page': page_number})}"
                                    page_status, page_html = await self.fetch(event_url)
                                except Exception:
                                    page_status, page_html = 0, ""
                            if page_status != 200 or not page_html:
                                event_page_failures += 1
                                continue
                            parsed, _streamers, _total, _page_warnings = parse_decks_from_page(
                                page_html, -page_number, deck_type="event",
                                event_id=event["event_id"], event_name=event["event_name"],
                            )
                            fallback = parse_catalog_deck_targets(
                                page_html, -page_number, deck_type="event",
                                event_id=event["event_id"], event_name=event["event_name"],
                            )
                            page_items: dict[str, dict[str, Any]] = {}
                            for item in parsed + fallback:
                                sid = extract_site_deck_id(item)
                                if sid:
                                    item["is_event"] = True
                                    item["deck_type"] = "event"
                                    item["event_id"] = event["event_id"]
                                    item["event_name"] = event["event_name"]
                                    page_items[sid] = item
                            for sid, item in page_items.items():
                                # Eventtab ist nur eine gefilterte Ansicht des globalen Katalogs.
                                # Nur dieselbe kanonische ID darf Event-Metadaten anreichern.
                                target = targets.get(sid) if sid in primary_catalog_ids else None
                                if target is None:
                                    event_entries_unmatched += 1
                                    continue
                                merge_deck_metadata(target, item)
                                target["is_event"] = True
                                target["deck_type"] = "event"
                                target["event_id"] = clean_text(item.get("event_id")) or clean_text(target.get("event_id"))
                                target["event_name"] = clean_text(item.get("event_name")) or clean_text(target.get("event_name"))
                            event_pages_done += 1
                            await asyncio.sleep(0.1)
                else:
                    warnings.append(f"Dropdex-Eventkatalog antwortete mit HTTP {event_index_status}.")
                    event_page_failures += 1
            except Exception as exc:
                warnings.append(f"Eventkatalog konnte nicht vollständig gelesen werden: {type(exc).__name__}.")
                event_page_failures += 1

        # Offline-Fallback nur, wenn der Livekatalog nicht erreichbar war. Er wird
        # ausdrücklich nicht als vollständiger Live-Katalog ausgegeben.
        if not targets and first_status != 200:
            for item in db_decks:
                add_target(item)
            for item in overview_decks:
                if isinstance(item, dict):
                    add_target(item)

        event_targets = {sid for sid, item in targets.items() if item.get("is_event")}
        # Der offizielle Zähler ist der Sollbestand. Event-Decks sind eine gefilterte
        # Teilmenge und werden über ihre IDs dedupliziert, niemals addiert.
        # Der offizielle Dropdex-Gesamtwert ist maßgeblich. Eine größere lokale
        # Trefferzahl gilt ausdrücklich NICHT als vollständiger Katalog.
        expected_total = official_total if official_total > 0 else len(targets)
        catalog_pages_ok = bool(
            first_status == 200 and official_total > 0 and len(targets) == official_total
            and catalog_page_failures == 0
            and (cache_fresh or (catalog_pages_total > 0 and catalog_pages_done == catalog_pages_total))
        )
        # Wenn der vollständige A-Z-Katalog bereits alle globalen IDs geliefert hat,
        # ist die Sammlungsprüfung vollständig, auch wenn nur Event-Metadaten fehlen.
        catalog_complete = catalog_pages_ok
        if official_total and len(targets) < official_total:
            warnings.append(
                f"Dropdex meldet {official_total} Decks insgesamt; bisher konnten nur {len(targets)} eindeutige Deck-IDs ermittelt werden."
            )
        elif official_total and len(targets) > official_total:
            warnings.append(
                f"Lokaler Katalog lieferte {len(targets)} Deck-IDs, Dropdex meldet aber {official_total}. Der Lauf bleibt unvollständig; Event-/Duplikat-Treffer werden nicht zusätzlich gezählt."
            )
        if event_entries_unmatched:
            warnings.append(f"{event_entries_unmatched} Event-Einträge hatten keine passende kanonische ID im globalen Deckkatalog und wurden nicht zusätzlich gezählt.")
        if event_page_failures:
            warnings.append(f"Event-Metadaten: {event_page_failures} Seiten/Quellen konnten nicht geprüft werden.")

        if targets:
            fresh = load_db()
            existing_by_site = {extract_site_deck_id(d): d for d in fresh.get("decks", []) if extract_site_deck_id(d)}
            for sid, item in targets.items():
                existing = existing_by_site.get(sid)
                if existing is None:
                    stub = dict(item)
                    stub.setdefault("card_ids", [])
                    stub.setdefault("visible_cards", 0)
                    stub.setdefault("complete", False)
                    stub.setdefault("scan_source", "Dropdex Deckindex – Detailprüfung offen")
                    fresh.setdefault("decks", []).append(stub)
                    existing_by_site[sid] = stub
                else:
                    merge_deck_metadata(existing, item)
                existing["archive_only"] = False
                existing["catalog_verified"] = True
            if catalog_complete:
                for old_deck in fresh.get("decks", []):
                    if not isinstance(old_deck, dict):
                        continue
                    old_sid = extract_site_deck_id(old_deck)
                    if old_sid and old_sid not in targets:
                        old_deck["archive_only"] = True
                        old_deck["catalog_verified"] = False
            if official_total > 0:
                fresh["total_decks_reported"] = official_total
            fresh["streamer_catalog_checked_at"] = now_iso()
            fresh["stats"] = fresh.get("stats") if isinstance(fresh.get("stats"), dict) else {}
            fresh["stats"]["collection_catalog_total"] = len(targets)
            fresh["stats"]["collection_catalog_ids"] = sorted(targets)
            fresh["stats"]["collection_catalog_event_found"] = len(event_targets)
            fresh["stats"]["collection_catalog_event_unmatched"] = event_entries_unmatched
            if catalog_complete:
                fresh["collection_catalog_checked_at"] = now_iso()
            else:
                # Ein unvollständiger Lauf darf keinen frischen Katalogcache vortäuschen.
                fresh.pop("collection_catalog_checked_at", None)
            save_db(fresh)

        ordered = sorted(targets.values(), key=lambda item: (
            bool(item.get("is_event")), clean_text(item.get("streamer")).casefold(), clean_text(item.get("name")).casefold()
        ))
        meta = {
            "global_decks_reported": official_total,
            "regular_decks_reported": official_total,  # Kompatibilitätsfeld für bestehende Anzeigen
            "regular_decks_discovered": len(targets) - len(event_targets),
            "event_decks_discovered": len(event_targets),
            "event_entries_unmatched": event_entries_unmatched,
            "unique_decks_discovered": len(targets),
            "expected_total": expected_total,
            "catalog_pages_total": catalog_pages_total,
            "catalog_pages_done": catalog_pages_done,
            "catalog_page_failures": catalog_page_failures,
            "event_pages_total": event_pages_expected,
            "event_pages_done": event_pages_done,
            "event_page_failures": event_page_failures,
            "event_metadata_complete": event_index_ok and event_page_failures == 0 and event_pages_done >= event_pages_expected,
            "catalog_complete": catalog_complete,
            "catalog_cache_used": cache_fresh,
            "count_source": live_total_source,
        }
        return ordered, meta

    async def expand_user_collection_overview(self, uid: str) -> str:
        """Versucht die im Profil eingeklappte Streamer-/Deckliste öffentlich aufzuklappen."""
        if self.playwright is None:
            return ""
        async with self.collection_browser_lock:
            try:
                if self.collection_browser is None:
                    self.collection_browser = await self.playwright.chromium.launch(headless=True)
                    self.collection_context = await self.collection_browser.new_context(
                        user_agent=USER_SCRAPER_USER_AGENT, locale="de-DE"
                    )
                    self.collection_page = await self.collection_context.new_page()
                page = self.collection_page
                async with SCRAPER_TASK_MANAGER.async_task("collection-browser"):
                    await page.goto(
                        f"{BASE_URL}/de/u/{uid}?tab=collection",
                        wait_until="domcontentloaded", timeout=30000,
                    )
                await page.wait_for_timeout(900)
                # Dropdex zeigt zunächst nur einen Teil der Streamer. Der Button kann
                # eine vollständige/weitere Albumübersicht im Seitenkontext nachladen.
                try:
                    all_button = page.get_by_text(
                        re.compile(r"Alle\s+\d+\s+Streamer\s+durchblättern", re.I)
                    ).first
                    if await all_button.count() and await all_button.is_visible():
                        await all_button.click(timeout=2500)
                        await page.wait_for_timeout(700)
                except Exception:
                    pass
                # Manche Profile erlauben nur eine offene Streamergruppe gleichzeitig.
                # Deshalb Decklinks nach jedem einzelnen Klick einsammeln, statt nur
                # den DOM-Zustand der zuletzt geöffneten Gruppe zurückzugeben.
                harvested_html = ""
                try:
                    script = """async () => {
                      const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
                      const clean = value => String(value || '').replace(/\\s+/g, ' ').trim();
                      const esc = value => String(value || '').replace(/[&<>\"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'}[ch]));
                      const seen = new Set(Array.from(document.querySelectorAll('a[href*=\"deck=\"]')).map(a => a.href));
                      const found = [];
                      const groups = Array.from(document.querySelectorAll('button,[role=\"button\"],summary,[aria-expanded]'))
                        .filter(node => /\\d+\\s+Decks?\\s*[·•]/i.test(clean(node.innerText || node.textContent)));
                      for (const node of groups.slice(0, 180)) {
                        const label = clean(node.innerText || node.textContent);
                        const match = label.match(/(.+?)\\s+(\\d+)\\s+Decks?\\s*[·•]/i);
                        const owner = match ? match[1].trim().split(/\\s+/).pop() : '';
                        const deckCount = match ? Number(match[2]) : 1;
                        if (node.getAttribute('aria-expanded') !== 'true') {
                          try { node.click(); } catch (_) {}
                          await pause(120);
                        }
                        for (const anchor of document.querySelectorAll('a[href*=\"deck=\"]')) {
                          const href = anchor.href;
                          if (seen.has(href)) continue;
                          seen.add(href);
                          const name = clean(anchor.innerText || anchor.textContent || anchor.getAttribute('aria-label'));
                          if (owner && href.includes('dropdex.de')) {
                            found.push('<div><span>' + esc(owner) + ' ' + deckCount + ' Decks ·</span><a href=\"' + esc(href) + '\">' + esc(name || 'Deck') + '</a></div>');
                          }
                        }
                      }
                      return found.join('');
                    }"""
                    harvested_html = await page.evaluate(script)
                    await page.wait_for_timeout(450)
                except Exception as exc:
                    logging.debug("Profil-Sammlung %s: Deckgruppen konnten nicht vollständig erweitert werden: %s", uid, exc)
                page_html = await page.content()
                if harvested_html:
                    marker = page_html.lower().rfind("</body>")
                    if marker >= 0:
                        page_html = page_html[:marker] + str(harvested_html) + page_html[marker:]
                    else:
                        page_html += str(harvested_html)
                return page_html
            except Exception as exc:
                logging.debug(
                    "Profil-Sammlung %s: Browser-Erweiterung der Deckliste nicht verfügbar: %s",
                    uid, exc,
                )
                return ""

    async def close_collection_browser(self) -> None:
        async with self.collection_browser_lock:
            if self.collection_browser is not None:
                try:
                    await self.collection_browser.close()
                except Exception:
                    pass
            self.collection_browser = None
            self.collection_context = None
            self.collection_page = None

    def on_source_failure(self, source: UserSource, message: str, throttle: bool) -> None:
        source.bad_streak += 1
        with USER_LOCK:
            USER_STATE["last_error"] = f"{urllib.parse.urlsplit(source.url).path or '/'}: {message}"
        if throttle:
            self.slow_down()
        if source.bad_streak >= USER_FALLBACK_AFTER:
            if source.dynamic:
                source.disabled = True
                logging.warning("User-Scraper: dynamische Quelle deaktiviert (%s): %s", message, source.url)
            else:
                source.needs_browser = True
                logging.warning("User-Scraper: Browser-Fallback für %s aktiviert (%s)", source.url, message)

    async def do_source(self, source: UserSource) -> None:
        source.runs += 1
        try:
            status, html = await self.fetch(source.url)
        except Exception as exc:
            self.on_source_failure(source, type(exc).__name__, throttle=True)
            return
        if status in (403, 429) or status >= 500:
            self.on_source_failure(source, f"HTTP {status}", throttle=True)
            return
        if status != 200:
            self.on_source_failure(source, f"HTTP {status}", throttle=False)
            return
        total = parse_user_target(html)
        if total:
            with USER_LOCK:
                USER_STATE["target"] = total
        found = parse_user_html(html)
        self.discover_pages(source, html)
        if not found:
            self.on_source_failure(source, "keine Profil-Links im HTML", throttle=False)
            return
        source.bad_streak = 0
        with USER_LOCK:
            USER_STATE["last_error"] = None
        self.speed_up()
        self.absorb(found, source)

    async def do_profile(self, uid: str) -> None:
        self.crawled.add(uid)
        self.queued.discard(uid)
        try:
            status, html = await self.fetch(f"{BASE_URL}/de/u/{uid}")
        except Exception:
            self.crawled.discard(uid)
            self.slow_down()
            return
        if status in (403, 429) or status >= 500:
            self.crawled.discard(uid)
            self.slow_down()
            return
        if status != 200:
            return
        self.speed_up()
        self.crawl_fetched += 1
        name = parse_user_profile_name(html)
        with USER_LOCK:
            known_name = USER_STATE["found_users"].get(uid)
        if name and known_name in (None, "Unbekannt"):
            self.set_name(uid, name)
        if self.crawl_enabled:
            linked = parse_user_html(html)
            linked.pop(uid, None)
            if linked:
                self.crawl_new += len(self.absorb(linked, None))
            if self.crawl_fetched >= USER_CRAWL_GIVE_UP_AFTER and self.crawl_new == 0:
                self.crawl_enabled = False
                self.crawl_queue.clear()
                self.queued.intersection_update(set(self.name_queue))
                logging.info("User-Scraper: Profil-Link-Crawl ohne zusätzliche Funde beendet.")


    def enqueue_collection(self, uid: str, force: bool = False) -> bool:
        """Plant den Sammlungsscan unabhängig vom normalen Profil-Link-Crawl ein."""
        if not self.profiles_allowed or not re.fullmatch(USER_ID_PATTERN, str(uid or ""), re.I):
            return False
        with self.collection_queue_lock:
            if uid in self.collection_queued:
                return False
            if not force:
                record = get_user_collection_record(uid) or {}
                checked = clean_text(record.get("last_checked"))
                if checked:
                    try:
                        stamp = datetime.fromisoformat(checked)
                        if stamp.tzinfo is None:
                            stamp = stamp.astimezone()
                        age_hours = (datetime.now().astimezone() - stamp.astimezone()).total_seconds() / 3600
                        refresh = USER_COLLECTION_RESCAN_HOURS if record.get("status") == "complete" else USER_COLLECTION_PARTIAL_RESCAN_HOURS
                        if age_hours < refresh:
                            return False
                    except Exception:
                        pass
            self.collection_queue.append(uid)
            self.collection_queued.add(uid)
            return True

    async def do_user_collection(self, uid: str) -> None:
        """Scannt ?tab=collection und gleicht jeden erkannten Deck-Slot mit dem Katalog ab."""
        with COLLECTION_SCRAPER_LOCK:
            COLLECTION_SCRAPER_STATE["current_uid"] = uid
            COLLECTION_SCRAPER_STATE["current_profile"] = USER_STATE["found_users"].get(uid, "Unbekannt")
            COLLECTION_SCRAPER_STATE["current_deck"] = "Sammlungsübersicht wird gelesen …"
            COLLECTION_SCRAPER_STATE["current_deck_index"] = 0
            COLLECTION_SCRAPER_STATE["current_deck_total"] = 0
        if self.robots is not None and not self.robots.can_fetch("*", f"{BASE_URL}/de/u/{uid}?tab=collection"):
            put_user_collection_record(uid, {
                "uid": uid, "username": USER_STATE["found_users"].get(uid, "Unbekannt"),
                "status": "unavailable", "message": "Profil-Sammlung laut robots.txt nicht abrufbar.",
                "last_checked": datetime.now().astimezone().isoformat(timespec="seconds"),
            })
            return
        with USER_LOCK:
            username = USER_STATE["found_users"].get(uid, "Unbekannt")
        overview_url = f"{BASE_URL}/de/u/{uid}?tab=collection"
        warnings: list[str] = []
        try:
            status, overview_html = await self.fetch(overview_url)
        except Exception as exc:
            logging.debug("Profil-Sammlung %s: Übersichtsabruf fehlgeschlagen: %s", uid, exc)
            put_user_collection_record(uid, {
                "uid": uid, "username": username, "status": "error",
                "message": f"Sammlungsseite konnte nicht abgerufen werden: {type(exc).__name__}",
                "last_checked": datetime.now().astimezone().isoformat(timespec="seconds"),
            })
            return
        if status != 200:
            put_user_collection_record(uid, {
                "uid": uid, "username": username, "status": "unavailable",
                "message": f"Sammlungsseite antwortete mit HTTP {status}.",
                "last_checked": datetime.now().astimezone().isoformat(timespec="seconds"),
            })
            return

        overview = parse_user_collection_overview(overview_html, uid)
        visible_overview_decks = overview.get("deck_links", [])
        if not isinstance(visible_overview_decks, list):
            visible_overview_decks = []
        # Die Profilansicht zeigt zunächst nur einen Teil der Deckgruppen (z. B. 20).
        # Maßgeblich ist deshalb der vollständige globale Dropdex-Katalog mit allen
        # paginierten Decks plus den separat veröffentlichten Event-Decks.
        deck_links, catalog_meta = await self.discover_all_collection_decks(visible_overview_decks, warnings)
        expected_streamers = safe_int(overview.get("expected_streamers"))  # nur Diagnosewert, kein Deck-Sollwert
        expected_total_decks = safe_int(catalog_meta.get("expected_total")) or len(deck_links)
        catalog_discovery_complete = bool(catalog_meta.get("catalog_complete"))
        if len(deck_links) > USER_COLLECTION_MAX_DECKS_PER_PROFILE:
            deck_links = deck_links[:USER_COLLECTION_MAX_DECKS_PER_PROFILE]
            warnings.append(f"Sicherheitslimit erreicht: höchstens {USER_COLLECTION_MAX_DECKS_PER_PROFILE} Decks dieses Profils wurden eingeplant.")
            catalog_discovery_complete = False
        if expected_total_decks > len(deck_links):
            warnings.append(
                f"Dropdex-Deckbestand: {expected_total_decks} Decks erwartet, aber nur {len(deck_links)} eindeutige Deck-IDs konnten eingeplant werden."
            )
            catalog_discovery_complete = False

        deck_results: list[dict[str, Any]] = []
        pending_catalog_merges: list[tuple[str, dict[str, Any]]] = []
        failed_deck_scans = 0
        incomplete_deck_pages = 0
        scan_stopped = False
        seen_deck_ids: set[str] = set()
        for deck_number, meta in enumerate(deck_links, start=1):
            with COLLECTION_SCRAPER_LOCK:
                if COLLECTION_SCRAPER_STATE.get("stop_requested"):
                    warnings.append("Sammlungsprüfung wurde gestoppt; nicht alle Decks wurden geprüft.")
                    scan_stopped = True
                    break
                COLLECTION_SCRAPER_STATE["current_deck"] = clean_text(meta.get("name")) or ("Deck " + str(deck_number)) if isinstance(meta, dict) else f"Deck {deck_number}"
                COLLECTION_SCRAPER_STATE["current_deck_index"] = deck_number
                COLLECTION_SCRAPER_STATE["current_deck_total"] = expected_total_decks
            if not isinstance(meta, dict):
                continue
            deck_id = clean_text(meta.get("site_deck_id"))
            if not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", deck_id) or deck_id in seen_deck_ids:
                continue
            seen_deck_ids.add(deck_id)
            collection_url = clean_text(meta.get("collection_url")) or (
                f"{BASE_URL}/de/u/{uid}?{urllib.parse.urlencode({'deck': deck_id, 'tab': 'collection'})}"
            )
            try:
                collection_status, collection_html = await self.fetch(collection_url)
            except Exception as exc:
                failed_deck_scans += 1
                warnings.append(f"{meta.get('name') or deck_id}: Sammlungsansicht nicht abrufbar ({type(exc).__name__}).")
                continue
            if collection_status != 200:
                failed_deck_scans += 1
                warnings.append(f"{meta.get('name') or deck_id}: Sammlungsansicht HTTP {collection_status}.")
                continue
            user_deck = parse_user_collection_deck_page(
                collection_html, collection_url, deck_id, clean_text(meta.get("name")) or ("Deck " + deck_id[:8])
            )

            catalog_by_index = archive_catalog_for_site_deck(deck_id)
            expected_from_archive = max((safe_int(card.get("expected_in_deck")) for card in catalog_by_index.values()), default=0)
            catalog_expected = max(safe_int(user_deck.get("expected_cards")), expected_from_archive)
            if not catalog_by_index or (catalog_expected and len(catalog_by_index) < catalog_expected):
                deck_url = clean_text(meta.get("deck_url")) or f"{BASE_URL}/de/decks/{urllib.parse.quote(deck_id)}"
                try:
                    deck_status, deck_html = await self.fetch(deck_url)
                    if deck_status == 200:
                        catalog = parse_public_deck_catalog_page(
                            deck_html, deck_id, clean_text(meta.get("name")) or "Deck",
                            clean_text(meta.get("streamer")) or "Unbekannt",
                        )
                        if catalog.get("cards"):
                            pending_catalog_merges.append((deck_id, catalog))
                            catalog_by_index = {
                                safe_int(card.get("index")): card
                                for card in catalog.get("cards", [])
                                if safe_int(card.get("index")) > 0
                            }
                            catalog_expected = max(catalog_expected, safe_int(catalog.get("expected_cards")))
                    else:
                        warnings.append(f"{meta.get('name') or deck_id}: öffentlicher Deck-Katalog HTTP {deck_status}.")
                except Exception as exc:
                    warnings.append(f"{meta.get('name') or deck_id}: Katalogabgleich fehlgeschlagen ({type(exc).__name__}).")

            owned_by_index = {
                safe_int(card.get("index")): card
                for card in user_deck.get("owned_cards", [])
                if safe_int(card.get("index")) > 0
            }
            expected = max(catalog_expected, safe_int(user_deck.get("expected_cards")))
            if not expected:
                expected = max(owned_by_index.keys() | set(user_deck.get("missing_indices", [])), default=0)
            if not expected:
                expected = len(catalog_by_index)
            all_cards: list[dict[str, Any]] = []
            owned_indices = {safe_int(value) for value in user_deck.get("owned_indices", []) if safe_int(value) > 0}
            missing_indices = {safe_int(value) for value in user_deck.get("missing_indices", []) if safe_int(value) > 0}
            # Die Seite gilt nur dann als vollständig, wenn für jeden erwarteten Slot
            # entweder ein Kartenbild (Besitz) oder ein expliziter ❔-Platzhalter gefunden wurde.
            required_indices = set(range(1, expected + 1)) if expected > 0 else set()
            page_covered = owned_indices | missing_indices
            ownership_page_complete = bool(required_indices and required_indices.issubset(page_covered))
            unknown_indices = sorted(required_indices - page_covered) if required_indices else []
            if expected:
                for index in range(1, expected + 1):
                    catalog_card = catalog_by_index.get(index, {})
                    owned_card = owned_by_index.get(index)
                    card = dict(catalog_card or {})
                    if owned_card:
                        for key, value in owned_card.items():
                            if value not in (None, "", 0, "Unbekannt") or key in {"quantity", "owned", "ownership_status"}:
                                card[key] = value
                    state = "owned" if owned_card else ("missing" if index in missing_indices or ownership_page_complete else "unknown")
                    card.update({
                        "index": index,
                        "name": clean_text(card.get("name")) or f"Unbekannte Karte – Platz {index}",
                        "rarity": clean_text(card.get("rarity")) or "Unbekannt",
                        "image_url": clean_text(card.get("image_url")),
                        "owned": state == "owned",
                        "ownership_status": state,
                        "quantity": max(1, safe_int(owned_card.get("quantity"), 1)) if owned_card else 0,
                        "site_deck_id": deck_id,
                    })
                    all_cards.append(card)
            else:
                # Ohne bekannte Deckgröße werden nur sichtbare Besitzeinträge übernommen;
                # daraus wird kein vollständiger oder fehlender Slotbestand abgeleitet.
                all_cards = [dict(card, owned=True, ownership_status="owned") for card in user_deck.get("owned_cards", [])]
            owned_count = sum(1 for card in all_cards if card.get("ownership_status") == "owned")
            missing_count = sum(1 for card in all_cards if card.get("ownership_status") == "missing")
            unknown_count = sum(1 for card in all_cards if card.get("ownership_status") == "unknown")
            deck_duplicate_slots = sum(1 for card in all_cards if card.get("ownership_status") == "owned" and safe_int(card.get("quantity"), 1) > 1)
            deck_duplicate_copies = sum(max(0, safe_int(card.get("quantity"), 1) - 1) for card in all_cards if card.get("ownership_status") == "owned")
            if unknown_count:
                warnings.append(f"{clean_text(meta.get('name')) or deck_id}: {unknown_count} Kartenplätze konnten nicht sicher als vorhanden oder fehlend bestätigt werden.")
            deck_name = clean_text(user_deck.get("name")) or clean_text(meta.get("name")) or ("Deck " + deck_id[:8])
            deck_streamer = clean_text(meta.get("streamer"))
            if deck_streamer in {"", "Unbekannt"}:
                deck_streamer = clean_text(next((d.get("streamer") for d in read_db_snapshot().get("decks", [])
                                                 if extract_site_deck_id(d) == deck_id), "Unbekannt")) or "Unbekannt"
            if not ownership_page_complete:
                incomplete_deck_pages += 1
            deck_results.append({
                "site_deck_id": deck_id, "name": deck_name, "streamer": deck_streamer,
                "is_event": bool(meta.get("is_event")), "deck_type": clean_text(meta.get("deck_type")) or ("event" if meta.get("is_event") else "regular"),
                "event_id": clean_text(meta.get("event_id")), "event_name": clean_text(meta.get("event_name")),
                "expected_cards": expected, "owned_cards": owned_count, "missing_cards": missing_count,
                "unknown_cards": unknown_count, "ownership_verified_slots": len(page_covered),
                "ownership_page_complete": ownership_page_complete,
                "status": "complete" if ownership_page_complete else "partial",
                "duplicate_card_slots": deck_duplicate_slots, "duplicate_copies": deck_duplicate_copies,
                "completion_percent": round(owned_count / expected * 100, 1) if expected else 0,
                "cards": all_cards, "missing_indices": [c["index"] for c in all_cards if c.get("ownership_status") == "missing"],
                "unknown_indices": [c["index"] for c in all_cards if c.get("ownership_status") == "unknown"],
                "collection_url": collection_url, "deck_url": f"{BASE_URL}/de/decks/{urllib.parse.quote(deck_id)}",
            })
            # Die öffentliche Seite ist klein, trotzdem bewusst mit Pause pro Deck abrufen.
            await asyncio.sleep(random.uniform(*USER_COLLECTION_DELAY))

        if pending_catalog_merges:
            try:
                merge_user_collection_catalog_batch(pending_catalog_merges)
            except Exception as exc:
                warnings.append(f"{len(pending_catalog_merges)} öffentliche Deckkataloge konnten nicht gemeinsam ins Archiv übernommen werden ({type(exc).__name__}).")
                logging.exception("Gebündelter Katalogabgleich für Profil %s fehlgeschlagen", uid)

        discovered_streamers = sorted({
            clean_text(deck.get("streamer")) for deck in deck_results
            if clean_text(deck.get("streamer")) and clean_text(deck.get("streamer")) != "Unbekannt"
        }, key=str.casefold)
        # "complete" darf nur erscheinen, wenn der globale Sollbestand (Katalogseiten
        # und Eventgruppen) vollständig gefunden UND jede einzelne Decksammlung geprüft wurde.
        collection_status = "complete" if (
            catalog_discovery_complete
            and not scan_stopped
            and failed_deck_scans == 0
            and incomplete_deck_pages == 0
            and len(deck_results) == expected_total_decks
            and len(seen_deck_ids) == expected_total_decks
        ) else "partial"
        if collection_status != "complete" and not warnings:
            warnings.append(
                f"Unvollständig: {len(deck_results)} von {expected_total_decks} globalen Dropdex-Decks geprüft."
            )
        owned_slots = sum(safe_int(deck.get("owned_cards")) for deck in deck_results)
        missing_slots = sum(safe_int(deck.get("missing_cards")) for deck in deck_results)
        unknown_slots = sum(safe_int(deck.get("unknown_cards")) for deck in deck_results)
        owned_copies = sum(
            max(1, safe_int(card.get("quantity"), 1))
            for deck in deck_results for card in deck.get("cards", []) if card.get("owned")
        )
        duplicate_card_slots = sum(
            1 for deck in deck_results for card in deck.get("cards", [])
            if card.get("owned") and safe_int(card.get("quantity"), 1) > 1
        )
        duplicate_copies = sum(
            max(0, safe_int(card.get("quantity"), 1) - 1)
            for deck in deck_results for card in deck.get("cards", []) if card.get("owned")
        )
        record = {
            "uid": uid, "username": username, "status": collection_status,
            "profile_url": f"{BASE_URL}/de/u/{uid}?tab=collection",
            "last_checked": datetime.now().astimezone().isoformat(timespec="seconds"),
            "profile_cards_reported": safe_int(overview.get("profile_cards_reported")),
            "expected_streamers": safe_int(overview.get("expected_streamers")),
            "discovered_streamers": len(discovered_streamers), "streamers": discovered_streamers,
            "decks_found": expected_total_decks, "decks_scanned": len(deck_results),
            "decks_discovered": len(deck_links), "decks_expected": expected_total_decks,
            "unique_decks_scanned": len(seen_deck_ids),
            "dropdex_decks_reported": safe_int(catalog_meta.get("global_decks_reported") or catalog_meta.get("regular_decks_reported")),
            "decks_reported_regular": safe_int(catalog_meta.get("global_decks_reported") or catalog_meta.get("regular_decks_reported")),
            "decks_discovered_regular": safe_int(catalog_meta.get("regular_decks_discovered")),
            "event_decks_discovered": safe_int(catalog_meta.get("event_decks_discovered")),
            "catalog_pages_total": safe_int(catalog_meta.get("catalog_pages_total")),
            "catalog_pages_done": safe_int(catalog_meta.get("catalog_pages_done")),
            "catalog_page_failures": safe_int(catalog_meta.get("catalog_page_failures")),
            "catalog_complete": catalog_discovery_complete,
            "failed_deck_scans": failed_deck_scans,
            "incomplete_deck_pages": incomplete_deck_pages,
            "owned_card_slots": owned_slots, "missing_card_slots": missing_slots,
            "unknown_card_slots": unknown_slots,
            "owned_card_copies": owned_copies,
            "duplicate_card_slots": duplicate_card_slots, "duplicate_copies": duplicate_copies,
            "decks": deck_results,
            "warnings": warnings,
        }
        put_user_collection_record(uid, record)
        self.collections_scanned += 1
        with COLLECTION_SCRAPER_LOCK:
            COLLECTION_SCRAPER_STATE["last_profile"] = username
            COLLECTION_SCRAPER_STATE["last_scan"] = record.get("last_checked")
            COLLECTION_SCRAPER_STATE["message"] = f"{username}: {len(deck_results)}/{expected_total_decks} eindeutige Dropdex-Decks geprüft · {owned_slots} vorhanden · {missing_slots} fehlen · {collection_status}"
        logging.info(
            "Profil-Sammlung geprüft: %s (%s) – %s Decks, %s besessene Kartenplätze, %s fehlende Plätze, Status %s",
            username, uid, len(deck_results), owned_slots, missing_slots, collection_status,
        )


    async def http_worker(self, index: int) -> None:
        await user_interruptible_sleep(index * 0.7)
        while True:
            with USER_LOCK:
                stop = bool(USER_STATE["stop_requested"])
            if stop:
                return
            task = self.next_task()
            if task is None:
                await user_interruptible_sleep(5)
                continue
            kind, argument = task
            try:
                if kind == "source":
                    await self.do_source(argument)
                else:
                    await self.do_profile(argument)
            except Exception as exc:
                with USER_LOCK:
                    USER_STATE["last_error"] = f"{type(exc).__name__}: {exc}"
                logging.exception("User-Scraper-Aufgabe fehlgeschlagen")
            self.maybe_save()
            delay = random.uniform(*(USER_IDLE_DELAY if self.is_idle() else USER_BASE_DELAY))
            if not self.is_idle():
                delay *= self.slowdown
            await user_interruptible_sleep(delay)

    async def try_click_more(self, page) -> None:
        try:
            button = page.get_by_role("button", name=re.compile(r"mehr|more|laden|load", re.I)).first
            if await button.count() and await button.is_visible():
                await button.click(timeout=1500)
        except Exception:
            pass

    async def render_source(self, page, source: UserSource) -> dict[str, str]:
        async with SCRAPER_TASK_MANAGER.async_task("user-browser"):
            await page.goto(source.url, wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(1200)
        last, stable = -1, 0
        for _ in range(USER_SCROLL_MAX):
            count = await page.eval_on_selector_all("a[href*='/de/u/']", "els => els.length")
            if count == last:
                stable += 1
                if stable >= 2:
                    break
            else:
                stable = 0
            last = count
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await self.try_click_more(page)
            await page.wait_for_timeout(700)
        html = await page.content()
        target = parse_user_target(html)
        if target:
            with USER_LOCK:
                USER_STATE["target"] = target
        self.discover_pages(source, html)
        found = parse_user_html(html)
        links = await page.eval_on_selector_all(
            "a[href*='/de/u/']",
            "els => els.map(e => ({name: e.innerText.trim(), href: e.href}))",
        )
        for link in links:
            match = re.search(r"/de/u/(" + USER_ID_PATTERN + r")", link.get("href", ""), re.I)
            if match:
                name = (link.get("name") or "").split("\n")[0].strip()
                if name and found.get(match.group(1), "Unbekannt") == "Unbekannt":
                    found[match.group(1)] = name[:160]
        return found

    async def browser_worker(self, playwright) -> None:
        browser = page = None
        pages_done = 0
        try:
            while True:
                with USER_LOCK:
                    stop = bool(USER_STATE["stop_requested"])
                if stop:
                    return
                todo = [source for source in self.sources if source.needs_browser and not source.disabled]
                if not todo:
                    await user_interruptible_sleep(3)
                    continue
                if browser is None:
                    try:
                        browser = await playwright.chromium.launch(headless=True)
                        context = await browser.new_context(user_agent=USER_SCRAPER_USER_AGENT, locale="de-DE")
                        page = await context.new_page()
                        pages_done = 0
                    except Exception as exc:
                        logging.error("User-Scraper: Chromium-Fallback nicht verfügbar: %s", exc)
                        with USER_LOCK:
                            USER_STATE["last_error"] = "Browser-Fallback nicht verfügbar. Bei Bedarf: py -m playwright install chromium"
                        for source in todo:
                            source.disabled = True
                        continue
                for source in todo:
                    with USER_LOCK:
                        if USER_STATE["stop_requested"]:
                            break
                    source.runs += 1
                    try:
                        found = await self.render_source(page, source)
                    except Exception as exc:
                        with USER_LOCK:
                            USER_STATE["last_error"] = f"Browser-Fallback: {type(exc).__name__}"
                        logging.warning("User-Scraper Browser-Fallback fehlgeschlagen: %s", exc)
                        found = {}
                    if found:
                        source.browser_bad_streak = 0
                        self.absorb(found, source)
                    else:
                        source.browser_bad_streak += 1
                        if source.browser_bad_streak >= USER_DISABLE_AFTER:
                            source.disabled = True
                            logging.warning("User-Scraper: Quelle auch im Browser-Fallback deaktiviert: %s", source.url)
                    pages_done += 1
                    delay = random.uniform(*(USER_IDLE_DELAY if self.is_idle() else USER_BROWSER_DELAY))
                    await user_interruptible_sleep(delay if self.is_idle() else delay * self.slowdown)
                if pages_done >= USER_RESTART_BROWSER_AFTER:
                    await browser.close()
                    browser = page = None
        finally:
            if browser is not None:
                try:
                    await browser.close()
                except Exception:
                    pass

    async def reporter(self) -> None:
        while True:
            with USER_LOCK:
                if USER_STATE["stop_requested"]:
                    return
            await user_interruptible_sleep(USER_STATS_EVERY_SECONDS)
            with USER_LOCK:
                if USER_STATE["stop_requested"]:
                    return
                count = len(USER_STATE["found_users"])
                target = USER_STATE["target"]
            minutes = max(1e-9, (time.monotonic() - self.started) / 60)
            logging.info(
                "User-Scraper Status: %s/%s Profile, %s Abrufe (%.1f/min), %s, Bremse x%.1f",
                count, target, self.requests_done, self.requests_done / minutes,
                "Ruhemodus" if self.is_idle() else "aktiv", self.slowdown,
            )
            self.maybe_save()


async def collection_interruptible_sleep(seconds: float) -> None:
    end = time.monotonic() + max(0.0, seconds)
    while True:
        with COLLECTION_SCRAPER_LOCK:
            if COLLECTION_SCRAPER_STATE.get("stop_requested"):
                return
        remaining = end - time.monotonic()
        if remaining <= 0:
            return
        await asyncio.sleep(min(1.0, remaining))


def _collection_record_due(uid: str, force: bool = False) -> bool:
    if force:
        return True
    record = get_user_collection_record(uid) or {}
    checked = clean_text(record.get("last_checked"))
    if not checked:
        return True
    try:
        stamp = datetime.fromisoformat(checked)
        if stamp.tzinfo is None:
            stamp = stamp.astimezone()
        age_hours = (datetime.now().astimezone() - stamp.astimezone()).total_seconds() / 3600
        refresh = USER_COLLECTION_RESCAN_HOURS if record.get("status") == "complete" else USER_COLLECTION_PARTIAL_RESCAN_HOURS
        return age_hours >= refresh
    except Exception:
        return True


class DropdexCollectionScraper:
    """Separater Scraper ausschließlich für öffentliche Profil-Sammlungen."""
    def __init__(self) -> None:
        # Die existierenden Profil-/Deck-Parser und die Playwright-Helfer werden
        # wiederverwendet, aber der Instanz-Lebenszyklus und die Warteschlange
        # laufen ausschließlich in diesem eigenen Worker-Thread.
        self.helper = DropdexUserCrawler()
        self.queue: deque[str] = deque()
        self.queued: set[str] = set()
        self.requests = 0
        self.started = time.monotonic()

    def enqueue(self, uid: str, force: bool = False) -> bool:
        if not self.helper.profiles_allowed:
            return False
        if not re.fullmatch(USER_ID_PATTERN, str(uid or ""), re.I):
            return False
        if not _collection_record_due(uid, force=force):
            return False
        job = SCRAPER_TASK_MANAGER.enqueue_job("collection_profile", uid)
        return bool(job)

    def schedule_known_profiles(self) -> None:
        with USER_LOCK:
            known = list(USER_STATE["found_users"].keys())
        with COLLECTION_SCRAPER_LOCK:
            force_items = list(COLLECTION_SCRAPER_FORCE_QUEUE)
            COLLECTION_SCRAPER_FORCE_QUEUE.clear()
            COLLECTION_SCRAPER_FORCE_SET.clear()
        for uid in force_items:
            self.enqueue(uid, force=True)
        for uid in known:
            self.enqueue(uid, force=False)
        with COLLECTION_SCRAPER_LOCK:
            COLLECTION_SCRAPER_STATE["profiles_known"] = len(known)
            COLLECTION_SCRAPER_STATE["queue_size"] = len(SCRAPER_TASK_MANAGER.pending_jobs("collection_profile"))

    async def run(self) -> None:
        if async_playwright is None:
            raise RuntimeError("Playwright fehlt. Installiere: py -m pip install playwright")
        helper = self.helper
        await helper.apply_robots()
        async with async_playwright() as playwright:
            helper.playwright = playwright
            helper.api = await playwright.request.new_context(
                user_agent=USER_SCRAPER_USER_AGENT,
                extra_http_headers={
                    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                },
            )
            try:
                while True:
                    with COLLECTION_SCRAPER_LOCK:
                        if COLLECTION_SCRAPER_STATE.get("stop_requested"):
                            break
                    if not helper.profiles_allowed:
                        with COLLECTION_SCRAPER_LOCK:
                            COLLECTION_SCRAPER_STATE["last_error"] = "Profilseiten sind laut robots.txt nicht abrufbar."
                            COLLECTION_SCRAPER_STATE["message"] = "Sammlungsaufgaben bleiben gespeichert, bis Profilabrufe zulässig sind."
                        await collection_interruptible_sleep(COLLECTION_SCRAPER_POLL_SECONDS)
                        continue
                    self.schedule_known_profiles()
                    job = SCRAPER_TASK_MANAGER.claim_job("collection_profile")
                    if job:
                        uid = clean_text(job.get("payload"))
                        with COLLECTION_SCRAPER_LOCK:
                            COLLECTION_SCRAPER_STATE["queue_size"] = len(SCRAPER_TASK_MANAGER.pending_jobs("collection_profile"))
                            COLLECTION_SCRAPER_STATE["current_uid"] = uid
                            COLLECTION_SCRAPER_STATE["current_profile"] = USER_STATE["found_users"].get(uid, "Unbekannt")
                            COLLECTION_SCRAPER_STATE["current_deck"] = "Starte Sammlungsprüfung …"
                            COLLECTION_SCRAPER_STATE["message"] = f"Prüfe Sammlung von {COLLECTION_SCRAPER_STATE['current_profile']} …"
                        before = time.monotonic()
                        scan_started_at = now_iso()
                        update_admin_collection_scan(uid, "running", "Sammlung wird separat geprüft …", started_at=scan_started_at)
                        try:
                            await helper.do_user_collection(uid)
                            result_record = get_user_collection_record(uid) or {}
                            result_status = clean_text(result_record.get("status")) or "unknown"
                            result_ok = result_status == "complete"
                            admin_state = "completed" if result_ok else ("partial" if result_status == "partial" else "failed")
                            update_admin_collection_scan(
                                uid, admin_state,
                                (f"Prüfung beendet: {result_status} · "
                                 f"{safe_int(result_record.get('decks_scanned'))}/{safe_int(result_record.get('decks_found'))} globale Decks geprüft."),
                                result_status=result_status,
                                started_at=scan_started_at, finished_at=now_iso(), current_deck="",
                                deck_index=safe_int(result_record.get("decks_scanned")),
                                deck_total=safe_int(result_record.get("decks_found")),
                            )
                            with COLLECTION_SCRAPER_LOCK:
                                COLLECTION_SCRAPER_STATE["profiles_scanned_session"] = safe_int(COLLECTION_SCRAPER_STATE.get("profiles_scanned_session")) + 1
                                COLLECTION_SCRAPER_STATE["requests"] = helper.requests_done
                                COLLECTION_SCRAPER_STATE["last_error"] = None if result_ok else clean_text(result_record.get("message")) or f"Sammlung unvollständig: {safe_int(result_record.get('decks_scanned'))}/{safe_int(result_record.get('decks_found'))} Decks geprüft."
                        except Exception as exc:
                            update_admin_collection_scan(uid, "failed", f"Einzelprüfung fehlgeschlagen: {type(exc).__name__}: {exc}", started_at=scan_started_at, finished_at=now_iso())
                            with COLLECTION_SCRAPER_LOCK:
                                COLLECTION_SCRAPER_STATE["last_error"] = f"{type(exc).__name__}: {exc}"
                                COLLECTION_SCRAPER_STATE["message"] = f"Fehler bei {uid}: {type(exc).__name__}"
                            logging.exception("Eigenständiger Sammlungs-Scraper: Profil %s fehlgeschlagen", uid)
                        finally:
                            with COLLECTION_SCRAPER_LOCK:
                                COLLECTION_SCRAPER_STATE["current_profile"] = ""
                                COLLECTION_SCRAPER_STATE["current_uid"] = ""
                                COLLECTION_SCRAPER_STATE["current_deck"] = ""
                                COLLECTION_SCRAPER_STATE["current_deck_index"] = 0
                                COLLECTION_SCRAPER_STATE["current_deck_total"] = 0
                                COLLECTION_SCRAPER_STATE["last_scan"] = datetime.now().astimezone().isoformat(timespec="seconds")
                            SCRAPER_TASK_MANAGER.complete_job(job.get("id", ""), success=not bool(COLLECTION_SCRAPER_STATE.get("last_error")), message=clean_text(COLLECTION_SCRAPER_STATE.get("last_error")))
                        elapsed = time.monotonic() - before
                        await collection_interruptible_sleep(max(0.3, random.uniform(*USER_COLLECTION_DELAY) - min(elapsed, 0.5)))
                    else:
                        with COLLECTION_SCRAPER_LOCK:
                            COLLECTION_SCRAPER_STATE["message"] = "Alle aktuell fälligen Sammlungen geprüft. Warte auf neue Profile oder nächste Prüfung."
                            COLLECTION_SCRAPER_STATE["queue_size"] = len(SCRAPER_TASK_MANAGER.pending_jobs("collection_profile"))
                        await collection_interruptible_sleep(COLLECTION_SCRAPER_POLL_SECONDS)
            finally:
                try:
                    await helper.close_collection_browser()
                except Exception:
                    logging.exception("Sammlungs-Browser konnte nicht geschlossen werden")
                try:
                    await helper.api.dispose()
                except Exception:
                    pass


def _collection_scraper_thread_main() -> None:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    scanner = DropdexCollectionScraper()
    COLLECTION_SCRAPER_REF["scanner"] = scanner
    try:
        loop.run_until_complete(scanner.run())
    except Exception as exc:
        logging.exception("Eigenständiger Sammlungs-Scraper fehlgeschlagen")
        with COLLECTION_SCRAPER_LOCK:
            COLLECTION_SCRAPER_STATE["last_error"] = str(exc)
            COLLECTION_SCRAPER_STATE["message"] = f"Sammlungs-Scraper-Fehler: {exc}"
    finally:
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception:
            pass
        loop.close()
        with COLLECTION_SCRAPER_LOCK:
            COLLECTION_SCRAPER_STATE["is_running"] = False
            COLLECTION_SCRAPER_STATE["stop_requested"] = False
            COLLECTION_SCRAPER_STATE["queue_size"] = len(SCRAPER_TASK_MANAGER.pending_jobs("collection_profile"))
            if not COLLECTION_SCRAPER_STATE.get("last_error"):
                COLLECTION_SCRAPER_STATE["message"] = "Sammlungs-Scraper gestoppt."


def start_collection_scraper() -> tuple[bool, str]:
    global COLLECTION_SCRAPER_THREAD
    if async_playwright is None:
        return False, "Playwright fehlt. Installiere zuerst requirements.txt."
    with COLLECTION_SCRAPER_LOCK:
        if COLLECTION_SCRAPER_STATE.get("is_running"):
            return False, "Der eigenständige Sammlungs-Scraper läuft bereits."
        COLLECTION_SCRAPER_STATE.update({
            "is_running": True, "stop_requested": False, "last_error": None,
            "message": "Eigenständiger Sammlungs-Scraper startet …",
        })
        thread = threading.Thread(target=_collection_scraper_thread_main, daemon=True, name="DropdexCollectionScraper")
        COLLECTION_SCRAPER_THREAD = thread
        thread.start()
    return True, "Eigenständiger Sammlungs-Scraper wurde gestartet."


def stop_collection_scraper() -> tuple[bool, str]:
    with COLLECTION_SCRAPER_LOCK:
        if not COLLECTION_SCRAPER_STATE.get("is_running"):
            return False, "Der Sammlungs-Scraper läuft aktuell nicht."
        COLLECTION_SCRAPER_STATE["stop_requested"] = True
        COLLECTION_SCRAPER_STATE["message"] = "Stop angefordert. Der aktuelle Deckabruf wird beendet und gespeichert."
    return True, "Stop-Signal an den Sammlungs-Scraper gesendet."


def collection_scraper_status(include_stats: bool = True) -> dict[str, Any]:
    with COLLECTION_SCRAPER_LOCK:
        data = dict(COLLECTION_SCRAPER_STATE)
        scanner = COLLECTION_SCRAPER_REF.get("scanner")
        if scanner is not None:
            data["queue_size"] = len(scanner.queue)
            data["requests"] = scanner.helper.requests_done
        else:
            data["queue_size"] = 0
    data["is_running"] = bool(data.get("is_running"))
    if include_stats:
        data["collections"] = user_collection_stats()
    return data


def queue_all_user_collections() -> tuple[int, str]:
    with USER_LOCK:
        uids = list(USER_STATE["found_users"].keys())
    added = 0
    with COLLECTION_SCRAPER_LOCK:
        existing = set(COLLECTION_SCRAPER_FORCE_SET)
        for uid in uids:
            if uid not in existing:
                COLLECTION_SCRAPER_FORCE_QUEUE.append(uid)
                COLLECTION_SCRAPER_FORCE_SET.add(uid)
                existing.add(uid)
                added += 1
    started, message = start_collection_scraper()
    if started:
        return added, f"{added} Sammlungen wurden zur Prüfung vorgemerkt. {message}"
    return added, f"{added} Sammlungen wurden zur Prüfung vorgemerkt. {message}"


async def run_user_scraper() -> None:
    if async_playwright is None:
        with USER_LOCK:
            USER_STATE["last_error"] = "Playwright fehlt. Installiere mit: py -m pip install playwright"
            USER_STATE["is_scraping"] = False
        return
    crawler = DropdexUserCrawler()
    USER_CRAWLER_REF["crawler"] = crawler
    logging.info("Dropdex User-Scraper gestartet; vorhandene Profile: %s", len(USER_STATE["found_users"]))
    try:
        await crawler.apply_robots()
        async with async_playwright() as playwright:
            crawler.playwright = playwright
            crawler.api = await playwright.request.new_context(
                user_agent=USER_SCRAPER_USER_AGENT,
                extra_http_headers={
                    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                },
            )
            crawler.seed_queues()
            tasks = [asyncio.create_task(crawler.http_worker(i)) for i in range(USER_HTTP_WORKERS)]
            tasks.append(asyncio.create_task(crawler.browser_worker(playwright)))
            tasks.append(asyncio.create_task(crawler.reporter()))
            await asyncio.gather(*tasks, return_exceptions=True)
            await crawler.close_collection_browser()
            await crawler.api.dispose()
    except Exception as exc:
        logging.exception("Dropdex User-Scraper schwerwiegender Fehler")
        with USER_LOCK:
            USER_STATE["last_error"] = str(exc)
    finally:
        save_user_csv()
        with USER_LOCK:
            USER_STATE["is_scraping"] = False
        logging.info("Dropdex User-Scraper gestoppt")


def user_scraper_thread_main() -> None:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(run_user_scraper())
    except Exception:
        logging.exception("User-Scraper-Thread fehlgeschlagen")
        with USER_LOCK:
            USER_STATE["is_scraping"] = False
    finally:
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        finally:
            loop.close()


def start_user_scraper() -> tuple[bool, str]:
    search_options = load_search_settings()
    if not search_options.get("user_finder"):
        return False, "User-Finder ist in der Suchauswahl deaktiviert."
    if not any(search_options.get(key) for key in ("user_source_stats", "user_source_leaderboard", "user_source_home")) and not search_options.get("user_profile_crawl"):
        return False, "Bitte mindestens eine User-Quelle oder den Profil-Crawl auswählen."
    global USER_SCRAPER_THREAD
    if async_playwright is None:
        return False, "Playwright ist nicht installiert. Bitte requirements.txt installieren."
    with USER_LOCK:
        if USER_STATE["is_scraping"]:
            return False, "Der User-Scraper läuft bereits."
        USER_STATE["is_scraping"] = True
        USER_STATE["stop_requested"] = False
        USER_STATE["last_error"] = None
        thread = threading.Thread(target=user_scraper_thread_main, daemon=True, name="DropdexUserScraper")
        USER_SCRAPER_THREAD = thread
        thread.start()
    return True, "User-Scraper wurde gestartet."


def stop_user_scraper() -> tuple[bool, str]:
    with USER_LOCK:
        if not USER_STATE["is_scraping"]:
            return False, "Der User-Scraper läuft aktuell nicht."
        USER_STATE["stop_requested"] = True
    return True, "Stop-Signal wurde gesendet. Der Scraper speichert den aktuellen Stand."


def user_scraper_status() -> dict[str, Any]:
    with USER_LOCK:
        count = len(USER_STATE["found_users"])
        target = safe_int(USER_STATE.get("target"), USER_TARGET_DEFAULT)
        is_running = bool(USER_STATE["is_scraping"])
        last_error = USER_STATE.get("last_error")
        new_count = len(USER_NEW_LOG)
        last_new = USER_NEW_LOG[-1][0] if USER_NEW_LOG else None
    crawler = USER_CRAWLER_REF.get("crawler")
    details = crawler.stats() if crawler is not None else None
    percent = round(min(100.0, count / max(1, target) * 100), 1) if target else 0.0
    return {
        "is_scraping": is_running,
        "found_count": count,
        "target": target,
        "progress": percent,
        "error": last_error,
        "new_count": new_count,
        "last_new": last_new,
        "details": details,
        "users_csv": str(USER_CSV_FILE),
        "new_users_csv": str(NEW_USER_CSV_FILE),
        "playwright_available": async_playwright is not None,
        "collections": user_collection_stats(),
        "collection_scraper": collection_scraper_status(include_stats=False),
    }


def request_user_collection_scan(uid: str) -> tuple[bool, str]:
    """Erzwingt eine einzelne Profil-Sammlung und priorisiert sie vor Routine-Scans."""
    if not re.fullmatch(USER_ID_PATTERN, str(uid or ""), re.I):
        return False, "Ungültige Dropdex-Profil-ID."
    with USER_LOCK:
        username = USER_STATE["found_users"].get(uid)
    if not username:
        return False, "Dieses Profil ist noch nicht in der Userliste enthalten."

    job = SCRAPER_TASK_MANAGER.enqueue_job("collection_profile", uid, priority=True)
    if not job:
        return False, "Die Einzelprüfung konnte nicht in die Warteschlange übernommen werden."
    if job.get("status") == "running":
        update_admin_collection_scan(uid, "running", "Diese Sammlung wird bereits separat geprüft.")
        return True, f"Die Sammlung von {username} wird bereits geprüft."
    update_admin_collection_scan(uid, "queued", "Manuelle Einzelprüfung vorgemerkt – wird vor Routineprüfungen ausgeführt.")

    started, message = start_collection_scraper()
    if started:
        return True, f"Einzelprüfung für {username} wurde mit Vorrang gestartet. {message}"
    if collection_scraper_status().get("is_running"):
        return True, f"Einzelprüfung für {username} wurde mit Vorrang in die laufende Sammlungswarteschlange gestellt."
    update_admin_collection_scan(uid, "failed", "Sammlungs-Scraper konnte nicht gestartet werden: " + clean_text(message), finished_at=now_iso())
    return False, message


def get_user_page(params: dict[str, list[str]]) -> dict[str, Any]:
    query = clean_text((params.get("q") or [""])[0]).casefold()
    page = max(1, safe_int((params.get("page") or ["1"])[0], 1))
    limit = min(250, max(20, safe_int((params.get("limit") or ["150"])[0], 150)))
    with USER_LOCK:
        entries = list(USER_STATE["found_users"].items())
    if query:
        entries = [(uid, name) for uid, name in entries if query in name.casefold() or query in uid.casefold()]
    entries.sort(key=lambda item: (item[1].casefold(), item[0]))
    total = len(entries)
    start = (page - 1) * limit
    items = []
    for uid, name in entries[start:start + limit]:
        collection = get_user_collection_record(uid) or {}
        items.append({
            "Username": name, "ID": uid, "url": f"{BASE_URL}/de/u/{uid}",
            "collection_status": collection.get("status", "pending"),
            "collection_owned": safe_int(collection.get("owned_card_slots")),
            "collection_missing": safe_int(collection.get("missing_card_slots")),
            "collection_decks": safe_int(collection.get("decks_scanned")),
            "collection_checked": collection.get("last_checked"),
        })
    return {
        "items": items,
        "total": total,
        "page": page,
        "limit": limit,
        "pages": max(1, (total + limit - 1) // limit),
    }


def get_new_user_rows(limit: int = 100) -> list[dict[str, str]]:
    limit = min(500, max(1, safe_int(limit, 100)))
    with USER_LOCK:
        rows = list(reversed(USER_NEW_LOG[-limit:]))
    return [{"Zeitpunkt": timestamp, "Username": name, "ID": uid} for timestamp, name, uid in rows]


def make_user_csv_bytes(new_only: bool = False) -> bytes:
    import io as _io
    buffer = _io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter=";" if new_only else " ", quotechar='"')
    if new_only:
        writer.writerow(["Zeitpunkt", "Username", "ID"])
        with USER_LOCK:
            rows = list(USER_NEW_LOG)
        writer.writerows(rows)
    else:
        writer.writerow(["Username", "ID"])
        with USER_LOCK:
            rows = sorted(USER_STATE["found_users"].items(), key=lambda item: item[1].casefold())
        for uid, name in rows:
            writer.writerow([name, uid])
    return ("\ufeff" + buffer.getvalue()).encode("utf-8")


load_existing_user_data()


# Add the User-Scraper view to the existing cards/decks desktop page.
def build_html() -> str:
    html = _build_cards_html()
    extra_css = """
.user-kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin-bottom:16px}.user-panel-grid{display:grid;grid-template-columns:minmax(0,1.5fr) minmax(260px,1fr);gap:14px}.user-source{border:1px solid var(--line);border-radius:11px;padding:10px;background:#151e30;margin-top:8px}.user-source-top{display:flex;justify-content:space-between;gap:8px;align-items:center;font-size:12px}.user-source small{display:block;color:var(--muted);margin-top:5px}.user-table-wrap{overflow:auto;border:1px solid var(--line);border-radius:12px}.user-table{width:100%;border-collapse:collapse;min-width:650px;font-size:12px}.user-table th,.user-table td{padding:11px 12px;border-bottom:1px solid var(--line);text-align:left}.user-table th{color:#aab8d0;background:#172135;position:sticky;top:0}.user-table tr:last-child td{border-bottom:0}.user-table a{color:#a99fff;text-decoration:none}.user-table a:hover{text-decoration:underline}.user-actions{display:flex;gap:8px;flex-wrap:wrap}.user-state-line{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}.user-new-row{display:flex;justify-content:space-between;gap:10px;padding:8px 0;border-bottom:1px solid var(--line);font-size:12px}.user-new-row:last-child{border-bottom:0}.user-new-row small{color:var(--muted)}.collection-kpis{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:10px;margin:12px 0}.collection-kpi{background:#111a2b;border:1px solid var(--line);border-radius:11px;padding:11px}.collection-kpi b{display:block;font-size:21px;margin-top:5px}.collection-kpi span{color:var(--muted);font-size:11px}.collection-table{width:100%;border-collapse:collapse;min-width:720px;font-size:12px}.collection-table th,.collection-table td{padding:9px 10px;text-align:left;border-bottom:1px solid var(--line)}.collection-table th{color:#aab8d0;background:#172135;position:sticky;top:0}.collection-table tr:last-child td{border-bottom:0}.collection-owned{color:#72e0c7;font-weight:700}.collection-missing{color:#f4c578;font-weight:700}.collection-deck-summary{display:flex;justify-content:space-between;gap:10px;align-items:center;border:1px solid var(--line);border-radius:10px;padding:10px;margin-top:8px;background:#151e30}.trade-select-grid{display:grid;grid-template-columns:1fr 1fr;gap:14px}.trade-select-card{border:1px solid var(--line);border-radius:13px;padding:14px;background:#151e30}.trade-select-card label{display:block;color:var(--muted);font-size:12px;margin-bottom:8px}.trade-select-card select,.trade-filter{width:100%;background:#0e1524;border:1px solid var(--line);border-radius:10px;padding:11px 12px;color:var(--text)}.trade-select-card input{display:block;width:100%;margin:0 0 7px;background:#0e1524;border:1px solid var(--line);border-radius:10px;padding:11px 12px;color:var(--text);outline:none}.trade-select-card input:focus{border-color:var(--accent);box-shadow:0 0 0 2px #8b7cff22}.trade-search-hint{min-height:17px;margin:0 0 8px;color:var(--muted);font-size:11px;line-height:1.45}.trade-kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin:14px 0}.trade-kpi{background:#111a2b;border:1px solid var(--line);border-radius:11px;padding:12px}.trade-kpi span{color:var(--muted);font-size:11px}.trade-kpi b{display:block;font-size:23px;margin-top:5px}.trade-match-list{display:grid;gap:11px}.trade-match-row{display:grid;grid-template-columns:minmax(0,1fr) 42px minmax(0,1fr);gap:12px;align-items:center;border:1px solid var(--line);border-radius:13px;padding:12px;background:#151e30}.trade-card-mini{display:flex;align-items:center;gap:10px;min-width:0}.trade-card-mini img{width:64px;height:82px;object-fit:cover;border-radius:8px;background:#0d1422}.trade-card-mini .ph{width:64px;height:82px;border-radius:8px;display:grid;place-items:center;background:#0d1422;font-size:25px}.trade-card-title{font-size:13px;font-weight:700;overflow-wrap:anywhere}.trade-card-sub{font-size:11px;color:var(--muted);line-height:1.5;margin-top:4px}.trade-swap-arrow{text-align:center;font-size:24px;color:var(--accent2)}.trade-column-title{display:flex;justify-content:space-between;align-items:center;gap:8px;margin:16px 0 9px}.trade-open-grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}.trade-open-list{display:grid;gap:8px}.trade-open-item{display:flex;justify-content:space-between;gap:10px;align-items:center;border:1px solid var(--line);border-radius:10px;padding:10px;background:#151e30}.trade-summary-table{width:100%;border-collapse:collapse;font-size:12px}.trade-summary-table th,.trade-summary-table td{padding:9px 10px;text-align:left;border-bottom:1px solid var(--line)}.trade-summary-table th{color:#aab8d0;background:#172135}.trade-warnings{border:1px solid #775d30;background:#2d261a;color:#f5d69c;border-radius:12px;padding:12px;font-size:12px;line-height:1.5;margin:12px 0}.badge.event{color:#ffd98b;background:#3a2a12;border-color:#805a21}@media(max-width:1100px){.user-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.user-panel-grid{grid-template-columns:1fr}.collection-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.trade-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}}@media(max-width:760px){.trade-select-grid,.trade-open-grid{grid-template-columns:1fr}.trade-match-row{grid-template-columns:1fr;gap:5px}.trade-swap-arrow{transform:rotate(90deg)}}\n"""
    html = html.replace("</style>", extra_css + "</style>", 1)
    html = html.replace(
        '</nav>',
        '<button data-tab="users">👥 <span>Alle User</span></button><button data-tab="trade">🔄 <span>Tausch-Finder</span></button></nav>',
        1,
    )
    users_section = r"""<section id="usersView" class="hidden">
<div class="user-kpis">
 <div class="stat"><div class="label">Gefundene User</div><div class="value" id="userStatFound">–</div><div class="hint">einmalige Profil-IDs</div></div>
 <div class="stat"><div class="label">Ziel laut Dropdex</div><div class="value" id="userStatTarget">–</div><div class="hint">registrierte Accounts</div></div>
 <div class="stat"><div class="label">Neue User</div><div class="value" id="userStatNew">–</div><div class="hint">seit Beginn der Protokollierung</div></div>
 <div class="stat"><div class="label">Fortschritt</div><div class="value" id="userStatProgress">–</div><div class="hint">gesammelte Profile / Ziel</div><div class="progress-wrap"><div id="userProgressBar" class="progress"></div></div></div>
</div>
<div class="panel">
 <div class="user-state-line"><div><h2 style="margin:0 0 5px">Dropdex User-Scraper</h2><div class="sub" id="userStatusText">Warte auf Status …</div></div><div class="status"><i id="userStatusDot" class="dot"></i><span id="userStatusLabel">Nicht gestartet</span></div></div>
 <div class="progress-wrap" style="height:9px;margin:16px 0"><div id="userRunProgress" class="progress"></div></div>
 <div class="user-actions"><button id="userStartBtn" class="primary" onclick="startUserScraper()">▶ Scraper starten</button><button id="userStopBtn" onclick="stopUserScraper()">■ Scraper stoppen</button><button onclick="downloadUserCsv()">↓ Alle User CSV</button><button onclick="downloadNewUserCsv()">↓ Neue User CSV</button><button onclick="openExternal('https://dropdex.de/de/bestenliste?tab=stats')">↗ Dropdex-Statistik öffnen</button></div>
 <div class="sub" id="userScraperError" style="margin-top:12px"></div>
</div>
<div class="panel" id="collectionScraperControl">
 <div class="user-state-line"><div><h2 style="margin:0 0 5px">🗂 Eigenständiger Sammlungs-Scraper</h2><div class="sub" id="collectionScraperText">Prüft die öffentlichen ?tab=collection-Alben unabhängig vom User-Finder.</div></div><div class="status"><i id="collectionScraperDot" class="dot"></i><span id="collectionScraperLabel">Nicht gestartet</span></div></div>
 <div class="progress-wrap" style="height:9px;margin:16px 0"><div id="collectionScraperProgress" class="progress"></div></div>
 <div class="user-actions"><button id="collectionStartBtn" class="primary" onclick="startCollectionScraper()">▶ Sammlungs-Scraper starten</button><button id="collectionStopBtn" onclick="stopCollectionScraper()">■ Sammlungs-Scraper stoppen</button><button onclick="queueAllCollections()">↻ Alle bekannten Sammlungen prüfen</button></div>
 <div class="sub" id="collectionScraperDetails" style="margin-top:12px">Sammlungsprüfung ist ein eigener Prozess mit eigener Warteschlange und eigenem Stop-Schalter.</div>
</div>
<div class="user-panel-grid">
 <div class="panel">
  <div class="toolbar"><input id="userSearch" placeholder="Username oder Profil-ID suchen …" oninput="debouncedUserSearch()"><button onclick="loadScrapedUsers(1)">Suchen</button></div>
  <div class="resultline"><span id="userResultCount">Lade User …</span><span>Profil-ID bleibt eindeutig</span></div>
  <div class="user-table-wrap" style="margin-top:12px"><table class="user-table"><thead><tr><th>Username</th><th>Profil-ID</th><th>Sammlung</th><th>Aktion</th></tr></thead><tbody id="userRows"><tr><td colspan="4">Lade Daten …</td></tr></tbody></table></div>
  <div class="pagination" id="userPagination"></div>
 </div>
 <div>
  <div class="panel"><h3 style="margin-top:0">Zuletzt neu entdeckt</h3><div class="sub" id="userNewList">Noch keine neuen User protokolliert.</div></div>
  <div class="panel"><h3 style="margin-top:0">Quellen & Laufzeit</h3><div class="sub" id="userCrawlerDetails">Noch keine Scraper-Statistik verfügbar.</div><div id="userSources"></div></div>
 </div>
</div>
<div class="panel hidden" id="userCollectionPanel">
 <div class="user-state-line"><div><h2 style="margin:0 0 5px" id="userCollectionTitle">Profil-Sammlung</h2><div class="sub" id="userCollectionStatus">Noch keine Daten geladen.</div></div><div class="user-actions"><button onclick="rescanUserCollection()">↻ Sammlung neu prüfen</button><button onclick="openExternal(userCollectionRecord?.profile_url||'https://dropdex.de/de/bestenliste?tab=stats')">↗ Profil-Sammlung öffnen</button><button onclick="closeUserCollection()">✕ Schließen</button></div></div>
 <div class="collection-kpis"><div class="collection-kpi"><span>Besessene Kartenplätze</span><b id="userCollectionOwned">–</b></div><div class="collection-kpi"><span>Fehlende Kartenplätze</span><b id="userCollectionMissing">–</b></div><div class="collection-kpi"><span>Geprüfte Decks</span><b id="userCollectionDecks">–</b></div><div class="collection-kpi"><span>Gesammelte Kopien</span><b id="userCollectionCopies">–</b></div><div class="collection-kpi"><span>Zusätzliche Dubletten</span><b id="userCollectionDuplicates">–</b></div></div>
 <div class="toolbar"><select id="userCollectionDeckFilter" onchange="renderUserCollectionDetails()"><option value="">Alle Decks</option></select><select id="userCollectionCardFilter" onchange="renderUserCollectionDetails()"><option value="all">Alle Karten</option><option value="owned">Nur vorhandene</option><option value="duplicates">Nur Dubletten</option><option value="missing">Nur fehlende</option></select></div>
 <div class="resultline"><span id="userCollectionResultCount">–</span><span>Dubletten = ausdrücklich erkannte zusätzliche Kopien oberhalb der ersten behaltenen Karte</span></div>
 <div id="userCollectionDeckSummaries"></div>
 <div class="user-table-wrap" style="margin-top:12px"><table class="collection-table"><thead><tr><th>Deck</th><th>Nr.</th><th>Karte</th><th>Seltenheit</th><th>Besitz</th><th>Anzahl</th><th>Tauschbar</th></tr></thead><tbody id="userCollectionRows"><tr><td colspan="7">Noch keine Sammlungsdaten.</td></tr></tbody></table></div>
</div>
<div class="info">Der User-Finder, der eigenständige Sammlungs-Scraper und der Deck-Katalogabgleich arbeiten als getrennte Prozesse. Der Deck-Katalogabgleich liest alle Decks aus dem Alle-Decks-Tab, den Eventgruppen und zusätzlich jede öffentliche Streamer-Profilseite (/de/s/slug), damit normale und Event-Decks beim jeweiligen Streamer auftauchen. Der User-Finder speichert eindeutige Profil-IDs in <b>dropdex_alle_user.csv</b> und neue Funde zusätzlich in <b>dropdex_neue_user.csv</b>. Der eigenständige Sammlungs-Scraper prüft öffentliche Profile über <b>?tab=collection</b>, liest vorhandene Karten und Mengen sowie fehlende Deckplätze (❔) aus und ergänzt Kartennamen aus den öffentlichen Deckdetails. Gespeichert wird lokal in <b>dropdex_user_sammlungen.json</b>. Er respektiert die Dropdex-robots.txt und greift nicht auf private Kontodaten oder angemeldete Sitzungen anderer Nutzer zu. Für das Aufklappen weiterer Sammlungsgruppen kann Chromium von Playwright erforderlich sein.</div>
</section>
"""
    html = html.replace('<div class="footer">', users_section + '<div class="footer">', 1)
    extra_js = """
// User-Scraper: UI und API sind Teil derselben Desktop-Anwendung.
const switchTabCardsBase = switchTab;
switchTab = function(tab){
  const usersView = $('usersView');
  const tradeView = $('tradeView');
  if(usersView) usersView.classList.add('hidden');
  if(tradeView) tradeView.classList.add('hidden');
  if(tab === 'users'){
    document.querySelectorAll('.nav button').forEach(b=>b.classList.toggle('active',b.dataset.tab==='users'));
    ['cardsView','decksView','newView','aboutView'].forEach(id=>$(id).classList.add('hidden'));
    usersView.classList.remove('hidden');
    $('pageTitle').textContent='Dropdex User';
    $('pageSub').textContent='Alle gefundenen Profile, neue User und der dauerhafte Scraper.';
    loadScrapedUsers(1); refreshUserScraper(); loadNewUsers();
  }else if(tab === 'trade'){
    document.querySelectorAll('.nav button').forEach(b=>b.classList.toggle('active',b.dataset.tab==='trade'));
    ['cardsView','decksView','newView','aboutView'].forEach(id=>$(id).classList.add('hidden'));
    tradeView.classList.remove('hidden');
    $('pageTitle').textContent='Tausch-Finder';
    $('pageSub').textContent='Zwei Dropdex-Profile vergleichen und faire 1:1-Tauschpaare finden.';
    loadTradeProfiles();
  }else{
    switchTabCardsBase(tab);
  }
};
let userPage=1, userSearchTimer=null, userLastCount=-1, userLastCollectionUpdate='';
function debouncedUserSearch(){clearTimeout(userSearchTimer);userSearchTimer=setTimeout(()=>loadScrapedUsers(1),300);}
async function loadScrapedUsers(page=1){
  userPage=page;
  try{
    const p=new URLSearchParams({page:String(page),limit:'150',q:$('userSearch').value||''});
    const data=await api('/api/users?'+p);
    $('userResultCount').textContent=fmt(data.total)+' gefundene User';
    $('userRows').innerHTML=data.items.length?data.items.map(u=>{const state=u.collection_status==='complete'?'Fertig':(u.collection_status==='partial'||u.collection_status==='stale'?'Teilweise':(u.collection_status==='unavailable'?'Nicht öffentlich':'Ausstehend'));const detail=u.collection_checked?`${fmt(u.collection_owned)} / ${fmt(u.collection_owned+u.collection_missing)} Plätze`:'noch nicht geprüft';return `<tr><td><b>${esc(u.Username)}</b></td><td><code>${esc(u.ID)}</code></td><td><span class="badge ${u.collection_status==='complete'?'new':'partial'}">${esc(state)}</span><br><small>${esc(detail)}</small></td><td><button onclick="showUserCollection('${esc(u.ID)}')">Sammlung</button> <button onclick="openExternal('${esc(u.url)}?tab=collection')">Profil ↗</button></td></tr>`}).join(''):'<tr><td colspan="4">Keine passenden User gefunden.</td></tr>';
    $('userPagination').innerHTML=data.pages>1?`<button ${page<=1?'disabled':''} onclick="loadScrapedUsers(${page-1})">←</button><span class="sub">Seite ${page} / ${data.pages}</span><button ${page>=data.pages?'disabled':''} onclick="loadScrapedUsers(${page+1})">→</button>`:'';
  }catch(e){$('userRows').innerHTML='<tr><td colspan="4">Userliste konnte nicht geladen werden.</td></tr>';console.error(e);}
}
async function loadNewUsers(){
  try{
    const rows=await api('/api/users/new?limit=25');
    $('userNewList').innerHTML=rows.length?rows.map(u=>`<div class="user-new-row"><span><b>${esc(u.Username)}</b><br><small>${esc(u.ID)}</small></span><small>${esc(u.Zeitpunkt)}</small></div>`).join(''):'Noch keine neuen User protokolliert. Während der ersten Befüllungszeit werden Funde nicht als neu gemeldet.';
  }catch(e){$('userNewList').textContent='Neue User konnten nicht geladen werden.';}
}
let activeCollectionUid='';
let userCollectionRecord=null;
async function showUserCollection(uid){
  activeCollectionUid=uid;
  $('userCollectionPanel').classList.remove('hidden');
  $('userCollectionTitle').textContent='Sammlung von '+uid;
  $('userCollectionStatus').textContent='Lade öffentliche ?tab=collection-Ansicht …';
  $('userCollectionRows').innerHTML='<tr><td colspan="7">Lade Profil-Sammlung …</td></tr>';
  try{
    const response=await api('/api/users/collection?uid='+encodeURIComponent(uid));
    userCollectionRecord=response.item||null;
    if(userCollectionRecord && userCollectionRecord.username){
      $('userCollectionTitle').textContent='Sammlung von '+userCollectionRecord.username;
    }
    if(!userCollectionRecord){
      $('userCollectionStatus').textContent='Dieses Profil wurde noch nicht über ?tab=collection geprüft.';
      $('userCollectionOwned').textContent='–';$('userCollectionMissing').textContent='–';$('userCollectionDecks').textContent='–';$('userCollectionCopies').textContent='–';$('userCollectionDuplicates').textContent='–';
      $('userCollectionDeckFilter').innerHTML='<option value="">Alle Decks</option>';
      $('userCollectionDeckSummaries').innerHTML='<div class="empty">Sammlung steht noch aus. Der Scraper prüft neue und noch nicht erfasste Profile automatisch.</div>';
      $('userCollectionRows').innerHTML='<tr><td colspan="7">Noch keine Daten vorhanden.</td></tr>';
      return;
    }
    $('userCollectionStatus').textContent=`Status: ${userCollectionRecord.status||'unbekannt'} · Letzte Prüfung: ${userCollectionRecord.last_checked?new Date(userCollectionRecord.last_checked).toLocaleString('de-DE'):'–'} · ${userCollectionRecord.discovered_streamers||0}${userCollectionRecord.expected_streamers?' / '+userCollectionRecord.expected_streamers:''} Streamer`;
    $('userCollectionOwned').textContent=fmt(userCollectionRecord.owned_card_slots);
    $('userCollectionMissing').textContent=fmt(userCollectionRecord.missing_card_slots);
    $('userCollectionDecks').textContent=fmt(userCollectionRecord.decks_scanned)+' / '+fmt(userCollectionRecord.decks_found)+' globale Dropdex-Decks';
    $('userCollectionCopies').textContent=fmt(userCollectionRecord.owned_card_copies??userCollectionRecord.profile_cards_reported??0);
    $('userCollectionDuplicates').textContent=fmt(userCollectionRecord.duplicate_copies??0);
    const decks=userCollectionRecord.decks||[];
    $('userCollectionDeckFilter').innerHTML='<option value="">Alle Decks</option>'+decks.map(d=>`<option value="${esc(d.site_deck_id)}">${esc(d.name)} – ${esc(d.streamer||'Unbekannt')}</option>`).join('');
    const warnings=(userCollectionRecord.warnings||[]).length?'<div class="warning">'+userCollectionRecord.warnings.map(esc).join('<br>')+'</div>':'';
    $('userCollectionDeckSummaries').innerHTML=warnings+decks.map(d=>`<div class="collection-deck-summary"><div><b>${esc(d.name)}</b><br><small>von ${esc(d.streamer||'Unbekannt')} · ${fmt(d.owned_cards)} / ${fmt(d.expected_cards)} vorhanden · ${fmt(d.missing_cards)} fehlen · ${fmt(d.duplicate_copies||0)} Dubletten</small></div><b>${(d.completion_percent||0).toLocaleString('de-DE')}%</b></div>`).join('');
    renderUserCollectionDetails();
  }catch(e){$('userCollectionStatus').textContent='Sammlung konnte nicht geladen werden: '+e.message;}
}
function renderUserCollectionDetails(){
  const record=userCollectionRecord;if(!record)return;
  const deckId=$('userCollectionDeckFilter').value, filter=$('userCollectionCardFilter').value;
  let decks=(record.decks||[]).filter(d=>!deckId||d.site_deck_id===deckId);
  let rows=[];
  for(const deck of decks){for(const card of (deck.cards||[])){
    if(filter==='owned'&&!card.owned)continue;
    if(filter==='missing'&&card.owned)continue;
    if(filter==='duplicates'&&(!card.owned||Number(card.quantity||0)<=1))continue;
    rows.push({deck:deck.name,index:card.index||0,name:card.name||'Unbekannte Karte',rarity:card.rarity||'Unbekannt',owned:!!card.owned,quantity:card.quantity||0,extraCopies:Math.max(0,Number(card.quantity||0)-1)});
  }}
  $('userCollectionResultCount').textContent=fmt(rows.length)+' Kartenplätze angezeigt';
  $('userCollectionRows').innerHTML=rows.length?rows.map(c=>`<tr><td>${esc(c.deck)}</td><td>${fmt(c.index)}</td><td><b>${esc(c.name)}</b></td><td>${esc(c.rarity)}</td><td class="${c.owned?'collection-owned':'collection-missing'}">${c.owned?'BESITZT':'FEHLT'}</td><td>${c.owned?'× '+fmt(c.quantity):'–'}</td><td>${c.extraCopies?`<span class="badge new">+${fmt(c.extraCopies)} abgebbar</span>`:'–'}</td></tr>`).join(''):'<tr><td colspan="7">Keine Karten für diesen Filter gefunden.</td></tr>';
}
function closeUserCollection(){$('userCollectionPanel').classList.add('hidden');activeCollectionUid='';userCollectionRecord=null;}
async function rescanUserCollection(){
  if(!activeCollectionUid)return;
  try{const r=await api('/api/users/collection/scan?uid='+encodeURIComponent(activeCollectionUid),{method:'POST'});$('userCollectionStatus').textContent=r.message||'Prüfung vorgemerkt.';setTimeout(()=>showUserCollection(activeCollectionUid),1200);}
  catch(e){alert('Sammlungsprüfung konnte nicht vorgemerkt werden: '+e.message);}
}

async function refreshUserScraper(){
  try{
    const s=await api('/api/users/status');
    $('userStatFound').textContent=fmt(s.found_count);
    $('userStatTarget').textContent=fmt(s.target);
    $('userStatNew').textContent=fmt(s.new_count);
    $('userStatProgress').textContent=(s.progress||0).toLocaleString('de-DE')+'%';
    $('userProgressBar').style.width=Math.max(0,Math.min(100,s.progress||0))+'%';
    $('userRunProgress').style.width=Math.max(0,Math.min(100,s.progress||0))+'%';
    $('userStatusDot').className='dot '+(s.is_scraping?'live':(s.error?'err':''));
    $('userStatusLabel').textContent=s.is_scraping?'Scraper läuft':'Scraper gestoppt';
    $('userStatusText').textContent=s.is_scraping?'Der User-Finder sucht in den von dir ausgewählten Quellen nach weiteren Profilen.':(s.error?'Letzter Fehler: '+s.error:'Der User-Scraper ist aktuell nicht aktiv.');
    $('userStartBtn').disabled=!!s.is_scraping;
    $('userStopBtn').disabled=!s.is_scraping;
    $('userScraperError').textContent=s.error||(!s.playwright_available?'Playwright fehlt. Installiere die Pakete aus requirements.txt.':'');
    const collectionUpdate=(s.collections&&s.collections.updated_at)||'';
    const usersChanged=s.found_count!==userLastCount;
    const collectionsChanged=collectionUpdate!==userLastCollectionUpdate;
    if(usersChanged){userLastCount=s.found_count;}
    if(collectionsChanged){userLastCollectionUpdate=collectionUpdate;}
    if((usersChanged||collectionsChanged)&&!$('usersView').classList.contains('hidden'))loadScrapedUsers(userPage);
    if(collectionsChanged&&activeCollectionUid&&!$('userCollectionPanel').classList.contains('hidden')){
      const active=activeCollectionUid;
      try{
        const latest=await api('/api/users/collection?uid='+encodeURIComponent(active));
        if(latest.item&&latest.item.last_checked!==userCollectionRecord?.last_checked)showUserCollection(active);
      }catch(_){}
    }
    const d=s.details;
    const cs=s.collections||{};
    const col=s.collection_scraper||{};
    $('collectionScraperDot').className='dot '+(col.is_running?'live':(col.last_error?'err':''));
    $('collectionScraperLabel').textContent=col.is_running?'Sammlungs-Scraper läuft':'Sammlungs-Scraper gestoppt';
    $('collectionStartBtn').disabled=!!col.is_running;
    $('collectionStopBtn').disabled=!col.is_running;
    $('collectionScraperText').textContent=col.is_running?(col.current_profile?`Prüft gerade ${col.current_profile} …`:('Wartet auf fällige Profile · '+fmt(col.queue_size)+' in Warteschlange')):(col.last_error?'Letzter Fehler: '+col.last_error:(col.message||'Sammlungs-Scraper ist gestoppt.'));
    const collectionProgress=col.current_deck_total?Math.round((col.current_deck_index||0)/Math.max(1,col.current_deck_total)*100):0;
    $('collectionScraperProgress').style.width=collectionProgress+'%';
    $('collectionScraperDetails').textContent=`Gespeicherte Sammlungen: ${fmt(cs.profiles_scanned)} · Vollständig: ${fmt(cs.profiles_complete)} · Teilweise: ${fmt(cs.profiles_partial)} · Decks geprüft: ${fmt(cs.decks_scanned)} · Besessene Plätze: ${fmt(cs.owned_card_slots)} · Fehlende Plätze: ${fmt(cs.missing_card_slots)} · erkannte Extra-Kopien: ${fmt(cs.duplicate_copies||0)} · Warteschlange: ${fmt(col.queue_size)} · Abrufe: ${fmt(col.requests)} · Aktuelles Deck: ${col.current_deck||'–'} · ${col.message||''}`;
    if(d){
      $('userCrawlerDetails').textContent=`Abrufe: ${fmt(d.requests)} · Profile geprüft: ${fmt(d.profiles_crawled)} · Namens-Warteschlange: ${fmt(d.queue_names)} · Profil-Crawl: ${d.profile_crawl?'aktiv':'beendet'} · Drosselung: x${d.slowdown} · Modus: ${d.idle?'Ruhemodus':'aktiv'}`;
      $('userSources').innerHTML=(d.sources||[]).map(x=>`<div class="user-source"><div class="user-source-top"><b>${esc(x.url.replace('https://dropdex.de',''))}</b><span class="badge ${x.disabled?'partial':(x.mode==='Browser-Fallback'?'Rare':'new')}">${x.disabled?'Deaktiviert':esc(x.mode)}</span></div><small>${fmt(x.runs)} Abrufe · ${fmt(x.ids)} Profil-IDs · ${fmt(x.new)} neue User</small></div>`).join('');
    }else{
      $('userCrawlerDetails').textContent='Noch keine Scraper-Statistik verfügbar.';
      $('userSources').innerHTML='';
    }
  }catch(e){$('userStatusText').textContent='User-Scraper-Status nicht erreichbar.';}
}
async function startUserScraper(){
  $('userStatusText').textContent='Start wird ausgelöst …';$('userStartBtn').disabled=true;$('userStatusLabel').textContent='Startet …';$('userStatusDot').className='dot live';
  try{const r=await api('/api/users/start',{method:'POST'});$('userStatusText').textContent=r.message||'User-Finder gestartet.';window.setTimeout(()=>{if(!$('usersView').classList.contains('hidden'))refreshUserScraper();},700);}
  catch(e){$('userStatusText').textContent='Start fehlgeschlagen: '+e.message;$('userStartBtn').disabled=false;$('userStatusDot').className='dot err';}
}
async function stopUserScraper(){
  $('userStatusText').textContent='Stop wird gesendet …';
  try{const r=await api('/api/users/stop',{method:'POST'});$('userStatusText').textContent=r.message||'Stop angefordert.';window.setTimeout(()=>{if(!$('usersView').classList.contains('hidden'))refreshUserScraper();},700);}
  catch(e){alert('Stop konnte nicht ausgelöst werden: '+e.message);}
}
async function startCollectionScraper(){
  $('collectionScraperText').textContent='Sammlungs-Finder startet …';$('collectionStartBtn').disabled=true;$('collectionScraperLabel').textContent='Startet …';$('collectionScraperDot').className='dot live';
  try{const r=await api('/api/collections/start',{method:'POST'});$('collectionScraperText').textContent=r.message||'Sammlungs-Finder gestartet.';window.setTimeout(()=>{if(!$('usersView').classList.contains('hidden'))refreshUserScraper();},700);}
  catch(e){$('collectionScraperText').textContent='Start fehlgeschlagen: '+e.message;$('collectionStartBtn').disabled=false;$('collectionScraperDot').className='dot err';}
}
async function stopCollectionScraper(){
  $('collectionScraperText').textContent='Stop wird gesendet …';
  try{const r=await api('/api/collections/stop',{method:'POST'});$('collectionScraperText').textContent=r.message||'Stop angefordert.';window.setTimeout(()=>{if(!$('usersView').classList.contains('hidden'))refreshUserScraper();},700);}
  catch(e){alert('Sammlungs-Scraper konnte nicht gestoppt werden: '+e.message);}
}
async function queueAllCollections(){
  if(!confirm('Alle bekannten Dropdex-Profile zur erneuten Sammlungsprüfung vormerken?'))return;
  try{const r=await api('/api/collections/scan-all',{method:'POST'});$('collectionScraperText').textContent=r.message||'Alle Sammlungen vorgemerkt.';await refreshUserScraper();}
  catch(e){alert('Sammlungen konnten nicht vorgemerkt werden: '+e.message);}
}
function downloadUserCsv(){location.href='/api/users/export.csv';}
function downloadNewUserCsv(){location.href='/api/users/new/export.csv';}
// User-/Sammlungsstatus nur nachladen, wenn der User-Bereich sichtbar ist.
let userStatusPollBusy=false;
setInterval(async()=>{if(userStatusPollBusy||document.visibilityState==='hidden'||$('usersView').classList.contains('hidden'))return;userStatusPollBusy=true;try{await refreshUserScraper();if(!$('usersView').classList.contains('hidden'))await loadNewUsers();}finally{userStatusPollBusy=false;}},12000);

// Tausch-Finder: vergleicht ausschließlich bereits gespeicherte öffentliche Sammlungen.
let tradeProfilesCache=[];
let lastTradeResult=null;
const renderTradeResultsV44=renderTradeResults;
renderTradeResults=function(data){
  renderTradeResultsV44(data);
  const box=$("tradeBundleList");
  if(!box)return;
  const bundles=data.bundle_suggestions||[];
  box.innerHTML=bundles.length?bundles.map(b=>`<div class="community-item"><div class="community-item-main"><b>${fmt(b.count)} × ${esc(b.rarity_label)} gegen ${fmt(b.count)} × ${esc(b.rarity_label)}</b><small>A gibt: ${b.a_gives.map(c=>esc(c.name)).join(', ')}<br>B gibt: ${b.b_gives.map(c=>esc(c.name)).join(', ')}</small></div><span class="badge new">${fmt(b.count)} : ${fmt(b.count)}</span></div>`).join(''):'<div class="sub">Mindestens zwei direkte Tauschpaare derselben Seltenheit werden für ein Paket benötigt.</div>';
};
function tradeStatusText(status){
  const map={complete:'Vollständig',partial:'Teilweise',stale:'Veraltet / Teilweise',pending:'Noch nicht geprüft',unavailable:'Nicht öffentlich',error:'Fehler'};
  return map[status]||status||'Unbekannt';
}
let defaultCommunityProfileUid='';
function renderTradeProfileOptions(side, selectedUid){
  const select=$('tradeProfile'+side), search=$('tradeProfile'+side+'Search');
  if(!select)return [];
  const query=(search?.value||'').trim().toLocaleLowerCase('de-DE');
  const matches=tradeProfilesCache.filter(p=>!query||String(p.username||'').toLocaleLowerCase('de-DE').includes(query)||String(p.uid||'').toLocaleLowerCase('de-DE').includes(query));
  select.innerHTML='<option value="">'+(query?'Treffer auswählen …':'Profil auswählen …')+'</option>'+matches.map(p=>`<option value="${esc(p.uid)}">${esc(p.username)} · ${esc(tradeStatusText(p.collection_status))}</option>`).join('');
  if(matches.some(p=>p.uid===selectedUid))select.value=selectedUid;
  return matches;
}
function tradeProfileSelected(side){
  const select=$('tradeProfile'+side);
  const p=tradeProfilesCache.find(x=>x.uid===select?.value);
  const hint=$('tradeProfile'+side+'SearchInfo');
  if(hint)hint.textContent=p?`Ausgewählt: ${p.username}`:'Du kannst den Namen direkt eintippen oder unten ein Profil auswählen.';
  clearTradeResults();
}
function filterTradeProfiles(side){
  const search=$('tradeProfile'+side+'Search'),select=$('tradeProfile'+side),hint=$('tradeProfile'+side+'SearchInfo');
  const query=(search?.value||'').trim().toLocaleLowerCase('de-DE');
  const previous=select?.value||'';
  const matches=renderTradeProfileOptions(side,previous);
  const exact=tradeProfilesCache.find(p=>String(p.username||'').toLocaleLowerCase('de-DE')===query||String(p.uid||'').toLocaleLowerCase('de-DE')===query);
  if(exact){select.value=exact.uid; if(hint)hint.textContent=`Profil erkannt: ${exact.username} · ${tradeStatusText(exact.collection_status)}`;}
  else if(!query){if(hint)hint.textContent='Du kannst den Namen direkt eintippen oder unten ein Profil auswählen.';}
  else if(matches.length){if(hint)hint.textContent=`${fmt(matches.length)} Treffer. Wähle das gewünschte Profil in der Liste darunter${matches.length===1?' aus':' aus'}.`;}
  else if(hint){hint.textContent='Kein Profil mit diesem Namen oder dieser Profil-ID gefunden.';}
  if((select?.value||'')!==previous)clearTradeResults();
}
function selectTopTradeProfile(side){
  const search=$('tradeProfile'+side+'Search'),select=$('tradeProfile'+side),hint=$('tradeProfile'+side+'SearchInfo');
  const query=(search?.value||'').trim().toLocaleLowerCase('de-DE');
  if(!query)return;
  const matches=tradeProfilesCache.filter(p=>String(p.username||'').toLocaleLowerCase('de-DE').includes(query)||String(p.uid||'').toLocaleLowerCase('de-DE').includes(query));
  const exact=tradeProfilesCache.find(p=>String(p.username||'').toLocaleLowerCase('de-DE')===query||String(p.uid||'').toLocaleLowerCase('de-DE')===query);
  const chosen=exact||(matches.length===1?matches[0]:null);
  if(!chosen){if(hint)hint.textContent=matches.length?`${fmt(matches.length)} Treffer – bitte das richtige Profil unten auswählen.`:'Kein passendes Profil gefunden.';return;}
  const old=select.value;
  renderTradeProfileOptions(side,chosen.uid);select.value=chosen.uid;search.value=chosen.username;
  if(hint)hint.textContent=`Ausgewählt: ${chosen.username}`;
  if(old!==chosen.uid)clearTradeResults();else updateTradeProfileInfo();
}
async function loadTradeProfiles(forceDefaultA=false){
  const keepA=$('tradeProfileA').value, keepB=$('tradeProfileB').value;
  try{
    const [data, settingsData]=await Promise.all([api('/api/trade/profiles'),api('/api/community/settings')]);
    tradeProfilesCache=data.items||[];
    defaultCommunityProfileUid=settingsData.settings?.my_profile_uid||'';
    const savedOwn=tradeProfilesCache.some(p=>p.uid===defaultCommunityProfileUid)?defaultCommunityProfileUid:'';
    let selectedA='';
    if(!forceDefaultA && tradeProfilesCache.some(p=>p.uid===keepA))selectedA=keepA;
    else if(savedOwn)selectedA=savedOwn;
    else if(tradeProfilesCache.length)selectedA=tradeProfilesCache[0].uid;
    let selectedB='';
    if(tradeProfilesCache.some(p=>p.uid===keepB) && keepB!==selectedA)selectedB=keepB;
    else {const second=tradeProfilesCache.find(p=>p.uid!==selectedA);selectedB=second?second.uid:'';}
    $('tradeProfileASearch').value='';
    $('tradeProfileBSearch').value='';
    renderTradeProfileOptions('A',selectedA);
    renderTradeProfileOptions('B',selectedB);
    const ownName=settingsData.settings?.my_profile_username;
    const label=document.querySelector('label[for="tradeProfileA"]');
    if(label)label.textContent=savedOwn?'Profil A – Mein Profil (gibt Dubletten ab)':'Profil A – Vergleichsprofil';
    $('tradeProfileASearchInfo').textContent=selectedA?'Ausgewählt: '+(tradeProfilesCache.find(p=>p.uid===selectedA)?.username||''):'Namen eingeben oder Profil auswählen.';
    $('tradeProfileBSearchInfo').textContent=selectedB?'Ausgewählt: '+(tradeProfilesCache.find(p=>p.uid===selectedB)?.username||''):'Namen eingeben oder Profil auswählen.';
    $('tradeMessage').textContent=`${fmt(data.total)} Profile verfügbar.`+(savedOwn?` Dein Standardprofil ist ${ownName||'hinterlegt'} und wird als Profil A verwendet.`:' Hinterlege unter „Mein Profil“ dein eigenes Profil, damit es automatisch als A eingesetzt wird.');
    updateTradeProfileInfo();
  }catch(e){$('tradeMessage').textContent='Profile konnten nicht geladen werden: '+e.message;}
}
function updateTradeProfileInfo(){
  for(const [side,id] of [['A','tradeProfileA'],['B','tradeProfileB']]){
    const uid=$(id).value, p=tradeProfilesCache.find(x=>x.uid===uid);
    $('tradeProfile'+side+'Info').textContent=p?`${tradeStatusText(p.collection_status)} · Eigene Decks laut Dropdex: ${p.dropdex_decks_reported===null||p.dropdex_decks_reported===undefined?(p.dropdex_profile_url?'Profilzahl nicht lesbar':'kein öffentliches Streamer-Profil'):fmt(p.dropdex_decks_reported)} · Sammlungsdecks geprüft: ${fmt(p.decks_scanned)} / ${fmt(p.decks_found)} · ${fmt(p.duplicate_copies||0)} Dubletten · ${fmt(p.unknown_card_slots||0)} unbekannte Plätze · ${p.last_checked?'geprüft '+new Date(p.last_checked).toLocaleString('de-DE'):'noch keine Prüfung'}`:'Bitte ein Profil auswählen.';
  }
}
function clearTradeResults(){
  $('tradeResults').classList.add('hidden');lastTradeResult=null;updateTradeProfileInfo();
  $('tradeMessage').textContent='Auswahl geändert. Starte den Vergleich erneut.';
}
function tradeCardThumb(card){
  return card.image_url?`<img loading="lazy" src="${esc(card.image_url)}" alt="${esc(card.name)}" onerror="this.outerHTML='<span class=ph>🎴</span>'">`:'<span class="ph">🎴</span>';
}
function tradeCardSide(card, ownerLabel, giveLabel){
  return `<div class="trade-card-mini">${tradeCardThumb(card)}<div><div class="trade-card-title">${esc(card.name)}</div><div class="trade-card-sub">${esc(card.rarity_label||card.rarity)} · ${esc(card.deck)} #${fmt(card.index)}<br>${esc(ownerLabel)} besitzt ×${fmt(card.offerer_count||card.quantity)} · ${fmt(card.available_copies||0)} abgebbar</div></div></div>`;
}
function tradeOpenItem(card, owner){
  return `<div class="trade-open-item"><div class="trade-card-mini">${tradeCardThumb(card)}<div><div class="trade-card-title">${esc(card.name)}</div><div class="trade-card-sub">${esc(card.rarity_label||card.rarity)} · ${esc(card.deck)} #${fmt(card.index)}<br>${esc(owner)}: ×${fmt(card.offerer_count||card.quantity)} (davon ${fmt(card.available_copies||0)} Dublette${(card.available_copies||0)===1?'':'n'})</div></div></div></div>`;
}
function renderTradeResults(data){
  lastTradeResult=data;
  $('tradeResults').classList.remove('hidden');
  $('tradeDirectCount').textContent=fmt(data.counts.direct_trades);
  $('tradeACanGive').textContent=fmt(data.counts.a_can_give);
  $('tradeBCanGive').textContent=fmt(data.counts.b_can_give);
  $('tradeCommonCount').textContent=fmt(data.counts.common_cards);
  $('tradeACanGiveLabel').textContent=data.profiles.a.username+' kann geben';
  $('tradeBCanGiveLabel').textContent=data.profiles.b.username+' kann geben';
  $('tradeOpenATitle').textContent='Offene Angebote von '+data.profiles.a.username;
  $('tradeOpenBTitle').textContent='Offene Angebote von '+data.profiles.b.username;
  $('tradeDirectBadge').textContent=fmt(data.counts.direct_trades)+' Paare';
  const dup=data.duplicates||{a:{duplicate_copies:0,duplicate_slots:0},b:{duplicate_copies:0,duplicate_slots:0}};
  $('tradeDupALabel').textContent=data.profiles.a.username+' – zusätzliche Kopien';
  $('tradeDupBLabel').textContent=data.profiles.b.username+' – zusätzliche Kopien';
  $('tradeDupA').textContent=fmt(dup.a.duplicate_copies||0);
  $('tradeDupB').textContent=fmt(dup.b.duplicate_copies||0);
  $('tradeDupSlots').textContent=fmt(dup.a.duplicate_slots||0)+' / '+fmt(dup.b.duplicate_slots||0);
  $('tradeUsablePairs').textContent=fmt(data.counts.direct_trades);
  $('tradeStatusDot').className='dot '+(data.collection_status==='complete'?'live':'');
  $('tradeStatusLabel').textContent=data.collection_status==='complete'?'Vergleich vollständig':'Vergleich mit Einschränkungen';
  $('tradeWarnings').innerHTML=(data.warnings||[]).length?'<div class="trade-warnings">'+data.warnings.map(esc).join('<br>')+'</div>':'';
  $('tradeDirectList').innerHTML=data.direct_matches.length?data.direct_matches.map((m,i)=>`<div class="trade-match-row"><div>${tradeCardSide(m.a_gives,data.profiles.a.username,'Gibt')}</div><div class="trade-swap-arrow">⇄</div><div>${tradeCardSide(m.b_gives,data.profiles.b.username,'Gibt')}</div><div class="trade-card-sub" style="grid-column:1/-1">Tausch ${i+1} · <span class="badge ${esc(m.rarity.toLowerCase())}">${esc(m.rarity_label)}</span> · exakt 1 Karte gegen 1 Karte · identische Seltenheit · beide erhalten eine bisher fehlende Karte.</div></div>`).join(''):'<div class="empty"><strong>Kein direktes Tauschpaar gefunden</strong>Es gibt aktuell keine gegenseitigen Dubletten-/Fehlkarten-Kombinationen derselben Seltenheit.</div>';
  $('tradeRarityRows').innerHTML=(data.rarity_summary||[]).length?data.rarity_summary.map(r=>`<tr><td><b>${esc(r.label)}</b></td><td>${fmt(r.a_can_give)}</td><td>${fmt(r.b_can_give)}</td><td><b>${fmt(r.direct_trades)}</b></td></tr>`).join(''):'<tr><td colspan="4">Keine passenden Dubletten gefunden.</td></tr>';
  $('tradeOpenA').innerHTML=data.open_a.length?data.open_a.map(c=>tradeOpenItem(c,data.profiles.a.username)).join(''):'<div class="sub">Keine offenen Angebote.</div>';
  $('tradeOpenB').innerHTML=data.open_b.length?data.open_b.map(c=>tradeOpenItem(c,data.profiles.b.username)).join(''):'<div class="sub">Keine offenen Angebote.</div>';
  $('tradeMessage').textContent=`Vergleich ${data.profiles.a.username} ⇄ ${data.profiles.b.username}: ${fmt(data.counts.common_cards)} gemeinsam bekannte Kartenplätze, ${fmt(data.counts.direct_trades)} direkte 1:1-Tausche. Erkannt: ${fmt(dup.a.duplicate_copies||0)} / ${fmt(dup.b.duplicate_copies||0)} zusätzliche Kopien · ${fmt(data.counts.ownership_unknown_slots||0)} unbekannte Plätze ausgeschlossen.`;
  applyTradeDisplayMode();
}
function applyTradeDisplayMode(){
  const strict=$('tradeStrictOneToOne')?.checked!==false;
  $('tradeBundlePanel')?.classList.toggle('hidden',strict);
  $('tradeOpenPanels')?.classList.toggle('hidden',strict);
}
async function runTradeCompare(){
  const a=$('tradeProfileA').value,b=$('tradeProfileB').value;
  if(!a||!b){alert('Bitte zwei Profile auswählen.');return;}
  if(a===b){alert('Bitte zwei unterschiedliche Profile auswählen.');return;}
  $('tradeCompareBtn').disabled=true;$('tradeCompareBtn').textContent='⏳ Vergleiche …';
  $('tradeStatusDot').className='dot live';$('tradeStatusLabel').textContent='Vergleich läuft';
  try{
    const data=await api('/api/trade/compare?'+new URLSearchParams({a,b}));
    if(!data.ready){
      $('tradeResults').classList.add('hidden');
      const missing=data.scan_required||[a,b];
      $('tradeMessage').textContent=data.message||'Sammlungen fehlen noch.';
      $('tradeStatusDot').className='dot err';$('tradeStatusLabel').textContent='Sammlung fehlt';
      return;
    }
    renderTradeResults(data);
  }catch(e){$('tradeMessage').textContent='Vergleich fehlgeschlagen: '+e.message;$('tradeStatusDot').className='dot err';$('tradeStatusLabel').textContent='Fehler';}
  finally{$('tradeCompareBtn').disabled=false;$('tradeCompareBtn').textContent='🔍 Profile vergleichen';}
}
async function refreshTradeCollections(){
  const ids=[$('tradeProfileA').value,$('tradeProfileB').value].filter(Boolean);
  if(ids.length!==2||ids[0]===ids[1]){alert('Bitte zwei unterschiedliche Profile auswählen.');return;}
  $('tradeMessage').textContent='Beide Profil-Sammlungen werden zur erneuten Prüfung vorgemerkt …';
  const results=[];
  for(const uid of ids){
    try{const r=await api('/api/users/collection/scan?uid='+encodeURIComponent(uid),{method:'POST'});results.push(r.message||'Prüfung vorgemerkt.');}
    catch(e){results.push(e.message);}
  }
  $('tradeMessage').textContent=results.join(' · ')+' Sobald beide Sammlungen aktualisiert wurden, den Vergleich starten.';
  setTimeout(loadTradeProfiles,800);
}
"""
    html = html.replace('</script></body></html>', extra_js + '</script></body></html>', 1)
    html = html.replace("Version 6.2.1 Desktop", f"Version {APP_VERSION}")
    return html



# ---------------------------------------------------------------------------
# Dropdex Community V2: Wunschlisten, Tauschbörse, Watchlist, Gruppenvergleich,
# Admin, Monitoring, Support und geprüfte lokale Backups.
# ---------------------------------------------------------------------------
COMMUNITY_FILE = DATA_DIR / "dropdex_community.json"
SEARCH_INDEX_FILE = DATA_DIR / "dropdex_search_index.sqlite3"
SUPPORT_TICKETS_FILE = DATA_DIR / "dropdex_support_tickets.json"
BACKUP_DIR = DATA_DIR / "backups"
COMMUNITY_LOCK = threading.RLock()
INDEX_REBUILD_LOCK = threading.RLock()
INDEX_REBUILD_TIMER: threading.Timer | None = None
COMMUNITY_DATA: dict[str, Any] = {
    "version": 2,
    "wishlists": {},
    "watchlist": [],
    "watchlist_changes": [],
    "offers": [],
    "saved_offers": [],
    "trade_plans": [],
    "user_admin": {},
    "collection_history": {},
    "alerts": [],
    "alert_events": [],
    "trade_history": [],
    "partner_profiles": {},
    "settings": {"my_profile_uid": ""},
}
SUPPORT_LOCK = threading.RLock()
SUPPORT_TICKETS: list[dict[str, Any]] = []


def _atomic_json_write(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)


def load_community_data() -> None:
    global COMMUNITY_DATA, SUPPORT_TICKETS
    with COMMUNITY_LOCK:
        if COMMUNITY_FILE.exists():
            try:
                loaded = json.loads(COMMUNITY_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    COMMUNITY_DATA = {
                        "version": 2,
                        "wishlists": loaded.get("wishlists") if isinstance(loaded.get("wishlists"), dict) else {},
                        "watchlist": loaded.get("watchlist") if isinstance(loaded.get("watchlist"), list) else [],
                        "watchlist_changes": loaded.get("watchlist_changes") if isinstance(loaded.get("watchlist_changes"), list) else [],
                        "offers": loaded.get("offers") if isinstance(loaded.get("offers"), list) else [],
                        "saved_offers": loaded.get("saved_offers") if isinstance(loaded.get("saved_offers"), list) else [],
                        "trade_plans": loaded.get("trade_plans") if isinstance(loaded.get("trade_plans"), list) else [],
                        "user_admin": loaded.get("user_admin") if isinstance(loaded.get("user_admin"), dict) else {},
                        "collection_history": loaded.get("collection_history") if isinstance(loaded.get("collection_history"), dict) else {},
                        "alerts": loaded.get("alerts") if isinstance(loaded.get("alerts"), list) else [],
                        "alert_events": loaded.get("alert_events") if isinstance(loaded.get("alert_events"), list) else [],
                        "trade_history": loaded.get("trade_history") if isinstance(loaded.get("trade_history"), list) else [],
                        "partner_profiles": loaded.get("partner_profiles") if isinstance(loaded.get("partner_profiles"), dict) else {},
                        "settings": loaded.get("settings") if isinstance(loaded.get("settings"), dict) else {"my_profile_uid": ""},
                    }
                    # Ältere Tauschpläne erscheinen einmalig mit ihrem zuletzt gespeicherten Stand
                    # in der Historie. Bereits vorhandene Historieneinträge bleiben unverändert.
                    history_plan_ids = {clean_text(x.get("plan_id")) for x in COMMUNITY_DATA["trade_history"] if isinstance(x, dict)}
                    migrated_history = False
                    for old_plan in COMMUNITY_DATA.get("trade_plans", []):
                        if isinstance(old_plan, dict) and clean_text(old_plan.get("id")) not in history_plan_ids:
                            _append_trade_history_event_locked(old_plan, clean_text(old_plan.get("status")) or "planned", imported=True)
                            migrated_history = True
                    COMMUNITY_DATA["version"] = 3
                    if migrated_history:
                        _atomic_json_write(COMMUNITY_FILE, COMMUNITY_DATA)
            except Exception:
                logging.exception("Community-Daten konnten nicht geladen werden")
        if SUPPORT_TICKETS_FILE.exists():
            try:
                loaded_tickets = json.loads(SUPPORT_TICKETS_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded_tickets, list):
                    SUPPORT_TICKETS = [x for x in loaded_tickets if isinstance(x, dict)][-500:]
            except Exception:
                logging.exception("Support-Tickets konnten nicht geladen werden")


def save_community_data() -> None:
    with COMMUNITY_LOCK:
        _atomic_json_write(COMMUNITY_FILE, COMMUNITY_DATA)


def _valid_uid(uid: str) -> bool:
    return bool(re.fullmatch(USER_ID_PATTERN, str(uid or ""), re.I))


def _known_user_map() -> dict[str, str]:
    with USER_LOCK:
        users = dict(USER_STATE.get("found_users", {}))
    with USER_COLLECTION_LOCK:
        for uid, record in USER_COLLECTION_DATA.get("users", {}).items():
            if isinstance(record, dict):
                users.setdefault(uid, clean_text(record.get("username")) or uid)
    return users


def _collection_catalog(uid: str) -> dict[str, dict[str, Any]]:
    record = get_user_collection_record(uid) or {}
    return _trade_inventory(record)


def _community_card_catalog(uid: str) -> list[dict[str, Any]]:
    """Ein Kartenplatz pro Sammlung mit sicherem Besitzstatus für Wunschliste und Handel."""
    record = get_user_collection_record(uid) or {}
    result = []
    for key, card in _trade_inventory(record).items():
        item = dict(card)
        item["card_key"] = key
        result.append(item)
    return sorted(result, key=lambda c: (
        TRADE_RARITY_ORDER.get(c["rarity"], 99), clean_text(c.get("deck")).casefold(),
        safe_int(c.get("index")), clean_text(c.get("name")).casefold()
    ))

def community_wishlist(uid: str) -> dict[str, Any]:
    if not _valid_uid(uid):
        return {"ok": False, "error": "Ungültige Profil-ID."}
    catalog = _community_card_catalog(uid)
    by_key = {card["card_key"]: card for card in catalog}
    users = _known_user_map()
    with COMMUNITY_LOCK:
        keys = list(COMMUNITY_DATA["wishlists"].get(uid, []))
    items = []
    for key in keys:
        card = by_key.get(key)
        if card:
            items.append(card)
        else:
            items.append({"card_key": key, "name": "Karte nicht mehr im letzten Scan enthalten", "rarity_label": "Unbekannt", "deck": "–", "owned": False, "quantity": 0, "stale": True})
    candidates = [card for card in catalog if card.get("ownership_status") == "missing" and card["rarity"] != "UNKNOWN"]
    return {
        "ok": True,
        "uid": uid,
        "username": users.get(uid, uid),
        "status": (get_user_collection_record(uid) or {}).get("status", "pending"),
        "items": items,
        "candidates": candidates,
        "total": len(items),
    }


def wishlist_add(uid: str, card_key: str) -> tuple[bool, str]:
    if not _valid_uid(uid) or not card_key or len(card_key) > 500:
        return False, "Ungültiges Profil oder Kartenplatz."
    catalog = {card["card_key"]: card for card in _community_card_catalog(uid)}
    card = catalog.get(card_key)
    if not card:
        return False, "Karte wurde in der gespeicherten Sammlung dieses Profils nicht gefunden."
    if card.get("ownership_status") == "owned":
        return False, "Die Karte ist bereits als vorhanden gespeichert und muss nicht auf die Wunschliste."
    if card.get("ownership_status") != "missing":
        return False, "Der Besitzstatus ist noch unbekannt. Bitte die Sammlung erneut prüfen, bevor die Karte auf die Wunschliste kommt."
    if card["rarity"] == "UNKNOWN":
        return False, "Die Seltenheit ist unbekannt. Bitte erst die Sammlung aktualisieren."
    with COMMUNITY_LOCK:
        keys = COMMUNITY_DATA["wishlists"].setdefault(uid, [])
        if card_key not in keys:
            keys.append(card_key)
        else:
            return False, "Diese Karte steht bereits auf der Wunschliste."
    save_community_data()
    return True, f"{card['name']} wurde zur Wunschliste hinzugefügt."


def wishlist_remove(uid: str, card_key: str) -> tuple[bool, str]:
    if not _valid_uid(uid):
        return False, "Ungültige Profil-ID."
    with COMMUNITY_LOCK:
        keys = COMMUNITY_DATA["wishlists"].setdefault(uid, [])
        if card_key not in keys:
            return False, "Eintrag wurde nicht gefunden."
        keys.remove(card_key)
    save_community_data()
    return True, "Karte wurde von der Wunschliste entfernt."


def record_watchlist_collection_changes(uid: str, previous: dict[str, Any], current: dict[str, Any]) -> None:
    """Speichert nachvollziehbare Besitzänderungen nur für Profile auf der Watchlist."""
    with COMMUNITY_LOCK:
        if uid not in COMMUNITY_DATA.get("watchlist", []):
            return
    old_inventory = _trade_inventory(previous)
    new_inventory = _trade_inventory(current)
    gained = []
    no_longer_owned = []
    previous_decks = {clean_text(d.get("site_deck_id")): clean_text(d.get("name")) for d in previous.get("decks", []) if isinstance(d, dict) and d.get("site_deck_id")}
    current_decks = {clean_text(d.get("site_deck_id")): clean_text(d.get("name")) for d in current.get("decks", []) if isinstance(d, dict) and d.get("site_deck_id")}
    decks_added = [{"site_deck_id": key, "name": name} for key, name in current_decks.items() if key not in previous_decks]
    decks_removed = [{"site_deck_id": key, "name": name} for key, name in previous_decks.items() if key not in current_decks]
    for key in set(old_inventory) | set(new_inventory):
        before = old_inventory.get(key, {})
        after = new_inventory.get(key, {})
        old_owned = bool(before.get("owned"))
        new_owned = bool(after.get("owned"))
        card = after or before
        if new_owned and not old_owned:
            gained.append({"card_key": key, "name": card.get("name"), "rarity": card.get("rarity_label")})
        elif old_owned and not new_owned:
            no_longer_owned.append({"card_key": key, "name": card.get("name"), "rarity": card.get("rarity_label")})
    if not gained and not no_longer_owned and not decks_added and not decks_removed:
        return
    event = {
        "uid": uid, "username": clean_text(current.get("username") or previous.get("username")) or uid,
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "gained": gained[:100], "no_longer_owned": no_longer_owned[:100],
        "decks_added": decks_added[:40], "decks_removed": decks_removed[:40],
    }
    with COMMUNITY_LOCK:
        COMMUNITY_DATA.setdefault("watchlist_changes", []).append(event)
        del COMMUNITY_DATA["watchlist_changes"][:-500]
    save_community_data()


def community_watchlist() -> dict[str, Any]:
    users = _known_user_map()
    with COMMUNITY_LOCK:
        ids = list(COMMUNITY_DATA["watchlist"])
    items = []
    with COMMUNITY_LOCK:
        all_changes = copy.deepcopy(COMMUNITY_DATA.get("watchlist_changes", []))
    for uid in ids:
        record = get_user_collection_record(uid) or {}
        changes = [event for event in all_changes if event.get("uid") == uid][-5:]
        items.append({
            "uid": uid, "username": users.get(uid, clean_text(record.get("username")) or uid),
            "collection_status": record.get("status", "pending"),
            "last_checked": record.get("last_checked"),
            "owned": safe_int(record.get("owned_card_slots")),
            "missing": safe_int(record.get("missing_card_slots")),
            "decks_scanned": safe_int(record.get("decks_scanned")),
            "changes": changes,
        })
    return {"items": items, "total": len(items), "change_count": len(all_changes)}


def watchlist_change(uid: str, add: bool) -> tuple[bool, str]:
    if not _valid_uid(uid):
        return False, "Ungültige Profil-ID."
    if uid not in _known_user_map():
        return False, "Profil ist noch nicht im lokalen User-Archiv."
    with COMMUNITY_LOCK:
        entries = COMMUNITY_DATA["watchlist"]
        if add and uid not in entries:
            entries.append(uid)
        elif not add and uid in entries:
            entries.remove(uid)
        else:
            return False, "Keine Änderung erforderlich."
    save_community_data()
    return True, "Profil zur Watchlist hinzugefügt." if add else "Profil aus der Watchlist entfernt."


def _collection_freshness(record: dict[str, Any] | None, max_age_days: int = 14) -> dict[str, Any]:
    """Liefert eine vorsichtige Aktualitätsbewertung für gespeicherte Sammlungen."""
    record = record if isinstance(record, dict) else {}
    raw = clean_text(record.get("last_checked") or record.get("updated_at") or "")
    if not raw:
        return {"stale": True, "age_days": None, "last_checked": None}
    try:
        checked = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if checked.tzinfo is None:
            checked = checked.astimezone()
        age = max(0, int((datetime.now().astimezone() - checked.astimezone()).total_seconds() // 86400))
        return {"stale": age > max_age_days, "age_days": age, "last_checked": raw}
    except (TypeError, ValueError, OverflowError):
        return {"stale": True, "age_days": None, "last_checked": raw}


def _same_trade_card_type(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Konservativ prüfen, ob zwei Inventarplätze denselben Kartentyp repräsentieren."""
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    if left.get("identity_conflict") or right.get("identity_conflict"):
        return False
    left_sites, right_sites = _trade_site_ids(left), _trade_site_ids(right)
    if left_sites and right_sites:
        return bool(left_sites & right_sites)
    left_assets, right_assets = _trade_asset_ids(left), _trade_asset_ids(right)
    if left_assets and right_assets:
        return bool(left_assets & right_assets)
    left_name = re.sub(r"\s+", " ", clean_text(left.get("name"))).casefold()
    right_name = re.sub(r"\s+", " ", clean_text(right.get("name"))).casefold()
    return bool(left_name and right_name and left_name == right_name
                and normalize_trade_rarity(left.get("rarity")) == normalize_trade_rarity(right.get("rarity")))



def _collection_checked_after(record: dict[str, Any] | None, timestamp: str) -> bool:
    record = record if isinstance(record, dict) else {}
    checked = clean_text(record.get("last_checked"))
    if not checked or not timestamp:
        return False
    try:
        left = datetime.fromisoformat(checked.replace("Z", "+00:00"))
        right = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if left.tzinfo is None:
            left = left.astimezone()
        if right.tzinfo is None:
            right = right.astimezone()
        return left.astimezone() > right.astimezone()
    except (TypeError, ValueError, OverflowError):
        return False


def _trade_plan_reserved_copies(plans: list[dict[str, Any]], uid: str, card_key: str,
                                collection_record: dict[str, Any] | None = None) -> int:
    """Aktive Vormerkungen plus abgeschlossene Tausche bis zum nächsten bestätigten Scan."""
    total = 0
    active = {"planned", "contacted", "agreed"}
    for plan in plans:
        if not isinstance(plan, dict) or plan.get("my_uid") != uid or plan.get("give_card_key") != card_key:
            continue
        status = clean_text(plan.get("status"))
        quantity = max(1, safe_int(plan.get("quantity"), 1))
        if status in active:
            total += quantity
        elif status == "completed" and not _collection_checked_after(collection_record, clean_text(plan.get("updated_at"))):
            # Nach einem abgeschlossenen Tausch bleibt die Kopie als verbraucht reserviert,
            # bis ein neuer Sammlungs-Scan den realen Bestand bestätigt.
            total += quantity
    return total

def _active_trade_plans(plans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    active = {"planned", "contacted", "agreed"}
    return [p for p in plans if isinstance(p, dict) and clean_text(p.get("status")) in active]


def community_offers(search: str = "", rarity: str = "", only_missing: bool = False,
                     saved_only: bool = False, only_mine: bool = False) -> dict[str, Any]:
    """Aktive Angebote plus passende eigene Gegentauschkarten, Merkliste und Aktualität."""
    users = _known_user_map()
    with COMMUNITY_LOCK:
        offers = copy.deepcopy(COMMUNITY_DATA["offers"])
        wishlists = {uid: set(keys) for uid, keys in COMMUNITY_DATA["wishlists"].items()}
        my_uid = clean_text(COMMUNITY_DATA.get("settings", {}).get("my_profile_uid"))
        saved_ids = set(clean_text(x) for x in COMMUNITY_DATA.get("saved_offers", []) if clean_text(x))
        plans = copy.deepcopy(COMMUNITY_DATA.get("trade_plans", []))
    active_plans = _active_trade_plans(plans)
    my_record = get_user_collection_record(my_uid) if my_uid and _valid_uid(my_uid) else {}
    my_freshness = _collection_freshness(my_record)
    my_inventory = _collection_catalog(my_uid) if my_uid and _valid_uid(my_uid) else {}
    my_inventory_values = list(my_inventory.values())
    q = clean_text(search).casefold()
    rarity_key = normalize_trade_rarity(rarity) if rarity else ""
    output = []
    seller_inventory_cache: dict[str, dict[str, dict[str, Any]]] = {}
    seller_freshness_cache: dict[str, dict[str, Any]] = {}
    for offer in offers:
        if offer.get("status") != "open":
            continue
        uid = clean_text(offer.get("uid"))
        if only_mine and uid != my_uid:
            continue
        if saved_only and clean_text(offer.get("id")) not in saved_ids:
            continue
        if uid not in seller_freshness_cache:
            seller_record = get_user_collection_record(uid) if _valid_uid(uid) else {}
            seller_freshness_cache[uid] = _collection_freshness(seller_record)
        if uid not in seller_inventory_cache:
            seller_inventory_cache[uid] = _collection_catalog(uid) if _valid_uid(uid) else {}
        seller_freshness = seller_freshness_cache[uid]
        inventory = seller_inventory_cache[uid]
        card = inventory.get(offer.get("card_key"))
        available_total = safe_int(card.get("available_copies")) if card else 0
        quantity_total = min(safe_int(offer.get("quantity")), available_total)
        reserved_count = sum(1 for plan in active_plans if plan.get("offer_id") == offer.get("id"))
        available = max(0, quantity_total - reserved_count)
        # Eine vorgemerkte Anzeige darf in gespeicherten / eigenen Angeboten sichtbar bleiben,
        # wird aber nicht als frei verfügbar ausgegeben.
        is_reserved = reserved_count > 0
        if quantity_total <= 0:
            continue
        own_card = my_inventory.get(offer.get("card_key")) if my_inventory else None
        missing_for_me = bool(own_card and own_card.get("ownership_status") == "missing" and not own_card.get("identity_conflict"))
        if only_missing and not missing_for_me:
            continue
        card_name = clean_text((card or {}).get("name") or offer.get("card_name"))
        card_rarity = clean_text((card or {}).get("rarity") or offer.get("rarity"))
        card_deck = clean_text((card or {}).get("deck") or offer.get("deck"))
        seller_name = users.get(uid, offer.get("username") or uid)
        haystack = " ".join((card_name, card_rarity, card_deck, seller_name)).casefold()
        if q and q not in haystack:
            continue
        normalized_rarity = normalize_trade_rarity(card_rarity)
        if rarity_key and normalized_rarity != rarity_key:
            continue
        target_profiles = [users.get(target_uid, target_uid) for target_uid, keys in wishlists.items()
                           if target_uid != uid and offer.get("card_key") in keys]
        matching_give_cards = []
        # Gegentauschkarten werden nur angeboten, wenn die Zielkarte im eigenen Profil
        # ausdrücklich fehlt und beide Sammlungen frisch genug für eine belastbare Planung sind.
        if missing_for_me and available > 0 and not my_freshness["stale"] and not seller_freshness["stale"] and normalized_rarity != "UNKNOWN":
            for give_key, give_card in my_inventory.items():
                if give_card.get("ownership_status") != "owned" or safe_int(give_card.get("available_copies")) < 1:
                    continue
                if give_card.get("identity_conflict") or normalize_trade_rarity(give_card.get("rarity")) != normalized_rarity:
                    continue
                if _same_trade_card_type(card or {}, give_card):
                    continue
                reserved_give = _trade_plan_reserved_copies(plans, my_uid, give_key, my_record)
                free_give = max(0, safe_int(give_card.get("available_copies")) - reserved_give)
                if free_give < 1:
                    continue
                matching_give_cards.append({
                    "card_key": give_key, "name": give_card.get("name"),
                    "rarity": give_card.get("rarity"), "rarity_label": give_card.get("rarity_label"),
                    "deck": give_card.get("deck"), "index": give_card.get("index"),
                    "image_url": give_card.get("image_url"), "available_copies": free_give,
                })
            matching_give_cards.sort(key=lambda c: (clean_text(c.get("deck")).casefold(),
                                                     safe_int(c.get("index")),
                                                     clean_text(c.get("name")).casefold()))
        output.append({
            **offer,
            "card_name": card_name or "Unbekannte Karte",
            "rarity": card_rarity,
            "deck": card_deck,
            "image_url": clean_text((card or {}).get("image_url") or offer.get("image_url")),
            "username": seller_name,
            "available_now": available,
            "quantity": quantity_total,
            "reserved_for_me": is_reserved,
            "reserved_count": reserved_count,
            "missing_for_my_profile": missing_for_me,
            "my_profile_username": users.get(my_uid, "") if my_uid else "",
            "my_profile_configured": bool(my_uid),
            "my_collection_stale": bool(my_freshness["stale"]),
            "seller_collection_stale": bool(seller_freshness["stale"]),
            "seller_collection_last_checked": seller_freshness["last_checked"],
            "seller_collection_age_days": seller_freshness["age_days"],
            "matching_give_cards": matching_give_cards,
            "saved": clean_text(offer.get("id")) in saved_ids,
            "is_my_offer": uid == my_uid,
            "matched_wishlist_profiles": target_profiles,
            "wishlist_match_count": len(target_profiles),
        })
    output.sort(key=lambda x: (
        not bool(x.get("missing_for_my_profile")),
        -safe_int(x.get("wishlist_match_count")),
        TRADE_RARITY_ORDER.get(normalize_trade_rarity(x.get("rarity")), 99),
        clean_text(x.get("card_name")).casefold(),
        clean_text(x.get("username")).casefold(),
    ))
    return {
        "items": output, "total": len(output),
        "matched": sum(1 for item in output if item.get("wishlist_match_count")),
        "missing_for_me": sum(1 for item in output if item.get("missing_for_my_profile")),
        "saved_count": len(saved_ids),
        "my_profile_uid": my_uid,
        "my_profile_username": users.get(my_uid, "") if my_uid else "",
        "my_profile_configured": bool(my_uid),
        "my_collection_stale": bool(my_freshness["stale"]),
    }


def save_marketplace_offer(uid: str, offer_id: str, saved: bool = True) -> tuple[bool, str]:
    if not _valid_uid(uid) or not offer_id:
        return False, "Bitte zuerst dein eigenes Profil hinterlegen."
    settings = get_community_settings()
    if settings.get("my_profile_uid") != uid:
        return False, "Angebote können nur mit deinem hinterlegten eigenen Profil gemerkt werden."
    with COMMUNITY_LOCK:
        offer = next((x for x in COMMUNITY_DATA.get("offers", [])
                      if x.get("id") == offer_id and x.get("status") == "open"), None)
        if not offer:
            return False, "Das Angebot ist nicht mehr aktiv."
        saved_ids = COMMUNITY_DATA.setdefault("saved_offers", [])
        if saved and offer_id not in saved_ids:
            saved_ids.append(offer_id)
        elif not saved and offer_id in saved_ids:
            saved_ids.remove(offer_id)
        else:
            return True, "Keine Änderung erforderlich."
    save_community_data()
    return True, "Angebot wurde gemerkt." if saved else "Angebot wurde aus deiner Merkliste entfernt."


def _append_trade_history_event_locked(plan: dict[str, Any], status: str, imported: bool = False) -> None:
    """Hält jeden Statuswechsel eines lokalen Tauschplans dauerhaft nachvollziehbar."""
    plan_id = clean_text(plan.get("id"))
    if not plan_id:
        return
    labels = {
        "planned": "Vorgemerkt", "contacted": "Partner kontaktiert",
        "agreed": "Tausch vereinbart", "completed": "Tausch abgeschlossen",
        "cancelled": "Vormerkung abgebrochen",
    }
    event_id = stable_id("trade-history", plan_id, status)
    history = COMMUNITY_DATA.setdefault("trade_history", [])
    if any(isinstance(x, dict) and x.get("id") == event_id for x in history):
        return
    history.append({
        "id": event_id, "plan_id": plan_id, "offer_id": clean_text(plan.get("offer_id")),
        "my_uid": clean_text(plan.get("my_uid")), "my_username": clean_text(plan.get("my_username")),
        "partner_uid": clean_text(plan.get("partner_uid")), "partner_username": clean_text(plan.get("partner_username")),
        "want_card_key": clean_text(plan.get("want_card_key")), "want_card_name": clean_text(plan.get("want_card_name")),
        "give_card_key": clean_text(plan.get("give_card_key")), "give_card_name": clean_text(plan.get("give_card_name")),
        "rarity": clean_text(plan.get("rarity")), "rarity_label": clean_text(plan.get("rarity_label")),
        "status": status, "status_label": labels.get(status, status),
        "at": clean_text(plan.get("updated_at") or plan.get("created_at")) or now_iso(),
        "imported_from_existing_plan": bool(imported),
    })
    if len(history) > 3000:
        del history[:-3000]


def community_trade_history() -> dict[str, Any]:
    my_uid = clean_text(get_community_settings().get("my_profile_uid"))
    with COMMUNITY_LOCK:
        events = copy.deepcopy(COMMUNITY_DATA.get("trade_history", []))
    items = [x for x in events if isinstance(x, dict) and (not my_uid or x.get("my_uid") == my_uid)]
    items.sort(key=lambda x: clean_text(x.get("at")), reverse=True)
    completed_plan_ids = {x.get("plan_id") for x in items if x.get("status") == "completed"}
    # Die chronologische Speicherreihenfolge ist bei Statuswechseln innerhalb derselben
    # Sekunde zuverlässiger als ein Zeitstempelvergleich mit Sekundenauflösung.
    latest_by_plan: dict[str, dict[str, Any]] = {}
    for item in events:
        if isinstance(item, dict) and (not my_uid or item.get("my_uid") == my_uid):
            plan_id = clean_text(item.get("plan_id"))
            if plan_id:
                latest_by_plan[plan_id] = item
    return {
        "items": items[:500], "total": len(items), "completed": len(completed_plan_ids),
        "active": sum(1 for x in latest_by_plan.values() if x.get("status") in {"planned", "contacted", "agreed"}),
        "cancelled": sum(1 for x in latest_by_plan.values() if x.get("status") == "cancelled"),
        "my_profile_uid": my_uid,
    }


def update_partner_profile(partner_uid: str, trust_label: str, note: str = "") -> tuple[bool, str]:
    if not _valid_uid(partner_uid):
        return False, "Ungültige Partner-Profil-ID."
    if trust_label not in {"unknown", "reliable", "caution"}:
        return False, "Ungültige lokale Partner-Einstufung."
    if partner_uid == clean_text(get_community_settings().get("my_profile_uid")):
        return False, "Das eigene Profil kann nicht als Handelspartner gespeichert werden."
    with COMMUNITY_LOCK:
        COMMUNITY_DATA.setdefault("partner_profiles", {})[partner_uid] = {
            "trust_label": trust_label, "note": clean_text(note)[:500], "updated_at": now_iso()
        }
    save_community_data()
    return True, "Lokale Partner-Notiz gespeichert. Sie wird nicht öffentlich geteilt."


def community_partner_radar() -> dict[str, Any]:
    """Partner-Radar aus aktuell passenden Angeboten und der lokalen Tauschhistorie."""
    my_uid = clean_text(get_community_settings().get("my_profile_uid"))
    if not my_uid or not _valid_uid(my_uid):
        return {"ready": False, "message": "Bitte zuerst unter Mein Profil dein eigenes Dropdex-Profil hinterlegen.", "items": []}
    offers = community_offers(only_missing=True).get("items", [])
    users = _known_user_map()
    with COMMUNITY_LOCK:
        partner_meta = copy.deepcopy(COMMUNITY_DATA.get("partner_profiles", {}))
        history = copy.deepcopy(COMMUNITY_DATA.get("trade_history", []))
    grouped: dict[str, dict[str, Any]] = {}
    for offer in offers:
        partner_uid = clean_text(offer.get("uid"))
        if not partner_uid or partner_uid == my_uid or safe_int(offer.get("available_now")) < 1:
            continue
        matches = offer.get("matching_give_cards") if isinstance(offer.get("matching_give_cards"), list) else []
        if not matches:
            continue
        item = grouped.setdefault(partner_uid, {
            "uid": partner_uid, "username": users.get(partner_uid, clean_text(offer.get("username")) or partner_uid),
            "offers": [], "matching_offers": 0, "available_cards": 0,
            "completed_trades": 0, "cancelled_trades": 0, "active_trades": 0,
            "trust_label": "unknown", "note": "",
        })
        item["offers"].append({
            "offer_id": offer.get("id"), "card_name": offer.get("card_name"),
            "rarity_label": offer.get("rarity_label") or TRADE_RARITY_LABELS.get(normalize_trade_rarity(offer.get("rarity")), "Unbekannt"),
            "deck": offer.get("deck"), "available_now": safe_int(offer.get("available_now")),
            "matching_give_cards": matches[:5], "last_checked": offer.get("seller_collection_last_checked"),
        })
        item["matching_offers"] += 1
        item["available_cards"] += safe_int(offer.get("available_now"))
    plan_latest: dict[str, dict[str, Any]] = {}
    for ev in history:
        if not isinstance(ev, dict) or ev.get("my_uid") != my_uid:
            continue
        puid = clean_text(ev.get("partner_uid"))
        if not puid:
            continue
        plan_latest[clean_text(ev.get("plan_id"))] = ev
    for ev in plan_latest.values():
        puid = clean_text(ev.get("partner_uid"))
        if puid not in grouped:
            continue
        if ev.get("status") == "completed": grouped[puid]["completed_trades"] += 1
        elif ev.get("status") == "cancelled": grouped[puid]["cancelled_trades"] += 1
        elif ev.get("status") in {"planned", "contacted", "agreed"}: grouped[puid]["active_trades"] += 1
    for puid, item in grouped.items():
        meta = partner_meta.get(puid, {}) if isinstance(partner_meta.get(puid), dict) else {}
        item["trust_label"] = clean_text(meta.get("trust_label")) or "unknown"
        item["note"] = clean_text(meta.get("note"))
        item["last_note_update"] = clean_text(meta.get("updated_at"))
        item["offers"].sort(key=lambda x: (TRADE_RARITY_ORDER.get(normalize_trade_rarity(x.get("rarity_label")), 99), clean_text(x.get("card_name")).casefold()))
    priority = {"reliable": 0, "unknown": 1, "caution": 2}
    items = sorted(grouped.values(), key=lambda x: (priority.get(x.get("trust_label"), 1), -x.get("completed_trades", 0), -x.get("matching_offers", 0), x.get("username", "").casefold()))
    return {"ready": True, "items": items, "total": len(items), "my_profile_uid": my_uid,
            "note": "Partner-Informationen sind nur lokal gespeichert. Die Einstufung ist deine persönliche Notiz, keine öffentliche oder extern geprüfte Bewertung."}


def community_safety_dashboard(uid: str = "") -> dict[str, Any]:
    uid = clean_text(uid) or clean_text(get_community_settings().get("my_profile_uid"))
    if not _valid_uid(uid):
        return {"ok": False, "error": "Bitte zuerst ein gültiges Profil auswählen."}
    record = get_user_collection_record(uid) or {}
    if not record:
        return {"ok": False, "error": "Für dieses Profil liegt noch keine gespeicherte Sammlung vor."}
    freshness = _collection_freshness(record)
    inventory = _trade_inventory(record)
    with COMMUNITY_LOCK:
        plans = copy.deepcopy(COMMUNITY_DATA.get("trade_plans", []))
    users = _known_user_map()
    items = []
    owned = missing = unknown = duplicate_total = reserved_total = free_total = 0
    for key, card in inventory.items():
        status = clean_text(card.get("ownership_status")) or "unknown"
        copies = safe_int(card.get("quantity")) if status == "owned" else 0
        duplicate_copies = max(0, copies - 1)
        reserved = _trade_plan_reserved_copies(plans, uid, key, record) if status == "owned" else 0
        reserved = min(duplicate_copies, reserved)
        free = max(0, duplicate_copies - reserved)
        if status == "owned": owned += 1
        elif status == "missing": missing += 1
        else: unknown += 1
        duplicate_total += duplicate_copies
        reserved_total += reserved
        free_total += free
        items.append({
            **card, "card_key": key, "copies_owned": copies, "protected_copies": 1 if status == "owned" else 0,
            "duplicate_copies": duplicate_copies, "reserved_copies": reserved,
            "free_copies": free, "scan_status": clean_text(record.get("status")),
            "scan_last_checked": freshness.get("last_checked"), "scan_age_days": freshness.get("age_days"),
            "username": users.get(uid, clean_text(record.get("username")) or uid),
        })
    items.sort(key=lambda x: (0 if x.get("ownership_status") == "owned" and x.get("duplicate_copies") else 1 if x.get("ownership_status") == "missing" else 2,
                              TRADE_RARITY_ORDER.get(normalize_trade_rarity(x.get("rarity")), 99),
                              clean_text(x.get("deck")).casefold(), safe_int(x.get("index"))))
    return {
        "ok": True, "uid": uid, "username": users.get(uid, clean_text(record.get("username")) or uid),
        "freshness": freshness, "collection_status": clean_text(record.get("status")),
        "summary": {"total_slots": len(items), "owned_slots": owned, "missing_slots": missing,
                    "unknown_slots": unknown, "duplicate_copies": duplicate_total,
                    "reserved_copies": reserved_total, "free_duplicate_copies": free_total},
        "items": items, "note": "Eine Besitzkopie bleibt geschützt. Unbekannte Kartenplätze werden niemals als fehlend oder tauschbar gewertet. Reservierte und nach Abschluss bis zum nächsten Scan verbrauchte Dubletten sind abgezogen.",
    }


def create_marketplace_trade_plan(offer_id: str, give_card_key: str) -> tuple[bool, str, dict[str, Any] | None]:
    settings = get_community_settings()
    my_uid = clean_text(settings.get("my_profile_uid"))
    if not my_uid or not _valid_uid(my_uid):
        return False, "Bitte zuerst unter „Mein Profil“ dein eigenes Profil hinterlegen.", None
    if not offer_id or not give_card_key:
        return False, "Angebot und eigene Tauschkarte müssen ausgewählt sein.", None
    with COMMUNITY_LOCK:
        offer = next((dict(x) for x in COMMUNITY_DATA.get("offers", [])
                      if x.get("id") == offer_id and x.get("status") == "open"), None)
        existing_plans = copy.deepcopy(COMMUNITY_DATA.get("trade_plans", []))
    if not offer:
        return False, "Das Angebot ist nicht mehr offen.", None
    partner_uid = clean_text(offer.get("uid"))
    if not _valid_uid(partner_uid) or partner_uid == my_uid:
        return False, "Du kannst kein eigenes Angebot als Gegentausch vormerken.", None
    my_record = get_user_collection_record(my_uid) or {}
    seller_record = get_user_collection_record(partner_uid) or {}
    my_freshness = _collection_freshness(my_record)
    seller_freshness = _collection_freshness(seller_record)
    if my_freshness["stale"] or seller_freshness["stale"]:
        return False, "Mindestens eine Sammlung ist älter als 14 Tage oder hat keinen gültigen Prüfzeitpunkt. Bitte beide Sammlungen einzeln neu prüfen.", None
    active_plans = _active_trade_plans(existing_plans)
    seller_inventory = _collection_catalog(partner_uid)
    offered_card = seller_inventory.get(clean_text(offer.get("card_key")))
    if not offered_card or offered_card.get("ownership_status") != "owned" or offered_card.get("identity_conflict"):
        return False, "Der Anbieter besitzt diese Karte laut aktuellem Scan nicht eindeutig.", None
    offer_reserved = sum(max(1, safe_int(p.get("quantity"), 1)) for p in active_plans if p.get("offer_id") == offer_id)
    offer_free = min(safe_int(offer.get("quantity")), safe_int(offered_card.get("available_copies"))) - offer_reserved
    if offer_free < 1:
        return False, "Für dieses Angebot ist keine freie Kopie mehr verfügbar; bereits vorgemerkte Kopien sind reserviert.", None
    my_inventory = _collection_catalog(my_uid)
    give_card = my_inventory.get(give_card_key)
    if not give_card or give_card.get("ownership_status") != "owned" or give_card.get("identity_conflict"):
        return False, "Deine angebotene Karte ist nicht eindeutig als Besitz bestätigt.", None
    reserved_own = _trade_plan_reserved_copies(existing_plans, my_uid, give_card_key, my_record)
    if safe_int(give_card.get("available_copies")) - reserved_own < 1:
        return False, "Diese Dublette ist bereits in einem anderen Tauschplan reserviert.", None
    # Die angebotene Karte muss dir nachweislich fehlen – unknown ist kein Tauschziel.
    want_card = my_inventory.get(clean_text(offer.get("card_key")))
    if not want_card or want_card.get("ownership_status") != "missing" or want_card.get("identity_conflict"):
        want_card = next((c for c in my_inventory.values()
                          if c.get("ownership_status") == "missing" and not c.get("identity_conflict")
                          and _trade_identity_compatible(offered_card, c)), None)
    if not want_card:
        return False, "Die angebotene Karte ist in deiner Sammlung nicht eindeutig als fehlend bestätigt.", None
    if any(p.get("my_uid") == my_uid and p.get("want_card_key") == clean_text(offer.get("card_key"))
           for p in active_plans):
        return False, "Diese fehlende Karte ist bereits in einem anderen Tauschplan vorgemerkt.", None
    rarity_want = normalize_trade_rarity(offered_card.get("rarity"))
    rarity_give = normalize_trade_rarity(give_card.get("rarity"))
    if rarity_want == "UNKNOWN" or rarity_want != rarity_give:
        return False, "1:1-Tausch nicht möglich: Beide Karten müssen dieselbe bekannte Seltenheitsstufe haben.", None
    if _same_trade_card_type(offered_card, give_card):
        return False, "Du kannst nicht dieselbe Kartenart als Gegenangebot verwenden.", None
    users = _known_user_map()
    plan = {
        "id": secrets.token_urlsafe(12), "offer_id": offer_id,
        "my_uid": my_uid, "my_username": settings.get("my_profile_username") or users.get(my_uid, my_uid),
        "partner_uid": partner_uid, "partner_username": users.get(partner_uid, offer.get("username") or partner_uid),
        "want_card_key": clean_text(offer.get("card_key")),
        "want_card_name": clean_text(offered_card.get("name") or offer.get("card_name")),
        "want_image_url": clean_text(offered_card.get("image_url") or offer.get("image_url")),
        "give_card_key": give_card_key, "give_card_name": clean_text(give_card.get("name")),
        "give_image_url": clean_text(give_card.get("image_url")),
        "rarity": rarity_want, "rarity_label": TRADE_RARITY_LABELS.get(rarity_want, rarity_want),
        "quantity": 1, "status": "planned", "created_at": now_iso(), "updated_at": now_iso(),
        "note": "Lokale Tauschvormerkung – es wurde keine Nachricht an Dropdex gesendet.",
    }
    with COMMUNITY_LOCK:
        # Noch einmal unter dem Lock prüfen, damit zwei schnelle Klicks keine doppelte Reservierung anlegen.
        current = _active_trade_plans(COMMUNITY_DATA.setdefault("trade_plans", []))
        current_offer_reservations = sum(max(1, safe_int(p.get("quantity"), 1)) for p in current if p.get("offer_id") == offer_id)
        if current_offer_reservations >= min(safe_int(offer.get("quantity")), safe_int(offered_card.get("available_copies"))):
            return False, "Die angebotenen Kopien wurden gerade vollständig vorgemerkt.", None
        if any(p.get("my_uid") == my_uid and p.get("want_card_key") == clean_text(offer.get("card_key")) for p in current):
            return False, "Diese fehlende Karte wurde gerade bereits vorgemerkt.", None
        if _trade_plan_reserved_copies(current, my_uid, give_card_key, my_record) >= safe_int(give_card.get("available_copies")):
            return False, "Diese Dublette wurde gerade bereits vollständig verplant.", None
        COMMUNITY_DATA["trade_plans"].append(plan)
        _append_trade_history_event_locked(plan, "planned")
    save_community_data()
    return True, "Tausch wurde lokal vorgemerkt. Kontaktiere den Anbieter anschließend selbst auf Dropdex.", plan


def community_trade_plans() -> dict[str, Any]:
    settings = get_community_settings()
    my_uid = clean_text(settings.get("my_profile_uid"))
    with COMMUNITY_LOCK:
        plans = copy.deepcopy(COMMUNITY_DATA.get("trade_plans", []))
    items = [p for p in plans if p.get("my_uid") == my_uid] if my_uid else []
    items.sort(key=lambda p: p.get("updated_at") or p.get("created_at") or "", reverse=True)
    counts = {status: sum(1 for p in items if p.get("status") == status)
              for status in ("planned", "contacted", "agreed", "completed", "cancelled")}
    return {"items": items, "total": len(items), "counts": counts, "my_profile_uid": my_uid}


def update_marketplace_trade_plan(plan_id: str, status: str) -> tuple[bool, str]:
    allowed = {"planned", "contacted", "agreed", "completed", "cancelled"}
    if not plan_id or status not in allowed:
        return False, "Ungültiger Tauschplan-Status."
    my_uid = clean_text(get_community_settings().get("my_profile_uid"))
    if not my_uid:
        return False, "Kein eigenes Profil hinterlegt."
    with COMMUNITY_LOCK:
        plan = next((p for p in COMMUNITY_DATA.get("trade_plans", [])
                     if p.get("id") == plan_id and p.get("my_uid") == my_uid), None)
        if not plan:
            return False, "Tauschplan wurde nicht gefunden."
        current_status = clean_text(plan.get("status")) or "planned"
        transitions = {
            "planned": {"planned", "contacted", "agreed", "completed", "cancelled"},
            "contacted": {"contacted", "agreed", "completed", "cancelled"},
            "agreed": {"agreed", "completed", "cancelled"},
            "completed": {"completed"},
            "cancelled": {"cancelled"},
        }
        if status not in transitions.get(current_status, set()):
            return False, "Dieser Tauschplan ist bereits abgeschlossen oder abgebrochen und kann nicht wieder geöffnet werden."
        if status == current_status:
            return True, "Der Tauschplan hat diesen Status bereits."
        plan["status"] = status
        plan["updated_at"] = now_iso()
        _append_trade_history_event_locked(plan, status)
        if status == "completed":
            offer = next((o for o in COMMUNITY_DATA.get("offers", []) if o.get("id") == plan.get("offer_id")), None)
            if offer and offer.get("status") == "open":
                offer["quantity"] = max(0, safe_int(offer.get("quantity")) - max(1, safe_int(plan.get("quantity"), 1)))
                if offer["quantity"] <= 0:
                    offer["status"] = "completed"
                    offer["closed_at"] = now_iso()
                    saved = COMMUNITY_DATA.get("saved_offers", [])
                    if plan.get("offer_id") in saved:
                        saved.remove(plan.get("offer_id"))
        if status == "cancelled":
            # Die Vormerkung wird aufgehoben; gespeicherte Favoriten bleiben erhalten.
            pass
    save_community_data()
    return True, {
        "planned": "Tauschplan ist vorgemerkt.", "contacted": "Als kontaktiert markiert. Die Kontaktaufnahme erfolgte außerhalb der App.",
        "agreed": "Als vereinbart markiert. Die tatsächliche Durchführung bleibt manuell.",
        "completed": "Tausch als abgeschlossen markiert; das Angebot wurde lokal geschlossen.",
        "cancelled": "Tauschvormerkung aufgehoben; reservierte Dubletten sind wieder frei.",
    }[status]


def create_marketplace_offer(uid: str, card_key: str, quantity: int, note: str = "") -> tuple[bool, str]:
    if not _valid_uid(uid) or not card_key or len(card_key) > 500:
        return False, "Ungültiges Profil oder Kartenplatz."
    collection_record = get_user_collection_record(uid) or {}
    freshness = _collection_freshness(collection_record)
    if freshness["stale"]:
        return False, "Die Sammlung wurde länger als 14 Tage nicht geprüft oder hat keinen Prüfzeitpunkt. Bitte zuerst die Sammlung dieses Profils neu prüfen."
    inventory = _collection_catalog(uid)
    card = inventory.get(card_key)
    if not card or not card.get("owned") or card.get("identity_conflict"):
        return False, "Diese Karte ist nicht eindeutig als tauschbarer Besitz bestätigt. Bitte Sammlung erneut prüfen."
    available = safe_int(card.get("available_copies"))
    if available < 1:
        return False, "Es gibt keine freigebbare Dublette. Die letzte Kopie wird geschützt."
    requested = max(1, min(available, safe_int(quantity, 1)))
    users = _known_user_map()
    offer = {
        "id": secrets.token_urlsafe(12), "uid": uid, "username": users.get(uid, uid),
        "card_key": card_key, "card_name": card.get("name"), "deck": card.get("deck"),
        "site_deck_id": card.get("site_deck_id"), "index": card.get("index"),
        "rarity": card.get("rarity"), "rarity_label": card.get("rarity_label"),
        "image_url": card.get("image_url"), "quantity": requested,
        "note": clean_text(note)[:300], "status": "open",
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    with COMMUNITY_LOCK:
        # Ein bereits vorgemerktes Angebot bleibt mengenmäßig eingefroren, bis die Vormerkung endet.
        existing = next((x for x in COMMUNITY_DATA["offers"] if x.get("uid") == uid and x.get("card_key") == card_key and x.get("status") == "open"), None)
        if existing and any(p.get("offer_id") == existing.get("id") and p.get("status") in {"planned", "contacted", "agreed"}
                            for p in COMMUNITY_DATA.get("trade_plans", []) if isinstance(p, dict)):
            return False, "Dieses Angebot ist bereits in einer Tauschvormerkung reserviert. Bitte zuerst die Vormerkung verwalten."
        if existing:
            existing.update({k: v for k, v in offer.items() if k not in {"id", "created_at"}})
            offer_id = existing["id"]
        else:
            COMMUNITY_DATA["offers"].append(offer)
            offer_id = offer["id"]
    save_community_data()
    return True, f"Dubletten-Angebot wurde veröffentlicht (Angebots-ID {offer_id[:8]})."


def cancel_marketplace_offer(uid: str, offer_id: str) -> tuple[bool, str]:
    if not _valid_uid(uid) or not offer_id:
        return False, "Ungültige Eingabe."
    with COMMUNITY_LOCK:
        offer = next((x for x in COMMUNITY_DATA["offers"] if x.get("id") == offer_id and x.get("uid") == uid and x.get("status") == "open"), None)
        if not offer:
            return False, "Offenes Angebot wurde nicht gefunden."
        if any(p.get("offer_id") == offer_id and p.get("status") in {"planned", "contacted", "agreed"}
               for p in COMMUNITY_DATA.get("trade_plans", []) if isinstance(p, dict)):
            return False, "Für dieses Angebot gibt es eine aktive Tauschvormerkung. Bitte hebe zuerst die Vormerkung auf."
        offer["status"] = "cancelled"
        offer["closed_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        saved = COMMUNITY_DATA.get("saved_offers", [])
        if offer_id in saved:
            saved.remove(offer_id)
    save_community_data()
    return True, "Angebot wurde zurückgezogen."


def community_events() -> dict[str, Any]:
    db = read_db_snapshot()
    decks = [dict(deck) for deck in db.get("decks", []) if isinstance(deck, dict) and (deck.get("is_event") or deck.get("deck_type") == "event")]
    grouped: dict[str, dict[str, Any]] = {}
    for deck in decks:
        event_id = clean_text(deck.get("event_id") or deck.get("event_name") or deck.get("name") or "Sonstiges")
        group = grouped.setdefault(event_id, {
            "event_id": event_id, "name": clean_text(deck.get("event_name") or event_id),
            "decks": [], "streamers": set(),
        })
        group["decks"].append({
            "id": deck.get("id"), "site_deck_id": deck.get("site_deck_id"),
            "name": deck.get("name"), "streamer": deck.get("streamer"),
            "expected_cards": safe_int(deck.get("expected_cards")),
            "visible_cards": safe_int(deck.get("visible_cards")),
            "complete": bool(deck.get("complete")), "url": deck.get("url"),
        })
        if deck.get("streamer"):
            group["streamers"].add(clean_text(deck.get("streamer")))
    result = []
    for group in grouped.values():
        group["streamers"] = sorted(group["streamers"], key=str.casefold)
        group["decks"].sort(key=lambda d: (clean_text(d.get("streamer")).casefold(), clean_text(d.get("name")).casefold()))
        group["deck_count"] = len(group["decks"])
        group["streamer_count"] = len(group["streamers"])
        group["complete_decks"] = sum(1 for d in group["decks"] if d["complete"])
        result.append(group)
    result.sort(key=lambda g: g["name"].casefold())
    return {"items": result, "total_events": len(result), "total_event_decks": len(decks)}


def collection_analytics(uid: str) -> dict[str, Any]:
    if not _valid_uid(uid):
        return {"ok": False, "error": "Ungültige Profil-ID."}
    record = get_user_collection_record(uid)
    if not record:
        return {"ok": False, "status": "pending", "message": "Für dieses Profil liegt noch keine Sammlung vor."}
    inventory = _trade_inventory(record)
    rarity_stats: dict[str, dict[str, int]] = {}
    event_stats = {"owned": 0, "missing": 0, "unknown": 0}
    for card in inventory.values():
        rarity = card.get("rarity_label", "Unbekannt")
        stat = rarity_stats.setdefault(rarity, {"owned": 0, "missing": 0, "unknown": 0, "copies": 0})
        state = card.get("ownership_status")
        if state == "owned":
            stat["owned"] += 1
            stat["copies"] += safe_int(card.get("quantity"))
        elif state == "missing":
            stat["missing"] += 1
        else:
            stat["unknown"] += 1
    db_event_ids = {extract_site_deck_id(d) for d in load_db().get("decks", []) if isinstance(d, dict) and (d.get("is_event") or d.get("deck_type") == "event")}
    decks = []
    for deck in record.get("decks", []) if isinstance(record.get("decks"), list) else []:
        if not isinstance(deck, dict):
            continue
        cards = [c for c in deck.get("cards", []) if isinstance(c, dict)]
        states = [clean_text(c.get("ownership_status")) or ("owned" if c.get("owned") else "unknown") for c in cards]
        owned = sum(1 for state in states if state == "owned")
        missing = sum(1 for state in states if state == "missing")
        unknown = sum(1 for state in states if state not in {"owned", "missing"})
        is_event = bool(deck.get("is_event") or deck.get("deck_type") == "event" or clean_text(deck.get("site_deck_id")) in db_event_ids)
        if is_event:
            event_stats["owned"] += owned
            event_stats["missing"] += missing
            event_stats["unknown"] += unknown
        expected = safe_int(deck.get("expected_cards"))
        decks.append({
            "name": clean_text(deck.get("name")), "site_deck_id": deck.get("site_deck_id"),
            "owned": owned, "missing": missing, "unknown": unknown,
            "expected": expected or len(cards),
            "percent": round(owned / max(1, expected or len(cards)) * 100, 1),
            "is_event": is_event,
        })
    known_slots = sum(x["owned"] + x["missing"] for x in rarity_stats.values())
    owned_slots = sum(x["owned"] for x in rarity_stats.values())
    unknown_slots = sum(x["unknown"] for x in rarity_stats.values())
    return {
        "ok": True, "uid": uid, "username": clean_text(record.get("username")) or uid,
        "status": record.get("status", "unknown"), "last_checked": record.get("last_checked"),
        "owned_slots": owned_slots, "missing_slots": known_slots - owned_slots,
        "unknown_slots": unknown_slots,
        "coverage": round(known_slots / max(1, known_slots + unknown_slots) * 100, 1) if known_slots + unknown_slots else 0,
        "rarity": rarity_stats, "decks": sorted(decks, key=lambda x: (x["is_event"], x["name"].casefold())),
        "event": event_stats,
    }

def group_trade_compare(uids: list[str]) -> dict[str, Any]:
    clean_ids = list(dict.fromkeys(uid for uid in uids if _valid_uid(uid)))
    if len(clean_ids) < 2 or len(clean_ids) > 10:
        return {"ready": False, "message": "Bitte 2 bis 10 unterschiedliche Profile auswählen."}
    users = _known_user_map()
    pairs = []
    for index, uid_a in enumerate(clean_ids):
        for uid_b in clean_ids[index + 1:]:
            result = compare_trade_profiles(uid_a, uid_b)
            if not result.get("ready"):
                pairs.append({"a": users.get(uid_a, uid_a), "b": users.get(uid_b, uid_b), "ready": False, "message": result.get("message")})
                continue
            pairs.append({
                "a": result["profiles"]["a"]["username"], "b": result["profiles"]["b"]["username"],
                "ready": True, "direct_trades": result["counts"]["direct_trades"],
                "a_can_give": result["counts"]["a_can_give"], "b_can_give": result["counts"]["b_can_give"],
                "common_cards": result["counts"]["common_cards"],
                "score": result["counts"]["direct_trades"] * 10 + min(result["counts"]["a_can_give"], result["counts"]["b_can_give"]),
                "warnings": result.get("warnings", []),
            })
    pairs.sort(key=lambda item: (not item.get("ready"), -safe_int(item.get("score")), item["a"].casefold(), item["b"].casefold()))
    ready = [item for item in pairs if item.get("ready")]
    return {
        "ready": bool(ready), "profiles": [{"uid": uid, "username": users.get(uid, uid)} for uid in clean_ids],
        "pairs": pairs, "pair_count": len(pairs),
        "total_direct_trades": sum(safe_int(item.get("direct_trades")) for item in ready),
        "best_pair": ready[0] if ready else None,
    }


def _collection_metrics(record: dict[str, Any]) -> dict[str, Any]:
    inventory = _trade_inventory(record)
    owned = {key: item for key, item in inventory.items() if item.get("ownership_status") == "owned"}
    missing = {key: item for key, item in inventory.items() if item.get("ownership_status") == "missing"}
    unknown = {key: item for key, item in inventory.items() if item.get("ownership_status") == "unknown"}
    return {
        "known_slots": len(owned) + len(missing), "owned_slots": len(owned),
        "missing_slots": len(missing), "unknown_slots": len(unknown),
        "duplicate_copies": sum(max(0, safe_int(item.get("quantity")) - 1) for item in owned.values()),
        "unique_cards": len(owned),
        "decks": len(record.get("decks", [])) if isinstance(record.get("decks"), list) else 0,
        "status": clean_text(record.get("status")) or "unknown",
    }

def record_collection_history(uid: str, previous: dict[str, Any] | None, current: dict[str, Any]) -> None:
    """Speichert nur Baseline und echte Änderungen, damit die Historie kompakt bleibt."""
    current_inventory = _trade_inventory(current)
    old_inventory = _trade_inventory(previous or {})
    gained = []
    lost = []
    increased_duplicates = []
    for key in set(old_inventory) | set(current_inventory):
        before, after = old_inventory.get(key, {}), current_inventory.get(key, {})
        was_owned, is_owned = bool(before.get("owned")), bool(after.get("owned"))
        if is_owned and not was_owned:
            gained.append({"card_key": key, "name": after.get("name"), "rarity": after.get("rarity_label"), "deck": after.get("deck")})
        elif was_owned and not is_owned:
            lost.append({"card_key": key, "name": before.get("name"), "rarity": before.get("rarity_label"), "deck": before.get("deck")})
        elif is_owned and safe_int(after.get("quantity")) > safe_int(before.get("quantity")):
            increased_duplicates.append({"card_key": key, "name": after.get("name"), "rarity": after.get("rarity_label"), "from": safe_int(before.get("quantity")), "to": safe_int(after.get("quantity"))})
    before_decks = {clean_text(d.get("site_deck_id")) for d in (previous or {}).get("decks", []) if isinstance(d, dict) and d.get("site_deck_id")}
    after_decks = {clean_text(d.get("site_deck_id")) for d in current.get("decks", []) if isinstance(d, dict) and d.get("site_deck_id")}
    added_decks = sorted(after_decks - before_decks)
    removed_decks = sorted(before_decks - after_decks)
    metrics = _collection_metrics(current)
    before_metrics = _collection_metrics(previous or {}) if previous else None
    if previous and not (gained or lost or increased_duplicates or added_decks or removed_decks or metrics != before_metrics):
        return
    users = _known_user_map()
    event = {
        "id": stable_id("collection-history", uid, now_iso(), len(gained), len(lost), len(increased_duplicates)),
        "uid": uid, "username": users.get(uid, clean_text(current.get("username")) or uid),
        "at": now_iso(), "kind": "baseline" if not previous else "changed",
        "status": clean_text(current.get("status")) or "unknown", "metrics": metrics,
        "previous_metrics": before_metrics, "gained": gained[:100], "lost": lost[:100],
        "duplicate_increases": increased_duplicates[:100],
        "decks_added": added_decks[:50], "decks_removed": removed_decks[:50],
    }
    with COMMUNITY_LOCK:
        history = COMMUNITY_DATA.setdefault("collection_history", {}).setdefault(uid, [])
        history.append(event)
        del history[:-100]
    save_community_data()


def collection_history(uid: str) -> dict[str, Any]:
    if not _valid_uid(uid):
        return {"ok": False, "error": "Ungültige Profil-ID."}
    with COMMUNITY_LOCK:
        items = copy.deepcopy(COMMUNITY_DATA.get("collection_history", {}).get(uid, []))
    items.reverse()
    return {"ok": True, "uid": uid, "items": items, "total": len(items)}


def demand_radar(limit: int = 100) -> dict[str, Any]:
    """Aggregiert belegte Dubletten und explizite Fehlplätze über alle gespeicherten Profile."""
    with USER_COLLECTION_LOCK:
        records = {uid: copy.deepcopy(record) for uid, record in USER_COLLECTION_DATA.get("users", {}).items() if isinstance(record, dict)}
    users = _known_user_map()
    aggregate: dict[str, dict[str, Any]] = {}
    complete_count = sum(1 for r in records.values() if r.get("status") == "complete")
    for uid, record in records.items():
        for key, card in _trade_inventory(record).items():
            rarity = card.get("rarity", "UNKNOWN")
            if rarity == "UNKNOWN":
                continue
            item = aggregate.setdefault(key, {
                "card_key": key, "name": card.get("name"), "deck": card.get("deck"),
                "site_deck_id": card.get("site_deck_id"), "index": card.get("index"),
                "rarity": rarity, "rarity_label": card.get("rarity_label"),
                "image_url": card.get("image_url"), "owners": [], "seekers": [],
                "available_copies": 0, "profiles_seen": 0, "partial_evidence": 0,
                "_identity_sample": card, "identity_conflict": False,
            })
            if not _trade_identity_compatible(item.get("_identity_sample") or {}, card):
                item["identity_conflict"] = True
            item["profiles_seen"] += 1
            if record.get("status") != "complete":
                item["partial_evidence"] += 1
            if card.get("owned"):
                copies = safe_int(card.get("available_copies"))
                item["available_copies"] += copies
                if copies > 0:
                    item["owners"].append({"uid": uid, "username": users.get(uid, uid), "available_copies": copies})
            elif card.get("ownership_status") == "missing":
                item["seekers"].append({"uid": uid, "username": users.get(uid, uid)})
    rows = []
    for item in aggregate.values():
        if item.get("identity_conflict"):
            continue
        item.pop("_identity_sample", None)
        item["demand_profiles"] = len(item["seekers"])
        item["supply_profiles"] = len(item["owners"])
        # Hohe Nachfrage, geringe verfügbare Dubletten zuerst.
        item["demand_supply_ratio"] = round(item["demand_profiles"] / max(1, item["available_copies"]), 2)
        if item["demand_profiles"]:
            rows.append(item)
    rows.sort(key=lambda x: (-x["demand_profiles"], x["available_copies"], -x["demand_supply_ratio"], TRADE_RARITY_ORDER.get(x["rarity"], 99), clean_text(x["name"]).casefold()))
    return {
        "items": rows[:max(1, min(500, safe_int(limit, 100)))], "total": len(rows),
        "profiles_with_collection": len(records), "complete_profiles": complete_count,
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "note": "Nachfrage basiert auf explizit gespeicherten Fehlplätzen; ungescannte Plätze werden nicht als fehlend gezählt.",
    }


def collection_deck_options(uid: str) -> dict[str, Any]:
    if not _valid_uid(uid):
        return {"ok": False, "items": [], "error": "Ungültige Profil-ID."}
    record = get_user_collection_record(uid) or {}
    items = []
    for deck in record.get("decks", []) if isinstance(record.get("decks"), list) else []:
        if not isinstance(deck, dict):
            continue
        sid = clean_text(deck.get("site_deck_id"))
        if not sid:
            continue
        cards = [c for c in deck.get("cards", []) if isinstance(c, dict)]
        owned = sum(1 for c in cards if c.get("ownership_status") == "owned" or (not c.get("ownership_status") and c.get("owned")))
        missing = sum(1 for c in cards if c.get("ownership_status") == "missing")
        unknown = sum(1 for c in cards if c.get("ownership_status") not in {"owned", "missing"})
        items.append({"site_deck_id": sid, "name": clean_text(deck.get("name")) or sid,
                      "is_event": bool(deck.get("is_event") or deck.get("deck_type") == "event"),
                      "status": clean_text(deck.get("status")), "known_slots": owned + missing,
                      "owned_slots": owned, "missing_slots": missing, "unknown_slots": unknown,
                      "expected_cards": safe_int(deck.get("expected_cards"))})
    items.sort(key=lambda d: (not d["is_event"], d["name"].casefold()))
    return {"ok": True, "status": record.get("status", "pending"), "items": items}

def deck_completion_plan(uid: str, deck_id: str) -> dict[str, Any]:
    if not _valid_uid(uid) or not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", deck_id or ""):
        return {"ok": False, "error": "Ungültiges Profil oder Deck."}
    target = get_user_collection_record(uid) or {}
    deck = next((d for d in target.get("decks", []) if isinstance(d, dict) and clean_text(d.get("site_deck_id")) == deck_id), None)
    if not deck:
        return {"ok": False, "error": "Deck wurde in der gespeicherten Sammlung nicht gefunden."}
    users = _known_user_map()
    all_records = {}
    with USER_COLLECTION_LOCK:
        all_records = {pid: copy.deepcopy(rec) for pid, rec in USER_COLLECTION_DATA.get("users", {}).items() if pid != uid and isinstance(rec, dict)}
    donor_indexes: dict[str, list[dict[str, Any]]] = {}
    for donor_uid, record in all_records.items():
        for key, card in _trade_inventory(record).items():
            if card.get("owned") and safe_int(card.get("available_copies")) > 0 and card.get("rarity") != "UNKNOWN":
                donor_indexes.setdefault(key, []).append({
                    "uid": donor_uid, "username": users.get(donor_uid, clean_text(record.get("username")) or donor_uid),
                    "quantity": safe_int(card.get("quantity")), "available_copies": safe_int(card.get("available_copies")),
                    "rarity": card.get("rarity"), "rarity_label": card.get("rarity_label"),
                    "collection_status": record.get("status", "unknown"),
                })
    missing = []
    unknown_slots = 0
    for raw in deck.get("cards", []) if isinstance(deck.get("cards"), list) else []:
        if not isinstance(raw, dict):
            continue
        state = clean_text(raw.get("ownership_status"))
        if state == "unknown":
            unknown_slots += 1
            continue
        if state != "missing":
            continue
        key = _trade_card_identity(deck_id, raw)
        if not key:
            continue
        rarity = normalize_trade_rarity(raw.get("rarity"))
        target_identity = {"site_card_id": raw.get("site_card_id"), "asset_id": raw.get("asset_id"), "image_url": raw.get("image_url")}
        donors = [d for d in donor_indexes.get(key, []) if d["rarity"] == rarity and _trade_identity_compatible(target_identity, d)]
        missing.append({
            "card_key": key, "name": clean_text(raw.get("name")) or "Unbekannte Karte",
            "index": safe_int(raw.get("index")), "rarity": rarity,
            "rarity_label": TRADE_RARITY_LABELS.get(rarity, "Unbekannt"),
            "image_url": clean_text(raw.get("image_url")), "donors": donors,
            "donor_count": len(donors), "available_copies": sum(d["available_copies"] for d in donors),
        })
    missing.sort(key=lambda x: (not bool(x["donor_count"]), TRADE_RARITY_ORDER.get(x["rarity"], 99), x["index"]))
    complete = safe_int(deck.get("expected_cards")) or len(deck.get("cards", []))
    owned = sum(1 for c in deck.get("cards", []) if isinstance(c, dict) and c.get("owned") and safe_int(c.get("quantity")) > 0)
    return {
        "ok": True, "uid": uid, "username": users.get(uid, target.get("username", uid)),
        "deck": {"site_deck_id": deck_id, "name": clean_text(deck.get("name")), "is_event": bool(deck.get("is_event") or deck.get("deck_type") == "event")},
        "collection_status": target.get("status", "unknown"), "owned": owned, "missing": len(missing),
        "unknown": unknown_slots, "expected": complete, "percent": round(owned / max(1, complete) * 100, 1),
        "missing_cards": missing,
        "matched_missing": sum(1 for c in missing if c["donor_count"]),
        "note": "Nur ausdrücklich bestätigte Fehlkarten und Dubletten anderer Profile derselben Karte und Seltenheit werden als Bezugsquelle angezeigt. Unbekannte Plätze bleiben offen.",
    }


def trade_chain_suggestions(uids: list[str] | None = None, max_length: int = 4) -> dict[str, Any]:
    """Findet 3- bis 5-Personen-Zyklen; jeder Teilnehmer gibt eine Dublette ab und erhält eine fehlende Karte."""
    users = _known_user_map()
    with USER_COLLECTION_LOCK:
        records = {uid: copy.deepcopy(rec) for uid, rec in USER_COLLECTION_DATA.get("users", {}).items() if isinstance(rec, dict)}
    selected = list(dict.fromkeys(uid for uid in (uids or list(records.keys())) if _valid_uid(uid) and uid in records))[:50]
    if len(selected) < 3:
        return {"ready": False, "message": "Für Tauschketten werden mindestens drei Profile mit gespeicherten Sammlungen benötigt.", "chains": [], "profiles": len(selected)}
    max_length = max(3, min(5, safe_int(max_length, 4)))
    by_card: dict[str, dict[str, Any]] = {}
    partial_profiles = []
    for uid in selected:
        record = records[uid]
        if record.get("status") != "complete":
            partial_profiles.append(users.get(uid, uid))
        for key, card in _trade_inventory(record).items():
            if card.get("rarity") == "UNKNOWN":
                continue
            slot = by_card.setdefault(key, {"rarity": card["rarity"], "card": card, "identity_sample": card, "identity_conflict": False, "owners": {}, "seekers": set()})
            if slot["rarity"] != card["rarity"] or not _trade_identity_compatible(slot.get("identity_sample") or {}, card):
                slot["identity_conflict"] = True
                continue
            if card.get("owned") and safe_int(card.get("available_copies")) > 0:
                slot["owners"][uid] = {"uid": uid, "username": users.get(uid, uid), "card": card,
                                       "available_copies": safe_int(card.get("available_copies"))}
            elif card.get("ownership_status") == "missing":
                slot["seekers"].add(uid)
    adjacency: dict[str, dict[str, list[dict[str, Any]]]] = {rarity: {} for rarity in TRADE_RARITY_ORDER}
    for key, slot in by_card.items():
        if slot.get("identity_conflict"):
            continue
        for giver_uid, giver in slot["owners"].items():
            for receiver_uid in slot["seekers"]:
                if receiver_uid == giver_uid:
                    continue
                edge = {"card_key": key, "card": giver["card"], "available_copies": giver["available_copies"]}
                adjacency.setdefault(slot["rarity"], {}).setdefault(giver_uid, {}).setdefault(receiver_uid, []).append(edge)
    chains = []
    seen = set()
    for rarity in sorted(adjacency, key=lambda r: TRADE_RARITY_ORDER.get(r, 99)):
        graph = adjacency[rarity]
        nodes = sorted(set(graph) | {v for neighbours in graph.values() for v in neighbours})
        rank = {uid: i for i, uid in enumerate(nodes)}
        def visit(start: str, current: str, path: list[str], legs: list[dict[str, Any]]) -> None:
            if len(chains) >= 100:
                return
            if len(path) >= 3 and start in graph.get(current, {}) and len(path) <= max_length:
                for edge in graph[current][start][:1]:
                    cycle_legs = legs + [{"giver": current, "receiver": start, **edge}]
                    signature = (rarity, tuple(path), tuple(x["card_key"] for x in cycle_legs))
                    if signature in seen:
                        continue
                    seen.add(signature)
                    participants = []
                    for i, participant_uid in enumerate(path):
                        leg = cycle_legs[i]
                        participants.append({
                            "uid": participant_uid, "username": users.get(participant_uid, participant_uid),
                            "gives_to": users.get(leg["receiver"], leg["receiver"]),
                            "receives_from": users.get(cycle_legs[i-1]["giver"], cycle_legs[i-1]["giver"]),
                            "card": {"name": leg["card"].get("name"), "deck": leg["card"].get("deck"),
                                     "index": leg["card"].get("index"), "rarity_label": leg["card"].get("rarity_label"),
                                     "image_url": leg["card"].get("image_url")},
                        })
                    chains.append({"rarity": rarity, "rarity_label": TRADE_RARITY_LABELS.get(rarity, rarity),
                                   "length": len(path), "participants": participants,
                                   "profiles": [users.get(x, x) for x in path], "score": len(path)})
                return
            if len(path) >= max_length:
                return
            for nxt in sorted(graph.get(current, {})):
                if nxt == start or nxt in path or rank.get(nxt, 9999) < rank[start]:
                    continue
                for edge in graph[current][nxt][:1]:
                    visit(start, nxt, path + [nxt], legs + [{"giver": current, "receiver": nxt, **edge}])
                    if len(chains) >= 100:
                        return
        for start in nodes:
            visit(start, start, [start], [])
            if len(chains) >= 100:
                break
    chains.sort(key=lambda x: (-x["length"], TRADE_RARITY_ORDER.get(x["rarity"], 99), " / ".join(x["profiles"]).casefold()))
    return {
        "ready": True, "chains": chains, "total": len(chains), "profiles": len(selected),
        "max_length": max_length, "partial_profiles": partial_profiles,
        "note": "Jede Tausch-Kante basiert auf einer bestätigten Dublette und einem explizit gespeicherten Fehlplatz derselben Karte. Unvollständige Profile können weitere Möglichkeiten verbergen.",
    }


def create_collection_alert(uid: str, card_key: str) -> tuple[bool, str, dict[str, Any] | None]:
    if not _valid_uid(uid) or not card_key or len(card_key) > 500:
        return False, "Ungültiges Profil oder Kartenplatz.", None
    target = _collection_catalog(uid).get(card_key)
    if not target or target.get("owned") or target.get("rarity") == "UNKNOWN":
        return False, "Ein Alarm kann nur für eine eindeutig fehlende Karte mit bekannter Seltenheit erstellt werden.", None
    rule = {"id": secrets.token_urlsafe(10), "uid": uid, "card_key": card_key,
            "card_name": target.get("name"), "deck": target.get("deck"),
            "rarity": target.get("rarity"), "rarity_label": target.get("rarity_label"),
            "enabled": True, "created_at": now_iso()}
    with COMMUNITY_LOCK:
        existing = next((x for x in COMMUNITY_DATA.setdefault("alerts", []) if x.get("uid") == uid and x.get("card_key") == card_key and x.get("enabled")), None)
        if existing:
            return False, "Für diese fehlende Karte gibt es bereits einen aktiven Alarm.", existing
        COMMUNITY_DATA["alerts"].append(rule)
    save_community_data()
    evaluate_collection_alerts(uid)
    return True, f"Alarm für {target.get('name')} wurde eingerichtet.", rule


def delete_collection_alert(alert_id: str) -> tuple[bool, str]:
    with COMMUNITY_LOCK:
        rule = next((x for x in COMMUNITY_DATA.setdefault("alerts", []) if x.get("id") == alert_id and x.get("enabled")), None)
        if not rule:
            return False, "Aktiver Alarm wurde nicht gefunden."
        rule["enabled"] = False
        rule["disabled_at"] = now_iso()
    save_community_data()
    return True, "Alarm wurde deaktiviert."


def evaluate_collection_alerts(updated_uid: str) -> None:
    """Erzeugt einmalige lokale Hinweise, wenn ein anderer Streamer eine Wunschkarte doppelt hat."""
    with COMMUNITY_LOCK:
        rules = copy.deepcopy([x for x in COMMUNITY_DATA.get("alerts", []) if x.get("enabled")])
        existing_ids = {x.get("id") for x in COMMUNITY_DATA.get("alert_events", [])}
    if not rules:
        return
    users = _known_user_map()
    updated_inventory = _collection_catalog(updated_uid)
    new_events = []
    fulfilled_rules: set[str] = set()
    for rule in rules:
        target_uid = rule.get("uid")
        card_key = rule.get("card_key")
        if target_uid == updated_uid:
            target_card = updated_inventory.get(card_key)
            if target_card and target_card.get("owned"):
                event_id = stable_id("alert-filled", rule.get("id"), target_uid)
                if event_id not in existing_ids:
                    new_events.append({"id": event_id, "rule_id": rule.get("id"), "uid": target_uid,
                                       "type": "wishlist_filled", "message": f"{rule.get('card_name')} ist jetzt in der Sammlung vorhanden.", "at": now_iso(), "read": False})
                fulfilled_rules.add(clean_text(rule.get("id")))
                continue
        if updated_uid == target_uid:
            continue
        source_card = updated_inventory.get(card_key)
        if not source_card or not source_card.get("owned") or safe_int(source_card.get("available_copies")) < 1:
            continue
        if source_card.get("rarity") != rule.get("rarity"):
            continue
        target_card = _collection_catalog(target_uid).get(card_key)
        if not target_card or target_card.get("owned") or not _trade_identity_compatible(target_card, source_card):
            continue
        event_id = stable_id("alert-available", rule.get("id"), updated_uid)
        if event_id in existing_ids:
            continue
        new_events.append({"id": event_id, "rule_id": rule.get("id"), "uid": target_uid,
                           "source_uid": updated_uid, "source_username": users.get(updated_uid, updated_uid),
                           "type": "wishlist_available", "card_key": card_key,
                           "message": f"{users.get(updated_uid, updated_uid)} hat {rule.get('card_name')} als Dublette verfügbar.",
                           "at": now_iso(), "read": False})
    if new_events or fulfilled_rules:
        with COMMUNITY_LOCK:
            COMMUNITY_DATA.setdefault("alert_events", []).extend(new_events)
            del COMMUNITY_DATA["alert_events"][:-1000]
            for stored_rule in COMMUNITY_DATA.setdefault("alerts", []):
                if stored_rule.get("id") in fulfilled_rules:
                    stored_rule["enabled"] = False
                    stored_rule["fulfilled_at"] = now_iso()
        save_community_data()


def community_alerts() -> dict[str, Any]:
    users = _known_user_map()
    with COMMUNITY_LOCK:
        rules = copy.deepcopy(COMMUNITY_DATA.get("alerts", []))
        events = copy.deepcopy(COMMUNITY_DATA.get("alert_events", []))
    for rule in rules:
        rule["username"] = users.get(rule.get("uid"), rule.get("uid"))
    for event in events:
        event["username"] = users.get(event.get("uid"), event.get("uid"))
    events.sort(key=lambda x: x.get("at", ""), reverse=True)
    return {"rules": rules, "events": events[:300], "active_rules": sum(1 for x in rules if x.get("enabled")),
            "unread": sum(1 for x in events if not x.get("read"))}


def mark_alert_read(event_id: str) -> tuple[bool, str]:
    if not event_id:
        return False, "Ungültige Ereignis-ID."
    changed = False
    with COMMUNITY_LOCK:
        for event in COMMUNITY_DATA.setdefault("alert_events", []):
            if event.get("id") == event_id:
                event["read"] = True
                changed = True
                break
    if changed:
        save_community_data()
        return True, "Hinweis als gelesen markiert."
    return False, "Hinweis wurde nicht gefunden."


def update_admin_collection_scan(uid: str, state: str, message: str, *, result_status: str | None = None,
                                  started_at: str | None = None, finished_at: str | None = None,
                                  current_deck: str | None = None, deck_index: int | None = None,
                                  deck_total: int | None = None) -> None:
    """Hält den individuellen Sammlungs-Prüfstatus eines Profils im User-Admin fest."""
    if not _valid_uid(uid):
        return
    now = now_iso()
    with COMMUNITY_LOCK:
        meta = COMMUNITY_DATA.setdefault("user_admin", {}).setdefault(uid, {})
        scan = meta.setdefault("collection_scan", {})
        scan.update({"state": state, "message": clean_text(message)[:240], "updated_at": now})
        if result_status is not None:
            scan["result_status"] = result_status
        if started_at is not None:
            scan["started_at"] = started_at
        if finished_at is not None:
            scan["finished_at"] = finished_at
        if current_deck is not None:
            scan["current_deck"] = clean_text(current_deck)[:180]
        if deck_index is not None:
            scan["deck_index"] = max(0, safe_int(deck_index))
        if deck_total is not None:
            scan["deck_total"] = max(0, safe_int(deck_total))
    save_community_data()


def get_admin_collection_scan(uid: str) -> dict[str, Any]:
    with COMMUNITY_LOCK:
        meta = copy.deepcopy(COMMUNITY_DATA.get("user_admin", {}).get(uid, {}))
    scan = meta.get("collection_scan") if isinstance(meta.get("collection_scan"), dict) else {}
    result = dict(scan)
    with COLLECTION_SCRAPER_LOCK:
        live_uid = clean_text(COLLECTION_SCRAPER_STATE.get("current_uid"))
        if live_uid == uid and COLLECTION_SCRAPER_STATE.get("is_running"):
            result.update({
                "state": "running",
                "message": clean_text(COLLECTION_SCRAPER_STATE.get("current_deck")) or "Sammlung wird geprüft …",
                "current_deck": clean_text(COLLECTION_SCRAPER_STATE.get("current_deck")),
                "deck_index": safe_int(COLLECTION_SCRAPER_STATE.get("current_deck_index")),
                "deck_total": safe_int(COLLECTION_SCRAPER_STATE.get("current_deck_total")),
            })
    if not result:
        result = {"state": "idle", "message": "Noch keine Einzelprüfung gestartet."}
    return result


def update_admin_user(uid: str, priority: bool | None = None, note: str | None = None, tags: list[str] | None = None) -> tuple[bool, str]:
    if not _valid_uid(uid) or uid not in _known_user_map():
        return False, "Profil-ID ist ungültig oder unbekannt."
    with COMMUNITY_LOCK:
        meta = COMMUNITY_DATA["user_admin"].setdefault(uid, {})
        if priority is not None:
            meta["priority"] = bool(priority)
        if note is not None:
            meta["note"] = clean_text(note)[:500]
        if tags is not None:
            meta["tags"] = list(dict.fromkeys(clean_text(x)[:40] for x in tags if clean_text(x)))[:12]
        meta["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    save_community_data()
    return True, "User-Admin-Daten gespeichert."


def admin_user_list(query: str = "") -> dict[str, Any]:
    query = clean_text(query).casefold()
    users = _known_user_map()
    catalog_index = streamer_catalog_index(read_db_snapshot().get("streamer_catalog", []))
    with COMMUNITY_LOCK:
        flags = copy.deepcopy(COMMUNITY_DATA.get("user_admin", {}))
        watch = set(COMMUNITY_DATA.get("watchlist", []))
    rows = []
    for uid, username in users.items():
        if query and query not in username.casefold() and query not in uid.casefold():
            continue
        record = get_user_collection_record(uid) or {}
        meta = flags.get(uid, {})
        streamer_meta = catalog_index.get(normalize_streamer_match_key(username), {})
        reported_decks = streamer_meta.get("reported_decks") if streamer_meta else None
        rows.append({
            "uid": uid, "username": username, "collection_status": record.get("status", "pending"),
            "last_checked": record.get("last_checked"),
            # Diese Werte beziehen sich auf die persönliche Sammlung, nicht auf eigene veröffentlichte Decks.
            "decks_scanned": safe_int(record.get("decks_scanned")),
            "decks_found": safe_int(record.get("decks_found")),
            "dropdex_decks_reported": safe_int(reported_decks) if reported_decks is not None else None,
            "dropdex_profile_found": bool(streamer_meta),
            "dropdex_cards_reported": safe_int(streamer_meta.get("reported_cards")) if streamer_meta.get("reported_cards") is not None else None,
            "dropdex_profile_url": clean_text(streamer_meta.get("url")) if streamer_meta else "",
            "dropdex_count_checked": clean_text(streamer_meta.get("last_checked")) if streamer_meta else "",
            "dropdex_count_source": clean_text(streamer_meta.get("count_source")) if streamer_meta else "",
            "dropdex_archive_decks_found": safe_int(streamer_meta.get("archive_decks_found")) if streamer_meta else 0,
            "owned": safe_int(record.get("owned_card_slots")),
            "missing": safe_int(record.get("missing_card_slots")), "priority": bool(meta.get("priority")),
            "note": clean_text(meta.get("note")), "tags": meta.get("tags", []), "watchlisted": uid in watch,
            "scan": get_admin_collection_scan(uid),
        })
    rows.sort(key=lambda row: (not row["priority"], row["username"].casefold()))
    return {"items": rows, "total": len(rows)}


def _tail_text_file(path: Path, limit: int = 100) -> list[str]:
    try:
        if not path.exists():
            return []
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-max(1, min(300, limit)):]
    except Exception as exc:
        return [f"Log konnte nicht gelesen werden: {exc}"]


def admin_monitor_snapshot() -> dict[str, Any]:
    db = read_db_snapshot()
    state = api_state(db)
    try:
        disk = shutil.disk_usage(DATA_DIR)
        disk_info = {"free_bytes": disk.free, "total_bytes": disk.total}
    except Exception:
        disk_info = {"free_bytes": 0, "total_bytes": 0}
    files = []
    for path in (DB_FILE, USER_COLLECTION_FILE, COMMUNITY_FILE, TASK_QUEUE_FILE, SEARCH_INDEX_FILE, USER_CSV_FILE, NEW_USER_CSV_FILE, LOG_FILE):
        try:
            files.append({"name": path.name, "exists": path.exists(), "bytes": path.stat().st_size if path.exists() else 0, "modified": datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(timespec="seconds") if path.exists() else None})
        except OSError:
            files.append({"name": path.name, "exists": False, "bytes": 0, "modified": None})
    with SUPPORT_LOCK:
        ticket_count = len(SUPPORT_TICKETS)
    return {
        "version": APP_VERSION, "cards": len(db.get("cards", [])),
        "decks": safe_int(state.get("stored_decks")), "raw_decks": len(db.get("decks", [])),
        "users": len(_known_user_map()), "collections": user_collection_stats(),
        "catalog": state, "user_scraper": user_scraper_status(), "collection_scraper": collection_scraper_status(),
        "files": files, "disk": disk_info, "support_tickets": ticket_count,
        "task_manager": SCRAPER_TASK_MANAGER.snapshot(),
        "log_tail": _tail_text_file(LOG_FILE, 70),
        "threads": {"user_scraper": bool(USER_STATE.get("is_scraping")), "collection_scraper": bool(COLLECTION_SCRAPER_STATE.get("is_running")), "catalog_sync": bool(STATE.get("running"))},
    }


def _backup_source_files() -> list[Path]:
    candidates = [DB_FILE, USER_COLLECTION_FILE, COMMUNITY_FILE, TASK_QUEUE_FILE, SUPPORT_TICKETS_FILE, USER_CSV_FILE, NEW_USER_CSV_FILE, LOG_FILE]
    return [path for path in candidates if path.exists() and path.is_file()]


def create_local_backup() -> dict[str, Any]:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S_%f")
    target = BACKUP_DIR / f"Dropdex_Backup_{stamp}.zip"
    entries = []
    for path in _backup_source_files():
        raw = path.read_bytes()
        entries.append({"name": path.name, "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
    manifest = {"app": APP_NAME, "version": APP_VERSION, "created_at": datetime.now().astimezone().isoformat(timespec="seconds"), "files": entries}
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in _backup_source_files():
            archive.write(path, arcname=path.name)
        archive.writestr("backup_manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    backups = sorted(BACKUP_DIR.glob("Dropdex_Backup_*.zip"), key=lambda item: item.stat().st_mtime, reverse=True)
    for old_backup in backups[30:]:
        try:
            old_backup.unlink()
        except OSError:
            logging.warning("Altes Backup konnte nicht entfernt werden: %s", old_backup)
    return {"name": target.name, "bytes": target.stat().st_size, "created_at": manifest["created_at"], "files": len(entries)}


def list_local_backups() -> dict[str, Any]:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    items = []
    for path in sorted(BACKUP_DIR.glob("Dropdex_Backup_*.zip"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            with zipfile.ZipFile(path, "r") as archive:
                manifest = json.loads(archive.read("backup_manifest.json").decode("utf-8"))
            items.append({"name": path.name, "bytes": path.stat().st_size, "created_at": manifest.get("created_at"), "files": len(manifest.get("files", []))})
        except Exception:
            items.append({"name": path.name, "bytes": path.stat().st_size, "created_at": None, "files": 0, "warning": "Backupmanifest nicht lesbar"})
    return {"items": items, "total": len(items)}


def maybe_create_automatic_backup() -> dict[str, Any] | None:
    """Erstellt beim App-Start höchstens ein automatisches Backup pro 24 Stunden."""
    if not _backup_source_files():
        return None
    backups = list_local_backups().get("items", [])
    latest_stamp = next((item.get("created_at") for item in backups if item.get("created_at")), None)
    if latest_stamp:
        try:
            parsed = datetime.fromisoformat(latest_stamp)
            if parsed.tzinfo is None:
                parsed = parsed.astimezone()
            age_hours = (datetime.now().astimezone() - parsed.astimezone()).total_seconds() / 3600
            if age_hours < 24:
                return None
        except Exception:
            pass
    backup = create_local_backup()
    logging.info("Automatisches Tagesbackup erstellt: %s", backup["name"])
    return backup


def restore_local_backup(name: str) -> tuple[bool, str]:
    if not re.fullmatch(r"Dropdex_Backup_[0-9]{8}_[0-9]{6}(?:_[0-9]{6})?\.zip", name or ""):
        return False, "Ungültiger Backupname."
    path = (BACKUP_DIR / name).resolve()
    if path.parent != BACKUP_DIR.resolve() or not path.is_file():
        return False, "Backup wurde nicht gefunden."
    allowed = {p.name: p for p in (DB_FILE, USER_COLLECTION_FILE, COMMUNITY_FILE, TASK_QUEUE_FILE, SUPPORT_TICKETS_FILE, USER_CSV_FILE, NEW_USER_CSV_FILE, LOG_FILE)}
    try:
        with zipfile.ZipFile(path, "r") as archive:
            names = archive.namelist()
            if any(Path(item).name != item or item not in (set(allowed) | {"backup_manifest.json"}) for item in names):
                return False, "Backup enthält nicht erlaubte Dateipfade."
            manifest = json.loads(archive.read("backup_manifest.json").decode("utf-8"))
            payloads = {entry: archive.read(entry) for entry in names if entry in allowed}
        manifest_files = {entry.get("name"): entry for entry in manifest.get("files", []) if isinstance(entry, dict)}
        missing_from_archive = set(manifest_files) - set(payloads)
        if missing_from_archive:
            return False, "Backup ist unvollständig: " + ", ".join(sorted(missing_from_archive))
        for name, raw in payloads.items():
            if name.endswith(".json"):
                json.loads(raw.decode("utf-8"))  # Vor dem Schreiben vollständig validieren.
            expected_hash = manifest_files.get(name, {}).get("sha256")
            if expected_hash and hashlib.sha256(raw).hexdigest() != expected_hash:
                return False, f"Backup-Datei {name} ist beschädigt (SHA-256 stimmt nicht)."
        # Vor einer Wiederherstellung wird der gegenwärtige Stand gesichert.
        create_local_backup()
        for name, raw in payloads.items():
            target = allowed[name]
            target.parent.mkdir(parents=True, exist_ok=True)
            temp = target.with_suffix(target.suffix + ".restore.tmp")
            temp.write_bytes(raw)
            os.replace(temp, target)
        load_db()
        load_user_collection_data()
        load_community_data()
        SCRAPER_TASK_MANAGER.reload_jobs()
        rebuild_search_index()
        return True, f"Backup vom {manifest.get('created_at', 'unbekannten Zeitpunkt')} wurde wiederhergestellt. Vorheriger Stand wurde ebenfalls gesichert."
    except Exception as exc:
        logging.exception("Backup-Wiederherstellung fehlgeschlagen")
        return False, f"Backup konnte nicht wiederhergestellt werden: {exc}"


def rebuild_search_index(db_snapshot: dict[str, Any] | None = None) -> dict[str, int]:
    """Baut einen abgeleiteten SQLite-Suchindex aus den JSON-Masterdaten neu auf."""
    db = db_snapshot if isinstance(db_snapshot, dict) else load_db()
    with USER_COLLECTION_LOCK:
        profiles = copy.deepcopy(USER_COLLECTION_DATA.get("users", {}))
    SEARCH_INDEX_FILE.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(SEARCH_INDEX_FILE), timeout=20)
    try:
        connection.execute("PRAGMA busy_timeout=20000")
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS cards (card_id TEXT PRIMARY KEY, name TEXT NOT NULL, rarity TEXT, image_url TEXT, asset_id TEXT);
            CREATE TABLE IF NOT EXISTS decks (deck_id TEXT PRIMARY KEY, site_deck_id TEXT, name TEXT, streamer TEXT, is_event INTEGER, expected_cards INTEGER, visible_cards INTEGER);
            CREATE TABLE IF NOT EXISTS card_deck_refs (card_id TEXT, deck_id TEXT, slot_index INTEGER, PRIMARY KEY(card_id, deck_id, slot_index));
            CREATE TABLE IF NOT EXISTS profile_cards (uid TEXT, card_key TEXT, deck_id TEXT, slot_index INTEGER, name TEXT, rarity TEXT, owned INTEGER, quantity INTEGER, PRIMARY KEY(uid, card_key));
            CREATE INDEX IF NOT EXISTS idx_cards_name ON cards(name COLLATE NOCASE);
            CREATE INDEX IF NOT EXISTS idx_cards_rarity ON cards(rarity);
            CREATE INDEX IF NOT EXISTS idx_decks_streamer ON decks(streamer COLLATE NOCASE);
            CREATE INDEX IF NOT EXISTS idx_profile_cards_uid ON profile_cards(uid);
            CREATE INDEX IF NOT EXISTS idx_profile_cards_rarity ON profile_cards(uid, rarity);
            CREATE INDEX IF NOT EXISTS idx_profile_cards_owned ON profile_cards(uid, owned);
        """)
        with connection:
            connection.execute("DELETE FROM card_deck_refs")
            connection.execute("DELETE FROM profile_cards")
            connection.execute("DELETE FROM cards")
            connection.execute("DELETE FROM decks")
            cards = [c for c in db.get("cards", []) if isinstance(c, dict)]
            decks = [d for d in db.get("decks", []) if isinstance(d, dict)]
            connection.executemany(
                "INSERT OR REPLACE INTO cards(card_id,name,rarity,image_url,asset_id) VALUES(?,?,?,?,?)",
                [(clean_text(c.get("id")), clean_text(c.get("name")), clean_text(c.get("rarity")), clean_text(c.get("image_url")), clean_text(c.get("asset_id")))
                 for c in cards if clean_text(c.get("id"))]
            )
            connection.executemany(
                "INSERT OR REPLACE INTO decks(deck_id,site_deck_id,name,streamer,is_event,expected_cards,visible_cards) VALUES(?,?,?,?,?,?,?)",
                [(clean_text(d.get("id")), extract_site_deck_id(d), clean_text(d.get("name")), clean_text(d.get("streamer")), int(bool(d.get("is_event") or d.get("deck_type") == "event")), safe_int(d.get("expected_cards")), safe_int(d.get("visible_cards")))
                 for d in decks if clean_text(d.get("id"))]
            )
            refs = []
            for card in cards:
                cid = clean_text(card.get("id"))
                for ref in card.get("deck_refs", []) if isinstance(card.get("deck_refs"), list) else []:
                    if isinstance(ref, dict) and cid and clean_text(ref.get("deck_id")):
                        refs.append((cid, clean_text(ref.get("deck_id")), safe_int(ref.get("index"))))
            connection.executemany("INSERT OR IGNORE INTO card_deck_refs(card_id,deck_id,slot_index) VALUES(?,?,?)", refs)
            profile_rows = []
            for uid, record in profiles.items():
                if not isinstance(record, dict):
                    continue
                for card in _community_card_catalog(uid):
                    profile_rows.append((uid, card["card_key"], card["site_deck_id"], card["index"], card["name"], card["rarity"], int(card["owned"]), card["quantity"]))
            connection.executemany("INSERT OR REPLACE INTO profile_cards(uid,card_key,deck_id,slot_index,name,rarity,owned,quantity) VALUES(?,?,?,?,?,?,?,?)", profile_rows)
        return {"cards": len(cards), "decks": len(decks), "profile_cards": len(profile_rows)}
    finally:
        connection.close()


def schedule_search_index_rebuild(delay: float = 15.0) -> None:
    """Bündelt Indexupdates und verschiebt CPU-/Datenträgerarbeit bis die Scraper Ruhe haben."""
    global INDEX_REBUILD_TIMER
    def run() -> None:
        try:
            active = (bool(STATE.get("running")) or bool(USER_STATE.get("is_scraping"))
                      or bool(COLLECTION_SCRAPER_STATE.get("is_running")))
            if active:
                schedule_search_index_rebuild(20.0)
                return
            rebuild_search_index()
        except Exception:
            logging.exception("SQLite-Suchindex konnte nicht aktualisiert werden")
    with INDEX_REBUILD_LOCK:
        if INDEX_REBUILD_TIMER is not None:
            INDEX_REBUILD_TIMER.cancel()
        INDEX_REBUILD_TIMER = threading.Timer(max(5.0, delay), run)
        INDEX_REBUILD_TIMER.daemon = True
        INDEX_REBUILD_TIMER.name = "DropdexSearchIndexRebuild"
        INDEX_REBUILD_TIMER.start()


def database_integrity_check() -> dict[str, Any]:
    """Prüft JSON-Syntax, eindeutige IDs und lokale Sammlungsreferenzen."""
    try:
        rebuild_search_index()
    except Exception:
        logging.exception("SQLite-Suchindex konnte vor der Integritätsprüfung nicht aktualisiert werden")
    issues: list[str] = []
    checks: list[dict[str, Any]] = []
    parsed: dict[str, Any] = {}
    paths = {
        "kartenarchiv": DB_FILE, "profil_sammlungen": USER_COLLECTION_FILE,
        "community": COMMUNITY_FILE, "support": SUPPORT_TICKETS_FILE,
    }
    for label, path in paths.items():
        if not path.exists():
            checks.append({"name": label, "status": "nicht vorhanden", "records": 0})
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            parsed[label] = raw
            count = len(raw.get("cards", [])) + len(raw.get("decks", [])) if label == "kartenarchiv" and isinstance(raw, dict) else (len(raw.get("users", {})) if label == "profil_sammlungen" and isinstance(raw, dict) else (len(raw) if isinstance(raw, (list, dict)) else 0))
            checks.append({"name": label, "status": "OK", "records": count, "bytes": path.stat().st_size})
        except Exception as exc:
            issues.append(f"{path.name}: JSON-Fehler: {exc}")
            checks.append({"name": label, "status": "Fehler", "records": 0})
    db = parsed.get("kartenarchiv")
    if isinstance(db, dict):
        # load_db() liefert den nach starken IDs/Assets/Bild-Fingerprints normalisierten Stand.
        normalized_db = load_db()
        cards = normalized_db.get("cards", []) if isinstance(normalized_db.get("cards"), list) else []
        decks = normalized_db.get("decks", []) if isinstance(normalized_db.get("decks"), list) else []
        raw_cards = db.get("cards", []) if isinstance(db.get("cards"), list) else []
        expected = safe_int(normalized_db.get("expected_global_cards"))
        card_counts = catalog_card_counts(normalized_db)
        catalog_cards = card_counts["catalog_cards"] if ((normalized_db.get("stats") or {}).get("catalog_primary_deck_ids") or (normalized_db.get("stats") or {}).get("collection_catalog_ids")) else len(cards)
        candidate_report = card_same_name_duplicate_candidates(cards, limit=100)
        if expected and catalog_cards > expected:
            issues.append(
                f"Katalogkarten über Soll: {catalog_cards} eindeutig zugeordnet gegenüber {expected} global erwarteten Dropdex-Karten ({catalog_cards-expected} über Soll). Zusätzlich bleiben {card_counts['unassigned_cards']} Karten-Datensätze ohne aktive Deck-Zuordnung im Archiv und zählen nicht zur Katalog-Abdeckung."
            )
        elif card_counts["unassigned_cards"]:
            issues.append(
                f"{card_counts['unassigned_cards']} Karten-Datensätze haben keine Zuordnung zu einem aktuell bekannten Katalogdeck. Sie bleiben erhalten, zählen aber nicht zur Katalog-Abdeckung."
            )
        if candidate_report["groups"]:
            issues.append(
                f"{candidate_report['groups']} gleichnamige/gleich seltene Kandidatengruppen mit {candidate_report['possible_excess_records']} möglichen Mehrfacheinträgen gefunden. Diese sind nur Verdachtsfälle und werden nicht automatisch zusammengeführt."
            )
        checks.append({"name": "globale_karten", "status": "über Soll" if expected and catalog_cards > expected else "OK", "records": catalog_cards, "expected": expected, "raw_records": len(raw_cards), "unassigned": card_counts["unassigned_cards"]})
        checks.append({"name": "moegliche_kartenduplikate", "status": "manuelle Prüfung" if candidate_report["groups"] else "keine Kandidaten", "records": candidate_report["possible_excess_records"], "groups": candidate_report["groups"]})
        card_ids = [clean_text(c.get("id")) for c in cards if isinstance(c, dict) and c.get("id")]
        deck_sites = [extract_site_deck_id(d) for d in decks if isinstance(d, dict)]
        if len(card_ids) != len(set(card_ids)):
            issues.append(f"Kartenarchiv enthält {len(card_ids)-len(set(card_ids))} doppelte Karten-IDs.")
        real_deck_sites = [value for value in deck_sites if value]
        if len(real_deck_sites) != len(set(real_deck_sites)):
            issues.append(f"Kartenarchiv enthält {len(real_deck_sites)-len(set(real_deck_sites))} doppelte kanonische Deck-IDs.")
        known_deck_ids = {clean_text(d.get("id")) for d in decks if isinstance(d, dict)}
        missing_refs = 0
        for card in cards:
            if not isinstance(card, dict):
                continue
            for ref in card.get("deck_refs", []) if isinstance(card.get("deck_refs"), list) else []:
                if isinstance(ref, dict) and ref.get("deck_id") and clean_text(ref.get("deck_id")) not in known_deck_ids:
                    missing_refs += 1
        if missing_refs:
            issues.append(f"{missing_refs} Karten-Deck-Verknüpfungen zeigen auf nicht vorhandene Deck-Datensätze.")
    collections = parsed.get("profil_sammlungen")
    if isinstance(collections, dict) and not isinstance(collections.get("users", {}), dict):
        issues.append("Die Profil-Sammlungsdatei enthält kein gültiges users-Objekt.")
    if SEARCH_INDEX_FILE.exists():
        try:
            connection = sqlite3.connect(f"file:{SEARCH_INDEX_FILE.as_posix()}?mode=ro", uri=True, timeout=5)
            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
            index_cards = connection.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
            index_profiles = connection.execute("SELECT COUNT(DISTINCT uid) FROM profile_cards").fetchone()[0]
            connection.close()
            if integrity != "ok":
                issues.append(f"SQLite-Suchindex: {integrity}")
            checks.append({"name": "sqlite_suchindex", "status": integrity, "records": index_cards, "profiles": index_profiles, "bytes": SEARCH_INDEX_FILE.stat().st_size})
        except Exception as exc:
            issues.append(f"SQLite-Suchindex konnte nicht geprüft werden: {exc}")
            checks.append({"name": "sqlite_suchindex", "status": "Fehler", "records": 0})
    else:
        checks.append({"name": "sqlite_suchindex", "status": "wird beim App-Start erstellt", "records": 0})
    return {"ok": not issues, "issues": issues, "checks": checks, "checked_at": datetime.now().astimezone().isoformat(timespec="seconds")}


def create_support_ticket(payload: dict[str, Any], submitter: dict[str, Any] | None = None) -> tuple[bool, str, dict[str, Any] | None]:
    category = clean_text(payload.get("category"))[:60] or "Allgemein"
    severity = clean_text(payload.get("severity"))[:30] or "normal"
    title = clean_text(payload.get("title"))[:120]
    message = clean_text(payload.get("message"))[:3000]
    if not title or len(message) < 8:
        return False, "Bitte einen Titel und eine Beschreibung mit mindestens 8 Zeichen eingeben.", None
    ticket = {
        "id": "SUP-" + datetime.now().strftime("%y%m%d-") + secrets.token_hex(3).upper(),
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "category": category, "severity": severity, "title": title, "message": message,
        "status": "open", "version": APP_VERSION,
        "submitted_by": clean_text((submitter or {}).get("twitch_id")),
        "submitted_by_name": clean_text((submitter or {}).get("twitch_username")),
    }
    with SUPPORT_LOCK:
        SUPPORT_TICKETS.append(ticket)
        del SUPPORT_TICKETS[:-500]
        _atomic_json_write(SUPPORT_TICKETS_FILE, SUPPORT_TICKETS)
    return True, f"Supportbericht {ticket['id']} wurde lokal gespeichert.", ticket


def support_ticket_list() -> dict[str, Any]:
    with SUPPORT_LOCK:
        rows = copy.deepcopy(SUPPORT_TICKETS[-100:])
    rows.reverse()
    return {"items": rows, "total": len(SUPPORT_TICKETS)}


load_community_data()


# Preserve the complete 4.4 interface and extend it with the local community/admin tools.
_build_html_v44 = build_html

def build_html() -> str:
    html = _build_html_v44()
    nav_html = r'''<nav class="nav">
<div class="nav-label">ARCHIV</div>
<button class="active" data-tab="cards">🃏 <span>Alle Karten</span></button>
<button data-tab="decks">▤ <span>Decks & Streamer</span></button>
<button data-tab="new">✨ <span>Neue Karten</span></button>
<div class="nav-label">USER & COMMUNITY</div>
<button data-tab="users">👥 <span>Alle User</span></button>
<button data-tab="myprofile">👤 <span>Mein Profil</span></button>
<button data-tab="analytics">📊 <span>Sammlungsanalyse</span></button>
<button data-tab="trade">🔄 <span>Tausch-Finder</span></button>
<button data-tab="wishlist">⭐ <span>Wunschlisten</span></button>
<button data-tab="marketplace">🛍️ <span>Tauschbörse</span></button>
<button data-tab="safety">🛡️ <span>Tausch-Sicherheit</span></button>
<button data-tab="watchlist">👁 <span>Streamer-Watchlist</span></button>
<button data-tab="events">🎪 <span>Event-Tracker</span></button>
<button data-tab="groupcompare">👥 <span>Gruppenvergleich</span></button>
<button data-tab="tradechains">🔁 <span>Tauschketten</span></button>
<button data-tab="deckplanner">🧭 <span>Deck-Fertigsteller</span></button>
<button data-tab="history">📈 <span>Sammlungsverlauf</span></button>
<button data-tab="demand">📡 <span>Nachfrage-Radar</span></button>
<button data-tab="alerts">🔔 <span>Sammlungs-Alarme</span></button>
<div class="nav-label" id="adminNavLabel">ADMIN / MODERATION</div>
<button data-tab="account-access">🔐 <span>Zugänge & Freigaben</span></button>
<button data-tab="admin-users">🛡️ <span>User-Admin</span></button>
<button data-tab="admin-monitor">⚙️ <span>Scraper & Monitoring</span></button>
<button data-tab="admin-backup">💾 <span>Datenbank & Backups</span></button>
<button data-tab="about">🔌 <span>Browser / Sync</span></button>
<div class="nav-label" id="supportNavLabel">SUPPORT</div>
<button data-tab="support">🧰 <span>Support & Diagnose</span></button>
</nav>'''
    html = re.sub(r'<nav class="nav">.*?</nav>', nav_html, html, count=1, flags=re.S)
    html = html.replace('.side{background:', '.side{overflow-y:auto;scrollbar-width:thin;background:', 1)
    extra_css = r'''
.nav-label{font-size:10px;font-weight:800;letter-spacing:1.2px;color:#667590;padding:10px 12px 2px;margin-top:3px}.nav button{font-size:13px}.nav button span{font-size:13px}
.feature-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}.feature-card{background:linear-gradient(145deg,#172135,#121a2a);border:1px solid var(--line);border-radius:14px;padding:15px;min-width:0}.feature-card .k{font-size:11px;color:var(--muted)}.feature-card b{display:block;font-size:23px;margin-top:5px}.feature-card small{display:block;color:var(--muted);margin-top:4px}.community-table{width:100%;border-collapse:collapse;min-width:680px;font-size:12px}.community-table th,.community-table td{padding:10px;border-bottom:1px solid var(--line);text-align:left}.community-table th{color:#aab8d0;background:#172135}.community-table tr:last-child td{border-bottom:0}.community-list{display:grid;gap:9px}.community-item{border:1px solid var(--line);background:#151e30;border-radius:12px;padding:12px;display:flex;justify-content:space-between;align-items:center;gap:12px}.community-item-main{min-width:0}.community-item-main b{display:block;font-size:13px}.community-item-main small{display:block;color:var(--muted);margin-top:4px;line-height:1.5}.community-form{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.community-form label{display:grid;gap:6px;color:var(--muted);font-size:12px}.community-form input,.community-form select,.community-form textarea{width:100%;background:#0e1524;border:1px solid var(--line);border-radius:10px;padding:10px 12px;color:var(--text);outline:none}.community-form textarea{min-height:90px;resize:vertical}.wide{grid-column:1/-1}.check-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;max-height:380px;overflow:auto}.check-user{display:flex;gap:8px;align-items:center;border:1px solid var(--line);background:#151e30;border-radius:9px;padding:9px;font-size:12px}.check-user input{accent-color:var(--accent)}.admin-row-note{width:100%;min-width:120px;background:#0e1524;border:1px solid var(--line);border-radius:8px;padding:7px;color:var(--text)}.log-box{white-space:pre-wrap;overflow:auto;max-height:390px;background:#080d16;border:1px solid var(--line);border-radius:10px;padding:12px;color:#aab8d0;font:11px/1.6 Consolas,monospace}.section-help{color:var(--muted);font-size:12px;line-height:1.6;margin:0 0 13px}.community-actions{display:flex;gap:8px;flex-wrap:wrap;align-items:center}.community-actions select,.community-actions input{background:#0e1524;border:1px solid var(--line);border-radius:10px;padding:10px;color:var(--text)}.marketplace-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px}.market-offer-card{display:flex;gap:13px;border:1px solid var(--line);background:#151e30;border-radius:13px;padding:12px;min-width:0}.market-offer-art{width:82px;height:116px;object-fit:cover;flex:0 0 82px;border-radius:9px;background:#0d1421;border:1px solid var(--line)}.market-offer-placeholder{width:82px;height:116px;flex:0 0 82px;border-radius:9px;display:grid;place-items:center;background:#0d1421;color:#8795ad;font-size:30px}.market-offer-info{min-width:0;flex:1}.market-offer-info b{display:block;font-size:14px;margin-bottom:5px}.market-offer-meta{font-size:11px;color:var(--muted);line-height:1.55}.market-offer-actions{display:flex;gap:7px;align-items:center;flex-wrap:wrap;margin-top:9px}.market-missing-tag{display:inline-block;border:1px solid #286b5b;background:#14362f;color:#72e0c7;border-radius:30px;padding:3px 7px;font-size:10px;margin-left:5px}.marketplace-grid img{display:block}.rarity-pill{display:inline-block;border:1px solid var(--line);border-radius:999px;padding:3px 8px;font-size:10px;color:#d4def0}.market-match-box{margin-top:10px;padding:9px;border:1px solid #334563;background:#101a2b;border-radius:10px}.market-match-title{font-size:11px;color:#b9c8df;font-weight:700;margin-bottom:7px}.market-match-row{display:flex;align-items:center;gap:8px;padding:7px 0;border-top:1px solid #26334a}.market-match-row:first-of-type{border-top:0}.market-match-row img{width:34px;height:46px;object-fit:cover;border-radius:5px}.market-match-row .meta{flex:1;min-width:0}.market-stale{display:inline-block;border:1px solid #805a21;background:#3a2a12;color:#ffd98b;border-radius:30px;padding:3px 7px;font-size:10px}.market-saved{border-color:#7560b8!important;color:#d6c9ff!important}.market-plan-card{border:1px solid var(--line);background:#151e30;border-radius:12px;padding:12px}.market-plan-sides{display:grid;grid-template-columns:1fr auto 1fr;gap:10px;align-items:center}.market-plan-card img{width:42px;height:58px;object-fit:cover;border-radius:6px;vertical-align:middle;margin-right:8px}.market-plan-side{display:flex;align-items:center;min-width:0;font-size:12px}.market-plan-actions{display:flex;gap:7px;flex-wrap:wrap;margin-top:10px}.status-open{color:#72e0c7}.status-muted{color:#aab8d0}.danger{border-color:#71404a!important;color:#ffaaaa!important}.muted-link{color:var(--blue);text-decoration:none}.admin-summary{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin-bottom:14px}
@media print{.side,.top .actions,button,.community-actions{display:none!important}.app{display:block}.main{padding:0;background:#fff;color:#111}.panel,.feature-card,.community-item{background:#fff!important;color:#111!important;border:1px solid #ccc!important;break-inside:avoid}.sub,.section-help,.community-item-main small{color:#444!important}body{background:#fff!important;color:#111!important}.community-table th{background:#eee!important;color:#111!important}}
@media(max-width:1100px){.feature-grid,.admin-summary{grid-template-columns:repeat(2,minmax(0,1fr))}.check-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:760px){.community-form{grid-template-columns:1fr}.wide{grid-column:auto}.feature-grid,.admin-summary,.check-grid{grid-template-columns:1fr}}
'''
    scraper_ui_css = r'''
.scraper-intro{display:flex;gap:14px;align-items:flex-start;padding:16px;border:1px solid #35456a;border-radius:14px;background:linear-gradient(135deg,#182744,#151c31);margin-bottom:14px}
.scraper-intro-icon{width:42px;height:42px;flex:0 0 42px;border-radius:12px;background:#293b61;display:grid;place-items:center;font-size:22px}
.scraper-intro strong{display:block;font-size:15px;margin-bottom:4px}.scraper-intro p{margin:0;color:var(--muted);font-size:12px;line-height:1.55}
.scraper-section-title{display:flex;align-items:center;gap:9px;margin:0 0 6px;font-size:15px}.scraper-stepno{width:25px;height:25px;border-radius:50%;background:#29385a;color:#cdd7ff;display:grid;place-items:center;font-weight:800;font-size:12px}
.scraper-choice-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin-top:12px}
.scraper-choice{border:1px solid var(--line);border-radius:13px;background:#141d2e;padding:13px;min-width:0}.scraper-choice h3{font-size:13px;margin:0 0 5px}.scraper-choice p{font-size:11px;color:var(--muted);line-height:1.5;margin:0 0 10px;min-height:34px}
.scraper-choice .check-grid{display:grid;grid-template-columns:1fr;gap:7px;max-height:none;overflow:visible}.scraper-choice .check-user{background:#101827;padding:8px 9px;min-height:38px;line-height:1.4}
.scraper-choice .check-user input{width:15px;height:15px;flex:0 0 15px}
.scraper-choice .choice-note{font-size:10px;color:#8291ad;margin-top:9px;line-height:1.5}
.scraper-selection-actions{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:15px;padding-top:13px;border-top:1px solid var(--line)}
.scraper-selection-count{margin-left:auto;color:#b8c5dd;font-size:12px;padding:7px 10px;border-radius:9px;background:#101827;border:1px solid var(--line)}
.scraper-flow{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin:12px 0 16px}.scraper-flow-card{border:1px solid var(--line);border-radius:13px;background:#141d2e;padding:13px}.scraper-flow-card h3{font-size:13px;margin:0 0 5px}.scraper-flow-card p{color:var(--muted);font-size:11px;line-height:1.5;margin:0}.scraper-flow-card .flow-icon{font-size:20px;margin-bottom:8px}
.scraper-worker{border:1px solid var(--line);border-radius:15px;background:linear-gradient(145deg,#172135,#121a2a);padding:17px;margin:12px 0}.scraper-worker-head{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap}.scraper-worker-title{display:flex;align-items:center;gap:10px}.scraper-worker-icon{width:38px;height:38px;display:grid;place-items:center;border-radius:11px;background:#263451;font-size:19px}.scraper-worker-title h3{margin:0 0 3px;font-size:15px}.scraper-worker-title p{margin:0;font-size:11px;color:var(--muted);line-height:1.4}.scraper-live-state{display:inline-flex;align-items:center;gap:7px;font-size:11px;color:#aab8d0;padding:6px 9px;border:1px solid var(--line);border-radius:999px;background:#0f1726}.scraper-worker .user-actions{margin-top:13px}.scraper-worker .progress-wrap{margin:13px 0 8px!important}.scraper-worker-details{background:#0f1726;border:1px solid #26334a;border-radius:10px;padding:10px 12px;color:#aebbd1;font-size:11px;line-height:1.6;margin-top:10px}.scraper-explain{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:9px;margin-top:10px}.scraper-explain div{font-size:11px;line-height:1.5;color:var(--muted);padding:9px 10px;border-radius:9px;background:#101827}.scraper-explain b{color:#dbe5f6;display:block;margin-bottom:2px}
.catalog-mini{border:1px solid var(--line);border-radius:12px;padding:13px;background:#101827;margin-top:12px}.catalog-mini-head{display:flex;justify-content:space-between;align-items:center;gap:10px}.catalog-mini-head b{font-size:13px}.catalog-mini-text{font-size:11px;color:var(--muted);margin-top:7px;line-height:1.5}
.scraper-legend{display:flex;gap:14px;flex-wrap:wrap;font-size:10px;color:var(--muted);margin-top:10px}.scraper-legend span{display:inline-flex;align-items:center;gap:5px}.scraper-legend i{width:7px;height:7px;border-radius:50%;display:inline-block;background:#71809a}.scraper-legend .ok{background:#48d0a6}.scraper-legend .warn{background:#e5b85c}.scraper-legend .err{background:#f07878}
@media(max-width:1050px){.scraper-choice-grid,.scraper-flow{grid-template-columns:1fr}.scraper-choice p{min-height:0}}@media(max-width:760px){.scraper-explain{grid-template-columns:1fr}.scraper-selection-count{margin-left:0;width:100%}.scraper-intro{padding:12px}}

.scraper-quick-panel{border:1px solid var(--line);border-radius:15px;background:#111a2a;padding:16px;margin:12px 0}.scraper-quick-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin-top:12px}.scraper-quick-card{position:relative;text-align:left;display:flex;flex-direction:column;align-items:flex-start;gap:7px;min-height:142px;padding:13px;border:1px solid #33425d;border-radius:12px;background:#172236;color:var(--text);white-space:normal}.scraper-quick-card:hover{border-color:var(--accent);transform:translateY(-1px)}.scraper-quick-card .quick-icon{font-size:23px}.scraper-quick-card b{font-size:12px;line-height:1.35}.scraper-quick-card small{font-size:10px;line-height:1.5;color:var(--muted);font-weight:400}.scraper-quick-card.recommended{border-color:#5b63a0;background:linear-gradient(145deg,#202a4a,#172236)}.quick-tag{font-size:9px;color:#c5caff;border:1px solid #535e9a;background:#30385f;border-radius:99px;padding:3px 7px}.scraper-preview{margin-top:12px;padding:10px 12px;border:1px solid #2b3b58;background:#0d1523;border-radius:10px;color:#c3cee2;font-size:11px;line-height:1.55}.scraper-advanced{margin:12px 0 0;border:1px solid var(--line);border-radius:11px;background:#101827;padding:10px 12px}.scraper-advanced summary{cursor:pointer;color:#cbd6eb;font-size:12px;font-weight:650;outline:none}.scraper-advanced[open] summary{margin-bottom:12px}.scraper-global-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:12px 0}.scraper-global-actions .scraper-selection-count{margin-left:auto}
@media(max-width:1050px){.scraper-quick-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}@media(max-width:760px){.scraper-quick-grid{grid-template-columns:1fr}.scraper-global-actions .scraper-selection-count{margin-left:0;width:100%}}

'''
    html = html.replace('</style>', extra_css + scraper_ui_css + '</style>', 1)

    # Move the scraper control cards from the general user list into Admin > Monitoring.
    start_marker = '<div class="panel">\n <div class="user-state-line"><div><h2 style="margin:0 0 5px">Dropdex User-Scraper'
    control_start = html.find(start_marker)
    control_end = html.find('<div class="user-panel-grid">', control_start) if control_start >= 0 else -1
    scraper_controls = ""
    if control_start >= 0 and control_end > control_start:
        html = html[:control_start] + html[control_end:]

    scraper_controls = r'''
<div class="scraper-intro"><div class="scraper-intro-icon">🧭</div><div><strong>Deine einfache Scraper-Zentrale</strong><p>Du musst keine technischen Einstellungen kennen. Wähle einfach eine Aufgabe aus. Die App stellt die passenden Suchbereiche für dich ein. <b>Es startet weiterhin nichts automatisch</b> – erst nach deinem Klick auf „Ausgewählte Suche starten“.</p></div></div>
<div class="scraper-quick-panel">
 <div class="scraper-section-title"><span class="scraper-stepno">1</span><h2 style="margin:0">Was möchtest du erledigen?</h2></div>
 <div class="scraper-quick-grid">
  <button class="scraper-quick-card" onclick="selectSearchPreset('catalog')"><span class="quick-icon">🃏</span><b>Decks & Karten aktualisieren</b><small>Normale Decks, Eventdecks und Streamer-Zuordnungen erneuern.</small></button>
  <button class="scraper-quick-card" onclick="selectSearchPreset('users')"><span class="quick-icon">👤</span><b>Neue User finden</b><small>Öffentliche Dropdex-Quellen nach neuen Profilen durchsuchen.</small></button>
  <button class="scraper-quick-card" onclick="selectSearchPreset('collections')"><span class="quick-icon">🗂️</span><b>Sammlungen prüfen</b><small>Bekannte Profile auf Besitz, fehlende Karten und Dubletten prüfen.</small></button>
  <button class="scraper-quick-card recommended" onclick="selectSearchPreset('all')"><span class="quick-icon">✨</span><b>Kompletten Abgleich</b><small>Katalog, neue User und Sammlungen vorbereiten.</small><span class="quick-tag">Alles vorbereiten</span></button>
 </div>
 <div class="scraper-preview" id="searchSelectionPreview">Noch keine Suche ausgewählt. Wähle oben eine Aufgabe oder passe die Bereiche unten selbst an.</div>
</div>
<div class="scraper-flow">
 <div class="scraper-flow-card"><div class="flow-icon">1️⃣</div><h3>Auswahl treffen</h3><p>Lege fest, ob Dropdex-Decks, neue User oder persönliche Sammlungen geprüft werden sollen.</p></div>
 <div class="scraper-flow-card"><div class="flow-icon">2️⃣</div><h3>Suche starten</h3><p>Der Startknopf startet nur die angehakten Bereiche. Nicht ausgewählte Scraper bleiben aus.</p></div>
 <div class="scraper-flow-card"><div class="flow-icon">3️⃣</div><h3>Fortschritt ansehen</h3><p>Hier siehst du, was gerade läuft, wie weit es ist und ob etwas Aufmerksamkeit braucht.</p></div>
</div>
<div class="scraper-worker" id="userScraperWorker">
 <div class="scraper-worker-head"><div class="scraper-worker-title"><div class="scraper-worker-icon">👤</div><div><h3>1. User-Finder</h3><p>Entdeckt neue Dropdex-Profile und ergänzt Benutzernamen.</p></div></div><div class="scraper-live-state"><i id="userStatusDot" class="dot"></i><span id="userStatusLabel">Nicht gestartet</span></div></div>
 <div class="catalog-mini-text" id="userStatusText">Bereit. Der User-Finder startet erst, wenn du ihn auswählst und ausdrücklich startest.</div>
 <div class="progress-wrap" style="height:8px"><div id="userRunProgress" class="progress"></div></div>
 <div class="user-actions"><button id="userStartBtn" class="primary" onclick="startUserScraper()">▶ User-Finder starten</button><button id="userStopBtn" onclick="stopUserScraper()" disabled>■ User-Finder stoppen</button><button onclick="downloadUserCsv()">↓ User-CSV</button><button onclick="downloadNewUserCsv()">↓ Neue User-CSV</button><button onclick="openExternal('https://dropdex.de/de/bestenliste?tab=stats')">↗ Quellen öffnen</button></div>
 <div class="scraper-explain"><div><b>Was wird gesucht?</b>Profile aus Statistikseite, Bestenliste und Startseite – je nach deiner Auswahl.</div><div><b>Was passiert danach?</b>Gefundene Profil-IDs werden gespeichert. Die Sammlung wird nur geprüft, wenn du den Sammlungs-Scraper ebenfalls auswählst.</div></div>
 <div class="scraper-worker-details" id="userScraperError">Noch kein Lauf gestartet.</div>
</div>
<div class="scraper-worker" id="collectionScraperControl">
 <div class="scraper-worker-head"><div class="scraper-worker-title"><div class="scraper-worker-icon">🗂️</div><div><h3>2. Sammlungs-Finder</h3><p>Prüft die öffentlichen Sammlungen der gefundenen Profile – unabhängig vom User-Finder.</p></div></div><div class="scraper-live-state"><i id="collectionScraperDot" class="dot"></i><span id="collectionScraperLabel">Nicht gestartet</span></div></div>
 <div class="catalog-mini-text" id="collectionScraperText">Bereit. Du kannst alle Profile prüfen lassen oder einzelne Profile in User-Admin gezielt anstoßen.</div>
 <div class="progress-wrap" style="height:8px"><div id="collectionScraperProgress" class="progress"></div></div>
 <div class="user-actions"><button id="collectionStartBtn" class="primary" onclick="startCollectionScraper()">▶ Sammlungs-Finder starten</button><button id="collectionStopBtn" onclick="stopCollectionScraper()" disabled>■ Sammlungs-Finder stoppen</button><button onclick="queueAllCollections()">↻ Alle bekannten Sammlungen einplanen</button></div>
 <div class="scraper-explain"><div><b>Was wird geprüft?</b>Decks, vorhandene Karten, fehlende Plätze und nachweisbare Dubletten jedes Profils.</div><div><b>Wichtig</b>Unbekannte oder nicht vollständig geladene Karten werden nicht als fehlend gewertet.</div></div>
 <div class="scraper-worker-details" id="collectionScraperDetails">Sammlungsprüfungen stehen noch aus.</div>
</div>
<div class="scraper-worker" id="catalogScraperWorker">
 <div class="scraper-worker-head"><div class="scraper-worker-title"><div class="scraper-worker-icon">🃏</div><div><h3>3. Deck- & Kartenkatalog</h3><p>Liest den offiziellen Katalog mit normalen Decks, Eventdecks und Streamer-Profilen.</p></div></div><div class="scraper-live-state"><i id="catalogScraperDot" class="dot"></i><span id="catalogScraperLabel">Status wird geladen</span></div></div>
 <div class="catalog-mini-text" id="catalogScraperText">Wartet auf deinen Startbefehl. Die Suche verwendet nur die oben aktivierten Katalogbereiche.</div>
 <div class="progress-wrap" style="height:8px"><div id="catalogScraperProgress" class="progress"></div></div>
 <div class="user-actions"><button class="primary" onclick="syncNow()">▶ Katalogsuche starten</button><button onclick="refreshScraperDashboard()">Status aktualisieren</button></div>
 <div class="scraper-explain"><div><b>Was wird gespeichert?</b>Eindeutige Deck-IDs, Streamer-Zuordnung, Event-Kennzeichnung und globale Karteninformationen.</div><div><b>Wie erkenne ich Fortschritt?</b>Seiten und gefundene eindeutige Decks werden angezeigt. Eventdecks werden nicht doppelt gezählt.</div></div>
</div>

'''

    sections = r'''<section id="myProfileView" class="hidden">
 <div class="panel"><h2 style="margin-top:0">👤 Mein Dropdex-Profil</h2><p class="section-help">Hinterlege dein eigenes Dropdex-Profil einmalig. Es wird automatisch als Profil A im Tausch-Finder und als dein Profil in der Tauschbörse, Wunschliste und weiteren Community-Funktionen verwendet. Du kannst es bei einzelnen Vergleichen weiterhin ändern.</p><div class="community-form"><label class="wide">Dein eigenes Dropdex-Profil<select id="myProfileSelect"><option value="">Profil auswählen …</option></select></label><div class="wide community-actions"><button class="primary" onclick="saveMyProfile()">✓ Mein Profil speichern</button><button onclick="loadMyProfileSetting()">↻ Profile aktualisieren</button></div></div><div id="myProfileStatus" class="info" style="margin-top:12px">Noch kein eigenes Profil hinterlegt.</div></div>
 <div class="panel"><h3>Wo wird dein Profil verwendet?</h3><div class="feature-grid"><div class="feature-card"><span class="k">Tausch-Finder</span><b>Profil A</b><small>Dein Profil ist automatisch vorausgewählt.</small></div><div class="feature-card"><span class="k">Tauschbörse</span><b>Anbieter / Filter</b><small>Dein Profil wird für eigene Angebote und "Fehlt mir" verwendet.</small></div><div class="feature-card"><span class="k">Community</span><b>Wunschliste & Analyse</b><small>Dein Profil wird als erste Auswahl eingesetzt.</small></div></div></div>
</section>
<section id="analyticsView" class="hidden">
 <div class="panel"><h2 style="margin-top:0">📊 Sammlungs-Vollständigkeit</h2><p class="section-help">Besitz, fehlende Plätze, Dubletten und Fortschritt pro Seltenheit werden aus dem letzten Sammlungs-Scrape berechnet. Unvollständige Profile bleiben entsprechend markiert.</p><div class="community-actions"><select id="analyticsProfile" onchange="loadAnalytics()"><option value="">Profil auswählen …</option></select><button class="primary" onclick="loadAnalytics()">Analyse laden</button></div><div id="analyticsSummary" class="feature-grid" style="margin-top:14px"><div class="empty">Bitte ein Profil auswählen.</div></div></div>
 <div class="panel"><h3>Fortschritt nach Seltenheit</h3><div class="user-table-wrap"><table class="community-table"><thead><tr><th>Seltenheit</th><th>Besitzt</th><th>Fehlt</th><th>Dubletten</th></tr></thead><tbody id="analyticsRarityRows"><tr><td colspan="4">Noch keine Analyse.</td></tr></tbody></table></div></div>
 <div class="panel"><h3>Deck-Fortschritt</h3><div class="user-table-wrap"><table class="community-table"><thead><tr><th>Deck</th><th>Typ</th><th>Besitzt</th><th>Fehlt</th><th>Fortschritt</th></tr></thead><tbody id="analyticsDeckRows"><tr><td colspan="5">Noch keine Analyse.</td></tr></tbody></table></div></div>
</section>
<section id="wishlistView" class="hidden">
 <div class="panel"><h2 style="margin-top:0">⭐ Wunschlisten pro Streamer</h2><p class="section-help">Wähle ein Profil. Die Kandidatenliste enthält nur Kartenplätze, die im gespeicherten Scan ausdrücklich als fehlend erkannt wurden.</p><div class="community-form"><label>Streamer-Profil<select id="wishlistProfile" onchange="loadWishlist()"><option value="">Profil auswählen …</option></select></label><label>Fehlende Karte<select id="wishlistCandidate"><option value="">Erst Profil auswählen …</option></select></label><div class="wide community-actions"><button class="primary" onclick="addWishlistCard()">＋ Auf Wunschliste setzen</button><button onclick="loadWishlist()">↻ Aktualisieren</button></div></div><div id="wishlistStatus" class="sub" style="margin-top:10px">Wunschliste wird lokal auf diesem PC verwaltet.</div></div>
 <div class="panel"><h3>Gesuchte Karten</h3><div id="wishlistItems" class="community-list"><div class="empty">Noch kein Profil ausgewählt.</div></div></div>
</section>
<section id="marketplaceView" class="hidden">
 <div class="panel"><h2 style="margin-top:0">🛍️ Community-Tauschbörse</h2><p class="section-help">Sieh dir die angebotenen Karten direkt mit Bild an. Du kannst alle Angebote durchsuchen oder nur Karten anzeigen, die deinem eigenen Profil nachweislich fehlen.</p><div class="info" id="marketplaceSelfProfileInfo">Dein eigenes Profil wird geladen …</div><div class="community-form"><label>Anbieter-Profil<select id="offerProfile" onchange="loadOfferCandidates()"><option value="">Mein Profil wird geladen …</option></select></label><label>Dubletten-Karte<select id="offerCard"><option value="">Profil auswählen …</option></select></label><label>Anzahl abzugeben<input id="offerQuantity" type="number" min="1" max="99" value="1"></label><label>Hinweis (optional)<input id="offerNote" maxlength="300" placeholder="z. B. Suche Epic aus Eventdeck"></label><div class="wide community-actions"><button class="primary" onclick="publishOffer()">＋ Tausch-Angebot veröffentlichen</button><button onclick="loadOfferCandidates()">↻ Dubletten neu laden</button></div></div><div id="marketplaceStatus" class="sub" style="margin-top:10px"></div></div>
 <div class="panel"><h3>🔎 Angebote durchsuchen</h3><div class="toolbar"><input id="marketplaceSearch" placeholder="Kartenname, Deck oder Anbieter suchen …" oninput="debouncedMarketplaceSearch()"><select id="marketplaceCardFilter" onchange="loadMarketplace()"><option value="all">Alle Angebote</option><option value="missing">Nur Karten, die mir fehlen</option><option value="saved">Meine gemerkten Angebote</option><option value="mine">Meine eigenen Angebote</option></select><select id="marketplaceRarity" onchange="loadMarketplace()"><option value="">Alle Seltenheiten</option><option value="COMMON">Common</option><option value="UNCOMMON">Uncommon</option><option value="RARE">Rare</option><option value="EPIC">Epic</option><option value="LEGENDARY">Legendary</option><option value="SHINY">Shiny</option></select><button onclick="clearMarketplaceFilters()">Filter zurücksetzen</button></div><div id="marketplaceFilterSummary" class="resultline">Alle aktiven Angebote werden angezeigt.</div></div>
 <div class="panel"><h3>Aktive Angebote</h3><div id="marketplaceItems" class="marketplace-grid"><div class="empty">Noch keine Angebote vorhanden.</div></div></div>
 <div class="panel"><h3>📌 Meine Tauschvormerkungen</h3><p class="section-help">Hier verwaltest du lokal geplante Tauschgeschäfte. Eine Vormerkung sendet keine Nachricht an den anderen Streamer und führt keinen Tausch automatisch aus.</p><div id="marketplacePlans" class="community-list"><div class="empty">Noch keine Tauschvormerkungen.</div></div></div>
</section>
<section id="watchlistView" class="hidden">
 <div class="panel"><h2 style="margin-top:0">👁 Streamer-Watchlist</h2><p class="section-help">Beobachte ausgewählte Profile. Die App zeigt Änderungen, sobald der eigenständige Sammlungs-Scraper die nächste Prüfung abgeschlossen hat.</p><div class="community-actions"><select id="watchProfile"><option value="">Streamer auswählen …</option></select><button class="primary" onclick="addWatchProfile()">＋ Beobachten</button><button onclick="loadWatchlist()">↻ Aktualisieren</button></div></div>
 <div class="panel"><h3>Beobachtete Streamer</h3><div id="watchlistItems" class="community-list"><div class="empty">Noch keine Streamer auf der Watchlist.</div></div></div>
</section>
<section id="eventsView" class="hidden">
 <div class="panel"><h2 style="margin-top:0">🎪 Event-Tracker</h2><p class="section-help">Zeigt Event-Decks, die der öffentliche Katalog bereits als Eventdeck erkannt hat. Beginn- und Enddaten werden nur angezeigt, wenn Dropdex sie tatsächlich liefert; es werden keine Termine geraten.</p><div class="community-actions"><button class="primary" onclick="loadEvents()">↻ Eventdaten aktualisieren</button><button onclick="openExternal('https://dropdex.de/de/decks?tab=events')">↗ Dropdex Events öffnen</button></div><div id="eventSummary" class="feature-grid" style="margin-top:14px"></div></div>
 <div id="eventGroups" class="community-list"></div>
</section>
<section id="groupcompareView" class="hidden">
 <div class="panel"><h2 style="margin-top:0">👥 Mehrfach-Profilvergleich</h2><p class="section-help">Wähle 2 bis 10 Profile. Die App berechnet die gegenseitigen Tauschmöglichkeiten für jedes Profilpaar und sortiert die aussichtsreichsten Kombinationen nach passenden Tauschen. Paarvergleiche sind Alternativen: dieselbe Dublette kann bei mehreren Partnern auftauchen und ist nicht mehrfach gleichzeitig verfügbar.</p><div id="groupProfileChecks" class="check-grid"><div class="empty">Profile werden geladen …</div></div><div class="community-actions" style="margin-top:13px"><button class="primary" onclick="runGroupCompare()">🔍 Gruppe vergleichen</button><button onclick="loadGroupProfiles()">Alle Profile neu laden</button></div><div id="groupCompareStatus" class="sub" style="margin-top:10px"></div></div>
 <div class="panel"><h3>Beste Tauschpartner innerhalb der Gruppe</h3><div id="groupCompareResults" class="community-list"><div class="empty">Noch kein Gruppenvergleich.</div></div></div>
</section>
<section id="tradechainsView" class="hidden">
 <div class="panel"><h2 style="margin-top:0">🔁 Intelligenter Tauschketten-Finder</h2><p class="section-help">Sucht geschlossene 3- bis 5-Personen-Tauschkreise. Jede Person gibt eine bestätigte Dublette ab und erhält eine Karte, die ihr nachweislich fehlt. Seltenheiten bleiben innerhalb einer Kette identisch.</p><div id="chainProfileChecks" class="check-grid"><div class="empty">Profile werden geladen …</div></div><div class="community-actions" style="margin-top:12px"><label class="sub">Maximale Kettenlänge <select id="chainMaxLength"><option value="3">3 Profile</option><option value="4" selected>4 Profile</option><option value="5">5 Profile</option></select></label><button class="primary" onclick="runTradeChains()">🔍 Tauschketten suchen</button><button onclick="loadChainProfiles()">Profile neu laden</button></div><div id="chainStatus" class="sub" style="margin-top:10px">Wähle mindestens drei Profile aus.</div></div>
 <div class="panel"><h3>Gefundene Tauschketten</h3><div id="chainResults" class="community-list"><div class="empty">Noch keine Suche gestartet.</div></div></div>
</section>
<section id="deckplannerView" class="hidden">
 <div class="panel"><h2 style="margin-top:0">🧭 Deck-Fertigstellungs-Assistent</h2><p class="section-help">Wähle ein Profil und eines seiner erfassten Decks. Der Assistent sucht andere Profile, die fehlende Karten als bestätigte Dublette abgeben können.</p><div class="community-form"><label>Profil<select id="plannerProfile" onchange="loadPlannerDecks()"><option value="">Profil auswählen …</option></select></label><label>Deck<select id="plannerDeck"><option value="">Erst Profil auswählen …</option></select></label><div class="wide community-actions"><button class="primary" onclick="runDeckPlanner()">🧭 Deck vervollständigen</button><button onclick="loadPlannerDecks()">Decks aktualisieren</button></div></div><div id="plannerStatus" class="sub" style="margin-top:10px">Der Assistent zeigt auch, für welche fehlenden Karten aktuell kein Anbieter bekannt ist.</div></div>
 <div class="panel"><div id="plannerSummary" class="feature-grid"></div></div><div class="panel"><h3>Fehlende Karten und mögliche Anbieter</h3><div id="plannerResults" class="community-list"><div class="empty">Noch kein Deck ausgewählt.</div></div></div>
</section>
<section id="historyView" class="hidden">
 <div class="panel"><h2 style="margin-top:0">📈 Sammlungsverlauf</h2><p class="section-help">Zeigt die erste gespeicherte Basis und spätere Änderungen: neue Karten, verlorene Besitzstände, zusätzliche Dubletten und neue Decks. Unveränderte Scans werden nicht als künstliche Änderungen eingetragen.</p><div class="community-actions"><select id="historyProfile" onchange="loadCollectionHistory()"><option value="">Profil auswählen …</option></select><button class="primary" onclick="loadCollectionHistory()">Verlauf laden</button></div><div id="historyStatus" class="sub" style="margin-top:10px">Profil auswählen.</div></div>
 <div class="panel"><div id="historyItems" class="community-list"><div class="empty">Noch kein Verlauf geladen.</div></div></div>
</section>
<section id="demandView" class="hidden">
 <div class="panel"><h2 style="margin-top:0">📡 Karten-Nachfrage-Radar</h2><p class="section-help">Aggregiert explizit fehlende Kartenplätze und verfügbare Dubletten aus allen gespeicherten Profil-Sammlungen. Es werden keine Marktpreise erfunden und nicht geprüfte Plätze nicht als fehlend gewertet.</p><div class="community-actions"><select id="demandRarity"><option value="">Alle Seltenheiten</option><option>SHINY</option><option>LEGENDARY</option><option>EPIC</option><option>RARE</option><option>UNCOMMON</option><option>COMMON</option></select><button class="primary" onclick="loadDemandRadar()">↻ Radar aktualisieren</button></div><div id="demandSummary" class="feature-grid" style="margin-top:14px"></div></div>
 <div class="panel"><div class="user-table-wrap"><table class="community-table"><thead><tr><th>Karte</th><th>Seltenheit</th><th>Gesucht von</th><th>Dubletten verfügbar</th><th>Profile</th><th>Nachfrage / Angebot</th></tr></thead><tbody id="demandRows"><tr><td colspan="6">Radar noch nicht geladen.</td></tr></tbody></table></div></div>
</section>
<section id="alertsView" class="hidden">
 <div class="panel"><h2 style="margin-top:0">🔔 Automatische Sammlungs-Alarme</h2><p class="section-help">Lege einen Alarm für eine Karte fest, die einem Profil fehlt. Sobald ein anderer erfasster Streamer diese Karte als Dublette besitzt, erscheint eine lokale Benachrichtigung. Auch wenn das Zielprofil die Karte später bekommt, wird das gemeldet.</p><div class="community-form"><label>Profil<select id="alertProfile" onchange="loadAlertCandidates()"><option value="">Profil auswählen …</option></select></label><label>Gesuchte Karte<select id="alertCard"><option value="">Erst Profil auswählen …</option></select></label><div class="wide community-actions"><button class="primary" onclick="createAlertRuleUi()">＋ Alarm erstellen</button><button onclick="loadAlertsUi()">↻ Alarme aktualisieren</button></div></div><div id="alertStatus" class="sub" style="margin-top:10px"></div></div>
 <div class="panel"><h3>Aktive Alarmregeln</h3><div id="alertRules" class="community-list"><div class="empty">Noch keine Alarmregeln.</div></div></div>
 <div class="panel"><h3>Benachrichtigungen</h3><div id="alertEvents" class="community-list"><div class="empty">Noch keine Benachrichtigungen.</div></div></div>
</section>
<section id="safetyView" class="hidden">
 <div class="panel"><h2 style="margin-top:0">🛡️ Tausch-Sicherheit & Inventar</h2><p class="section-help">Hier siehst du den tatsächlichen Kartenbestand deines Profils. Eine Kopie bleibt geschützt; nur bestätigte Dubletten zählen als tauschbar. Vormerkungen und abgeschlossene Tausche werden von den freien Kopien abgezogen, bis ein neuer Scan den Bestand bestätigt.</p><div class="community-actions"><label class="sub">Profil <select id="safetyProfileSelect" onchange="loadSafetyCenter()"><option value="">Eigenes Profil wird geladen …</option></select></label><button class="primary" onclick="loadSafetyCenter()">↻ Sicherheitsprüfung aktualisieren</button><button onclick="exportSafetyInventory('csv')">↓ Inventar CSV</button><button onclick="exportSafetyInventory('xlsx')">↓ Inventar Excel</button><button onclick="exportSafetyInventory('json')">↓ Inventar JSON</button><button onclick="exportTradeHistory('csv')">↓ Tauschhistorie CSV</button><button onclick="exportTradeHistory('xlsx')">↓ Tauschhistorie Excel</button><button onclick="exportTradeHistory('json')">↓ Tauschhistorie JSON</button><button onclick="window.print()">🖨️ Als PDF drucken</button></div><div id="safetyStatus" class="info" style="margin-top:12px">Wähle dein Profil oder speichere es unter „Mein Profil“.</div><div id="safetySummary" class="feature-grid" style="margin-top:14px"><div class="empty">Noch keine Inventarprüfung geladen.</div></div></div>
 <div class="panel"><h3>📦 Kartenbestand auf Kopienebene</h3><p class="section-help">„Besitzt“ ist der von Dropdex erfasste Bestand. „Geschützt“ ist die letzte Kopie. „Reserviert“ ist bereits für einen Tausch gebunden. „Frei“ kann noch angeboten werden. Die Datenquelle und der letzte Scan werden mit angezeigt.</p><div class="user-table-wrap"><table class="community-table"><thead><tr><th>Karte / Deck</th><th>Seltenheit</th><th>Besitz</th><th>Geschützt</th><th>Dubletten</th><th>Reserviert</th><th>Frei</th><th>Prüfquelle</th></tr></thead><tbody id="safetyInventoryRows"><tr><td colspan="8">Noch keine Daten geladen.</td></tr></tbody></table></div></div>
 <div class="panel"><h3>🤝 Partner-Radar</h3><p class="section-help">Zeigt Anbieter, deren aktuelle Dubletten zu Karten passen, die deinem Profil nachweislich fehlen. Abgeschlossene Tausche zählen nur aus deiner lokalen Historie. Partner-Einstufung und Notizen bleiben privat auf diesem PC.</p><div id="partnerRadarNote" class="sub" style="margin-bottom:10px"></div><div id="partnerRadarRows" class="community-list"><div class="empty">Noch kein Partner-Radar geladen.</div></div></div>
 <div class="panel"><h3>📜 Tauschhistorie</h3><p class="section-help">Jeder Statuswechsel wird gespeichert, damit du später nachvollziehen kannst, wann ein Tausch vorgemerkt, kontaktiert, vereinbart, abgeschlossen oder abgebrochen wurde.</p><div id="tradeHistorySummary" class="feature-grid"></div><div class="user-table-wrap" style="margin-top:12px"><table class="community-table"><thead><tr><th>Datum</th><th>Partner</th><th>Du gibst</th><th>Du erhältst</th><th>Status</th></tr></thead><tbody id="tradeHistoryRows"><tr><td colspan="5">Noch keine Tauschhistorie vorhanden.</td></tr></tbody></table></div></div>
</section>
<section id="accountAccessView" class="hidden">
 <div class="panel">
  <h2 style="margin-top:0">🔐 Konto-Zugänge & Freigaben</h2>
  <p class="section-help">Hier verwaltest du Twitch-Konten der Tauschbörse. Neue Konten benötigen die Freigabe. Admins besitzen alle Rechte; Supporter dürfen normale Nutzer freigeben und moderieren, aber keine Rollen vergeben.</p>
  <div class="feature-grid" id="accountAccessSummary"><div class="feature-card"><span class="k">Konten</span><b>–</b></div></div>
  <div class="toolbar"><input id="accountAccessSearch" placeholder="Twitch-Name oder ID suchen …"><button id="accountAccessSearchButton">Suchen</button><button id="accountAccessRefreshButton">↻ Aktualisieren</button></div>
  <div id="accountAccessStatus" class="sub" style="margin:10px 0"></div>
  <div class="user-table-wrap"><table class="community-table">
   <thead><tr><th>Twitch-Konto</th><th>Rolle</th><th>Freigabe</th><th>Letzte Aktivität</th><th>Aktionen</th></tr></thead>
   <tbody id="accountAccessRows"><tr><td colspan="5">Lade Konten …</td></tr></tbody>
  </table></div>
 </div>
 <div class="panel" id="massRevokePanel">
  <h3>🚨 Massen-Freigabeentzug</h3>
  <p class="section-help">Entzieht allen Nicht-Admins die Freigabe. Admin-Konten bleiben ausgenommen. Diese Aktion ist ausschließlich für Admins verfügbar.</p>
  <label class="check-user"><input type="checkbox" id="confirmMassRevoke"> Ich bestätige, dass alle Nicht-Admins erneut freigegeben werden müssen.</label>
  <div class="community-actions" style="margin-top:10px"><button class="danger" id="massRevokeButton" disabled>Alle Freigaben entziehen</button></div>
 </div>
</section>
<section id="adminUsersView" class="hidden">
 <div class="panel"><h2 style="margin-top:0">🛡️ User-Administration</h2><p class="section-help">Jedes Profil kann hier einzeln und unabhängig vom User-Finder geprüft werden. „Sammlung separat prüfen“ stellt genau dieses Profil mit Vorrang in die eigene Sammlungs-Warteschlange; Ergebnis und letzter Prüfstatus bleiben direkt beim Profil gespeichert. Profile werden dadurch nicht von Dropdex verändert oder gesperrt.</p><div class="toolbar"><input id="adminUserSearch" placeholder="Username oder Profil-ID suchen …" oninput="debouncedAdminUsers()"><button onclick="loadAdminUsers()">Suchen</button><button onclick="downloadUserCsv()">↓ User-CSV</button></div><div class="resultline"><span id="adminUserCount">–</span><span>Jedes Profil einzeln prüfen · manuelle Prüfungen haben Vorrang</span></div></div>
 <div class="panel"><div class="user-table-wrap"><table class="community-table"><thead><tr><th>Priorität</th><th>Streamer</th><th>Sammlung</th><th>Deckzahl laut Dropdex / Sammlung</th><th>Notiz</th><th>Aktionen</th></tr></thead><tbody id="adminUserRows"><tr><td colspan="6">Lade User …</td></tr></tbody></table></div></div>
</section>
<section id="adminMonitorView" class="hidden">
 <div class="panel" id="searchControlPanel">
  <div class="scraper-section-title"><span class="scraper-stepno">A</span><h2 style="margin:0">Was soll Dropdex suchen?</h2></div>
  <p class="section-help">Setze nur Haken bei den Bereichen, die du jetzt durchsuchen möchtest. Ohne Haken bleibt der jeweilige Bereich aus. Deine Auswahl wird gespeichert und beim nächsten Öffnen wieder angezeigt – gestartet wird trotzdem nur per Knopfdruck.</p>
  <details class="scraper-advanced"><summary>Weitere Suchbereiche genau auswählen (optional)</summary>
  <div class="scraper-choice-grid">
   <div class="scraper-choice"><h3>🃏 Decks & Karten</h3><p>Durchsucht den öffentlichen Katalog und ordnet Decks den Streamern zu.</p><div class="check-grid">
    <label class="check-user"><input type="checkbox" id="searchRegular" onchange="updateSearchSelectionSummary()"> Normale Decks & Karten</label>
    <label class="check-user"><input type="checkbox" id="searchEvents" onchange="updateSearchSelectionSummary()"> Event-Decks</label>
    <label class="check-user"><input type="checkbox" id="searchStreamers" onchange="updateSearchSelectionSummary()"> Streamerprofile & Deckzahlen</label>
   </div><div class="choice-note">Eventdecks sind Teil des gesamten Deckbestands und werden nicht zusätzlich gezählt.</div></div>
   <div class="scraper-choice"><h3>👤 Neue User finden</h3><p>Sucht neue Profile und kann bereits gefundene Profile nach weiteren Verknüpfungen durchsuchen.</p><div class="check-grid">
    <label class="check-user"><input type="checkbox" id="searchUserFinder" onchange="updateSearchSelectionSummary('user_finder')"> User-Finder aktivieren</label>
    <label class="check-user"><input type="checkbox" id="searchUserStats" onchange="updateSearchSelectionSummary('user_source_stats')"> Statistikseite</label>
    <label class="check-user"><input type="checkbox" id="searchUserLeaderboard" onchange="updateSearchSelectionSummary('user_source_leaderboard')"> Bestenliste</label>
    <label class="check-user"><input type="checkbox" id="searchUserHome" onchange="updateSearchSelectionSummary('user_source_home')"> Dropdex-Startseite</label>
    <label class="check-user"><input type="checkbox" id="searchProfileCrawl" onchange="updateSearchSelectionSummary('user_profile_crawl')"> Profile nach weiteren Usern durchsuchen</label>
   </div><div class="choice-note">Wähle mindestens eine Quelle, wenn du den User-Finder aktivierst.</div></div>
   <div class="scraper-choice"><h3>🗂️ Sammlungen prüfen</h3><p>Prüft pro Profil die öffentliche Collection, Kartenbesitz, fehlende Plätze und Dubletten.</p><div class="check-grid">
    <label class="check-user"><input type="checkbox" id="searchCollections" onchange="updateSearchSelectionSummary()"> Sammlungs-Finder aktivieren</label>
   </div><div class="choice-note">Die Sammlungsprüfung ist ein eigener Prozess. Einzelne Profile kannst du zusätzlich in User-Admin prüfen.</div></div>
  </div>
    </details>
  <div class="scraper-selection-actions">
    <button onclick="selectSearchPreset('none')">Auswahl zurücksetzen</button>
    <button onclick="saveSearchSelection()">Auswahl speichern</button><button class="primary" onclick="startSelectedSearches()">▶ Ausgewählte Suche starten</button><span id="searchSelectionCount" class="scraper-selection-count">0 Bereiche ausgewählt</span>
   </div>
  <div id="searchSelectionStatus" class="sub" style="margin-top:10px">Noch keine Suche gestartet. Du bestimmst, was geprüft wird.</div>
 </div>
 <div class="panel"><h2 style="margin-top:0">⚙️ Alles im Blick</h2><p class="section-help">Mit „Pause“ wartet die App nach dem aktuellen Abruf. „Fortsetzen“ führt ausgewählte Aufgaben weiter. Deine gespeicherten Daten bleiben erhalten.</p><div class="admin-summary" id="adminMonitorKpis"><div class="feature-card"><span class="k">Status</span><b>Wird geladen</b></div></div><div class="scraper-global-actions"><button id="scraperPauseBtn" onclick="pauseAllScrapers()">⏸ Alle Suchen pausieren</button><button id="scraperResumeBtn" class="primary" onclick="resumeAllScrapers()">▶ Fortsetzen</button><button onclick="refreshAdminMonitor();refreshScraperDashboard()">↻ Status aktualisieren</button><span id="scraperGlobalState" class="scraper-selection-count">Status wird geladen …</span></div><div id="taskManagerDetails" class="scraper-worker-details">Gemeinsamer Abrufmanager wird geladen …</div></div>
''' + scraper_controls + r'''
 <div class="panel"><h3>Systemdiagnose</h3><div id="adminMonitorDetails" class="sub">Wird geladen …</div><div class="user-table-wrap" style="margin-top:12px"><table class="community-table"><thead><tr><th>Datei</th><th>Größe</th><th>Zuletzt geändert</th></tr></thead><tbody id="adminFileRows"><tr><td colspan="3">Lade Dateien …</td></tr></tbody></table></div></div>
</section>
<section id="adminBackupView" class="hidden">
 <div class="panel"><h2 style="margin-top:0">💾 Datenbank & Backups</h2><p class="section-help">Erstellt ein ZIP-Backup der Karten-, Profil-, Sammlungs-, Community- und Supportdaten. Vor jeder Wiederherstellung wird der gegenwärtige Stand automatisch nochmals gesichert.</p><div class="community-actions"><button class="primary" onclick="createBackup()">＋ Backup jetzt erstellen</button><button onclick="loadBackups()">↻ Backup-Liste aktualisieren</button><button onclick="exportData()">↓ Kartenarchiv-JSON exportieren</button><button onclick="runDatabaseCheck()">✓ Datenbank prüfen</button></div><div id="databaseCheckResult" class="sub" style="margin-top:10px"></div><div class="community-actions" style="margin-top:10px"><button class="primary" onclick="runSafeCardDedupe()">🧹 Nachweisbare Dubletten bereinigen</button><button onclick="loadCardDuplicateCandidates()">🔎 Verbleibende Verdachtsfälle anzeigen</button></div><div id="cardDedupeRunResult" class="sub" style="margin-top:10px"></div><div id="cardDuplicateCandidates" class="community-list" style="margin-top:10px"></div><div id="backupStatus" class="sub" style="margin-top:10px"></div></div>
 <div class="panel"><h3>Vorhandene Backups</h3><div id="backupItems" class="community-list"><div class="empty">Noch keine Backups vorhanden.</div></div></div>
</section>
<section id="supportView" class="hidden">
 <div class="panel"><h2 style="margin-top:0">🧰 Support & Diagnose</h2><p class="section-help">Melde Fehler, Verbesserungsideen oder Fragen. Berichte werden lokal auf diesem PC gespeichert und nicht automatisch ins Internet gesendet.</p><div class="community-form"><label>Kategorie<select id="ticketCategory"><option>Fehler</option><option>Verbesserung</option><option>Frage</option><option>Sonstiges</option></select></label><label>Dringlichkeit<select id="ticketSeverity"><option value="normal">Normal</option><option value="hoch">Hoch</option><option value="kritisch">Kritisch</option></select></label><label class="wide">Titel<input id="ticketTitle" maxlength="120" placeholder="Was ist passiert?" required></label><label class="wide">Beschreibung<textarea id="ticketMessage" maxlength="3000" placeholder="Schritte, erwartetes Verhalten und tatsächliches Ergebnis …" required></textarea></label><div class="wide community-actions"><button class="primary" onclick="submitSupportTicket()">Supportbericht lokal speichern</button><button id="supportDiagnosticsRefresh" onclick="loadSupportData()">Diagnose aktualisieren</button><button id="supportDiagnosticsExport" onclick="location.href='/api/support/diagnostics/export'">↓ Diagnose exportieren</button></div></div><div id="supportStatus" class="sub" style="margin-top:10px"></div></div>
 <div class="panel" id="supportDiagnosticsLogPanel"><h3>Systemprotokoll</h3><div id="supportLog" class="log-box">Lade Log …</div></div>
 <div class="panel" id="supportDiagnosticsTicketsPanel"><h3>Gespeicherte Supportberichte</h3><div id="supportTickets" class="community-list"><div class="empty">Noch keine Berichte.</div></div></div>
</section>
'''
    html = html.replace('<div class="footer">', sections + '<div class="footer">', 1)
    html = html.replace('Dropdex Kartenarchiv · Version 6.2.4 Desktop', f'Dropdex Kartenarchiv · Version {APP_VERSION}', 1)

    extra_js = r'''
// Manuelle Suchauswahl – Einstellungen werden gespeichert, aber nie beim Start ausgeführt.
const SEARCH_CHECKS={regular_decks:'searchRegular',event_decks:'searchEvents',streamer_profiles:'searchStreamers',user_finder:'searchUserFinder',user_source_stats:'searchUserStats',user_source_leaderboard:'searchUserLeaderboard',user_source_home:'searchUserHome',user_profile_crawl:'searchProfileCrawl',user_collections:'searchCollections'};
function readSearchSelection(){const out={};for(const [key,id] of Object.entries(SEARCH_CHECKS)){const el=$(id);out[key]=!!(el&&el.checked);}return out;}
function updateSearchSelectionSummary(changedKey){const s=readSearchSelection();if((changedKey&&changedKey.startsWith('user_source_'))||changedKey==='user_profile_crawl'){const p=$('searchUserFinder');if(p)p.checked=true;}const userEnabled=!!$('searchUserFinder')?.checked;for(const id of ['searchUserStats','searchUserLeaderboard','searchUserHome','searchProfileCrawl']){const el=$(id);if(el)el.disabled=!userEnabled;}const groups=[!!(s.regular_decks||s.event_decks||s.streamer_profiles),userEnabled&&!!(s.user_source_stats||s.user_source_leaderboard||s.user_source_home||s.user_profile_crawl),!!s.user_collections];const count=groups.filter(Boolean).length;const names=[];if(groups[0])names.push('Decks & Karten');if(groups[1])names.push('neue User');if(groups[2])names.push('Sammlungen');const el=$('searchSelectionCount');if(el)el.textContent=count+' von 3 Bereichen ausgewählt'+(names.length?' · '+names.join(', '):'');const preview=$('searchSelectionPreview');if(preview){if(!count)preview.textContent='Noch nichts ausgewählt. Es wird nichts gestartet, bis du eine Aufgabe auswählst und auf „Ausgewählte Suche starten“ klickst.';else{const parts=[];if(groups[0])parts.push('Der öffentliche Deck- und Eventkatalog wird aktualisiert.');if(groups[1])parts.push('Neue Profile werden aus den aktivierten User-Quellen gesucht.');if(groups[2])parts.push('Die gespeicherten Profile werden auf ihre öffentlichen Sammlungen geprüft.');preview.textContent=parts.join(' ')+' Nicht ausgewählte Bereiche bleiben aus.';}}}
function selectSearchPreset(mode){const presets={catalog:['regular_decks','event_decks','streamer_profiles'],users:['user_finder','user_source_stats','user_source_leaderboard','user_source_home','user_profile_crawl'],collections:['user_collections'],all:['regular_decks','event_decks','streamer_profiles','user_finder','user_source_stats','user_source_leaderboard','user_source_home','user_profile_crawl','user_collections'],none:[]};const keys=new Set(presets[mode]||[]);for(const [key,id] of Object.entries(SEARCH_CHECKS)){const el=$(id);if(el)el.checked=keys.has(key);}updateSearchSelectionSummary();showSearchSelectionStatus(mode==='none'?'Alle Suchbereiche ausgeschaltet. Es wird nichts gestartet.':(mode==='all'?'Kompletter Community-Abgleich vorbereitet. Starte ihn erst mit dem Startknopf.':'Auswahl vorbereitet. Du kannst sie unten bei Bedarf genauer anpassen.'));}
function showSearchSelectionStatus(text,ok=true){const el=$('searchSelectionStatus');if(el){el.textContent=text;el.style.color=ok?'var(--muted)':'#f4c578';}}
async function loadSearchSelection(){try{const d=await api('/api/search/settings');const settings=d.settings||{};for(const [key,id] of Object.entries(SEARCH_CHECKS)){const el=$(id);if(el)el.checked=!!settings[key];}updateSearchSelectionSummary();showSearchSelectionStatus('Gespeicherte Auswahl geladen. Beim App-Start wird nichts automatisch gesucht.');}catch(e){showSearchSelectionStatus('Suchauswahl konnte nicht geladen werden: '+e.message,false);}}
async function saveSearchSelection(){try{const settings=readSearchSelection();const d=await postJson('/api/search/settings',{settings});showSearchSelectionStatus(d.message||'Suchauswahl gespeichert.');return settings;}catch(e){showSearchSelectionStatus('Speichern fehlgeschlagen: '+e.message,false);throw e;}}
let searchStartInFlight=false;
async function startSelectedSearches(){
 if(searchStartInFlight)return;searchStartInFlight=true;
 const btn=document.querySelector('button[onclick="startSelectedSearches()"]');if(btn){btn.disabled=true;btn.textContent='⏳ Start wird ausgelöst …';}
 showSearchSelectionStatus('Start wird ausgelöst. Die ausgewählten Scraper melden gleich ihren eigenen Status.');
 try{
  const settings=await saveSearchSelection();
  const catalog=!!(settings.regular_decks||settings.event_decks||settings.streamer_profiles),users=!!settings.user_finder,collections=!!settings.user_collections;
  if(!catalog&&!users&&!collections){showSearchSelectionStatus('Du hast noch nichts ausgewählt. Wähle oben eine Aufgabe aus.',false);return;}
  if(users&&!['user_source_stats','user_source_leaderboard','user_source_home','user_profile_crawl'].some(k=>settings[k])){showSearchSelectionStatus('Für die User-Suche bitte mindestens eine Quelle auswählen.',false);return;}
  const d=await api('/api/search/start',{method:'POST'});
  showSearchSelectionStatus(d.message||'Deine ausgewählten Suchen wurden gestartet.');
  // Die Startantwort kommt sofort zurück. Schwerere Monitor-/Listenabfragen laufen später und nur bei Bedarf.
  window.setTimeout(()=>{if(!$('adminMonitorView').classList.contains('hidden'))refreshScraperDashboard();if(!$('usersView').classList.contains('hidden'))refreshUserScraper();},900);
 }catch(e){showSearchSelectionStatus('Start fehlgeschlagen: '+e.message,false);}
 finally{searchStartInFlight=false;if(btn){btn.disabled=false;btn.textContent='▶ Ausgewählte Suche starten';}}
}
async function pauseAllScrapers(){try{const d=await api('/api/scrapers/pause',{method:'POST'});showSearchSelectionStatus(d.message||'Pausiert: aktuelle Abrufe dürfen fertig werden, danach warten alle Scraper.');await refreshScraperDashboard();await refreshAdminMonitor();}catch(e){showSearchSelectionStatus('Pausieren fehlgeschlagen: '+e.message,false);}}
async function resumeAllScrapers(){try{const d=await api('/api/scrapers/resume',{method:'POST'});showSearchSelectionStatus(d.message||'Die ausgewählten Suchen werden fortgesetzt.');await refreshScraperDashboard();await refreshAdminMonitor();}catch(e){showSearchSelectionStatus('Fortsetzen fehlgeschlagen: '+e.message,false);}}
async function refreshScraperDashboard(){try{const [s,tm]=await Promise.all([api('/api/state'),api('/api/admin/tasks')]);const running=!!s.running;$('catalogScraperDot').className='dot '+(running?'live':(s.error?'err':''));$('catalogScraperLabel').textContent=running?'Katalogsuche läuft':(s.error?'Fehler':'Bereit / gestoppt');$('catalogScraperText').textContent=running?(s.message||'Der Katalog wird gerade durchsucht.'):(s.error?'Letzter Fehler: '+s.error:(s.last_sync?'Letzte erfolgreiche Suche: '+new Date(s.last_sync).toLocaleString('de-DE'):'Noch keine Katalogsuche durchgeführt.'));$('catalogScraperProgress').style.width=Math.max(0,Math.min(100,s.progress||0))+'%';if(running)$('catalogScraperText').textContent+=(s.pages?' · Seite '+fmt(s.page)+' von '+fmt(s.pages):'');const paused=!!tm.paused;const state=$('scraperGlobalState');if(state)state.textContent=paused?'⏸ Pausiert – neue Abrufe warten':(tm.active?'● '+fmt(tm.active)+' Abrufe aktiv':'Bereit – keine Abrufe aktiv');const pb=$('scraperPauseBtn'),rb=$('scraperResumeBtn');if(pb)pb.disabled=paused;if(rb)rb.disabled=!paused;}catch(e){$('catalogScraperText').textContent='Status konnte nicht geladen werden: '+e.message;}}

// Dropdex 5.0: getrennte User-, Admin- und Support-Bereiche.
const APP_VIEWS={cards:'cardsView',decks:'decksView',new:'newView',about:'aboutView',users:'usersView',myprofile:'myProfileView',trade:'tradeView',analytics:'analyticsView',wishlist:'wishlistView',marketplace:'marketplaceView',safety:'safetyView',watchlist:'watchlistView',events:'eventsView',groupcompare:'groupcompareView',tradechains:'tradechainsView',deckplanner:'deckplannerView',history:'historyView',demand:'demandView',alerts:'alertsView','account-access':'accountAccessView','admin-users':'adminUsersView','admin-monitor':'adminMonitorView','admin-backup':'adminBackupView',support:'supportView'};
const APP_TITLES={cards:['Kartenarchiv','Globale Kartenbibliothek und eindeutige Kartendatensätze.'],decks:['Decks & Streamer','Normale Decks und Eventdecks nach Streamer sortiert.'],new:['Neue Karten','Beim letzten Katalogabgleich neu erkannte Karten.'],about:['Browser / Synchronisierung','Browser-Bridge, öffentlicher Katalog und Datenquellen.'],users:['Alle User','Profile, Sammlungsstatus und öffentliche Profilansichten.'],myprofile:['Mein Dropdex-Profil','Dein Standardprofil für den Tausch-Finder und die Community.'],trade:['Intelligenter Tausch-Finder','Gegenseitige Dubletten und fehlende Karten nach Seltenheit.'],analytics:['Sammlungsanalyse','Vollständigkeit, Seltenheiten und Deckfortschritt pro Profil.'],wishlist:['Wunschlisten','Gesuchte Karten pro Streamer verwalten.'],marketplace:['Community-Tauschbörse','Lokale Dubletten-Angebote und passende Wunschlisten.'],safety:['Tausch-Sicherheit & Inventar','Freie, geschützte und reservierte Kopien sowie Partner- und Tauschhistorie.'],watchlist:['Streamer-Watchlist','Beobachtete Profile und Änderungen nach dem nächsten Scan.'],events:['Event-Tracker','Eventdecks, Streamer und Kartenfortschritt.'],groupcompare:['Gruppenvergleich','Tauschmöglichkeiten zwischen mehreren Profilen.'],tradechains:['Tauschketten-Finder','Geschlossene Tauschkreise mit drei bis fünf Profilen.'],deckplanner:['Deck-Fertigstellungs-Assistent','Fehlende Karten und bestätigte Dubletten-Anbieter finden.'],history:['Sammlungsverlauf','Nachvollziehbare Änderungen zwischen erfolgreichen Sammlungs-Scans.'],demand:['Nachfrage-Radar','Gesuchte Karten im Verhältnis zu verfügbaren Dubletten.'],alerts:['Sammlungs-Alarme','Lokale Hinweise, sobald gesuchte Karten als Dublette verfügbar sind.'],'account-access':['Zugänge & Freigaben','Twitch-Konten, Rollen, Sperren und Freigabeentscheidungen verwalten.'],'admin-users':['User-Admin','Prioritäten, interne Notizen und gezielte Prüfungen.'],'admin-monitor':['Scraper & Monitoring','Steuerung, Fortschritt, Fehler und Systemzustand.'],'admin-backup':['Datenbank & Backups','Datenintegrität, lokale Sicherungen und Wiederherstellung.'],support:['Support & Diagnose','Fehlerberichte, Logauszug und Diagnoseexport.']};
let catalogStartInFlight=false;
syncNow = async function(){
 if(catalogStartInFlight)return;catalogStartInFlight=true;
 const btn=document.querySelector('button[onclick="syncNow()"]');if(btn){btn.disabled=true;btn.textContent='⏳ Startet …';}
 showSearchSelectionStatus('Katalogsuche wird gestartet …');
 try{const settings=await saveSearchSelection();if(!settings.regular_decks&&!settings.event_decks&&!settings.streamer_profiles){showSearchSelectionStatus('Bitte zuerst mindestens einen Katalogbereich auswählen.',false);return;}const d=await api('/api/sync',{method:'POST'});showSearchSelectionStatus(d.message||'Katalogsuche wurde gestartet.');window.setTimeout(()=>{if(!$('adminMonitorView').classList.contains('hidden'))refreshScraperDashboard();},700);}
 catch(e){showSearchSelectionStatus('Katalogsuche konnte nicht gestartet werden: '+e.message,false);}
 finally{catalogStartInFlight=false;btns.forEach(btn=>{btn.disabled=false;btn.textContent=btn.id==='refreshBtn'?'↻ Jetzt aktualisieren':'▶ Katalogsuche starten';});}
};
switchTab = function(tab){
  const view=APP_VIEWS[tab]||'cardsView';
  Object.values(APP_VIEWS).forEach(id=>{const el=$(id);if(el)el.classList.toggle('hidden',id!==view);});
  document.querySelectorAll('.nav button').forEach(b=>b.classList.toggle('active',b.dataset.tab===tab));
  const title=APP_TITLES[tab]||APP_TITLES.cards;$('pageTitle').textContent=title[0];$('pageSub').textContent=title[1];
  if(tab==='decks')loadDecks();if(tab==='new')loadNewCards();if(tab==='trade')loadTradeProfiles();
  if(tab==='users'){loadScrapedUsers(1);refreshUserScraper();loadNewUsers();}
  if(['wishlist','marketplace','watchlist','analytics','groupcompare','myprofile'].includes(tab)){
    loadCommunityProfiles().then(()=>{
      if(tab==='wishlist')loadWishlist();
      if(tab==='marketplace'){loadOfferCandidates();loadMarketplace();}
      if(tab==='myprofile')loadMyProfileSetting();
    });
  }
  if(tab==='safety')loadSafetyCenter();if(tab==='watchlist')loadWatchlist();if(tab==='events')loadEvents();if(tab==='groupcompare')loadGroupProfiles();if(tab==='tradechains')loadChainProfiles();if(tab==='deckplanner')loadPlannerProfiles();if(tab==='history')loadHistoryProfiles();if(tab==='demand')loadDemandRadar();if(tab==='alerts'){loadAlertProfiles();loadAlertsUi();}
  if(tab==='account-access')loadAccessUsers();if(tab==='admin-users')loadAdminUsers();if(tab==='admin-monitor'){refreshAdminMonitor();refreshScraperDashboard();}if(tab==='admin-backup')loadBackups();if(tab==='support')loadSupportData();
};
let communityProfileCache=[];let adminSearchTimer=null;
async function postJson(url,data){return api(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});}
async function loadCommunityProfiles(){
 try{
  const [data, settingsData]=await Promise.all([api('/api/trade/profiles'),api('/api/community/settings')]);
  communityProfileCache=data.items||[];defaultCommunityProfileUid=settingsData.settings?.my_profile_uid||'';
  const selects=['wishlistProfile','offerProfile','watchProfile','analyticsProfile','safetyProfileSelect'];
  for(const id of selects){
   const el=$(id);if(!el)continue;const keep=el.value;
   el.innerHTML='<option value="">Profil auswählen …</option>'+communityProfileCache.map(p=>`<option value="${esc(p.uid)}">${esc(p.username)} · ${esc(tradeStatusText(p.collection_status))}</option>`).join('');
   if(communityProfileCache.some(p=>p.uid===keep))el.value=keep;
   else if(defaultCommunityProfileUid && communityProfileCache.some(p=>p.uid===defaultCommunityProfileUid) && ['wishlistProfile','offerProfile','analyticsProfile'].includes(id))el.value=defaultCommunityProfileUid;
  }
  const profileCount=communityProfileCache.length;
  if($('wishlistStatus')&&!$('wishlistProfile').value&&profileCount)$('wishlistStatus').textContent=`${fmt(profileCount)} Profile verfügbar. Wähle ein Profil mit bereits erfasster Sammlung.`;
 }catch(e){console.error('Community-Profile',e);}
}
async function loadMyProfileSetting(){
 try{
  const [data, settingsData]=await Promise.all([api('/api/trade/profiles'),api('/api/community/settings')]);
  communityProfileCache=data.items||[];defaultCommunityProfileUid=settingsData.settings?.my_profile_uid||'';
  const el=$('myProfileSelect');if(!el)return;
  const keep=defaultCommunityProfileUid||el.value;
  el.innerHTML='<option value="">Eigenes Profil auswählen …</option>'+communityProfileCache.map(p=>`<option value="${esc(p.uid)}">${esc(p.username)} · ${esc(tradeStatusText(p.collection_status))}</option>`).join('');
  if(communityProfileCache.some(p=>p.uid===keep))el.value=keep;
  const info=$('myProfileStatus');
  if(info)info.textContent=defaultCommunityProfileUid?`Aktuell hinterlegt: ${settingsData.settings.my_profile_username||defaultCommunityProfileUid}. Dieses Profil wird in Tausch-Finder und Community vorausgewählt.`:'Noch kein eigenes Profil gespeichert. Wähle oben dein Dropdex-Profil aus.';
 }catch(e){const info=$('myProfileStatus');if(info)info.textContent='Profile konnten nicht geladen werden: '+e.message;}
}
async function saveMyProfile(){
 const uid=$('myProfileSelect')?.value;if(!uid){alert('Bitte zuerst dein eigenes Profil auswählen.');return;}
 try{
  const result=await postJson('/api/community/settings/profile',{uid});
  defaultCommunityProfileUid=result.settings?.my_profile_uid||uid;
  $('myProfileStatus').textContent=result.message||'Eigenes Profil gespeichert.';
  await Promise.all([loadTradeProfiles(true),loadCommunityProfiles()]);
  const ownUid=defaultCommunityProfileUid;
  for(const id of ['wishlistProfile','offerProfile','analyticsProfile'])if($(id))$(id).value=ownUid;
  if($('marketplaceSelfProfileInfo'))$('marketplaceSelfProfileInfo').textContent=`Dein Profil: ${result.settings?.my_profile_username||'gespeichert'}. „Nur Karten, die mir fehlen“ vergleicht Angebote mit dieser Sammlung.`;
  if(!$('marketplaceView').classList.contains('hidden')){await loadOfferCandidates();await loadMarketplace();}
 }catch(e){$('myProfileStatus').textContent='Speichern fehlgeschlagen: '+e.message;}
}

async function loadWishlist(){const uid=$('wishlistProfile')?.value;if(!uid)return;$('wishlistItems').innerHTML='<div class="empty">Lade Wunschliste …</div>';try{const d=await api('/api/community/wishlist?uid='+encodeURIComponent(uid));$('wishlistStatus').textContent=`${d.username}: ${fmt(d.total)} gesuchte Karten · Sammlungsstatus: ${tradeStatusText(d.status)}`;$('wishlistCandidate').innerHTML='<option value="">Fehlende Karte auswählen …</option>'+(d.candidates||[]).map(c=>`<option value="${esc(c.card_key)}">${esc(c.rarity_label)} · ${esc(c.name)} · ${esc(c.deck)} #${fmt(c.index)}</option>`).join('');$('wishlistItems').innerHTML=d.items.length?d.items.map(c=>`<div class="community-item"><div class="community-item-main"><b>${esc(c.name)}</b><small>${esc(c.rarity_label||'Unbekannt')} · ${esc(c.deck||'–')} #${fmt(c.index)} ${c.stale?'· nicht mehr im letzten Scan enthalten':''}</small></div><button class="danger" onclick="removeWishlistCard('${esc(uid)}','${esc(c.card_key)}')">Entfernen</button></div>`).join(''):'<div class="empty">Noch keine Wunschkarten eingetragen.</div>';}catch(e){$('wishlistStatus').textContent='Wunschliste konnte nicht geladen werden: '+e.message;}}
async function addWishlistCard(){const uid=$('wishlistProfile').value,key=$('wishlistCandidate').value;if(!uid||!key){alert('Bitte Profil und fehlende Karte auswählen.');return;}try{const r=await postJson('/api/community/wishlist/add',{uid,card_key:key});$('wishlistStatus').textContent=r.message;await loadWishlist();}catch(e){$('wishlistStatus').textContent=e.message;}}
async function removeWishlistCard(uid,key){try{const r=await postJson('/api/community/wishlist/remove',{uid,card_key:key});$('wishlistStatus').textContent=r.message;await loadWishlist();}catch(e){alert(e.message);}}
async function loadOfferCandidates(){const uid=$('offerProfile')?.value||defaultCommunityProfileUid;if(!uid)return;try{if($('offerProfile')&&!$('offerProfile').value)$('offerProfile').value=uid;const all=await api('/api/community/catalog?uid='+encodeURIComponent(uid));const options=(all.items||[]).filter(c=>c.available_copies>0);$('offerCard').innerHTML='<option value="">Dubletten-Karte auswählen …</option>'+options.map(c=>`<option value="${esc(c.card_key)}" data-max="${fmt(c.available_copies)}">${esc(c.rarity_label)} · ${esc(c.name)} · ${esc(c.deck)} · ${fmt(c.available_copies)} abgebbar</option>`).join('');if(!options.length)$('marketplaceStatus').textContent='Dieses Profil hat im letzten Scan keine bestätigten Dubletten.';}catch(e){$('marketplaceStatus').textContent=e.message;}}
async function publishOffer(){const uid=$('offerProfile').value||defaultCommunityProfileUid,key=$('offerCard').value,qty=Number($('offerQuantity').value||1),note=$('offerNote').value;if(!uid||!key){alert('Bitte dein Profil und eine bestätigte Dublette auswählen.');return;}try{const r=await postJson('/api/community/offers/create',{uid,card_key:key,quantity:qty,note});$('marketplaceStatus').textContent=r.message;await loadMarketplace();}catch(e){$('marketplaceStatus').textContent=e.message;}}
let marketplaceSearchTimer=null;
function debouncedMarketplaceSearch(){clearTimeout(marketplaceSearchTimer);marketplaceSearchTimer=setTimeout(loadMarketplace,250);}
function clearMarketplaceFilters(){if($('marketplaceSearch'))$('marketplaceSearch').value='';if($('marketplaceCardFilter'))$('marketplaceCardFilter').value='all';if($('marketplaceRarity'))$('marketplaceRarity').value='';loadMarketplace();}
function marketplaceMatchCards(o){const list=o.matching_give_cards||[];if(!list.length)return o.missing_for_my_profile?`<div class="market-match-box"><div class="market-match-title">Möglicher Gegentausch</div><small class="market-offer-meta">${o.my_collection_stale?'Deine Sammlung ist älter als 14 Tage – bitte neu prüfen.':o.seller_collection_stale?'Die Sammlung des Anbieters ist älter als 14 Tage – bitte neu prüfen.':'Keine bestätigte Dublette derselben Seltenheit gefunden.'}</small></div>`:'';return `<div class="market-match-box"><div class="market-match-title">Mögliche 1:1-Gegentauschkarten · ${esc(o.rarity_label||o.rarity)}</div>${list.slice(0,4).map(c=>`<div class="market-match-row">${c.image_url?`<img src="${esc(c.image_url)}" loading="lazy" onerror="this.style.display='none'">`:''}<div class="meta"><b>${esc(c.name)}</b><br>${esc(c.deck||'–')} #${fmt(c.index)} · ${fmt(c.available_copies)} Dublette(n)</div><button class="primary" onclick="createMarketplacePlan('${esc(o.id)}','${esc(c.card_key)}')">Tausch vormerken</button></div>`).join('')}</div>`;}
async function loadMarketplace(){
 try{
  const filter=$('marketplaceCardFilter')?.value||'all';
  const params=new URLSearchParams({q:$('marketplaceSearch')?.value||'',filter,rarity:$('marketplaceRarity')?.value||''});
  const d=await api('/api/community/offers?'+params);
  if($('marketplaceSelfProfileInfo'))$('marketplaceSelfProfileInfo').textContent=d.my_profile_configured?`Dein Profil: ${d.my_profile_username}. „Nur Karten, die mir fehlen“ vergleicht Angebote mit deiner gespeicherten Sammlung.`:'Noch kein eigenes Profil hinterlegt. Hinterlege es unter „Mein Profil“, um Angebote nach deinen fehlenden Karten zu filtern.';
  const items=d.items||[];
  $('marketplaceItems').innerHTML=items.length?items.map(o=>`<article class="market-offer-card">${o.image_url?`<img class="market-offer-art" loading="lazy" src="${esc(o.image_url)}" alt="${esc(o.card_name)}" onerror="this.outerHTML='<span class=market-offer-placeholder>🎴</span>'">`:'<span class="market-offer-placeholder">🎴</span>'}<div class="market-offer-info"><b>${esc(o.card_name)} <span class="rarity-pill">${esc(o.rarity_label||o.rarity||'Unbekannt')}</span>${o.missing_for_my_profile?'<span class="market-missing-tag">Fehlt dir</span>':''}</b><div class="market-offer-meta">${esc(o.username)} · ${esc(o.deck||'–')} #${fmt(o.index)}<br>${fmt(o.quantity)} angeboten · ${fmt(o.available_now)} aktuell frei${o.reserved_for_me?'<br><span class="market-stale">Für dich vorgemerkt</span>':''}${o.seller_collection_stale?'<br><span class="market-stale">Sammlung veraltet – neu prüfen</span>':''}<br>Letzter Scan: ${o.seller_collection_last_checked?esc(new Date(o.seller_collection_last_checked).toLocaleString('de-DE')):'unbekannt'}<br>${o.wishlist_match_count?`⭐ Auf ${fmt(o.wishlist_match_count)} Wunschliste(n): ${esc((o.matched_wishlist_profiles||[]).join(', '))}`:'Noch keine passende Wunschliste'}${o.note?'<br>Hinweis: '+esc(o.note):''}</div>${marketplaceMatchCards(o)}<div class="market-offer-actions"><span class="status-open">● Offen</span>${o.is_my_offer?`<button class="danger" onclick="cancelOffer('${esc(o.uid)}','${esc(o.id)}')">Zurückziehen</button>`:`<button class="${o.saved?'market-saved':''}" onclick="toggleSavedOffer('${esc(o.id)}',${o.saved?'false':'true'})">${o.saved?'★ Gemerkt':'☆ Merken'}</button>`}</div></div></article>`).join(''):'<div class="empty" style="grid-column:1/-1"><strong>Keine passenden Angebote gefunden</strong>Ändere den Suchtext oder Filter. „Nur Karten, die mir fehlen“ zeigt nur bestätigte Fehlkarten deines eigenen Profils.</div>';
  if($('marketplaceFilterSummary'))$('marketplaceFilterSummary').textContent=`${fmt(d.total)} Angebote · ${fmt(d.missing_for_me||0)} fehlen deinem Profil · ${fmt(d.matched)} Wunschlisten-Treffer · ${fmt(d.saved_count||0)} gemerkt.`;
  $('marketplaceStatus').textContent=`${fmt(d.total)} aktive Angebote werden angezeigt.`;
  await loadMarketplacePlans();
 }catch(e){$('marketplaceStatus').textContent='Tauschbörse konnte nicht geladen werden: '+e.message;}
}
async function toggleSavedOffer(id,saved){try{const r=await postJson('/api/community/offers/save',{uid:defaultCommunityProfileUid,offer_id:id,saved});$('marketplaceStatus').textContent=r.message;await loadMarketplace();}catch(e){$('marketplaceStatus').textContent=e.message;}}
async function createMarketplacePlan(offerId,giveCardKey){try{const r=await postJson('/api/community/trade-plans/create',{offer_id:offerId,give_card_key:giveCardKey});$('marketplaceStatus').textContent=r.message;await loadMarketplace();}catch(e){$('marketplaceStatus').textContent=e.message;}}
async function loadMarketplacePlans(){const box=$('marketplacePlans');if(!box)return;try{const d=await api('/api/community/trade-plans');const labels={planned:'Vorgemerkt',contacted:'Kontaktiert',agreed:'Vereinbart',completed:'Abgeschlossen',cancelled:'Abgebrochen'};box.innerHTML=d.items?.length?d.items.map(p=>`<article class="market-plan-card"><div class="market-plan-sides"><div class="market-plan-side">${p.give_image_url?`<img src="${esc(p.give_image_url)}" loading="lazy" onerror="this.style.display='none'">`:''}<div><b>Du gibst</b><br>${esc(p.give_card_name)}</div></div><div style="font-size:20px;color:var(--accent)">⇄</div><div class="market-plan-side">${p.want_image_url?`<img src="${esc(p.want_image_url)}" loading="lazy" onerror="this.style.display='none'">`:''}<div><b>Du erhältst</b><br>${esc(p.want_card_name)}</div></div></div><div class="market-offer-meta" style="margin-top:8px">${esc(p.partner_username)} · ${esc(p.rarity_label||p.rarity)} · Erstellt ${p.created_at?new Date(p.created_at).toLocaleString('de-DE'):'–'}<br>Status: <b>${esc(labels[p.status]||p.status)}</b></div><div class="market-plan-actions">${p.status!=='completed'&&p.status!=='cancelled'?`<button onclick="updateMarketplacePlan('${esc(p.id)}','contacted')">Kontaktiert</button><button onclick="updateMarketplacePlan('${esc(p.id)}','agreed')">Vereinbart</button><button class="primary" onclick="updateMarketplacePlan('${esc(p.id)}','completed')">Als abgeschlossen markieren</button><button class="danger" onclick="updateMarketplacePlan('${esc(p.id)}','cancelled')">Vormerkung aufheben</button>`:''}</div></article>`).join(''):'<div class="empty">Noch keine Tauschvormerkungen. Bei Angeboten mit passender eigener Dublette kannst du einen 1:1-Tausch vormerken.</div>';}catch(e){box.innerHTML=`<div class="empty">Tauschpläne konnten nicht geladen werden: ${esc(e.message)}</div>`;}}
async function updateMarketplacePlan(id,status){if(status==='completed'&&!confirm('Tausch als abgeschlossen markieren? Das Angebot wird lokal geschlossen.'))return;try{const r=await postJson('/api/community/trade-plans/update',{plan_id:id,status});$('marketplaceStatus').textContent=r.message;await loadMarketplace();}catch(e){$('marketplaceStatus').textContent=e.message;}}
async function cancelOffer(uid,id){try{const r=await postJson('/api/community/offers/cancel',{uid,offer_id:id});$('marketplaceStatus').textContent=r.message;await loadMarketplace();}catch(e){alert(e.message);}}

async function addWatchProfile(){const uid=$('watchProfile').value;if(!uid){alert('Bitte ein Profil auswählen.');return;}try{const r=await postJson('/api/community/watchlist/add',{uid});$('watchlistItems').dataset.status=r.message;await loadWatchlist();}catch(e){alert(e.message);}}
async function loadWatchlist(){try{const d=await api('/api/community/watchlist');$('watchlistItems').innerHTML=d.items.length?d.items.map(p=>`<div class="community-item"><div class="community-item-main"><b>${esc(p.username)}</b><small>${esc(tradeStatusText(p.collection_status))} · ${fmt(p.decks_scanned)} Sammlungsdecks geprüft · ${fmt(p.owned)} vorhanden / ${fmt(p.missing)} fehlend<br>Letzter Scan: ${p.last_checked?esc(new Date(p.last_checked).toLocaleString('de-DE')):'Noch nicht geprüft'}${p.changes?.length?'<br>Letzte Änderungen: '+p.changes.slice(-3).map(ch=>`${(ch.gained||[]).length} neu erhalten / ${(ch.no_longer_owned||[]).length} nicht mehr vorhanden / ${(ch.decks_added||[]).length} neue Decks`).join(' · '):''}</small></div><div class="community-actions"><button onclick="requestWatchScan('${esc(p.uid)}')">↻ Prüfen</button><button class="danger" onclick="removeWatchProfile('${esc(p.uid)}')">Entfernen</button></div></div>`).join(''):'<div class="empty">Noch keine Streamer auf der Watchlist.</div>';}catch(e){$('watchlistItems').textContent=e.message;}}
async function requestWatchScan(uid){try{const r=await api('/api/users/collection/scan?uid='+encodeURIComponent(uid),{method:'POST'});$('watchlistItems').dataset.status=r.message;alert(r.message);}catch(e){alert(e.message);}}
async function removeWatchProfile(uid){try{await postJson('/api/community/watchlist/remove',{uid});await loadWatchlist();}catch(e){alert(e.message);}}
async function loadEvents(){try{const d=await api('/api/community/events');$('eventSummary').innerHTML=`<div class="feature-card"><span class="k">Erkannte Events</span><b>${fmt(d.total_events)}</b></div><div class="feature-card"><span class="k">Event-Decks</span><b>${fmt(d.total_event_decks)}</b></div>`;$('eventGroups').innerHTML=d.items.length?d.items.map(e=>`<div class="panel"><div class="user-state-line"><div><h3 style="margin:0">🎪 ${esc(e.name)}</h3><small class="sub">${fmt(e.deck_count)} Decks · ${fmt(e.streamer_count)} Streamer · ${fmt(e.complete_decks)} vollständig erfasst</small></div></div><div class="community-list" style="margin-top:10px">${e.decks.map(deck=>`<div class="community-item"><div class="community-item-main"><b>${esc(deck.name)}</b><small>${esc(deck.streamer||'Unbekannt')} · ${fmt(deck.visible_cards)} / ${fmt(deck.expected_cards)} Karten · ${deck.complete?'Vollständig':'Teilweise'}</small></div>${deck.url?`<a class="muted-link" href="#" onclick="openExternal('${esc(deck.url)}');return false">Deck öffnen ↗</a>`:''}</div>`).join('')}</div></div>`).join(''):'<div class="empty">Noch keine Eventdecks im lokalen Katalog gefunden. Starte den Katalogabgleich.</div>';}catch(e){$('eventGroups').textContent=e.message;}}
async function loadAnalytics(){const uid=$('analyticsProfile').value;if(!uid)return;try{const d=await api('/api/community/analytics?uid='+encodeURIComponent(uid));if(!d.ok){$('analyticsSummary').innerHTML=`<div class="empty">${esc(d.message||d.error)}</div>`;return;}$('analyticsSummary').innerHTML=`<div class="feature-card"><span class="k">Sammlungsstatus</span><b>${esc(tradeStatusText(d.status))}</b><small>Geprüft: ${d.last_checked?esc(new Date(d.last_checked).toLocaleString('de-DE')):'–'}</small></div><div class="feature-card"><span class="k">Vollständigkeit der bekannten Plätze</span><b>${d.coverage.toLocaleString('de-DE')}%</b><small>${fmt(d.owned_slots)} vorhanden · ${fmt(d.missing_slots)} fehlen</small></div><div class="feature-card"><span class="k">Eventkartenplätze</span><b>${fmt(d.event.owned+d.event.missing)}</b><small>${fmt(d.event.owned)} vorhanden · ${fmt(d.event.missing)} fehlen</small></div>`;$('analyticsRarityRows').innerHTML=Object.entries(d.rarity||{}).map(([name,s])=>`<tr><td>${esc(name)}</td><td>${fmt(s.owned)}</td><td>${fmt(s.missing)}</td><td>${fmt(Math.max(0,s.copies-s.owned))}</td></tr>`).join('')||'<tr><td colspan="4">Keine Kartenwerte.</td></tr>';$('analyticsDeckRows').innerHTML=(d.decks||[]).map(x=>`<tr><td>${esc(x.name)}</td><td>${x.is_event?'Event':'Normal'}</td><td>${fmt(x.owned)}</td><td>${fmt(x.missing)}</td><td>${x.percent.toLocaleString('de-DE')}%</td></tr>`).join('')||'<tr><td colspan="5">Keine Decks.</td></tr>';}catch(e){$('analyticsSummary').textContent=e.message;}}
async function loadGroupProfiles(){try{const d=await api('/api/trade/profiles');communityProfileCache=d.items||[];$('groupProfileChecks').innerHTML=communityProfileCache.map(p=>`<label class="check-user"><input type="checkbox" value="${esc(p.uid)}"><span><b>${esc(p.username)}</b><br><small>${esc(tradeStatusText(p.collection_status))}</small></span></label>`).join('')||'<div class="empty">Keine Profile vorhanden.</div>';}catch(e){$('groupProfileChecks').textContent=e.message;}}
async function runGroupCompare(){const ids=[...$('groupProfileChecks').querySelectorAll('input:checked')].map(x=>x.value);if(ids.length<2||ids.length>10){alert('Bitte 2 bis 10 Profile auswählen.');return;}$('groupCompareStatus').textContent='Berechne alle möglichen Profilpaare …';try{const d=await api('/api/trade/group?'+new URLSearchParams({uids:ids.join(',')}));$('groupCompareStatus').textContent=`${fmt(d.profiles?.length)} Profile · ${fmt(d.pair_count)} mögliche Paarvergleiche · ${fmt(d.total_direct_trades)} direkte Tausche insgesamt.`;$('groupCompareResults').innerHTML=d.pairs.length?d.pairs.map(p=>`<div class="community-item"><div class="community-item-main"><b>${esc(p.a)} ⇄ ${esc(p.b)}</b><small>${p.ready?`${fmt(p.direct_trades)} direkte Tausche · ${fmt(p.a_can_give)} / ${fmt(p.b_can_give)} mögliche Dubletten · Score ${fmt(p.score)}`:esc(p.message||'Sammlung fehlt')}${p.warnings?.length?'<br>'+p.warnings.map(esc).join(' · '):''}</small></div><span class="badge ${p.ready&&p.direct_trades?'new':'partial'}">${p.ready?fmt(p.direct_trades)+' Paare':'Nicht bereit'}</span></div>`).join(''):'<div class="empty">Keine passenden Vergleichspaare.</div>';}catch(e){$('groupCompareStatus').textContent=e.message;}}
let adminUserTimer=null;
function debouncedAdminUsers(){clearTimeout(adminUserTimer);adminUserTimer=setTimeout(loadAdminUsers,300);}
function adminScanBadge(scan){const st=scan?.state||'idle';const labels={idle:'Noch nicht einzeln geprüft',queued:'Einzelprüfung vorgemerkt',running:'Sammlung wird geprüft',completed:'Einzelprüfung beendet',partial:'Prüfung teilweise beendet',failed:'Prüfung fehlgeschlagen'};const cls=st==='completed'?'new':(st==='running'?'live':(st==='failed'?'danger':(st==='queued'||st==='partial'?'partial':'')));const progress=st==='running'&&scan.deck_total?` · ${fmt(scan.deck_index||0)}/${fmt(scan.deck_total)} Decks`:'';return `<span class="badge ${cls}">${esc(labels[st]||st)}</span><br><small>${esc(scan?.message||'')}${progress}</small>`;}
async function loadAdminUsers(){try{const q=$('adminUserSearch').value;const d=await api('/api/admin/users?q='+encodeURIComponent(q));$('adminUserCount').textContent=fmt(d.total)+' Profile';$('adminUserRows').innerHTML=d.items.length?d.items.map(u=>{const scan=u.scan||{};const busy=['queued','running'].includes(scan.state);return `<tr><td><input type="checkbox" ${u.priority?'checked':''} onchange="saveAdminUser('${esc(u.uid)}',this.checked)"></td><td><b>${esc(u.username)}</b><br><code>${esc(u.uid)}</code></td><td><span class="badge ${u.collection_status==='complete'?'new':'partial'}">${esc(tradeStatusText(u.collection_status))}</span><br><small>${fmt(u.owned)} vorhanden · ${fmt(u.missing)} fehlen</small><div style="margin-top:5px">${adminScanBadge(scan)}</div></td><td><b>${u.dropdex_decks_reported!==null&&u.dropdex_decks_reported!==undefined?fmt(u.dropdex_decks_reported)+' veröffentlichte Decks laut Dropdex':(u.dropdex_profile_found?'Dropdex-Profil gefunden, Deckzahl nicht lesbar':'Kein öffentliches Streamer-Profil gefunden')}</b><br><small>${u.dropdex_profile_found?'Im Archiv: '+fmt(u.dropdex_archive_decks_found||0)+' / '+(u.dropdex_decks_reported!==null&&u.dropdex_decks_reported!==undefined?fmt(u.dropdex_decks_reported):'–')+' eigene Decks erkannt · ':''}Sammlungsprüfung: ${fmt(u.decks_scanned)} / ${fmt(u.decks_found)} verknüpfte Decks geprüft${u.dropdex_profile_url?' · <a href="#" onclick="openExternal(\''+esc(u.dropdex_profile_url)+'\');return false">Dropdex-Profil ↗</a>':''}</small></td><td><input class="admin-row-note" id="admin-note-${esc(u.uid)}" value="${esc(u.note||'')}" maxlength="500" placeholder="Interne Notiz"></td><td><div class="community-actions"><button onclick="saveAdminUser('${esc(u.uid)}',null,document.getElementById('admin-note-${esc(u.uid)}').value)">Speichern</button><button class="primary" ${busy?'disabled':''} onclick="adminRescan('${esc(u.uid)}')">${busy?'Prüfung läuft …':'Sammlung separat prüfen'}</button><button onclick="showUserCollection('${esc(u.uid)}');switchTab('users')">Sammlung ansehen</button></div></td></tr>`}).join(''):'<tr><td colspan="6">Keine Profile gefunden.</td></tr>';}catch(e){$('adminUserRows').innerHTML=`<tr><td colspan="6">${esc(e.message)}</td></tr>`;}}
async function saveAdminUser(uid,priority,note){try{const body={uid};if(priority!==null)body.priority=priority;if(note!==undefined)body.note=note;const r=await postJson('/api/admin/users/update',body);$('adminUserCount').textContent=r.message; if(note!==undefined)loadAdminUsers();}catch(e){alert(e.message);}}
async function adminRescan(uid){try{const r=await api('/api/users/collection/scan?uid='+encodeURIComponent(uid),{method:'POST'});$('adminUserCount').textContent=r.message||'Einzelprüfung vorgemerkt.';await loadAdminUsers();refreshAdminMonitor();const search=$('adminUserSearch').value;let tries=0;const poll=setInterval(async()=>{tries++;if($('adminUsersView').classList.contains('hidden')||tries>180){clearInterval(poll);return;}await loadAdminUsers();try{const st=await api('/api/admin/users?q='+encodeURIComponent(search));const row=(st.items||[]).find(x=>x.uid===uid);if(row&&['completed','partial','failed'].includes(row.scan?.state)){clearInterval(poll);}}catch(e){clearInterval(poll);}},2500);}catch(e){alert(e.message);}}
async function refreshAdminMonitor(){try{const d=await api('/api/admin/monitor');$('adminMonitorKpis').innerHTML=`<div class="feature-card"><span class="k">Karten / Decks</span><b>${fmt(d.cards)} / ${fmt(d.decks)}</b><small>lokaler Katalog</small></div><div class="feature-card"><span class="k">User / Sammlungen</span><b>${fmt(d.users)} / ${fmt(d.collections.profiles_scanned)}</b><small>gescannte Profile</small></div><div class="feature-card"><span class="k">Scraper aktiv</span><b>${Object.values(d.threads).filter(Boolean).length} / 3</b><small>Katalog, User, Sammlung</small></div><div class="feature-card"><span class="k">Freier Speicher</span><b>${(d.disk.free_bytes/1024/1024/1024).toFixed(1)} GB</b><small>auf dem Datenträger</small></div>`;$('adminMonitorDetails').textContent=`Version ${d.version} · Tasks aktiv ${fmt(d.task_manager?.active||0)} / ${fmt(d.task_manager?.max_concurrent||0)} · Wartend ${fmt(d.task_manager?.queued||0)} · Tickets ${fmt(d.support_tickets)} · Sammlungen vollständig ${fmt(d.collections.profiles_complete)} · teilweise ${fmt(d.collections.profiles_partial)} · Datenbank aktualisiert ${d.catalog.last_sync?new Date(d.catalog.last_sync).toLocaleString('de-DE'):'noch nicht'}`;$('taskManagerDetails').textContent=`Abrufmanager: ${d.task_manager?.active||0}/${d.task_manager?.max_concurrent||0} aktiv · ${d.task_manager?.queued||0} HTTP wartend · ${d.task_manager?.persistent_pending||0} gespeicherte Sammlungsaufgaben · ${d.task_manager?.recovered_jobs||0} nach Neustart wiederhergestellt · ${d.task_manager?.total_started||0} gestartete Abrufe · letzter Task ${d.task_manager?.last_task||'–'} · ${d.task_manager?.last_duration_ms||0} ms`;$('adminFileRows').innerHTML=d.files.map(f=>`<tr><td>${esc(f.name)}</td><td>${(f.bytes/1024).toFixed(1)} KB</td><td>${f.modified?esc(new Date(f.modified).toLocaleString('de-DE')):'–'}</td></tr>`).join('');}catch(e){$('adminMonitorDetails').textContent='Monitoring nicht erreichbar: '+e.message;}}
async function runDatabaseCheck(){try{const d=await api('/api/admin/database/check');$('databaseCheckResult').innerHTML=`<b>${d.ok?'Datenbankprüfung erfolgreich':'Datenbankprüfung mit Hinweisen'}</b><br>`+(d.issues||[]).map(esc).join('<br>')+(d.checks||[]).map(x=>`<br>${esc(x.name)}: ${esc(x.status)} · ${fmt(x.records)} Datensätze`).join('');}catch(e){$('databaseCheckResult').textContent=e.message;}}
async function runSafeCardDedupe(){const box=$('cardDedupeRunResult');if(!confirm('Nachweisbare Dubletten zusammenführen? Vorher wird automatisch eine Sicherung der Kartenarchiv-Datei erstellt.'))return;box.textContent='Prüfe Karten-IDs, Bilddateien und Deckpositionen …';try{const d=await postJson('/api/admin/database/dedupe',{});box.innerHTML=`<b>${fmt(d.removed)} nachweisbare Dubletten zusammengeführt</b><br>${fmt(d.before)} gespeicherte Datensätze vorher · ${fmt(d.after)} danach<br>${fmt(d.catalog_after)} eindeutige Katalogkarten · ${fmt(d.unassigned)} nicht zugeordnet · Soll ${fmt(d.expected)} · ${fmt(d.over_expected)} über Soll<br>${d.backup?'Sicherung: '+esc(d.backup):'Keine Datenänderung nötig.'}<br>${esc(d.message||'')}`;await loadCardDuplicateCandidates();await refreshState();}catch(e){box.textContent='Bereinigung fehlgeschlagen: '+e.message;}}
async function loadCardDuplicateCandidates(){try{const d=await api('/api/admin/database/duplicate-candidates');const head=`<div class="info">${fmt(d.groups)} Kandidatengruppen · ${fmt(d.possible_excess_records)} mögliche Mehrfacheinträge · Katalog ${fmt(d.found_cards)} / Soll ${fmt(d.expected_cards)} · gespeichert ${fmt(d.stored_records||d.found_cards)} · ohne aktive Deck-Zuordnung ${fmt(d.unassigned_cards||0)}. ${esc(d.note||'')}</div>`;const rows=(d.items||[]).map(g=>`<div class="community-item" style="align-items:flex-start"><div class="community-item-main"><b>${esc(g.name)} · ${esc(g.rarity)}</b><small>${fmt(g.record_count)} Datensätze · möglicher Überhang ${fmt(g.possible_excess)}<br>${(g.variants||[]).map(v=>`ID ${esc(v.id)} · ${fmt(v.deck_count)} Decks${v.image_url?' · Bild vorhanden':''}`).join('<br>')}</small></div><span class="badge partial">Manuell prüfen</span></div>`).join('');$('cardDuplicateCandidates').innerHTML=head+(rows||'<div class="empty">Keine gleichnamigen Kandidatengruppen gefunden.</div>');}catch(e){$('cardDuplicateCandidates').textContent=e.message;}}
async function createBackup(){try{$('backupStatus').textContent='Backup wird erstellt …';const d=await postJson('/api/admin/backup/create',{});$('backupStatus').textContent=`Backup erstellt: ${d.backup.name} · ${(d.backup.bytes/1024).toFixed(1)} KB · ${d.backup.files} Dateien` ;await loadBackups();}catch(e){$('backupStatus').textContent=e.message;}}
async function loadBackups(){try{const d=await api('/api/admin/backup/list');$('backupItems').innerHTML=d.items.length?d.items.map(b=>`<div class="community-item"><div class="community-item-main"><b>${esc(b.name)}</b><small>${b.created_at?esc(new Date(b.created_at).toLocaleString('de-DE')):'Zeit unbekannt'} · ${(b.bytes/1024).toFixed(1)} KB · ${fmt(b.files)} Dateien ${b.warning?'· '+esc(b.warning):''}</small></div><div class="community-actions"><a class="muted-link" href="/api/admin/backup/download?name=${encodeURIComponent(b.name)}">Download ↗</a><button class="danger" onclick="restoreBackup('${esc(b.name)}')">Wiederherstellen</button></div></div>`).join(''):'<div class="empty">Noch keine lokalen Backups. Erstelle zuerst ein Backup.</div>';}catch(e){$('backupItems').textContent=e.message;}}
async function restoreBackup(name){if(!confirm('Backup '+name+' wiederherstellen? Der aktuelle Stand wird vorher automatisch gesichert.'))return;try{const d=await postJson('/api/admin/backup/restore',{name});$('backupStatus').textContent=d.message;await loadBackups();}catch(e){$('backupStatus').textContent=e.message;}}
async function submitSupportTicket(){const payload={category:$('ticketCategory').value,severity:$('ticketSeverity').value,title:$('ticketTitle').value,message:$('ticketMessage').value};try{const d=await postJson('/api/support/tickets',payload);$('supportStatus').textContent=d.message;if(d.ok){$('ticketTitle').value='';$('ticketMessage').value='';loadSupportData();}}catch(e){$('supportStatus').textContent=e.message;}}
async function loadSupportData(){if(!window.__dropdexIsModerator)return;try{const d=await api('/api/support/diagnostics');$('supportLog').textContent=(d.log_tail||[]).join('\n')||'Noch keine Logeinträge.';$('supportTickets').innerHTML=d.tickets.items.length?d.tickets.items.map(t=>`<div class="community-item"><div class="community-item-main"><b>${esc(t.id)} · ${esc(t.title)}</b><small>${esc(t.category)} · ${esc(t.severity)} · ${esc(new Date(t.created_at).toLocaleString('de-DE'))}<br>${esc(t.message)}</small></div><span class="badge partial">${esc(t.status)}</span></div>`).join(''):'<div class="empty">Noch keine Supportberichte gespeichert.</div>';}catch(e){$('supportLog').textContent=e.message;}}
setInterval(()=>{if(document.visibilityState!=='hidden'&&!$('adminMonitorView').classList.contains('hidden'))refreshAdminMonitor();},15000);
// Dropdex 6.0 – Tauschketten, Deck-Zielplaner, Verlauf, Nachfrage und Alarme.
async function loadChainProfiles(){try{const d=await api('/api/trade/profiles');$('chainProfileChecks').innerHTML=(d.items||[]).map(p=>`<label class="check-user"><input type="checkbox" value="${esc(p.uid)}" ${p.collection_status==='complete'?'checked':''}><span><b>${esc(p.username)}</b><br><small>${esc(tradeStatusText(p.collection_status))} · ${fmt(p.decks_scanned)} Sammlungsdecks geprüft</small></span></label>`).join('')||'<div class="empty">Keine Profile vorhanden.</div>';}catch(e){$('chainStatus').textContent=e.message;}}
async function runTradeChains(){const ids=[...$('chainProfileChecks').querySelectorAll('input:checked')].map(x=>x.value);if(ids.length<3||ids.length>50){alert('Bitte 3 bis 50 Profile auswählen.');return;}$('chainStatus').textContent='Suche nach geschlossenen Tauschkreisen …';$('chainResults').innerHTML='<div class="empty">Berechne Tauschketten …</div>';try{const d=await api('/api/trade/chains?'+new URLSearchParams({uids:ids.join(','),max_length:$('chainMaxLength').value}));if(!d.ready){$('chainStatus').textContent=d.message;return;}$('chainStatus').textContent=`${fmt(d.profiles)} Profile geprüft · ${fmt(d.total)} geschlossene Tauschketten gefunden.${d.partial_profiles?.length?' Unvollständige Profile: '+d.partial_profiles.join(', '):''}`;$('chainResults').innerHTML=d.chains.length?d.chains.map((c,i)=>`<div class="community-item" style="align-items:flex-start"><div class="community-item-main"><b>${i+1}. ${esc(c.profiles.join(' → '))} → ${esc(c.profiles[0])}</b><small><span class="rarity-pill">${esc(c.rarity_label)}</span> · ${fmt(c.length)} Beteiligte<br>${c.participants.map(p=>`<b>${esc(p.username)}</b> gibt ${esc(p.card.name)} (${esc(p.card.rarity_label)}) an ${esc(p.gives_to)} und erhält eine Karte von ${esc(p.receives_from)}`).join('<br>')}</small></div><span class="badge new">${fmt(c.length)} Tausche</span></div>`).join(''):'<div class="empty"><b>Keine geschlossene Tauschketten gefunden</b>Aktuell gibt es unter den ausgewählten Profilen keine passende 3- bis 5-Personen-Kette mit bestätigten Dubletten und Fehlplätzen gleicher Seltenheit.</div>';}catch(e){$('chainStatus').textContent='Fehler: '+e.message;}}
async function loadPlannerProfiles(){try{const [d,cfg]=await Promise.all([api('/api/trade/profiles'),api('/api/community/settings')]);const el=$('plannerProfile');const keep=el.value,own=cfg.settings?.my_profile_uid||'';el.innerHTML='<option value="">Profil auswählen …</option>'+(d.items||[]).map(p=>`<option value="${esc(p.uid)}">${esc(p.username)} · ${esc(tradeStatusText(p.collection_status))}</option>`).join('');if((d.items||[]).some(p=>p.uid===keep))el.value=keep;else if((d.items||[]).some(p=>p.uid===own))el.value=own;}catch(e){$('plannerStatus').textContent=e.message;}}
async function loadPlannerDecks(){const uid=$('plannerProfile').value;if(!uid)return;$('plannerDeck').innerHTML='<option value="">Decks werden geladen …</option>';try{const d=await api('/api/community/deck-options?uid='+encodeURIComponent(uid));$('plannerDeck').innerHTML='<option value="">Deck auswählen …</option>'+(d.items||[]).map(x=>`<option value="${esc(x.site_deck_id)}">${x.is_event?'🎪 Event · ':''}${esc(x.name)} · ${fmt(x.missing_slots)} fehlend</option>`).join('');$('plannerStatus').textContent=`Sammlungsstatus: ${tradeStatusText(d.status)} · ${fmt(d.items?.length||0)} Decks verfügbar.`;}catch(e){$('plannerStatus').textContent=e.message;}}
async function runDeckPlanner(){const uid=$('plannerProfile').value,deck=$('plannerDeck').value;if(!uid||!deck){alert('Bitte Profil und Deck auswählen.');return;}$('plannerResults').innerHTML='<div class="empty">Suche bestätigte Dubletten in anderen Sammlungen …</div>';try{const d=await api('/api/community/deck-completion?'+new URLSearchParams({uid,deck}));if(!d.ok){$('plannerStatus').textContent=d.error;return;}$('plannerSummary').innerHTML=`<div class="feature-card"><span class="k">Deck</span><b>${esc(d.deck.name)}</b><small>${d.deck.is_event?'Event-Deck':'Normales Deck'}</small></div><div class="feature-card"><span class="k">Fortschritt</span><b>${d.percent.toLocaleString('de-DE')}%</b><small>${fmt(d.owned)} / ${fmt(d.expected)} vorhanden</small></div><div class="feature-card"><span class="k">Fehlende Karten mit Anbieter</span><b>${fmt(d.matched_missing)} / ${fmt(d.missing)}</b><small>andere Profile mit freier Dublette</small></div>`;$('plannerStatus').textContent=`${d.username}: ${fmt(d.missing)} fehlende Karten · ${fmt(d.matched_missing)} davon aktuell tauschbar.`;$('plannerResults').innerHTML=d.missing_cards.length?d.missing_cards.map(c=>`<div class="community-item"><div class="community-item-main"><b>${esc(c.name)} <span class="rarity-pill">${esc(c.rarity_label)}</span></b><small>${esc(d.deck.name)} · Platz ${fmt(c.index)} · ${fmt(c.available_copies)} verfügbare Dubletten<br>${c.donors.length?c.donors.map(x=>`${esc(x.username)} · ${fmt(x.available_copies)} abgebbar · ${esc(tradeStatusText(x.collection_status))}`).join('<br>'):'Kein bestätigter Anbieter gefunden.'}</small></div><span class="badge ${c.donor_count?'new':'partial'}">${c.donor_count?fmt(c.donor_count)+' Anbieter':'Offen'}</span></div>`).join(''):'<div class="empty">Dieses Deck ist vollständig oder es wurden keine expliziten Fehlplätze gespeichert.</div>';}catch(e){$('plannerStatus').textContent=e.message;}}
async function loadHistoryProfiles(){try{const [d,cfg]=await Promise.all([api('/api/trade/profiles'),api('/api/community/settings')]);const el=$('historyProfile');const keep=el.value,own=cfg.settings?.my_profile_uid||'';el.innerHTML='<option value="">Profil auswählen …</option>'+(d.items||[]).map(p=>`<option value="${esc(p.uid)}">${esc(p.username)}</option>`).join('');if((d.items||[]).some(p=>p.uid===keep))el.value=keep;else if((d.items||[]).some(p=>p.uid===own))el.value=own;}catch(e){$('historyStatus').textContent=e.message;}}
async function loadCollectionHistory(){const uid=$('historyProfile').value;if(!uid)return;try{const d=await api('/api/community/history?uid='+encodeURIComponent(uid));$('historyStatus').textContent=`${fmt(d.total)} gespeicherte Basis-/Änderungseinträge.`;$('historyItems').innerHTML?null:null;$('historyItems').innerHTML=d.items.length?d.items.map(x=>`<div class="community-item" style="align-items:flex-start"><div class="community-item-main"><b>${x.kind==='baseline'?'Erste Sammlungsbasis':'Sammlungsänderung'} · ${esc(new Date(x.at).toLocaleString('de-DE'))}</b><small>Status: ${esc(tradeStatusText(x.status))} · ${fmt(x.metrics.owned_slots)} vorhanden · ${fmt(x.metrics.missing_slots)} fehlend · ${fmt(x.metrics.duplicate_copies)} Dubletten<br>${x.gained?.length?'Neu erhalten: '+x.gained.map(c=>esc(c.name)).join(', ')+'<br>':''}${x.lost?.length?'Nicht mehr vorhanden: '+x.lost.map(c=>esc(c.name)).join(', ')+'<br>':''}${x.duplicate_increases?.length?'Dubletten hinzugekommen: '+x.duplicate_increases.map(c=>esc(c.name)+' ×'+fmt(c.to)).join(', ')+'<br>':''}${x.decks_added?.length?'Neue Decks: '+fmt(x.decks_added.length):''}</small></div><span class="badge ${x.kind==='baseline'?'partial':'new'}">${esc(x.kind)}</span></div>`).join(''):'<div class="empty">Für dieses Profil ist noch kein Verlauf gespeichert. Der erste Eintrag entsteht mit dem nächsten erfolgreichen Sammlungs-Scan.</div>';}catch(e){$('historyStatus').textContent=e.message;}}
async function loadDemandRadar(){try{$('demandRows').innerHTML='<tr><td colspan="6">Berechne Nachfrage und Angebot …</td></tr>';const d=await api('/api/community/demand?limit=300');$('demandSummary').innerHTML=`<div class="feature-card"><span class="k">Profile mit Sammlung</span><b>${fmt(d.profiles_with_collection)}</b></div><div class="feature-card"><span class="k">Vollständige Profile</span><b>${fmt(d.complete_profiles)}</b></div><div class="feature-card"><span class="k">Gesuchte Kartenplätze</span><b>${fmt(d.total)}</b><small>eindeutige Karten mit mindestens einem Sucher</small></div>`;const rarity=$('demandRarity').value;const rows=(d.items||[]).filter(x=>!rarity||x.rarity===rarity);$('demandRows').innerHTML=rows.length?rows.map(x=>`<tr><td><b>${esc(x.name)}</b><br><small>${esc(x.deck)} #${fmt(x.index)}</small></td><td>${esc(x.rarity_label)}</td><td>${fmt(x.demand_profiles)} Profile<br><small>${x.seekers.slice(0,5).map(p=>esc(p.username)).join(', ')}</small></td><td>${fmt(x.available_copies)} in ${fmt(x.supply_profiles)} Profilen</td><td>${fmt(x.profiles_seen)}<br><small>${fmt(x.partial_evidence)} teilweise</small></td><td><b>${x.demand_supply_ratio.toLocaleString('de-DE')}</b></td></tr>`).join(''):'<tr><td colspan="6">Keine gesuchten Kartenplätze für diesen Filter gefunden.</td></tr>';$('demandRows').dataset.note=d.note||'';}catch(e){$('demandRows').innerHTML=`<tr><td colspan="6">${esc(e.message)}</td></tr>`;}}
async function loadAlertProfiles(){try{const [d,cfg]=await Promise.all([api('/api/trade/profiles'),api('/api/community/settings')]);const el=$('alertProfile');const keep=el.value,own=cfg.settings?.my_profile_uid||'';el.innerHTML='<option value="">Profil auswählen …</option>'+(d.items||[]).map(p=>`<option value="${esc(p.uid)}">${esc(p.username)} · ${esc(tradeStatusText(p.collection_status))}</option>`).join('');if((d.items||[]).some(p=>p.uid===keep))el.value=keep;else if((d.items||[]).some(p=>p.uid===own))el.value=own;await loadAlertCandidates();}catch(e){$('alertStatus').textContent=e.message;}}
async function loadAlertCandidates(){const uid=$('alertProfile').value;if(!uid)return;try{const d=await api('/api/community/wishlist?uid='+encodeURIComponent(uid));$('alertCard').innerHTML='<option value="">Fehlende Karte auswählen …</option>'+(d.candidates||[]).map(c=>`<option value="${esc(c.card_key)}">${esc(c.rarity_label)} · ${esc(c.name)} · ${esc(c.deck)} #${fmt(c.index)}</option>`).join('');}catch(e){$('alertStatus').textContent=e.message;}}
async function createAlertRuleUi(){const uid=$('alertProfile').value,key=$('alertCard').value;if(!uid||!key){alert('Bitte Profil und fehlende Karte auswählen.');return;}try{const d=await postJson('/api/community/alerts/create',{uid,card_key:key});$('alertStatus').textContent=d.message;await loadAlertsUi();}catch(e){$('alertStatus').textContent=e.message;}}
async function loadAlertsUi(){try{const d=await api('/api/community/alerts');$('alertStatus').textContent=`${fmt(d.active_rules)} aktive Alarmregeln · ${fmt(d.unread)} ungelesene Hinweise.`;$('alertRules').innerHTML=d.rules.length?d.rules.map(r=>`<div class="community-item"><div class="community-item-main"><b>${esc(r.card_name)} · ${esc(r.rarity_label)}</b><small>${esc(r.username)} sucht diese Karte · ${esc(r.deck)}</small></div>${r.enabled?`<button class="danger" onclick="deleteAlertRuleUi('${esc(r.id)}')">Deaktivieren</button>`:'<span class="badge">Deaktiviert</span>'}</div>`).join(''):'<div class="empty">Noch keine Alarmregeln.</div>';$('alertEvents').innerHTML=d.events.length?d.events.map(e=>`<div class="community-item"><div class="community-item-main"><b>${esc(e.message)}</b><small>${esc(new Date(e.at).toLocaleString('de-DE'))} · ${e.read?'Gelesen':'Ungelesen'}</small></div>${e.read?'':'<button onclick="markAlertReadUi(\''+esc(e.id)+'\')">Als gelesen markieren</button>'}</div>`).join(''):'<div class="empty">Noch keine Benachrichtigungen.</div>';}catch(e){$('alertStatus').textContent=e.message;}}
async function deleteAlertRuleUi(id){try{const d=await postJson('/api/community/alerts/delete',{alert_id:id});$('alertStatus').textContent=d.message;await loadAlertsUi();}catch(e){$('alertStatus').textContent=e.message;}}
async function markAlertReadUi(id){try{await postJson('/api/community/alerts/read',{event_id:id});await loadAlertsUi();}catch(e){alert(e.message);}}

function safetyStatusLabel(value){return value==='owned'?'Besitzt':value==='missing'?'Fehlt bestätigt':'Unbekannt';}
function tradeStatusLabel(value){return ({planned:'Vorgemerkt',contacted:'Kontaktiert',agreed:'Vereinbart',completed:'Abgeschlossen',cancelled:'Abgebrochen'})[value]||value||'–';}
async function loadSafetyCenter(){
 try{
  await loadCommunityProfiles();
  const sel=$('safetyProfileSelect');if(!sel)return;
  if(!sel.value&&defaultCommunityProfileUid)sel.value=defaultCommunityProfileUid;
  const uid=sel.value||defaultCommunityProfileUid;
  if(!uid){$('safetyStatus').textContent='Bitte zuerst unter „Mein Profil“ dein eigenes Profil hinterlegen.';$('safetySummary').innerHTML='<div class="empty">Kein eigenes Profil ausgewählt.</div>';return;}
  $('safetyStatus').textContent='Bestand, Reservierungen und Partner-Angebote werden geprüft …';
  const [safe,partners,history]=await Promise.all([
   api('/api/community/safety?uid='+encodeURIComponent(uid)),
   api('/api/community/partner-radar'),
   api('/api/community/trade-history')
  ]);
  if(!safe.ok){$('safetyStatus').textContent=safe.error||'Inventar konnte nicht geladen werden.';return;}
  const sm=safe.summary||{};const age=safe.freshness?.age_days;
  $('safetyStatus').textContent=`${esc(safe.username)} · Scan: ${safe.freshness?.last_checked?new Date(safe.freshness.last_checked).toLocaleString('de-DE'):'Zeitpunkt unbekannt'} · ${safe.freshness?.stale?'VERALTET – bitte neu prüfen':(age===null?'Aktualität unbekannt':`vor ${fmt(age)} Tagen geprüft`)}. ${esc(safe.note||'')}`;
  $('safetySummary').innerHTML=[['Kartenplätze',sm.total_slots||0,'gesamtes Inventar'],['Besitz bestätigt',sm.owned_slots||0,'eigene Kartenplätze'],['Dubletten gesamt',sm.duplicate_copies||0,'ohne letzte Schutzkopie'],['Reserviert',sm.reserved_copies||0,'in aktiven oder abgeschlossenen Tauschen'],['Frei tauschbar',sm.free_duplicate_copies||0,'nach allen Reservierungen'],['Unbekannt',sm.unknown_slots||0,'nicht als fehlend gewertet']].map(x=>`<div class="feature-card"><span class="k">${esc(x[0])}</span><b>${fmt(x[1])}</b><small>${esc(x[2])}</small></div>`).join('');
  $('safetyInventoryRows').innerHTML=safe.items?.length?safe.items.map(c=>{
   const src=c.quantity_evidence||c.quantity_source||'keine Mengenquelle';
   const scan=c.quantity_observed_at||c.scan_last_checked||'';
   const badges=c.ownership_status==='owned'?(c.duplicate_copies>0?'Besitzt + Dublette':'Besitzt'):(c.ownership_status==='missing'?'Fehlt bestätigt':'Unbekannt');
   return `<tr><td><b>${esc(c.name)}</b><br><small>${esc(c.deck)} · #${fmt(c.index)}</small></td><td><span class="rarity-pill">${esc(c.rarity_label||'Unbekannt')}</span></td><td>${esc(badges)} · ×${fmt(c.copies_owned||0)}</td><td>${fmt(c.protected_copies||0)}</td><td>${fmt(c.duplicate_copies||0)}</td><td>${fmt(c.reserved_copies||0)}</td><td><b>${fmt(c.free_copies||0)}</b></td><td><small>${esc(src)}${scan?'<br>'+esc(new Date(scan).toLocaleString('de-DE')):''}${c.identity_conflict?'<br><b style="color:#ffaaaa">Identitätskonflikt</b>':''}</small></td></tr>`;
  }).join(''):'<tr><td colspan="8">Für dieses Profil sind noch keine Kartenplätze erfasst.</td></tr>';
  renderPartnerRadar(partners);renderTradeHistory(history);
 }catch(e){$('safetyStatus').textContent='Sicherheitsprüfung fehlgeschlagen: '+e.message;}
}
function renderPartnerRadar(data){
 $('partnerRadarNote').textContent=data.note||'';
 if(!data.ready){$('partnerRadarRows').innerHTML=`<div class="empty">${esc(data.message||'Kein Partner-Radar verfügbar.')}</div>`;return;}
 $('partnerRadarRows').innerHTML=data.items?.length?data.items.map(p=>{
  const label=p.trust_label||'unknown';const title=label==='reliable'?'Meine Notiz: zuverlässig':label==='caution'?'Meine Notiz: vorsichtig':'Noch keine Einstufung';
  const offers=(p.offers||[]).slice(0,4).map(o=>`<div class="market-match-row"><div class="meta"><b>${esc(o.card_name)}</b><div class="market-offer-meta">${esc(o.rarity_label)} · ${esc(o.deck)} · ${fmt(o.available_now)} freie Kopien · passende Gegenkarten ${fmt(o.matching_give_cards?.length||0)}</div></div></div>`).join('');
  return `<div class="market-plan-card"><div style="display:flex;justify-content:space-between;gap:12px;align-items:flex-start"><div><b>${esc(p.username)}</b><small style="display:block;color:var(--muted)">${fmt(p.matching_offers)} passende Angebote · ${fmt(p.completed_trades)} lokal abgeschlossene Tausche · ${fmt(p.active_trades)} aktiv · ${fmt(p.cancelled_trades)} abgebrochen</small></div><span class="badge ${label==='reliable'?'new':label==='caution'?'partial':''}">${esc(title)}</span></div>${offers||'<div class="sub">Keine passenden Angebotskarten.</div>'}<div class="community-form" style="margin-top:10px"><label>Deine lokale Einschätzung<select id="partner-label-${esc(p.uid)}"><option value="unknown" ${label==='unknown'?'selected':''}>Unbekannt</option><option value="reliable" ${label==='reliable'?'selected':''}>Zuverlässig (eigene Erfahrung)</option><option value="caution" ${label==='caution'?'selected':''}>Vorsicht (eigene Erfahrung)</option></select></label><label>Private Notiz<input id="partner-note-${esc(p.uid)}" maxlength="500" value="${esc(p.note||'')}" placeholder="Eigene Erfahrung / Notiz"></label></div><div class="community-actions" style="margin-top:8px"><button onclick="savePartnerMemo('${esc(p.uid)}')">Partner-Notiz speichern</button></div></div>`;
 }).join(''):'<div class="empty">Aktuell keine passenden Partner gefunden. Der Radar braucht frische Sammlungen und veröffentlichte Dubletten-Angebote.</div>';
}
function renderTradeHistory(data){
 $('tradeHistorySummary').innerHTML=[['Statusereignisse',data.total||0],['Abgeschlossen',data.completed||0],['Aktiv',data.active||0],['Abgebrochen',data.cancelled||0]].map(x=>`<div class="feature-card"><span class="k">${esc(x[0])}</span><b>${fmt(x[1])}</b></div>`).join('');
 $('tradeHistoryRows').innerHTML=data.items?.length?data.items.map(x=>`<tr><td>${x.at?esc(new Date(x.at).toLocaleString('de-DE')):'–'}</td><td><b>${esc(x.partner_username||x.partner_uid||'–')}</b></td><td>${esc(x.give_card_name||'–')}</td><td>${esc(x.want_card_name||'–')}</td><td>${esc(x.status_label||tradeStatusLabel(x.status))}${x.imported_from_existing_plan?' · <small>übernommen</small>':''}</td></tr>`).join(''):'<tr><td colspan="5">Noch keine Tauschstatus gespeichert. Neue Tauschpläne werden ab jetzt automatisch protokolliert.</td></tr>';
}
async function savePartnerMemo(uid){try{const trust_label=$('partner-label-'+uid)?.value||'unknown';const note=$('partner-note-'+uid)?.value||'';const d=await postJson('/api/community/partners/update',{partner_uid:uid,trust_label,note});$('partnerRadarNote').textContent=d.message||'Gespeichert.';await loadSafetyCenter();}catch(e){alert(e.message);}}
function exportSafetyInventory(format){const uid=$('safetyProfileSelect')?.value||defaultCommunityProfileUid;if(!uid){alert('Bitte zuerst ein Profil auswählen.');return;}const ext=['xlsx','json'].includes(format)?format:'csv';window.location.href='/api/community/export/inventory.'+ext+'?uid='+encodeURIComponent(uid);}
function exportTradeHistory(format){const ext=['xlsx','json'].includes(format)?format:'csv';window.location.href='/api/community/export/trade-history.'+ext;}

setInterval(()=>{if(!$('marketplaceView').classList.contains('hidden'))loadMarketplace();},20000);
loadSearchSelection();
setInterval(()=>{if(document.visibilityState!=='hidden'&&!$('adminMonitorView').classList.contains('hidden'))refreshScraperDashboard();},10000);
'''
    extra_js += r'''

// Dropdex Twitch login/session gate and account administration.
let accessUserTimer = null;
function debouncedAccessUsers(){clearTimeout(accessUserTimer);accessUserTimer=setTimeout(loadAccessUsers,300);}
async function loadAccessUsers(){
 const rows=$('accountAccessRows');if(!rows)return;
 try{
  const q=$('accountAccessSearch')?.value||'';
  const r=await fetch('/api/admin/access-users?q='+encodeURIComponent(q),{cache:'no-store'});
  const d=await r.json();if(!r.ok)throw new Error(d.error||('HTTP '+r.status));
  const items=d.items||[];
  const stats=[['Konten',items.length],['Freigaben',items.filter(x=>x.is_approved).length],['Warten',items.filter(x=>!x.is_approved&&!x.is_banned).length],['Gesperrt',items.filter(x=>x.is_banned).length]];
  $('accountAccessSummary').innerHTML=stats.map(x=>'<div class="feature-card"><span class="k">'+esc(x[0])+'</span><b>'+fmt(x[1])+'</b></div>').join('');
  rows.innerHTML=items.length?items.map(function(u){
   const role=u.is_admin?'🛡️ Admin':(u.is_supporter?'🧡 Supporter':'Zuschauer');
   const state=u.is_banned?'🚫 Gesperrt':(u.is_approved?'✅ Freigegeben':'⏳ Wartet auf Freigabe');
   const id=Number(u.id), actions=[];
   const addButton=function(action,label,klass){
    const cl=klass?' class="'+klass+'"':'';
    actions.push('<button'+cl+' data-access-action="'+action+'" data-access-user="'+id+'">'+label+'</button>');
   };
   if(!u.is_approved&&!u.is_banned)addButton('approve','✅ Freigeben','primary');
   if(u.is_banned&&u.can_moderate)addButton('unban','🔓 Entsperren','');
   if(u.is_approved&&u.can_revoke)addButton('revoke','↩ Freigabe entziehen','');
   if(!u.is_banned&&u.can_moderate)addButton('ban','🚫 Sperren','danger');
   if(window.__dropdexIsAdmin&&String(u.id)!==String(window.__dropdexCurrentUser.id)){
    addButton(u.is_admin?'remove_admin':'make_admin',u.is_admin?'Admin entziehen':'Zum Admin machen','');
    addButton(u.is_supporter?'remove_supporter':'make_supporter',u.is_supporter?'Support entziehen':'Zum Support machen','');
   }
   const avatar=u.profile_image_url?'<img src="'+esc(u.profile_image_url)+'" style="width:36px;height:36px;border-radius:50%;object-fit:cover">':'👤';
   const last=u.last_seen||u.last_login||'–';
   return '<tr><td><div style="display:flex;align-items:center;gap:9px">'+avatar+'<div><b>'+esc(u.twitch_username||'Unbekannt')+'</b><br><small>'+esc(u.twitch_id||'')+'</small></div></div></td><td>'+role+'</td><td>'+state+'</td><td>'+esc(last)+'</td><td><div class="community-actions">'+(actions.join('')||'<span class="sub">Keine Aktion verfügbar</span>')+'</div></td></tr>';
  }).join(''):'<tr><td colspan="5">Keine Konten gefunden.</td></tr>';
  rows.querySelectorAll('button[data-access-action]').forEach(function(button){
   button.addEventListener('click',function(){
    updateAccessUser(Number(button.dataset.accessUser),button.dataset.accessAction);
   });
  });
  $('accountAccessStatus').textContent=items.length+' Konten geladen. Änderungen werden sofort für den nächsten Zugriff wirksam.';
 }catch(e){rows.innerHTML='<tr><td colspan="5">'+esc(e.message)+'</td></tr>';$('accountAccessStatus').textContent='Konten konnten nicht geladen werden.';}
}
async function updateAccessUser(id,action){
 if(!confirm('Diese Änderung wirklich durchführen?'))return;
 try{const d=await postJson('/api/admin/access-user/update',{user_id:id,action});$('accountAccessStatus').textContent=d.message||'Änderung gespeichert.';await loadAccessUsers();await refreshDropdexAuth(true);}
 catch(e){$('accountAccessStatus').textContent=e.message;}
}
async function revokeAllApprovals(){
 if(!$('confirmMassRevoke')?.checked)return;
 if(!confirm('Wirklich allen Nicht-Admins die Freigabe entziehen?'))return;
 try{const d=await postJson('/api/admin/access-approvals/revoke-all',{});$('accountAccessStatus').textContent=d.message||'Freigaben wurden entzogen.';await loadAccessUsers();}
 catch(e){$('accountAccessStatus').textContent=e.message;}
}
(function installDropdexAuthGate(){
 const style=document.createElement('style');
 style.textContent='#dropdexAuthGate{position:fixed;inset:0;z-index:999999;display:grid;place-items:center;padding:24px;background:radial-gradient(circle at 50% 15%,#1c2944,#090e18 65%);color:#eaf0fb;font-family:Inter,Segoe UI,Arial,sans-serif}#dropdexAuthGate[hidden]{display:none!important}.ddx-auth-card{width:min(520px,100%);border:1px solid #33425f;border-radius:22px;background:#111a2a;box-shadow:0 24px 80px #0009;padding:30px}.ddx-auth-mark{font-size:38px;text-align:center}.ddx-auth-card h1{text-align:center;font-size:23px;margin:12px 0 8px}.ddx-auth-card p{color:#aab8d0;text-align:center;font-size:13px;line-height:1.6}.ddx-auth-actions{display:grid;gap:10px;margin-top:22px}.ddx-auth-btn{border:0;border-radius:11px;padding:13px 15px;background:#8b7cff;color:#fff;font-weight:800;cursor:pointer}.ddx-auth-btn.secondary{background:#26344e;border:1px solid #405170}.ddx-auth-status{margin-top:15px;text-align:center;color:#ffd98b;font-size:12px;line-height:1.5}.ddx-auth-user{display:flex;align-items:center;justify-content:center;gap:10px;margin:14px 0}.ddx-auth-user img{width:42px;height:42px;border-radius:50%;object-fit:cover}.ddx-account-chip{display:inline-flex;align-items:center;gap:8px;margin-left:10px;padding:5px 9px;border:1px solid #344360;border-radius:999px;color:#cbd7eb;font-size:11px}.ddx-account-chip button{padding:4px 8px;font-size:10px}';
 document.head.appendChild(style);
 const gate=document.createElement('div');gate.id='dropdexAuthGate';
 gate.innerHTML='<div class="ddx-auth-card"><div class="ddx-auth-mark">🔄</div><h1>Dropdex Tauschbörse</h1><p id="ddxAuthMessage">Anmeldung und Kontofreigabe werden geprüft …</p><div id="ddxAuthUser" class="ddx-auth-user" hidden></div><div class="ddx-auth-actions"><button id="ddxAuthLogin" class="ddx-auth-btn" hidden>🟣 Mit Twitch anmelden</button><button id="ddxAuthLogout" class="ddx-auth-btn secondary" hidden>Abmelden</button><button id="ddxAuthRetry" class="ddx-auth-btn secondary" hidden>Erneut prüfen</button></div><div id="ddxAuthStatus" class="ddx-auth-status"></div></div>';
 document.body.appendChild(gate);
 const message=$('ddxAuthMessage'),status=$('ddxAuthStatus'),login=$('ddxAuthLogin'),logout=$('ddxAuthLogout'),retry=$('ddxAuthRetry'),userBox=$('ddxAuthUser');
 login.addEventListener('click',function(){login.disabled=true;login.textContent='Twitch-Login wird geöffnet …';window.location.href='/auth/twitch/start';});
 logout.addEventListener('click',async function(){try{await fetch('/api/auth/logout',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});}catch(e){}window.location.reload();});
 retry.addEventListener('click',function(){window.refreshDropdexAuth(false);});
 window.__dropdexAuthReady=false;window.__dropdexAuthApproved=false;window.__dropdexIsAdmin=false;window.__dropdexIsModerator=false;window.__dropdexCurrentUser=null;
 window.refreshDropdexAuth=async function(silent){
  const wasApproved=!!window.__dropdexAuthApproved;
  if(!(silent&&wasApproved))gate.hidden=false;
  login.hidden=true;logout.hidden=true;retry.hidden=true;userBox.hidden=true;status.textContent='';
  if(!(silent&&wasApproved))message.textContent='Anmeldung und Kontofreigabe werden geprüft …';
  try{
   const response=await fetch('/api/auth/status',{cache:'no-store'});const d=await response.json();window.__dropdexAuthReady=true;
   if(!d.database_ready){window.__dropdexAuthApproved=false;window.__dropdexIsAdmin=false;window.__dropdexIsModerator=false;gate.hidden=false;message.textContent='Die zentrale Konto-Datenbank ist noch nicht verbunden.';status.textContent=d.error||'Firebase-Zugangsdaten fehlen.';retry.hidden=false;return;}
   if(!d.oauth_configured){window.__dropdexAuthApproved=false;window.__dropdexIsAdmin=false;window.__dropdexIsModerator=false;gate.hidden=false;message.textContent='Der Twitch-Login ist noch nicht eingerichtet.';status.textContent='Hinterlege TWITCH_CLIENT_ID, TWITCH_CLIENT_SECRET und TWITCH_REDIRECT_URI sowie die bestehende Firebase-Konfiguration. Details stehen in README.md.';retry.hidden=false;return;}
   if(!d.authenticated){window.__dropdexAuthApproved=false;window.__dropdexIsAdmin=false;window.__dropdexIsModerator=false;window.__dropdexCurrentUser=null;gate.hidden=false;message.textContent='Melde dich mit deinem Twitch-Konto an, um die Tauschbörse zu nutzen.';login.hidden=false;status.textContent='Neue Konten benötigen zuerst die Freigabe durch Admin oder Support.';return;}
   const u=d.user||{};window.__dropdexCurrentUser=u;window.__dropdexIsAdmin=!!u.is_admin;window.__dropdexIsModerator=!!(u.is_admin||u.is_supporter);
   userBox.hidden=false;userBox.innerHTML=(u.profile_image_url?'<img src="'+esc(u.profile_image_url)+'">':'<span style="font-size:30px">👤</span>')+'<b>'+esc(u.twitch_username||'Twitch-Nutzer')+'</b>';logout.hidden=false;
   if(u.is_banned){window.__dropdexAuthApproved=false;gate.hidden=false;message.textContent='Dein Konto wurde gesperrt.';status.textContent='Bitte wende dich an den Dropdex-Support.';return;}
   if(!u.is_approved){window.__dropdexAuthApproved=false;gate.hidden=false;message.textContent='Dein Konto wartet noch auf Freigabe.';status.textContent='Ein Admin oder Supporter muss deinen Zugang freigeben. Sobald das geschehen ist, erhältst du automatisch Zugriff.';return;}
   window.__dropdexAuthApproved=true;gate.hidden=true;
   const adminTabs=['account-access','admin-users','admin-monitor','admin-backup'];
   for(const tab of adminTabs){const b=document.querySelector('.nav button[data-tab="'+tab+'"]');if(b)b.style.display=(tab==='account-access'?window.__dropdexIsModerator:window.__dropdexIsAdmin)?'':'none';}
   const adminLabel=$('adminNavLabel');if(adminLabel)adminLabel.style.display=(window.__dropdexIsAdmin||window.__dropdexIsModerator)?'':'none';
   const supportLabel=$('supportNavLabel');if(supportLabel)supportLabel.style.display='';
   ['supportDiagnosticsLogPanel','supportDiagnosticsTicketsPanel','supportDiagnosticsRefresh','supportDiagnosticsExport'].forEach(function(id){const el=$(id);if(el)el.style.display=window.__dropdexIsModerator?'':'none';});
   const mass=$('massRevokePanel');if(mass)mass.style.display=window.__dropdexIsAdmin?'':'none';
   const topActions=document.querySelector('.top .actions');
   if(topActions&&!$('ddxAccountChip')){const chip=document.createElement('span');chip.id='ddxAccountChip';chip.className='ddx-account-chip';chip.textContent=(u.is_admin?'🛡️ Admin':(u.is_supporter?'🧡 Support':'👤 '+(u.twitch_username||'Konto')));const b=document.createElement('button');b.textContent='Abmelden';b.addEventListener('click',function(){logout.click();});chip.appendChild(b);topActions.appendChild(chip);}
   if(new URLSearchParams(location.search).has('auth'))history.replaceState({},'',location.pathname);
  }catch(e){window.__dropdexAuthReady=true;if(silent&&wasApproved){console.warn('Dropdex account status refresh failed:',e);return;}gate.hidden=false;window.__dropdexAuthApproved=false;message.textContent='Der Anmeldestatus konnte nicht geladen werden.';status.textContent=e.message;retry.hidden=false;}
 };
 window.refreshDropdexAuth(false);
 document.addEventListener('DOMContentLoaded',function(){
  const q=$('accountAccessSearch'),search=$('accountAccessSearchButton'),refresh=$('accountAccessRefreshButton'),mass=$('massRevokeButton'),confirmBox=$('confirmMassRevoke');
  if(q)q.addEventListener('input',debouncedAccessUsers);
  if(search)search.addEventListener('click',loadAccessUsers);
  if(refresh)refresh.addEventListener('click',loadAccessUsers);
  if(mass)mass.addEventListener('click',revokeAllApprovals);
  if(confirmBox&&mass)confirmBox.addEventListener('change',function(){mass.disabled=!confirmBox.checked;});
 });
 window.setInterval(function(){if(document.visibilityState!=='hidden')window.refreshDropdexAuth(true);},20000);
})();

    '''
    html = html.replace('</script></body></html>', extra_js + '</script></body></html>', 1)
    return html


def _make_xlsx_bytes(headers: list[str], rows: list[list[Any]], sheet_name: str = "Daten") -> bytes:
    """Erzeugt eine einfache, vollständig lokale XLSX-Datei ohne zusätzliche Abhängigkeit."""
    import xml.etree.ElementTree as ET
    from zipfile import ZIP_DEFLATED
    def col_name(number: int) -> str:
        name = ""
        while number:
            number, rem = divmod(number - 1, 26)
            name = chr(65 + rem) + name
        return name
    all_rows = [headers] + rows
    sheet_rows = []
    for row_index, row in enumerate(all_rows, 1):
        cells = []
        for col_index, value in enumerate(row, 1):
            address = f"{col_name(col_index)}{row_index}"
            text_value = "" if value is None else str(value)
            safe_text = escape(text_value)
            cells.append(f'<c r="{address}" t="inlineStr"><is><t xml:space="preserve">{safe_text}</t></is></c>')
        sheet_rows.append(f'<row r="{row_index}">' + "".join(cells) + "</row>")
    safe_sheet = re.sub(r"[^A-Za-z0-9 _-]", "", sheet_name)[:31] or "Daten"
    xml = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
           '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
           'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
           '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>'
           '<sheetFormatPr defaultRowHeight="18"/><sheetData>' + "".join(sheet_rows) + '</sheetData>'
           '<autoFilter ref="A1:' + col_name(max(1, len(headers))) + str(max(1, len(all_rows))) + '"/>'
           '</worksheet>')
    workbook = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<sheets><sheet name="' + escape(safe_sheet, quote=True) + '" sheetId="1" r:id="rId1"/></sheets></workbook>')
    content_types = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                     '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                     '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                     '<Default Extension="xml" ContentType="application/xml"/>'
                     '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                     '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                     '</Types>')
    root_rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                 '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                 '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
                 '</Relationships>')
    wb_rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
               '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
               '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
               '</Relationships>')
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/worksheets/sheet1.xml", xml)
    return output.getvalue()


class RequestHandler(BaseHTTPRequestHandler):
    server_version = f"DropdexArchiv/{APP_VERSION}"

    def _session_token(self) -> str:
        from http.cookies import SimpleCookie
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
            morsel = cookie.get(AUTH_COOKIE_NAME)
            return morsel.value if morsel else ""
        except Exception:
            return ""

    def _current_account(self) -> dict[str, Any] | None:
        token = self._session_token()
        if not token or not ensure_auth_database()[0]:
            return None
        try:
            user = account_db.get_user_by_session_token(token)
            if user:
                account_db.touch_last_seen(user["id"])
            return user
        except Exception:
            logging.exception("Dropdex-Session konnte nicht geprüft werden")
            return None

    def _require_api_account(self, path: str, *, allow_pending_ticket: bool = False) -> dict[str, Any] | None:
        ok, error = ensure_auth_database()
        if not ok:
            self.send_json({"error": "Account-Datenbank nicht verfügbar", "detail": error}, 503)
            return None
        user = self._current_account()
        if not user:
            self.send_json({"error": "Bitte zuerst mit Twitch anmelden.", "auth_required": True}, 401)
            return None
        if user.get("is_banned"):
            self.send_json({"error": "Dein Konto ist gesperrt.", "auth_state": "banned"}, 403)
            return None
        if not user.get("is_approved") and not (allow_pending_ticket and path == "/api/support/tickets"):
            self.send_json({"error": "Dein Konto wartet noch auf Freigabe durch Admin oder Support.", "auth_state": "pending"}, 403)
            return None
        moderator_paths = {"/api/admin/access-users", "/api/admin/access-user/update", "/api/admin/access-approvals/revoke-all"}
        is_admin = bool(user.get("is_admin"))
        is_moderator = is_admin or bool(user.get("is_supporter"))
        if path.startswith("/api/admin/") and path not in moderator_paths and not is_admin:
            self.send_json({"error": "Dieser Adminbereich ist nur für Admins freigegeben."}, 403)
            return None
        if path.startswith("/api/support/diagnostics") and not is_moderator:
            self.send_json({"error": "Diagnose und Ticketübersicht sind Admins und Supportern vorbehalten."}, 403)
            return None
        return user

    def _auth_status(self) -> None:
        ok, error = ensure_auth_database()
        oauth_ok = bool(twitch_auth and twitch_auth.is_configured())
        if not ok:
            self.send_json({"database_ready": False, "oauth_configured": oauth_ok, "authenticated": False, "error": error}, 503)
            return
        user = self._current_account()
        self.send_json({
            "database_ready": True, "oauth_configured": oauth_ok, "authenticated": bool(user),
            "user": _public_account_fields(user) if user else None,
            "approved": bool(user and user.get("is_approved")),
            "banned": bool(user and user.get("is_banned")),
        })

    def _start_twitch_login(self) -> None:
        if self.client_address[0] not in {"127.0.0.1", "::1"}:
            self.send_json({"error": "Twitch-Login ist nur lokal erlaubt."}, 403)
            return
        ok, error = ensure_auth_database()
        if not ok:
            self.send_bytes(("<h2>Dropdex-Konto-Datenbank fehlt</h2><p>" + escape(error) + "</p>").encode("utf-8"), "text/html; charset=utf-8", 503)
            return
        if not twitch_auth or not twitch_auth.is_configured():
            self.send_bytes(b"<h2>Twitch-Login nicht eingerichtet</h2><p>TWITCH_CLIENT_ID, TWITCH_CLIENT_SECRET und TWITCH_REDIRECT_URI muessen gesetzt sein.</p><p>Redirect: http://127.0.0.1:8786/auth/twitch/callback</p>", "text/html; charset=utf-8", 503)
            return
        self.send_bytes("Weiterleitung zu Twitch …".encode("utf-8"), "text/plain; charset=utf-8", 302, {"Location": twitch_auth.get_login_url()})

    def _finish_twitch_login(self, params: dict[str, list[str]]) -> None:
        if self.client_address[0] not in {"127.0.0.1", "::1"}:
            self.send_json({"error": "Twitch-Callback ist nur lokal erlaubt."}, 403)
            return
        code = (params.get("code") or [""])[0]
        state = (params.get("state") or [""])[0]
        error_param = (params.get("error_description") or params.get("error") or [""])[0]
        if error_param:
            self.send_bytes(("<h2>Twitch-Login abgebrochen</h2><p>" + escape(error_param) + "</p><a href='/'>Zurück zu Dropdex</a>").encode("utf-8"), "text/html; charset=utf-8", 400)
            return
        if not code or not twitch_auth or not twitch_auth.verify_state(state):
            self.send_bytes("<h2>Login fehlgeschlagen</h2><p>Der Login-Versuch ist ungültig oder abgelaufen.</p><a href='/'>Erneut versuchen</a>".encode("utf-8"), "text/html; charset=utf-8", 400)
            return
        access_token = twitch_auth.exchange_code_for_token(code)
        twitch_user = twitch_auth.get_twitch_user(access_token) if access_token else None
        if not twitch_user:
            self.send_bytes(b"<h2>Twitch-Login fehlgeschlagen</h2><p>Twitch-Nutzerdaten konnten nicht geladen werden.</p><a href='/'>Erneut versuchen</a>", "text/html; charset=utf-8", 502)
            return
        try:
            user = account_db.get_or_create_user(**twitch_user)
            twitch_id = str(user.get("twitch_id") or "")
            if twitch_id in BOOTSTRAP_ADMIN_TWITCH_IDS and not user.get("is_admin"):
                account_db.set_admin(user["id"], True)
                user = account_db.get_user_by_twitch_id(twitch_id) or user
            if twitch_id in BOOTSTRAP_SUPPORTER_TWITCH_IDS and not user.get("is_supporter"):
                account_db.set_supporter(user["id"], True)
                user = account_db.get_user_by_twitch_id(twitch_id) or user
            session = account_db.create_session(twitch_id)
            cookie = f"{AUTH_COOKIE_NAME}={session}; Path=/; Max-Age={AUTH_SESSION_MAX_AGE}; HttpOnly; SameSite=Lax"
            page = "<!doctype html><meta charset='utf-8'><title>Dropdex Login</title><p>Login erfolgreich. Dropdex wird geöffnet …</p><script>location.replace('/?auth=success')</script>"
            self.send_bytes(page.encode("utf-8"), "text/html; charset=utf-8", 200, {"Set-Cookie": cookie, "Referrer-Policy": "no-referrer"})
        except Exception as exc:
            logging.exception("Twitch-Account konnte nicht angelegt/geladen werden")
            self.send_bytes(("<h2>Dropdex-Login fehlgeschlagen</h2><p>" + escape(str(exc)) + "</p><a href='/'>Zurück</a>").encode("utf-8"), "text/html; charset=utf-8", 500)

    def _logout(self) -> None:
        token = self._session_token()
        try:
            if token and ensure_auth_database()[0]:
                account_db.delete_session(token)
        except Exception:
            logging.exception("Dropdex-Logout fehlgeschlagen")
        expired = f"{AUTH_COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"
        raw = json.dumps({"ok": True}, ensure_ascii=False).encode("utf-8")
        self.send_bytes(raw, "application/json; charset=utf-8", 200, {"Set-Cookie": expired})

    def _check_post_origin(self) -> bool:
        origin = self.headers.get("Origin", "")
        allowed = {f"http://{HOST}:{PORT}", f"http://localhost:{PORT}"}
        if origin and origin not in allowed:
            self.send_json({"error": "Ungültige Herkunft der Anfrage."}, 403)
            return False
        return True

    def log_message(self, fmt: str, *args: Any) -> None:
        message = fmt % args if args else fmt
        # Routine WebUI-Polls erzeugen sonst tausende Logzeilen und unnötige Datenträgerlast.
        if re.search(r'"\s[45]\d\d\s', message):
            logging.warning("HTTP %s - %s", self.address_string(), message)
        elif re.search(r'"\s3\d\d\s', message):
            logging.debug("HTTP %s - %s", self.address_string(), message)

    def send_bytes(self, data: bytes, content_type: str, status: int = 200,
                   extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_json(self, payload: Any, status: int = 200) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_bytes(raw, "application/json; charset=utf-8", status)

    def read_json_payload(self, maximum: int = 1024 * 1024) -> dict[str, Any]:
        length = safe_int(self.headers.get("Content-Length"), 0)
        if length <= 0 or length > maximum:
            raise ValueError("Ungültige oder zu große Anfrage.")
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("JSON-Anfrage muss ein Objekt sein.")
        return payload

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        if parsed.path == "/api/auth/status":
            self._auth_status()
            return
        if parsed.path == "/auth/twitch/start":
            self._start_twitch_login()
            return
        if parsed.path == "/auth/twitch/callback":
            self._finish_twitch_login(params)
            return
        if parsed.path not in {"/", "/health"}:
            account = self._require_api_account(parsed.path)
            if account is None:
                return
        if parsed.path == "/":
            self.send_bytes(build_html().encode("utf-8"), "text/html; charset=utf-8")
        elif parsed.path == "/api/state":
            self.send_json(api_state())
        elif parsed.path == "/api/cards":
            self.send_json(filtered_cards(params))
        elif parsed.path == "/api/decks":
            db = read_db_snapshot()
            fields = ("id", "name", "streamer", "expected_cards", "visible_cards", "complete", "page", "site_deck_id", "deck_type", "is_event", "event_id", "event_name", "url")
            stats = db.get("stats", {}) if isinstance(db.get("stats"), dict) else {}
            allowed_raw = stats.get("catalog_primary_deck_ids") if isinstance(stats.get("catalog_primary_deck_ids"), list) else []
            if not allowed_raw:
                allowed_raw = stats.get("collection_catalog_ids") if isinstance(stats.get("collection_catalog_ids"), list) else []
            allowed_ids = {clean_text(x) for x in allowed_raw if clean_text(x)}
            catalog_index = streamer_catalog_index(db.get("streamer_catalog", []))
            unique: dict[str, dict[str, Any]] = {}
            for deck in db.get("decks", []):
                if not isinstance(deck, dict) or deck.get("archive_only"):
                    continue
                sid = extract_site_deck_id(deck)
                if allowed_ids and sid not in allowed_ids:
                    continue
                key = "site:" + sid if sid else "legacy:" + stable_id(clean_text(deck.get("name")), clean_text(deck.get("streamer")))
                previous = unique.get(key)
                if previous is None:
                    unique[key] = dict(deck)
                else:
                    merge_deck_metadata(previous, deck)
                    previous["visible_cards"] = max(safe_int(previous.get("visible_cards")), safe_int(deck.get("visible_cards")))
                    previous["expected_cards"] = max(safe_int(previous.get("expected_cards")), safe_int(deck.get("expected_cards")))
                    previous["complete"] = bool(previous.get("complete") or deck.get("complete"))
                    previous["is_event"] = bool(previous.get("is_event") or deck.get("is_event"))
            items = []
            for deck in unique.values():
                item = {key: deck.get(key) for key in fields}
                streamer_meta = catalog_index.get(normalize_streamer_match_key(deck.get("streamer")), {})
                item["dropdex_decks_reported"] = streamer_meta.get("reported_decks")
                item["dropdex_count_checked"] = streamer_meta.get("last_checked")
                item["dropdex_profile_url"] = streamer_meta.get("url", "")
                item["dropdex_archive_decks_found"] = safe_int(streamer_meta.get("archive_decks_found")) if streamer_meta else 0
                items.append(item)
            items.sort(key=lambda deck: (clean_text(deck.get("streamer")).casefold(), bool(deck.get("is_event")), clean_text(deck.get("name")).casefold()))
            event_ids = {clean_text(item.get("site_deck_id")) for item in items if item.get("is_event") and item.get("site_deck_id")}
            self.send_json({"items": items, "total": len(items), "event_decks": len(event_ids), "streamer_profiles": db.get("streamer_catalog", []), "official_total": safe_int(db.get("total_decks_reported")), "catalog_ids_available": bool(allowed_ids)})
        elif parsed.path == "/api/card":
            card_id = (params.get("id") or [""])[0]
            db = read_db_snapshot()
            item = next((c for c in db.get("cards", []) if c.get("id") == card_id), None)
            self.send_json({"item": item})
        elif parsed.path == "/api/extension.zip":
            raw = make_extension_zip()
            self.send_bytes(raw, "application/zip", 200, {"Content-Disposition": 'attachment; filename="dropdex_browser_bridge.zip"'})
        elif parsed.path == "/api/export":
            db = read_db_snapshot()
            raw = json.dumps(db, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_bytes(raw, "application/json; charset=utf-8", 200, {"Content-Disposition": 'attachment; filename="dropdex_kartenarchiv.json"'})
        elif parsed.path == "/api/users/status":
            self.send_json(user_scraper_status())
        elif parsed.path == "/api/collections/status":
            self.send_json(collection_scraper_status())
        elif parsed.path == "/api/users":
            self.send_json(get_user_page(params))
        elif parsed.path == "/api/users/new":
            limit = safe_int((params.get("limit") or ["100"])[0], 100)
            self.send_json(get_new_user_rows(limit))
        elif parsed.path == "/api/trade/profiles":
            self.send_json(get_trade_profiles())
        elif parsed.path == "/api/trade/compare":
            uid_a = clean_text((params.get("a") or [""])[0])
            uid_b = clean_text((params.get("b") or [""])[0])
            self.send_json(compare_trade_profiles(uid_a, uid_b))
        elif parsed.path == "/api/users/collection":
            uid = clean_text((params.get("uid") or [""])[0])
            record = get_user_collection_record(uid)
            self.send_json({"item": record})
        elif parsed.path == "/api/users/collection/stats":
            self.send_json(user_collection_stats())
        elif parsed.path == "/api/users/export.csv":
            self.send_bytes(make_user_csv_bytes(False), "text/csv; charset=utf-8", 200,
                            {"Content-Disposition": 'attachment; filename="dropdex_alle_user.csv"'})
        elif parsed.path == "/api/users/new/export.csv":
            self.send_bytes(make_user_csv_bytes(True), "text/csv; charset=utf-8", 200,
                            {"Content-Disposition": 'attachment; filename="dropdex_neue_user.csv"'})
        elif parsed.path == "/api/community/safety":
            uid = clean_text((params.get("uid") or [""])[0])
            self.send_json(community_safety_dashboard(uid))
        elif parsed.path == "/api/community/partner-radar":
            self.send_json(community_partner_radar())
        elif parsed.path == "/api/community/trade-history":
            self.send_json(community_trade_history())
        elif parsed.path in {"/api/community/export/inventory.csv", "/api/community/export/inventory.xlsx", "/api/community/export/inventory.json"}:
            uid = clean_text((params.get("uid") or [""])[0]) or clean_text(get_community_settings().get("my_profile_uid"))
            dashboard = community_safety_dashboard(uid)
            if not dashboard.get("ok"):
                self.send_json({"error": dashboard.get("error", "Inventar nicht verfügbar.")}, 400)
            else:
                headers = ["Profil", "Karte", "Seltenheit", "Deck", "Position", "Besitzstatus", "Besitz", "Geschützt", "Dubletten", "Reserviert", "Frei", "Mengenquelle", "Mengenbeobachtung", "Letzter Scan"]
                rows = [[dashboard.get("username"), c.get("name"), c.get("rarity_label"), c.get("deck"), c.get("index"), c.get("ownership_status"), c.get("copies_owned"), c.get("protected_copies"), c.get("duplicate_copies"), c.get("reserved_copies"), c.get("free_copies"), c.get("quantity_evidence") or c.get("quantity_source"), c.get("quantity_observed_at"), c.get("scan_last_checked")] for c in dashboard.get("items", [])]
                if parsed.path.endswith(".xlsx"):
                    raw = _make_xlsx_bytes(headers, rows, "Inventar")
                    self.send_bytes(raw, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", 200, {"Content-Disposition": 'attachment; filename="dropdex_inventar.xlsx"'})
                elif parsed.path.endswith(".json"):
                    raw = json.dumps({"profile": {"uid": dashboard.get("uid"), "username": dashboard.get("username")}, "summary": dashboard.get("summary"), "freshness": dashboard.get("freshness"), "items": dashboard.get("items"), "note": dashboard.get("note")}, ensure_ascii=False, indent=2).encode("utf-8")
                    self.send_bytes(raw, "application/json; charset=utf-8", 200, {"Content-Disposition": 'attachment; filename="dropdex_inventar.json"'})
                else:
                    buf = io.StringIO(newline="")
                    writer = csv.writer(buf, delimiter=";", quoting=csv.QUOTE_MINIMAL)
                    writer.writerow(headers); writer.writerows(rows)
                    self.send_bytes(buf.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8", 200, {"Content-Disposition": 'attachment; filename="dropdex_inventar.csv"'})
        elif parsed.path in {"/api/community/export/trade-history.csv", "/api/community/export/trade-history.xlsx", "/api/community/export/trade-history.json"}:
            history = community_trade_history()
            headers = ["Datum", "Profil", "Partner", "Karte gegeben", "Karte erhalten", "Seltenheit", "Status", "Plan-ID"]
            rows = [[x.get("at"), x.get("my_username"), x.get("partner_username"), x.get("give_card_name"), x.get("want_card_name"), x.get("rarity_label"), x.get("status_label"), x.get("plan_id")] for x in history.get("items", [])]
            if parsed.path.endswith(".xlsx"):
                raw = _make_xlsx_bytes(headers, rows, "Tauschhistorie")
                self.send_bytes(raw, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", 200, {"Content-Disposition": 'attachment; filename="dropdex_tauschhistorie.xlsx"'})
            elif parsed.path.endswith(".json"):
                raw = json.dumps(history, ensure_ascii=False, indent=2).encode("utf-8")
                self.send_bytes(raw, "application/json; charset=utf-8", 200, {"Content-Disposition": 'attachment; filename="dropdex_tauschhistorie.json"'})
            else:
                buf = io.StringIO(newline="")
                writer = csv.writer(buf, delimiter=";", quoting=csv.QUOTE_MINIMAL)
                writer.writerow(headers); writer.writerows(rows)
                self.send_bytes(buf.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8", 200, {"Content-Disposition": 'attachment; filename="dropdex_tauschhistorie.csv"'})
        elif parsed.path == "/api/community/settings":
            self.send_json({"settings": get_community_settings()})
        elif parsed.path == "/api/community/wishlist":
            uid = clean_text((params.get("uid") or [""])[0])
            self.send_json(community_wishlist(uid))
        elif parsed.path == "/api/community/catalog":
            uid = clean_text((params.get("uid") or [""])[0])
            if not _valid_uid(uid):
                self.send_json({"items": [], "error": "Ungültige Profil-ID."}, 400)
            else:
                self.send_json({"items": [c for c in _community_card_catalog(uid) if c.get("available_copies", 0) > 0]})
        elif parsed.path == "/api/community/watchlist":
            self.send_json(community_watchlist())
        elif parsed.path == "/api/community/offers":
            q = clean_text((params.get("q") or [""])[0])
            rarity = clean_text((params.get("rarity") or [""])[0])
            filter_mode = (params.get("filter") or ["all"])[0]
            self.send_json(community_offers(q, rarity, filter_mode == "missing",
                                            filter_mode == "saved", filter_mode == "mine"))
        elif parsed.path == "/api/community/trade-plans":
            self.send_json(community_trade_plans())
        elif parsed.path == "/api/community/events":
            self.send_json(community_events())
        elif parsed.path == "/api/community/analytics":
            uid = clean_text((params.get("uid") or [""])[0])
            self.send_json(collection_analytics(uid))
        elif parsed.path == "/api/community/history":
            uid = clean_text((params.get("uid") or [""])[0])
            self.send_json(collection_history(uid))
        elif parsed.path == "/api/community/demand":
            self.send_json(demand_radar(safe_int((params.get("limit") or ["100"])[0], 100)))
        elif parsed.path == "/api/community/deck-options":
            uid = clean_text((params.get("uid") or [""])[0])
            self.send_json(collection_deck_options(uid))
        elif parsed.path == "/api/community/deck-completion":
            uid = clean_text((params.get("uid") or [""])[0])
            deck_id = clean_text((params.get("deck") or [""])[0])
            self.send_json(deck_completion_plan(uid, deck_id))
        elif parsed.path == "/api/community/alerts":
            self.send_json(community_alerts())
        elif parsed.path == "/api/trade/chains":
            raw_ids = clean_text((params.get("uids") or [""])[0])
            selected = [x.strip() for x in raw_ids.split(",") if x.strip()] if raw_ids else None
            self.send_json(trade_chain_suggestions(selected, safe_int((params.get("max_length") or ["4"])[0], 4)))
        elif parsed.path == "/api/search/settings":
            self.send_json({"settings": load_search_settings(), "autostart": False})
        elif parsed.path == "/api/admin/tasks":
            self.send_json(SCRAPER_TASK_MANAGER.snapshot())
        elif parsed.path == "/api/admin/access-users":
            actor = self._current_account() or {}
            query = clean_text((params.get("q") or [""])[0]).casefold()
            users = account_db.get_all_users()
            rows = []
            for target in users:
                if query and query not in str(target.get("twitch_username", "")).casefold() and query not in str(target.get("twitch_id", "")):
                    continue
                row = _public_account_fields(target)
                row["can_moderate"] = _account_can_moderate(actor, target)
                row["can_revoke"] = _account_can_revoke(actor, target)
                rows.append(row)
            self.send_json({"items": rows, "total": len(rows)})
        elif parsed.path == "/api/admin/users":
            self.send_json(admin_user_list(clean_text((params.get("q") or [""])[0])))
        elif parsed.path == "/api/admin/monitor":
            self.send_json(admin_monitor_snapshot())
        elif parsed.path == "/api/admin/backup/list":
            self.send_json(list_local_backups())
        elif parsed.path == "/api/admin/database/check":
            self.send_json(database_integrity_check())
        elif parsed.path == "/api/admin/database/duplicate-candidates":
            db = read_db_snapshot()
            report = db.get("dedupe_report", {}) if isinstance(db.get("dedupe_report"), dict) else {}
            self.send_json({
                "groups": safe_int(report.get("same_name_candidate_groups")),
                "possible_excess_records": safe_int(report.get("same_name_candidate_excess")),
                "items": report.get("same_name_candidates", []) if isinstance(report.get("same_name_candidates"), list) else [],
                "note": clean_text(report.get("same_name_candidate_note")),
                "found_cards": catalog_card_counts(db)["catalog_cards"] if ((db.get("stats") or {}).get("catalog_primary_deck_ids") or (db.get("stats") or {}).get("collection_catalog_ids")) else len(db.get("cards", [])),
                "stored_records": len(db.get("cards", [])),
                "unassigned_cards": catalog_card_counts(db)["unassigned_cards"],
                "expected_cards": safe_int(db.get("expected_global_cards")),
            })
        elif parsed.path == "/api/admin/backup/download":
            name = clean_text((params.get("name") or [""])[0])
            if not re.fullmatch(r"Dropdex_Backup_[0-9]{8}_[0-9]{6}(?:_[0-9]{6})?\.zip", name):
                self.send_json({"error": "Ungültiger Backupname."}, 400)
            else:
                path = (BACKUP_DIR / name).resolve()
                if path.parent != BACKUP_DIR.resolve() or not path.is_file():
                    self.send_json({"error": "Backup nicht gefunden."}, 404)
                else:
                    self.send_bytes(path.read_bytes(), "application/zip", 200, {"Content-Disposition": f'attachment; filename="{name}"'})
        elif parsed.path == "/api/support/diagnostics":
            self.send_json({"version": APP_VERSION, "tickets": support_ticket_list(), "log_tail": _tail_text_file(LOG_FILE, 120), "monitor": {"users": len(_known_user_map()), "collections": user_collection_stats(), "user_scraper": user_scraper_status(), "collection_scraper": collection_scraper_status()}})
        elif parsed.path == "/api/support/diagnostics/export":
            payload = {"version": APP_VERSION, "created_at": datetime.now().astimezone().isoformat(timespec="seconds"), "monitor": admin_monitor_snapshot(), "tickets": support_ticket_list()}
            raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_bytes(raw, "application/json; charset=utf-8", 200, {"Content-Disposition": 'attachment; filename="dropdex_diagnose.json"'})
        elif parsed.path == "/api/backup/export":
            self.send_bytes(DB_FILE.read_bytes() if DB_FILE.exists() else b"{}", "application/json; charset=utf-8", 200, {"Content-Disposition": 'attachment; filename="kartenarchiv.json"'})
        elif parsed.path == "/api/trade/group":
            raw_ids = clean_text((params.get("uids") or [""])[0])
            self.send_json(group_trade_compare([uid.strip() for uid in raw_ids.split(",") if uid.strip()]))
        elif parsed.path == "/health":
            self.send_json({"ok": True, "app": APP_NAME, "version": APP_VERSION})
        else:
            self.send_json({"error": "Nicht gefunden"}, 404)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/auth/logout":
            if not self._check_post_origin():
                return
            self._logout()
            return
        if parsed.path != "/api/browser-data":
            if not self._check_post_origin():
                return
            account = self._require_api_account(parsed.path, allow_pending_ticket=(parsed.path == "/api/support/tickets"))
            if account is None:
                return
        else:
            account = None
        if parsed.path == "/api/admin/database/dedupe":
            try:
                self.send_json(run_safe_card_dedupe())
            except Exception as exc:
                logging.exception("Sichere Kartendubletten-Bereinigung fehlgeschlagen")
                self.send_json({"ok": False, "error": str(exc)}, 500)
        elif parsed.path == "/api/browser-data":
            supplied = self.headers.get("X-Archive-Key", "")
            if not hmac.compare_digest(supplied, BRIDGE_KEY):
                self.send_json({"error": "Nicht autorisiert"}, 403)
                return
            if self.client_address[0] not in {"127.0.0.1", "::1"}:
                self.send_json({"error": "Nur lokale Browser-Verbindungen sind erlaubt"}, 403)
                return
            length = safe_int(self.headers.get("Content-Length"), 0)
            if length <= 0 or length > MAX_REQUEST_BYTES:
                self.send_json({"error": "Ungültige oder zu große Übertragung"}, 413)
                return
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                result = merge_browser_capture(payload)
                self.send_json({"ok": True, **result})
            except Exception as exc:
                logging.exception("Browser-Daten konnten nicht übernommen werden")
                self.send_json({"error": str(exc)}, 400)
        elif parsed.path == "/api/scrapers/pause":
            result = SCRAPER_TASK_MANAGER.pause_all()
            self.send_json({"ok": True, **result, "message": "Pausiert: Der aktuelle Abruf darf sauber fertig werden. Danach warten alle Scraper bis zum Fortsetzen."})
        elif parsed.path == "/api/scrapers/resume":
            result = SCRAPER_TASK_MANAGER.resume_all()
            self.send_json({"ok": True, **result, "message": "Fortgesetzt: Alle ausgewählten Scraper dürfen wieder neue Abrufe starten."})
        elif parsed.path == "/api/search/settings":
            payload = self.read_json_payload()
            settings = save_search_settings(payload.get("settings", payload))
            self.send_json({"ok": True, "settings": settings, "message": "Suchauswahl gespeichert."})
        elif parsed.path == "/api/search/start":
            settings = load_search_settings()
            SCRAPER_TASK_MANAGER.resume_all()
            started_parts = []
            if any(settings.get(k) for k in ("regular_decks", "event_decks", "streamer_profiles")):
                if start_sync(settings):
                    started_parts.append("Katalog/Decks")
                else:
                    started_parts.append("Katalog bereits aktiv oder keine Katalogquelle ausgewählt")
            if settings.get("user_finder"):
                ok, msg = start_user_scraper()
                started_parts.append("User-Finder gestartet" if ok else "User-Finder: " + msg)
            if settings.get("user_collections"):
                ok, msg = start_collection_scraper()
                started_parts.append("Sammlungs-Scraper gestartet" if ok else "Sammlungen: " + msg)
            if not started_parts:
                self.send_json({"started": False, "message": "Keine Suchbereiche ausgewählt."}, 400)
            else:
                self.send_json({"started": True, "message": " · ".join(started_parts), "settings": settings})
        elif parsed.path == "/api/sync":
            settings = load_search_settings()
            SCRAPER_TASK_MANAGER.resume_all()
            started = start_sync(settings)
            self.send_json({"started": started, "message": "Katalogsuche wird gestartet." if started else "Keine Katalogbereiche ausgewählt oder Katalogsuche läuft bereits."})
        elif parsed.path == "/api/users/start":
            SCRAPER_TASK_MANAGER.resume_all()
            started, message = start_user_scraper()
            self.send_json({"started": started, "message": message})
        elif parsed.path == "/api/users/stop":
            stopped, message = stop_user_scraper()
            self.send_json({"stopped": stopped, "message": message})
        elif parsed.path == "/api/users/collection/scan":
            SCRAPER_TASK_MANAGER.resume_all()
            params = urllib.parse.parse_qs(parsed.query)
            uid = clean_text((params.get("uid") or [""])[0])
            started, message = request_user_collection_scan(uid)
            self.send_json({"started": started, "message": message, "state": user_scraper_status()}, 200 if started else 400)
        elif parsed.path == "/api/collections/start":
            SCRAPER_TASK_MANAGER.resume_all()
            started, message = start_collection_scraper()
            self.send_json({"started": started, "message": message})
        elif parsed.path == "/api/collections/stop":
            stopped, message = stop_collection_scraper()
            self.send_json({"stopped": stopped, "message": message})
        elif parsed.path == "/api/collections/scan-all":
            SCRAPER_TASK_MANAGER.resume_all()
            queued, message = queue_all_user_collections()
            self.send_json({"queued": queued, "message": message, "state": collection_scraper_status()})
        elif parsed.path.startswith("/api/community/") or parsed.path.startswith("/api/admin/") or parsed.path == "/api/support/tickets":
            try:
                payload = self.read_json_payload()
                if parsed.path == "/api/admin/access-user/update":
                    actor = account or {}
                    target = account_db.get_user_by_id(payload.get("user_id"))
                    action = clean_text(payload.get("action"))
                    if not target:
                        self.send_json({"ok": False, "error": "Konto nicht gefunden."}, 404)
                    elif action in {"approve", "unban", "revoke", "ban"}:
                        if not (actor.get("is_admin") or actor.get("is_supporter")):
                            self.send_json({"ok": False, "error": "Nur Admins und Supporter dürfen moderieren."}, 403)
                        elif action in {"ban", "unban"} and not _account_can_moderate(actor, target):
                            self.send_json({"ok": False, "error": "Du darfst dieses Konto aufgrund seiner Rolle nicht moderieren."}, 403)
                        elif action == "approve" and target.get("is_banned") and not _account_can_moderate(actor, target):
                            self.send_json({"ok": False, "error": "Du darfst dieses Konto nicht entsperren."}, 403)
                        elif action == "revoke" and not _account_can_revoke(actor, target):
                            self.send_json({"ok": False, "error": "Die Freigabe kann bei diesem Konto nicht entzogen werden."}, 403)
                        else:
                            if action == "approve":
                                account_db.set_approved(target["id"], True)
                                if target.get("is_banned"):
                                    account_db.set_banned(target["id"], False)
                            elif action == "unban":
                                account_db.set_banned(target["id"], False)
                            elif action == "revoke":
                                account_db.set_approved(target["id"], False)
                            elif action == "ban":
                                account_db.set_banned(target["id"], True)
                            self.send_json({"ok": True, "message": "Kontostatus wurde aktualisiert."})
                    elif action in {"make_admin", "remove_admin", "make_supporter", "remove_supporter"}:
                        if not actor.get("is_admin"):
                            self.send_json({"ok": False, "error": "Nur Admins dürfen Rollen vergeben oder entziehen."}, 403)
                        elif str(actor.get("id")) == str(target.get("id")):
                            self.send_json({"ok": False, "error": "Die eigene Rolle kann hier nicht geändert werden."}, 403)
                        else:
                            if action == "make_admin":
                                account_db.set_admin(target["id"], True)
                            elif action == "remove_admin":
                                account_db.set_admin(target["id"], False)
                            elif action == "make_supporter":
                                account_db.set_supporter(target["id"], True)
                            elif action == "remove_supporter":
                                account_db.set_supporter(target["id"], False)
                            self.send_json({"ok": True, "message": "Rolle wurde aktualisiert."})
                    else:
                        self.send_json({"ok": False, "error": "Unbekannte Aktion."}, 400)
                elif parsed.path == "/api/admin/access-approvals/revoke-all":
                    if not (account or {}).get("is_admin"):
                        self.send_json({"ok": False, "error": "Nur Admins dürfen alle Freigaben entziehen."}, 403)
                    else:
                        count = account_db.revoke_all_approvals_except_admins()
                        self.send_json({"ok": True, "count": count, "message": "Bei " + str(count) + " Konten wurde die Freigabe entzogen."})
                elif parsed.path == "/api/community/settings/profile":
                    ok, message, settings = set_my_profile(clean_text(payload.get("uid")))
                    self.send_json({"ok": ok, "message": message, "settings": settings}, 200 if ok else 400)
                elif parsed.path == "/api/community/wishlist/add":
                    ok, message = wishlist_add(clean_text(payload.get("uid")), clean_text(payload.get("card_key")))
                    self.send_json({"ok": ok, "message": message}, 200 if ok else 400)
                elif parsed.path == "/api/community/wishlist/remove":
                    ok, message = wishlist_remove(clean_text(payload.get("uid")), clean_text(payload.get("card_key")))
                    self.send_json({"ok": ok, "message": message}, 200 if ok else 400)
                elif parsed.path == "/api/community/watchlist/add":
                    ok, message = watchlist_change(clean_text(payload.get("uid")), True)
                    self.send_json({"ok": ok, "message": message}, 200 if ok else 400)
                elif parsed.path == "/api/community/watchlist/remove":
                    ok, message = watchlist_change(clean_text(payload.get("uid")), False)
                    self.send_json({"ok": ok, "message": message}, 200 if ok else 400)
                elif parsed.path == "/api/community/offers/create":
                    ok, message = create_marketplace_offer(clean_text(payload.get("uid")), clean_text(payload.get("card_key")), safe_int(payload.get("quantity"), 1), clean_text(payload.get("note")))
                    self.send_json({"ok": ok, "message": message}, 200 if ok else 400)
                elif parsed.path == "/api/community/offers/cancel":
                    ok, message = cancel_marketplace_offer(clean_text(payload.get("uid")), clean_text(payload.get("offer_id")))
                    self.send_json({"ok": ok, "message": message}, 200 if ok else 400)
                elif parsed.path == "/api/community/offers/save":
                    ok, message = save_marketplace_offer(clean_text(payload.get("uid")), clean_text(payload.get("offer_id")), bool(payload.get("saved", True)))
                    self.send_json({"ok": ok, "message": message}, 200 if ok else 400)
                elif parsed.path == "/api/community/trade-plans/create":
                    ok, message, plan = create_marketplace_trade_plan(clean_text(payload.get("offer_id")), clean_text(payload.get("give_card_key")))
                    self.send_json({"ok": ok, "message": message, "plan": plan}, 200 if ok else 400)
                elif parsed.path == "/api/community/trade-plans/update":
                    ok, message = update_marketplace_trade_plan(clean_text(payload.get("plan_id")), clean_text(payload.get("status")))
                    self.send_json({"ok": ok, "message": message}, 200 if ok else 400)
                elif parsed.path == "/api/community/partners/update":
                    ok, message = update_partner_profile(clean_text(payload.get("partner_uid")), clean_text(payload.get("trust_label") or "unknown"), clean_text(payload.get("note")))
                    self.send_json({"ok": ok, "message": message}, 200 if ok else 400)
                elif parsed.path == "/api/community/alerts/create":
                    ok, message, rule = create_collection_alert(clean_text(payload.get("uid")), clean_text(payload.get("card_key")))
                    self.send_json({"ok": ok, "message": message, "rule": rule}, 200 if ok else 400)
                elif parsed.path == "/api/community/alerts/delete":
                    ok, message = delete_collection_alert(clean_text(payload.get("alert_id")))
                    self.send_json({"ok": ok, "message": message}, 200 if ok else 400)
                elif parsed.path == "/api/community/alerts/read":
                    ok, message = mark_alert_read(clean_text(payload.get("event_id")))
                    self.send_json({"ok": ok, "message": message}, 200 if ok else 400)
                elif parsed.path == "/api/admin/users/update":
                    priority = payload.get("priority") if isinstance(payload.get("priority"), bool) else None
                    note = payload.get("note") if isinstance(payload.get("note"), str) else None
                    tags = payload.get("tags") if isinstance(payload.get("tags"), list) else None
                    ok, message = update_admin_user(clean_text(payload.get("uid")), priority, note, tags)
                    self.send_json({"ok": ok, "message": message}, 200 if ok else 400)
                elif parsed.path == "/api/admin/backup/create":
                    backup = create_local_backup()
                    self.send_json({"ok": True, "backup": backup})
                elif parsed.path == "/api/admin/backup/restore":
                    ok, message = restore_local_backup(clean_text(payload.get("name")))
                    self.send_json({"ok": ok, "message": message}, 200 if ok else 400)
                elif parsed.path == "/api/support/tickets":
                    ok, message, ticket = create_support_ticket(payload, submitter=account)
                    self.send_json({"ok": ok, "message": message, "ticket": ticket}, 200 if ok else 400)
                else:
                    self.send_json({"error": "Nicht gefunden"}, 404)
            except Exception as exc:
                logging.exception("Community-/Admin-Anfrage fehlgeschlagen: %s", parsed.path)
                self.send_json({"error": str(exc)}, 400)
        else:
            self.send_json({"error": "Nicht gefunden"}, 404)


class DesktopApi:
    """Begrenzte JavaScript-Brücke: erlaubt ausschließlich externe HTTP(S)-Links."""
    def open_external(self, url: str) -> dict[str, Any]:
        try:
            parsed = urllib.parse.urlsplit(str(url or "").strip())
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                return {"ok": False, "error": "Nur HTTP-/HTTPS-Links sind erlaubt."}
            if parsed.username or parsed.password:
                return {"ok": False, "error": "Links mit eingebetteten Zugangsdaten sind gesperrt."}
            opened = webbrowser.open_new_tab(parsed.geturl())
            return {"ok": bool(opened)}
        except Exception as exc:
            logging.exception("Externer Link konnte nicht geöffnet werden")
            return {"ok": False, "error": str(exc)}


class DatabaseCache:
    """Spart wiederholtes JSON-Lesen bei den regelmäßigen UI-Statusabfragen."""
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.data: dict[str, Any] | None = None
        self.signature: tuple[int, int] | None = None
        self.original_load = load_db
        self.original_save = save_db

    def _signature(self) -> tuple[int, int] | None:
        try:
            stat = DB_FILE.stat()
            return stat.st_mtime_ns, stat.st_size
        except OSError:
            return None

    def snapshot(self) -> dict[str, Any]:
        """Liefert den aktuellen Cache ohne Deepcopy. Nur für strikt lesende Funktionen."""
        with self.lock:
            signature = self._signature()
            if self.data is not None and signature == self.signature:
                return self.data
            result = self.original_load()
            self.data = result
            self.signature = self._signature()
            return self.data

    def load(self) -> dict[str, Any]:
        # Schreibende Funktionen bekommen weiterhin eine eigene Kopie.
        return copy.deepcopy(self.snapshot())

    def save(self, data: dict[str, Any]) -> None:
        with self.lock:
            self.original_save(data)
            self.data = copy.deepcopy(data)
            self.signature = self._signature()
        schedule_search_index_rebuild()


def install_database_cache() -> None:
    cache = DatabaseCache()
    globals()["load_db"] = cache.load
    globals()["save_db"] = cache.save
    globals()["_DB_READ_SNAPSHOT_PROVIDER"] = cache.snapshot


def show_start_error(message: str) -> None:
    print("\n" + "=" * 68)
    print(f"{APP_NAME} – Startfehler")
    print("=" * 68)
    print(message)
    try:
        input("\nEnter zum Beenden … ")
    except (EOFError, KeyboardInterrupt):
        pass


class DropdexHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32
    allow_reuse_address = True


def start_local_server() -> ThreadingHTTPServer:
    ensure_browser_extension()
    try:
        server = DropdexHTTPServer((HOST, PORT), RequestHandler)
    except OSError as exc:
        raise RuntimeError(
            f"Der lokale Port {PORT} ist bereits belegt.\n"
            "Schließe eine zweite Dropdex-Archiv-Instanz oder ändere PORT in app.py.\n"
            f"Technischer Hinweis: {exc}"
        ) from exc
    server.daemon_threads = True
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.25},
        daemon=True,
        name="DropdexDesktopHTTP",
    )
    thread.start()
    return server


def main() -> int:
    if webview is None:
        show_start_error(
            "Das Paket pywebview fehlt. Installiere die benötigten Pakete mit:\n\n"
            "    py -m pip install beautifulsoup4 pywebview playwright\n\n"
            "Danach startest du die Anwendung mit 'py app.py'."
        )
        return 1

    try:
        install_database_cache()
        # Server/Fenster haben Vorrang. Indexaufbau und Tagesbackup laufen danach
        # zeitversetzt im Hintergrund, damit der Start nicht minutenlang blockiert.
        server = start_local_server()
        def deferred_startup_maintenance() -> None:
            try:
                time.sleep(12.0)  # WebUI zuerst vollständig anzeigen und initial laden.
                # Ein vorhandener aktueller Suchindex wird nicht unnötig neu aufgebaut.
                try:
                    index_missing_or_stale = (not SEARCH_INDEX_FILE.exists() or
                        (DB_FILE.exists() and SEARCH_INDEX_FILE.stat().st_mtime_ns < DB_FILE.stat().st_mtime_ns))
                except OSError:
                    index_missing_or_stale = True
                if index_missing_or_stale:
                    schedule_search_index_rebuild(30.0)
                # Tagesbackup nur in einer ruhigen Phase ausführen, nicht während eines Scans.
                for _ in range(120):
                    active = (bool(STATE.get("running")) or bool(USER_STATE.get("is_scraping"))
                              or bool(COLLECTION_SCRAPER_STATE.get("is_running")))
                    if not active:
                        break
                    time.sleep(5.0)
                if not (STATE.get("running") or USER_STATE.get("is_scraping") or COLLECTION_SCRAPER_STATE.get("is_running")):
                    # Die UI hat nun genügend Zeit zum Reagieren; Backup nicht im ersten Moment starten.
                    time.sleep(45.0)
                    if STATE.get("running") or USER_STATE.get("is_scraping") or COLLECTION_SCRAPER_STATE.get("is_running"):
                        return
                    automatic_backup = maybe_create_automatic_backup()
                    if automatic_backup:
                        logging.info("Automatisches Tagesbackup erstellt: %s", automatic_backup.get("name"))
            except Exception:
                logging.exception("Hintergrund-Startwartung fehlgeschlagen")
        threading.Thread(target=deferred_startup_maintenance, daemon=True, name="DropdexStartupMaintenance").start()
    except Exception as exc:
        logging.exception("Desktop-Anwendung konnte nicht gestartet werden")
        show_start_error(str(exc))
        return 1

    local_url = f"http://{HOST}:{PORT}/"
    print(f"{APP_NAME} {APP_VERSION} startet …")
    print(f"Desktop-WebUI: {local_url}")
    print(f"Datenordner: {DATA_DIR}")
    print(f"Browser-Erweiterung: {BRIDGE_DIR}")
    print("Die Dropdex-Sammlung kann über die Registerkarte 'Synchronisierung' im Standardbrowser geöffnet werden.")

    # Absichtlich kein Such-Autostart: Alle Web-Suchen werden in der UI manuell ausgewählt.
    print("Such-Autostart deaktiviert. Wähle unter Admin → Scraper & Monitoring die gewünschten Bereiche und starte sie manuell.")

    try:
        webview.create_window(
            title=f"{APP_NAME} – Community / Admin / Support",
            url=local_url,
            js_api=DesktopApi(),
            width=1520,
            height=980,
            min_size=(1024, 700),
            resizable=True,
            text_select=True,
            zoomable=True,
            confirm_close=True,
            background_color="#0b0e16",
        )
        # pywebview wählt unter Windows Edge WebView2 automatisch aus.
        webview.start(debug=False)
    except Exception as exc:
        logging.exception("pywebview-Fenster konnte nicht gestartet werden")
        show_start_error(
            "Das Desktopfenster konnte nicht gestartet werden.\n\n"
            "Prüfe, ob die Microsoft Edge WebView2 Runtime installiert ist.\n"
            "Installiere außerdem pywebview und Playwright über requirements.txt; Chromium bei Bedarf mit 'py -m playwright install chromium'.\n\n"
            f"Technischer Hinweis: {exc}"
        )
        return 1
    finally:
        SCRAPER_TASK_MANAGER.resume_all()
        stop_user_scraper()
        stop_collection_scraper()
        if USER_SCRAPER_THREAD is not None and USER_SCRAPER_THREAD.is_alive():
            USER_SCRAPER_THREAD.join(timeout=3.0)
        if COLLECTION_SCRAPER_THREAD is not None and COLLECTION_SCRAPER_THREAD.is_alive():
            COLLECTION_SCRAPER_THREAD.join(timeout=5.0)
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            logging.exception("Lokaler Webserver konnte nicht sauber beendet werden")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
