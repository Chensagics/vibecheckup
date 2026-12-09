"""Live model prices: LiteLLM's public price list, layered over prices.json.

A price table edited by hand goes stale the day a model ships, and a stale row
is worse than a missing one: `claude-fable-5-2` matched the `claude-fable-5`
prefix and billed quietly at last generation's rate. So every run fetches the
community-maintained list LiteLLM publishes, which usually has a new model
within days of its release, and lays it over the bundled table.

What goes over the wire: one plain GET of a public JSON file. No query string,
no cookies, nothing about you or your logs -- the request is the same from
every machine. Pass --offline (or set VIBECHECKUP_OFFLINE=1) to skip it.

Precedence, most specific first, then longest pattern wins as before:

  1. the feed, fetched now -- or, when that fails, the last copy that worked,
     cached in data/prices-live.json
  2. wcstats/prices.json -- retired models the feed has dropped, internal ids
     no vendor publishes (codex-auto-review), and the bare-family fallbacks
     that keep a brand-new model from costing nothing

On an identical pattern the feed wins: it is the one that is kept current.
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
from datetime import datetime, timezone

from .spend import PRICES, load_prices

FEED_NAME = "LiteLLM"
FEED_URL = ("https://raw.githubusercontent.com/BerriAI/litellm/main/"
            "model_prices_and_context_window.json")
OFFLINE_ENV = "VIBECHECKUP_OFFLINE"
FEED_URL_ENV = "VIBECHECKUP_PRICE_FEED"

TIMEOUT_S = 10
MAX_BYTES = 32 * 1024 * 1024
# A sane feed lists hundreds of first-party chat models. Far fewer means the
# format moved under us, and a half-parsed feed must not replace a whole one.
MIN_ROWS = 25

# LiteLLM provider -> the `source` name prices.json already uses. Only the
# first-party APIs: a Bedrock or Azure row for the same model carries that
# reseller's rate, which is not what the tools in this repo are billed at.
PROVIDERS = {"anthropic": "anthropic", "openai": "openai",
             "gemini": "google", "xai": "xai"}
MODES = {None, "chat", "responses", "completion"}

_MILLION = 1_000_000.0
_DATED = re.compile(r"-(?:\d{8}|\d{4}-\d{2}-\d{2})$")


def offline_requested():
    return os.environ.get(OFFLINE_ENV, "").strip().lower() in ("1", "true", "yes")


def _rate(v):
    """Per-token float -> per-million, or None when absent or nonsense."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
        return None
    return round(v * _MILLION, 6)


def rows_from_litellm(doc):
    """LiteLLM's JSON -> price rows in prices.json's shape.

    Missing cache fields fall back the way the rate cards do: no published
    cache-read rate means cached tokens bill as plain input (the -pro models
    offer no discount), and no cache-write rate means writing is free.
    """
    if not isinstance(doc, dict):
        return []
    rows = {}
    for key, v in doc.items():
        if not isinstance(v, dict):
            continue
        source = PROVIDERS.get(v.get("litellm_provider"))
        if source is None or v.get("mode") not in MODES:
            continue
        inp, out = _rate(v.get("input_cost_per_token")), _rate(v.get("output_cost_per_token"))
        if inp is None or out is None:
            continue
        # "gemini/gemini-2.5-pro" -> "gemini-2.5-pro"; anything still
        # namespaced or decorated is not an id a tool writes to its logs.
        pattern = key.split("/", 1)[1] if key.startswith(tuple(p + "/" for p in PROVIDERS)) else key
        if not pattern or any(c in pattern for c in "/: "):
            continue
        cache_read = _rate(v.get("cache_read_input_token_cost"))
        cache_read = inp if cache_read is None else cache_read
        cache_write = _rate(v.get("cache_creation_input_token_cost")) or 0.0
        row = {"pattern": pattern, "input": inp, "output": out,
               "cache_read": cache_read, "cache_write": cache_write,
               "cached_input": cache_read, "source": source, "basis": "feed"}
        # The bare key beats its "gemini/" twin; otherwise first one wins.
        if pattern not in rows or key == pattern:
            rows[pattern] = row
    # A feed that lists only `claude-x-20260101` would never match a log that
    # says `claude-x`, since a prefix cannot be longer than the id. Give the
    # undated name the dated row's rate, unless the feed prices it itself.
    for pattern, row in list(rows.items()):
        bare = _DATED.sub("", pattern)
        if bare != pattern and bare not in rows:
            rows[bare] = dict(row, pattern=bare)
    return list(rows.values())


def fetch_feed(url=FEED_URL, timeout=TIMEOUT_S):
    """GET the feed and parse it. Raises on any failure; the caller decides."""
    req = urllib.request.Request(url, headers={"User-Agent": "vibecheckup"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        body = resp.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError(f"feed larger than {MAX_BYTES // (1024 * 1024)} MB")
    return json.loads(body.decode("utf-8"))


def _read_cache(path):
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
        rows = [r for r in doc.get("models") or [] if isinstance(r, dict) and r.get("pattern")]
        return (rows, doc.get("fetched_at")) if len(rows) >= MIN_ROWS else (None, None)
    except (OSError, ValueError, AttributeError):
        return None, None


def _write_cache(path, rows, fetched_at, url):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"feed": url, "fetched_at": fetched_at, "models": rows}, fh)
    os.replace(tmp, path)


def merge(feed_rows, bundled_rows):
    """Feed over bundled on the same pattern; longest pattern first."""
    by_pattern = {r["pattern"]: r for r in bundled_rows}
    by_pattern.update({r["pattern"]: r for r in feed_rows})
    out = list(by_pattern.values())
    out.sort(key=lambda r: -len(r["pattern"]))
    return out


def _bundled_date(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh).get("updated")
    except (OSError, ValueError, AttributeError):
        return None


def resolve_prices(cache_path, offline=None, bundled_path=PRICES,
                   fetch=fetch_feed, url=None):
    """(rows, info) for Spend. Never raises over the network.

    `info["source"]` is "live" (fetched this run), "cached" (the fetch failed
    and the last good copy stood in) or "bundled" (prices.json alone). A
    `cache_path` of None means bundled-only: no fetch, no cache, the same
    rates on every machine.
    """
    if cache_path is None:
        offline = True
    offline = offline_requested() if offline is None else offline
    url = url or os.environ.get(FEED_URL_ENV) or FEED_URL
    bundled = load_prices(bundled_path)
    info = {"source": "bundled", "feed": FEED_NAME, "fetched_at": None,
            "feed_models": 0, "bundled_updated": _bundled_date(bundled_path),
            "error": None}

    feed_rows = None
    if cache_path is None:
        info["error"] = "bundled-only run"
    elif offline:
        info["error"] = "offline"
    else:
        try:
            feed_rows = rows_from_litellm(fetch(url))
            if len(feed_rows) < MIN_ROWS:
                raise ValueError(f"only {len(feed_rows)} usable rows -- has the format changed?")
            info["source"] = "live"
            info["fetched_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            try:
                _write_cache(cache_path, feed_rows, info["fetched_at"], url)
            except OSError:
                pass  # a read-only data/ costs the next offline run, not this one
        except Exception as exc:  # noqa: BLE001 -- any failure means "use what we have"
            feed_rows = None
            info["error"] = (str(exc) or type(exc).__name__)[:200]

    if feed_rows is None and cache_path is not None:
        cached, fetched_at = _read_cache(cache_path)
        if cached:
            feed_rows = cached
            info["source"] = "cached"
            info["fetched_at"] = fetched_at

    if not feed_rows:
        return bundled, info
    info["feed_models"] = len(feed_rows)
    return merge(feed_rows, bundled), info
