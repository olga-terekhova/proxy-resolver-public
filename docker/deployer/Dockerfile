# Deployer image -- AWS CLI + bash + zip
# Used by the 'deployer' docker-compose service to package and deploy
# the Lambda function and manage CloudFormation stacks.
# Credentials are injected at runtime via environment variables;
# no credentials are baked into the image.

FROM python:3.12-alpine

# aws-cli v2 is not available on Alpine via pip; install v1 via pip instead.
# v1 is sufficient for s3 cp, cloudformation, and iam commands used here.
# Also install zip for packaging the Lambda source.
RUN pip install --no-cache-dir awscli && \
    apk add --no-cache zip bash

WORKDIR /workspace

CMD ["bash"]
