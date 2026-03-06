"""
link_fetcher.py

Downloads a proxy link list from a URL and returns it as a UTF-8 string.

Single responsibility: HTTP(S) retrieval only.  No parsing, no file I/O
in the library layer.  The caller decides what to do with the content.

Programmatic usage:
    from link_fetcher import fetch_links, FetchError
    try:
        # In-memory only (Lambda / pipeline use):
        text = fetch_links("https://example.com/proxies.txt")

        # Write to file and return string (CLI / debug use):
        text = fetch_links("https://example.com/proxies.txt", output_path="/tmp/links.txt")
    except FetchError as exc:
        print(f"Download failed: {exc}")

CLI usage:
    python link_fetcher.py https://example.com/proxies.txt
    python link_fetcher.py https://example.com/proxies.txt --out links.txt

Lambda usage pattern:
    import os
    from link_fetcher import fetch_links
    url = os.environ["PROXY_LIST_URL"]
    text = fetch_links(url)
"""

import argparse
import sys
import urllib.error
import urllib.request
from pathlib import Path


# ---------------------------------------------------------------------------
# Public exception
# ---------------------------------------------------------------------------

class FetchError(RuntimeError):
    """
    Raised when a download fails for any reason:
    - HTTP error (4xx, 5xx)
    - Network / DNS failure
    - Timeout
    - Non-UTF-8 response body
    """


# ---------------------------------------------------------------------------
# Core function
# ---------------------------------------------------------------------------

_DEFAULT_TIMEOUT = 30   # seconds
_DEFAULT_UA = (
    "Mozilla/5.0 (compatible; proxy-config-converter/1.0; "
    "+https://github.com/your-org/proxy-config-converter)"
)


def fetch_links(
    url: str,
    output_path: "Path | str | None" = None,
    timeout: int = _DEFAULT_TIMEOUT,
    user_agent: str = _DEFAULT_UA,
) -> str:
    """
    Download the proxy link list at *url* and return its content as a
    UTF-8 string.

    Parameters
    ----------
    url:
        Full HTTP(S) URL of the proxy link list.
    output_path:
        Optional path to write the downloaded content to.  When provided,
        the content is written to this file *and* returned as a string.
        When omitted (default), the content is only returned in memory —
        no file is written.  Useful for debugging or caching the raw
        download without altering the in-memory pipeline.
    timeout:
        Socket timeout in seconds (connect + read).  Default: 30.
    user_agent:
        User-Agent header sent with the request.  Some subscription
        providers reject requests without a recognisable UA.

    Returns
    -------
    The response body decoded as UTF-8.

    Raises
    ------
    FetchError
        On any HTTP error, network failure, timeout, or decoding error.
    ValueError
        If *url* does not start with http:// or https://.
    """
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"URL must start with http:// or https://, got: {url!r}")

    req = urllib.request.Request(url, headers={"User-Agent": user_agent})

    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw: bytes = response.read()
    except urllib.error.HTTPError as exc:
        raise FetchError(
            f"HTTP {exc.code} {exc.reason} fetching {url!r}"
        ) from exc
    except urllib.error.URLError as exc:
        # Covers DNS failures, refused connections, and timeouts wrapped by
        # urllib as URLError(reason=socket.timeout(...)).
        raise FetchError(
            f"Network error fetching {url!r}: {exc.reason}"
        ) from exc
    except TimeoutError as exc:
        # socket-level timeout on some Python versions surfaces as TimeoutError
        # directly rather than being wrapped in URLError.
        raise FetchError(
            f"Timed out after {timeout}s fetching {url!r}"
        ) from exc
    except OSError as exc:
        # Catches errors raised during response reading that urllib does not
        # wrap in URLError, most notably:
        #   http.client.RemoteDisconnected — server closed connection mid-response
        #   ConnectionResetError           — TCP RST received
        #   BrokenPipeError                — write on a closed socket
        raise FetchError(
            f"Connection error fetching {url!r}: {exc}"
        ) from exc

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FetchError(
            f"Response from {url!r} is not valid UTF-8: {exc}"
        ) from exc

    if output_path is not None:
        Path(output_path).write_text(text, encoding="utf-8")

    return text


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(
        description="Download a proxy link list from a URL."
    )
    ap.add_argument("url", help="HTTP(S) URL of the proxy link list.")
    ap.add_argument(
        "--out",
        default=None,
        help=(
            "Write content to this file.  If omitted, content is printed to "
            "stdout so it can be piped to other tools."
        ),
    )
    ap.add_argument(
        "--timeout",
        type=int,
        default=_DEFAULT_TIMEOUT,
        help=f"Request timeout in seconds (default: {_DEFAULT_TIMEOUT}).",
    )
    args = ap.parse_args()

    try:
        text = fetch_links(args.url, output_path=args.out, timeout=args.timeout)
    except (FetchError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)

    if args.out:
        line_count = text.count("\n")
        print(f"Downloaded {len(text)} bytes ({line_count} lines) → {args.out}")
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()