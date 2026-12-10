"""FreeGameRadar Telegram notifier."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
from telethon import TelegramClient
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession

import config

API_URL = "https://freegameradar.com/api/v1/developer/free"
STATE_PATH = Path(os.getenv("STATE_FILE", "data/seen_games.json"))
PAGE_SIZE = 100
MAX_PHOTO_CAPTION = 1_000
MAX_TEXT_MESSAGE = 4_096
REQUEST_TIMEOUT = (15, 45)
STORE_PAGE_TIMEOUT = (5, 12)
RSS_REQUEST_TIMEOUT = (8, 15)
MAX_STOVE_CANDIDATE_CHECKS = 12
MAX_RSS_ITEMS_PER_FEED = 40
MAX_RETRIES = 5
MAX_PAGES = 10_000
MAX_STATE_KEYS = 100_000
logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(), format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("free-game-notifier")

API_FIELDS = (
    "description", "platform", "category", "discount_percent", "original_price",
    "final_price", "discount_price", "currency", "start_date", "end_date",
    "is_free", "game_id", "id", "created_at", "updated_at",
)


def required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


GAMES_API_URL = "https://freegameradar.com/api/v1/developer/games"


def _api_response_data(payload: Any, context: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if not isinstance(payload, dict) or payload.get("success") is not True:
        raise RuntimeError(f"Unexpected FreeGameRadar response for {context}")
    raw = payload.get("data")
    if isinstance(raw, list):
        records = raw
    elif isinstance(raw, dict):
        records = raw.get("games") or raw.get("results") or raw.get("items") or []
    else:
        records = []
    if not isinstance(records, list):
        raise RuntimeError(f"Unexpected data array from FreeGameRadar for {context}")
    meta = payload.get("pagination") or payload.get("meta") or payload.get("pages") or {}
    if not isinstance(meta, dict):
        meta = {}
    # Some wrappers put page fields in meta.pagination rather than the
    # top-level metadata object.
    nested = meta.get("pagination") or meta.get("page") or {}
    if isinstance(nested, dict):
        meta = {**meta, **nested}
    return [x for x in records if isinstance(x, dict)], meta


def _api_limit_for_key(api_key: str | None) -> int:
    """Use the largest documented page size for the configured FGR tier.

    Anonymous: 25. Standard key: 100. Pro key: 200. Pro users can set
    FREEGAMERADAR_API_LIMIT=200; the default remains the Standard tier.
    """
    default_limit = 100 if api_key else 25
    override = os.getenv("FREEGAMERADAR_API_LIMIT", "").strip()
    if not override:
        return default_limit
    try:
        requested = int(override)
    except ValueError:
        log.warning("Ignoring invalid FREEGAMERADAR_API_LIMIT=%r; using %s", override, default_limit)
        return default_limit
    allowed = (25, 100, 200)
    if requested not in allowed:
        log.warning("Ignoring unsupported FREEGAMERADAR_API_LIMIT=%s; use 25, 100 or 200", requested)
        return default_limit
    if not api_key and requested > 25:
        log.warning("No FreeGameRadar key is configured; limiting page size to the anonymous maximum of 25")
        return 25
    return requested


def fetch_page(
    session: requests.Session,
    page: int,
    api_key: str | None,
    platform: str | None = None,
    limit: int | None = None,
    endpoint: str = API_URL,
    search: str | None = None,
) -> dict[str, Any]:
    headers = {
        "Accept": "application/json",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "User-Agent": "Telegram-Free-Games-Notifier/1.0",
    }
    if api_key:
        headers["X-API-Key"] = api_key

    effective_limit = min(max(int(limit or _api_limit_for_key(api_key)), 1), 200)
    params: dict[str, Any] = {
        "page": page,
        "limit": effective_limit,
        # FGR's documented page parameter should select a different result
        # window. The cache buster prevents a CDN from replaying page 1 for
        # later page URLs when the cache key is configured incorrectly.
        "_cb": int(time.time() * 1000),
    }
    if platform:
        params["platform"] = platform
    if search:
        params["search"] = search

    last_error: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = session.get(endpoint, headers=headers, params=params, timeout=REQUEST_TIMEOUT)
            if attempt == 1:
                log.info(
                    "FreeGameRadar request: %s [page=%s, limit=%s, platform=%s, search=%s]",
                    response.url, page, effective_limit, platform or "all", search or "-",
                )
            if response.status_code == 429 or response.status_code >= 500:
                retry_after = response.headers.get("Retry-After", "")
                try:
                    wait = min(max(int(retry_after), 1), 120) if retry_after else min(2 ** attempt, 60)
                except ValueError:
                    wait = min(2 ** attempt, 60)
                if attempt == MAX_RETRIES:
                    response.raise_for_status()
                log.warning(
                    "FreeGameRadar HTTP %s (%s page %s, limit %s); retrying in %ss",
                    response.status_code, platform or "all-platform", page, params["limit"], wait,
                )
                time.sleep(wait)
                continue

            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or payload.get("success") is not True or not isinstance(payload.get("data"), (list, dict)):
                raise RuntimeError(
                    f"Unexpected FreeGameRadar response for {platform or 'all-platform'} page {page}"
                )
            return payload
        except (requests.RequestException, ValueError) as exc:
            last_error = exc
            if attempt == MAX_RETRIES:
                break
            wait = min(2 ** attempt, 60)
            log.warning(
                "FreeGameRadar %s page %s request failed (%s); retrying in %ss",
                platform or "all-platform", page, exc, wait,
            )
            time.sleep(wait)

    raise RuntimeError(
        f"Could not fetch FreeGameRadar {platform or 'all-platform'} page {page} after {MAX_RETRIES} attempts"
    ) from last_error


def _record_identity(record: dict[str, Any]) -> str:
    for field in ("game_id", "id", "offer_id", "offerId", "slug", "url", "game_url", "title"):
        value = record.get(field)
        if value not in (None, ""):
            return _normalised_text(value)
    return json.dumps(record, sort_keys=True, ensure_ascii=False)


def _fetch_platform_games(
    session: requests.Session,
    api_key: str | None,
    platform: str | None,
) -> tuple[list[dict[str, Any]], bool]:
    """Fetch one store's /free feed; verify actual page progression."""
    label = platform or "all-platform"
    limit = _api_limit_for_key(api_key)
    records_all: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    page_fingerprints: set[tuple[str, ...]] = set()
    expected_total_pages: int | None = None
    expected_total: int | None = None
    scan_complete = False

    for page in range(1, MAX_PAGES + 1):
        payload = fetch_page(session, page, api_key, platform, limit=limit)
        records, meta = _api_response_data(payload, f"{label} page {page}")
        if page == 1:
            for total_key in (
                "totalPages", "total_pages", "pages", "lastPage", "last_page",
                "last_page_number", "page_count",
            ):
                if meta.get(total_key) is not None:
                    try:
                        expected_total_pages = int(meta[total_key])
                    except (TypeError, ValueError):
                        pass
                    break
            for total_key in (
                "total", "totalItems", "total_items", "total_records",
                "totalResults", "total_results", "totalCount", "total_count",
            ):
                if meta.get(total_key) is not None:
                    try:
                        expected_total = int(meta[total_key])
                    except (TypeError, ValueError):
                        pass
                    break

        if not records:
            scan_complete = True
            log.info("%s page %s returned 0 records; pagination ended", label, page)
            break

        if page == 1:
            sample = records[0]
            log.info(
                "%s first-page schema: %s",
                label, ", ".join(sorted(str(key) for key in sample.keys())),
            )
            log.info(
                "%s first-page example: title=%r, is_free=%r, expiry_fields=%s, price_fields=%s",
                label,
                sample.get("title"),
                sample.get("is_free"),
                {
                    key: sample.get(key)
                    for key in (
                        "end_date", "endDate", "offer_end_date", "offerEndDate",
                        "free_until", "expires_at", "expiration_date",
                    )
                    if sample.get(key) not in (None, "")
                },
                {
                    key: sample.get(key)
                    for key in (
                        "original_price", "originalPrice", "regular_price",
                        "retail_price", "worth", "price",
                    )
                    if sample.get(key) not in (None, "", 0)
                },
            )

        ids = tuple(_record_identity(x) for x in records)
        if ids in page_fingerprints:
            log.error(
                "%s page %s exactly repeated an earlier page (%s records). "
                "The service appears to ignore the page parameter or cache page 1; scan is incomplete.",
                label, page, len(records),
            )
            break
        page_fingerprints.add(ids)

        added = 0
        for record in records:
            identity = _record_identity(record)
            if identity in seen_ids:
                continue
            seen_ids.add(identity)
            records_all.append(record)
            added += 1

        log.info(
            "%s page %s/%s: received %s records, %s new, %s unique total (limit=%s, reported_total=%s)",
            label,
            page,
            expected_total_pages if expected_total_pages is not None else "?",
            len(records),
            added,
            len(records_all),
            limit,
            expected_total if expected_total is not None else "?",
        )

        if added == 0:
            log.error(
                "%s page %s returned %s rows but none were new; stopping incomplete instead of looping",
                label, page, len(records),
            )
            break

        if expected_total_pages is not None and page >= expected_total_pages:
            scan_complete = True
            break
        if expected_total is not None and len(records_all) >= expected_total:
            scan_complete = True
            break
        if len(records) < limit:
            # FreeGameRadar can return non-terminal short pages. Continue to
            # the next numbered page; only an empty page or authoritative
            # pagination metadata confirms the end of the feed.
            log.info(
                "%s page %s was short (%s/%s); checking page %s for continuation",
                label, page, len(records), limit, page + 1,
            )

    else:
        log.error("%s reached the %s-page safety limit; scan is incomplete", label, MAX_PAGES)

    if not scan_complete:
        log.warning("%s scan incomplete: collected %s unique records", label, len(records_all))
    return records_all, scan_complete


def fetch_game_search(
    session: requests.Session,
    api_key: str | None,
    search: str,
    platform: str | None = None,
) -> list[dict[str, Any]]:
    """Use the documented /games?search= filter for targeted metadata recovery."""
    label = f"search={search!r}" + (f", platform={platform}" if platform else "")
    payload = fetch_page(
        session, 1, api_key, platform, limit=_api_limit_for_key(api_key),
        endpoint=GAMES_API_URL, search=search,
    )
    records, _ = _api_response_data(payload, label)
    log.info("FreeGameRadar /games %s returned %s records", label, len(records))
    return records


def merge_game_metadata(primary: dict[str, Any], secondary: dict[str, Any]) -> dict[str, Any]:
    """Fill display metadata only; catalogue results never create offer state."""
    merged = dict(primary)
    for field in ("description", "image_url", "game_url"):
        if merged.get(field) in (None, "") and secondary.get(field) not in (None, ""):
            merged[field] = secondary[field]
    return merged


def _canonical_game_title(value: Any) -> str:
    """Normalize provider suffixes without changing the core game title."""
    title = _normalised_text(value)
    suffix_patterns = (
        r"\s+mobile\s+giveaway$",
        r"\s+(?:epic games store|epic games|epic|steam|gog|stove|playstation|ps4|ps5|xbox|nintendo switch|switch|prime gaming|ubisoft connect|itch io|drm free)\s+giveaway$",
        r"\s+giveaway$",
        r"\s+(?:epic games store|epic games|epic|steam|gog|stove|playstation|ps4|ps5|xbox|nintendo switch|switch|prime gaming|ubisoft connect|itch io|drm free)$",
        r"\s+mobile$",
        r"\s+android$",
        r"\s+ios$",
    )
    changed = True
    while changed:
        changed = False
        for pattern in suffix_patterns:
            normalized = re.sub(pattern, "", title).strip()
            if normalized != title:
                title = normalized
                changed = True
    return title




def _platform_family(value: Any) -> str:
    """Classify a store/platform label across PC, console and mobile ecosystems."""
    text = _normalised_text(value)
    tokens = set(text.split())
    # Device type takes precedence: Epic Android/iOS offers are not PC giveaways.
    if tokens.intersection({"android", "ios", "mobile"}):
        return "mobile"
    if "steam" in tokens:
        return "steam"
    if "gog" in tokens:
        return "gog"
    if "stove" in tokens or "onstove" in tokens:
        return "stove"
    if "playstation" in tokens or tokens.intersection({"ps4", "ps5"}):
        return "playstation"
    if "xbox" in tokens:
        return "xbox"
    if "switch" in tokens or "nintendo" in tokens:
        return "switch"
    if "epic" in tokens or "egs" in tokens:
        return "epic"
    if "itch" in tokens:
        return "itch.io"
    if "prime" in tokens and "gaming" in tokens:
        return "prime-gaming"
    if "ubisoft" in tokens:
        return "ubisoft"
    if "battlenet" in tokens or ("battle" in tokens and "net" in tokens):
        return "battlenet"
    if "ea" in tokens or "origin" in tokens:
        return "ea"
    if "drm" in tokens and "free" in tokens:
        return "drm-free"
    if "pc" in tokens or "windows" in tokens:
        return "pc"
    return text


def _source_priority(game: dict[str, Any]) -> int:
    """Prefer authoritative store data, then broad curated giveaway data, then discovery."""
    source = _normalised_text(game.get("source"))
    if (
        "epic games store official pc promotions" in source
        or "epic games store official product page verified 100 off" in source
        or "epic mobile storefront" in source
        or "itch io active 100 downloadable sale" in source
        or "stove official product page verified 100 off" in source
        or "steam official product page verified 100 off free to keep" in source
    ):
        return 100
    if "gamerpower" in source:
        return 80
    if "freegameradar" in source:
        return 50
    return 40




def _is_authoritative_epic_record(game: dict[str, Any]) -> bool:
    """Return whether an Epic row was verified by the matching official feed."""
    source = _normalised_text(game.get("source"))
    return (
        "epic games store official pc promotions" in source
        or "epic games store official product page verified 100 off" in source
        or "epic mobile storefront" in source
    )


def _merge_duplicate_offer(existing: dict[str, Any], incoming: dict[str, Any]) -> None:
    """Merge provider duplicates while retaining the highest-trust offer record."""
    existing_priority = _source_priority(existing)
    incoming_priority = _source_priority(incoming)
    merged_platform = merge_platform_labels(existing.get("platform"), incoming.get("platform"))

    if incoming_priority > existing_priority:
        # A higher-trust provider may repair stale IDs, prices and offer dates
        # from an earlier discovery-only record.
        offer_fields = (
            "title", "description", "image_url", "game_url", "platform",
            "game_id", "id", "is_free", "original_price", "worth", "final_price",
            "discount_price", "discount_percent", "currency", "start_date",
            "end_date", "type", "offer_type", "source", "source_url",
            "epic_offer_id",
        )
        for field in offer_fields:
            if incoming.get(field) not in (None, ""):
                existing[field] = incoming[field]
        existing["platform"] = incoming.get("platform") or merged_platform
        return

    # Lower/equal-trust providers can enrich descriptive fields but cannot
    # overwrite a better price, expiry or claim destination.
    for field in ("description", "image_url", "game_url"):
        if existing.get(field) in (None, "") and incoming.get(field) not in (None, ""):
            existing[field] = incoming[field]
    existing["platform"] = merged_platform


def _same_game_listing(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Require exact normalized title and compatible store families."""
    left_title = _canonical_game_title(left.get("title"))
    right_title = _canonical_game_title(right.get("title"))
    if not left_title or left_title != right_title:
        return False
    left_platform = _platform_family(left.get("platform"))
    right_platform = _platform_family(right.get("platform"))
    return not left_platform or not right_platform or left_platform == right_platform


def _same_offer_campaign(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Match different provider IDs only when title, store and offer window agree."""
    if not _same_game_listing(left, right):
        return False

    left_end = _parse_offer_datetime(
        left.get("end_date") or left.get("endDate") or left.get("offer_end_date")
        or left.get("offerEndDate") or left.get("free_until") or left.get("freeUntil"),
        date_only_end=True,
    )
    right_end = _parse_offer_datetime(
        right.get("end_date") or right.get("endDate") or right.get("offer_end_date")
        or right.get("offerEndDate") or right.get("free_until") or right.get("freeUntil"),
        date_only_end=True,
    )
    if left_end is not None and right_end is not None:
        return abs((left_end - right_end).total_seconds()) <= 36 * 60 * 60

    left_start = _parse_offer_datetime(_offer_start_value(left))
    right_start = _parse_offer_datetime(_offer_start_value(right))
    if left_start is not None and right_start is not None:
        return abs((left_start - right_start).total_seconds()) <= 36 * 60 * 60
    return False



GAMERPOWER_API_URL = "https://www.gamerpower.com/api/giveaways"


def _gamerpower_platform_label(raw_platforms: Any, item: dict[str, Any]) -> str:
    """Map the giveaway's explicit platform labels and store URLs to stable labels."""
    raw = str(raw_platforms or "")
    detail_parts = [
        str(item.get(field) or "")
        for field in (
            "title", "description", "instructions", "open_giveaway_url",
            "open_giveaway", "gamerpower_url", "game_url", "url",
        )
    ]
    details = " ".join(detail_parts)
    normalized = _normalised_text(raw)
    detail_text = _normalised_text(details)

    # A direct store domain is a stronger signal than a generic "PC" label.
    store_url_signals = {
        "store.onstove.com": "stove",
        "onstove.com": "stove",
        "store.epicgames.com": "epic",
        "epicgames.com": "epic",
        "steampowered.com": "steam",
        "steamcommunity.com": "steam",
        "gog.com": "gog",
        "itch.io": "itch",
        "primegaming.com": "prime",
        "gaming.amazon.com": "prime",
        "ubisoft.com": "ubisoft",
        "playstation.com": "playstation",
        "xbox.com": "xbox",
        "nintendo.com": "nintendo",
    }
    url_stores = {
        store for domain, store in store_url_signals.items()
        if domain in details.casefold()
    }

    has_pc = bool(re.search(r"\bpc\b|windows", normalized))
    has_android = "android" in normalized
    has_ios = bool(re.search(r"\bios\b", normalized))
    has_mobile = has_android or has_ios

    has_epic = "epic" in normalized or "epic" in detail_text or "epic" in url_stores
    has_stove = (
        "stove" in normalized or "onstove" in normalized
        or "stove" in detail_text or "onstove" in detail_text
        or "stove" in url_stores
    )
    has_steam = "steam" in normalized or "steam" in detail_text or "steam" in url_stores
    has_gog = (
        bool(re.search(r"\bgog\b", normalized))
        or bool(re.search(r"\bgog\b", detail_text))
        or "gog" in url_stores
    )
    has_ps = (
        "playstation" in normalized or "ps4" in normalized or "ps5" in normalized
        or "playstation" in detail_text or "playstation" in url_stores
    )
    has_xbox = "xbox" in normalized or "xbox" in detail_text or "xbox" in url_stores
    has_switch = (
        "switch" in normalized or "nintendo" in normalized
        or "switch" in detail_text or "nintendo" in detail_text
        or "nintendo" in url_stores
    )
    has_itch = "itch io" in normalized or "itch io" in detail_text or "itch" in url_stores
    has_prime = (
        "prime gaming" in normalized or "prime gaming" in detail_text
        or "prime" in url_stores
    )
    has_ubisoft = "ubisoft" in normalized or "ubisoft" in url_stores
    has_battlenet = "battle net" in normalized or "battlenet" in normalized
    has_ea = "origin" in normalized or "ea app" in normalized
    has_drm_free = "drm free" in normalized

    labels: list[str] = []

    def add(value: str) -> None:
        if value not in labels:
            labels.append(value)

    mobile_suffix = ", ".join(
        label for label, present in (("Android", has_android), ("iOS", has_ios)) if present
    )
    if has_epic:
        suffix = ", ".join(x for x in (("PC" if has_pc else ""), mobile_suffix) if x)
        add(f"Epic ({suffix})" if suffix else "Epic")
    if has_stove:
        add("STOVE (PC)" if has_pc else "STOVE")
    if has_steam:
        add("Steam (PC)" if has_pc else "Steam")
    if has_gog:
        add("GOG (PC)" if has_pc else "GOG")
    if has_prime:
        add("Prime Gaming")
    if has_ubisoft:
        add("Ubisoft Connect")
    if has_battlenet:
        add("Battle.net")
    if has_ea:
        add("EA app")
    if has_ps:
        add("PlayStation")
    if has_xbox:
        add("Xbox")
    if has_switch:
        add("Nintendo Switch")
    if has_itch:
        add("itch.io")
    if has_drm_free:
        add("DRM-Free")

    if not has_epic and has_android:
        add("Android")
    if not has_epic and has_ios:
        add("iOS")
    if has_pc and not labels:
        add("PC")

    if not labels:
        # Preserve unfamiliar labels so new platforms are not silently dropped.
        for piece in re.split(r"[,;|+]", raw):
            cleaned = piece.strip()
            if cleaned:
                add(cleaned[:1].upper() + cleaned[1:])
    return ", ".join(labels)



def fetch_gamerpower_all_platform_games(
    session: requests.Session,
    *,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Fetch the complete active full-game feed, covering all GamerPower platforms."""
    params = {"type": "game", "sort-by": "date"}
    headers = {
        "Accept": "application/json",
        "User-Agent": "Telegram-Free-Games-Notifier/1.0",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }
    response = None
    empty_result = False

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = session.get(
                GAMERPOWER_API_URL,
                params=params,
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code == 201:
                empty_result = True
                response = None
                break
            if response.status_code == 429 or response.status_code >= 500:
                retry_after = response.headers.get("Retry-After", "")
                try:
                    wait = min(max(int(retry_after), 1), 60) if retry_after else min(2 ** attempt, 30)
                except ValueError:
                    wait = min(2 ** attempt, 30)
                if attempt == MAX_RETRIES:
                    response.raise_for_status()
                log.warning("GamerPower all-platform feed returned HTTP %s; retrying in %ss", response.status_code, wait)
                time.sleep(wait)
                continue
            response.raise_for_status()
            break
        except requests.RequestException as exc:
            if attempt == MAX_RETRIES:
                log.exception("GamerPower all-platform request failed after %s attempts", MAX_RETRIES)
                return [], False
            wait = min(2 ** attempt, 30)
            log.warning("GamerPower all-platform request failed (%s); retrying in %ss", exc, wait)
            time.sleep(wait)

    if empty_result:
        log.info("GamerPower all-platform feed: no active full-game giveaways (HTTP 201)")
        return [], True
    if response is None:
        log.warning("GamerPower all-platform feed unavailable; broad store coverage is partial")
        return [], False

    try:
        payload = response.json()
    except ValueError:
        log.exception("GamerPower all-platform feed returned invalid JSON")
        return [], False
    if not isinstance(payload, list):
        log.error("GamerPower all-platform feed returned unexpected payload type %s", type(payload).__name__)
        return [], False

    from datetime import timezone

    now = now or datetime.now(timezone.utc)
    discovered: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    rejection_counts: dict[str, int] = {}

    for item in payload:
        if not isinstance(item, dict):
            rejection_counts["malformed_record"] = rejection_counts.get("malformed_record", 0) + 1
            continue
        if _normalised_text(item.get("type")) != "game":
            rejection_counts["not_full_game"] = rejection_counts.get("not_full_game", 0) + 1
            continue

        title = str(item.get("title") or "").strip()
        if not title:
            rejection_counts["missing_title"] = rejection_counts.get("missing_title", 0) + 1
            continue

        platform = _gamerpower_platform_label(item.get("platforms"), item)
        if not platform:
            rejection_counts["missing_platform"] = rejection_counts.get("missing_platform", 0) + 1
            continue

        end_value = item.get("end_date")
        end_at = _parse_offer_datetime(end_value, date_only_end=True)
        if end_at is None or end_at <= now:
            rejection_counts["missing_or_expired_end_date"] = rejection_counts.get("missing_or_expired_end_date", 0) + 1
            continue

        original_price = _parse_price_display(item.get("worth"))
        if original_price <= 0:
            rejection_counts["missing_positive_worth"] = rejection_counts.get("missing_positive_worth", 0) + 1
            continue

        claim_url = valid_http_url(
            item.get("open_giveaway_url")
            or item.get("open_giveaway")
            or item.get("gamerpower_url")
        )
        if not claim_url:
            rejection_counts["missing_claim_url"] = rejection_counts.get("missing_claim_url", 0) + 1
            continue

        giveaway_id = str(item.get("id") or _normalised_text(title))
        published = str(item.get("published_date") or "").strip()
        stable_time = published or end_at.isoformat()
        stable_key = (giveaway_id, stable_time)
        if stable_key in seen:
            continue
        seen.add(stable_key)

        discovered.append({
            "title": title,
            "description": str(item.get("description") or ""),
            "platform": platform,
            "game_id": giveaway_id,
            "id": giveaway_id,
            "is_free": True,
            "original_price": original_price,
            "worth": original_price,
            "final_price": 0,
            "discount_price": 0,
            "discount_percent": 100,
            "start_date": published or None,
            "end_date": end_value,
            # GamerPower asks API users to retain an active attribution link.
            # Its open redirect also keeps the claim route current.
            "game_url": claim_url,
            "image_url": valid_http_url(item.get("image") or item.get("thumbnail")),
            "type": "BASE_GAME",
            "offer_type": "BASE_GAME",
            "source": "GamerPower all-platform full-game giveaway",
            "source_url": valid_http_url(item.get("gamerpower_url")) or "https://www.gamerpower.com/",
        })
        log.info(
            "GamerPower qualified %s: platform=%s, worth=%s, ends=%s",
            title, platform, original_price, end_value,
        )

    log.info(
        "GamerPower all-platform feed: HTTP %s, %s records received, %s active full games qualified; exclusions=%s",
        response.status_code, len(payload), len(discovered), json.dumps(rejection_counts, sort_keys=True),
    )
    return discovered, True


def fetch_gamerpower_gog_games(
    session: requests.Session,
    *,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Fetch active GOG full-game giveaways from GamerPower's documented GOG filter."""
    params = {
        "platform": "gog",
        "type": "game",
        "sort-by": "date",
    }
    headers = {
        "Accept": "application/json",
        "User-Agent": "Telegram-Free-Games-Notifier/1.0",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }
    response = None
    empty_result = False

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = session.get(
                GAMERPOWER_API_URL,
                params=params,
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code == 201:
                # GamerPower documents 201 as a successful empty result.
                empty_result = True
                response = None
                break
            if response.status_code == 429 or response.status_code >= 500:
                retry_after = response.headers.get("Retry-After", "")
                try:
                    wait = min(max(int(retry_after), 1), 60) if retry_after else min(2 ** attempt, 30)
                except ValueError:
                    wait = min(2 ** attempt, 30)
                if attempt == MAX_RETRIES:
                    response.raise_for_status()
                log.warning("GamerPower GOG returned HTTP %s; retrying in %ss", response.status_code, wait)
                time.sleep(wait)
                continue
            response.raise_for_status()
            break
        except requests.RequestException as exc:
            if attempt == MAX_RETRIES:
                log.exception("GamerPower GOG request failed after %s attempts", MAX_RETRIES)
                return [], False
            wait = min(2 ** attempt, 30)
            log.warning("GamerPower GOG request failed (%s); retrying in %ss", exc, wait)
            time.sleep(wait)

    if empty_result:
        log.info("GamerPower GOG: no active full-game giveaways (HTTP 201)")
        return [], True
    if response is None:
        log.warning("GamerPower GOG feed unavailable; GOG source coverage is partial")
        return [], False

    try:
        payload = response.json()
    except ValueError:
        log.exception("GamerPower GOG returned invalid JSON")
        return [], False
    if not isinstance(payload, list):
        log.error("GamerPower GOG returned unexpected payload type %s", type(payload).__name__)
        return [], False

    from datetime import timezone

    now = now or datetime.now(timezone.utc)
    discovered: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    for item in payload:
        if not isinstance(item, dict):
            continue
        if _normalised_text(item.get("type")) != "game":
            continue

        title = str(item.get("title") or "").strip()
        if not title:
            continue

        platform_labels = set(_normalised_text(item.get("platforms")).split())
        if "gog" not in platform_labels:
            log.info("GamerPower GOG skipped %s: returned platform list does not include GOG", title)
            continue

        end_value = item.get("end_date")
        end_at = _parse_offer_datetime(end_value, date_only_end=True)
        if end_at is None or end_at <= now:
            log.info("GamerPower GOG skipped %s: missing or expired end_date=%r", title, end_value)
            continue

        worth = item.get("worth")
        original_price = _parse_price_display(worth)
        if original_price <= 0:
            log.info("GamerPower GOG skipped %s: no positive worth=%r", title, worth)
            continue

        claim_url = valid_http_url(
            item.get("open_giveaway_url")
            or item.get("open_giveaway")
            or item.get("gamerpower_url")
        )
        if not claim_url:
            log.info("GamerPower GOG skipped %s: no valid claim URL", title)
            continue

        giveaway_id = str(item.get("id") or _normalised_text(title))
        published = str(item.get("published_date") or "").strip()
        stable_time = published or end_at.isoformat()
        stable_key = (giveaway_id, stable_time)
        if stable_key in seen:
            continue
        seen.add(stable_key)

        discovered.append({
            "title": title,
            "description": str(item.get("description") or ""),
            "platform": "GOG",
            "game_id": giveaway_id,
            "id": giveaway_id,
            "is_free": True,
            "original_price": original_price,
            "worth": original_price,
            "final_price": 0,
            "discount_price": 0,
            "start_date": published or None,
            "end_date": end_value,
            "game_url": claim_url,
            "image_url": valid_http_url(item.get("image") or item.get("thumbnail")),
            "type": "BASE_GAME",
            "offer_type": "BASE_GAME",
            "source": "GamerPower GOG full-game giveaway",
            "source_url": valid_http_url(item.get("gamerpower_url")) or "https://www.gamerpower.com/",
        })

    log.info(
        "GamerPower GOG: HTTP %s, %s records received, %s active full-game giveaways qualified",
        response.status_code, len(payload), len(discovered),
    )
    return discovered, True


class _StoveNode:
    """Minimal HTML node used to associate STOVE links with their listing cards."""

    def __init__(self, tag: str, attrs: list[tuple[str, str | None]], parent=None):
        self.tag = tag
        self.attrs = dict(attrs)
        self.parent = parent
        self.children: list[_StoveNode] = []
        self.parts: list[str] = []

    def text(self) -> str:
        values = list(self.parts)
        for child in self.children:
            child_text = child.text()
            if child_text:
                values.append(child_text)
        return " ".join(values)


def _stove_listing_candidates(page_html: str) -> list[dict[str, Any]]:
    """Parse candidate GAME cards that the STOVE price monitor labels as free."""
    from html.parser import HTMLParser

    class TreeParser(HTMLParser):
        VOID_TAGS = {
            "area", "base", "br", "col", "embed", "hr", "img", "input",
            "link", "meta", "param", "source", "track", "wbr",
        }

        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.root = _StoveNode("root", [])
            self.stack = [self.root]
            self.nodes: list[_StoveNode] = []

        def handle_starttag(self, tag, attrs):
            parent = self.stack[-1]
            node = _StoveNode(tag, attrs, parent)
            parent.children.append(node)
            self.nodes.append(node)
            if tag not in self.VOID_TAGS:
                self.stack.append(node)

        def handle_startendtag(self, tag, attrs):
            parent = self.stack[-1]
            node = _StoveNode(tag, attrs, parent)
            parent.children.append(node)
            self.nodes.append(node)

        def handle_endtag(self, tag):
            for index in range(len(self.stack) - 1, 0, -1):
                if self.stack[index].tag == tag:
                    del self.stack[index:]
                    break

        def handle_data(self, data):
            self.stack[-1].parts.append(data)

    parser = TreeParser()
    parser.feed(page_html)
    candidates: dict[str, dict[str, Any]] = {}

    for node in parser.nodes:
        if node.tag != "a":
            continue
        href = str(node.attrs.get("href") or "")
        parsed = urlparse(href)
        if parsed.netloc.casefold() not in {"store.onstove.com", "www.store.onstove.com"}:
            continue
        id_match = re.search(r"/games/(\d+)(?:[/?#]|$)", parsed.path, re.I)
        if not id_match:
            continue
        product_id = id_match.group(1)
        title = re.sub(r"\s+", " ", node.text()).strip()
        if not title:
            continue

        card_text = ""
        ancestor = node.parent
        depth = 0
        while ancestor is not None and depth < 8:
            candidate_text = re.sub(r"\s+", " ", ancestor.text()).strip()
            marker_match = re.search(r"\b(GAME|DEMO|DLC)\b", candidate_text, re.I)
            has_free_marker = (
                "무료" in candidate_text
                or bool(re.search(r"100\s*%\s*OFF|100\s*%\s*할인", candidate_text, re.I))
            )
            if marker_match and has_free_marker:
                card_text = candidate_text
                break
            ancestor = ancestor.parent
            depth += 1

        if not card_text:
            continue
        type_match = re.search(r"\b(GAME|DEMO|DLC)\b", card_text, re.I)
        if not type_match or type_match.group(1).upper() != "GAME":
            continue
        if not (
            "무료" in card_text
            or re.search(r"100\s*%\s*OFF|100\s*%\s*할인", card_text, re.I)
        ):
            continue

        # The listing card normally contains the regular price alongside "무료".
        # Never invent an MSRP: the final store verification still needs a
        # positive regular price before the game can qualify.
        price_values = [
            int(value.replace(",", ""))
            for value in re.findall(r"₩\s*([\d,]+)", card_text)
            if value.replace(",", "").isdigit()
        ]
        if not price_values:
            price_values = [
                int(value.replace(",", ""))
                for value in re.findall(r"([\d,]+)\s*원", card_text)
                if value.replace(",", "").isdigit()
            ]
        original_price = max(price_values, default=0)
        if original_price <= 0:
            continue

        candidates[product_id] = {
            "product_id": product_id,
            "title": title,
            "original_price": original_price,
            "discovery_text": card_text,
            "discovery_url": href,
        }

    return list(candidates.values())


def _stove_page_title_and_metadata(page_html: str) -> tuple[str, str | None, str | None]:
    """Read the official product title, image, and any published offer expiry."""
    from html.parser import HTMLParser

    class MetaParser(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.title_parts: list[str] = []
            self.in_title = False
            self.meta: dict[str, str] = {}

        def handle_starttag(self, tag, attrs):
            data = dict(attrs)
            if tag == "title":
                self.in_title = True
            if tag == "meta":
                key = str(data.get("property") or data.get("name") or "").casefold()
                value = str(data.get("content") or "").strip()
                if key and value:
                    self.meta[key] = value

        def handle_endtag(self, tag):
            if tag == "title":
                self.in_title = False

        def handle_data(self, data):
            if self.in_title:
                self.title_parts.append(data)

    parser = MetaParser()
    parser.feed(page_html)
    title = re.sub(r"\s+", " ", " ".join(parser.title_parts)).strip()
    image = parser.meta.get("og:image") or parser.meta.get("twitter:image")
    expiry = None

    # STOVE's server-rendered document may include offer dates as JSON props.
    # Try known field names, but do not guess a duration when no end date exists.
    expiry_fields = (
        "discountEndDate", "discountEndAt", "saleEndDate", "saleEndAt",
        "promotionEndDate", "offerEndDate", "validUntil", "endDate",
    )
    for field in expiry_fields:
        pattern = rf"""["']{re.escape(field)}["']\s*:\s*["']([^"']+)["']"""
        match = re.search(pattern, page_html, re.I)
        if match:
            expiry = match.group(1).strip()
            break
    return title, valid_http_url(image), expiry


def fetch_stove_games(
    session: requests.Session,
    *,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Discover current STOVE freebies from its price monitor, verify on the official store."""
    discovery_urls = (
        # Bounded recent/low-price/price-change indexes; direct watches are
        # checked separately and are not dependent on these candidate lists.
        "https://stove.weava.kr/index.php?release_range=today_yesterday&sort=new",
        "https://stove.weava.kr/index.php?filter_applied=1&sort=new",
        "https://stove.weava.kr/index.php?sort=price_asc&page=1",
        "https://stove.weava.kr/index.php?sort=price_asc&page=2",
        "https://stove.weava.kr/price_changes.php?kind=down&range=30&view=board",
        "https://stove.weava.kr/price_changes.php?kind=new&range=30&view=board&page=1",
        "https://stove.weava.kr/price_changes.php?kind=base&range=30&sort=gap&type=game",
    )
    headers = {
        "Accept": "text/html,application/xhtml+xml",
        "User-Agent": "Mozilla/5.0 (compatible; Telegram-Free-Games-Notifier/1.0)",
        "Cache-Control": "no-cache",
    }
    candidates: dict[str, dict[str, Any]] = {}
    all_complete = True

    for source_url in discovery_urls:
        try:
            response = session.get(source_url, headers=headers, timeout=STORE_PAGE_TIMEOUT)
            response.raise_for_status()
            page_candidates = _stove_listing_candidates(response.text)
            for candidate in page_candidates:
                candidates.setdefault(candidate["product_id"], candidate)
            log.info(
                "STOVE discovery %s: %s free GAME candidates",
                urlparse(source_url).path, len(page_candidates),
            )
        except (requests.RequestException, ValueError) as exc:
            all_complete = False
            log.warning("STOVE discovery page failed (%s): %s", source_url, exc)

    from datetime import datetime, timezone

    run_now = now or datetime.now(timezone.utc)
    all_candidate_count = len(candidates)
    if all_candidate_count > MAX_STOVE_CANDIDATE_CHECKS:
        all_complete = False
        log.warning(
            "STOVE candidate verification capped at %s of %s discovered products; remaining products will be rechecked on later scans",
            MAX_STOVE_CANDIDATE_CHECKS, all_candidate_count,
        )
    candidate_batch = list(candidates.values())[:MAX_STOVE_CANDIDATE_CHECKS]
    verified: list[dict[str, Any]] = []
    for candidate in candidate_batch:
        product_id = candidate["product_id"]
        store_url = f"https://store.onstove.com/en/games/{product_id}"
        try:
            response = session.get(store_url, headers=headers, timeout=STORE_PAGE_TIMEOUT)
            response.raise_for_status()
        except requests.RequestException as exc:
            all_complete = False
            log.warning("STOVE official product check failed for %s (%s): %s", product_id, candidate["title"], exc)
            continue

        official_title, image_url, end_value = _stove_page_title_and_metadata(response.text)
        title_evidence = official_title.casefold()
        is_verified_free = bool(
            re.search(r"100\s*%\s*off|100\s*%\s*할인", title_evidence)
            or re.search(r"100\s*%\s*off|100\s*%\s*할인", response.text[:12000], re.I)
        )
        if not is_verified_free:
            log.info(
                "STOVE skipped %s: official product page does not confirm 100%% off (title=%r)",
                candidate["title"], official_title,
            )
            continue

        # Do not treat a permanent zero-price game as a promotion: STOVE
        # candidate cards must have a positive former/base price as well.
        original_price = float(candidate["original_price"])
        if original_price <= 0:
            log.info("STOVE skipped %s: no positive regular price", candidate["title"])
            continue

        end_at = _parse_offer_datetime(end_value, date_only_end=True) if end_value else None
        if end_value and (end_at is None or end_at <= run_now):
            log.info("STOVE skipped %s: official offer expiry is invalid or expired (%r)", candidate["title"], end_value)
            continue

        # Some STOVE releases have a verified 100%-off price but no published
        # expiry in the public product document. Keep those eligible without
        # inventing an expiry; the next store scan will catch when the offer ends.
        verified.append({
            "title": candidate["title"],
            "description": "",
            "platform": "STOVE (PC)",
            "game_id": product_id,
            "id": product_id,
            "is_free": True,
            "original_price": original_price,
            "final_price": 0,
            "discount_price": 0,
            "discount_percent": 100,
            "currency": "KRW",
            "start_date": None,
            "end_date": end_value,
            "game_url": store_url,
            "image_url": image_url,
            "type": "BASE_GAME",
            "offer_type": "BASE_GAME",
            "source": "STOVE official product page verified 100% off",
            "source_url": candidate["discovery_url"],
        })
        log.info(
            "STOVE qualified %s: product=%s, base_price_KRW=%s, expiry=%s",
            candidate["title"], product_id, original_price, end_value or "not published",
        )

    log.info(
        "STOVE feed: %s free GAME candidates, %s official 100%%-off products verified, complete=%s",
        len(candidates), len(verified), all_complete,
    )
    return verified, all_complete


def fetch_gamerpower_mobile_games(
    session: requests.Session,
    *,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Fetch active Android/iOS full-game giveaways and report feed health."""
    run_now = now or datetime.now(timezone.utc)
    discovered: list[dict[str, Any]] = []
    all_complete = True
    by_giveaway: dict[tuple[str, str], dict[str, Any]] = {}

    for requested_platform in ("android", "ios"):
        params = {
            "platform": requested_platform,
            "type": "game",
            "sort-by": "date",
        }
        response = None
        empty_result = False

        for attempt in range(1, MAX_RETRIES + 1):
            try:
                response = session.get(
                    GAMERPOWER_API_URL,
                    params=params,
                    headers={
                        "Accept": "application/json",
                        "User-Agent": "Telegram-Free-Games-Notifier/1.0",
                        "Cache-Control": "no-cache",
                    },
                    timeout=REQUEST_TIMEOUT,
                )
                if response.status_code == 201:
                    # GamerPower explicitly uses 201 when no active giveaways match.
                    empty_result = True
                    response = None
                    break
                if response.status_code == 429 or response.status_code >= 500:
                    retry_after = response.headers.get("Retry-After", "")
                    try:
                        wait = min(max(int(retry_after), 1), 60) if retry_after else min(2 ** attempt, 30)
                    except ValueError:
                        wait = min(2 ** attempt, 30)
                    if attempt == MAX_RETRIES:
                        response.raise_for_status()
                    log.warning(
                        "GamerPower %s returned HTTP %s; retrying in %ss",
                        requested_platform, response.status_code, wait,
                    )
                    time.sleep(wait)
                    continue
                response.raise_for_status()
                break
            except requests.RequestException as exc:
                if attempt == MAX_RETRIES:
                    response = None
                    all_complete = False
                    log.exception(
                        "GamerPower %s request failed after %s attempts",
                        requested_platform, MAX_RETRIES,
                    )
                    break
                wait = min(2 ** attempt, 30)
                log.warning(
                    "GamerPower %s request failed (%s); retrying in %ss",
                    requested_platform, exc, wait,
                )
                time.sleep(wait)

        if empty_result:
            log.info("GamerPower %s: no active full-game giveaways (HTTP 201)", requested_platform)
            continue
        if response is None:
            all_complete = False
            log.warning("GamerPower %s feed unavailable; mobile source coverage is partial", requested_platform)
            continue

        try:
            payload = response.json()
        except ValueError:
            all_complete = False
            log.exception("GamerPower %s returned invalid JSON", requested_platform)
            continue
        if not isinstance(payload, list):
            all_complete = False
            log.error(
                "GamerPower %s returned unexpected payload type %s",
                requested_platform, type(payload).__name__,
            )
            continue

        matched = 0
        for item in payload:
            if not isinstance(item, dict) or _normalised_text(item.get("type")) != "game":
                continue

            title = str(item.get("title") or "").strip()
            if not title:
                continue

            platform_labels = _normalised_text(item.get("platforms"))
            available_platforms = [
                label for label in ("android", "ios")
                if label in platform_labels.split()
            ]
            if requested_platform not in available_platforms:
                continue

            end_value = item.get("end_date")
            end_at = _parse_offer_datetime(end_value, date_only_end=True)
            if end_at is None or end_at <= run_now:
                log.info(
                    "GamerPower skipped %s: missing or expired end_date=%r",
                    title, end_value,
                )
                continue

            worth = item.get("worth")
            normal_price = _parse_price_display(worth)
            if normal_price <= 0:
                log.info("GamerPower skipped %s: no positive worth=%r", title, worth)
                continue

            claim_url = valid_http_url(
                item.get("open_giveaway_url")
                or item.get("open_giveaway")
                or item.get("gamerpower_url")
            )
            if not claim_url:
                log.info("GamerPower skipped %s: no valid claim URL", title)
                continue

            giveaway_id = str(item.get("id") or _normalised_text(title))
            published = str(item.get("published_date") or "").strip()
            stable_time = published or end_at.isoformat()
            stable_id = (giveaway_id, stable_time)

            platform_label = ", ".join(label.title() for label in available_platforms)
            details = " ".join((
                title,
                str(item.get("description") or ""),
                str(item.get("instructions") or ""),
                str(item.get("gamerpower_url") or ""),
            ))
            if "epic" in _normalised_text(details):
                display_platform = f"Epic ({platform_label})"
            else:
                display_platform = platform_label

            existing = by_giveaway.get(stable_id)
            if existing:
                # The same GamerPower record can be returned for both Android
                # and iOS filters. Preserve the union instead of posting it twice.
                labels = [x.strip() for x in str(existing.get("platform") or "").split(",")]
                labels.extend(x.strip() for x in display_platform.split(","))
                existing["platform"] = ", ".join(dict.fromkeys(x for x in labels if x))
                continue

            game = {
                "title": title,
                "description": str(item.get("description") or ""),
                "platform": display_platform,
                "game_id": giveaway_id,
                "id": giveaway_id,
                "is_free": True,
                "original_price": normal_price,
                "worth": worth,
                "final_price": 0,
                "discount_price": 0,
                "start_date": published or None,
                "end_date": end_value,
                "game_url": claim_url,
                "image_url": valid_http_url(item.get("image") or item.get("thumbnail")),
                "type": "BASE_GAME",
                "offer_type": "BASE_GAME",
                "source": "GamerPower mobile full-game giveaway",
                "source_url": "https://www.gamerpower.com/",
            }
            by_giveaway[stable_id] = game
            matched += 1

        log.info(
            "GamerPower %s: HTTP %s, %s records received, %s active full-game giveaways qualified",
            requested_platform, response.status_code, len(payload), matched,
        )

    discovered.extend(by_giveaway.values())
    return discovered, all_complete


MOBILE_EPIC_API_URL = "https://egs-platform-service.store.epicgames.com/api/v2/public/discover/home"


def _mobile_price_amount(value: Any) -> float:
    """Normalize Epic mobile price values (usually integer minor units)."""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return 0.0
    # Epic storefront payloads normally express prices as cents.
    return amount / 100 if amount > 100 else amount

def _parse_price_display(value: Any) -> float:
    """Parse a scalar currency/number without silently treating invalid values as zero."""
    if value is None or isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, dict):
        for key in ("amount", "decimalPrice", "value", "formatted"):
            if key in value:
                parsed = _parse_price_display(value[key])
                if parsed != 0:
                    return parsed
        return 0.0

    raw = str(value).strip()
    if not raw:
        return 0.0
    raw = raw.replace("\u00a0", " ").replace("−", "-")
    raw = re.sub(r"(?i)^(?:usd|eur|gbp|inr|cad|aud)\s*", "", raw)
    raw = re.sub(r"(?i)\s*(?:usd|eur|gbp|inr|cad|aud)$", "", raw)
    raw = raw.replace("$", "").replace("€", "").replace("£", "").replace("₹", "").strip()
    if not re.fullmatch(r"-?\d[\d., ]*", raw):
        return 0.0
    raw = raw.replace(" ", "")
    if "," in raw and "." in raw:
        if raw.rfind(",") > raw.rfind("."):
            raw = raw.replace(".", "").replace(",", ".")
        else:
            raw = raw.replace(",", "")
    elif "," in raw:
        tail = raw.rsplit(",", 1)[-1]
        raw = raw.replace(",", ".") if len(tail) in (1, 2) else raw.replace(",", "")
    try:
        return float(raw)
    except ValueError:
        return 0.0



def _itch_downloadable_builds(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Return downloadable native builds; HTML5/browser packages are not downloads."""
    downloads = data.get("downloads") or data.get("download") or []
    if isinstance(downloads, dict):
        downloads = downloads.get("files") or downloads.get("downloads") or []
    if not isinstance(downloads, list):
        return []

    usable: list[dict[str, Any]] = []
    for entry in downloads:
        if not isinstance(entry, dict):
            continue
        entry_type = _normalised_text(entry.get("type") or entry.get("platform") or "")
        filename = str(entry.get("filename") or entry.get("name") or entry.get("file_name") or "").strip()
        url = str(entry.get("url") or entry.get("download_url") or "").strip()
        if entry_type in {"html", "html5", "browser", "web", "play in browser"}:
            continue
        if re.search(r"(?i)\.(?:html?|wasm|zip\.html)$", filename):
            continue
        if not filename and not url:
            continue
        usable.append(entry)
    return usable


def _itch_has_downloadable_build(data: dict[str, Any]) -> bool:
    """Require a native platform or an identifiable downloadable file."""
    native_platforms = {"windows", "osx", "mac", "macos", "linux", "android"}
    browser_platforms = {"html", "html5", "browser", "web"}
    raw_platforms = data.get("platforms")
    reported_platforms: set[str] = set()
    if isinstance(raw_platforms, dict):
        reported_platforms = {
            _normalised_text(key)
            for key, enabled_value in raw_platforms.items()
            if enabled_value not in (False, None, 0, "", "no")
        }
    elif isinstance(raw_platforms, (list, tuple, set)):
        reported_platforms = {_normalised_text(value) for value in raw_platforms}
    elif isinstance(raw_platforms, str):
        reported_platforms = {_normalised_text(value) for value in re.split(r"[,;/|]", raw_platforms)}

    # Also understand itch's p_windows/p_osx/p_linux/p_android/p_html flags.
    for key in ("windows", "osx", "linux", "android", "html"):
        flag = data.get(f"p_{key}")
        if flag not in (False, None, 0, "", "no"):
            reported_platforms.add(key)

    native_reported = any(
        platform in native_platforms
        or any(platform.startswith(native + " ") for native in native_platforms)
        for platform in reported_platforms
    )
    if reported_platforms and not native_reported:
        if reported_platforms.intersection(browser_platforms):
            return False
        # A known but unsupported platform is not proof of a downloadable PC/mobile build.
        return False
    if native_reported:
        # itch.io's native platform flags (Windows/Linux/macOS/Android) are
        # authoritative even when data.json omits a separate downloads array.
        return True

    builds = _itch_downloadable_builds(data)
    if builds:
        return True

    # Some itch.io detail responses expose package files rather than downloads.
    for package in data.get("packages") or []:
        if not isinstance(package, dict):
            continue
        files = package.get("files") or []
        for file in files:
            if not isinstance(file, dict):
                continue
            filename = str(file.get("filename") or file.get("name") or "").strip()
            try:
                size = int(file.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            if filename and size > 0 and not re.search(r"(?i)\.(?:html?|wasm)$", filename):
                return True
    return False


def _parse_itch_price(value: Any) -> float | None:
    """Parse itch.io's documented formatted price string; None means unavailable/invalid."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        # Numeric zero/non-zero can be compared without guessing minor-unit scale.
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    # itch.io /data.json uses formatted currency strings such as "$0.60".
    # Reject labels and unlabelled descriptive text; missing data must not
    # silently become zero.
    if not re.fullmatch(
        r"(?i)\s*(?:(?:USD|EUR|GBP|INR|CAD|AUD)\s*)?(?:[$€£₹]\s*)?-?\d[\d.,]*(?:\s*(?:USD|EUR|GBP|INR|CAD|AUD))?\s*",
        raw,
    ):
        return None
    return _parse_price_display(raw)


def _itch_offer_price_check(data: dict[str, Any]) -> tuple[bool, str, float | None, float | None]:
    """Require a 100% sale, an explicitly reported $0 live price and positive MSRP."""
    sale = data.get("sale")
    if not isinstance(sale, dict):
        return False, "not_on_sale", None, None
    try:
        rate = float(sale.get("rate"))
    except (TypeError, ValueError):
        return False, "missing_sale_rate", None, None
    if rate != 100:
        return False, "discount_not_100_percent", None, None

    current = _parse_itch_price(data.get("price"))
    original = _parse_itch_price(data.get("original_price"))
    if current is None:
        return False, "missing_or_invalid_live_price", current, original
    if current != 0:
        return False, "live_price_not_zero", current, original
    if original is None or original <= 0:
        return False, "missing_positive_original_price", current, original
    return True, "eligible", current, original



def _epic_mobile_active_claim(
    purchases: Any,
    now=None,
) -> tuple[int, dict[str, Any], Any] | None:
    """Pick the active zero-price Claim state and its explicit/derived expiry."""
    from datetime import datetime, timezone

    if not isinstance(purchases, list):
        return None
    now_at = now or datetime.now(timezone.utc)
    candidates: list[tuple[int, dict[str, Any]]] = []
    for index, purchase in enumerate(purchases):
        if not isinstance(purchase, dict) or purchase.get("purchaseType") != "Claim":
            continue
        price = purchase.get("price") or {}
        raw_price = price.get("decimalPrice") if isinstance(price, dict) else None
        try:
            is_zero = float(raw_price) == 0
        except (TypeError, ValueError):
            # Do not infer zero from absent/unparseable price data.
            is_zero = False
        effective = _parse_offer_datetime(purchase.get("purchaseStateEffectiveDate"))
        if is_zero and effective is not None and effective <= now_at:
            candidates.append((index, purchase))

    for index, claim in reversed(candidates):
        discount = claim.get("discount") or {}
        end_value = discount.get("discountEndDate") if isinstance(discount, dict) else None
        if not end_value:
            following = [
                _parse_offer_datetime(purchase.get("purchaseStateEffectiveDate"))
                for purchase in purchases[index + 1:]
                if isinstance(purchase, dict)
            ]
            future = [date for date in following if date is not None and date > now_at]
            if future:
                end_value = min(future).isoformat().replace("+00:00", "Z")
        end_at = _parse_offer_datetime(end_value, date_only_end=True)
        if end_at is not None and end_at > now_at:
            return index, claim, end_value
    return None


EPIC_MOBILE_PRODUCT_API_URL = "https://egs-platform-service.store.epicgames.com/api/v2/public/product"


def fetch_epic_mobile_product(
    session: requests.Session,
    slug: str,
    platform: str,
) -> dict[str, Any] | None:
    """Fetch a direct Epic mobile product record as a fallback to the homepage module."""
    params = {
        "country": os.getenv("EPIC_COUNTRY", "IN"),
        "locale": os.getenv("EPIC_LOCALE", "en-IN"),
        "platform": platform,
        "slug": slug,
        "store": "EGS",
        "cb": int(time.time() * 1000),
    }
    headers = {
        "Accept": "application/json",
        "Cache-Control": "no-cache",
        "User-Agent": "UEGameRequest/1.0 epicgames",
    }
    try:
        response = session.get(
            EPIC_MOBILE_PRODUCT_API_URL, params=params, headers=headers, timeout=REQUEST_TIMEOUT
        )
        response.raise_for_status()
        payload = response.json()
    except requests.RequestException as exc:
        log.debug("Epic mobile direct product endpoint unavailable (%s); try catalog fallback", exc)
        return _fetch_epic_mobile_catalog_product(session, slug, platform, params, headers)
    except ValueError:
        log.debug("Epic mobile direct product endpoint returned invalid JSON; try catalog fallback")
        return _fetch_epic_mobile_catalog_product(session, slug, platform, params, headers)

    if not isinstance(payload, dict):
        return _fetch_epic_mobile_catalog_product(session, slug, platform, params, headers)
    data = payload.get("data")
    if isinstance(data, dict):
        product = data.get("product") if isinstance(data.get("product"), dict) else data
        return product if product else _fetch_epic_mobile_catalog_product(session, slug, platform, params, headers)
    if isinstance(data, list):
        product = next((entry for entry in data if isinstance(entry, dict)), None)
        return product or _fetch_epic_mobile_catalog_product(session, slug, platform, params, headers)
    product = payload.get("product")
    return product if isinstance(product, dict) else _fetch_epic_mobile_catalog_product(session, slug, platform, params, headers)


def _fetch_epic_mobile_catalog_product(
    session: requests.Session,
    slug: str,
    platform: str,
    base_params: dict[str, Any],
    headers: dict[str, str],
) -> dict[str, Any] | None:
    """Resolve mobile SKU metadata through Epic's catalog item API."""
    url = "https://catalog-public-service-prod06.ol.epicgames.com/catalog/api/shared/namespace/{namespace}/offers/{offer_id}".format(
        namespace="egstore", offer_id=slug
    )
    params = {
        "country": base_params["country"],
        "locale": base_params["locale"],
        "platform": platform,
    }
    try:
        response = session.get(url, params=params, headers=headers, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        log.debug("Epic mobile catalog fallback unavailable for %s (%s)", slug, exc)
        return None
    if not isinstance(payload, dict):
        return None
    # Return an explicit product wrapper where supplied; otherwise allow the
    # caller to inspect the purchase/content fields on the catalog item itself.
    for key in ("product", "item", "content"):
        candidate = payload.get(key)
        if isinstance(candidate, dict):
            return candidate
    return payload



def fetch_epic_mobile_platform(
    session: requests.Session,
    platform: str,
    now=None,
) -> list[dict[str, Any]]:
    """Discover Epic mobile free games from the home module and known direct SKUs."""
    from datetime import datetime, timezone

    now_at = now or datetime.now(timezone.utc)
    params = {
        # Keep the accepted mobile page size; count=30 returns HTTP 400.
        "count": 10,
        "country": os.getenv("EPIC_COUNTRY", "IN"),
        "locale": os.getenv("EPIC_LOCALE", "en-IN"),
        "platform": platform,
        "start": 0,
        "store": "EGS",
        "cb": int(time.time() * 1000),
    }
    headers = {
        "Accept": "application/json",
        "Accept-Language": "en-US,en;q=0.9",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "User-Agent": "UEGameRequest/1.0 epicgames",
    }

    payload: dict[str, Any] | None = None
    last_error: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = session.get(MOBILE_EPIC_API_URL, params=params, headers=headers, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            candidate = response.json()
            if not isinstance(candidate, dict) or not isinstance(candidate.get("data"), list):
                raise RuntimeError(f"Epic {platform} mobile response has no data array")
            payload = candidate
            break
        except (requests.RequestException, ValueError, RuntimeError) as exc:
            last_error = exc
            if attempt == MAX_RETRIES:
                break
            wait = min(2 ** attempt, 30)
            log.warning("Epic %s mobile request failed (%s); retrying in %ss", platform, exc, wait)
            time.sleep(wait)
    if payload is None:
        raise RuntimeError(f"Could not fetch Epic {platform} mobile offers after {MAX_RETRIES} attempts: {last_error}")

    sections = payload["data"]
    log.info("Epic %s mobile API response: %s sections (%s bytes decoded)", platform, len(sections), len(response.content))

    offers_by_slug: dict[str, dict[str, Any]] = {}
    for section in sections:
        if not isinstance(section, dict) or section.get("type") != "freeGame":
            continue
        for offer in section.get("offers") or []:
            if not isinstance(offer, dict):
                continue
            content = offer.get("content") or {}
            if not isinstance(content, dict):
                continue
            mapping = content.get("mapping") or {}
            slug = str(mapping.get("slug") or content.get("productSlug") or "").strip()
            if slug:
                offers_by_slug.setdefault(slug, offer)

    # Epic's homepage module may omit an active giveaway from one regional
    # response even while the product detail page exposes its free Claim state.
    # These fallbacks are discovered here and are still verified against the
    # live Epic purchase states before being accepted.
    fallback_slugs = {
        # Android SKU only. Bread & Fred is a Windows PC promotion and is
        # discovered through Epic's official PC freeGamesPromotions endpoint.
        "a-tiny-sticker-tale-android-7c58b7",
    }
    for slug in fallback_slugs:
        if slug in offers_by_slug:
            continue
        try:
            product = fetch_epic_mobile_product(session, slug, platform)
        except Exception as exc:
            log.warning("Epic %s mobile direct product lookup failed for %s: %s", platform, slug, exc)
            continue
        if not product:
            continue
        content = product.get("content") if isinstance(product.get("content"), dict) else product
        mapping = content.get("mapping") or {}
        actual_slug = str(mapping.get("slug") or content.get("productSlug") or slug).strip()
        offers_by_slug.setdefault(actual_slug, {"content": content, "offerId": content.get("catalogItemId")})

    normalized: list[dict[str, Any]] = []
    for slug, offer in offers_by_slug.items():
        content = offer.get("content") or {}
        if not isinstance(content, dict):
            continue
        title = str(content.get("title") or "Unknown").strip()
        purchases = content.get("purchase") or []
        active_claim = _epic_mobile_active_claim(purchases, now=now_at)
        if active_claim is None:
            log.info("Epic %s mobile skipped %s: no active zero-price Claim with valid future expiry", platform, title)
            continue

        claim_index, claim, end_value = active_claim
        discount = claim.get("discount") or {}
        original_display = discount.get("originalPriceDisplay")
        original_price = _parse_price_display(original_display)
        if original_price <= 0:
            original_price = _parse_price_display(claim.get("priceDisplay"))
        if original_price <= 0:
            log.info(
                "Epic %s mobile skipped %s: no positive normal price in active Claim",
                platform, title,
            )
            continue

        media = content.get("media") or {}
        image_data = media.get("card16x9") or media.get("coverImage") or {}
        image_url = image_data.get("imageSrc") if isinstance(image_data, dict) else None
        identifier = (
            content.get("catalogItemId") or offer.get("offerId")
            or content.get("id") or content.get("productId") or slug
        )
        normalized.append({
            "title": title,
            "description": str(content.get("description") or content.get("shortDescription") or ""),
            "platform": f"Epic ({platform.title()})",
            "game_id": str(identifier),
            "id": str(identifier),
            "is_free": True,
            "original_price": original_price,
            "final_price": 0,
            "discount_price": 0,
            "start_date": claim.get("purchaseStateEffectiveDate"),
            "end_date": end_value,
            "game_url": f"https://store.epicgames.com/en-US/p/{slug}",
            "image_url": valid_http_url(image_url),
            "type": "BASE_GAME",
            "offer_type": "BASE_GAME",
            "source": "Epic mobile storefront",
        })
        log.info(
            "Epic %s mobile qualified %s: original=%s, ends=%s",
            platform, title, original_price, end_value,
        )

    log.info("Epic %s mobile: %s currently active paid-game offer(s) qualified", platform, len(normalized))
    return normalized


def fetch_epic_mobile_games(session: requests.Session, now=None) -> tuple[list[dict[str, Any]], bool]:
    """Fetch Android and iOS independently; report partial mobile coverage."""
    games: list[dict[str, Any]] = []
    seen: set[str] = set()
    complete = True
    for platform in ("android", "ios"):
        try:
            platform_games = fetch_epic_mobile_platform(session, platform, now=now)
        except Exception:
            complete = False
            log.exception("Epic %s mobile feed could not be fetched; mobile coverage is PARTIAL", platform)
            continue

        log.info("Epic %s mobile feed found %s qualifying giveaways", platform, len(platform_games))
        for game in platform_games:
            key = game_key(game)
            if key in seen:
                continue
            seen.add(key)
            games.append(game)
    return games, complete


def merge_platform_labels(existing: Any, incoming: Any) -> str:
    """Combine duplicate platform labels without repeating the same storefront."""
    combined = " ".join((str(existing or ""), str(incoming or "")))
    normalized = _normalised_text(combined)
    tokens = set(normalized.split())
    mobile_platforms = [
        label for label in ("Android", "iOS")
        if label.casefold() in tokens
    ]
    if mobile_platforms:
        if "epic" in tokens:
            return f"Epic ({', '.join(mobile_platforms)})"
        return ", ".join(mobile_platforms)

    left_family = _platform_family(existing)
    right_family = _platform_family(incoming)
    if left_family and left_family == right_family:
        canonical = {
            "epic": "Epic",
            "steam": "Steam",
            "gog": "GOG",
            "stove": "STOVE",
            "playstation": "PlayStation",
            "xbox": "Xbox",
            "switch": "Nintendo Switch",
            "itch.io": "itch.io",
            "prime-gaming": "Prime Gaming",
            "ubisoft": "Ubisoft Connect",
            "battlenet": "Battle.net",
            "ea": "EA app",
            "drm-free": "DRM-Free",
            "pc": "PC",
        }.get(left_family)
        if canonical:
            if "pc" in tokens and left_family in {"epic", "steam", "gog", "stove"}:
                return f"{canonical} (PC)"
            return canonical

    values = []
    for value in (str(existing or "").strip(), str(incoming or "").strip()):
        if value and value not in values:
            values.append(value)
    return ", ".join(values)



ITCH_SALE_FEED_URL = "https://itch.io/games/newest/on-sale"


def _itch_sale_candidate_url(raw_url: Any) -> str | None:
    url = valid_http_url(raw_url)
    if not url:
        return None
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc.endswith("itch.io"):
        return None
    if parsed.netloc in {"itch.io", "www.itch.io"}:
        return None
    return url.rstrip("/")


def _fetch_itch_sale_page(session: requests.Session, page: int) -> tuple[list[dict[str, Any]], bool]:
    params = {"page": page, "format": "json"}
    headers = {
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (compatible; IntenseGamingFreeGameNotifier/1.0)",
        "Cache-Control": "no-cache",
    }
    response = session.get(ITCH_SALE_FEED_URL, params=params, headers=headers, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("content"), str):
        raise RuntimeError(f"itch.io on-sale page {page} returned an unexpected JSON response")
    from html.parser import HTMLParser

    class ItchSaleHTMLParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.candidates: list[dict[str, Any]] = []
            self.current: dict[str, Any] | None = None
            self.cell_depth = 0
            self.capture_title = False
            self.title_parts: list[str] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            attr = {key: value for key, value in attrs}
            classes = set((attr.get("class") or "").split())

            if self.current is None and tag == "div" and "game_cell" in classes and attr.get("data-game_id"):
                self.current = {
                    "itch_id": str(attr.get("data-game_id") or ""),
                    "title_hint": "",
                    "page_url": None,
                    "image_url": None,
                }
                self.cell_depth = 1
                self.title_parts = []
                self.capture_title = False
                return

            if self.current is None:
                return

            if tag == "div":
                self.cell_depth += 1

            if tag == "a" and "title" in classes and "game_link" in classes:
                self.current["page_url"] = _itch_sale_candidate_url(attr.get("href"))
                self.capture_title = True
                self.title_parts = []

            if tag == "img" and self.current.get("image_url") is None:
                self.current["image_url"] = valid_http_url(attr.get("data-lazy_src") or attr.get("src"))

        def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            self.handle_starttag(tag, attrs)
            self.handle_endtag(tag)

        def handle_data(self, data: str) -> None:
            if self.current is not None and self.capture_title:
                self.title_parts.append(data)

        def handle_endtag(self, tag: str) -> None:
            if self.current is None:
                return

            if tag == "a" and self.capture_title:
                self.current["title_hint"] = " ".join(" ".join(self.title_parts).split())
                self.capture_title = False

            if tag == "div":
                self.cell_depth -= 1
                if self.cell_depth <= 0:
                    if self.current.get("page_url") and self.current.get("title_hint"):
                        self.candidates.append(self.current)
                    self.current = None
                    self.cell_depth = 0
                    self.capture_title = False
    parser = ItchSaleHTMLParser()
    parser.feed(payload["content"])
    candidates = parser.candidates
    try:
        total_items = int(payload.get("num_items") or 0)
    except (TypeError, ValueError):
        total_items = 0
    return candidates, total_items > 0


def fetch_itchio_games(
    session: requests.Session,
    priority_titles: list[str] | tuple[str, ...] = (),
    *,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Discover itch.io freebies, prioritizing titles surfaced by the broad giveaway feed."""

    now_at = now or datetime.now(timezone.utc)
    games: list[dict[str, Any]] = []
    seen_pages: set[tuple[str, ...]] = set()
    candidates_by_url: dict[str, dict[str, Any]] = {}
    scan_complete = False
    max_pages = 5
    max_game_verifications = 60
    headers = {
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (compatible; IntenseGamingFreeGameNotifier/1.0)",
        "Accept-Language": "en-US,en;q=0.9",
    }

    for page in range(1, max_pages + 1):
        try:
            candidates, has_more = _fetch_itch_sale_page(session, page)
        except Exception:
            log.exception("itch.io active-sales page %s failed", page)
            return games, False
        log.info("itch.io active-sales page %s: %s candidates", page, len(candidates))
        fingerprint = tuple(candidate["page_url"] for candidate in candidates)
        if not candidates:
            scan_complete = True
            break
        if fingerprint in seen_pages:
            log.error("itch.io page %s repeated an earlier result page; stopping incomplete", page)
            break
        seen_pages.add(fingerprint)
        for candidate in candidates:
            candidates_by_url.setdefault(candidate["page_url"], candidate)
        if not has_more:
            scan_complete = True
            break

    requested_titles = ("night maniac 3", "the origin of steven", "night maniac")
    priority_title_order = {
        _normalised_text(_canonical_game_title(title)): index
        for index, title in enumerate(priority_titles)
        if _normalised_text(_canonical_game_title(title))
    }
    candidate_list = list(candidates_by_url.values())

    def candidate_priority(candidate: dict[str, Any]) -> tuple[int, int, str]:
        title = _normalised_text(_canonical_game_title(candidate.get("title_hint")))
        if title in priority_title_order:
            return (0, priority_title_order[title], title)
        if any(token in title for token in requested_titles):
            return (1, 0, title)
        return (2, 0, title)

    candidate_list.sort(key=candidate_priority)
    verified = 0

    for candidate in candidate_list:
        if verified >= max_game_verifications:
            log.warning("itch.io verification reached %s-request cap; scan is partial", max_game_verifications)
            scan_complete = False
            break

        url = candidate["page_url"]
        data = None
        last_error: Exception | None = None
        for attempt in range(1, 4):
            try:
                response = session.get(url + "/data.json", headers=headers, timeout=REQUEST_TIMEOUT)
                if response.status_code == 429 or response.status_code >= 500:
                    retry_after = response.headers.get("Retry-After", "")
                    try:
                        wait = min(max(int(retry_after), 1), 90) if retry_after else min(2 ** (attempt + 1), 30)
                    except ValueError:
                        wait = min(2 ** (attempt + 1), 30)
                    if attempt == 3:
                        response.raise_for_status()
                    log.warning("itch.io %s returned HTTP %s; retrying after %ss", url, response.status_code, wait)
                    time.sleep(wait)
                    continue
                response.raise_for_status()
                parsed = response.json()
                if isinstance(parsed, dict) and not parsed.get("errors"):
                    data = parsed
                break
            except Exception as exc:
                last_error = exc
                if attempt < 3:
                    time.sleep(min(2 ** attempt, 15))

        verified += 1
        time.sleep(1.0)
        title_hint = candidate.get("title_hint") or url
        if data is None:
            log.warning("itch.io verification failed for %s after retries: %s", url, last_error)
            continue

        price_ok, price_reason, current_price, original_price = _itch_offer_price_check(data)
        if not price_ok:
            log.info(
                "itch.io skipped %s: %s (price=%r, original=%r, sale=%r)",
                data.get("title") or title_hint,
                price_reason,
                data.get("price"),
                data.get("original_price"),
                (data.get("sale") or {}).get("rate") if isinstance(data.get("sale"), dict) else None,
            )
            continue

        sale = data.get("sale") if isinstance(data.get("sale"), dict) else {}
        end_value = sale.get("end_date")
        end_at = _parse_offer_datetime(end_value)
        if end_at is None or end_at <= now_at:
            log.info(
                "itch.io skipped %s: sale expiry missing/expired (%r)",
                data.get("title") or title_hint, end_value,
            )
            continue

        builds = _itch_downloadable_builds(data)
        if not _itch_has_downloadable_build(data):
            log.info(
                "itch.io skipped %s: HTML5/browser-only or no verified downloadable native build",
                data.get("title") or title_hint,
            )
            continue

        title = str(data.get("title") or title_hint).strip()
        game_id = str(data.get("id") or candidate.get("itch_id") or _normalised_text(title))
        cover = valid_http_url(data.get("cover_image")) or candidate.get("image_url")
        games.append({
            "title": title,
            "description": str(data.get("short_text") or data.get("description") or ""),
            "platform": "itch.io",
            "game_id": game_id,
            "id": game_id,
            "is_free": True,
            "original_price": original_price,
            "final_price": 0,
            "discount_price": 0,
            "start_date": sale.get("start_date"),
            "end_date": end_value,
            "game_url": url,
            "image_url": cover,
            "type": "BASE_GAME",
            "offer_type": "BASE_GAME",
            "source": "itch.io active 100% downloadable sale",
            "source_url": "https://itch.io/games/newest/on-sale",
        })
        log.info(
            "itch.io qualified %s: original=%s, live=%s, builds=%s, ends=%s",
            title, original_price, current_price, len(builds), end_value,
        )

    log.info(
        "itch.io active-sales scan: %s downloadable free-to-keep offer(s), verified %s game pages, complete=%s",
        len(games), verified, scan_complete,
    )
    return games, scan_complete



def _page_text_and_meta(page_html: str) -> tuple[str, str, str | None]:
    """Extract readable text, document title and OpenGraph image from a store page."""
    from html.parser import HTMLParser

    class StorePageParser(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.in_title = False
            self.title_parts: list[str] = []
            self.text_parts: list[str] = []
            self.meta: dict[str, str] = {}

        def handle_starttag(self, tag, attrs):
            attrs_dict = dict(attrs)
            if tag == "title":
                self.in_title = True
            if tag == "meta":
                key = str(attrs_dict.get("property") or attrs_dict.get("name") or "").casefold()
                value = str(attrs_dict.get("content") or "").strip()
                if key and value:
                    self.meta[key] = value

        def handle_endtag(self, tag):
            if tag == "title":
                self.in_title = False

        def handle_data(self, data):
            value = str(data or "").strip()
            if not value:
                return
            self.text_parts.append(value)
            if self.in_title:
                self.title_parts.append(value)

    parser = StorePageParser()
    parser.feed(page_html or "")
    title = (
        parser.meta.get("og:title")
        or parser.meta.get("twitter:title")
        or " ".join(parser.title_parts)
    )
    title = re.sub(r"\s+", " ", html.unescape(title)).strip()
    page_text = re.sub(r"\s+", " ", html.unescape(" ".join(parser.text_parts))).strip()
    image = parser.meta.get("og:image") or parser.meta.get("twitter:image")
    return page_text, title, valid_http_url(image)


def _extract_epic_sale_end(page_text: str) -> str | None:
    """Extract Epic's published sale-end timestamp without assuming a duration."""
    patterns = (
        r"sale\s+ends?\s+(\d{1,2}/\d{1,2}/\d{4}\s+at\s+\d{1,2}:\d{2}\s+[AP]M\s+UTC)",
        r"offer\s+(?:ends?|expires?)\s*:?\s*(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?(?:Z| UTC)?)",
        r"free\s+until\s*:?\s*(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?(?:Z| UTC)?)",
    )
    for pattern in patterns:
        match = re.search(pattern, page_text, re.I)
        if match:
            parsed = _parse_offer_datetime(match.group(1), date_only_end=True)
            if parsed is not None:
                return parsed.isoformat().replace("+00:00", "Z")
    return None


EPIC_STORE_GRAPHQL_URL = "https://store.epicgames.com/graphql"

EPIC_PRODUCT_SEARCH_QUERY = """
query searchStoreQuery(
  $allowCountries: String,
  $category: String,
  $count: Int,
  $country: String!,
  $keywords: String,
  $locale: String,
  $namespace: String,
  $sortBy: String,
  $sortDir: String,
  $start: Int,
  $tag: String,
  $withPrice: Boolean = true,
  $withPromotions: Boolean = true
) {
  Catalog {
    searchStore(
      allowCountries: $allowCountries,
      category: $category,
      count: $count,
      country: $country,
      keywords: $keywords,
      locale: $locale,
      namespace: $namespace,
      sortBy: $sortBy,
      sortDir: $sortDir,
      start: $start,
      tag: $tag
    ) {
      elements {
        title
        id
        namespace
        description
        productSlug
        urlSlug
        url
        keyImages { type url }
        categories { path }
        price(country: $country) @include(if: $withPrice) {
          totalPrice {
            discountPrice
            originalPrice
            currencyCode
            currencyInfo { decimals }
          }
          lineOffers {
            appliedRules { endDate }
          }
        }
        promotions(category: $category) @include(if: $withPromotions) {
          promotionalOffers {
            promotionalOffers {
              startDate
              endDate
              discountSetting { discountType discountPercentage }
            }
          }
          upcomingPromotionalOffers {
            promotionalOffers {
              startDate
              endDate
              discountSetting { discountType discountPercentage }
            }
          }
        }
      }
      paging { count total }
    }
  }
}
"""


def _verify_epic_product_via_catalog(
    session: requests.Session,
    product_url: str,
    platform: str = "Epic (PC)",
    now=None,
) -> dict[str, Any] | None:
    """Verify Epic price/window through its public catalog GraphQL when HTML is blocked."""
    from datetime import datetime, timezone

    path_match = re.search(r"/p/([^/?#]+)", urlparse(product_url).path, re.I)
    if not path_match:
        return None
    slug = path_match.group(1).casefold()
    base_slug = re.sub(r"-[0-9a-f]{6}$", "", slug)
    keywords = base_slug.replace("-", " ")

    country = os.getenv("EPIC_COUNTRY", "US").strip().upper() or "US"
    locale = os.getenv("EPIC_LOCALE", "en-US").strip() or "en-US"
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": "https://store.epicgames.com",
        "Referer": "https://store.epicgames.com/en-US/browse",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
        "Cache-Control": "no-cache",
    }
    variables = {
        "allowCountries": country,
        "category": "",
        "count": 40,
        "country": country,
        "keywords": keywords,
        "locale": locale,
        "namespace": "",
        "sortBy": "title",
        "sortDir": "ASC",
        "start": 0,
        "tag": "",
        "withPrice": True,
        "withPromotions": True,
    }
    response = session.post(
        EPIC_STORE_GRAPHQL_URL,
        json={"query": EPIC_PRODUCT_SEARCH_QUERY, "variables": variables},
        headers=headers,
        timeout=STORE_PAGE_TIMEOUT,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("errors"):
        log.warning("Epic catalog GraphQL returned errors for %s: %s", slug, (payload or {}).get("errors") if isinstance(payload, dict) else "invalid payload")
        return None
    elements = (((payload.get("data") or {}).get("Catalog") or {}).get("searchStore") or {}).get("elements")
    if not isinstance(elements, list):
        log.warning("Epic catalog GraphQL returned no product results for %s", slug)
        return None

    product = None
    target_title = _normalised_text(base_slug.replace("-", " "))
    debug_matches: list[str] = []
    for item in elements:
        if not isinstance(item, dict):
            continue
        candidate_slugs = {
            str(item.get("productSlug") or "").casefold(),
            str(item.get("urlSlug") or "").casefold(),
        }
        candidate_url = str(item.get("url") or "")
        if candidate_url:
            match = re.search(r"/p/([^/?#]+)", urlparse(candidate_url).path, re.I)
            if match:
                candidate_slugs.add(match.group(1).casefold())
        candidate_title = _normalised_text(item.get("title"))
        if candidate_title and (candidate_title in target_title or target_title in candidate_title):
            debug_matches.append(f"{item.get('title')} [{', '.join(x for x in candidate_slugs if x)}]")
        if (
            slug in candidate_slugs
            or base_slug in candidate_slugs
            or candidate_title == target_title
        ):
            product = item
            break

    if product is None:
        log.info(
            "Epic catalog GraphQL found no exact slug/title match for %s (title candidates=%s)",
            slug, debug_matches[:10],
        )
        return None

    categories = [
        _normalised_text(category.get("path"))
        for category in (product.get("categories") or [])
        if isinstance(category, dict) and category.get("path")
    ]
    offer_type = str(product.get("offerType") or "").upper()
    if offer_type and offer_type != "BASE_GAME":
        log.info("Epic catalog skipped %s: offer type is %s", product.get("title"), offer_type)
        return None
    if any("dlc" in category or "add on" in category or "addon" in category for category in categories):
        log.info("Epic catalog skipped %s: product categories indicate DLC/add-on", product.get("title"))
        return None
    if categories and not any("game" in category for category in categories):
        log.info("Epic catalog skipped %s: no game category found (%s)", product.get("title"), categories)
        return None

    price = (product.get("price") or {}).get("totalPrice") or {}
    try:
        original_raw = float(price.get("originalPrice"))
        final_raw = float(price.get("discountPrice"))
    except (TypeError, ValueError):
        log.info("Epic catalog skipped %s: price metadata is absent", product.get("title"))
        return None
    currency_info = price.get("currencyInfo") or {}
    try:
        decimals = int(currency_info.get("decimals", 2))
    except (TypeError, ValueError):
        decimals = 2
    scale = 10 ** max(min(decimals, 4), 0)
    original_price = original_raw / scale
    final_price = final_raw / scale
    if original_price <= 0 or final_price != 0:
        log.info(
            "Epic catalog skipped %s: final price is not zero (original=%s, final=%s)",
            product.get("title"), original_price, final_price,
        )
        return None

    promotions = product.get("promotions") or {}
    active: list[tuple[Any, Any]] = []
    now_at = now or datetime.now(timezone.utc)
    if now_at.tzinfo is None:
        now_at = now_at.replace(tzinfo=timezone.utc)
    now_utc = now_at.astimezone(timezone.utc)
    for offer in _epic_offer_group(promotions.get("promotionalOffers")):
        discount = offer.get("discountSetting") or {}
        try:
            percent = float(discount.get("discountPercentage"))
        except (TypeError, ValueError):
            continue
        start_at = _parse_offer_datetime(offer.get("startDate"))
        end_at = _parse_offer_datetime(offer.get("endDate"))
        if percent == 100 and start_at is not None and end_at is not None and start_at <= now_utc < end_at:
            active.append((start_at, end_at))
    if not active:
        log.info("Epic catalog skipped %s: no active 100%%-off promotion window", product.get("title"))
        return None

    start_at, end_at = min(active, key=lambda row: row[0])
    image_url = None
    for image in product.get("keyImages") or []:
        if not isinstance(image, dict) or not image.get("url"):
            continue
        if image.get("type") in {"DieselStoreFrontWide", "OfferImageWide", "Thumbnail"}:
            image_url = valid_http_url(image.get("url"))
            if image_url:
                break
    title = str(product.get("title") or base_slug.replace("-", " ").title()).strip()
    campaign_id = f"{slug}:until:{end_at.strftime('%Y%m%dT%H%M%SZ')}"
    log.info(
        "Epic catalog GraphQL verified %s: original=%s %s, final=0, ends=%s",
        title, original_price, price.get("currencyCode") or "", end_at.isoformat(),
    )
    return {
        "title": title,
        "description": str(product.get("description") or ""),
        "platform": platform,
        "game_id": campaign_id,
        "id": campaign_id,
        "is_free": True,
        "original_price": original_price,
        "final_price": 0,
        "discount_price": 0,
        "discount_percent": 100,
        "currency": price.get("currencyCode"),
        "start_date": start_at.isoformat().replace("+00:00", "Z"),
        "end_date": end_at.isoformat().replace("+00:00", "Z"),
        "game_url": product_url,
        "image_url": image_url,
        "type": "BASE_GAME",
        "offer_type": "BASE_GAME",
        "source": "Epic Games Store official product page verified 100% off",
        "source_url": product_url,
    }


def _verify_epic_product_page(
    session: requests.Session,
    product_url: str,
    platform: str = "Epic (PC)",
    now=None,
) -> dict[str, Any] | None:
    """Accept an Epic listing only when its live product page proves 100%-off Base Game."""
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/json",
        "User-Agent": "Mozilla/5.0 (compatible; Telegram-Free-Games-Notifier/1.0)",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }
    try:
        response = session.get(product_url, headers=headers, timeout=STORE_PAGE_TIMEOUT)
        response.raise_for_status()
    except requests.RequestException as exc:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        if status_code == 403 or "403" in str(exc):
            log.warning(
                "Epic product HTML blocked for %s; falling back to official catalog GraphQL",
                product_url,
            )
            return _verify_epic_product_via_catalog(session, product_url, platform, now=now)
        raise
    page_text, page_title, image_url = _page_text_and_meta(response.text)
    title = re.sub(r"\s*\|\s*Epic Games Store\s*$", "", page_title, flags=re.I).strip()
    combined = f"{page_title} {page_text}"

    if not re.search(r"\bBase Game\b", combined, re.I):
        log.info("Epic product check skipped %s: official page does not identify a Base Game", product_url)
        return None

    # Require an explicit zero-price marker in the same short section as the
    # 100% discount. A generic "100%" in system requirements is not sufficient.
    sale_match = re.search(
        r"(?:-\s*100\s*%|100\s*%\s*off)(.{0,220})",
        page_text,
        re.I,
    )
    if not sale_match or not re.search(r"\bfree\b|\$\s*0(?:\.00)?\b", sale_match.group(1), re.I):
        log.info("Epic product check skipped %s: official page does not confirm an active 100%%-off/free price", title or product_url)
        return None

    price_candidates = re.findall(
        r"(?:US\$|CA\$|A\$|[$€£₹₩])\s*[0-9][0-9,.]*",
        sale_match.group(1),
        re.I,
    )
    original_price = 0.0
    for raw_price in price_candidates:
        parsed = _parse_price_display(re.sub(r"^(?:US|CA|A)\$", "$", raw_price, flags=re.I))
        if parsed > 0:
            original_price = parsed
            break
    if original_price <= 0:
        log.info("Epic product check skipped %s: no positive struck-through/original price found", title or product_url)
        return None

    end_value = _extract_epic_sale_end(page_text)
    from datetime import datetime, timezone
    now_at = now or datetime.now(timezone.utc)
    if now_at.tzinfo is None:
        now_at = now_at.replace(tzinfo=timezone.utc)
    end_at = _parse_offer_datetime(end_value, date_only_end=True) if end_value else None
    if end_at is None or end_at <= now_at.astimezone(timezone.utc):
        log.info("Epic product check skipped %s: official sale end missing or expired (%r)", title or product_url, end_value)
        return None

    path_match = re.search(r"/p/([^/?#]+)", urlparse(product_url).path, re.I)
    slug = path_match.group(1) if path_match else _normalised_text(title).replace(" ", "-")
    campaign_id = f"{slug}:until:{end_at.strftime('%Y%m%dT%H%M%SZ')}"
    log.info(
        "Epic official product page qualified %s: original=%s, final=0, ends=%s",
        title, original_price, end_value,
    )
    return {
        "title": title or slug,
        "description": "",
        "platform": platform,
        "game_id": campaign_id,
        "id": campaign_id,
        "is_free": True,
        "original_price": original_price,
        "final_price": 0,
        "discount_price": 0,
        "discount_percent": 100,
        "currency": None,
        "start_date": None,
        "end_date": end_value,
        "game_url": product_url,
        "image_url": image_url,
        "type": "BASE_GAME",
        "offer_type": "BASE_GAME",
        "source": "Epic Games Store official product page verified 100% off",
        "source_url": product_url,
    }


def _verify_stove_product_page(
    session: requests.Session,
    product_url: str,
    original_price: Any,
    discovery_url: str = "https://stove.weava.kr/",
    start_date: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Verify a STOVE product's current 100%-off state on its official page."""
    now_at = now or datetime.now(timezone.utc)
    response = session.get(
        product_url,
        headers={
            "Accept": "text/html,application/xhtml+xml",
            "User-Agent": "Mozilla/5.0 (compatible; Telegram-Free-Games-Notifier/1.0)",
            "Cache-Control": "no-cache",
        },
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    official_title, image_url, end_value = _stove_page_title_and_metadata(response.text)
    page_text, page_title, _ = _page_text_and_meta(response.text)
    title_evidence = f"{official_title} {page_title} {page_text}".casefold()
    if not re.search(r"100\s*%\s*off|100\s*%\s*할인", title_evidence):
        log.info("STOVE product check skipped %s: official page does not confirm 100%% off", product_url)
        return None

    try:
        normal_price = float(original_price)
    except (TypeError, ValueError):
        normal_price = _parse_price_display(original_price)
    if normal_price <= 0:
        log.info("STOVE product check skipped %s: positive original price is unavailable", product_url)
        return None

    end_at = _parse_offer_datetime(end_value, date_only_end=True) if end_value else None
    if end_value and (end_at is None or end_at <= now_at):
        log.info("STOVE product check skipped %s: official expiry is invalid/expired (%r)", product_url, end_value)
        return None

    id_match = re.search(r"/games/(\d+)(?:[/?#]|$)", urlparse(product_url).path, re.I)
    if not id_match:
        log.warning("STOVE watchlist entry has no product ID: %s", product_url)
        return None
    product_id = id_match.group(1)
    release_start = start_date
    if not release_start:
        release_match = re.search(r"\bRelease\s+(\d{4})\.(\d{2})\.(\d{2})\b", page_text, re.I)
        if release_match:
            release_start = f"{release_match.group(1)}-{release_match.group(2)}-{release_match.group(3)}T00:00:00Z"

    return {
        "title": re.sub(r"\s*\|\s*STOVE\s*$", "", official_title, flags=re.I).replace(" Discount | 100% Off", "").strip() or product_id,
        "description": "",
        "platform": "STOVE (PC)",
        "game_id": product_id,
        "id": product_id,
        "is_free": True,
        "original_price": normal_price,
        "final_price": 0,
        "discount_price": 0,
        "discount_percent": 100,
        "currency": "KRW",
        "start_date": release_start,
        "end_date": end_value,
        "game_url": product_url,
        "image_url": image_url,
        "type": "BASE_GAME",
        "offer_type": "BASE_GAME",
        "source": "STOVE official product page verified 100% off",
        "source_url": discovery_url,
    }


def _verify_itch_product_page(
    session: requests.Session,
    product_url: str,
    now=None,
    native_platforms_override: Any = None,
) -> dict[str, Any] | None:
    """Verify an itch.io product through its live data.json price and build metadata."""
    from datetime import datetime, timezone

    parsed_url = urlparse(product_url)
    host = (parsed_url.hostname or "").casefold()
    if not host.endswith(".itch.io") or host == "itch.io":
        log.warning("Skipping invalid itch.io product URL: %s", product_url)
        return None

    data_url = product_url.rstrip("/") + "/data.json"
    response = session.get(
        data_url,
        headers={
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (compatible; Telegram-Free-Games-Notifier/1.0)",
            "Cache-Control": "no-cache",
        },
        timeout=STORE_PAGE_TIMEOUT,
    )
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict) or data.get("errors"):
        log.info("itch.io skipped %s: product data endpoint returned an invalid payload", product_url)
        return None

    price_ok, price_reason, current_price, original_price = _itch_offer_price_check(data)
    if not price_ok:
        log.info(
            "itch.io skipped %s: %s (current=%r, original=%r, sale=%r)",
            data.get("title") or product_url,
            price_reason,
            data.get("price"),
            data.get("original_price"),
            (data.get("sale") or {}).get("rate") if isinstance(data.get("sale"), dict) else None,
        )
        return None

    sale = data.get("sale") or {}
    end_value = sale.get("end_date")
    now_at = now or datetime.now(timezone.utc)
    if now_at.tzinfo is None:
        now_at = now_at.replace(tzinfo=timezone.utc)
    end_at = _parse_offer_datetime(end_value)
    if end_at is None or end_at <= now_at.astimezone(timezone.utc):
        log.info("itch.io skipped %s: sale end is missing or expired (%r)", data.get("title"), end_value)
        return None

    # A small number of itch.io data.json responses omit the platform/build
    # flags despite the product appearing in itch.io's own downloadable index.
    # Permit only explicit native-platform overrides stored for that exact URL.
    if not _itch_has_downloadable_build(data) and isinstance(native_platforms_override, (list, tuple, set)):
        native_allowed = {"windows", "linux", "osx", "mac", "macos", "android"}
        verified_overrides = sorted({
            _normalised_text(value)
            for value in native_platforms_override
            if _normalised_text(value) in native_allowed
        })
        if verified_overrides:
            data = dict(data)
            data["platforms"] = verified_overrides

    if not _itch_has_downloadable_build(data):
        log.info("itch.io skipped %s: no verified downloadable native build", data.get("title") or product_url)
        return None

    title = str(data.get("title") or product_url).strip()
    game_id = str(data.get("id") or _normalised_text(title))
    log.info(
        "itch.io official product verified %s: current=%s, original=%s, ends=%s",
        title, current_price, original_price, end_value,
    )
    return {
        "title": title,
        "description": str(data.get("short_text") or data.get("description") or ""),
        "platform": "itch.io",
        "game_id": game_id,
        "id": game_id,
        "is_free": True,
        "original_price": original_price,
        "final_price": 0,
        "discount_price": 0,
        "discount_percent": 100,
        "start_date": sale.get("start_date"),
        "end_date": end_value,
        "game_url": product_url.rstrip("/"),
        "image_url": valid_http_url(data.get("cover_image")),
        "type": "BASE_GAME",
        "offer_type": "BASE_GAME",
        "source": "itch.io active 100% downloadable sale",
        "source_url": product_url.rstrip("/"),
    }


def _verify_steam_product_page(
    session: requests.Session,
    product_url: str,
    platform: str = "Steam (PC)",
    package_id: Any = None,
    expected_title: str | None = None,
    start_date: Any = None,
    end_date: Any = None,
    allow_free_to_keep_dlc: bool = False,
    now=None,
) -> dict[str, Any] | None:
    """Verify a temporary Steam free-to-keep offer against the official store page."""
    from datetime import datetime, timezone

    parsed_url = urlparse(product_url)
    if parsed_url.scheme != "https" or parsed_url.hostname not in {"store.steampowered.com", "www.steampowered.com"}:
        log.warning("Skipping invalid Steam product URL: %s", product_url)
        return None
    app_match = re.search(r"/app/(\d+)(?:/|$)", parsed_url.path)
    if not app_match:
        log.warning("Skipping Steam URL without an app ID: %s", product_url)
        return None

    now_at = now or datetime.now(timezone.utc)
    if now_at.tzinfo is None:
        now_at = now_at.replace(tzinfo=timezone.utc)
    now_utc = now_at.astimezone(timezone.utc)

    # Require a specific known campaign end for this product. A missing end
    # date must never turn an ordinary zero-price item into a temporary giveaway.
    end_at = _parse_offer_datetime(end_date, date_only_end=True)
    if end_at is None or end_at <= now_utc:
        log.info("Steam skipped %s: configured campaign expiry is missing or expired (%r)", product_url, end_date)
        return None
    start_at = _parse_offer_datetime(start_date) if start_date else None
    if start_at is not None and start_at > now_utc:
        log.info("Steam skipped %s: campaign has not started (%r)", product_url, start_date)
        return None

    headers = {
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.9",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
    }
    response = session.get(product_url, headers=headers, timeout=STORE_PAGE_TIMEOUT)
    response.raise_for_status()
    page_text, page_title, image_url = _page_text_and_meta(response.text)

    title = re.sub(r"\s+on Steam\s*$", "", page_title, flags=re.I).strip()
    title = re.sub(r"^Save\s+100\s*%\s+on\s+", "", title, flags=re.I).strip()
    if not title:
        log.info("Steam skipped %s: official page has no product title", product_url)
        return None
    if expected_title and _normalised_text(expected_title) not in _normalised_text(title):
        log.info("Steam skipped %s: official title %r does not match expected %r", product_url, title, expected_title)
        return None

    if not re.search(r"\bfree\s+to\s+keep\b", page_text, re.I):
        log.info("Steam skipped %s: official page does not say Free to keep", title)
        return None
    discount_match = re.search(r"(?:-\s*100\s*%|100\s*%\s*off)(.{0,240})", page_text, re.I)
    if not discount_match:
        log.info("Steam skipped %s: official page does not confirm a 100%% discount", title)
        return None

    # Read both old and current prices from the short official sale-price section.
    sale_text = discount_match.group(1)
    raw_prices = re.findall(r"(?:[$€£₹₩])\s*\d[\d,]*(?:\.\d{1,2})?", sale_text)
    prices = [_parse_price_display(value) for value in raw_prices]
    if not any(value == 0 for value in prices):
        log.info("Steam skipped %s: official sale section does not show an explicit zero price (%r)", title, raw_prices)
        return None
    original_price = next((value for value in prices if value > 0), None)
    if original_price is None:
        log.info("Steam skipped %s: no positive original price in the official sale section (%r)", title, raw_prices)
        return None

    is_dlc = bool(re.search(r"\bdownloadable\s+content\b", page_text, re.I))
    if is_dlc and not allow_free_to_keep_dlc:
        log.info("Steam skipped %s: DLC is not enabled for this watchlist entry", title)
        return None
    if is_dlc and not re.search(r"requires the base game", page_text, re.I):
        log.info("Steam skipped %s: DLC page does not identify its required base game", title)
        return None

    offer_type = "DLC" if is_dlc else "BASE_GAME"
    source = (
        "Steam official product page verified 100% off free-to-keep DLC"
        if is_dlc else
        "Steam official product page verified 100% off free-to-keep game"
    )
    description = (
        "Limited-time free-to-keep Steam DLC starter pack. Requires the World of Warships base game."
        if is_dlc else
        "Limited-time free-to-keep game on Steam."
    )
    identifier = str(package_id or app_match.group(1))
    end_value = end_at.isoformat().replace("+00:00", "Z")
    start_value = start_at.isoformat().replace("+00:00", "Z") if start_at else None
    currency = "USD" if "$" in sale_text else (
        "EUR" if "€" in sale_text else "GBP" if "£" in sale_text else
        "INR" if "₹" in sale_text else "KRW" if "₩" in sale_text else None
    )

    log.info(
        "Steam official product verified %s: original=%s, final=0, starts=%s, ends=%s, type=%s",
        title, original_price, start_value or "not published", end_value, offer_type,
    )
    return {
        "title": title,
        "description": description,
        "platform": platform,
        "game_id": identifier,
        "id": identifier,
        "is_free": True,
        "original_price": original_price,
        "final_price": 0,
        "discount_price": 0,
        "discount_percent": 100,
        "currency": currency,
        "start_date": start_value,
        "end_date": end_value,
        "game_url": product_url,
        "image_url": image_url,
        "type": offer_type,
        "offer_type": offer_type,
        "allow_free_to_keep_dlc": bool(is_dlc and allow_free_to_keep_dlc),
        "source": source,
        "source_url": product_url,
    }


def fetch_store_product_watchlist(session: requests.Session, now=None) -> tuple[list[dict[str, Any]], bool]:
    """Recheck user-configured product URLs against live store pages every run."""
    discovered: list[dict[str, Any]] = []
    complete = True
    entries = getattr(config, "STORE_PRODUCT_WATCHLIST", [])
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        store = str(entry.get("store") or "").strip().casefold()
        url = valid_http_url(entry.get("url"))
        if not url:
            log.warning("Skipping malformed direct product watchlist entry: %r", entry)
            complete = False
            continue
        try:
            if store == "epic":
                record = _verify_epic_product_page(
                    session, url, str(entry.get("platform") or "Epic (PC)"), now=now
                )
            elif store == "stove":
                record = _verify_stove_product_page(
                    session,
                    url,
                    entry.get("original_price"),
                    str(entry.get("discovery_url") or "https://stove.weava.kr/"),
                    entry.get("start_date"),
                    now=now,
                )
            elif store == "itch":
                record = _verify_itch_product_page(
                    session,
                    url,
                    now=now,
                    native_platforms_override=entry.get("native_platforms"),
                )
            elif store == "steam":
                record = _verify_steam_product_page(
                    session,
                    url,
                    str(entry.get("platform") or "Steam (PC)"),
                    package_id=entry.get("package_id"),
                    expected_title=entry.get("expected_title"),
                    start_date=entry.get("start_date"),
                    end_date=entry.get("end_date"),
                    allow_free_to_keep_dlc=entry.get("allow_free_to_keep_dlc") is True,
                    now=now,
                )
            else:
                log.warning("Unsupported direct watchlist store %r for %s", store, url)
                complete = False
                continue
        except (requests.RequestException, ValueError) as exc:
            log.warning("Direct %s product verification failed for %s: %s", store, url, exc)
            complete = False
            continue
        if record:
            discovered.append(record)

    log.info(
        "Direct store product watchlist: %s configured, %s currently verified free full games, complete=%s",
        len(entries), len(discovered), complete,
    )
    return discovered, complete


def _rss_item_fields(item: ET.Element) -> dict[str, str]:
    fields: dict[str, str] = {}
    for child in list(item):
        key = child.tag.rsplit("}", 1)[-1].casefold()
        if key == "link":
            value = child.attrib.get("href") or "".join(child.itertext())
        else:
            value = "".join(child.itertext())
        if value:
            fields[key] = html.unescape(value.strip())
    if not fields.get("link"):
        for child in list(item):
            if child.tag.rsplit("}", 1)[-1].casefold() == "link":
                fields["link"] = str(child.attrib.get("href") or child.text or "").strip()
                break
    return fields


def _rss_expiry_value(text_value: str) -> str | None:
    patterns = (
        r"(?:offer\s+valid\s+to|valid\s+to|offer\s+ends?|sale\s+ends?|free\s+until|expires?|end\s+date)\s*:?\s*(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?(?:Z| UTC)?)",
        r"(?:offer\s+valid\s+to|valid\s+to|offer\s+ends?|sale\s+ends?|free\s+until|expires?)\s*:?\s*(\d{1,2}/\d{1,2}/\d{4}\s+at\s+\d{1,2}:\d{2}\s+[AP]M\s+UTC)",
        r"(?:offer\s+valid\s+to|valid\s+to|offer\s+ends?|sale\s+ends?|free\s+until|expires?)\s*:?\s*((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},?\s+\d{4}(?:\s+\d{1,2}:\d{2}\s+[AP]M\s+UTC)?)",
    )
    for pattern in patterns:
        match = re.search(pattern, text_value, re.I)
        if match:
            parsed = _parse_offer_datetime(match.group(1), date_only_end=True)
            if parsed is not None:
                return parsed.isoformat().replace("+00:00", "Z")
    return None


def _rss_original_price(text_value: str) -> float:
    matches = re.findall(
        r"(?:US\$|CA\$|A\$|[$€£₹₩])\s*\d[\d,]*(?:\.\d{1,2})?",
        text_value,
        re.I,
    )
    for raw_price in matches:
        normalized = re.sub(r"^(?:US|CA|A)\$", "$", raw_price, flags=re.I)
        amount = _parse_price_display(normalized)
        if amount > 0:
            return amount
    return 0.0


def _rss_store_urls(text_value: str) -> list[str]:
    candidates = re.findall(r"https?://\S+", text_value, re.I)
    store_patterns = (
        r"https?://(?:www\.)?store\.epicgames\.com/(?:[a-z]{2}-[a-z]{2}/)?p/[a-z0-9-]+",
        r"https?://(?:www\.)?store\.onstove\.com/(?:en|ko)/games/\d+",
        r"https?://(?:www\.)?gog\.com/(?:[a-z]{2}/)?game/[a-z0-9_-]+",
        r"https?://store\.steampowered\.com/app/\d+",
        r"https?://[a-z0-9-]+\.itch\.io/[a-z0-9-]+",
    )
    urls: list[str] = []
    for candidate in candidates:
        clean = candidate.rstrip(").,;]}>")
        if any(re.match(pattern, clean, re.I) for pattern in store_patterns):
            if clean not in urls:
                urls.append(clean)
    return urls


def fetch_free_game_rss_feeds(
    session: requests.Session,
    *,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Use independent tracker feeds for discovery, then verify supported stores."""
    from datetime import timezone
    from email.utils import parsedate_to_datetime

    run_now = now or datetime.now(timezone.utc)
    discovered: list[dict[str, Any]] = []
    complete = True
    feeds = getattr(config, "FREE_GAME_RSS_FEEDS", [])
    headers = {
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml",
        "User-Agent": "Mozilla/5.0 (compatible; Telegram-Free-Games-Notifier/1.0)",
        "Cache-Control": "no-cache",
    }

    for feed in feeds:
        if not isinstance(feed, dict):
            continue
        feed_name = str(feed.get("name") or "External RSS")
        feed_url = valid_http_url(feed.get("url"))
        if not feed_url:
            complete = False
            log.warning("Skipping malformed RSS feed configuration: %r", feed)
            continue

        try:
            response = session.get(feed_url, headers=headers, timeout=RSS_REQUEST_TIMEOUT)
            response.raise_for_status()
            root = ET.fromstring(response.content or response.text)
        except (requests.RequestException, ET.ParseError, ValueError) as exc:
            complete = False
            log.warning("%s RSS feed unavailable or invalid: %s", feed_name, exc)
            continue

        items = [
            element for element in root.iter()
            if element.tag.rsplit("}", 1)[-1].casefold() in {"item", "entry"}
        ]
        qualified = 0
        if len(items) > MAX_RSS_ITEMS_PER_FEED:
            complete = False
            log.warning(
                "%s RSS feed has %s entries; checking newest %s this run",
                feed_name, len(items), MAX_RSS_ITEMS_PER_FEED,
            )
        for item in items[:MAX_RSS_ITEMS_PER_FEED]:
            fields = _rss_item_fields(item)
            title = str(fields.get("title") or "").strip()
            description = " ".join(
                fields.get(key, "")
                for key in ("description", "summary", "content", "encoded")
            )
            combined = f"{title} {description}"
            if not title:
                continue

            classification = _normalised_text(combined)
            explicit_free_markers = (
                "free game", "free-to-keep", "free to keep", "100% off",
                "100 percent off", "giveaway", "claim free", "free until",
                "free on",
            )
            if not any(marker in classification for marker in explicit_free_markers):
                continue
            excluded_markers = (
                " dlc", "demo", "playtest", "beta", "loot", "in game item",
                "free weekend", "free to play", "free-to-play", "free to start",
            "free-to-start", "subscription", "game pass", "points shop",
            )
            if any(marker in f" {classification}" for marker in excluded_markers):
                continue
            if not re.search(r"\bgame\b", classification):
                continue

            end_value = _rss_expiry_value(combined)
            end_at = _parse_offer_datetime(end_value, date_only_end=True) if end_value else None
            if end_at is None or end_at <= run_now:
                continue

            original_price = _rss_original_price(combined)
            if original_price <= 0:
                continue

            store_urls = _rss_store_urls(f"{fields.get('link', '')} {combined}")
            store_url = store_urls[0] if store_urls else ""
            if not store_url:
                continue
            platform = _gamerpower_platform_label(f"{title} {description}", {
                "title": title,
                "description": description,
                "game_url": store_url,
                "url": store_url,
            })
            if not platform:
                continue

            family = _platform_family(platform)
            if family == "epic":
                # Third-party RSS is discovery only. Epic itself must prove the
                # current zero-price Base Game and the live end time.
                game = _verify_epic_product_page(session, store_url, platform, now=run_now)
                if not game:
                    continue
            elif family == "stove":
                game = _verify_stove_product_page(
                    session, store_url, original_price, feed_url
                )
                if not game:
                    continue
            else:
                guid = fields.get("guid") or fields.get("id") or store_url
                published = fields.get("pubdate") or fields.get("published") or ""
                try:
                    published_at = parsedate_to_datetime(published) if published else None
                    if published_at is not None and published_at.tzinfo is None:
                        published_at = published_at.replace(tzinfo=timezone.utc)
                    start_value = published_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if published_at else None
                except (TypeError, ValueError, OverflowError):
                    start_value = None
                identifier = re.sub(r"[^a-z0-9]+", "-", _normalised_text(guid)).strip("-")[:120] or _normalised_text(title)
                # Trackers often prefix RSS titles with a store/platform label,
                # unlike their in-site cards. Remove the prefix for clean Telegram
                # titles and reliable cross-provider campaign matching.
                display_title = re.sub(
                    r"^\s*(?:Epic Games Store|Epic Games|Epic|Steam|GOG|STOVE|PlayStation|Xbox|Nintendo Switch|Prime Gaming|Ubisoft Connect)\s*(?:\([^)]*\))?\s*[-:|]\s*",
                    "",
                    title,
                    flags=re.I,
                ).strip()
                display_title = re.sub(r"\s+Giveaway$", "", display_title, flags=re.I).strip()
                if not display_title:
                    display_title = title
                game = {
                    "title": display_title,
                    "description": description[:1200],
                    "platform": platform,
                    "game_id": identifier,
                    "id": identifier,
                    "is_free": True,
                    "original_price": original_price,
                    "final_price": 0,
                    "discount_price": 0,
                    "discount_percent": 100,
                    "start_date": start_value,
                    "end_date": end_value,
                    "game_url": store_url,
                    "image_url": None,
                    "type": "BASE_GAME",
                    "offer_type": "BASE_GAME",
                    "source": f"{feed_name} RSS full-game discovery",
                    "source_url": feed_url,
                }

            discovered.append(game)
            qualified += 1

        log.info("%s RSS feed: %s entries, %s active free-to-keep games qualified", feed_name, len(items), qualified)

    log.info("External RSS discovery: %s configured feeds, %s qualified offers, complete=%s", len(feeds), len(discovered), complete)
    return discovered, complete


def _filter_gamerpower_itchio_records(
    aggregator_games: list[dict[str, Any]],
    verified_itch_games: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Keep GamerPower itch.io rows only when the current official product sale verifies."""
    kept: list[dict[str, Any]] = []
    rejected = 0
    for game in aggregator_games:
        if _platform_family(game.get("platform")) != "itch.io":
            kept.append(game)
            continue
        match = next(
            (
                official for official in verified_itch_games
                if _same_offer_campaign(game, official)
            ),
            None,
        )
        if match is None:
            rejected += 1
            log.warning(
                "GamerPower itch.io row rejected because no matching active 100%%-off downloadable game was verified on itch.io: %s (ends=%s)",
                game.get("title"), game.get("end_date"),
            )
            continue
        kept.append(game)
    log.info(
        "GamerPower itch.io verification: %s retained, %s rejected against the official live store",
        sum(1 for game in kept if _platform_family(game.get("platform")) == "itch.io"),
        rejected,
    )
    return kept, rejected


def fetch_all_games(
    api_key: str | None,
    *,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Fetch every store against one UTC instant, preserving partial source results."""
    run_now = now or datetime.now(timezone.utc)
    # Epic PC is read from Epic's official active-promotions feed below.
    platforms: tuple[str, ...] = ("Steam", "PlayStation", "Xbox")
    all_games: list[dict[str, Any]] = []
    seen_global: dict[str, dict[str, Any]] = {}
    all_complete = True

    def merge_records(records: list[dict[str, Any]], label: str) -> int:
        added = 0
        for game in records:
            key = game_key(game)
            existing = seen_global.get(key)
            matched_key = key
            if existing is None:
                # Providers use different IDs and publication timestamps for the
                # same store campaign. Match by canonical title + store + expiry
                # as a second line of duplicate protection.
                for candidate_key, candidate in seen_global.items():
                    if _same_offer_campaign(candidate, game):
                        existing = candidate
                        matched_key = candidate_key
                        break
            if existing is not None:
                retained_source = existing.get("source", "unknown")
                _merge_duplicate_offer(existing, game)
                log.info(
                    "Collapsed duplicate giveaway source into %s (incoming=%s, retained=%s)",
                    matched_key, game.get("source", "unknown"), existing.get("source", retained_source),
                )
                continue
            seen_global[key] = game
            all_games.append(game)
            added += 1
        log.info("Merged %s: %s received, %s unique new records", label, len(records), added)
        return added

    with requests.Session() as session:
        # Direct product monitors run first so known store exceptions are
        # checked before any broad/slow discovery source.
        try:
            watched_games, watched_complete = fetch_store_product_watchlist(session, now=run_now)
        except Exception:
            log.exception("Direct store product watchlist failed")
            watched_games, watched_complete = [], False
        all_complete = all_complete and watched_complete
        merge_records(watched_games, "Direct official store product watchlist")

        # FreeGameRadar offers separate platform filtering. If one store's
        # page parameter is broken, continue fetching the remaining stores.
        for platform in platforms:
            try:
                records, complete = _fetch_platform_games(session, api_key, platform)
            except Exception:
                all_complete = False
                log.exception("%s FreeGameRadar feed failed; continuing with the other stores", platform)
                continue
            all_complete = all_complete and complete
            merge_records(records, f"{platform} FreeGameRadar feed")

        # Epic PC giveaway source of truth: current zero-price BASE_GAME promotions.
        # Upcoming promotions are deliberately excluded until their start time.
        try:
            epic_pc_games, epic_pc_complete = fetch_epic_pc_games(session, now=run_now)
        except Exception:
            all_complete = False
            log.exception("Epic official PC promotions feed failed")
            epic_pc_games, epic_pc_complete = [], False
        all_complete = all_complete and epic_pc_complete
        merge_records(epic_pc_games, "Epic official PC promotions feed")

        # GamerPower's unfiltered /giveaways?type=game endpoint covers all
        # documented platforms in one request. It complements store-native
        # feeds and recovers product-level promotions omitted by Epic's list.
        try:
            all_platform_games, all_platform_complete = fetch_gamerpower_all_platform_games(session, now=run_now)
        except Exception:
            log.exception("GamerPower all-platform feed failed")
            all_platform_games, all_platform_complete = [], False
        all_complete = all_complete and all_platform_complete

        # itch.io entries from GamerPower are discovery candidates only. Verify
        # every such title against live itch.io data.json before allowing the
        # aggregator row into the combined catalogue.
        itch_priority_titles = [
            game.get("title", "")
            for game in all_platform_games
            if _platform_family(game.get("platform")) == "itch.io"
        ]
        try:
            itch_games, itch_complete = fetch_itchio_games(session, priority_titles=itch_priority_titles, now=run_now)
        except Exception:
            log.exception("itch.io active-sales feed failed")
            itch_games, itch_complete = [], False
        all_complete = all_complete and itch_complete
        verified_itch_games = [
            game for game in watched_games
            if _platform_family(game.get("platform")) == "itch.io"
        ] + itch_games
        verified_all_platform_games, rejected_itch_count = _filter_gamerpower_itchio_records(
            all_platform_games, verified_itch_games
        )
        merge_records(itch_games, "itch.io official active 100%-off sales")
        merge_records(verified_all_platform_games, "GamerPower all-platform feed (itch.io rows store-verified)")

        # STOVE's public product catalogue does not expose a documented giveaway
        # API. Discover candidate free GAME cards from its price monitor, then
        # require the official STOVE product page to confirm 100% off.
        try:
            stove_games, stove_complete = fetch_stove_games(session, now=run_now)
        except Exception:
            log.exception("STOVE discovery and verification failed")
            stove_games, stove_complete = [], False
        all_complete = all_complete and stove_complete
        merge_records(stove_games, "STOVE official-page-verified free games")

        # Independent RSS sources broaden discovery across platforms/devices.
        # Epic and STOVE RSS candidates still require official product-page checks.
        try:
            rss_games, rss_complete = fetch_free_game_rss_feeds(session, now=run_now)
        except Exception:
            log.exception("Independent free-game RSS discovery failed")
            rss_games, rss_complete = [], False
        all_complete = all_complete and rss_complete
        merge_records(rss_games, "Independent all-platform RSS feeds")

        # Epic mobile is a separate API; PC freeGames/promotions does not include
        # all Android/iOS giveaway listings.
        try:
            mobile_games, mobile_complete = fetch_epic_mobile_games(session, now=run_now)
        except Exception:
            log.exception("Epic mobile feeds failed")
            mobile_games, mobile_complete = [], False
        all_complete = all_complete and mobile_complete
        merge_records(mobile_games, "Epic mobile feeds")

        # Independent active-giveaway aggregator. Query type=game to exclude
        # loot/DLC/beta, and query platforms separately as documented.
        try:
            gamerpower_games, gamerpower_complete = fetch_gamerpower_mobile_games(session, now=run_now)
        except Exception:
            log.exception("GamerPower mobile fallback failed")
            gamerpower_games, gamerpower_complete = [], False
        all_complete = all_complete and gamerpower_complete
        merge_records(gamerpower_games, "GamerPower mobile feed")

        # GOG has its own GamerPower platform filter; mobile-only discovery
        # must not be expected to return desktop GOG giveaways.
        try:
            gog_games, gog_complete = fetch_gamerpower_gog_games(session, now=run_now)
        except Exception:
            log.exception("GamerPower GOG feed failed")
            gog_games, gog_complete = [], False
        all_complete = all_complete and gog_complete
        merge_records(gog_games, "GamerPower GOG feed")


    log.info(
        "Combined catalogue: %s unique records; all queried sources complete=%s",
        len(all_games), all_complete,
    )
    return all_games, all_complete



EPIC_PC_API_URL = "https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"


def _epic_offer_group(groups: Any) -> list[dict[str, Any]]:
    """Flatten Epic's grouped promotional offers without accepting malformed rows."""
    if not isinstance(groups, list):
        return []
    flattened: list[dict[str, Any]] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        offers = group.get("promotionalOffers")
        if isinstance(offers, list):
            flattened.extend(offer for offer in offers if isinstance(offer, dict))
    return flattened


def fetch_epic_pc_games(
    session: requests.Session,
    *,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Fetch only currently active, zero-price Epic BASE_GAME promotions."""
    from datetime import datetime, timezone

    country = os.getenv("EPIC_COUNTRY", "US").strip().upper() or "US"
    locale = os.getenv("EPIC_LOCALE", "en-US").strip() or "en-US"
    params = {"locale": locale, "country": country, "allowCountries": country}
    headers = {
        "Accept": "application/json",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "User-Agent": "Mozilla/5.0 (compatible; Telegram-Free-Games-Notifier/1.0)",
    }

    payload = None
    last_error: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = session.get(EPIC_PC_API_URL, params=params, headers=headers, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            candidate = response.json()
            if not isinstance(candidate, dict):
                raise RuntimeError("Epic promotions response is not a JSON object")
            payload = candidate
            break
        except (requests.RequestException, ValueError, RuntimeError) as exc:
            last_error = exc
            if attempt == MAX_RETRIES:
                break
            wait = min(2 ** attempt, 30)
            log.warning("Epic PC promotions request failed (%s); retrying in %ss", exc, wait)
            time.sleep(wait)

    if payload is None:
        raise RuntimeError(f"Could not fetch Epic PC promotions after {MAX_RETRIES} attempts: {last_error}")

    catalog = (((payload.get("data") or {}).get("Catalog") or {}).get("searchStore") or {})
    elements = catalog.get("elements")
    if not isinstance(elements, list):
        raise RuntimeError("Epic promotions response has no data.Catalog.searchStore.elements array")

    now_at = now or datetime.now(timezone.utc)
    normalized: list[dict[str, Any]] = []
    rejected: dict[str, int] = {}

    for item in elements:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or item.get("name") or "Unknown").strip()
        if str(item.get("offerType") or "").upper() != "BASE_GAME":
            rejected["not_base_game"] = rejected.get("not_base_game", 0) + 1
            continue

        promotions = item.get("promotions") or {}
        if not isinstance(promotions, dict):
            continue
        active = []
        for offer in _epic_offer_group(promotions.get("promotionalOffers")):
            discount = offer.get("discountSetting") or {}
            try:
                discount_percent = float(discount.get("discountPercentage"))
            except (TypeError, ValueError):
                continue
            if discount_percent != 0:
                continue
            start_at = _parse_offer_datetime(offer.get("startDate"))
            end_at = _parse_offer_datetime(offer.get("endDate"))
            if start_at is None or end_at is None:
                rejected["invalid_window"] = rejected.get("invalid_window", 0) + 1
                continue
            if start_at <= now_at < end_at:
                active.append((start_at, end_at, offer))

        if not active:
            upcoming = _epic_offer_group(promotions.get("upcomingPromotionalOffers"))
            is_upcoming = False
            for offer in upcoming:
                discount = offer.get("discountSetting") or {}
                start_at = _parse_offer_datetime(offer.get("startDate"))
                try:
                    free_price = float(discount.get("discountPercentage")) == 0
                except (TypeError, ValueError):
                    free_price = False
                if free_price and start_at is not None and start_at > now_at:
                    is_upcoming = True
                    break
            reason = "upcoming_not_yet_free" if is_upcoming else "no_active_zero_price_promotion"
            rejected[reason] = rejected.get(reason, 0) + 1
            continue

        start_at, end_at, offer = min(active, key=lambda row: row[0])
        price = item.get("price") or {}
        total = price.get("totalPrice") if isinstance(price, dict) else {}
        total = total if isinstance(total, dict) else {}
        try:
            original_amount = float(total.get("originalPrice")) / 100
            final_amount = float(total.get("discountPrice")) / 100
        except (TypeError, ValueError):
            rejected["missing_price_metadata"] = rejected.get("missing_price_metadata", 0) + 1
            continue
        if original_amount <= 0 or final_amount != 0:
            rejected["not_paid_game_zero_price"] = rejected.get("not_paid_game_zero_price", 0) + 1
            continue

        catalog_ns = item.get("catalogNs") or {}
        mappings = catalog_ns.get("mappings", []) if isinstance(catalog_ns, dict) else []
        mappings = mappings if isinstance(mappings, list) else []
        page_slug = next(
            (str(mapping.get("pageSlug")).strip() for mapping in mappings
             if isinstance(mapping, dict) and mapping.get("pageSlug")),
            "",
        )
        if not page_slug:
            page_slug = str(item.get("productSlug") or "").split("/", 1)[0]
        if not page_slug:
            rejected["missing_store_slug"] = rejected.get("missing_store_slug", 0) + 1
            continue

        images = item.get("keyImages") or []
        image_url = next(
            (valid_http_url(image.get("url")) for image in images
             if isinstance(image, dict) and valid_http_url(image.get("url"))),
            None,
        )
        identifier = str(item.get("id") or item.get("productSlug") or page_slug)
        log.info(
            "Epic PC qualified %s: original=%s, final=%s, starts=%s, ends=%s, slug=%s",
            title, original_amount, final_amount,
            start_at.isoformat().replace("+00:00", "Z"),
            end_at.isoformat().replace("+00:00", "Z"), page_slug,
        )
        normalized.append({
            "title": title,
            "description": str(item.get("description") or ""),
            "platform": "Epic",
            "game_id": identifier,
            "id": identifier,
            "is_free": True,
            "original_price": original_amount,
            "final_price": 0,
            "discount_price": 0,
            "discount_percent": 100,
            "currency": total.get("currencyCode"),
            "start_date": start_at.isoformat().replace("+00:00", "Z"),
            "end_date": end_at.isoformat().replace("+00:00", "Z"),
            "game_url": f"https://store.epicgames.com/{locale}/p/{page_slug}",
            "image_url": image_url,
            "type": "BASE_GAME",
            "offer_type": "BASE_GAME",
            "source": "Epic Games Store official PC promotions",
            "source_url": "https://store.epicgames.com/free-games",
            "epic_offer_id": str(offer.get("id") or ""),
        })

    log.info(
        "Epic official PC feed: %s catalog items, %s currently free paid BASE_GAME offer(s); exclusions=%s",
        len(elements), len(normalized), json.dumps(rejected, sort_keys=True),
    )
    return normalized, True


def _offer_start_value(game: dict[str, Any]) -> Any:
    """Return the best available timestamp identifying this specific giveaway."""
    return (
        game.get("start_date") or game.get("startDate")
        or game.get("offer_start_date") or game.get("offerStartDate")
        or game.get("promotion_start_date") or game.get("promotionStartDate")
        or game.get("free_from") or game.get("freeFrom")
        or game.get("offer_started_at") or game.get("starts_at")
        or game.get("created_at") or game.get("createdAt")
    )


def game_key(game: dict[str, Any]) -> str:
    """Use one title+expiry key for mobile giveaway campaigns across providers."""
    platform = str(game.get("platform") or "Unknown").strip().casefold()
    source = _normalised_text(game.get("source"))
    title_value = game.get("title")
    normalized_platform = _normalised_text(platform)
    is_mobile = (
        "mobile" in source
        or any(token in normalized_platform.split() for token in ("android", "ios", "mobile"))
        or any(token in _normalised_text(title_value).split() for token in ("android", "ios", "mobile"))
    )

    if is_mobile:
        identifier = _canonical_game_title(title_value)
        end_value = (
            game.get("end_date") or game.get("endDate")
            or game.get("offer_end_date") or game.get("offerEndDate")
            or game.get("free_until") or game.get("freeUntil")
            or game.get("expires_at") or game.get("ends_at")
        )
        end_at = _parse_offer_datetime(end_value, date_only_end=True)
        if end_at is not None:
            return f"mobile:{identifier}:until:{end_at.date().isoformat()}"
        start_at = _parse_offer_datetime(_offer_start_value(game))
        if start_at is not None:
            return f"mobile:{identifier}:offer:{start_at.isoformat(timespec='seconds').replace('+00:00', 'Z')}"
        return f"mobile:{identifier}"

    identifier = str(game.get("game_id") or game.get("id") or "").strip()
    if not identifier:
        identifier = _normalised_text(title_value)
    if not identifier:
        raise ValueError("Game record has no usable game_id, id, or title")
    start_at = _parse_offer_datetime(_offer_start_value(game))
    if start_at is not None:
        offer_start = start_at.isoformat(timespec="seconds").replace("+00:00", "Z")
        return f"{platform}:{identifier}:offer:{offer_start}"
    return f"{platform}:{identifier}"

def legacy_game_key(game: dict[str, Any]) -> str:
    """Return the pre-offer-tracking key for existing state migration."""
    platform = str(game.get("platform") or "Unknown").strip().casefold()
    identifier = str(game.get("game_id") or game.get("id") or "").strip()
    if not identifier:
        identifier = re.sub(r"\s+", " ", str(game.get("title") or "").strip()).casefold()
    if not identifier:
        raise ValueError("Game record has no usable game_id, id, or title")
    return f"{platform}:{identifier}"


def load_state() -> set[str]:
    if not STATE_PATH.exists():
        return set()
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        keys = data.get("seen", []) if isinstance(data, dict) else []
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            raise ValueError("State file must contain a 'seen' array of strings")

        seen = set(keys)
        historical_mobile_keys = (
            "mobile:chants of sennaar mobile giveaway:until:2026-11-12",
            "mobile:chants of sennaar mobile:until:2026-11-12",
            "mobile:chants of sennaar:until:2026-11-12",
        )
        historical_campaigns = {
            # Chants of Sennaar source-title variants posted during the earlier
            # Epic/GamerPower duplicate bug.
            "mobile:chants of sennaar mobile giveaway:until:2026-11-12": "mobile:chants of sennaar:until:2026-11-12",
            "mobile:chants of sennaar mobile:until:2026-11-12": "mobile:chants of sennaar:until:2026-11-12",
            "mobile:chants of sennaar:until:2026-11-12": "mobile:chants of sennaar:until:2026-11-12",
            # Knightica was previously posted using two source-dependent titles.
            "mobile:knightica epic games giveaway:until:2026-11-19": "mobile:knightica:until:2026-11-19",
            "mobile:knightica epic games:until:2026-11-19": "mobile:knightica:until:2026-11-19",
            "mobile:knightica:until:2026-11-19": "mobile:knightica:until:2026-11-19",
        }
        for old_key, canonical_key in historical_campaigns.items():
            if old_key in seen and canonical_key not in seen:
                seen.add(canonical_key)
                log.info("Migrated historical mobile giveaway key %s -> %s", old_key, canonical_key)

        if any(key in seen for key in historical_mobile_keys):
            canonical_key = "mobile:chants of sennaar:until:2026-11-12"
            if canonical_key not in seen:
                seen.add(canonical_key)
                log.info(
                    "Migrated historical Chants of Sennaar mobile giveaway markers to the canonical campaign key"
                )
        return seen
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise RuntimeError(f"Cannot read duplicate state at {STATE_PATH}: {exc}") from exc


def save_state(seen: set[str]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    if len(seen) > MAX_STATE_KEYS:
        raise RuntimeError(f"Duplicate state exceeds safety limit ({MAX_STATE_KEYS}); refusing to discard history")
    temp = STATE_PATH.with_suffix(STATE_PATH.suffix + ".tmp")
    temp.write_text(
        json.dumps({"version": 1, "seen": sorted(seen)}, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    temp.replace(STATE_PATH)


def safe_text(value: Any) -> str:
    """Escape displayed data after trimming surrounding whitespace."""
    return html.escape(str(value or "").strip(), quote=False)


def escape_text(value: Any) -> str:
    """Escape text without altering intentional spaces in formatted templates."""
    return html.escape(str(value or ""), quote=False)


def enabled(field: str) -> bool:
    return bool(config.DISPLAY_FIELDS.get(field, False))


def _format_footer_html_links(value: str) -> str:
    """Convert supported user-friendly footer links into Telegram HTML."""
    # Markdown links, including a prefix such as "Powered By ".
    pattern = re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+|t\.me/[^\s)]+)\)")
    parts: list[str] = []
    cursor = 0
    for match in pattern.finditer(value):
        # Keep all configured text. Trim only the separator at the join between
        # plain text and the anchor, then add exactly one space when needed.
        prefix = value[cursor:match.start()]
        if prefix:
            parts.append(escape_text(prefix.rstrip()))
            if prefix[-1].isspace():
                parts.append(" ")
        target = match.group(2)
        if target.startswith("t.me/"):
            target = "https://" + target
        parts.append(telegram_link(target, match.group(1)))
        cursor = match.end()
    if not parts:
        return safe_text(value)
    parts.append(escape_text(value[cursor:]))
    return "".join(parts)


def telegram_link(url: str, label: str) -> str:
    return f'<a href="{html.escape(url, quote=True)}">{safe_text(label)}</a>'


def format_footer_line(value: str) -> str:
    """Support plain text, Markdown links, and legacy t.me shorthand."""
    value = str(value or "").strip()
    if not value:
        return ""
    return _format_footer_html_links(value)


def footer_lines() -> list[str]:
    lines = []
    if str(config.TELEGRAM_CHANNEL_TAG).strip():
        lines.append(format_footer_line(config.TELEGRAM_CHANNEL_TAG))
    if str(config.TELEGRAM_FOOTER).strip():
        lines.append(format_footer_line(config.TELEGRAM_FOOTER))
    return lines


def formatted_optional_fields(game: dict[str, Any]) -> list[str]:
    """Only show the platform as metadata; suppress pricing/category noise."""
    if enabled("platform") and game.get("platform"):
        return [f"🎮 <b>Platform:</b> {safe_text(game['platform'])}"]
    return []


def valid_http_url(value: Any) -> str | None:
    url = str(value or "").strip()
    if not url:
        return None
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.netloc or any(ch.isspace() for ch in url):
        return None
    return url


def _caption_blocks(game: dict[str, Any]) -> tuple[str, str, str]:
    """Return title, description and trailing fixed blocks in display order."""
    display_title = _canonical_game_title(game.get("title")) or "Untitled game"
    title = f"<b>{safe_text(display_title.title() if display_title.islower() else display_title)}</b>"
    description = safe_text(str(game.get("description") or "").strip()) if enabled("description") else ""

    blocks: list[str] = []
    platform = formatted_optional_fields(game)
    if platform:
        blocks.append("\n".join(platform))

    game_url = valid_http_url(game.get("game_url"))
    if game_url:
        blocks.append(f'🔗 <a href="{html.escape(game_url, quote=True)}">Get the game</a>')

    end_date = (
        game.get("end_date") or game.get("endDate")
        or game.get("offer_end_date") or game.get("offerEndDate")
        or game.get("free_until") or game.get("freeUntil")
        or game.get("claim_end_date") or game.get("claimEndDate")
        or game.get("promotion_end_date") or game.get("promotionEndDate")
        or game.get("offer_expires_at") or game.get("expires_at")
        or game.get("expiration_date") or game.get("expiry_date")
        or game.get("expire_date") or game.get("offer_expires")
        or game.get("valid_until") or game.get("end_at")
        or game.get("ends_at")
    )
    if end_date:
        blocks.append(f"⏳ <b>Free until:</b> {format_offer_expiry(end_date)}")

    footer = footer_lines()
    if footer:
        blocks.append("\n".join(footer))
    return title, description, "\n\n".join(blocks)


def fixed_caption_parts(game: dict[str, Any]) -> tuple[str, str]:
    title, description, trailing = _caption_blocks(game)
    fixed = title + ("\n\n" + trailing if trailing else "")
    return fixed, description


def visible_text_length(text: str) -> int:
    """Count visible text in HTML-formatted content using Telegram UTF-16 units."""
    without_tags = re.sub(r"<[^>]*>", "", text)
    visible = html.unescape(without_tags)
    return len(visible.encode("utf-16-le")) // 2


def trim_description_to_fit(description: str, fixed_caption: str, limit: int) -> str:
    """Keep complete sentences within the rendered character budget."""
    if not description:
        return ""
    separator = "\n\n" if fixed_caption else ""
    remaining = limit - visible_text_length(fixed_caption) - visible_text_length(separator)
    if remaining <= 0:
        return ""
    best_end = -1
    for match in re.finditer(r"\.", description):
        candidate = description[:match.end()]
        if visible_text_length(candidate) <= remaining:
            best_end = match.end()
        else:
            break
    if best_end >= 0:
        return description[:best_end].rstrip()
    if visible_text_length(description) <= remaining:
        return description
    return ""


def compose_message(game: dict[str, Any], limit: int) -> str:
    title, description, trailing = _caption_blocks(game)
    fixed = title + ("\n\n" + trailing if trailing else "")
    shortened = trim_description_to_fit(description, fixed, limit)
    if shortened:
        result = title + "\n\n" + shortened
        if trailing:
            result += "\n\n" + trailing
        return result
    return fixed


async def send_one(client: TelegramClient, channel: str, game: dict[str, Any]) -> None:
    title = str(game.get("title") or "Untitled game")
    image_url = valid_http_url(game.get("image_url")) if enabled("image") else None

    if image_url:
        caption = compose_message(game, MAX_PHOTO_CAPTION)
        if visible_text_length(caption) > MAX_PHOTO_CAPTION:
            raise ValueError(f"Photo caption for {title} exceeds {MAX_PHOTO_CAPTION} Telegram UTF-16 characters")
        try:
            # Only fall back when the photo operation clearly failed before
            # delivery. Retrying as text after an ambiguous network error can
            # create a duplicate post if Telegram accepted the original upload.
            await client.send_file(channel, image_url, caption=caption, parse_mode="html", force_document=False)
            return
        except FloodWaitError:
            raise
        except (ValueError, TypeError) as exc:
            log.warning("Photo payload rejected for %s (%s); falling back to text", title, exc)

    message = compose_message(game, MAX_TEXT_MESSAGE)
    if visible_text_length(message) > MAX_TEXT_MESSAGE:
        raise ValueError(f"Text message for {title} exceeds Telegram's message limit after trimming")
    await client.send_message(channel, message, parse_mode="html", link_preview=False)


def _normalised_text(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).strip()


def format_offer_expiry(value: Any) -> str:
    """Render an offer expiry as YYYY-MM-DD HH:MM UTC without ISO noise."""
    from datetime import datetime, timezone

    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = _parse_offer_datetime(value, date_only_end=True)

    if parsed is None:
        return safe_text(value)

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    parsed = parsed.astimezone(timezone.utc)
    return parsed.strftime("%Y-%m-%d %H:%M UTC")


def _parse_offer_datetime(value: Any, date_only_end: bool = False):
    from datetime import datetime, timezone

    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            # Some APIs return Unix milliseconds instead of seconds.
            timestamp = value / 1000 if value > 10_000_000_000 else value
            return datetime.fromtimestamp(timestamp, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None

    raw = str(value).strip()
    if not raw:
        return None

    # A date-only end date represents the full calendar day, not midnight at
    # its beginning. Start dates keep the normal midnight interpretation.
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        try:
            parsed = datetime.strptime(raw, "%Y-%m-%d")
            if date_only_end:
                parsed = parsed.replace(hour=23, minute=59, second=59)
        except ValueError:
            return None
    else:
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            normalized_raw = re.sub(r"\s+at\s+", " ", raw, flags=re.I)
            normalized_raw = re.sub(r"\s+UTC$", "", normalized_raw, flags=re.I)
            formats = (
                "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%d %H:%M",
                "%d-%m-%Y",
                "%m/%d/%Y %I:%M %p UTC",
                "%m/%d/%Y %I:%M %p",
                "%b %d, %Y %I:%M %p UTC",
                "%B %d, %Y %I:%M %p UTC",
                "%b %d, %Y",
                "%B %d, %Y",
            )
            for fmt in formats:
                try:
                    parsed = datetime.strptime(normalized_raw, fmt)
                    break
                except ValueError:
                    continue
            else:
                return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def eligibility_rejection_reason(game: dict[str, Any], now=None) -> str:
    """Explain the first reason an API record is excluded."""
    if not isinstance(game, dict):
        return "malformed_record"

    # FreeGameRadar is not authoritative for Epic PC giveaways. Epic mobile is
    # classified separately by _platform_family and is checked against Claim states.
    source = _normalised_text(game.get("source"))
    platform = _platform_family(game.get("platform"))
    if platform == "epic" and not (
        "epic games store official pc promotions" in source
        or "gamerpower all platform full game giveaway" in source
        or "epic games store official product page verified 100 off" in source
    ):
        return "epic_offer_not_verified_by_official_store"
    if platform == "stove" and "stove official product page verified 100 off" not in source:
        return "stove_offer_not_verified_by_official_store"

    is_free_value = game.get("is_free")
    is_free = (
        is_free_value
        if isinstance(is_free_value, bool)
        else str(is_free_value or "").strip().casefold() in {"1", "true", "yes", "y"}
    )
    if not is_free:
        return "is_free_false_or_missing"

    from datetime import datetime, timezone
    now_at = now or datetime.now(timezone.utc)
    if now_at.tzinfo is None:
        now_at = now_at.replace(tzinfo=timezone.utc)
    now_utc = now_at.astimezone(timezone.utc)

    end_value = (
        game.get("end_date") or game.get("endDate")
        or game.get("offer_end_date") or game.get("offerEndDate")
        or game.get("free_until") or game.get("freeUntil")
        or game.get("claim_end_date") or game.get("claimEndDate")
        or game.get("promotion_end_date") or game.get("promotionEndDate")
        or game.get("offer_expires_at") or game.get("expires_at")
        or game.get("expiration_date") or game.get("expiry_date")
        or game.get("expire_date") or game.get("offer_expires")
        or game.get("valid_until") or game.get("end_at")
        or game.get("ends_at")
    )
    end_at = _parse_offer_datetime(end_value, date_only_end=True)
    stove_verified_without_published_expiry = (
        platform == "stove"
        and "stove official product page verified 100 off" in source
        and not end_value
    )
    if end_at is None and not stove_verified_without_published_expiry:
        return "missing_or_unparseable_expiry"
    if end_at is not None and end_at <= now_utc:
        return "offer_expired"

    # Do not post upcoming giveaways merely because an aggregator sets is_free
    # before its promotion start. created_at is deliberately not used as a start.
    start_value = (
        game.get("start_date") or game.get("startDate")
        or game.get("offer_start_date") or game.get("offerStartDate")
        or game.get("promotion_start_date") or game.get("promotionStartDate")
        or game.get("free_from") or game.get("freeFrom")
        or game.get("offer_started_at") or game.get("starts_at")
    )
    start_at = _parse_offer_datetime(start_value)
    if start_at is not None and start_at > now_utc:
        return "offer_not_started"

    final_value = (
        game.get("final_price") if game.get("final_price") not in (None, "")
        else game.get("finalPrice") if game.get("finalPrice") not in (None, "")
        else game.get("discount_price") if game.get("discount_price") not in (None, "")
        else game.get("discountPrice")
    )
    if final_value not in (None, "") and _parse_price_display(final_value) != 0:
        return "final_price_not_zero"

    original = (
        game.get("original_price") or game.get("originalPrice")
        or game.get("regular_price") or game.get("regularPrice")
        or game.get("retail_price") or game.get("retailPrice")
        or game.get("worth")
    )
    original_amount = _parse_price_display(original)
    if original_amount <= 0:
        return "missing_positive_original_price"

    def flatten(value: Any) -> str:
        if isinstance(value, dict):
            return " ".join(flatten(v) for v in value.values())
        if isinstance(value, (list, tuple, set)):
            return " ".join(flatten(v) for v in value)
        return _normalised_text(value)

    searchable = " ".join(
        flatten(game.get(field))
        for field in (
            "type", "offer_type", "offerType", "access_type", "entitlement_type",
            "subscription", "subscription_name", "availability_type",
            "included_with", "included_in", "is_subscription", "description",
        )
    )
    excluded_phrases = (
        "game pass", "xbox game pass", "pc game pass", "playstation plus",
        "ps plus", "included with subscription", "included in subscription",
        "subscription required", "requires subscription", "subscription only",
        "subscription catalogue", "subscription catalog",
        "included with", "included in pass",
        "game catalog", "game catalogue", "permanently free",
    )
    if any(_normalised_text(term) in searchable for term in excluded_phrases):
        return "subscription_or_permanent_free_marker"
    if game.get("is_subscription") is True or game.get("subscription_included") is True:
        return "subscription_marker"
    has_subscription_marker = any(
        field in game
        for field in ("subscription", "subscription_name", "is_subscription", "subscription_included")
    )
    if has_subscription_marker and any(
        game.get(field) not in (None, "", False, 0)
        for field in ("subscription", "subscription_name")
    ):
        return "subscription_metadata"

    classification = " ".join(
        flatten(game.get(field))
        for field in ("category", "type", "offer_type", "offerType", "pricing_type", "availability_type", "description")
    )
    permanent_free_markers = ("free to play", "free to start", "free2play", "f2p", "permanently free")
    if any(_normalised_text(term) in classification for term in permanent_free_markers):
        return "free_to_play_marker"

    offer_classification = " ".join(
        flatten(game.get(field))
        for field in ("category", "type", "offer_type", "offerType", "pricing_type", "availability_type")
    )
    verified_steam_free_to_keep_dlc = (
        platform == "steam"
        and game.get("allow_free_to_keep_dlc") is True
        and "steam official product page verified 100 off free to keep dlc" in source
        and "dlc" in offer_classification
    )
    if "dlc" in offer_classification and not verified_steam_free_to_keep_dlc:
        return "non_standalone_game_offer"
    if any(term in offer_classification for term in ("loot", "beta", "in game")):
        return "non_standalone_game_offer"
    return "eligible"


def is_eligible_temporary_offer(game: dict[str, Any], now=None) -> bool:
    """Accept only active, time-limited, normally paid full games."""
    return eligibility_rejection_reason(game, now=now) == "eligible"


def _targeted_metadata_enrichment(
    session: requests.Session,
    api_key: str | None,
    games: list[dict[str, Any]],
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Enrich only verified eligible candidates, with a small lookup budget."""
    enriched = list(games)
    targets = [
        game for game in enriched
        if is_eligible_temporary_offer(game, now=now)
        and str(game.get("title") or "").strip()
        and (
            not game.get("description")
            or not game.get("image_url")
            or not game.get("game_url")
        )
    ]
    if not targets:
        log.info("Metadata enrichment: no eligible listings need descriptive fields")
        return enriched

    max_lookups = 10
    if len(targets) > max_lookups:
        log.warning(
            "Metadata enrichment capped at %s lookups; %s additional eligible rows keep their original metadata",
            max_lookups, len(targets) - max_lookups,
        )

    searched: set[tuple[str, str]] = set()
    for game in targets[:max_lookups]:
        title = str(game.get("title") or "").strip()
        display_platform = str(game.get("platform") or "").strip()
        family = _platform_family(display_platform)
        api_platforms = {
            "epic": "Epic",
            "steam": "Steam",
            "playstation": "PlayStation",
            "xbox": "Xbox",
        }
        platform = api_platforms.get(family)
        if platform is None:
            # The FGR catalogue is a PC/console catalogue; don't issue
            # unsupported Android/iOS searches for mobile-only listings.
            continue

        lookup_key = (_canonical_game_title(title), family)
        if lookup_key in searched:
            continue
        searched.add(lookup_key)
        try:
            records = fetch_game_search(session, api_key, title, platform)
        except Exception:
            log.exception("Metadata lookup failed for %s; leaving source row unchanged", title)
            continue

        match = next((record for record in records if _same_game_listing(game, record)), None)
        if not match:
            log.info(
                "Metadata lookup for %s returned %s results but no exact title/store match",
                title, len(records),
            )
            continue

        before = dict(game)
        game.update(merge_game_metadata(game, match))
        filled = [
            field for field in ("description", "image_url", "game_url")
            if before.get(field) in (None, "") and game.get(field) not in (None, "")
        ]
        log.info(
            "Metadata lookup enriched %s for %s: %s",
            len(filled), title, ", ".join(filled) or "no missing fields matched",
        )

    return enriched



async def run_notifier() -> None:
    api_key = os.getenv("FREEGAMERADAR_API_KEY", "").strip() or None
    api_id_text = required_env("TELEGRAM_API_ID")
    try:
        api_id = int(api_id_text)
    except ValueError as exc:
        raise RuntimeError("TELEGRAM_API_ID must be a numeric Telegram API ID") from exc
    api_hash = required_env("TELEGRAM_API_HASH")
    channel = required_env("TELEGRAM_CHANNEL")
    session_string = required_env("TELEGRAM_SESSION")

    run_now = datetime.now(timezone.utc)
    games, scan_complete = fetch_all_games(api_key, now=run_now)
    if not games:
        log.info("API returned an empty catalogue; leaving state untouched")
        if not scan_complete:
            raise RuntimeError("FreeGameRadar scan was partial and returned no records; retry next run.")
        return

    # Enrich source rows through the documented /games?search= endpoint
    # before eligibility filtering. Catalogue fields cannot create or alter
    # promotion dates, price or is_free state.
    with requests.Session() as metadata_session:
        games = _targeted_metadata_enrichment(metadata_session, api_key, games, now=run_now)

    current_games: dict[str, dict[str, Any]] = {}
    rejection_counts: dict[str, int] = {}
    for game in games:
        if is_eligible_temporary_offer(game, now=run_now):
            current_games[game_key(game)] = game
        else:
            reason = eligibility_rejection_reason(game, now=run_now)
            rejection_counts[reason] = rejection_counts.get(reason, 0) + 1
    log.info("Eligibility rejection breakdown: %s", json.dumps(rejection_counts, sort_keys=True))
    log.info(
        "Eligibility filter retained %s of %s API records; only active temporary paid-game offers qualify",
        len(current_games),
        len(games),
    )

    first_run = not STATE_PATH.exists()
    seen = load_state()

    if first_run and not config.SEND_EXISTING_ON_FIRST_RUN:
        if not scan_complete:
            raise RuntimeError(
                "First-run catalogue scan was partial; no baseline was written. Retry on the next run."
            )
        save_state(set(current_games))
        log.info("Initialized duplicate state with %s listings; first-run posting disabled", len(current_games))
        return

    # Offer-specific keys are authoritative. The old game-only key is kept
    # in state for history, but must not suppress a new offer with a new start
    # timestamp. The previously posted Flotsam offer is already represented by
    # its exact offer key in seen_games.json.
    new_games = [
        (key, game)
        for key, game in current_games.items()
        if key not in seen
    ]
    log.info(
        "Fetched %s API records; %s unique free offers; %s not yet posted; scan_complete=%s",
        len(games),
        len(current_games),
        len(new_games),
        scan_complete,
    )

    if not new_games:
        if first_run and scan_complete:
            save_state(set(current_games))
        if not scan_complete:
            # The source returned a repeated page, but every eligible offer we
            # actually received is already in persistent state. There is
            # nothing safe to deliver or mark seen, so this is a successful
            # no-op with an explicit warning, not a notifier failure.
            log.warning(
                "FreeGameRadar pagination was partial, but no unseen eligible offers were found "
                "in the records returned. State was left unchanged; the next scheduled run will retry."
            )
            return
        log.info("No new free games")
        return

    client = TelegramClient(StringSession(session_string), api_id, api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise RuntimeError("TELEGRAM_SESSION is invalid or expired; generate a fresh Telethon StringSession")

        failed_titles: list[str] = []
        for index, (key, game) in enumerate(new_games, start=1):
            title = str(game.get("title") or "Untitled game")
            posted = False
            for attempt in range(1, MAX_RETRIES + 1):
                try:
                    await send_one(client, channel, game)
                    posted = True
                    break
                except FloodWaitError as exc:
                    wait = max(int(exc.seconds), 1) + 1
                    log.warning("Telegram flood wait for %s; sleeping %ss", title, wait)
                    await asyncio.sleep(wait)
                except Exception:
                    if attempt == MAX_RETRIES:
                        log.exception("Giving up on %s for this run; it remains eligible for the next run", title)
                        break
                    wait = min(2 ** attempt, 60)
                    log.exception("Failed posting %s (attempt %s/%s); retrying in %ss", title, attempt, MAX_RETRIES, wait)
                    await asyncio.sleep(wait)

            if posted:
                seen.add(key)
                save_state(seen)
                log.info("Posted %s (%s/%s)", title, index, len(new_games))
            else:
                failed_titles.append(title)
            await asyncio.sleep(1)

        if failed_titles:
            preview = ", ".join(failed_titles[:10])
            more = f" (and {len(failed_titles) - 10} more)" if len(failed_titles) > 10 else ""
            raise RuntimeError(f"{len(failed_titles)} game(s) could not be delivered and remain pending: {preview}{more}")

        if not scan_complete:
            # A repeated page means discovery was incomplete, but does not undo
            # successful Telegram deliveries. Keep the run successful and make
            # the limitation visible as a warning so Actions reflects delivery.
            log.warning(
                "FreeGameRadar pagination was partial. Successfully delivered %s new listing(s); "
                "remaining pages will be retried on the next scheduled run.",
                len(new_games) - len(failed_titles),
            )
    finally:
        await client.disconnect()


def validate_config() -> None:
    if type(config.SEND_EXISTING_ON_FIRST_RUN) is not bool:
        raise ValueError("SEND_EXISTING_ON_FIRST_RUN must be True or False")
    if type(config.RUN_INTERVAL_HOURS) is not int or not 1 <= config.RUN_INTERVAL_HOURS <= 24:
        raise ValueError("RUN_INTERVAL_HOURS must be an integer from 1 to 24")
    if not isinstance(config.DISPLAY_FIELDS, dict):
        raise ValueError("DISPLAY_FIELDS must be a dictionary")
    for field in (*API_FIELDS, "image"):
        if field not in config.DISPLAY_FIELDS or type(config.DISPLAY_FIELDS[field]) is not bool:
            raise ValueError(f"DISPLAY_FIELDS['{field}'] must be True or False")


def main() -> int:
    try:
        validate_config()
        asyncio.run(run_notifier())
        return 0
    except Exception:
        log.exception("Notifier run failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
