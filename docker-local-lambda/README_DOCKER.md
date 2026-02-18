# Docker-Based Lambda Environment Testing

This directory contains a Docker setup that mimics the AWS Lambda Python 3.12 environment for local testing.

## What This Simulates

✅ **Amazon Linux 2023** base image (same as Lambda)
✅ **Python 3.12** runtime
✅ **Read-only /opt** directory (Lambda layers location)
✅ **Writable /tmp** directory (512 MB, same as Lambda)
✅ **HOME=/tmp** environment variable
✅ **xray-knife binary** installed in /opt/bin
✅ **/var/task** working directory (Lambda's default)

## Prerequisites

- Docker installed
- Docker Compose installed (optional, but recommended)

## Quick Start

### Option 1: Using Docker Compose (Recommended)

```bash
# Build and start the container
docker-compose up -d

# Enter the container
docker-compose exec lambda-test bash

# Inside the container, run tests
./test_in_container.sh

# When done
docker-compose down
```

### Option 2: Using Docker Directly

```bash
# Build the image
docker build -t lambda-poc .

# Run the container
docker run -it --rm \
  -v $(pwd)/lambda_function.py:/var/task/lambda_function.py:ro \
  -v $(pwd)/test_in_container.sh:/var/task/test_in_container.sh:ro \
  --tmpfs /tmp:size=512M \
  lambda-poc

# Inside the container, run tests
./test_in_container.sh
```

## What Gets Tested

The `test_in_container.sh` script verifies:

1. ✅ Python 3.12 is correctly installed
2. ✅ xray-knife binary is accessible and executable
3. ✅ /opt directory is read-only
4. ✅ /tmp directory is writable
5. ✅ HOME environment variable is set to /tmp
6. ✅ xray-knife can parse proxy configurations
7. ✅ Lambda function handler imports successfully
8. ✅ Fallback parser works correctly
9. ✅ DNS resolution works

## Manual Testing Inside Container

Once inside the container, you can run manual tests:

```bash
# Check Python version
python3 --version

# Test xray-knife directly
/opt/bin/xray-knife --help
/opt/bin/xray-knife parse /tmp/test_proxies.txt

# Test Lambda function
python3 -c "from lambda_function import lambda_handler; print('Import successful!')"

# Run comprehensive tests
./test_in_container.sh

# Test xray-knife with sample proxies
cat > /tmp/proxies.txt << 'EOF'
vmess://eyJ2IjoiMiIsInBzIjoidGVzdCIsImFkZCI6ImV4YW1wbGUuY29tIiwicG9ydCI6IjQ0MyIsImlkIjoiMTIzNDU2NzgtMTIzNC0xMjM0LTEyMzQtMTIzNDU2Nzg5MGFiIiwiYWlkIjoiMCIsIm5ldCI6IndzIiwidHlwZSI6Im5vbmUiLCJob3N0IjoiIiwicGF0aCI6Ii8iLCJ0bHMiOiJ0bHMifQ==
EOF

/opt/bin/xray-knife parse /tmp/proxies.txt
```

## Key Differences from Real Lambda

| Feature | Real Lambda | This Docker Environment |
|---------|-------------|-------------------------|
| Network egress | Restricted by VPC | Full access |
| Execution time | 15 min max | No limit |
| Memory limit | 128-10240 MB | Limited by Docker |
| /tmp size | 512 MB-10 GB | 512 MB (configurable) |
| Cold starts | Yes (~2-5 sec) | No (instant) |
| IAM permissions | Role-based | No IAM |

## Troubleshooting

### xray-knife not found
```bash
# Check if it's in PATH
echo $PATH
which xray-knife

# Try absolute path
/opt/bin/xray-knife --version
```

### Permission denied on /opt
```bash
# This is expected! /opt should be read-only
# Verify it's working correctly:
touch /opt/test  # Should fail
echo "Read-only /opt is working correctly"
```

### Cannot write to /tmp
```bash
# Check /tmp permissions
ls -la / | grep tmp

# Verify tmpfs is mounted
df -h | grep tmp

# Try creating a file
touch /tmp/test && echo "Success!" || echo "Failed!"
```

### Lambda function import errors
```bash
# Check if lambda_function.py is present
ls -la /var/task/

# Check Python path
python3 -c "import sys; print('\n'.join(sys.path))"

# Try manual import
python3 -c "import lambda_function"
```

## File Structure

```
.
├── Dockerfile              # Lambda environment definition
├── docker-compose.yml      # Docker Compose configuration
├── lambda_function.py      # Lambda handler code
├── test_in_container.sh    # Comprehensive test suite
├── requirements.txt        # Python dependencies
└── README_DOCKER.md        # This file
```

## Next Steps After Testing

1. **Document xray-knife output format** - Check parse command output
2. **Update lambda_function.py** - Modify `extract_addresses_from_output()` based on actual output
3. **Test with real proxy URLs** - Once xray-knife behavior is understood
4. **Deploy to AWS Lambda** - Use the deployment scripts
5. **Benchmark cold start time** - Test actual Lambda performance

## Updating Lambda Function Code

The lambda_function.py is mounted as read-only. To update it:

```bash
# Exit the container
exit

# Edit the file on your host machine
vim lambda_function.py

# Restart the container to pick up changes
docker-compose restart lambda-test
docker-compose exec lambda-test bash
```

## Cleaning Up

```bash
# Stop and remove containers
docker-compose down

# Remove the image
docker rmi lambda-poc

# Remove all Docker resources (careful!)
docker system prune -a
```

## Advanced Usage

### Running Specific Commands

```bash
# Run a specific command without interactive shell
docker-compose run --rm lambda-test python3 --version

# Run xray-knife directly
docker-compose run --rm lambda-test /opt/bin/xray-knife --help

# Run Lambda function test
docker-compose run --rm lambda-test ./test_in_container.sh
```

### Debugging

```bash
# Start container with bash
docker-compose exec lambda-test bash

# Check environment variables
env | grep -E "(HOME|PATH|LAMBDA)"

# Check file permissions
ls -la /opt/
ls -la /tmp/

# Monitor xray-knife execution
strace /opt/bin/xray-knife parse /tmp/test.txt 2>&1 | grep -E "(open|write|read)"
```

## Resources

- [AWS Lambda Runtimes](https://docs.aws.amazon.com/lambda/latest/dg/lambda-runtimes.html)
- [Lambda Execution Environment](https://docs.aws.amazon.com/lambda/latest/dg/lambda-runtime-environment.html)
- [Amazon Linux 2023](https://aws.amazon.com/linux/amazon-linux-2023/)
- [xray-knife GitHub](https://github.com/lilendian0x00/xray-knife)
