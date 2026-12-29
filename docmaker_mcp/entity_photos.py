"""Resolve real photos for named people, places and products via Wikipedia/Wikimedia.

When a sentence explicitly names an entity (for example "Alan Turing" or
"Garry Kasparov"), generic stock footage is often a poor match.  This module
extracts those names and looks up the lead image of the matching Wikipedia
article (with a Commons fallback for pages whose lead image is a logo).  The
results use the normal provider item shape so the planner, footage cache,
renderer and credits can treat them like any other still.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

from . import config, providers

# Ambiguous or shortened names -> preferred Wikipedia article titles.  Routine
# proper names work without a hint because the phrase itself is queried directly.
ENTITY_TITLE_HINTS: dict[str, list[str]] = {
    "alan turing": ["Alan Turing"],
    "alexnet": ["AlexNet"],
    "deep blue": ["Deep Blue (chess computer)"],
    "garry kasparov": ["Garry Kasparov"],
    "alphago": ["AlphaGo"],
    "lee sedol": ["Lee Sedol"],
    "dartmouth college": ["Dartmouth College"],
    "dartmouth summer research project": ["Dartmouth workshop", "Dartmouth College"],
    "transformer": ["Transformer (deep learning)", "Transformer (deep learning architecture)"],
    "transformer architecture": ["Transformer (deep learning)", "Transformer (deep learning architecture)"],
    "herbert simon": ["Herbert A. Simon"],
    "herbert a. simon": ["Herbert A. Simon"],
    "allen newell": ["Allen Newell"],
}

_MONTHS = {
    "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december", "monday", "tuesday",
    "wednesday", "thursday", "friday", "saturday", "sunday",
}
_STOP_WORDS = {
    "a", "an", "the", "and", "or", "but", "for", "nor", "so", "yet", "as",
    "at", "by", "in", "of", "on", "to", "from", "with", "within", "without",
    "into", "onto", "over", "under", "about", "above", "across", "after",
    "against", "along", "among", "around", "before", "behind", "below",
    "beside", "between", "beyond", "during", "near", "through", "throughout",
    "toward", "towards", "upon", "while", "when", "where", "why", "how",
    "what", "who", "whom", "whose", "which", "that", "this", "these", "those",
    "it", "its", "he", "she", "his", "her", "they", "their", "we", "our",
    "you", "your", "i", "my", "me", "us", "one", "two", "three", "four",
    "five", "six", "seven", "eight", "nine", "ten", "first", "second", "third",
    "many", "most", "some", "all", "each", "every", "both", "few", "more",
    "less", "other", "another", "such", "same", "different", "new", "old",
    "early", "earliest", "late", "later", "modern", "ancient", "human",
    "is", "are", "was", "were", "be", "been", "being", "has", "have",
    "had", "do", "does", "did", "can", "could", "would", "should", "will",
    "may", "might", "must", "not", "no", "yes", "if", "then", "than",
    "there", "here", "now", "today", "tomorrow", "yesterday", "soon", "still",
    "even", "only", "just", "also", "perhaps", "maybe", "indeed", "instead",
    "rather", "together", "however", "meanwhile", "although", "because",
    "since", "until", "unless", "whether", "like",
}
_STOP_PHRASES = {
    "artificial intelligence", "machine learning", "deep learning",
    "neural network", "neural networks", "computer science", "silicon valley",
    "united states", "united states of america", "united kingdom",
    "world war", "world war i", "world war ii", "cold war", "cold war era",
    "industrial revolution", "digital revolution", "information age",
    "new york", "new york city", "los angeles", "san francisco",
    "twentieth century", "twenty first century", "21st century", "20th century",
}
_BAD_FILE_WORDS = (
    "logo", "shield", "icon", "flag", "wordmark", "seal", "crest", "emblem",
    "commons-logo", "question", "search", "edit", "ambox", "wikidata", "wiki",
    "symbol", "coat of arms",
)
_GOOD_FALLBACK_WORDS = (
    "campus", "hall", "library", "building", "college", "university", "museum",
    "console", "control room", "computer", "mainframe", "portrait", "photo",
)

_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9'’\-]*")
_ENTITY_FETCH_LOCK = threading.Lock()


def _norm_title(title: str) -> str:
    return re.sub(r"[_\s]+", " ", urllib.parse.unquote(str(title or ""))).strip().lower()


def _clean_token(raw: str) -> str:
    token = raw.strip("'’-")
    token = re.sub(r"['’]s$", "", token, flags=re.IGNORECASE)
    return token.strip("'’-")


def _sentence_start(text: str, offset: int) -> bool:
    i = offset - 1
    while i >= 0 and text[i].isspace():
        i -= 1
    return i < 0 or text[i] in '.!?"\u201d\u2019)]'


def _extract_from_part(text: str, *, is_query: bool) -> list[tuple[int, str]]:
    """Return (character offset, phrase) pairs for proper-name candidates in one text."""
    if not text:
        return []
    tokens: list[tuple[str, int, int, bool]] = []
    for m in _TOKEN_RE.finditer(text):
        raw = m.group(0)
        cleaned = _clean_token(raw)
        if not cleaned:
            continue
        core = cleaned
        lower = core.lower()
        camel = bool(re.search(r"[a-z][A-Z]", core))
        acronym = core.isupper() and len(core) >= 2 and core.isalpha()
        capitalized = core[0].isupper()
        stop = lower in _STOP_WORDS or lower in _MONTHS
        if not (camel or acronym or (capitalized and not stop)):
            continue
        tokens.append((core, m.start(), m.end(), _sentence_start(text, m.start())))

    # Group adjacent proper-shaped words (only whitespace/hyphen/apostrophe between).
    runs: list[list[tuple[str, int, int, bool]]] = []
    current: list[tuple[str, int, int, bool]] = []
    last_end = -1
    for item in tokens:
        _, start, end, _ = item
        if current and start > last_end:
            gap = text[last_end:start]
            if not re.fullmatch(r"[\s\-–—'’]+", gap):
                runs.append(current)
                current = []
        current.append(item)
        last_end = end
    if current:
        runs.append(current)

    out: list[tuple[int, str]] = []
    for run in runs:
        if len(run) == 1:
            core, start, _, sent_start = run[0]
            camel = bool(re.search(r"[a-z][A-Z]", core))
            acronym = core.isupper() and len(core) >= 2 and core.isalpha()
            if not is_query and sent_start and not (camel or acronym):
                continue
            # Single ordinary capitalized words are too noisy for stock/photo lookup;
            # keep CamelCase products (AlexNet, AlphaGo) and long acronyms (IBM, NASA).
            if camel or (acronym and len(core) >= 3):
                out.append((start, core))
            continue
        n = len(run)
        if n <= 4:
            out.append((run[0][1], " ".join(x[0] for x in run)))
        else:
            # Long runs are usually a name followed by other capitalized words;
            # keep adjacent 4-word windows rather than every noisy sub-phrase.
            for start_i in range(0, n - 3):
                part = run[start_i:start_i + 4]
                out.append((part[0][1], " ".join(x[0] for x in part)))
        # Keep CamelCase products inside a run (e.g. "Google's AlphaGo" should
        # still yield "AlphaGo"); plain acronyms like IBM stay part of their phrase.
        for core, start, _, sent_start in run:
            camel = bool(re.search(r"[a-z][A-Z]", core))
            if not is_query and sent_start and not camel:
                continue
            if camel:
                out.append((start, core))
    return out


def extract_entities(text: str, query: str = "") -> list[str]:
    """Extract ordered proper-name candidates from sentence text and search query."""
    scored: dict[str, dict[str, Any]] = {}
    for source, weight in ((text, 1), (query, 0)):
        for offset, phrase in _extract_from_part(source or "", is_query=(weight == 0)):
            phrase = re.sub(r"\s+", " ", phrase).strip(" .,:;")
            if not phrase:
                continue
            low = phrase.lower()
            if low in _STOP_PHRASES:
                continue
            terms = _tokens(phrase)
            if not terms or terms <= _STOP_WORDS:
                continue
            info = scored.setdefault(
                low,
                {"phrase": phrase, "in_text": False, "in_query": False, "offset": 10**9, "n": len(terms)},
            )
            if weight == 1:
                info["in_text"] = True
                info["offset"] = min(int(info["offset"]), offset)
            else:
                info["in_query"] = True
                if not info["in_text"]:
                    info["offset"] = min(int(info["offset"]), 1000 + offset)
    # Allow known hint phrases even when grammar rules skip a lone capitalized
    # concept (e.g. "the Transformer architecture" or "Deep Blue").
    combined = f"{text or ''} {query or ''}".lower()
    for hint in ENTITY_TITLE_HINTS:
        if hint in scored:
            continue
        m = re.search(r"(?<![a-z0-9])" + re.escape(hint) + r"(?![a-z0-9])", combined)
        if not m:
            continue
        in_text = bool(re.search(r"(?<![a-z0-9])" + re.escape(hint) + r"(?![a-z0-9])", (text or "").lower()))
        in_query = bool(re.search(r"(?<![a-z0-9])" + re.escape(hint) + r"(?![a-z0-9])", (query or "").lower()))
        scored[hint] = {
            "phrase": hint,
            "in_text": in_text,
            "in_query": in_query,
            "offset": m.start() if in_text else 1000 + m.start(),
            "n": max(1, len(hint.split())),
        }
    ordered = sorted(
        scored.values(),
        key=lambda x: (
            0 if (x["in_text"] and x["in_query"]) else (1 if x["in_text"] else 2),
            int(x["offset"]),
            -int(x["n"]),
            len(x["phrase"]),
        ),
    )
    return [x["phrase"] for x in ordered[:12]]


def _tokens(text: str) -> set[str]:
    return {t.lower() for t in re.findall(r"[A-Za-z0-9]+", str(text or "")) if len(t) > 1}


def _cache_dir() -> Path:
    p = config.CACHE_DIR / "entity_photos"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _cache_key(entities: list[str]) -> str:
    raw = "|".join(sorted({e.lower() for e in entities}))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _read_cache(entities: list[str]) -> list[dict[str, Any]] | None:
    try:
        p = _cache_dir() / f"{_cache_key(entities)}.json"
        if not p.exists():
            return None
        ttl = config.env_float("DOCMAKER_ENTITY_CACHE_TTL", 7 * 86400.0, 0.0)
        if ttl > 0 and time.time() - p.stat().st_mtime > ttl:
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else None
    except Exception:  # noqa: BLE001
        return None


def _write_cache(entities: list[str], items: list[dict[str, Any]]) -> None:
    try:
        p = _cache_dir() / f"{_cache_key(entities)}.json"
        tmp = p.with_suffix(f".{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(items, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
    except Exception:  # noqa: BLE001
        pass


def _wiki_api(params: dict[str, Any], host: str, timeout: float) -> dict[str, Any]:
    with providers.search_budget("wikipedia", timeout=float(timeout)):
        return providers._get_json(
            f"https://{host}/w/api.php",
            params=params,
            headers={"User-Agent": providers.USER_AGENT},
            retries=1,
        )


def _is_bad_pageimage(file_name: str) -> bool:
    low = _norm_title(file_name)
    if not low:
        return True
    return any(w in low for w in _BAD_FILE_WORDS)


def _pick_fallback_file(image_titles: list[Any]) -> str | None:
    candidates: list[str] = []
    for raw in image_titles or []:
        title = str(raw.get("title") if isinstance(raw, dict) else raw or "")
        if not title.lower().endswith((".jpg", ".jpeg", ".png")):
            continue
        low = _norm_title(title)
        if any(w in low for w in _BAD_FILE_WORDS):
            continue
        if low.startswith(("file:flag", "file:map", "file:coat")):
            continue
        candidates.append(title)
    if not candidates:
        return None
    for word in _GOOD_FALLBACK_WORDS:
        for title in candidates:
            if word in _norm_title(title):
                return title
    return candidates[0]


def _commons_metadata(file_titles: list[str], timeout: float) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not file_titles:
        return out
    for start in range(0, len(file_titles), 20):
        batch = file_titles[start:start + 20]
        try:
            data = _wiki_api(
                {
                    "action": "query",
                    "format": "json",
                    "formatversion": "2",
                    "prop": "imageinfo",
                    "iiprop": "url|size|mime|extmetadata",
                    "iiurlwidth": "1920",
                    "titles": "|".join(batch),
                },
                "commons.wikimedia.org",
                min(float(timeout), 3.5),
            )
        except Exception:  # noqa: BLE001
            continue
        for p in ((data.get("query") or {}).get("pages") or []):
            if p.get("missing"):
                continue
            info = (p.get("imageinfo") or [{}])[0]
            out[_norm_title(str(p.get("title") or ""))] = info
    return out


_ENTITY_STATE = {"failures": 0, "open_until": 0.0}
_ENTITY_STATE_LOCK = threading.Lock()


def _entity_circuit_open() -> bool:
    now = time.time()
    with _ENTITY_STATE_LOCK:
        if _ENTITY_STATE["open_until"] > now:
            return True
        if _ENTITY_STATE["open_until"]:
            _ENTITY_STATE["open_until"] = 0.0
            _ENTITY_STATE["failures"] = 0
    return False


def _note_entity_fetch(success: bool) -> None:
    with _ENTITY_STATE_LOCK:
        if success:
            _ENTITY_STATE["failures"] = 0
            _ENTITY_STATE["open_until"] = 0.0
            return
        _ENTITY_STATE["failures"] = int(_ENTITY_STATE["failures"]) + 1
        if _ENTITY_STATE["failures"] >= 3:
            # Gentle local cooldown; do not block on a single slow request.
            _ENTITY_STATE["open_until"] = time.time() + 60.0
            _ENTITY_STATE["failures"] = 0


def _collect_requested(entities: list[str]) -> tuple[dict[str, set[str]], list[str]]:
    requested: dict[str, set[str]] = {}
    for phrase in entities:
        low = _norm_title(phrase)
        titles = ENTITY_TITLE_HINTS.get(low) or [phrase]
        for title in titles:
            requested.setdefault(title, set()).add(phrase)
    return requested, list(requested)


def _fetch_raw_items(all_entities: list[str], timeout: float) -> tuple[list[dict[str, Any]], bool, dict[str, set[str]]]:
    """Fetch lead/page photos for many entity candidates in one Wikipedia batch."""
    if not all_entities:
        return [], True, {}
    if _entity_circuit_open():
        return [], False, {}
    requested, all_titles = _collect_requested(all_entities)
    titles = all_titles[:45]
    if not titles:
        return [], True, requested
    timeout = max(1.0, float(timeout))
    try:
        data = _wiki_api(
            {
                "action": "query",
                "format": "json",
                "formatversion": "2",
                "redirects": "1",
                "prop": "pageimages|info|extracts",
                "inprop": "url",
                "piprop": "original|thumbnail|name",
                "pithumbsize": "1920",
                "pilicense": "any",
                "exintro": "1",
                "explaintext": "1",
                "exchars": "320",
                "exlimit": "max",
                "titles": "|".join(titles),
            },
            "en.wikipedia.org",
            timeout,
        )
        _note_entity_fetch(True)
    except Exception:  # noqa: BLE001
        _note_entity_fetch(False)
        return [], False, requested

    query = data.get("query") or {}
    norm_map = {_norm_title(x.get("from", "")): str(x.get("to") or "") for x in (query.get("normalized") or [])}
    redir_map = {_norm_title(x.get("from", "")): str(x.get("to") or "") for x in (query.get("redirects") or [])}
    final_to_titles: dict[str, list[str]] = {}
    for title in titles:
        cur = title
        for _ in range(4):
            k = _norm_title(cur)
            nxt = norm_map.get(k) or redir_map.get(k)
            if not nxt or nxt == cur:
                break
            cur = nxt
        final_to_titles.setdefault(_norm_title(cur), []).append(title)
        final_to_titles.setdefault(_norm_title(title), []).append(title)

    pages = query.get("pages") or []
    chosen: list[dict[str, Any]] = []
    need_fallback_pages: list[tuple[dict[str, Any], list[str]]] = []
    for p in pages:
        if p.get("missing"):
            continue
        page_title = str(p.get("title") or "")
        req_titles = final_to_titles.get(_norm_title(page_title)) or [page_title]
        pageimage = str(p.get("pageimage") or "")
        thumb = p.get("thumbnail") or {}
        original = p.get("original") or {}
        if pageimage and _is_bad_pageimage(pageimage):
            need_fallback_pages.append((p, req_titles))
            continue
        if not thumb and not original:
            continue
        chosen.append({"page": p, "file": pageimage, "fallback": False, "req_titles": req_titles})

    # Pages whose lead image is a logo/shield fall through to a page-media photo.
    if need_fallback_pages:
        try:
            fb_data = _wiki_api(
                {
                    "action": "query",
                    "format": "json",
                    "formatversion": "2",
                    "redirects": "1",
                    "prop": "images",
                    "imlimit": "40",
                    "titles": "|".join(str(p.get("title") or "") for p, _ in need_fallback_pages),
                },
                "en.wikipedia.org",
                min(timeout, 4.0),
            )
            by_title = {_norm_title(str(p.get("title") or "")): p for p in ((fb_data.get("query") or {}).get("pages") or [])}
            for p, req_titles in need_fallback_pages:
                fb_page = by_title.get(_norm_title(str(p.get("title") or "")))
                if not fb_page:
                    continue
                file_title = _pick_fallback_file(fb_page.get("images") or [])
                if file_title:
                    chosen.append({"page": p, "file": file_title, "fallback": True, "req_titles": req_titles})
        except Exception:  # noqa: BLE001
            pass

    for row in chosen:
        file_title = str(row.get("file") or "")
        row["file_title"] = file_title if file_title.lower().startswith("file:") else f"File:{file_title}"
    file_titles = list(dict.fromkeys(str(r["file_title"]) for r in chosen if r.get("file")))
    commons = _commons_metadata(file_titles, timeout)

    raw_items: list[dict[str, Any]] = []
    seen_files: set[str] = set()
    for row in chosen:
        p = row["page"]
        page_title = str(p.get("title") or "")
        info = commons.get(_norm_title(str(row.get("file_title") or ""))) or {}
        thumb = p.get("thumbnail") or {}
        original = p.get("original") or {}
        if row.get("fallback"):
            # Never fall back to the page's lead thumbnail here: it may be the
            # logo/shield we deliberately skipped.
            url = str(info.get("thumburl") or info.get("url") or "")
            width = int(info.get("thumbwidth") or info.get("width") or 0)
            height = int(info.get("thumbheight") or info.get("height") or 0)
        else:
            url = str(info.get("thumburl") or thumb.get("source") or info.get("url") or original.get("source") or "")
            width = int(info.get("thumbwidth") or info.get("width") or thumb.get("width") or original.get("width") or 0)
            height = int(info.get("thumbheight") or info.get("height") or thumb.get("height") or original.get("height") or 0)
        if not url:
            continue
        low_url = url.lower()
        if (low_url.endswith(".svg") or ".svg/" in low_url) and ".svg.png" not in low_url and "/thumb/" not in low_url:
            continue
        key = _norm_title(url)
        if key in seen_files:
            continue
        seen_files.add(key)
        meta = info.get("extmetadata") or {}
        license_short = providers._strip_html((meta.get("LicenseShortName") or {}).get("value") or "")
        artist = providers._strip_html((meta.get("Artist") or {}).get("value") or "")[:160]
        description = providers._strip_html(p.get("extract") or "")[:300]
        if not description:
            description = providers._strip_html((meta.get("ImageDescription") or {}).get("value") or "")[:300]
        page_url = str(info.get("descriptionurl") or p.get("fullurl") or "")
        preview = str(thumb.get("source") or info.get("thumburl") or url)
        raw_items.append(
            {
                "provider": "wikipedia",
                "id": f"wiki-{p.get('pageid') or _cache_key([page_title])[:8]}",
                "kind": "image",
                "title": page_title,
                "description": description,
                "tags": page_title,
                "duration": 0.0,
                "width": width,
                "height": height,
                "url": url,
                "preview": preview,
                "page_url": page_url,
                "license": f"Wikimedia Commons: {license_short}" if license_short else "Wikipedia / Wikimedia Commons (see page)",
                "author": artist,
                "watermark_free": True,
                "source": "wikipedia_pageimage",
                "entity_page": page_title,
                "_req_titles": list(row.get("req_titles") or []),
            }
        )
    return raw_items, True, requested


def _items_for_case(entities: list[str], raw_items: list[dict[str, Any]], requested: dict[str, set[str]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen_pages: set[tuple[Any, Any]] = set()
    for entity in entities:
        low = entity.lower()
        for raw in raw_items:
            req_titles = raw.get("_req_titles") or []
            matched = False
            for title in req_titles:
                phrases = requested.get(title) or set()
                if any(str(ph).lower() == low for ph in phrases):
                    matched = True
                    break
            if not matched:
                continue
            key = (raw.get("provider"), raw.get("id"))
            if key in seen_pages:
                continue
            seen_pages.add(key)
            item = dict(raw)
            item.pop("_req_titles", None)
            item["entity"] = entity
            # Preserve any cached license/author details when a cached case
            # already has richer metadata for the same page.
            out.append(item)
    return out


def lookup_many(
    cases: list[tuple[int, str, str]],
    orientation: str = "landscape",
    timeout: float | None = None,
) -> dict[int, list[dict[str, Any]]]:
    """Resolve entity photos for several (key, sentence, query) cases.

    Missing cases are gathered into one Wikipedia batch request so a whole
    project normally costs one pageimages call (plus optional fallback/metadata
    calls) instead of one request per sentence.
    """
    if not cases:
        return {}
    if str(config.env("DOCMAKER_ENTITY_PHOTOS", "1")).strip().lower() in ("0", "false", "off", "no"):
        return {key: [] for key, _, _ in cases}
    extracted = {key: extract_entities(text, query) for key, text, query in cases}
    result: dict[int, list[dict[str, Any]]] = {}
    pending: list[tuple[int, list[str]]] = []
    for key, entities in extracted.items():
        if not entities:
            result[key] = []
            continue
        cached = _read_cache(entities)
        if cached is not None:
            result[key] = cached
            continue
        pending.append((key, entities))
    if not pending:
        return result

    budget = float(timeout if timeout is not None else max(8.0, providers.provider_timeout("wikipedia")))
    with _ENTITY_FETCH_LOCK:
        still: list[tuple[int, list[str]]] = []
        for key, entities in pending:
            cached = _read_cache(entities)
            if cached is not None:
                result[key] = cached
            else:
                still.append((key, entities))
        if still:
            all_entities: list[str] = []
            for _, entities in still:
                for entity in entities:
                    if entity not in all_entities:
                        all_entities.append(entity)
            raw_items, ok, requested = _fetch_raw_items(all_entities, budget)
            for key, entities in still:
                if ok:
                    items = _items_for_case(entities, raw_items, requested)
                    _write_cache(entities, items)
                    result[key] = items
                else:
                    result[key] = []
    return result


def lookup_entity_photo(
    text: str,
    query: str = "",
    orientation: str = "landscape",
    timeout: float | None = None,
) -> list[dict[str, Any]]:
    """Find a real Wikipedia/Wikimedia photo for a named entity in the text/query."""
    return lookup_many([(0, text, query)], orientation=orientation, timeout=timeout).get(0, [])
