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

## This repository is a mirror
This repository is a partial mirror of a private repository, excluding metadata (requirements) and tooling for tests, created using [git-mirror-sync](https://github.com/olga-terekhova/git-mirror-sync).  
It is provided as-is for demonstration purposes and can be overwritten by future syncs. The commit history should not be expected to be stable.  