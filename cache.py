"""
cache.py
CounselIQ — small in-memory cache for slow data sources.

SEC filings change a few times a year, so a company's filing analysis is
reused for hours. Options and market data change during the day, so they
are reused for minutes. One cached result serves every user who asks for
the same ticker.

Errors are never cached: the next request tries again.
The cache lives in the server process and empties on restart.
"""

import copy
import threading
import time
from collections import OrderedDict
from functools import wraps

_registry = {}


def _is_error(result):
    if result is None:
        return True
    if isinstance(result, dict):
        if result.get("error") or result.get("status") == "error":
            return True
        if "cik" in result and result.get("cik") is None:  # SEC ticker lookup failed
            return True
    return False


def ttl_cache(name, seconds, maxsize=100):
    """Cache a function's results by its arguments for `seconds`.

    Keeps at most `maxsize` entries (oldest dropped first) so memory stays
    bounded on the shared server. Callers get a copy, so changing a result
    never changes what is cached.
    """
    def decorator(fn):
        store = OrderedDict()
        lock = threading.Lock()
        stats = {"hits": 0, "misses": 0}

        @wraps(fn)
        def wrapper(*args, **kwargs):
            key = (
                tuple(a.upper() if isinstance(a, str) else a for a in args),
                tuple(sorted(kwargs.items())),
            )
            now = time.time()
            with lock:
                hit = store.get(key)
                if hit and now - hit[0] < seconds:
                    store.move_to_end(key)
                    stats["hits"] += 1
                    return copy.deepcopy(hit[1])
            stats["misses"] += 1
            result = fn(*args, **kwargs)
            if not _is_error(result):
                with lock:
                    store[key] = (now, copy.deepcopy(result))
                    store.move_to_end(key)
                    while len(store) > maxsize:
                        store.popitem(last=False)
            return result

        def info():
            with lock:
                return {
                    "ttl_seconds": seconds,
                    "entries": len(store),
                    "max_entries": maxsize,
                    "hits": stats["hits"],
                    "misses": stats["misses"],
                }

        def clear():
            with lock:
                store.clear()

        wrapper.cache_info = info
        wrapper.cache_clear = clear
        _registry[name] = wrapper
        return wrapper

    return decorator


def cache_status():
    return {name: fn.cache_info() for name, fn in _registry.items()}


def clear_all():
    for fn in _registry.values():
        fn.cache_clear()
