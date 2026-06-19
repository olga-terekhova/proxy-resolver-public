# proxy-resolver

## Why This Exists

Imagine a user whose connection to the Internet is actively censored by an authoritarian state. Some foreign sites are outright blocked, some are throttled.  

<img src="docs/img/Premise1.png" width="600">  

The user finds an out-of-state proxy provider which maintains a fleet of proxy servers and publishes an up-to-date list of connection URLs for these servers. The list of proxy servers changes frequently, the URL pointing to the list is user-specific and fixed.   
This allows the user to find a working proxy among those listed and use it for connecting to blocked or throttled sites.  

<img src="docs/img/Premise2.png" width="600">  
 

However, this setup is fragile:
- it exposes the hostname and IP of the proxy list to the censoring network;
- the raw content of list might be big enough to experience size throttling.  

If the source gets blocked, the user will lose the ability to discover and connect to working proxies altogether.  

<img src="docs/img/Premise3.png" width="600">  


This project aims to create an automated resilient solution that uses various transport methods to communicate an up-to-date list of proxies to the end user privately, never exposing the source to the intermediary nodes in the state-controlled network.  

### Requirements:
- never exposing the original URL for the proxy list
- never exposing the content of the list of proxy servers
- encryption in transit

### Strong preferences:
- working through proxy whenever possible
- using IPs rather than hostnames whenever possible
- minimizing the interactions with resolvers controlled by the censoring network
- exposing hostnames and IPs that:
  - are generic and do not identify specific users
  - rotate often automatically or
  - can be rotated on request
- compressing and/or chunking to decrease payload size
- multiple pathways for fallback
  

<img src="docs/img/Premise4.png" width="600">  

Here we call the user side "consumer" and the publisher side is called "config generator".  

## Modules and Process Flow

Even though the consumer can call the config generator directly, they are designed to be decoupled.  
The config generator produces a configuration file with the list of proxy outbounds and publishes it using S3 or DNS TXT records.  
The consumer either calls the config generator, or reads from either S3 or DNS TXT records.  

### 1. Config Generator prepares and publishes a configuration file on schedule
A serverless function is scheduled to run every hour and download the list of proxy URLs.  
The function generates a well formed configuration file. It parses the URLs and creates well formed sing-box outbounds according to the types of the proxy protocols used.     
The configuration file is written to an object storage and into DNS TXT records of a public DNS hosted zone.  
![Process Flow](docs/img/ConfigGenerator.webp)  

#### Technologies:
- AWS Lambda with Python runtime
- AWS S3 for object storage
- AWS Route53 to manage a DNS hosted zone
- AWS EventBridge to schedule runs
- boto3 python library to call S3 and Route53 APIs
- cryptography python library for encrypting DNS text

#### Resilience and privacy features:
- The function resolves proxy servers hostnames to IPs using AWS Lambda's system resolver:
  - the consumer does not expose the proxy server hostnames to the censoring network;  
  - the consumer does not need to deal with DNS resolution in order to connect to a proxy server.  
- The resulting configuration file is compressed to avoid size throttling.

### 2. Consumer gets the config file from Config Generator
The consumer prioritizes calling the serverless function directly to get the freshest source of data.  
The consumer calls the function and receives the compressed configuration file in the payload.  
The consumer passes the configuration file to a local sing-box instance which sets up http and socks proxies.  
If the http proxy is operational, the consumer sends next calls to the lambda function through the http proxy.  

![Process Flow](docs/img/ConsumerLambda.webp)  

#### Technologies:
- Python runtime
- boto3 python library to call AWS Lambda API and use an https proxy

#### Resilience and privacy features:
- Using a proxy to send requests minimizes exposure
- The consumer is authenticated with AWS using a private access key:
  - this minimizes the number of API calls to AWS as opposed to assuming a role;
  - can be recalled and rotated.
- The consumer has minimal rights needed for the purpose:
  - the right to invoke the Lambda function.
- The function does not have a public URL endpoint.
- AWS endpoint IPs are rotated by AWS. 
- Using boto3 for API calls:
  - ensures that only generic AWS hostnames are exposed in the traffic;
  - ensures encryption in transit.

### 3. Consumer gets the config file from S3
If the call to Lambda does not succeed, the consumer downloads the compressed config file from the S3 bucket.  
The consumer passes the config file to a sing-box instance which sets up http and socks proxies.  
If the http proxy is operational, the consumer sends next requests to S3 through the http proxy.  

![Process Flow](docs/img/ConsumerS3.webp)  

#### Technologies:
- Python runtime
- boto3 python library to call AWS S3 API and use an https proxy

#### Resilience and privacy features:
- Using a proxy to send requests minimizes exposure
- Object storage is private, only accessible to authorized users.
- The consumer has minimal rights needed for the purpose:
  - the right to read a specific S3 bucket
- AWS endpoint IPs are rotated by AWS. 
- Using boto3 for API calls:
  - ensures that only generic AWS hostnames are exposed in the traffic;
  - ensures encryption in transit.

### 4. Consumer gets the config file from DNS
If the calls to Lambda and S3 do not succeed, the consumer downloads the compressed config file from the TXT records in a dedicated public DNS hosted zone.  
The consumer passes the config file to a sing-box instance which sets up http and socks proxies.  
If the socks proxy is operational, the consumer sends next requests to the DNS hosted zone through the socks proxy.   

![Process Flow](docs/img/ConsumerDNS.webp)  

#### Technologies:
- Python runtime
- dnspython python library to send DNS resolution requests
- PySocks python library to set up a socks proxy socket to pass to dnspython
- cryptography python library to decrypt the content of the DNS TXT records

#### Resilience and privacy features:
- Using a proxy to send requests minimizes exposure
- When using a direct connection, the consumer goes through the following pathways, prioritizing security first and accessibility second:
  - calling a list of several trusted public resolvers using DNS over TLS:
    - maximizes security (the hosted zone and the response are hidden);
    - increased risk of being dropped due to using a non-standard DNS port;
  - calling the same list of several trusted public resolvers using DNS over UDP:
    - exposes the hosted zone and the response;
    - likely to work;
    - uses a trusted resolver with a minimal chance of tampering;
  - using a system resolver to access DNS TXT records:
    - most likely to always work because it goes through the state-level resolver;
    - exposes the hosted zone and the response;
    - the state-level resolver may be not trustworthy. 
- All in all, 18 pathways are tried before attempting using the system resolver:
  - 6 trusted resolvers through proxy
  - 6 trusted resolvers through DoT
  - 6 trusted resolver through DoU
- DNS TXT records:
  - are public, which makes them likely always accessible using any resolver;
  - encrypted to protect the content of the configuration file;
  - are chunked to fit under the EDNS limit (1232 bytes) for each record, which decreases the risk of dropped read requests.
- The hosted zone:
  - the subdomain string can be changed in the code on the config generator and consumer side without Route53 changes;
  - the second-level domain change would involve Route53 changes and would take more time, but ultimately the whole hostname is flexible and could be rotated.  

## Deployment Architecture
![Deploy Diagram](docs/img/diagram_deploy.png)
### Initial Deployment
#### Prerequisites

- AWS account with an IAM user that has AdministratorAccess (for bootstrap only). For security purposes, these credentials are never put on disk. Use AWS CloudShell for all bootstrap steps.   
- AWS account with a custom domain set up in Route53.
- Docker Desktop installed on the local machine.
- Git repository cloned locally.

#### Phase 1 -- Bootstrap (run once per account, in AWS CloudShell)

Bootstrap is split into two stacks:
- `infrastructure/bootstrap-team.yaml` -- one per team per account; creates the shared artifacts S3 bucket. Skip step 1.3 if the team's bootstrap stack already exists.
- `infrastructure/bootstrap-project.yaml` -- one per project; creates the CloudFormation service role and the deployer IAM user scoped to this project.

Both are deployed by an admin via CloudShell so no admin credentials touch the local disk.  
NB: Both stacks use the newer naming convention for AWS S3 buckets using account-regional namespaces.  

##### 1.1 Open CloudShell

1. Log in to the AWS console as the admin user.
2. Click the CloudShell icon in the top navigation bar.
3. Wait for the shell to initialize.

##### 1.2 Upload both bootstrap templates

1. In the CloudShell toolbar, click Actions > Upload file.
2. Upload `infrastructure/bootstrap-team.yaml`.
3. Upload `infrastructure/bootstrap-project.yaml`.
4. Verify: `ls ~/*.yaml`

##### 1.3 Deploy the team bootstrap stack (skip if already exists)

Replace placeholder values before running. TEAM_NAME must be lowercase.  

```bash
TEAM_NAME=your-team-name

aws cloudformation create-stack \
  --stack-name "${TEAM_NAME}-bootstrap" \
  --template-body file://bootstrap-team.yaml \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameters \
    ParameterKey=TeamName,ParameterValue=${TEAM_NAME}

aws cloudformation wait stack-create-complete \
  --stack-name "${TEAM_NAME}-bootstrap"
```

Retrieve outputs and note down `ArtifactsBucketName` for reference:

```bash
aws cloudformation describe-stacks \
  --stack-name "${TEAM_NAME}-bootstrap" \
  --query "Stacks[0].Outputs"
```

##### 1.4 Deploy the project bootstrap stack

Replace placeholder values before running. PROJECT_NAME must be lowercase.  

```bash
TEAM_NAME=your-team-name
PROJECT_NAME=your-project-name

aws cloudformation create-stack \
  --stack-name "${PROJECT_NAME}-bootstrap" \
  --template-body file://bootstrap-project.yaml \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameters \
    ParameterKey=TeamName,ParameterValue=${TEAM_NAME} \
    ParameterKey=ProjectName,ParameterValue=${PROJECT_NAME}

aws cloudformation wait stack-create-complete \
  --stack-name "${PROJECT_NAME}-bootstrap"
```

If you need to fix the template and update the stack use:
```bash
TEAM_NAME=your-team-name
PROJECT_NAME=your-project-name

aws cloudformation update-stack \
  --stack-name "${PROJECT_NAME}-bootstrap" \
  --template-body file://bootstrap-project.yaml \
  --parameters \
    ParameterKey=TeamName,ParameterValue=${TEAM_NAME} \
    ParameterKey=ProjectName,ParameterValue=${PROJECT_NAME} \
  --capabilities CAPABILITY_NAMED_IAM

aws cloudformation wait stack-update-complete \
  --stack-name "${PROJECT_NAME}-bootstrap"

```

Retrieve outputs:

```bash
aws cloudformation describe-stacks \
  --stack-name "${PROJECT_NAME}-bootstrap" \
  --query "Stacks[0].Outputs"
```

Note down:
- `CloudFormationServiceRoleArn` -- for reference; the deploy script derives this automatically from PROJECT_NAME
- `DeployerUserName` -- confirm the deployer user was created

##### 1.5 Create deployer access keys

```bash
aws iam create-access-key --user-name ${PROJECT_NAME}-deployer
```

Note down `AccessKeyId` and `SecretAccessKey`. These are shown only once.  
Copy them into your local `.env.dev`, `.env.stg` and/or `.env.prod` as  
DEPLOYER_AWS_ACCESS_KEY_ID and DEPLOYER_AWS_SECRET_ACCESS_KEY.  

##### 1.6 Permit the managemement of DNS TXT records

1. Login into AWS web console as the account who owns the Route53 hosted zone.
2. Create a new IAM role: IAM → Roles → Create role. 
3. Choose "Custom trust policy". Fill in the "Trust relationships" tab to allow the lambda function from the main AWS account to assume a role from the DNS owner account:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "AllowAccount1ConfigGeneratorRoles",
      "Effect": "Allow",
      "Principal": {
        "AWS": "arn:aws:iam::<Account1Id>:root"
      },
      "Action": "sts:AssumeRole",
      "Condition": {
        "ArnLike": {
          "aws:PrincipalArn": "arn:aws:iam::<Account1Id>:role/<ProjectName>-*-config-generator-role"
        }
      }
    }
  ]
}
```
4. Choose a descriptive name.
5. Note down the ARN of the role. 
6. Open the newly created role, go to the Permissions tabl. Add permission → Create an inline policy. Fill in a permission policy that allows editing of TXT records in the hosted zone:
```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "ManageTxtRecordsInHostedZone",
      "Effect": "Allow",
      "Action": [
        "route53:ChangeResourceRecordSets",
        "route53:ListResourceRecordSets"
      ],
      "Resource": "arn:aws:route53:::hostedzone/<HostedZoneId>",
      "Condition": {
        "ForAllValues:StringLike": {
          "route53:ChangeResourceRecordSetsNormalizedRecordNames": [
            "txt_*.<hostname>"
          ]
        },
        "ForAllValues:StringEquals": {
          "route53:ChangeResourceRecordSetsRecordTypes": [
            "TXT"
          ]
        }
      }
    }
  ]
}
```

---

#### Phase 2 -- Local setup (run once on the local machine)

##### 2.1 Create your environment files

Environment variables are split across four files which will be merged into one final `.env` at deployment. Copy each example and fill in real values. Do not commit any of these files -- all three are in `.gitignore`.  

```bash
cp .env.shared.example .env.shared
cp .env.dev.example    .env.dev
cp .env.prod.example   .env.prod
cp .env.stg.example   .env.stg
```

Fill in `.env.shared` (same values for all environments):
| Key | Where to get it |
| --- | --- |
| `TEAM_NAME` | Same value used in Phase 1 |
| `PROJECT_NAME` | Same value used in Phase 1 |
| `AWS_DEFAULT_REGION` | Your target region, e.g. ca-central-1 |
| `PROXY_LIST_URL` | URL of your proxy link list |
| `AWS_ACCOUNT_ID` | Your 12-digit AWS account ID |
| `OUTPUT_S3_BUCKET_STEM` | e.g. config-generator-data |
| `OUTPUT_S3_KEY` | config.json |
| `LAMBDA_FUNCTION_NAME_STEM` | e.g. config-generator |
| `ROUTE53_CROSS_ACCOUNT_ROLE_ARN` | The ARN of the role with the rights to manage DNS entries in a hosted zone, filled in 1.6 |
| `ROUTE53_HOSTED_ZONE_ID` | Route53 hosted zone ID | 
| `ROUTE53_HOSTNAME` | Route53 custom domain |
| `SHARED_SECRET_HEX` | Leave blank for now (Filled in 2.5) |

Fill in `.env.dev`, `env.stg` and `.env.prod` (per-environment credentials):

| Key | Where to get it |
| --- | --- |
| `ENV` | dev, stg or prod |
| `DEPLOYER_AWS_ACCESS_KEY_ID` | From Phase 1.5 |
| `DEPLOYER_AWS_SECRET_ACCESS_KEY` | From Phase 1.5 |
| `AWS_ACCESS_KEY_ID` | Leave blank for now (filled in Phase 3.4) |
| `AWS_SECRET_ACCESS_KEY` | Leave blank for now (filled in Phase 3.4) |

The first set of credentials is for the `deployer` user that will deploy code from the local machine. 
The second set of credentials is for the consumer's privileges. 

Then generate the merged `.env` that Docker Compose interpolates from:

```powershell
.\switch-env.ps1 dev
# .\switch-env.ps1 stg
# .\switch-env.ps1 prod
```

Run this whenever you switch environments. Do not edit `.env` directly.  

##### 2.2 Build the deployer image

```bash
docker compose build deployer  
```

##### 2.3 Verify AWS credentials work

```bash
docker compose run --rm deployer aws sts get-caller-identity  
```

Expected output: JSON with the deployer user's Account, UserId, and Arn.  
If you see an error, double-check DEPLOYER_AWS_ACCESS_KEY_ID and  
DEPLOYER_AWS_SECRET_ACCESS_KEY in .env.  

##### 2.4 Build the consumer-test image

```bash
docker compose build consumer-test 
```

##### 2.5 Generate a random secret for encryption

```bash
docker compose run --rm consumer-test
```

From the consumer-test or from any machine with Python:
```bash
python -c 'import secrets 
shared_secret = secrets.token_bytes(32)
shared_secret_hex = shared_secret.hex()
print(shared_secret_hex)
'
```

Put the secret hex into `SHARED_SECRET_HEX` in `.env.shared`. 

---

#### Phase 3 -- First operational deploy (run once per environment)

##### 3.1 Run the deploy script

This will package the Lambda source, upload the zip to S3, and create the operational CloudFormation stack for the first time.  

```bash
docker compose run --rm deployer bash deploy/deploy.sh
```

The script detects that the stack does not exist and runs create-stack.  
It waits for completion before exiting.  

##### 3.2 Verify the stack

In the AWS console, go to CloudFormation > Stacks and confirm  
`{PROJECT_NAME}-{ENV}` has status CREATE_COMPLETE.  

Check the Outputs tab and note:
- `DataBucketName`
- `LambdaFunctionName`
- `ConfigConsumerUserName`

##### 3.3 Create config-consumer access keys

Run this in CloudShell under admin account:

```bash

aws iam create-access-key --user-name ${PROJECT_NAME}-${ENV}-config-consumer
```

Note down `AccessKeyId` and `SecretAccessKey`. These are shown only once.  

##### 3.4 Subscribe to the Lambda alerts SNS topic

The CloudWatch invocation spike alarm publishes to a pre-existing SNS topic named `lambda-alerts`. Create the topic if it does not already exist, then subscribe an email address to receive alarm notifications.  

Run from inside the deployer container or CloudShell:

```bash
# Create the topic (idempotent -- safe to run if it already exists)
aws sns create-topic --name lambda-alerts

# Subscribe an email address to the topic
aws sns subscribe \
  --topic-arn "arn:aws:sns:${AWS_DEFAULT_REGION}:${AWS_ACCOUNT_ID}:lambda-alerts" \
  --protocol email \
  --notification-endpoint your-email@example.com
```

AWS will send a confirmation email. Click the confirmation link to activate the subscription. The CloudWatch alarm will not deliver notifications until the subscription is confirmed.  

##### 3.6 Update your env files with consumer credentials

Fill in the consumer credential fields in `.env.dev`, `.env.stg` and/or `.env.prod`:
- `AWS_ACCESS_KEY_ID` -- config-consumer AccessKeyId from Phase 3.3
- `AWS_SECRET_ACCESS_KEY` -- config-consumer SecretAccessKey from Phase 3.3

Then regenerate the merged `.env`:

```powershell
.\switch-env.ps1 dev
```

#### Phase 4 -- Deploy on the side of the consumer

Transfer to the consumer:
1. docker/dev-runtime/Dockerfile
2. docker-compose.yml with filled in environment variables. 

Build the sample container:
```bash
docker compose build consumer-test
```

Run the sample container:
```bash
docker compose up -d consumer-test
```




### Day-to-day deployment (code changes or CloudFormation operational stack changes)

#### 4.1 Deploy a Lambda code change or a configuration change

After editing files under `workspace/src/config-generator/` or after editing `infrastructure/operational.yaml` run locally:

```bash
docker compose run --rm deployer bash deploy/deploy.sh  
```

The script detects the stack exists and runs update-stack. It uploads the new zip first (even if unchanged), then triggers the stack update which updates the stack parameters and calls UpdateFunctionCode. The Lambda code will be refreshed from the zip uploaded to S3.   

#### 4.2 Check stack status after a deploy

```bash
docker compose run --rm deployer \  
  aws cloudformation describe-stacks \  
  --stack-name ${PROJECT_NAME}-${ENV} \  
  --query "Stacks[0].StackStatus"  
```

#### 4.3 Rolling back a failed update

If a stack update fails, CloudFormation rolls back automatically. Check the stack events for the failure reason:

```bash
docker compose run --rm deployer \  
  aws cloudformation describe-stack-events \  
  --stack-name ${PROJECT_NAME}-${ENV} \  
  --query "StackEvents[?ResourceStatus=='UPDATE_FAILED']"  
```


## This repository is a mirror
This repository is a partial mirror of a private repository, excluding metadata (requirements) and tooling for tests, created using [git-mirror-sync](https://github.com/olga-terekhova/git-mirror-sync).  
It is provided as-is for demonstration purposes and can be overwritten by future syncs. The commit history should not be expected to be stable.  