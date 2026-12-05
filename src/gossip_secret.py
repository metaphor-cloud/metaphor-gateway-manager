"""Custom resource: the gossip HMAC key as an SSM SecureString.

Create writes a random 32-byte key to ParameterName (and leaves an existing one
alone, so a replaced resource keeps the key the running gateways hold). Delete
removes it. Update is a no-op. The gateways read it through
FLOW_GOSSIP_SECRET_SOURCE=ssm://<ParameterName>.
"""

import base64
import json
import logging
import secrets
import time
import urllib.request

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)


# The CloudFormation response goes to a presigned URL. A slow or failing PUT must
# neither hang the function nor be retried forever, or the stack waits out the
# custom resource's own timeout (an hour). Worst case here is
# SEND_ATTEMPTS * SEND_TIMEOUT_SECONDS + the backoffs, which the templates'
# function Timeout has to exceed (a shape test holds that).
SEND_ATTEMPTS = 3
SEND_TIMEOUT_SECONDS = 5
SEND_BACKOFF_SECONDS = 1


def cfn_send(event, context, status, data, sleep=time.sleep):
    """PUT the response. Returns whether CloudFormation accepted it; never
    raises, so a failure in an except path cannot become a second failure."""
    body = json.dumps({
        "Status": status,
        "Reason": "See " + context.log_stream_name,
        "PhysicalResourceId": event.get("PhysicalResourceId", context.log_stream_name),
        "StackId": event["StackId"],
        "RequestId": event["RequestId"],
        "LogicalResourceId": event["LogicalResourceId"],
        "Data": data,
    }).encode()
    req = urllib.request.Request(event["ResponseURL"], data=body, headers={"content-type": ""}, method="PUT")
    for attempt in range(1, SEND_ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(req, timeout=SEND_TIMEOUT_SECONDS):
                return True
        except Exception as e:
            logger.error("response to CloudFormation failed (reason=cfn_send_failed attempt=%d/%d): %s: %s",
                         attempt, SEND_ATTEMPTS, type(e).__name__, e)
            if attempt < SEND_ATTEMPTS:
                sleep(SEND_BACKOFF_SECONDS * attempt)
    return False


def handler(event, context):
    name = event.get("ResourceProperties", {}).get("ParameterName")
    try:
        if not name:
            raise ValueError("ParameterName is required")
        ssm = boto3.client("ssm")
        if event["RequestType"] == "Delete":
            try:
                ssm.delete_parameter(Name=name)
            except ssm.exceptions.ParameterNotFound:
                pass
        elif event["RequestType"] == "Create":
            secret = base64.b64encode(secrets.token_bytes(32)).decode()
            try:
                ssm.put_parameter(Name=name, Value=secret, Type="SecureString", Overwrite=False)
            except ssm.exceptions.ParameterAlreadyExists:
                pass
        cfn_send(event, context, "SUCCESS", {"ParameterName": name})
    except Exception as e:
        logger.error("gossip secret %s for %s failed (reason=ssm_error): %s: %s",
                     event["RequestType"], name, type(e).__name__, e)
        cfn_send(event, context, "FAILED", {"Error": str(e)})
