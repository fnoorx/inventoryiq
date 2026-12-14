"""Only cached purchase-location labels; no live credentials or Sheet calls."""
import json
from pathlib import Path


PINNED_SOURCES = ("S1", "S2", "S3")
FIXED_SOURCES = (*PINNED_SOURCES, "S4", "S7", "S5", "S6")

CACHE_PATH = Path(__file__).resolve().parent / ".local/purchase-sources.json"


def cached_purchase_source_counts():
    if not CACHE_PATH.is_file():
        return {}
    payload = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    sources = payload.get("sources") if isinstance(payload, dict) else None
    if not isinstance(sources, list) or any(not isinstance(s, str) or not s.strip() or len(s) > 240 for s in sources):
        raise ValueError("Invalid cached purchase sources")
    counts = payload.get("counts", {})
    if not isinstance(counts, dict) or any(isinstance(n, bool) or not isinstance(n, int) or n < 0 for n in counts.values()):
        raise ValueError("Invalid cached purchase source counts")
    return {source: counts.get(source, 0) for source in sources}


def ranked_purchase_sources(cached, current):
    # Legacy/list-only callers have no historical counts. Phone counts are
    # separate units; mirrored Sheet/local-business DB IDs are deduplicated when
    # preparing the cache, so the same business pair is never counted twice.
    counts = dict.fromkeys(FIXED_SOURCES, 0)
    labels = {source.casefold(): source for source in FIXED_SOURCES}
    labels["feed"] = "S2"
    historical = cached if isinstance(cached, dict) else dict.fromkeys(cached, 0)
    for sources in (historical, current):
        for source, count in sources.items():
            source = source.strip()
            if source:
                label = labels.setdefault(source.casefold(), source)
                counts[label] = counts.get(label, 0) + count
    other_sources = counts.keys() - set(PINNED_SOURCES)
    return [*PINNED_SOURCES, *sorted(other_sources, key=lambda source: (-counts[source], source.casefold()))]


def cached_purchase_sources():
    return ranked_purchase_sources(cached_purchase_source_counts(), {})
