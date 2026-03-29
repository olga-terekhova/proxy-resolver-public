"""
config_assembler.py

Phase 2 config assembler.

Loads config_template.json (all blocks except outbounds), then merges in the
outbound list produced by proxy_parser.parse_links() to produce a complete,
deployable sing-box configuration.

Outbound structure:
  - A `selector` group tagged "main-proxy" (production selector, live traffic)
  - A `selector` group tagged "test-proxy" (test selector, used by select_proxy.py)
  - The parsed proxy outbounds themselves (one per resolved IP, all flat)
  - A `direct` outbound
  - A `block` outbound

The two selectors reference the same flat list of proxy outbound tags.
select_proxy.py sweeps candidates through the test selector (port 2082) and
promotes the winner to the production selector (port 2080) via the Clash API.

Usage (CLI):
  python config_assembler.py links.txt
  python config_assembler.py --url https://example.com/proxies.txt
  python config_assembler.py links.txt --template config_template.json \\
      --out config.json --rejected rejected.txt

Programmatic usage:
  from config_assembler import assemble_config
  config = assemble_config(outbounds, template_path="config_template.json")

Lambda usage pattern:
  import os
  from link_fetcher import fetch_links
  from config_assembler import assemble_config
  import proxy_parser

  url    = os.environ["PROXY_LIST_URL"]
  text   = fetch_links(url)
  result = proxy_parser.parse_links(text, resolve_ips=True)
  config = assemble_config(result.outbounds)
"""

import argparse
import json
import sys
from pathlib import Path

# proxy_parser and link_fetcher are expected to live alongside this file.
import proxy_parser
from link_fetcher import FetchError, fetch_links


# ---------------------------------------------------------------------------
# Core assembler
# ---------------------------------------------------------------------------

_DEFAULT_TEMPLATE = Path(__file__).with_name("config_template.json")


def assemble_config(
    outbounds: list[dict],
    template_path: Path | str = _DEFAULT_TEMPLATE,
    resolve_ips: bool = False,
) -> dict:
    """
    Merge a list of parsed proxy outbounds with the static config template.

    Parameters
    ----------
    outbounds:
        Proxy outbound dicts produced by proxy_parser.parse_links().  Tags
        are stable and unique by construction (stable_tag() is applied at
        parse time); no further deduplication is required before passing in.
    template_path:
        Path to config_template.json.  Defaults to the file next to this
        module.
    resolve_ips:
        Forwarded to proxy_parser.parse_links().  When True, each proxy
        hostname is resolved to IP addresses and one outbound is produced per
        IP before the outbounds list is passed in here.  This parameter is
        accepted here for documentation symmetry but the actual resolution
        happens in parse_links(); assemble_config() always receives an already-
        resolved (or unresolved) outbounds list.

    Returns
    -------
    A complete sing-box configuration dict ready for json.dumps().
    """
    template_path = Path(template_path)
    template: dict = json.loads(template_path.read_text(encoding="utf-8"))

    # When every outbound's server is already a resolved IP address, sing-box
    # has no hostname to look up for the proxy tunnel connection itself.
    # However a DNS rule with `"outbound": "any"` can still trigger a lookup
    # (e.g. as a routing hint derived from tls.server_name).  Replacing it
    # with an explicit reject suppresses the unnecessary query and log noise.
    if resolve_ips:
        dns_rules: list[dict] = template.get("dns", {}).get("rules", [])
        for i, rule in enumerate(dns_rules):
            if rule.get("outbound") == "any":
                dns_rules[i] = {"outbound": "any", "action": "reject"}
                break

    # Tags are stable and unique by construction: each parser applies
    # stable_tag() at parse time, so no post-parse deduplication is needed.
    proxy_tags = [ob["tag"] for ob in outbounds]

    # Production selector: carries live traffic via socks-in (port 2080).
    # select_proxy.py promotes the sweep winner here via PUT /proxies/main-proxy.
    production_selector: dict = {
        "type":      "selector",
        "tag":       "main-proxy",
        "outbounds": proxy_tags,
        "default":   proxy_tags[0],
        "interrupt_exist_connections": False
    }

    # Test selector: used exclusively by select_proxy.py via socks-test (port
    # 2082).  Switching this selector has no effect on live traffic.
    test_selector: dict = {
        "type":      "selector",
        "tag":       "test-proxy",
        "outbounds": proxy_tags,
        "default":   proxy_tags[0],
        "interrupt_exist_connections": False
    }

    direct: dict = {"type": "direct", "tag": "direct"}
    block:  dict = {"type": "block",  "tag": "block"}

    # Assemble the final outbounds list:
    #   main-proxy (production selector)
    #   test-proxy (test selector)
    #   parsed proxy outbounds (flat, one per resolved IP)
    #   direct -> block
    template["outbounds"] = [
        production_selector,
        test_selector,
        *outbounds,
        direct,
        block,
    ]

    return template


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(
        description="Assemble a complete sing-box config from a proxy link list."
    )
    source = ap.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "input",
        nargs="?",
        help="File containing proxy links (one per line), or '-' for stdin.",
    )
    source.add_argument(
        "--url",
        default=None,
        help="HTTP(S) URL to download proxy links from.",
    )
    ap.add_argument(
        "--template",
        default=str(_DEFAULT_TEMPLATE),
        help=f"Path to config_template.json (default: {_DEFAULT_TEMPLATE})",
    )
    ap.add_argument(
        "--out",
        default="config.json",
        help="Output path for the assembled sing-box config (default: config.json)",
    )
    ap.add_argument(
        "--rejected",
        default="rejected.txt",
        help="Output path for rejected/unparseable links (default: rejected.txt)",
    )
    ap.add_argument(
        "--resolve-ips",
        action="store_true",
        default=False,
        help=(
            "Resolve each proxy hostname to IP addresses and produce one "
            "outbound per IP.  Resolution failures are treated as parse "
            "failures and written to --rejected."
        ),
    )
    args = ap.parse_args()

    # Obtain proxy link list — from URL, file, or stdin.
    if args.url:
        print(f"Downloading proxy list from {args.url} ...")
        try:
            text = fetch_links(args.url)
        except (FetchError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            sys.exit(1)
        print(f"Downloaded {len(text)} bytes.")
    elif args.input == "-":
        text = sys.stdin.read()
    else:
        text = Path(args.input).read_text(encoding="utf-8")

    # Parse links.
    result = proxy_parser.parse_links(text, resolve_ips=args.resolve_ips)

    if not result.outbounds:
        print("No outbounds parsed — the assembled config will have an empty proxy group.")

    if args.resolve_ips:
        print(f"IP resolution enabled — outbounds expanded per resolved address.")

    # Assemble config.
    config = assemble_config(result.outbounds, template_path=args.template)

    # Write config.
    out_path = Path(args.out)
    out_path.write_text(
        json.dumps(config, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    print(f"{len(result.outbounds)} outbound(s) → {out_path}")

    # Write rejected links.
    if result.rejected:
        lines = [f"{link}\t# {reason}\n" for link, reason in result.rejected]
        rejected_path = Path(args.rejected)
        rejected_path.write_text("".join(lines), encoding="utf-8")
        print(f"{len(result.rejected)} link(s) could not be parsed → {rejected_path}")
    else:
        print("No rejected links.")


if __name__ == "__main__":
    main()