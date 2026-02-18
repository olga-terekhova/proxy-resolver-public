# Simulates AWS Lambda Python 3.12 runtime environment
# Based on Amazon Linux 2023 with read-only /opt (as Lambda layers are)

FROM public.ecr.aws/amazonlinux/amazonlinux:2023

# Install Python 3.12 and tools needed to set up the environment
RUN dnf install -y \
        python3.12 \
        python3.12-pip \
        shadow-utils \
        unzip \
        wget \
    && dnf clean all

# Download xray-knife into /opt/bin
RUN mkdir -p /opt/bin \
    && wget -q https://github.com/lilendian0x00/xray-knife/releases/download/v9.0.0/Xray-knife-linux-64.zip -O /tmp/xray-knife.zip \
    && unzip -q /tmp/xray-knife.zip -d /tmp/xray-knife \
    && mv /tmp/xray-knife/xray-knife /opt/bin/xray-knife \
    && chmod +x /opt/bin/xray-knife \
    && rm -rf /tmp/xray-knife /tmp/xray-knife.zip

# Lock down /opt to simulate Lambda's read-only layer filesystem
RUN chmod -R 555 /opt

# Install Python dependencies
RUN pip3.12 install --no-cache-dir requests==2.31.0

# Create non-root user to mirror Lambda's execution environment
# (root bypasses permission checks, so /opt would appear writable without this)
RUN useradd -m -u 1000 lambda

# Mirror Lambda's environment variables
ENV HOME=/tmp
ENV PATH=/opt/bin:$PATH

# Copy function code into Lambda's default working directory
WORKDIR /var/task
COPY --chown=lambda:lambda lambda_function.py .

USER lambda

# Run environment checks then drop into a shell for manual testing
CMD echo "=== Environment ===" \
    && echo "OS:        $(cat /etc/os-release | grep PRETTY_NAME | cut -d= -f2)" \
    && echo "Python:    $(python3.12 --version)" \
    && echo "xray-knife: $(/opt/bin/xray-knife --version 2>&1 | head -1)" \
    && echo "" \
    && echo "=== Filesystem checks ===" \
    && (touch /opt/probe 2>/dev/null && echo "FAIL /opt is writable" || echo "PASS /opt is read-only") \
    && (touch /tmp/probe 2>/dev/null && rm /tmp/probe && echo "PASS /tmp is writable" || echo "FAIL /tmp is not writable") \
    && echo "PASS HOME=$HOME" \
    && echo "" \
    && echo "=== xray-knife parse (3 sample proxies) ===" \
    && printf '%s\n' \
        'vmess://eyJ2IjoiMiIsInBzIjoidGVzdCIsImFkZCI6ImV4YW1wbGUuY29tIiwicG9ydCI6IjQ0MyIsImlkIjoiMTIzNDU2NzgtMTIzNC0xMjM0LTEyMzQtMTIzNDU2Nzg5MGFiIiwiYWlkIjoiMCIsIm5ldCI6IndzIiwidHlwZSI6Im5vbmUiLCJob3N0IjoiZXhhbXBsZS5jb20iLCJwYXRoIjoiLyIsInRscyI6InRscyJ9' \
        'vless://12345678-1234-1234-1234-1234567890ab@vless.example.com:443?encryption=none&security=tls&type=ws#test' \
        'trojan://password123@trojan.example.com:443?security=tls#test' \
        > /tmp/sample_proxies.txt \
    && /opt/bin/xray-knife parse -f /tmp/sample_proxies.txt --json \
    && echo "" \
    && echo "=== Ready. Run 'docker run -it <image> bash' for interactive shell ==="