#!/bin/bash
#
# Manual testing script for xray-knife
# Run this on an Amazon Linux 2023 instance or Docker container to verify functionality
#

set -e

echo "=== xray-knife Manual Testing Script ==="
echo ""

# Check if xray-knife binary exists
if [ ! -f "./xray-knife" ]; then
    echo "ERROR: xray-knife binary not found in current directory"
    echo "Please download it first:"
    echo "wget https://github.com/lilendian0x00/xray-knife/releases/download/v9.0.0/Xray-knife-linux-64.zip"
    echo "unzip Xray-knife-linux-64.zip"
    exit 1
fi

chmod +x ./xray-knife

# Test 1: Check binary info
echo "Test 1: Binary Information"
echo "-------------------------"
file ./xray-knife
echo ""
ldd ./xray-knife || echo "ldd not available or static binary"
echo ""

# Test 2: Check help/version
echo "Test 2: Help/Version Output"
echo "-------------------------"
./xray-knife --help 2>&1 | head -20 || echo "Help command failed"
echo ""
./xray-knife --version 2>&1 || echo "Version command failed"
echo ""

# Test 3: Create sample proxy file
echo "Test 3: Creating Sample Proxy File"
echo "-------------------------"
cat > test_proxies.txt << 'EOF'
vmess://eyJ2IjoiMiIsInBzIjoidGVzdCIsImFkZCI6ImV4YW1wbGUuY29tIiwicG9ydCI6IjQ0MyIsImlkIjoiMTIzNDU2NzgtMTIzNC0xMjM0LTEyMzQtMTIzNDU2Nzg5MGFiIiwiYWlkIjoiMCIsIm5ldCI6IndzIiwidHlwZSI6Im5vbmUiLCJob3N0IjoiIiwicGF0aCI6Ii8iLCJ0bHMiOiJ0bHMifQ==
vless://12345678-1234-1234-1234-1234567890ab@test.example.com:443?encryption=none&security=tls&type=ws&host=test.example.com&path=%2F#test
trojan://password123@proxy.example.com:443?security=tls&type=tcp&headerType=none#test
ss://YWVzLTI1Ni1nY206cGFzc3dvcmQ=@ss.example.com:8388#test
EOF
echo "Created test_proxies.txt with 4 sample proxies"
cat test_proxies.txt
echo ""

# Test 4: Parse proxies
echo "Test 4: Parse Command"
echo "-------------------------"
export HOME=/tmp  # Simulate Lambda environment
echo "Running: ./xray-knife parse test_proxies.txt"
./xray-knife parse test_proxies.txt 2>&1 | head -50 || echo "Parse command failed"
echo ""

# Test 5: Try different parse options
echo "Test 5: Exploring Parse Options"
echo "-------------------------"
./xray-knife parse --help 2>&1 || echo "Parse help not available"
echo ""

# Try to get JSON output
echo "Attempting JSON output..."
./xray-knife parse test_proxies.txt --json 2>&1 | head -50 || echo "JSON flag not supported"
echo ""

# Test 6: Check for database creation
echo "Test 6: Database Creation Check"
echo "-------------------------"
echo "Checking for database files in /tmp..."
ls -la /tmp/.xray-knife/ 2>/dev/null || echo "No .xray-knife directory created"
ls -la ~/.xray-knife/ 2>/dev/null || echo "No .xray-knife directory in HOME"
echo ""

# Test 7: Memory usage
echo "Test 7: Memory Usage"
echo "-------------------------"
/usr/bin/time -v ./xray-knife parse test_proxies.txt 2>&1 | grep -E "(Maximum resident|Elapsed)" || echo "Memory metrics not available"
echo ""

# Test 8: DNS resolution test
echo "Test 8: DNS Resolution Test"
echo "-------------------------"
echo "Testing DNS resolution with nslookup..."
nslookup example.com | head -10
echo ""

echo "Testing DNS resolution with Python..."
python3 << 'PYTHON'
import socket
hostnames = ['example.com', 'test.example.com', 'proxy.example.com']
for host in hostnames:
    try:
        result = socket.getaddrinfo(host, None)
        ips = [r[4][0] for r in result if '.' in r[4][0]]
        print(f"{host} -> {', '.join(set(ips))}")
    except Exception as e:
        print(f"{host} -> ERROR: {e}")
PYTHON
echo ""

# Test 9: Performance with multiple proxies
echo "Test 9: Performance Test (100 proxies)"
echo "-------------------------"
# Generate 100 proxy entries
for i in {1..100}; do
    echo "vmess://eyJ2IjoiMiIsInBzIjoidGVzdCIsImFkZCI6InRlc3QkaS5leGFtcGxlLmNvbSIsInBvcnQiOiI0NDMiLCJpZCI6IjEyMzQ1Njc4LTEyMzQtMTIzNC0xMjM0LTEyMzQ1Njc4OTBhYiIsImFpZCI6IjAiLCJuZXQiOiJ3cyIsInR5cGUiOiJub25lIiwiaG9zdCI6IiIsInBhdGgiOiIvIiwidGxzIjoidGxzIn0="
done > test_100_proxies.txt

echo "Created 100 proxy entries..."
start_time=$(date +%s)
./xray-knife parse test_100_proxies.txt > /dev/null 2>&1 || echo "Failed to parse 100 proxies"
end_time=$(date +%s)
duration=$((end_time - start_time))
echo "Parsing 100 proxies took: ${duration} seconds"
echo ""

# Summary
echo "==========================="
echo "Testing Complete!"
echo "==========================="
echo ""
echo "Key Findings to Document:"
echo "1. Does xray-knife run on this system? (check Test 1-2)"
echo "2. What is the output format of 'parse' command? (check Test 4)"
echo "3. Can we extract DNS addresses easily? (check Test 4)"
echo "4. Does it create a database in /tmp? (check Test 6)"
echo "5. What is the performance like? (check Test 9)"
echo ""
echo "Next Steps:"
echo "- Update lambda_function.py based on actual xray-knife output format"
echo "- Verify all hostnames can be extracted: example.com, test.example.com, proxy.example.com, ss.example.com"
echo "- Test with real proxy list URLs"
echo "- Benchmark Lambda cold start time with 18.7 MB layer"

# Cleanup
rm -f test_proxies.txt test_100_proxies.txt
