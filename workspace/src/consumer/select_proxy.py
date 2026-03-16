"""
select_proxy.py

Periodically sweeps all proxy candidates through the sing-box test selector,
ranks them by the configured probe strategy, promotes the winner to the
production selector, and writes a structured JSON ranking log.

Sequence per sweep:
  1. GET /proxies/test-proxy  -> candidate tag list
  2. For each tag (serial):
       PUT /proxies/test-proxy {"name": tag}
       probe through SOCKS5 at TEST_SOCKS
       record ProbeResult
  3. Filter failed candidates
  4. Rank survivors by score ascending (lower = better)
  5. PUT /proxies/main-proxy {"name": winner}
  6. Append sweep record to LOG_FILE

Startup behaviour:
  The first sweep runs immediately on launch, minimising the cold-start window
  during which sing-box holds proxy_tags[0] as the production default.
  Subsequent sweeps run every SWEEP_INTERVAL seconds.

If all probes fail, the production selector is left unchanged.

Dependencies:
  pip install requests[socks]

Usage:
  python select_proxy.py
  python select_proxy.py --once        # single sweep then exit (useful for testing)
  python select_proxy.py --log /path/to/sweep_log.json
"""

import argparse
import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.request import Request, urlopen

import requests

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

CLASH_API       = "http://localhost:16756"
TEST_SOCKS      = ("127.0.0.1", 2082)   # host, port
SWEEP_INTERVAL  = 600                   # seconds between sweeps
PROBE_STRATEGY  = "latency"             # "latency" | future: "throughput"
LATENCY_URL     = "https://www.gstatic.com/generate_204"
LATENCY_TIMEOUT = 5.0                   # seconds per probe attempt
LATENCY_RETRIES = 2                     # attempts before marking error=True
LOG_FILE        = Path("sweep_log.json")


# ---------------------------------------------------------------------------
# Probe result and strategy interface
# ---------------------------------------------------------------------------

@dataclass
class ProbeResult:
    tag:      str
    score:    float        # lower = better; meaning is strategy-dependent
    passed:   bool         # False = exclude from ranking
    metadata: dict = field(default_factory=dict)
    # latency strategy:   metadata = {"latency_ms": float, "attempts": int}
    # throughput strategy (future):
    #   metadata = {"peak_mbps": float, "sustained_mbps": float, "capped": bool}


# ProbeStrategy: (tag, socks_addr, config) -> ProbeResult
# socks_addr is a (host, port) tuple.
# config is the PROBE_CONFIG dict defined below, passed through for
# strategy-specific parameters without changing the call signature.
ProbeStrategy = Callable[[str, tuple[str, int], dict], ProbeResult]

PROBE_CONFIG: dict = {
    "latency": {
        "url":     LATENCY_URL,
        "timeout": LATENCY_TIMEOUT,
        "retries": LATENCY_RETRIES,
    },
    # "throughput": { ... }  added when that strategy is implemented
}


# ---------------------------------------------------------------------------
# Probe strategies
# ---------------------------------------------------------------------------

def latency_probe(tag: str, socks_addr: tuple[str, int], config: dict) -> ProbeResult:
    """
    Measure round-trip time to LATENCY_URL through the SOCKS5 test proxy.

    Uses requests[socks] with socks5h so hostname resolution happens on the
    proxy side. Measures wall-clock time from request to response received.
    Retries up to `retries` times on failure; records the best successful
    result. If all attempts fail, returns passed=False.
    """
    cfg     = config["latency"]
    url     = cfg["url"]
    timeout = cfg["timeout"]
    retries = cfg["retries"]

    proxy   = f"socks5h://{socks_addr[0]}:{socks_addr[1]}"
    proxies = {"http": proxy, "https": proxy}

    best_ms: float | None = None
    last_error: str = ""

    for attempt in range(1, retries + 1):
        try:
            t0         = time.monotonic()
            resp       = requests.get(url, proxies=proxies, timeout=timeout)
            elapsed_ms = (time.monotonic() - t0) * 1000

            if resp.status_code:
                if best_ms is None or elapsed_ms < best_ms:
                    best_ms = elapsed_ms
                break   # stop retrying on first success

        except Exception as exc:
            last_error = str(exc)
            time.sleep(0.2)   # brief pause between retries

    if best_ms is not None:
        return ProbeResult(
            tag=tag,
            score=best_ms,
            passed=True,
            metadata={"latency_ms": round(best_ms, 2), "attempts": attempt},
        )
    else:
        return ProbeResult(
            tag=tag,
            score=float("inf"),
            passed=False,
            metadata={"error": last_error, "attempts": retries},
        )


# Registry: maps PROBE_STRATEGY string to callable.
_STRATEGIES: dict[str, ProbeStrategy] = {
    "latency": latency_probe,
    # "throughput": throughput_probe,  # added in a later phase
}


# ---------------------------------------------------------------------------
# Clash API helpers
# ---------------------------------------------------------------------------

def _clash_get(path: str) -> dict:
    url = f"{CLASH_API}{path}"
    req = Request(url, headers={"Content-Type": "application/json"})
    with urlopen(req, timeout=5) as resp:
        return json.loads(resp.read())


def _clash_put(path: str, body: dict) -> None:
    url  = f"{CLASH_API}{path}"
    data = json.dumps(body).encode()
    req  = Request(url, data=data, method="PUT",
                   headers={"Content-Type": "application/json"})
    with urlopen(req, timeout=5) as resp:
        resp.read()   # consume response body


def get_candidates() -> list[str]:
    """Return the full list of proxy tags from the test selector."""
    data = _clash_get("/proxies/test-proxy")
    return data["all"]


def get_current_production() -> str:
    """Return the tag currently selected in the production selector."""
    data = _clash_get("/proxies/main-proxy")
    return data["now"]


def set_test_selector(tag: str) -> None:
    _clash_put("/proxies/test-proxy", {"name": tag})


def set_production_selector(tag: str) -> None:
    _clash_put("/proxies/main-proxy", {"name": tag})


# ---------------------------------------------------------------------------
# Sweep
# ---------------------------------------------------------------------------

def run_sweep(strategy: ProbeStrategy) -> dict:
    """
    Run one full sweep. Returns a sweep record dict suitable for JSON logging.
    """
    sweep_start = datetime.now(timezone.utc).isoformat()
    t0 = time.monotonic()

    candidates = get_candidates()
    previous_production = get_current_production()

    results: list[ProbeResult] = []

    for tag in candidates:
        set_test_selector(tag)
        result = strategy(tag, TEST_SOCKS, PROBE_CONFIG)
        results.append(result)
        status = (
            f"{result.score:.1f}ms"
            if result.passed
            else f"FAIL ({result.metadata.get('error', '')})"
        )
        print(f"  {tag}: {status}")

    # Rank passing candidates by score ascending.
    survivors = sorted([r for r in results if r.passed], key=lambda r: r.score)

    winner: str | None = None
    if survivors:
        winner = survivors[0].tag
        set_production_selector(winner)
        print(f"-> winner: {winner} ({survivors[0].score:.1f}ms), promoted to production")
    else:
        print("-> all probes failed -- production selector unchanged")

    sweep_duration_ms = round((time.monotonic() - t0) * 1000, 2)

    # Build the structured log record.
    record = {
        "sweep_start":         sweep_start,
        "sweep_duration_ms":   sweep_duration_ms,
        "strategy":            PROBE_STRATEGY,
        "previous_production": previous_production,
        "winner":              winner,
        "production_changed":  winner is not None and winner != previous_production,
        "candidates": [
            {
                "tag":    r.tag,
                "score":  r.score,
                "passed": r.passed,
                "rank":   survivors.index(r) + 1 if r in survivors else None,
                **r.metadata,
            }
            for r in results
        ],
    }

    return record


# ---------------------------------------------------------------------------
# Log
# ---------------------------------------------------------------------------

def append_log(record: dict) -> None:
    """
    Append a sweep record to LOG_FILE.

    The file is a JSON array. On first write it is created; on subsequent
    writes the new record is appended to the existing array.
    """
    if LOG_FILE.exists():
        existing = json.loads(LOG_FILE.read_text(encoding="utf-8"))
    else:
        existing = []
    existing.append(record)
    LOG_FILE.write_text(
        json.dumps(existing, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    global LOG_FILE

    ap = argparse.ArgumentParser(
        description="Sweep proxies via the test selector and promote the best to production."
    )
    ap.add_argument(
        "--once",
        action="store_true",
        default=False,
        help="Run a single sweep then exit (useful for testing).",
    )
    ap.add_argument(
        "--log",
        default=None,
        help=f"Path to the JSON sweep log file (default: {LOG_FILE}).",
    )
    args = ap.parse_args()

    if args.log is not None:
        LOG_FILE = Path(args.log)

    strategy = _STRATEGIES.get(PROBE_STRATEGY)
    if strategy is None:
        raise ValueError(
            f"Unknown PROBE_STRATEGY: {PROBE_STRATEGY!r}. "
            f"Available: {list(_STRATEGIES)}"
        )

    print(f"select_proxy.py starting - strategy={PROBE_STRATEGY}, "
          f"interval={SWEEP_INTERVAL}s, log={LOG_FILE}")

    while True:
        sweep_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        print(f"\n[{sweep_ts}] starting sweep")
        try:
            record = run_sweep(strategy)
            append_log(record)
        except Exception as exc:
            print(f"sweep error: {exc}")

        if args.once:
            break

        print(f"next sweep in {SWEEP_INTERVAL}s")
        time.sleep(SWEEP_INTERVAL)


if __name__ == "__main__":
    main()