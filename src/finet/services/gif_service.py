"""GIF search and favourites for Fi.Servers.

Two ways to get GIFs, and the difference is worth understanding before changing
anything here:

**Keyless (the default, no setup).**  The **Wikimedia Commons** catalogue is the
only source that satisfies every constraint at once:

* no API key, no registration and no per-app quota to request;
* every hit is a *live* file — the alternative aggregator searches a crawl in
  which roughly half of the GIF entries have since been deleted, so a large
  share of its results 404 the moment they are clicked;
* each result carries per-file licence metadata, so the commercial-use filter
  is exact: non-commercial licences are dropped rather than assumed away;
* no attribution banner is required by this module (the creator and licence are
  still carried on each result and shown as a tooltip, which keeps even the
  CC-BY entries on the safe side).

The catch is that Commons is an *archive*: it is excellent for engravings,
diagrams and historical film, and poor for reaction GIFs.  No amount of ranking
work changes that — the material simply is not there.

**Keyed (the modern meme catalogue).**  **Giphy** is the provider to reach for:
it is the catalogue Discord itself uses, so it is exactly the reaction-GIF
experience the user expects, and Giphy hands out a *free* API key at
``developers.giphy.com`` with no credit card — the only setup the picker needs.
KLIPY is the alternative: after Google retired Tenor's public API on
2026-06-30, Tenor's users moved to Giphy or KLIPY, but KLIPY disabled *new* key
registration on 2026-01-13, so a fresh account can no longer obtain one.  A key
from either vendor is entered in Settings and :func:`set_api_key` hands it to
this module, so a normal user never has to touch an environment variable.

Giphy's integration terms require the search box to read *Search GIPHY* when
Giphy is the active catalogue; KLIPY's require *Search KLIPY*.  Both forbid
reordering or blending their results with another provider's, and both require
their media to be loaded straight from their URLs rather than cached or
re-hosted.  The picker honours the branding requirement, and a keyed catalogue
replaces the keyless chain outright rather than topping it up.

Nothing here talks to Qt: the service is a plain library so the picker can call
it from a worker thread.
"""
from __future__ import annotations

import html
import io
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import weakref
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional

from finet.core.config import DATA_DIR
from finet.storage.files import safe_token
from finet.version import VERSION

logger = logging.getLogger("finet.gifs")

_USER_AGENT = f"FiNet/{VERSION} (+https://finet.local)"

MAX_GIF_BYTES = 20 * 1024 * 1024

PREFERRED_GIF_BYTES = 6 * 1024 * 1024

HARD_GIF_BYTES = 10 * 1024 * 1024

COMFORTABLE_EDGE = 1600

TIMEOUT = 20.0

MAX_FAVOURITES = 500

MAX_PAGE_SIZE = 48

PREVIEW_FETCH_BYTES = 192 * 1024

CANDIDATE_FACTOR = 2.0
MAX_CANDIDATE_PAGES = 3
PROBE_WORKERS = 16

PROBE_BUDGET = 5.0

PROBE_TIMEOUT = 6.0


class GifUnavailable(RuntimeError):
    """The provider listed this GIF, but the file itself is gone."""


class GifAuthError(RuntimeError):
    """A keyed catalogue refused our key (401/403).

    Distinct from a rate limit or an outage because it is the one failure the
    user can fix, and because it must degrade to the keyless catalogue rather
    than leaving the picker empty: a wrong or expired key should cost the user
    the meme library, not every GIF in the app.
    """


@dataclass
class GifFrame:
    """A decoded still frame: packed RGB24, top-down, 3 bytes per pixel."""

    data: bytes
    width: int
    height: int


@dataclass
class GifResult:
    """One GIF, normalised across providers."""

    id: str
    title: str = ""
    url: str = ""
    preview: str = ""
    width: int = 0
    height: int = 0
    source: str = ""
    creator: str = ""
    license: str = ""
    filesize: int = 0
    local_path: str = ""

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, object]) -> "GifResult":
        known = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in (data or {}).items() if k in known})  # type: ignore[arg-type]

    def credit(self) -> str:
        """Human-readable attribution, shown as a tooltip rather than forced UI."""
        bits = [b for b in (self.creator, self.license.upper()) if b]
        return " · ".join(bits)


def _get_json(url: str) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        raw = response.read()
    return json.loads(raw.decode("utf-8", "replace"))


def _as_int(value: object, default: int = 0) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _oversized(result: "GifResult") -> bool:
    """True when this GIF is bigger than a server will accept inline.

    Such an entry is not removed — a query whose only hits are large scans
    should still show something — but it is pushed behind every sendable one.
    """
    return bool(result.filesize) and result.filesize > HARD_GIF_BYTES


def _decode_first_frame(data: bytes) -> Optional[GifFrame]:
    """Decode the first frame of an image/GIF entirely in memory.

    PyAV is optional: when it is missing (or the bytes are not a decodable
    image) the caller simply shows a placeholder instead of failing the search.
    """
    if not data:
        return None
    try:
        import av

        with av.open(io.BytesIO(data)) as container:
            stream = container.streams.video[0]
            for frame in container.decode(stream):
                array = frame.to_ndarray(format="rgb24")
                return GifFrame(data=array.tobytes(), width=int(array.shape[1]), height=int(array.shape[0]))
    except Exception as exc:  # noqa: BLE001 - a preview is best-effort
        logger.debug("first-frame decode failed: %s", exc)
    return None


_MIN_API_INTERVAL = {
    "commons": 0.30,
    "openverse": 1.0,
    "klipy": 0.40,
    "giphy": 0.40,
}
_DEFAULT_API_INTERVAL = 1.0
_throttle_lock = threading.Lock()
_last_api_call: Dict[str, float] = {}

_keys_lock = threading.Lock()

_cache_lock = threading.Lock()
_services: weakref.WeakSet["GifService"] = weakref.WeakSet()


def clear_cache() -> None:
    """Forget every cached search page (called when the provider key changes)."""
    with _cache_lock:
        services = list(_services)
    for svc in services:
        with svc._lock:
            svc._cache.clear()


def _throttle(provider: str = "") -> None:
    """Space requests to one provider, without serialising unrelated ones.

    This used to be a single global gate, so a search could not touch the
    second catalogue until a full second after the first one had finished —
    which was most of why the picker felt slow.
    """
    interval = _MIN_API_INTERVAL.get(provider, _DEFAULT_API_INTERVAL)
    with _throttle_lock:
        wait = interval - (time.monotonic() - _last_api_call.get(provider, 0.0))
        if wait > 0:
            time.sleep(wait)
        _last_api_call[provider] = time.monotonic()


def _fetch_prefix(url: str, max_bytes: int, timeout: float = TIMEOUT) -> bytes:
    """Fetch at most ``max_bytes`` from ``url`` using a ranged request.

    Servers that ignore ``Range`` simply return the whole body, which the read
    loop still truncates, so this is safe against both behaviours.
    """
    request = urllib.request.Request(
        url,
        headers={"User-Agent": _USER_AGENT, "Range": f"bytes=0-{max(1023, max_bytes - 1)}"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read(max_bytes)


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
_NON_COMMERCIAL_MARKERS = ("nc", "noncommercial", "non-commercial", "nd-nc")

_COMMONS_API = "https://commons.wikimedia.org/w/api.php"
_COMMONS_LICENSE_OK = ("cc0", "public domain", "cc by", "cc-by", "gfdl", "attribution")


def _commons_license_ok(short_name: str) -> bool:
    """True when a licence name permits commercial reuse."""
    text = (short_name or "").strip().lower()
    if not text:
        return False
    tokens = {t for t in text.replace("_", "-").replace(" ", "-").split("-") if t}
    if "nc" in tokens:
        return False
    if any(marker in text for marker in ("noncommercial", "non-commercial")):
        return False
    return any(marker in text for marker in _COMMONS_LICENSE_OK)


def _strip_html(value: str) -> str:
    """Commons metadata fields carry small HTML fragments; keep the text."""
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _clean_media_url(url: str) -> str:
    """Drop the tracking query Commons appends to direct file links."""
    raw = (url or "").strip()
    if "?" not in raw:
        return raw
    base, query = raw.split("?", 1)
    keep = [p for p in query.split("&") if p and not p.startswith(("utm_", "uselang="))]
    return base + ("?" + "&".join(keep) if keep else "")


def _search_commons(query: str, limit: int, page: int) -> List[GifResult]:
    """Keyless provider backed by a live, curated, freely licensed catalogue.

    Preferred over the aggregator because every hit is a file that exists right
    now — the aggregator's index is a crawl and roughly half of its GIF entries
    have since been deleted — and because it carries per-file licence metadata,
    which makes the commercial-use filter exact rather than best-effort.

    The response's ``query.pages`` is an object keyed by page id, so iterating
    it yields results in *arbitrary* order.  The search engine's ranking lives
    in each page's ``index`` field, and dropping it is what made the picker
    return engravings of 18th-century dances for "dance" while
    "Cat funny gif" — the top hit for "cat" — sat somewhere in the middle.
    Sorting by ``index`` restores the ranking, and it costs nothing.
    """
    params = {
        "action": "query",
        "format": "json",
        "generator": "search",
        "gsrsearch": f"filemime:image/gif {query}".strip(),
        "gsrnamespace": 6,
        "gsrlimit": max(1, min(50, limit)),
        "gsroffset": max(0, (max(1, page) - 1) * max(1, limit)),
        "prop": "imageinfo",
        "iiprop": "url|size|mime|extmetadata",
    }
    request = urllib.request.Request(
        _COMMONS_API + "?" + urllib.parse.urlencode(params),
        headers={"User-Agent": _USER_AGENT, "Accept": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        payload = json.loads(response.read().decode("utf-8", "replace"))

    ranked: List[tuple] = []
    for item in (payload.get("query") or {}).get("pages", {}).values():
        info = (item.get("imageinfo") or [{}])[0]
        if str(info.get("mime") or "").lower() != "image/gif":
            continue
        meta = info.get("extmetadata") or {}

        def field(name: str) -> str:
            entry = meta.get(name) or {}
            return _strip_html(entry.get("value", "") if isinstance(entry, dict) else "")

        if not _commons_license_ok(field("LicenseShortName")):
            continue
        url = _clean_media_url(str(info.get("url") or ""))
        if not url:
            continue
        title = re.sub(r"^File:", "", str(item.get("title") or "GIF"))
        ranked.append(
            (
                _as_int(item.get("index"), 999),
                GifResult(
                    id=f"wc:{item.get('pageid') or url}",
                    title=re.sub(r"\.gif$", "", title, flags=re.IGNORECASE) or "GIF",
                    url=url,
                    preview="",
                    width=_as_int(info.get("width")),
                    height=_as_int(info.get("height")),
                    source=str(info.get("descriptionurl") or ""),
                    creator=field("Artist") or field("Credit"),
                    license=field("LicenseShortName"),
                    filesize=_as_int(info.get("size")),
                ),
            )
        )
    ranked.sort(key=lambda pair: pair[0])
    return [result for _index, result in ranked]


_DEAD_THUMB_HOST = "api.openverse.org"
_DEAD_THUMB_SUFFIX = "/thumb/"


def _url_is_gif(url: str) -> bool:
    """True when ``url`` looks like a GIF, ignoring query strings and casing."""
    path = urllib.parse.urlsplit(url or "").path.lower()
    return path.endswith(".gif")


def _usable_preview(candidate: str, fallback_url: str) -> str:
    """Return a thumbnail URL only when it is not the broken Openverse proxy."""
    text = (candidate or "").strip()
    if not text:
        return ""
    if _DEAD_THUMB_HOST in text and text.rstrip("/").endswith(_DEAD_THUMB_SUFFIX.rstrip("/")):
        return ""
    if text == fallback_url:
        return ""
    return text


def _search_openverse(query: str, limit: int, page: int) -> List[GifResult]:
    """Keyless provider: openly licensed media, filtered to commercial use."""
    params = {
        "q": query,
        "extension": "gif",
        "page_size": max(1, min(MAX_PAGE_SIZE, limit)),
        "page": max(1, page),
        "license_type": "commercial",
        "mature": "false",
    }
    payload = _get_json("https://api.openverse.org/v1/images/?" + urllib.parse.urlencode(params))
    results: List[GifResult] = []
    for item in payload.get("results") or []:
        url = str(item.get("url") or "")
        if not _url_is_gif(url) and str(item.get("filetype") or "").lower() != "gif":
            continue
        results.append(
            GifResult(
                id=f"ov:{item.get('id') or url}",
                title=str(item.get("title") or "GIF"),
                url=url,
                preview=_usable_preview(str(item.get("thumbnail") or ""), url),
                width=_as_int(item.get("width")),
                height=_as_int(item.get("height")),
                source=str(item.get("foreign_landing_url") or ""),
                creator=str(item.get("creator") or ""),
                license=str(item.get("license") or ""),
                filesize=_as_int(item.get("filesize")),
            )
        )
    return results


def _search_giphy(query: str, limit: int, page: int, key: str) -> List[GifResult]:
    """Optional keyed provider, enabled with ``FINET_GIPHY_KEY``."""
    params = {
        "api_key": key,
        "q": query,
        "limit": max(1, min(MAX_PAGE_SIZE, limit)),
        "offset": max(0, (max(1, page) - 1) * limit),
        "rating": "pg-13",
        "lang": "en",
    }
    payload = _get_json("https://api.giphy.com/v1/gifs/search?" + urllib.parse.urlencode(params))
    results: List[GifResult] = []
    for item in payload.get("data") or []:
        images = item.get("images") or {}
        original = images.get("original") or {}
        preview = images.get("fixed_height_small") or images.get("fixed_height") or original
        url = str(original.get("url") or "")
        if not url:
            continue
        results.append(
            GifResult(
                id=f"gp:{item.get('id')}",
                title=str(item.get("title") or "GIF"),
                url=url,
                preview=str(preview.get("url") or url),
                width=_as_int(original.get("width")),
                height=_as_int(original.get("height")),
                source=str(item.get("url") or ""),
                creator=str((item.get("user") or {}).get("display_name") or ""),
                license="giphy",
                filesize=_as_int(original.get("size")),
            )
        )
    return results


def _klipy_file(files: dict, tier: str) -> dict:
    """The GIF variant of one KLIPY size tier (``hd``/``md``/``sm``/``xs``).

    Every tier carries ``gif``, ``webp``, ``jpg``, ``mp4`` and ``webm`` variants
    side by side, each with its own ``url``, ``width``, ``height`` and ``size``.
    We want the GIF: the rest of the app sends and renders GIFs, and a webp or
    mp4 would need a different decoder.
    """
    entry = files.get(tier) or {}
    return entry.get("gif") or {}


def _search_klipy(query: str, limit: int, page: int, key: str) -> List[GifResult]:
    """Keyed provider — the modern meme catalogue, and the reason the picker
    stopped looking like an archive.

    KLIPY is the drop-in Tenor replacement: Google retired Tenor's public API on
    2026-06-30, and Discord/X/WhatsApp/Bluesky moved to Giphy or KLIPY.  The
    API is Tenor-shaped on purpose, but the key travels in the **path**, not as
    a query parameter, and the response nests the items one level deeper.

    Worth knowing before changing the filter: KLIPY's integration terms require
    the search box to be labelled "Search KLIPY", forbid reordering or blending
    their results with another provider's, and forbid caching or re-hosting
    their media.
    """
    per_page = max(8, min(50, int(limit or 24)))
    params = {
        "q": query,
        "page": max(1, int(page or 1)),
        "per_page": per_page,
        "content_filter": "medium",
    }
    customer = _customer_id()
    if customer:
        params["customer_id"] = customer
    url = (
        "https://api.klipy.com/api/v1/"
        + urllib.parse.quote(key, safe="")
        + "/gifs/search?"
        + urllib.parse.urlencode(params)
    )
    payload = _get_json(url)
    if not payload.get("result", True):
        return []
    results: List[GifResult] = []
    for item in (payload.get("data") or {}).get("data") or []:
        files = item.get("file") or {}
        full = (
            _klipy_file(files, "hd")
            or _klipy_file(files, "md")
            or _klipy_file(files, "sm")
        )
        if not full.get("url"):
            continue
        preview = _klipy_file(files, "sm") or _klipy_file(files, "xs") or full
        slug = str(item.get("slug") or "").strip()
        title = slug.rsplit("-", 1)[0].replace("-", " ").strip()
        results.append(
            GifResult(
                id=f"kl:{item.get('id') or slug}",
                title=title or "GIF",
                url=str(full.get("url")),
                preview=str(preview.get("url") or full.get("url")),
                width=_as_int(full.get("width")),
                height=_as_int(full.get("height")),
                source=f"https://klipy.com/gifs/{slug}" if slug else "",
                creator="",
                license="klipy",
                filesize=_as_int(full.get("size")),
            )
        )
    return results


_PROVIDERS: Dict[str, tuple] = {
    "klipy": (_search_klipy, "FINET_KLIPY_KEY"),
    "giphy": (_search_giphy, "FINET_GIPHY_KEY"),
    "commons": (_search_commons, ""),
    "openverse": (_search_openverse, ""),
}

_KEYED_PREFERENCE = ("giphy", "klipy")

GIPHY_SIGNUP_URL = "https://developers.giphy.com/dashboard/?create=true"
KLIPY_SIGNUP_URL = "https://partner.klipy.com/"
GIF_KEYED_PROVIDERS = ("giphy", "klipy")
PROVIDER_SIGNUP_URLS = {"giphy": GIPHY_SIGNUP_URL, "klipy": KLIPY_SIGNUP_URL}

RECOMMENDED_KEYED_PROVIDER = "giphy"

LEGACY_KEYED_PROVIDER = "klipy"

_TRUSTED_PROVIDERS = {"commons", "klipy", "giphy"}

DEFAULT_PROVIDER = "commons"

_PROVIDER_CHAIN = ("commons", "openverse")

_RUNTIME_KEYS: Dict[str, str] = {}
_RUNTIME_CUSTOMER = ""
_PREFERRED_PROVIDER: str = ""


def set_api_key(provider: str, key: str) -> None:
    """Store (or clear) a provider key supplied by the UI."""
    name = (provider or "").strip().lower()
    if name not in _PROVIDERS:
        return
    value = (key or "").strip()
    with _keys_lock:
        if value:
            _RUNTIME_KEYS[name] = value
        else:
            _RUNTIME_KEYS.pop(name, None)
    clear_cache()


def set_customer_id(value: str) -> None:
    """A stable id for KLIPY's moderation/reporting, e.g. the account nID."""
    global _RUNTIME_CUSTOMER
    with _keys_lock:
        _RUNTIME_CUSTOMER = (value or "").strip()


def set_preferred_provider(name: str) -> None:
    """Remember the catalogue the user selected in Settings (Giphy or Klipy)."""
    name = (name or "").strip().lower()
    global _PREFERRED_PROVIDER
    with _keys_lock:
        _PREFERRED_PROVIDER = name if name in _PROVIDERS else ""


def apply_account_key(account) -> None:
    """Point the service at the key saved on ``account``.

    One call site per place the account can appear (startup and Settings), so
    the picker never has to know where its key came from.  The single account
    field is a generic "GIF API key" that belongs to the provider named in
    ``account.gif_provider``.

    **An empty ``gif_provider`` means "never chosen", and is deliberately NOT
    treated as Giphy.**  The selector is newer than the key field, so every key
    saved before it existed is a KLIPY key; assuming Giphy sent those to a
    vendor that rejects them, and the strict keyed mode then suppressed the
    keyless fallback and left the picker empty.  An unlabelled key therefore
    goes to ``LEGACY_KEYED_PROVIDER``.  A KLIPY key can also be supplied via
    ``FINET_KLIPY_KEY`` for power users.  The Fi.nID rides along as KLIPY's
    ``customer_id``.
    """
    choice = str(getattr(account, "gif_provider", "") or "").strip().lower()
    key = str(getattr(account, "gif_api_key", "") or "")
    if choice not in GIF_KEYED_PROVIDERS:
        choice = ""
        provider = LEGACY_KEYED_PROVIDER if key else ""
        if provider:
            set_api_key(provider, key)
    else:
        provider = choice
        for other in _KEYED_PREFERENCE:
            if other != provider:
                set_api_key(other, "")
        set_api_key(provider, key)
    set_preferred_provider(choice)
    set_customer_id(str(getattr(account, "nid", "") or ""))


def _customer_id() -> str:
    with _keys_lock:
        return _RUNTIME_CUSTOMER


def _key_for(name: str) -> str:
    """The key for a provider: the UI's value first, then the environment."""
    env = _PROVIDERS.get(name, (_search_commons, ""))[1]
    if not env:
        return ""
    with _keys_lock:
        runtime = _RUNTIME_KEYS.get(name, "")
    return runtime or os.environ.get(env, "").strip()


def configured_keyed_provider() -> str:
    """The keyed catalogue the user picked if it has a key, else the first in
    the preference order that has one, or ``""``.

    The explicit choice is *strict*: once the user has picked Giphy or Klipy,
    only that catalogue counts as keyed.  Otherwise a stale key left on the
    other provider would keep answering after the user switched, which reads as
    "the setting does nothing".
    """
    with _keys_lock:
        preferred = _PREFERRED_PROVIDER
    if preferred and provider_needs_key(preferred):
        return preferred if _key_for(preferred) else ""
    for name in _KEYED_PREFERENCE:
        if _key_for(name):
            return name
    return ""


def provider_chain() -> List[str]:
    """Providers to try, in order, honouring an explicit override.

    A configured keyed catalogue replaces the keyless chain entirely rather
    than topping it up: blending two catalogues in one grid mixes two licences
    and two ranking systems, and the keyed providers forbid it outright.
    """
    override = (os.environ.get("FINET_GIF_PROVIDER") or "").strip().lower()
    if override in _PROVIDERS:
        if not provider_needs_key(override) or _key_for(override):
            return [override]
    keyed = configured_keyed_provider()
    if keyed:
        return [keyed]
    return list(_PROVIDER_CHAIN)


def active_provider() -> str:
    """Which provider will be used, honouring ``FINET_GIF_PROVIDER``."""
    name = (os.environ.get("FINET_GIF_PROVIDER") or "").strip().lower()
    if name in _PROVIDERS:
        if not provider_needs_key(name) or _key_for(name):
            return name
    return configured_keyed_provider() or DEFAULT_PROVIDER


def provider_needs_key(name: str) -> str:
    """Return the environment variable a provider needs, or an empty string."""
    return _PROVIDERS.get(name, (_search_commons, ""))[1]


def search_placeholder(fallback: str = "") -> str:
    """The search-box placeholder for the catalogue currently in use.

    KLIPY's integration terms make this mandatory — the field has to read
    "Search KLIPY".  It is the single piece of their branding a standard
    integration is required to show, so it is not a cosmetic detail.
    """
    if active_provider() == "klipy":
        return "Search KLIPY"
    if active_provider() == "giphy":
        return "Search GIPHY"
    return fallback


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
class GifService:
    """Search + favourites.  Safe to call from any thread."""

    def __init__(self, favorites_path: Optional[Path] = None, cache_dir: Optional[Path] = None):
        self._lock = threading.Lock()
        self._cache: Dict[tuple, List[GifResult]] = {}
        with _cache_lock:
            _services.add(self)
        self._frames: Dict[str, Optional[GifFrame]] = {}
        self._dead: set = set()
        self._favorites_path = Path(favorites_path) if favorites_path else (DATA_DIR / "gif_favorites.json")
        self._cache_dir = Path(cache_dir) if cache_dir else (DATA_DIR / "gif_favorites")
        self._favorites: Optional[Dict[str, List[dict]]] = None
        self.last_warning: str = ""

    # -- search ------------------------------------------------------------
    def search(self, query: str, limit: int = 24, page: int = 1, provider: str = "") -> List[GifResult]:
        """Search for GIFs.  Raises on network failure so the UI can report it.

        ``provider`` pins the catalogue for this call.  Passing it explicitly
        (rather than mutating ``FINET_GIF_PROVIDER`` for the whole process) is
        what lets two searches — or a search overlapping a favourites refresh —
        run at once without one flipping the catalogue out from under the
        other's worker threads.
        """
        query = (query or "").strip() or "funny"
        limit = max(1, min(MAX_PAGE_SIZE, int(limit or 24)))
        page = max(1, int(page or 1))

        name = (provider or "").strip().lower() or active_provider()
        key = (name, query.lower(), limit, page)
        with self._lock:
            cached = self._cache.get(key)
        if cached is not None:
            return list(cached)

        func, key_env = _PROVIDERS.get(name, (_search_commons, ""))
        kwargs = {}
        if key_env:
            kwargs["key"] = _key_for(name)
        fell_back = False
        try:
            results = self._search_with_retry(func, query, limit, page, kwargs, name)
            self.last_warning = ""
        except GifAuthError as exc:
            fallback = next((p for p in _PROVIDER_CHAIN if not provider_needs_key(p)), "")
            if not fallback:
                raise
            logger.warning("GIF key refused by %s; falling back to %s", name, fallback)
            self.last_warning = str(exc)
            fell_back = True
            name = fallback
            f_func, _ = _PROVIDERS.get(fallback, (_search_commons, ""))
            results = self._search_with_retry(f_func, query, limit, page, {}, fallback)

        if not fell_back:
            with self._lock:
                self._cache[key] = list(results)
                if len(self._cache) > 128:
                    self._cache.pop(next(iter(self._cache)))
        return results

    @staticmethod
    def _search_with_retry(
        func: Callable, query: str, limit: int, page: int, kwargs: Dict, provider: str = ""
    ) -> List[GifResult]:
        """Run one provider search, retrying only a *transient* failure.

        A rate limit is deliberately not retried.  The keyless tiers answer
        429 when the per-IP quota is spent, and sleeping on that inside a
        user-facing search only makes the user wait for an answer that is not
        coming — twelve seconds, in the case that prompted this.  The caller
        moves on to the next catalogue instead, which is what the chain is for.
        """
        last: Optional[Exception] = None
        for attempt in range(2):
            _throttle(provider)
            try:
                return func(query, limit, page, **kwargs)  # type: ignore[call-arg]
            except urllib.error.HTTPError as exc:
                if exc.code == 429:
                    raise RuntimeError(
                        "GIF search is rate limited right now — please wait a few seconds and try again."
                    ) from exc
                if exc.code in (401, 403, 404):
                    if provider_needs_key(provider):
                        raise GifAuthError(
                            "The GIF service rejected the API key — check it in Settings. "
                            "A key that is still in testing mode must be approved for production."
                        ) from exc
                    raise RuntimeError(
                        f"GIF search was refused by the provider (HTTP {exc.code})."
                    ) from exc
                last = RuntimeError(f"GIF service returned HTTP {exc.code}")
                if exc.code < 500:
                    raise last
            except urllib.error.URLError as exc:
                last = RuntimeError(f"GIF service is unreachable: {exc.reason}")
            except GifAuthError:
                raise
            except Exception as exc:  # noqa: BLE001 - surface a readable message
                raise RuntimeError(f"GIF search failed: {exc}") from exc
            if attempt == 0:
                time.sleep(1.0)
        raise last if last else RuntimeError("GIF search failed")

    # -- discovery ---------------------------------------------------------
    def _candidates(
        self,
        query: str,
        want: int,
        page: int,
        seen: set,
        *,
        factor: float = CANDIDATE_FACTOR,
        max_pages: int = MAX_CANDIDATE_PAGES,
        provider: str = "",
    ) -> List[GifResult]:
        """Over-fetch candidate results for the given (or active) provider.

        The pages are fetched concurrently.  Sequentially, three pages behind a
        per-provider request interval cost about a second of pure waiting
        before the first candidate could even be probed — which is where most
        of the "searching…" delay came from.  ``provider`` is pinned per call
        so the concurrent page fetches all hit the same catalogue even while
        another search runs elsewhere.
        """
        target = max(want + 2, int(want * factor))
        per_page = min(MAX_PAGE_SIZE, max(target, 12))
        pages = list(range(page, page + max_pages))
        batches: Dict[int, List[GifResult]] = {}
        errors: List[Exception] = []

        def fetch(number: int) -> None:
            try:
                batches[number] = self.search(query, limit=per_page, page=number, provider=provider)
            except Exception as exc:  # noqa: BLE001 - one dead page must not kill the search
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=len(pages)) as pool:
            list(pool.map(fetch, pages))

        if not batches and errors:
            raise errors[0]

        out: List[GifResult] = []
        for number in pages:
            for item in batches.get(number) or []:
                if item.url and item.url not in seen:
                    seen.add(item.url)
                    out.append(item)
            if len(out) >= target:
                break
        out.sort(key=_oversized)
        return out

    def discover(self, query: str, want: int = 24, page: int = 1) -> List[GifResult]:
        """Return up to ``want`` GIFs that are *verified reachable*.

        A provider whose listing is authoritative (see ``_TRUSTED_PROVIDERS``)
        is used as-is: the entries exist, and their previews are decoded per
        tile by the picker, off the GUI thread, while the grid is already on
        screen.  Fetching every URL up front to prove what the catalogue
        already told us is what made a search take five seconds.

        A crawled provider still gets probed, because there the index and
        reality genuinely disagree — and a provider that fails is skipped
        rather than failing the whole search, so one catalogue being rate
        limited never breaks the picker.
        """
        want = max(1, min(MAX_PAGE_SIZE, int(want or 24)))
        # Cleared up front so a warning from an unrelated earlier search can never be shown against these results.
        self.last_warning = ""

        def _collect(names: List[str], live: List[GifResult]) -> tuple[List[str], bool, int]:
            """Query each catalogue once, appending verified results to ``live``."""
            errors: List[str] = []
            seen: set = set()
            oversized_only = False
            attempted = 0
            for name in names:
                if len(live) >= want:
                    break
                attempted += 1
                trusted = name in _TRUSTED_PROVIDERS
                try:
                    candidates = self._candidates(
                        query,
                        want - len(live),
                        page,
                        seen,
                        factor=1.2 if trusted else CANDIDATE_FACTOR,
                        max_pages=1 if trusted else 2,
                        provider=name,
                    )
                except Exception as exc:  # noqa: BLE001 - try the next catalogue
                    errors.append(describe_error(exc))
                    continue
                sendable = [r for r in candidates if not _oversized(r)]
                if candidates and not sendable:
                    oversized_only = True
                    continue
                if trusted:
                    live.extend(sendable[: want - len(live)])
                else:
                    live.extend(self._probe(sendable, want - len(live)))
            return errors, oversized_only, attempted

        live: List[GifResult] = []
        chain = provider_chain()
        errors, oversized_only, attempted = _collect(chain, live)
        if not live and errors and all(provider_needs_key(n) for n in chain):
            keyless = [p for p in _PROVIDER_CHAIN if not provider_needs_key(p)]
            if keyless:
                errors, oversized_only, attempted = _collect(keyless, live)
        if not live:
            if errors:
                raise RuntimeError(errors[0])
            if oversized_only:
                raise GifUnavailable(
                    "Every match for this search is too large to send — try another search."
                )
            if attempted:
                raise GifUnavailable("These GIFs are no longer available — try another search.")
        return live[:want]

    def _probe(self, candidates: List[GifResult], want: int) -> List[GifResult]:
        """Probe candidates concurrently; keep the reachable ones in order.

        Bounded by a wall-clock budget as well as by ``want``: the crawled
        provider answers with plenty of entries whose files are long gone, and
        waiting for all of them to time out turned a thin query into a twelve
        second "searching…".  Whatever has answered by then is returned.
        """
        if not candidates:
            return []
        alive: Dict[int, GifResult] = {}
        deadline = time.monotonic() + PROBE_BUDGET
        pool = ThreadPoolExecutor(max_workers=PROBE_WORKERS)
        try:
            futures = {pool.submit(self._hydrate, item): index for index, item in enumerate(candidates)}
            for future in as_completed(futures):
                index = futures[future]
                try:
                    if future.result():
                        alive[index] = candidates[index]
                except Exception as exc:  # noqa: BLE001 - one bad entry must not fail the search
                    logger.debug("probe failed: %s", exc)
                if len(alive) >= want or time.monotonic() >= deadline:
                    for pending in futures:
                        pending.cancel()
                    break
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return [alive[i] for i in sorted(alive)][:want]

    def _hydrate(self, result: GifResult) -> bool:
        """Fetch + decode a candidate's preview.  True when it is reachable."""
        key = result.preview or result.url
        with self._lock:
            if key in self._frames:
                return self._frames[key] is not None
        try:
            frame = self._load_frame(result)
        except GifUnavailable:
            with self._lock:
                self._dead.add(key)
            return False
        except Exception as exc:  # noqa: BLE001
            logger.debug("preview for %s failed: %s", key, exc)
            frame = None
        with self._lock:
            if len(self._frames) > 256:
                self._frames.pop(next(iter(self._frames)))
            self._frames[key] = frame
        return True

    def _load_frame(self, result: GifResult) -> Optional[GifFrame]:
        """Fetch and decode a preview, raising :class:`GifUnavailable` on 404."""
        local = str(getattr(result, "local_path", "") or "")
        if local:
            try:
                data = Path(local).read_bytes()[:PREVIEW_FETCH_BYTES]
                frame = _decode_first_frame(data)
                if frame is not None:
                    return frame
            except Exception as exc:  # noqa: BLE001 - fall through to the network
                logger.debug("cached favourite unreadable for %s: %s", result.id, exc)
        if result.preview:
            try:
                frame = _decode_first_frame(
                    _fetch_prefix(result.preview, PREVIEW_FETCH_BYTES, PROBE_TIMEOUT)
                )
                if frame is not None:
                    return frame
            except urllib.error.HTTPError as exc:
                if exc.code in (403, 404, 410):
                    logger.debug("provider preview gone for %s: %s", result.id, exc.code)
                else:
                    raise
        if not result.url:
            return None
        try:
            return _decode_first_frame(
                _fetch_prefix(result.url, PREVIEW_FETCH_BYTES, PROBE_TIMEOUT)
            )
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 404, 410):
                raise GifUnavailable(f"{exc.code} for {result.url}") from exc
            raise

    def is_dead(self, result: GifResult) -> bool:
        with self._lock:
            return (result.preview or result.url) in self._dead

    # -- previews ----------------------------------------------------------
    def frame_for(self, result: GifResult, max_bytes: int = PREVIEW_FETCH_BYTES) -> Optional[GifFrame]:
        """Return a still preview frame for ``result``, or ``None``.

        Almost always a cache hit: :meth:`discover` already decoded the frame
        for every result it returned.  The fetch path is still needed for the
        favourites tab, whose entries were never probed.
        """
        key = result.preview or result.url
        with self._lock:
            if key in self._frames:
                return self._frames[key]
        frame: Optional[GifFrame] = None
        try:
            frame = self._load_frame(result)
        except GifUnavailable:
            with self._lock:
                self._dead.add(key)
        except Exception as exc:  # noqa: BLE001 - a missing preview is not fatal
            logger.debug("preview for %s failed: %s", key, exc)
            frame = None
        with self._lock:
            if len(self._frames) > 256:
                self._frames.pop(next(iter(self._frames)))
            self._frames[key] = frame
        return frame

    def download(self, url: str, max_bytes: int = MAX_GIF_BYTES) -> bytes:
        """Fetch a GIF body, refusing anything above ``max_bytes``."""
        if not url.lower().startswith(("http://", "https://")):
            raise RuntimeError("Unsupported GIF link")
        request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            declared = response.headers.get("Content-Length")
            if declared and _as_int(declared) > max_bytes:
                raise RuntimeError("This GIF is too large for the server limit")
            chunks: List[bytes] = []
            total = 0
            while True:
                chunk = response.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise RuntimeError("This GIF is too large for the server limit")
                chunks.append(chunk)
        return b"".join(chunks)

    # -- favourites --------------------------------------------------------
    def _load(self) -> Dict[str, List[dict]]:
        if self._favorites is not None:
            return self._favorites
        data: Dict[str, List[dict]] = {}
        try:
            if self._favorites_path.exists():
                raw = json.loads(self._favorites_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for owner, items in raw.items():
                        if isinstance(items, list):
                            data[str(owner)] = [i for i in items if isinstance(i, dict)]
        except Exception as exc:  # noqa: BLE001 - a broken cache must not crash
            logger.warning("Could not read GIF favourites: %s", exc)
            data = {}
        self._favorites = data
        return data

    def _save(self) -> None:
        data = self._load()
        try:
            self._favorites_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._favorites_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self._favorites_path)
        except OSError as exc:
            logger.warning("Could not save GIF favourites: %s", exc)

    def favorites(self, owner: str) -> List[GifResult]:
        """Every favourite of ``owner``, newest first."""
        with self._lock:
            items = [dict(i) for i in self._load().get(str(owner), [])]
        return [GifResult.from_dict(i) for i in items]

    def is_favorite(self, owner: str, gif_id: str) -> bool:
        with self._lock:
            return any(i.get("id") == gif_id for i in self._load().get(str(owner), []))

    def toggle(self, owner: str, result: GifResult) -> bool:
        """Add or remove a favourite; returns True when it is now a favourite."""
        owner = str(owner)
        with self._lock:
            data = self._load()
            items = data.setdefault(owner, [])
            for index, item in enumerate(items):
                if item.get("id") == result.id:
                    items.pop(index)
                    self._save()
                    return False
            entry = result.to_dict()
            entry["added"] = time.time()
            items.insert(0, entry)
            del items[MAX_FAVOURITES:]
            self._save()
        self._cache_favourite(owner, result)
        return True

    def _favourite_path(self, gif_id: str) -> Path:
        return self._cache_dir / f"{safe_token(gif_id, fallback='gif')}.gif"

    def cached_file(self, gif_id: str) -> Optional[Path]:
        """The saved copy of a favourite, if it has one."""
        try:
            path = self._favourite_path(gif_id)
            return path if path.exists() and path.stat().st_size > 0 else None
        except OSError:
            return None

    def _cache_favourite(self, owner: str, result: GifResult) -> None:
        """Download a newly starred GIF once and remember where it went."""
        existing_path = self.cached_file(result.id)
        if existing_path is not None:
            with self._lock:
                data_map = self._load()
                for item in data_map.get(owner, []):
                    if item.get("id") == result.id:
                        if item.get("local_path") != str(existing_path):
                            item["local_path"] = str(existing_path)
                            self._save()
                        break
            return
        if not result.url:
            return

        def work() -> None:
            try:
                data = self.download(result.url, max_bytes=MAX_GIF_BYTES)
                if not data:
                    return
                self._cache_dir.mkdir(parents=True, exist_ok=True)
                path = self._favourite_path(result.id)
                tmp = path.with_suffix(".part")
                tmp.write_bytes(data)
                tmp.replace(path)
            except Exception as exc:  # noqa: BLE001 - the favourite still works online
                logger.info("Could not cache favourite %s: %s", result.id, exc)
                return
            with self._lock:
                data_map = self._load()
                for item in data_map.get(owner, []):
                    if item.get("id") == result.id:
                        item["local_path"] = str(path)
                        break
                else:
                    return
                self._save()

        threading.Thread(target=work, daemon=True, name="finet-gif-cache").start()

    def remove(self, owner: str, gif_id: str) -> bool:
        owner = str(owner)
        with self._lock:
            data = self._load()
            items = data.get(owner) or []
            before = len(items)
            data[owner] = [i for i in items if i.get("id") != gif_id]
            changed = len(data[owner]) != before
            if changed:
                self._save()
            return changed


def describe_error(exc: Exception) -> str:
    """Turn a provider failure into one short, user-facing line."""
    text = str(exc) or exc.__class__.__name__
    if "unreachable" in text.lower() or "timed out" in text.lower():
        return "No internet connection — GIF search needs to reach the internet."
    return text
