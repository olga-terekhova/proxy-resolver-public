"""
config_assembler.py

Phase 2 config assembler.

Loads config_template.json (all blocks except outbounds), then merges in the
outbound list produced by proxy_parser.parse_links() to produce a complete,
deployable sing-box configuration.

Outbound structure (Phase 2):
  - A single `urltest` group tagged "proxy" wrapping all parsed proxy outbounds
  - The parsed proxy outbounds themselves
  - A `direct` outbound
  - A `block` outbound

Usage (CLI):
  python config_assembler.py links.txt
  python config_assembler.py links.txt --template config_template.json \\
      --out config.json --rejected rejected.txt

Programmatic usage:
  from config_assembler import assemble_config
  config = assemble_config(outbounds, template_path="config_template.json")
"""

import argparse
import json
import sys
from pathlib import Path

# proxy_parser is expected to live alongside this file (same package / directory).
import proxy_parser


# ---------------------------------------------------------------------------
# Core assembler
# ---------------------------------------------------------------------------

_DEFAULT_TEMPLATE = Path(__file__).with_name("config_template.json")

_URLTEST_INTERVAL  = "10m"
_URLTEST_URL       = "https://www.gstatic.com/generate_204"
_URLTEST_TOLERANCE = 50   # ms


def assemble_config(
    outbounds: list[dict],
    template_path: Path | str = _DEFAULT_TEMPLATE,
) -> dict:
    """
    Merge a list of parsed proxy outbounds with the static config template.

    Parameters
    ----------
    outbounds:
        Proxy outbound dicts produced by proxy_parser.parse_links() (already
        de-duplicated by the caller or by proxy_parser.deduplicate_tags).
    template_path:
        Path to config_template.json.  Defaults to the file next to this
        module.

    Returns
    -------
    A complete sing-box configuration dict ready for json.dumps().
    """
    template_path = Path(template_path)
    template: dict = json.loads(template_path.read_text(encoding="utf-8"))

    proxy_parser.deduplicate_tags(outbounds)

    # Build the structural outbounds.
    proxy_group: dict = {
        "type":      "urltest",
        "tag":       "proxy",
        "outbounds": [ob["tag"] for ob in outbounds],
        "url":       _URLTEST_URL,
        "interval":  _URLTEST_INTERVAL,
        "tolerance": _URLTEST_TOLERANCE,
    }
    direct: dict = {"type": "direct", "tag": "direct"}
    block:  dict = {"type": "block",  "tag": "block"}

    # Assemble the final outbounds list:
    #   proxy (urltest group) → parsed proxy outbounds → direct → block
    template["outbounds"] = [proxy_group, *outbounds, direct, block]

    return template


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(
        description="Assemble a complete sing-box config from a proxy link list."
    )
    ap.add_argument(
        "input",
        help="File containing proxy links (one per line), or '-' for stdin.",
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
    args = ap.parse_args()

    # Read proxy link list.
    if args.input == "-":
        text = sys.stdin.read()
    else:
        text = Path(args.input).read_text(encoding="utf-8")

    # Parse links.
    result = proxy_parser.parse_links(text)

    if not result.outbounds:
        print("No outbounds parsed — the assembled config will have an empty proxy group.")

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
