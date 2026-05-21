#!/bin/bash
set -euo pipefail
IFS=$'\n\t'

RULES_FILE="${1:-/etc/testfw/testfw.rules}"
CHAIN="TESTFW"

# Create chain on first run; flush it on subsequent runs so re-applying is clean
iptables -N "$CHAIN" 2>/dev/null || iptables -F "$CHAIN"

# Ensure OUTPUT jumps to the chain; only insert if the jump is not already there
iptables -C OUTPUT -j "$CHAIN" 2>/dev/null || iptables -I OUTPUT 1 -j "$CHAIN"

if [[ ! -f "$RULES_FILE" ]]; then
    echo "Rules file not found: $RULES_FILE"
    echo "TESTFW chain is empty (all traffic allowed)."
    exit 0
fi

while IFS= read -r line || [[ -n "$line" ]]; do
    [[ "$line" =~ ^[[:space:]]*# ]] && continue
    [[ "$line" =~ ^[[:space:]]*$ ]] && continue

    if [[ "$line" =~ ^ip[[:space:]]+([0-9.]+)$ ]]; then
        ip="${BASH_REMATCH[1]}"
        iptables -A "$CHAIN" -d "$ip" -j DROP
        echo "Blocked IP: $ip"

    elif [[ "$line" =~ ^port[[:space:]]+(tcp|udp)[[:space:]]+([0-9]+)$ ]]; then
        proto="${BASH_REMATCH[1]}"
        port="${BASH_REMATCH[2]}"
        iptables -A "$CHAIN" -p "$proto" --dport "$port" -j DROP
        echo "Blocked port: $proto/$port"

    elif [[ "$line" =~ ^ip[[:space:]]+([0-9.]+)[[:space:]]+port[[:space:]]+(tcp|udp)[[:space:]]+([0-9]+)$ ]]; then
        ip="${BASH_REMATCH[1]}"
        proto="${BASH_REMATCH[2]}"
        port="${BASH_REMATCH[3]}"
        iptables -A "$CHAIN" -d "$ip" -p "$proto" --dport "$port" -j DROP
        echo "Blocked IP+port: $ip $proto/$port"

    elif [[ "$line" =~ ^host[[:space:]]+([^[:space:]]+)$ ]]; then
        hostname="${BASH_REMATCH[1]}"
        ips=$(getent ahosts "$hostname" 2>/dev/null | awk '{print $1}' | sort -u)
        if [[ -z "$ips" ]]; then
            echo "WARNING: could not resolve $hostname, skipping"
            continue
        fi
        while IFS= read -r ip; do
            iptables -A "$CHAIN" -d "$ip" -j DROP
            echo "Blocked host $hostname -> $ip"
        done <<< "$ips"

    else
        echo "WARNING: unrecognized rule: $line"
    fi
done < "$RULES_FILE"

echo "Done."
