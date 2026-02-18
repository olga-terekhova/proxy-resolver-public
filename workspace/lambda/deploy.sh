#!/bin/bash
#
# Deploy Lambda function with xray-knife layer
#

set -e

echo "=== Lambda Function Deployment Script ==="

# Configuration
FUNCTION_NAME="proxy-dns-resolver"
RUNTIME="python3.12"
HANDLER="lambda_function.lambda_handler"
ROLE_ARN="arn:aws:iam::YOUR_ACCOUNT_ID:role/lambda-execution-role"  # UPDATE THIS
LAYER_ARN=""  # Will be populated after layer upload
REGION="us-east-1"  # UPDATE THIS
TIMEOUT=300  # 5 minutes
MEMORY=512

# Step 1: Build and upload layer
echo "Step 1: Building xray-knife layer..."
./build_layer.sh

echo ""
echo "Step 2: Uploading layer to AWS Lambda..."
LAYER_RESPONSE=$(aws lambda publish-layer-version \
    --layer-name xray-knife \
    --zip-file fileb://build/xray-knife-layer.zip \
    --compatible-runtimes python3.12 \
    --compatible-architectures x86_64 \
    --region "${REGION}" \
    --output json)

LAYER_ARN=$(echo "$LAYER_RESPONSE" | jq -r '.LayerVersionArn')
echo "Layer uploaded: $LAYER_ARN"

# Step 2: Package Lambda function
echo ""
echo "Step 3: Packaging Lambda function..."
rm -rf package lambda-deployment.zip
mkdir -p package

# Install dependencies
pip install -r requirements.txt -t package/ --quiet

# Copy Lambda function code
cp lambda_function.py package/

# Create deployment package
cd package
zip -r ../lambda-deployment.zip . -q
cd ..

echo "Deployment package created: lambda-deployment.zip"
PACKAGE_SIZE=$(stat -f%z "lambda-deployment.zip" 2>/dev/null || stat -c%s "lambda-deployment.zip")
echo "Package size: $((PACKAGE_SIZE / 1024)) KB"

# Step 3: Create or update Lambda function
echo ""
echo "Step 4: Deploying Lambda function..."

# Check if function exists
if aws lambda get-function --function-name "${FUNCTION_NAME}" --region "${REGION}" 2>/dev/null; then
    echo "Function exists, updating..."
    
    # Update function code
    aws lambda update-function-code \
        --function-name "${FUNCTION_NAME}" \
        --zip-file fileb://lambda-deployment.zip \
        --region "${REGION}"
    
    # Update function configuration
    aws lambda update-function-configuration \
        --function-name "${FUNCTION_NAME}" \
        --runtime "${RUNTIME}" \
        --handler "${HANDLER}" \
        --timeout "${TIMEOUT}" \
        --memory-size "${MEMORY}" \
        --layers "${LAYER_ARN}" \
        --environment "Variables={HOME=/tmp}" \
        --region "${REGION}"
else
    echo "Creating new function..."
    
    aws lambda create-function \
        --function-name "${FUNCTION_NAME}" \
        --runtime "${RUNTIME}" \
        --role "${ROLE_ARN}" \
        --handler "${HANDLER}" \
        --zip-file fileb://lambda-deployment.zip \
        --timeout "${TIMEOUT}" \
        --memory-size "${MEMORY}" \
        --layers "${LAYER_ARN}" \
        --environment "Variables={HOME=/tmp}" \
        --region "${REGION}"
fi

echo ""
echo "=== Deployment Complete ==="
echo "Function name: ${FUNCTION_NAME}"
echo "Region: ${REGION}"
echo "Layer ARN: ${LAYER_ARN}"
echo ""
echo "Test the function with:"
echo "aws lambda invoke \\"
echo "    --function-name ${FUNCTION_NAME} \\"
echo "    --payload '{\"proxy_url\":\"https://example.com/proxies.txt\"}' \\"
echo "    --region ${REGION} \\"
echo "    response.json"
