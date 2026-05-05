#!/usr/bin/env bash
# deploy.sh -- package and deploy the config-generator Lambda function,
# then update the operational CloudFormation stack.
#
# Run from inside the deployer container:
#   docker compose run --rm deployer bash deploy/deploy.sh
#
# Required environment variables (injected from .env via docker-compose):
#   PROJECT_NAME       -- e.g. proxy-config-converter
#   TEAM_NAME          -- e.g. myteam
#   ENV                -- dev or prod
#   PROXY_LIST_URL     -- URL of the proxy link list
#   AWS_ACCESS_KEY_ID
#   AWS_SECRET_ACCESS_KEY
#   AWS_DEFAULT_REGION

set -euo pipefail

# ---------------------------------------------------------------------------
# Validate required environment variables
# ---------------------------------------------------------------------------
REQUIRED_VARS=(
    PROJECT_NAME
    TEAM_NAME
    ENV
    PROXY_LIST_URL
    AWS_ACCESS_KEY_ID
    AWS_SECRET_ACCESS_KEY
    AWS_DEFAULT_REGION
    AWS_ACCOUNT_ID
    ROUTE53_CROSS_ACCOUNT_ROLE_ARN
    ROUTE53_HOSTED_ZONE_ID
    ROUTE53_HOSTNAME
    SHARED_SECRET_HEX
)

for var in "${REQUIRED_VARS[@]}"; do
    if [[ -z "${!var:-}" ]]; then
        echo "ERROR: required environment variable $var is not set" >&2
        exit 1
    fi
done

# ---------------------------------------------------------------------------
# Derived values
# ---------------------------------------------------------------------------
ACCOUNT_ID="${AWS_ACCOUNT_ID}"
REGION="${AWS_DEFAULT_REGION}"

# Derived from bootstrap-project.yaml naming convention -- no need to store in .env
CF_ROLE_ARN="arn:aws:iam::${ACCOUNT_ID}:role/${PROJECT_NAME}-cloudformation-role"

ARTIFACTS_BUCKET="${TEAM_NAME}-artifacts-${ACCOUNT_ID}-${REGION}-an"
ZIP_S3_KEY="${PROJECT_NAME}/${ENV}/config-generator.zip"

OPERATIONAL_STACK="${PROJECT_NAME}-${ENV}"

SOURCE_DIR="/workspace/src/config-generator"
ZIP_PATH="/tmp/config-generator.zip"

echo "==> Deploying ${PROJECT_NAME} to ${ENV}"
echo "    Account : ${ACCOUNT_ID}"
echo "    Region  : ${REGION}"
echo "    Stack   : ${OPERATIONAL_STACK}"
echo "    Bucket  : ${ARTIFACTS_BUCKET}"
echo "    S3 key  : ${ZIP_S3_KEY}"

# ---------------------------------------------------------------------------
# Step 1 -- Package Lambda source + dependencies
# ---------------------------------------------------------------------------
echo ""
echo "==> Step 1: packaging Lambda source and dependencies from ${SOURCE_DIR}"

if [[ ! -d "${SOURCE_DIR}" ]]; then
    echo "ERROR: source directory not found: ${SOURCE_DIR}" >&2
    exit 1
fi

STAGING_DIR=$(mktemp -d)
cp -r "${SOURCE_DIR}/." "${STAGING_DIR}/"

echo "    Installing dependencies into staging directory..."
pip install \
    --platform manylinux2014_x86_64 \
    --implementation cp \
    --python-version 3.12 \
    --only-binary :all: \
    --target "${STAGING_DIR}" \
    cryptography

rm -f "${ZIP_PATH}"
cd "${STAGING_DIR}"
zip -r "${ZIP_PATH}" . -x "*.pyc" -x "__pycache__/*" -x "*.egg-info/*" -x "*.dist-info/*"
cd - > /dev/null
rm -rf "${STAGING_DIR}"

echo "    Created: ${ZIP_PATH}"

# ---------------------------------------------------------------------------
# Step 2 -- Upload zip to artifacts bucket
# ---------------------------------------------------------------------------
echo ""
echo "==> Step 2: uploading zip to s3://${ARTIFACTS_BUCKET}/${ZIP_S3_KEY}"

aws s3 cp "${ZIP_PATH}" "s3://${ARTIFACTS_BUCKET}/${ZIP_S3_KEY}"

echo "    Upload complete."

# ---------------------------------------------------------------------------
# Step 3 -- Update (or create) the operational CloudFormation stack
# Responsible for configuration changes only (env vars, IAM, alarms, etc.).
# Lambda code is always refreshed separately in Step 4.
# ---------------------------------------------------------------------------
echo ""
echo "==> Step 3: updating CloudFormation stack '${OPERATIONAL_STACK}'"

# Check whether the stack already exists.
# create-stack is used for the first deploy; update-stack for subsequent ones.
STACK_STATUS=$(aws cloudformation describe-stacks \
    --stack-name "${OPERATIONAL_STACK}" \
    --query "Stacks[0].StackStatus" \
    --output text 2>/dev/null || echo "DOES_NOT_EXIST")

PARAMETER_OVERRIDES=(
    "ParameterKey=ProjectName,ParameterValue=${PROJECT_NAME}"
    "ParameterKey=TeamName,ParameterValue=${TEAM_NAME}"
    "ParameterKey=Env,ParameterValue=${ENV}"
    "ParameterKey=ProxyListUrl,ParameterValue=${PROXY_LIST_URL}"
    "ParameterKey=Route53CrossAccountRoleArn,ParameterValue=${ROUTE53_CROSS_ACCOUNT_ROLE_ARN}"
    "ParameterKey=Route53HostedZoneId,ParameterValue=${ROUTE53_HOSTED_ZONE_ID}"
    "ParameterKey=Route53Hostname,ParameterValue=${ROUTE53_HOSTNAME}"
    "ParameterKey=SharedSecretHex,ParameterValue=${SHARED_SECRET_HEX}"
)

TEMPLATE_PATH="file:///workspace/infrastructure/operational.yaml"

if [[ "${STACK_STATUS}" == "DOES_NOT_EXIST" ]]; then
    echo "    Stack not found -- running create-stack"
    aws cloudformation create-stack \
        --stack-name "${OPERATIONAL_STACK}" \
        --template-body "${TEMPLATE_PATH}" \
        --capabilities CAPABILITY_NAMED_IAM \
        --role-arn "${CF_ROLE_ARN}" \
        --parameters "${PARAMETER_OVERRIDES[@]}"

    echo "    Waiting for stack creation to complete..."
    aws cloudformation wait stack-create-complete \
        --stack-name "${OPERATIONAL_STACK}"
else
    echo "    Stack exists (status: ${STACK_STATUS}) -- running update-stack"
    # CF cannot detect a code change when the S3 key is static, so "No updates"
    # is a normal outcome for code-only deploys -- treat it as success.
    CF_ERR=$(mktemp)
    if aws cloudformation update-stack \
            --stack-name "${OPERATIONAL_STACK}" \
            --template-body "${TEMPLATE_PATH}" \
            --capabilities CAPABILITY_NAMED_IAM \
            --role-arn "${CF_ROLE_ARN}" \
            --parameters "${PARAMETER_OVERRIDES[@]}" 2>"${CF_ERR}"; then

        echo "    Waiting for stack update to complete..."
        aws cloudformation wait stack-update-complete \
            --stack-name "${OPERATIONAL_STACK}"

    elif grep -q "No updates are to be performed" "${CF_ERR}"; then
        echo "    No configuration changes detected."

    else
        cat "${CF_ERR}" >&2
        exit 1
    fi
    rm -f "${CF_ERR}"
fi

# ---------------------------------------------------------------------------
# Step 4 -- Update Lambda function code
# Always runs, regardless of whether CF made changes. CF tracks declared
# template values, not S3 object content, so it never detects a code change
# when the S3 key is static. deploy.sh also cannot distinguish a code-only
# change from a config+code change without comparing checksums, so updating
# the code unconditionally is the only correct approach.
# On first deploy this re-pushes the same zip CF just used -- idempotent.
# ---------------------------------------------------------------------------
echo ""
echo "==> Step 4: updating Lambda function code"

FUNCTION_NAME="${PROJECT_NAME}-${ENV}-config-generator"
aws lambda update-function-code \
    --function-name "${FUNCTION_NAME}" \
    --s3-bucket "${ARTIFACTS_BUCKET}" \
    --s3-key "${ZIP_S3_KEY}" \
    --output text

echo "    Waiting for Lambda update to complete..."
aws lambda wait function-updated \
    --function-name "${FUNCTION_NAME}"

echo ""
echo "==> Done. Stack '${OPERATIONAL_STACK}' is up to date."
