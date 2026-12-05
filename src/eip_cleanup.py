"""Custom resource: sweep orphan EIPs and ENIs on stack delete.

The EIP manager tags the public ENIs and transient EIPs it creates with
metaphor:stack-name=<StackName>. In the normal terminate path they are released,
but if a refresh aborts mid-flight or the ASG is force-deleted they leak, and
security group deletion then fails on a dependent object. On Delete this
releases every EIP and deletes every managed ENI carrying the tag. EIPs the
caller allocated are only ever associated by the manager, never tagged, so they
are never touched.

Always reports SUCCESS: a failed sweep must not block the stack delete, and
every failure is logged.
"""

import json
import logging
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


def cfn_send(event, context, status, data=None, sleep=time.sleep):
    """PUT the response. Returns whether CloudFormation accepted it; never
    raises, so a failure in an except path cannot become a second failure."""
    body = json.dumps({
        "Status": status,
        "Reason": "See " + context.log_stream_name,
        "PhysicalResourceId": event.get("PhysicalResourceId", context.log_stream_name),
        "StackId": event["StackId"],
        "RequestId": event["RequestId"],
        "LogicalResourceId": event["LogicalResourceId"],
        "Data": data or {},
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


def release_orphan_eips(ec2, stack):
    addrs = ec2.describe_addresses(Filters=[
        {"Name": "tag:metaphor:stack-name", "Values": [stack]},
    ])["Addresses"]
    for a in addrs:
        aid = a.get("AssociationId")
        alid = a.get("AllocationId")
        if aid:
            try:
                ec2.disassociate_address(AssociationId=aid)
                logger.info("disassociated %s (stack=%s)", aid, stack)
            except Exception as e:
                logger.error("disassociate %s failed (reason=disassociate_failed): %s: %s", aid, type(e).__name__, e)
        if alid:
            try:
                ec2.release_address(AllocationId=alid)
                logger.info("released orphan EIP %s (stack=%s)", alid, stack)
            except Exception as e:
                logger.error("release %s failed (reason=release_failed): %s: %s", alid, type(e).__name__, e)


def delete_orphan_enis(ec2, stack, sleep=time.sleep):
    # Managed ENIs (DeviceIndex=1 on each NAT instance, created by the EIP
    # manager). When the ASG terminates an instance, AWS detaches the ENI but
    # does not delete it (no DeleteOnTermination). The manager's terminate hook
    # does the delete, but if it errors or times out the ENI lingers.
    enis = ec2.describe_network_interfaces(Filters=[
        {"Name": "tag:metaphor:managed", "Values": ["true"]},
        {"Name": "tag:metaphor:stack-name", "Values": [stack]},
    ])["NetworkInterfaces"]
    for n in enis:
        ni = n["NetworkInterfaceId"]
        att = n.get("Attachment")
        if att and att.get("AttachmentId"):
            try:
                ec2.detach_network_interface(AttachmentId=att["AttachmentId"], Force=True)
                logger.info("detached %s (stack=%s)", ni, stack)
            except Exception as e:
                logger.error("detach %s failed (reason=detach_failed): %s: %s", ni, type(e).__name__, e)
            # Wait up to 60s for status=available.
            for _ in range(30):
                try:
                    s = ec2.describe_network_interfaces(NetworkInterfaceIds=[ni])["NetworkInterfaces"][0]
                    if s["Status"] == "available":
                        break
                except Exception:
                    break
                sleep(2)
        try:
            ec2.delete_network_interface(NetworkInterfaceId=ni)
            logger.info("deleted orphan ENI %s (stack=%s)", ni, stack)
        except Exception as e:
            logger.error("delete %s failed (reason=delete_failed): %s: %s", ni, type(e).__name__, e)


def handler(event, context):
    try:
        if event["RequestType"] == "Delete":
            stack = event["ResourceProperties"]["StackName"]
            ec2 = boto3.client("ec2")
            release_orphan_eips(ec2, stack)
            delete_orphan_enis(ec2, stack)
        cfn_send(event, context, "SUCCESS")
    except Exception as e:
        logger.error("EipCleanup sweep failed (reason=sweep_failed): %s: %s", type(e).__name__, e)
        cfn_send(event, context, "SUCCESS")
