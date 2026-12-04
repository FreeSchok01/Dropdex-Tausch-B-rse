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
    user_version = str(user.get("twitch_id") or user.get("id") or "")
    if _HTML_CACHE is not None and _HTML_CACHE_USER_VERSION == user_version:
        return _HTML_CACHE

    html = core.build_html()
    original_api = "async function api(url,opts={}){const r=await fetch(url,opts);if(!r.ok)throw new Error('HTTP '+r.status);return r.json();}"
    bridge_api = r"""
const __ddxPending = new Map();
let __ddxNextRequest = 0;
window.addEventListener('message', event => {
  const d = event.data || {};
  if (d.type !== 'dropdex-api-responses' || !Array.isArray(d.responses)) return;
  for (const response of d.responses) {
    const pending = __ddxPending.get(response.id);
    if (!pending) continue;
    __ddxPending.delete(response.id);
    if (!response.ok) pending.reject(new Error(response.error || 'Cloud-Anfrage fehlgeschlagen'));
    else pending.resolve(response.data);
  }
});
async function api(url, opts={}) {
  const id = 'ddx_' + Date.now().toString(36) + '_' + (++__ddxNextRequest).toString(36);
  let body = null;
  if (opts.body) {
    try { body = typeof opts.body === 'string' ? JSON.parse(opts.body) : opts.body; }
    catch (_) { body = opts.body; }
  }
  const promise = new Promise((resolve,reject) => {
    const timer = setTimeout(() => {
      __ddxPending.delete(id);
      reject(new Error('Zeitüberschreitung bei der Cloud-Anfrage.'));
    }, 90000);
    __ddxPending.set(id, {
      resolve: value => { clearTimeout(timer); resolve(value); },
      reject: error => { clearTimeout(timer); reject(error); }
    });
  });
  window.parent.postMessage({
    type: 'dropdex:api-request',
    request: { id, url: String(url), method: String(opts.method || 'GET').toUpperCase(), body }
  }, '*');
  return promise;
}
async function downloadApi(url) {
  try {
    const item = await api(url);
    if (!item || !item.__download || !item.base64) {
      if (item && item.error) throw new Error(item.error);
      throw new Error('Der Download konnte nicht vorbereitet werden.');
    }
    const binary = atob(item.base64);
    const bytes = new Uint8Array(binary.length);
    for (let i=0;i<binary.length;i++) bytes[i] = binary.charCodeAt(i);
    const blob = new Blob([bytes], {type:item.content_type || 'application/octet-stream'});
    const objectUrl = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = objectUrl; link.download = item.filename || 'dropdex-export';
    document.body.appendChild(link); link.click(); link.remove();
    setTimeout(() => URL.revokeObjectURL(objectUrl), 30000);
    return true;
  } catch (error) {
    alert('Download fehlgeschlagen: ' + (error?.message || error));
    return false;
  }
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
