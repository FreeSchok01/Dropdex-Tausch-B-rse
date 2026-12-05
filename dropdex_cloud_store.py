# -*- coding: utf-8 -*-
"""Firestore persistence adapter for the Dropdex Streamlit Cloud application.

Large JSON records are compressed and chunked so no Firestore document approaches
the 1 MiB document limit. No persistent application data is written to the
ephemeral Streamlit Cloud filesystem.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import zlib
from datetime import datetime, timezone
from typing import Any

import fb

CHUNK_CHARS = 650_000


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _client():
    return fb.get_client()


def _doc_id(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "ignore")).hexdigest()


def _collection(name: str):
    return _client().collection(name)


def _encode(value: Any) -> list[str]:
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    compressed = zlib.compress(raw, 6)
    encoded = base64.b64encode(compressed).decode("ascii")
    return [encoded[i:i + CHUNK_CHARS] for i in range(0, len(encoded), CHUNK_CHARS)] or [""]


def _decode(parts: list[str]) -> Any:
    encoded = "".join(parts)
    raw = zlib.decompress(base64.b64decode(encoded.encode("ascii")))
    return json.loads(raw.decode("utf-8"))


def load_chunked(collection_name: str, key: str) -> Any | None:
    fs = _client()
    ref = fs.collection(collection_name).document(_doc_id(key))
    snap = ref.get()
    if not snap.exists:
        return None
    meta = snap.to_dict() or {}
    count = max(0, min(int(meta.get("chunk_count") or 0), 10000))
    if not count:
        return None
    parts: list[str] = []
    chunks = ref.collection("chunks")
    for index in range(count):
        chunk = chunks.document(f"{index:05d}").get()
        if not chunk.exists:
            raise RuntimeError(f"Firestore-Datensatz {key!r} ist unvollständig (Chunk {index + 1}/{count} fehlt).")
        parts.append(str((chunk.to_dict() or {}).get("data") or ""))
    return _decode(parts)


def save_chunked(collection_name: str, key: str, value: Any, summary: dict[str, Any] | None = None) -> None:
    fs = _client()
    ref = fs.collection(collection_name).document(_doc_id(key))
    parts = _encode(value)
    old = ref.get()
    old_count = int((old.to_dict() or {}).get("chunk_count") or 0) if old.exists else 0
    batch = fs.batch()
    batch.set(ref, {
        "key": str(key),
        "chunk_count": len(parts),
        "updated_at": _now(),
        "summary": summary or {},
    }, merge=True)
    for index, part in enumerate(parts):
        batch.set(ref.collection("chunks").document(f"{index:05d}"), {"data": part})
        if (index + 1) % 400 == 0:
            batch.commit()
            batch = fs.batch()
    if old_count > len(parts):
        for index in range(len(parts), min(old_count, len(parts) + 1000)):
            batch.delete(ref.collection("chunks").document(f"{index:05d}"))
    batch.commit()


def delete_chunked(collection_name: str, key: str) -> None:
    fs = _client()
    ref = fs.collection(collection_name).document(_doc_id(key))
    snap = ref.get()
    if not snap.exists:
        return
    count = int((snap.to_dict() or {}).get("chunk_count") or 0)
    batch = fs.batch()
    for index in range(min(count, 1000)):
        batch.delete(ref.collection("chunks").document(f"{index:05d}"))
        if (index + 1) % 400 == 0:
            batch.commit()
            batch = fs.batch()
    batch.delete(ref)
    batch.commit()


def list_chunked_summaries(collection_name: str) -> list[dict[str, Any]]:
    result = []
    for snap in _collection(collection_name).stream():
        data = snap.to_dict() or {}
        if data.get("key") and data.get("chunk_count"):
            result.append(data)
    return result


# ---------------------------------------------------------------------------
# Global catalog – one Firestore document per card/deck, plus a metadata document.
# ---------------------------------------------------------------------------
def _catalog_record_id(value: str) -> str:
    return _doc_id(value)


def load_catalog_db() -> dict[str, Any]:
    """Lädt den Katalog aus den Firestore-Live-Caches statt die Voll-Collections
    bei jedem Cache-Ablauf erneut zu streamen.

    Die Live-Listener lesen den Anfangsbestand einmal und liefern danach Änderungen
    aus Firestore. fb.watched_query erneuert die Listener periodisch; dadurch werden
    tausende Karten nicht bei jedem Streamlit-Rerun erneut gelesen.
    """
    fs = _client()
    meta = fb.watched(fs.collection("dropdex_cloud_catalog_meta").document("state"))
    cards = [
        copy.deepcopy(data)
        for _doc_id, data in fb.watched_query(
            "dropdex_cloud_catalog_cards",
            lambda: fs.collection("dropdex_cloud_catalog_cards"),
        )
        if isinstance(data, dict) and data.get("id")
    ]
    decks = [
        copy.deepcopy(data)
        for _doc_id, data in fb.watched_query(
            "dropdex_cloud_catalog_decks",
            lambda: fs.collection("dropdex_cloud_catalog_decks"),
        )
        if isinstance(data, dict) and (data.get("id") or data.get("site_deck_id"))
    ]
    result = dict(meta or {})
    result["cards"] = cards
    result["decks"] = decks
    return result


def save_catalog_db(data: dict[str, Any], previous: dict[str, Any] | None = None) -> None:
    fs = _client()
    cards = [c for c in data.get("cards", []) if isinstance(c, dict) and c.get("id")]
    decks = [d for d in data.get("decks", []) if isinstance(d, dict) and (d.get("id") or d.get("site_deck_id"))]
    old = previous or {}
    old_cards = {str(c.get("id")): c for c in old.get("cards", []) if isinstance(c, dict) and c.get("id")}
    old_decks = {
        str(d.get("site_deck_id") or d.get("id")): d
        for d in old.get("decks", []) if isinstance(d, dict) and (d.get("site_deck_id") or d.get("id"))
    }
    new_cards = {str(c["id"]): c for c in cards}
    new_decks = {str(d.get("site_deck_id") or d.get("id")): d for d in decks}
    batch = fs.batch()
    pending = 0

    def commit():
        nonlocal batch, pending
        if pending:
            batch.commit()
            batch = fs.batch()
            pending = 0

    card_col = fs.collection("dropdex_cloud_catalog_cards")
    deck_col = fs.collection("dropdex_cloud_catalog_decks")
    for key, card in new_cards.items():
        if key not in old_cards or old_cards[key] != card:
            batch.set(card_col.document(_catalog_record_id(key)), card)
            pending += 1
            if pending >= 400:
                commit()
    for key in set(old_cards) - set(new_cards):
        batch.delete(card_col.document(_catalog_record_id(key)))
        pending += 1
        if pending >= 400:
            commit()
    for key, deck in new_decks.items():
        if key not in old_decks or old_decks[key] != deck:
            batch.set(deck_col.document(_catalog_record_id(key)), deck)
            pending += 1
            if pending >= 400:
                commit()
    for key in set(old_decks) - set(new_decks):
        batch.delete(deck_col.document(_catalog_record_id(key)))
        pending += 1
        if pending >= 400:
            commit()
    commit()
    metadata = {k: v for k, v in data.items() if k not in {"cards", "decks"}}
    metadata["updated_at"] = _now()
    metadata["cards_count"] = len(cards)
    metadata["decks_count"] = len(decks)
    fs.collection("dropdex_cloud_catalog_meta").document("state").set(metadata)


def save_catalog_deck_checkpoints(decks: list[dict[str, Any]]) -> int:
    """Persistiert neu gefundene Decks sofort, ohne den bestehenden Katalog zu löschen.

    Der vollständige Katalogabgleich kann lange dauern. Diese Upserts stellen sicher,
    dass bereits gelesene Decks einen Prozess-Neustart oder einen abgebrochenen Scan
    überstehen. Karten werden weiterhin gesammelt und beim regulären Katalogspeichern
    in ihrer eigenen Collection geschrieben.
    """
    fs = _client()
    col = fs.collection("dropdex_cloud_catalog_decks")
    records: dict[str, dict[str, Any]] = {}
    for source in decks:
        if not isinstance(source, dict):
            continue
        record = {str(key): value for key, value in source.items() if key != "cards"}
        key = str(record.get("site_deck_id") or record.get("id") or "").strip()
        if not key:
            continue
        records[key] = record

    batch = fs.batch()
    pending = 0
    saved = 0
    for key, record in records.items():
        batch.set(col.document(_catalog_record_id(key)), record, merge=True)
        pending += 1
        saved += 1
        if pending >= 400:
            batch.commit()
            batch = fs.batch()
            pending = 0
    if pending:
        batch.commit()
    return saved


def load_search_settings(default: dict[str, Any]) -> dict[str, Any]:
    snap = _collection("dropdex_cloud_settings").document("scraper").get()
    if not snap.exists:
        return dict(default)
    value = (snap.to_dict() or {}).get("settings")
    return {key: bool((value or {}).get(key, fallback)) for key, fallback in default.items()}


def save_search_settings(value: dict[str, Any]) -> None:
    _collection("dropdex_cloud_settings").document("scraper").set({
        "settings": value,
        "updated_at": _now(),
    })


# ---------------------------------------------------------------------------
# User directory, new-user log, profile collections and community data.
# ---------------------------------------------------------------------------
def load_scraped_users() -> dict[str, str]:
    result: dict[str, str] = {}
    for snap in _collection("dropdex_scraped_users").stream():
        data = snap.to_dict() or {}
        uid = str(data.get("uid") or "")
        if uid:
            result[uid] = str(data.get("username") or "Unbekannt")
    return result


def save_scraped_users(users: dict[str, str]) -> None:
    """Upsert only changed public profiles; the directory is append/update-only."""
    fs = _client()
    col = fs.collection("dropdex_scraped_users")
    existing: dict[str, str] = {}
    for snap in col.stream():
        data = snap.to_dict() or {}
        uid = str(data.get("uid") or "")
        if uid:
            existing[uid] = str(data.get("username") or "")
    batch = fs.batch()
    pending = 0
    for uid, username in users.items():
        sid = str(uid)
        name = str(username or "Unbekannt")
        if existing.get(sid) == name:
            continue
        ref = col.document(_doc_id(sid))
        batch.set(ref, {"uid": sid, "username": name, "updated_at": _now()}, merge=True)
        pending += 1
        if pending >= 400:
            batch.commit()
            batch = fs.batch()
            pending = 0
    if pending:
        batch.commit()


def append_new_users(entries: list[tuple[str, str, str]]) -> None:
    fs = _client()
    col = fs.collection("dropdex_new_users")
    for stamp, username, uid in entries:
        col.document(_doc_id(f"{stamp}|{uid}")).set({
            "timestamp": str(stamp), "username": str(username), "uid": str(uid),
        })


def load_new_users(limit: int = 1000) -> list[tuple[str, str, str]]:
    docs = _collection("dropdex_new_users").order_by("timestamp", direction="DESCENDING").limit(max(1, min(int(limit), 5000))).stream()
    rows = []
    for snap in docs:
        data = snap.to_dict() or {}
        rows.append((str(data.get("timestamp") or ""), str(data.get("username") or ""), str(data.get("uid") or "")))
    rows.reverse()
    return rows


def save_user_collection(uid: str, record: dict[str, Any]) -> None:
    summary = {k: v for k, v in record.items() if k not in {"decks", "warnings"}}
    summary["warnings"] = record.get("warnings", [])
    save_chunked("dropdex_user_collections", uid, record, summary)


def load_user_collection(uid: str) -> dict[str, Any] | None:
    value = load_chunked("dropdex_user_collections", uid)
    return value if isinstance(value, dict) else None


def load_all_user_collections() -> dict[str, dict[str, Any]]:
    users: dict[str, dict[str, Any]] = {}
    summaries = list_chunked_summaries("dropdex_user_collections")
    for meta in summaries:
        uid = str(meta.get("key") or "")
        if not uid:
            continue
        try:
            record = load_user_collection(uid)
        except Exception:
            continue
        if record:
            users[uid] = record
    return users


_COMMUNITY_KEYS = (
    "wishlists", "watchlist", "watchlist_changes", "offers", "saved_offers",
    "trade_plans", "user_admin", "collection_history", "alerts", "alert_events",
    "trade_history", "partner_profiles", "settings", "settings_by_user",
)


def load_community() -> dict[str, Any]:
    data: dict[str, Any] = {"version": 3}
    for key in _COMMUNITY_KEYS:
        value = load_chunked("dropdex_community", key)
        if value is not None:
            data[key] = value
    defaults = {
        "wishlists": {}, "watchlist": [], "watchlist_changes": [], "offers": [],
        "saved_offers": [], "trade_plans": [], "user_admin": {},
        "collection_history": {}, "alerts": [], "alert_events": [],
        "trade_history": [], "partner_profiles": {}, "settings": {"my_profile_uid": ""},
    }
    for key, value in defaults.items():
        data.setdefault(key, value)
    return data


def save_community(data: dict[str, Any]) -> None:
    for key in _COMMUNITY_KEYS:
        save_chunked("dropdex_community", key, data.get(key))


def load_support_tickets(limit: int = 500) -> list[dict[str, Any]]:
    docs = _collection("dropdex_support_tickets").order_by("created_at", direction="DESCENDING").limit(max(1, min(int(limit), 1000))).stream()
    items = [snap.to_dict() or {} for snap in docs]
    items.reverse()
    return items


def save_support_ticket(ticket: dict[str, Any]) -> None:
    ticket_id = str(ticket.get("id") or hashlib.sha256(json.dumps(ticket, sort_keys=True, default=str).encode()).hexdigest())
    _collection("dropdex_support_tickets").document(_doc_id(ticket_id)).set(ticket)


# ---------------------------------------------------------------------------
# Cloud backups are stored as compressed ZIP chunks, not on ephemeral disk.
# ---------------------------------------------------------------------------
def save_backup(name: str, payload: bytes, metadata: dict[str, Any]) -> None:
    encoded = base64.b64encode(zlib.compress(payload, 6)).decode("ascii")
    parts = [encoded[i:i + CHUNK_CHARS] for i in range(0, len(encoded), CHUNK_CHARS)] or [""]
    ref = _collection("dropdex_cloud_backups").document(_doc_id(name))
    old = ref.get()
    old_count = int((old.to_dict() or {}).get("chunk_count") or 0) if old.exists else 0
    fs = _client()
    batch = fs.batch()
    batch.set(ref, {"name": name, "chunk_count": len(parts), **metadata})
    for i, part in enumerate(parts):
        batch.set(ref.collection("chunks").document(f"{i:05d}"), {"data": part})
        if (i + 1) % 400 == 0:
            batch.commit()
            batch = fs.batch()
    for i in range(len(parts), min(old_count, len(parts) + 1000)):
        batch.delete(ref.collection("chunks").document(f"{i:05d}"))
    batch.commit()


def list_backups(limit: int = 30) -> list[dict[str, Any]]:
    docs = _collection("dropdex_cloud_backups").order_by("created_at", direction="DESCENDING").limit(max(1, min(int(limit), 100))).stream()
    return [snap.to_dict() or {} for snap in docs]


def load_backup(name: str) -> bytes | None:
    ref = _collection("dropdex_cloud_backups").document(_doc_id(name))
    snap = ref.get()
    if not snap.exists:
        return None
    count = int((snap.to_dict() or {}).get("chunk_count") or 0)
    parts = []
    for i in range(count):
        item = ref.collection("chunks").document(f"{i:05d}").get()
        if not item.exists:
            raise RuntimeError("Das Cloud-Backup ist unvollständig.")
        parts.append(str((item.to_dict() or {}).get("data") or ""))
    return zlib.decompress(base64.b64decode("".join(parts).encode("ascii")))


def delete_backup(name: str) -> None:
    ref = _collection("dropdex_cloud_backups").document(_doc_id(name))
    snap = ref.get()
    if not snap.exists:
        return
    count = int((snap.to_dict() or {}).get("chunk_count") or 0)
    batch = _client().batch()
    for i in range(min(count, 1000)):
        batch.delete(ref.collection("chunks").document(f"{i:05d}"))
        if (i + 1) % 400 == 0:
            batch.commit()
            batch = _client().batch()
    batch.delete(ref)
    batch.commit()
