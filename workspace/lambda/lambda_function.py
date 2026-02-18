"""
AWS Lambda Function: Proxy DNS Resolver
Using xray-knife binary + Python orchestration (Option 2)

This Lambda function:
1. Downloads a proxy list from a URL
2. Uses xray-knife to parse proxy configurations
3. Extracts DNS hostnames and resolves them to IPs
4. Returns JSON output with DNS and IP addresses
"""

import json
import subprocess
import os
import socket
import requests
from typing import Dict, List, Set
from urllib.parse import urlparse, parse_qs
import base64
import tempfile


# Configuration
XRAY_KNIFE_PATH = '/opt/bin/xray-knife'
HOME_DIR = '/tmp'  # Redirect xray-knife's home directory to writable /tmp


def lambda_handler(event, context):
    """
    Main Lambda handler
    
    Expected event format:
    {
        "proxy_url": "https://example.com/proxies.txt",
        "resolve_dns": true  // Optional, defaults to true
    }
    
    Returns:
    {
        "dns_addresses": ["example.com", "test.com"],
        "ip_addresses": ["1.2.3.4", "5.6.7.8"],
        "proxy_count": 10,
        "success": true
    }
    """
    
    # Set HOME to /tmp for xray-knife database/config
    os.environ['HOME'] = HOME_DIR
    
    try:
        # Extract parameters
        proxy_url = event.get('proxy_url')
        resolve_dns = event.get('resolve_dns', True)
        
        if not proxy_url:
            return error_response("Missing 'proxy_url' parameter")
        
        # Step 1: Download proxy list
        print(f"Downloading proxy list from: {proxy_url}")
        proxy_content = download_proxy_list(proxy_url)
        
        if not proxy_content:
            return error_response("Failed to download proxy list or list is empty")
        
        # Step 2: Parse proxies with xray-knife
        print(f"Parsing {len(proxy_content.splitlines())} proxy entries")
        dns_addresses = parse_proxies_with_xray_knife(proxy_content)
        
        if not dns_addresses:
            return error_response("No valid proxy addresses found")
        
        # Step 3: Resolve DNS to IPs (if requested)
        ip_addresses = []
        if resolve_dns:
            print(f"Resolving {len(dns_addresses)} DNS addresses")
            ip_addresses = resolve_dns_addresses(dns_addresses)
        
        # Step 4: Format response
        response = {
            "success": True,
            "proxy_count": len(dns_addresses),
            "dns_addresses": sorted(list(dns_addresses)),
            "ip_addresses": sorted(list(ip_addresses)),
            "statistics": {
                "unique_dns": len(dns_addresses),
                "unique_ips": len(ip_addresses),
                "dns_resolved": len(ip_addresses) if resolve_dns else 0
            }
        }
        
        return {
            "statusCode": 200,
            "body": json.dumps(response, indent=2)
        }
        
    except Exception as e:
        print(f"Error in lambda_handler: {str(e)}")
        return error_response(str(e))


def download_proxy_list(url: str) -> str:
    """Download proxy list from URL"""
    try:
        response = requests.get(url, timeout=30)
        response.raise_for_status()
        return response.text
    except Exception as e:
        print(f"Error downloading proxy list: {str(e)}")
        raise


def parse_proxies_with_xray_knife(proxy_content: str) -> Set[str]:
    """
    Parse proxy configurations using xray-knife binary
    Returns set of DNS hostnames/addresses
    """
    dns_addresses = set()
    
    # Write proxy content to temporary file
    with tempfile.NamedTemporaryFile(mode='w', delete=False, suffix='.txt') as f:
        f.write(proxy_content)
        temp_file = f.name
    
    try:
        # Call xray-knife parse command
        # Note: We need to determine the exact command syntax through testing
        # This is a placeholder - actual command may differ
        result = subprocess.run(
            [XRAY_KNIFE_PATH, 'parse', temp_file],
            capture_output=True,
            text=True,
            timeout=60
        )
        
        if result.returncode != 0:
            print(f"xray-knife error: {result.stderr}")
            # Fallback to manual parsing if xray-knife fails
            return parse_proxies_fallback(proxy_content)
        
        # Parse xray-knife output to extract addresses
        # The exact format depends on xray-knife's output
        # This is a placeholder - needs to be updated based on actual output
        output = result.stdout
        dns_addresses = extract_addresses_from_output(output)
        
    finally:
        # Clean up temp file
        os.unlink(temp_file)
    
    return dns_addresses


def extract_addresses_from_output(output: str) -> Set[str]:
    """
    Extract DNS addresses from xray-knife output
    TODO: Update this based on actual xray-knife output format
    """
    addresses = set()
    
    # Placeholder: Parse JSON output if xray-knife provides it
    try:
        data = json.loads(output)
        # Extract addresses from JSON structure
        # Exact path depends on xray-knife output format
        if isinstance(data, list):
            for item in data:
                if 'address' in item:
                    addresses.add(item['address'])
                elif 'add' in item:
                    addresses.add(item['add'])
                elif 'server' in item:
                    addresses.add(item['server'])
    except json.JSONDecodeError:
        # If not JSON, try parsing as text
        for line in output.splitlines():
            # Look for hostname patterns
            # This is very simplified - needs refinement
            if 'address:' in line.lower():
                addr = line.split(':', 1)[1].strip()
                if addr and not addr.startswith('['):  # Skip IPv6 for now
                    addresses.add(addr)
    
    return addresses


def parse_proxies_fallback(proxy_content: str) -> Set[str]:
    """
    Fallback parser in case xray-knife doesn't work
    Parses common proxy formats manually
    """
    addresses = set()
    
    for line in proxy_content.splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        
        try:
            # vmess://
            if line.startswith('vmess://'):
                addr = parse_vmess(line)
                if addr:
                    addresses.add(addr)
            
            # vless:// or trojan://
            elif line.startswith(('vless://', 'trojan://')):
                addr = parse_vless_trojan(line)
                if addr:
                    addresses.add(addr)
            
            # ss:// (shadowsocks)
            elif line.startswith('ss://'):
                addr = parse_shadowsocks(line)
                if addr:
                    addresses.add(addr)
        
        except Exception as e:
            print(f"Error parsing line: {str(e)}")
            continue
    
    return addresses


def parse_vmess(url: str) -> str:
    """Parse vmess:// URL to extract address"""
    try:
        # vmess://base64encoded_json
        encoded = url.replace('vmess://', '')
        decoded = base64.b64decode(encoded).decode('utf-8')
        config = json.loads(decoded)
        return config.get('add') or config.get('address')
    except:
        return None


def parse_vless_trojan(url: str) -> str:
    """Parse vless:// or trojan:// URL to extract address"""
    try:
        # Format: protocol://uuid@address:port?params#name
        parsed = urlparse(url)
        # Extract address from netloc (removes port)
        address = parsed.netloc.split('@')[1].split(':')[0]
        return address
    except:
        return None


def parse_shadowsocks(url: str) -> str:
    """Parse ss:// URL to extract address"""
    try:
        # ss://base64(method:password)@address:port
        url_part = url.replace('ss://', '')
        if '@' in url_part:
            address_part = url_part.split('@')[1]
            address = address_part.split(':')[0]
            return address
    except:
        return None


def resolve_dns_addresses(dns_addresses: Set[str]) -> Set[str]:
    """
    Resolve DNS hostnames to IP addresses
    """
    ip_addresses = set()
    
    for hostname in dns_addresses:
        try:
            # Use socket.getaddrinfo for DNS resolution
            results = socket.getaddrinfo(hostname, None)
            for result in results:
                ip = result[4][0]
                # Only add IPv4 addresses (filter out IPv6)
                if '.' in ip and ':' not in ip:
                    ip_addresses.add(ip)
        except socket.gaierror as e:
            print(f"DNS resolution failed for {hostname}: {str(e)}")
            continue
        except Exception as e:
            print(f"Unexpected error resolving {hostname}: {str(e)}")
            continue
    
    return ip_addresses


def error_response(message: str) -> Dict:
    """Return error response"""
    return {
        "statusCode": 400,
        "body": json.dumps({
            "success": False,
            "error": message
        })
    }


# For local testing
if __name__ == "__main__":
    # Test event
    test_event = {
        "proxy_url": "https://example.com/proxies.txt",
        "resolve_dns": True
    }
    
    # Mock context
    class Context:
        function_name = "test"
        memory_limit_in_mb = 512
        invoked_function_arn = "test"
        aws_request_id = "test"
    
    result = lambda_handler(test_event, Context())
    print(json.dumps(result, indent=2))
