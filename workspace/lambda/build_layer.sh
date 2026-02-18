#!/bin/bash
#
# Build script for xray-knife Lambda layer
# This script creates a properly structured Lambda layer with the xray-knife binary
#

set -e  # Exit on any error

echo "=== xray-knife Lambda Layer Build Script ==="

# Configuration
LAYER_NAME="xray-knife-layer"
BINARY_URL="https://github.com/lilendian0x00/xray-knife/releases/download/v9.0.0/Xray-knife-linux-64.zip"
BUILD_DIR="./build"
LAYER_DIR="${BUILD_DIR}/${LAYER_NAME}"

# Clean previous builds
echo "Cleaning previous builds..."
rm -rf "${BUILD_DIR}"
mkdir -p "${LAYER_DIR}/bin"

# Download xray-knife binary
echo "Downloading xray-knife binary..."
cd "${BUILD_DIR}"
wget "${BINARY_URL}" -O xray-knife.zip

# Verify download
if [ ! -f "xray-knife.zip" ]; then
    echo "ERROR: Failed to download xray-knife binary"
    exit 1
fi

# Check file size
FILE_SIZE=$(stat -f%z "xray-knife.zip" 2>/dev/null || stat -c%s "xray-knife.zip")
echo "Downloaded file size: $((FILE_SIZE / 1024 / 1024)) MB"

if [ $FILE_SIZE -gt 52428800 ]; then
    echo "WARNING: File size exceeds 50 MB Lambda layer limit (zipped)"
    echo "Actual size: $((FILE_SIZE / 1024 / 1024)) MB"
fi

# Extract binary
echo "Extracting binary..."
unzip -q xray-knife.zip
rm xray-knife.zip

# Find the binary (it might be named differently)
BINARY=$(find . -name "xray-knife" -o -name "Xray-knife" | head -n 1)

if [ -z "$BINARY" ]; then
    echo "ERROR: Could not find xray-knife binary in extracted files"
    ls -la
    exit 1
fi

echo "Found binary: $BINARY"

# Move binary to layer structure
mv "$BINARY" "${LAYER_DIR}/bin/xray-knife"

# Set executable permissions
chmod +x "${LAYER_DIR}/bin/xray-knife"

# Verify binary works (basic check)
echo "Verifying binary..."
if "${LAYER_DIR}/bin/xray-knife" --version 2>/dev/null || "${LAYER_DIR}/bin/xray-knife" --help 2>/dev/null; then
    echo "Binary appears to be functional"
else
    echo "WARNING: Could not verify binary functionality"
fi

# Check for dependencies
echo "Checking binary dependencies..."
ldd "${LAYER_DIR}/bin/xray-knife" || echo "Note: ldd check failed or not available"

# Create layer zip
echo "Creating layer zip file..."
cd "${LAYER_DIR}"
zip -r "../${LAYER_NAME}.zip" .

# Return to original directory
cd ../../

# Final verification
LAYER_ZIP="${BUILD_DIR}/${LAYER_NAME}.zip"
if [ -f "$LAYER_ZIP" ]; then
    LAYER_SIZE=$(stat -f%z "$LAYER_ZIP" 2>/dev/null || stat -c%s "$LAYER_ZIP")
    echo ""
    echo "=== Build Complete ==="
    echo "Layer file: $LAYER_ZIP"
    echo "Layer size: $((LAYER_SIZE / 1024 / 1024)) MB (zipped)"
    
    if [ $LAYER_SIZE -gt 52428800 ]; then
        echo "ERROR: Layer exceeds 50 MB Lambda limit!"
        exit 1
    else
        echo "Layer size is within Lambda limits ✓"
    fi
    
    # Calculate unzipped size estimate
    UNZIPPED_ESTIMATE=$((LAYER_SIZE * 3))  # Rough estimate
    echo "Estimated unzipped size: $((UNZIPPED_ESTIMATE / 1024 / 1024)) MB"
    
    if [ $UNZIPPED_ESTIMATE -gt 262144000 ]; then
        echo "WARNING: Estimated unzipped size may exceed 250 MB limit"
    else
        echo "Estimated unzipped size is within Lambda limits ✓"
    fi
    
    echo ""
    echo "To upload this layer to AWS Lambda:"
    echo "aws lambda publish-layer-version \\"
    echo "    --layer-name xray-knife \\"
    echo "    --zip-file fileb://${LAYER_ZIP} \\"
    echo "    --compatible-runtimes python3.12 \\"
    echo "    --compatible-architectures x86_64"
else
    echo "ERROR: Layer zip file not created"
    exit 1
fi
