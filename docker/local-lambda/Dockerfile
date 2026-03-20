# Simulates AWS Lambda Python 3.12 runtime environment
FROM public.ecr.aws/lambda/python:3.12

# Install up-to-date CA certificate bundle
RUN dnf install -y ca-certificates && dnf clean all

# Build context is proxy-resolver/ (set in docker-compose.yml).
# All paths below are relative to that root.
COPY workspace/src/lambda_function.py   ${LAMBDA_TASK_ROOT}/
COPY workspace/src/proxy_parser.py      ${LAMBDA_TASK_ROOT}/
COPY workspace/src/link_fetcher.py      ${LAMBDA_TASK_ROOT}/
COPY workspace/src/config_assembler.py  ${LAMBDA_TASK_ROOT}/
COPY workspace/src/config_template.json ${LAMBDA_TASK_ROOT}/

# Pass the lambda module and handler function as a parameter into the lambda runtime client
# temporarily for debug
CMD ["lambda_function.handler"]  