# -*- coding: utf-8 -*-
"""Firestore-backed public Dropdex card archive for the Streamlit application.

Only public deck/catalog pages are read. Private accounts, passwords, cookies and
logged-in browser sessions are never accessed or uploaded.
"""
from __future__ import annotations

import hashlib
import re
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

import fb

BASE_URL = "https://dropdex.de"
INDEX_URL = BASE_URL + "/de/decks?tab=all&page={page}"
REQUEST_TIMEOUT = (8, 24)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
CARD_COLLECTION = "dropdex_archive_cards"
DECK_COLLECTION = "dropdex_archive_decks"
META_COLLECTION = "dropdex_archive_meta"


def _clean(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").replace("\xa0", " ")).strip()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe_doc_id(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "ignore")).hexdigest()


def _client():
    return fb.get_client()


def _fetch(session: requests.Session, url: str) -> str:
    response = session.get(url, timeout=REQUEST_TIMEOUT, allow_redirects=True)
    response.raise_for_status()
    response.encoding = "utf-8"
    body = response.text or ""
    if len(body) < 400:
        raise RuntimeError("Dropdex lieferte eine leere oder unvollständige Seite.")
    low = body[:50000].lower()
    if any(x in low for x in ("cf-chl-", "just a moment...", "checking your browser", "verify you are human")):
        raise RuntimeError("Dropdex hat beim Abruf einen Bot-Schutz angezeigt.")
    return body


def _deck_id_from_href(href: str) -> str:
    absolute = urljoin(BASE_URL + "/", href or "")
    parsed = urlsplit(absolute)
    match = re.search(r"/de/decks/([A-Za-z0-9_-]{8,100})/?$", parsed.path, re.I)
    if match:
        return match.group(1)
    query = parse_qs(parsed.query)
    candidate = (query.get("deck") or [""])[0]
    return candidate if re.fullmatch(r"[A-Za-z0-9_-]{8,100}", candidate or "") else ""


def _parse_index_page(html: str, page_number: int) -> tuple[list[dict[str, Any]], int]:
    soup = BeautifulSoup(html, "html.parser")
    decks: dict[str, dict[str, Any]] = {}
    for anchor in soup.find_all("a", href=True):
        site_id = _deck_id_from_href(str(anchor.get("href") or ""))
        if not site_id:
            continue
        container = anchor
        heading_name = ""
        for parent in list(anchor.parents)[:9]:
            headings = [
                h for h in parent.find_all(["h1", "h2", "h3", "h4"])
                if _clean(h.get_text(" ", strip=True))
            ]
            if len(headings) == 1:
                container = parent
                heading_name = _clean(headings[0].get_text(" ", strip=True))
                break
        context = _clean(container.get_text(" ", strip=True))
        name = heading_name or _clean(
            anchor.get("aria-label") or anchor.get("title") or anchor.get_text(" ", strip=True)
        )
        name = re.sub(r"\s+\d{1,3}\s*/\s*\d{1,3}.*$", "", name).strip()
        name = re.sub(r"\s+\d{1,3}\s+Karten?.*$", "", name, flags=re.I).strip()
        owner = "Unbekannt"
        owner_match = re.search(r"\bvon\s+([^·•🎪]+)", context, re.I)
        if owner_match:
            owner = _clean(owner_match.group(1))[:160] or owner
        expected_match = re.search(r"\b(\d{1,3})\s+Karten?\b", context, re.I)
        expected = int(expected_match.group(1)) if expected_match else 0
        record = {
            "site_deck_id": site_id,
            "name": name[:180] or ("Deck " + site_id[:8]),
            "streamer": owner,
            "expected_cards": expected,
            "url": f"{BASE_URL}/de/decks/{site_id}",
            "page": page_number,
        }
        old = decks.get(site_id)
        if old is None or (old.get("streamer") == "Unbekannt" and owner != "Unbekannt"):
            decks[site_id] = record

    # Fallback for links embedded in the Next.js streaming payload.
    source = (
        html.replace("\\u0026", "&")
        .replace("\\u003d", "=")
        .replace("\\/", "/")
    )
    for match in re.finditer(r"/de/decks/([A-Za-z0-9_-]{8,100})", source, re.I):
        site_id = match.group(1)
        if site_id not in decks:
            decks[site_id] = {
                "site_deck_id": site_id,
                "name": "Deck " + site_id[:8],
                "streamer": "Unbekannt",
                "expected_cards": 0,
                "url": f"{BASE_URL}/de/decks/{site_id}",
                "page": page_number,
            }

    page_numbers = [
        int(x) for x in re.findall(r"[?&]page=(\d{1,4})", html, re.I)
        if x.isdigit()
    ]
    total_pages = max(page_numbers, default=0)
    return list(decks.values()), total_pages


def _image_url(img: Any, page_url: str) -> str:
    candidates = [
        img.get("src"), img.get("data-src"), img.get("data-original"),
        img.get("data-lazy-src"), img.get("data-image"), img.get("data-card-image"),
    ]
    srcset = img.get("srcset") or img.get("data-srcset")
    if srcset:
        candidates.extend(part.strip().split()[0] for part in str(srcset).split(",") if part.strip())
    for candidate in candidates:
        if not candidate or str(candidate).startswith("data:"):
            continue
        absolute = urljoin(page_url, str(candidate))
        parsed = urlsplit(absolute)
        path = parsed.path.lower()
        if parsed.scheme in {"http", "https"} and (
            "/media/cards/" in path or "/cards/" in path
        ):
            return absolute
    return ""


def _card_context_and_position(node: Any) -> tuple[str, int, int]:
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
            context = _clean(current.get_text(" ", strip=True))
        except Exception:
            context = ""
        match = re.search(r"(?<!\d)(\d{1,3})\s*/\s*(\d{1,3})(?!\d)", context)
        if match:
            return context, int(match.group(1)), int(match.group(2))
        current = getattr(current, "parent", None)
    return "", 0, 0


def _rarity(node: Any, context: str) -> str:
    known = ("Shiny", "Legendary", "Epic", "Rare", "Uncommon", "Common")
    current = node
    for _ in range(7):
        if current is None:
            break
        attrs = getattr(current, "attrs", {}) or {}
        for key in ("data-rarity", "data-card-rarity", "rarity", "aria-label", "title"):
            value = _clean(attrs.get(key, "")) if isinstance(attrs, dict) else ""
            for word in known:
                if re.search(rf"(?<!\w){word}(?!\w)", value, re.I):
                    return word
        classes = attrs.get("class", []) if isinstance(attrs, dict) else []
        if not isinstance(classes, list):
            classes = [classes]
        class_text = " ".join(_clean(x) for x in classes)
        for word in known:
            if re.search(rf"(?:^|[-_\s]){word}(?:$|[-_\s])", class_text, re.I):
                return word
        try:
            text = _clean(current.get_text(" ", strip=True))
        except Exception:
            text = ""
        for word in known:
            if re.search(rf"(?<!\w){word}(?!\w)", text, re.I):
                return word
        current = getattr(current, "parent", None)
    for word in known:
        if re.search(rf"(?<!\w){word}(?!\w)", context, re.I):
            return word
    return "Unbekannt"


def _parse_deck_page(html: str, deck: dict[str, Any]) -> tuple[list[dict[str, Any]], int, bool]:
    site_id = str(deck["site_deck_id"])
    page_url = str(deck.get("url") or f"{BASE_URL}/de/decks/{site_id}")
    soup = BeautifulSoup(html, "html.parser")
    body_text = _clean(soup.get_text(" ", strip=True))
    name = str(deck.get("name") or ("Deck " + site_id[:8]))
    owner = str(deck.get("streamer") or "Unbekannt")
    for heading in soup.find_all(["h1", "h2", "h3"]):
        value = _clean(heading.get_text(" ", strip=True))
        if value and value.casefold() not in {"dropdex", "entdecken", "alle decks"}:
            name = value[:180]
            break
    owner_match = re.search(r"\bvon\s+([A-Za-z0-9_.-]{2,80})", body_text, re.I)
    if owner_match and owner == "Unbekannt":
        owner = owner_match.group(1)

    cards: list[dict[str, Any]] = []
    seen: set[int] = set()
    totals: list[int] = []
    images = []
    for img in soup.find_all("img"):
        image_url = _image_url(img, page_url)
        card_name = _clean(img.get("alt") or img.get("title") or "")
        if image_url and card_name and card_name.casefold() not in {"image", "dropdex", "avatar"}:
            images.append((img, image_url, card_name))

    for img, image_url, card_name in images:
        context, index, total = _card_context_and_position(img)
        if not index:
            for attr in ("data-index", "data-position", "data-card-index", "data-slot"):
                try:
                    index = int(img.get(attr) or 0)
                except (TypeError, ValueError):
                    index = 0
                if index:
                    break
        if not index or index > 1000 or index in seen:
            continue
        seen.add(index)
        if total:
            totals.append(total)
        cards.append({
            "id": f"{site_id}#{index}",
            "site_deck_id": site_id,
            "deck_name": name,
            "streamer": owner,
            "index": index,
            "name": card_name[:240],
            "image_url": image_url,
            "rarity": _rarity(img, context),
            "expected_in_deck": total,
            "is_ai": ("🤖" in context or bool(re.search(r"\bKI\b", context, re.I))),
            "is_18_plus": bool(re.search(r"18\s*\+|18-plus|🔞", context, re.I)),
            "source_url": page_url,
        })

    expected = max(totals, default=0) or int(deck.get("expected_cards") or 0)
    if not expected:
        match = re.search(r"\b(\d{1,3})\s+Karten?\b", body_text, re.I)
        expected = int(match.group(1)) if match else 0

    # Position fallback is only safe if the page contains exactly the declared number of
    # card images. Never infer missing positions from an incomplete page.
    if expected and len(cards) == 0 and len(images) == expected:
        for index, (img, image_url, card_name) in enumerate(images, start=1):
            context = _clean(img.parent.get_text(" ", strip=True)) if img.parent else ""
            cards.append({
                "id": f"{site_id}#{index}",
                "site_deck_id": site_id,
                "deck_name": name,
                "streamer": owner,
                "index": index,
                "name": card_name[:240],
                "image_url": image_url,
                "rarity": _rarity(img, context),
                "expected_in_deck": expected,
                "is_ai": "🤖" in context,
                "is_18_plus": "🔞" in context,
                "source_url": page_url,
            })

    cards.sort(key=lambda item: int(item["index"]))
    complete = bool(expected and len(cards) >= expected and len({c["index"] for c in cards}) >= expected)
    for card in cards:
        card["expected_in_deck"] = expected or card.get("expected_in_deck", 0)
    deck.update({
        "name": name,
        "streamer": owner,
        "expected_cards": expected,
        "visible_cards": len(cards),
        "complete": complete,
        "last_checked": _now(),
    })
    return cards, expected, complete


def _save_records(decks: list[dict[str, Any]], cards: list[dict[str, Any]], run_info: dict[str, Any]) -> None:
    fs = _client()
    now = _now()
    batch = fs.batch()
    pending = 0

    def commit_if_full(force: bool = False):
        nonlocal batch, pending
        if pending >= 400 or (force and pending):
            batch.commit()
            batch = fs.batch()
            pending = 0

    deck_col = fs.collection(DECK_COLLECTION)
    card_col = fs.collection(CARD_COLLECTION)
    for deck in decks:
        data = dict(deck)
        data["updated_at"] = now
        batch.set(deck_col.document(_safe_doc_id(str(deck["site_deck_id"]))), data, merge=True)
        pending += 1
        commit_if_full()
    for card in cards:
        data = dict(card)
        data["updated_at"] = now
        batch.set(card_col.document(_safe_doc_id(str(card["id"]))), data, merge=True)
        pending += 1
        commit_if_full()
    commit_if_full(force=True)
    fs.collection(META_COLLECTION).document("catalog").set({
        **run_info,
        "updated_at": now,
        "deck_count_in_run": len(decks),
        "card_count_in_run": len(cards),
    }, merge=True)


def sync_catalog(max_pages: int = 3, progress=None, delay_seconds: float = 0.35) -> dict[str, Any]:
    """Read public all-deck pages and their public card details, then persist in Firestore."""
    max_pages = max(1, min(int(max_pages), 100))
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "de-DE,de;q=0.9,en;q=0.7"})
    found: dict[str, dict[str, Any]] = {}
    failures: list[str] = []
    cards_by_id: dict[str, dict[str, Any]] = {}
    scanned_pages = 0
    run_started = _now()
    try:
        for page in range(1, max_pages + 1):
            try:
                html = _fetch(session, INDEX_URL.format(page=page))
                page_decks, observed_pages = _parse_index_page(html, page)
                scanned_pages += 1
                for deck in page_decks:
                    old = found.get(deck["site_deck_id"])
                    if old is None or (old.get("streamer") == "Unbekannt" and deck.get("streamer") != "Unbekannt"):
                        found[deck["site_deck_id"]] = deck
                if progress:
                    progress(0.08 + 0.18 * page / max_pages, f"Katalogseite {page}/{max_pages}: {len(found)} Deck-IDs gefunden")
                if not page_decks and page > 1:
                    break
                if page >= observed_pages and observed_pages > 0:
                    break
            except Exception as exc:
                failures.append(f"Katalogseite {page}: {exc}")
                if page == 1:
                    raise
            time.sleep(max(0.0, delay_seconds))

        decks_done: list[dict[str, Any]] = []
        total_targets = len(found)
        if total_targets == 0:
            raise RuntimeError("In den öffentlichen Katalogseiten wurden keine Deck-IDs erkannt.")

        for number, deck in enumerate(found.values(), start=1):
            try:
                html = _fetch(session, str(deck["url"]))
                cards, _expected, _complete = _parse_deck_page(html, deck)
                decks_done.append(deck)
                for card in cards:
                    cards_by_id[card["id"]] = card
            except Exception as exc:
                deck["scan_error"] = str(exc)[:500]
                decks_done.append(deck)
                failures.append(f"{deck.get('name') or deck['site_deck_id']}: {exc}")
            if progress:
                progress(
                    0.28 + 0.70 * number / max(1, total_targets),
                    f"Öffentliche Deckdetails {number}/{total_targets}: {len(cards_by_id)} Karten erkannt",
                )
            time.sleep(max(0.0, delay_seconds))

        run_info = {
            "status": "partial" if failures else "complete",
            "started_at": run_started,
            "scanned_pages": scanned_pages,
            "requested_pages": max_pages,
            "deck_count_found": total_targets,
            "card_count_found": len(cards_by_id),
            "failure_count": len(failures),
            "failure_examples": failures[:20],
            "source": "Öffentlicher Dropdex-Katalog",
        }
        _save_records(decks_done, list(cards_by_id.values()), run_info)
        if progress:
            progress(1.0, "Katalogdaten wurden in Firestore gespeichert.")
        return {**run_info, "decks": len(decks_done), "cards": len(cards_by_id), "failures": failures}
    finally:
        session.close()


def load_deck_ids(limit: int = 30000) -> list[str]:
    """Return all deck IDs present in the persistent public archive."""
    fs = _client()
    values = set()
    query = fs.collection(DECK_COLLECTION).limit(max(1, min(int(limit), 50000)))
    for snap in query.stream():
        data = snap.to_dict() or {}
        site_id = str(data.get("site_deck_id") or "").strip()
        if re.fullmatch(r"[A-Za-z0-9_-]{8,100}", site_id):
            values.add(site_id)
    return sorted(values)


def load_catalog(limit: int = 30000) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    fs = _client()
    meta_snap = fs.collection(META_COLLECTION).document("catalog").get()
    meta = meta_snap.to_dict() if meta_snap.exists else {}
    records = []
    query = fs.collection(CARD_COLLECTION).limit(max(1, min(int(limit), 50000)))
    for snap in query.stream():
        data = snap.to_dict() or {}
        if data.get("id") and data.get("image_url") and data.get("site_deck_id"):
            records.append(data)
    records.sort(key=lambda c: (
        str(c.get("deck_name") or "").casefold(),
        int(c.get("index") or 0),
        str(c.get("name") or "").casefold(),
    ))
    return records, meta
