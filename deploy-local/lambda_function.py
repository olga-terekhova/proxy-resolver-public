import subprocess, os

# Configuration
XRAY_KNIFE_PATH = '/opt/bin/xray-knife'
HOME_DIR = '/tmp'  # Redirect xray-knife's home directory to writable /tmp

env = os.environ.copy()
env["HOME"] = "/tmp"

def lambda_handler(event, context):

    with open("/tmp/sample_proxies.txt") as f:
        for line in f:
            link = line.strip()
            if link:
                result = subprocess.run(
                    ["/opt/bin/xray-knife", "parse", "-c", link],
                    capture_output=True, text=True, env=env
                )
                print(result.stdout)

    return "Ok"