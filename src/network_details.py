"""Custom resource: a managed prefix list that tracks a VPC's or subnets' CIDRs.

Security groups can only name an address range, and a CIDR typed into a stack
parameter is never checked against the network it describes: a typo, or a VPC
that later gains a secondary CIDR, silently widens or narrows every rule that
uses it. This resource reads the real ranges from EC2 instead and keeps them in
a managed prefix list that the security groups reference.

Properties (exactly one of VpcId or SubnetIds):
  VpcId       every IPv4 CIDR block currently associated with the VPC
  SubnetIds   the IPv4 CIDR block of each subnet (a list, or a comma-separated
              string)
  Name        the prefix list's name

Optional gateway shape check, for a GWLB stack (CloudFormation Rules cannot count
the members of a list, so the count is made here):
  PublicSubnetIds   the gateway's public subnets, one per AZ
  DesiredCapacity   the Auto Scaling group's desired size
  EipsPerAz         Elastic IPs per AZ (0 is single-ENI)
  EipAllocationIds  the comma-separated Elastic IP pool
When PublicSubnetIds is set the resource FAILS, with a Reason that names the
numbers, if DesiredCapacity is below the subnet count or a non-empty
EipAllocationIds is not EipsPerAz x subnets long. Both mistakes are silent
otherwise: an AZ gets no gateway and blackholes its workloads, or an AZ gets a
shorter EIP pool than it was promised.

Returns PrefixListId (also the physical id) and Cidrs, comma-separated. An
update rewrites the same list in place, growing it first if needed, so the
security groups that reference it are never replaced. Delete removes the list;
a failed delete is logged and reported as SUCCESS, because leaving an unused
prefix list behind costs nothing and must not block the stack delete.
"""

import json
import logging
import time
import urllib.request

import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# A VPC holds up to five IPv4 CIDR blocks by default. Sizing the list to that
# up front means a VPC that gains a block later only needs its entries changed.
VPC_MIN_ENTRIES = 5
# Every list this creates carries this tag, so the function's IAM policy can
# allow modify and delete on its own lists and nothing else.
MANAGED_TAG = {"Key": "metaphor:managed-by", "Value": "network-details"}
POLL_SECONDS = 2
POLL_ATTEMPTS = 60


# The CloudFormation response goes to a presigned URL. A slow or failing PUT must
# neither hang the function nor be retried forever, or the stack waits out the
# custom resource's own timeout (an hour). Worst case here is
# SEND_ATTEMPTS * SEND_TIMEOUT_SECONDS + the backoffs, which the templates'
# function Timeout has to exceed (a shape test holds that).
SEND_ATTEMPTS = 3
SEND_TIMEOUT_SECONDS = 5
SEND_BACKOFF_SECONDS = 1


def cfn_send(event, context, status, data=None, physical_id=None, reason=None, sleep=time.sleep):
    """PUT the response. Returns whether CloudFormation accepted it; never
    raises, so a failure in an except path cannot become a second failure."""
    body = json.dumps({
        "Status": status,
        "Reason": reason or ("See " + context.log_stream_name),
        "PhysicalResourceId": physical_id or event.get("PhysicalResourceId", context.log_stream_name),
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


class GatewayShapeError(ValueError):
    """The gateway's sizing parameters contradict each other."""


def check_gateway_shape(props):
    """Raise GatewayShapeError when the GWLB sizing is inconsistent. A no-op
    unless PublicSubnetIds is given. EipsPerAz=0 (single-ENI) takes no pool, and
    an empty EipAllocationIds takes the transient or per-AZ path on purpose."""
    raw = props.get("PublicSubnetIds") or []
    if isinstance(raw, str):
        raw = raw.split(",")
    azs = [x.strip() for x in raw if x and x.strip()]
    if not azs:
        return
    n_az = len(azs)

    desired = props.get("DesiredCapacity")
    if desired not in (None, "") and int(desired) < n_az:
        raise GatewayShapeError(
            f"DesiredCapacity is {int(desired)} but there are {n_az} public subnets (one per AZ). The group "
            f"places one gateway per AZ and the load balancer does not route across AZs, so an AZ with no "
            f"gateway would blackhole its workloads. Set DesiredCapacity to at least {n_az}.")

    ids = [e.strip() for e in (props.get("EipAllocationIds") or "").split(",") if e.strip()]
    if ids:
        per_az = int(props.get("EipsPerAz") or 0)
        if len(ids) != per_az * n_az:
            raise GatewayShapeError(
                f"EipAllocationIds lists {len(ids)} Elastic IPs but EipsPerAz is {per_az} across {n_az} public "
                f"subnets, which needs {per_az * n_az}. A short list gives an AZ a smaller pool than "
                f"promised. List EipsPerAz x subnets allocation IDs, or leave it empty.")


def subnet_ids(props):
    raw = props.get("SubnetIds") or []
    if isinstance(raw, str):
        raw = raw.split(",")
    return [s.strip() for s in raw if s and s.strip()]


def wanted_cidrs(ec2, props):
    """The CIDRs the list should hold, sorted, plus the size to create it at."""
    vpc_id = (props.get("VpcId") or "").strip()
    subnets = subnet_ids(props)
    if bool(vpc_id) == bool(subnets):
        raise ValueError("set exactly one of VpcId or SubnetIds")

    if vpc_id:
        vpc = ec2.describe_vpcs(VpcIds=[vpc_id])["Vpcs"][0]
        # Only blocks in the associated state are routable. A block being
        # disassociated is on its way out and must not stay allowed.
        cidrs = [a["CidrBlock"] for a in vpc.get("CidrBlockAssociationSet", [])
                 if a.get("CidrBlockState", {}).get("State") == "associated"]
        floor = VPC_MIN_ENTRIES
    else:
        found = ec2.describe_subnets(SubnetIds=subnets)["Subnets"]
        missing = set(subnets) - {s["SubnetId"] for s in found}
        if missing:
            raise ValueError(f"subnets not found: {', '.join(sorted(missing))}")
        cidrs = [s["CidrBlock"] for s in found]
        floor = len(subnets)

    cidrs = sorted(set(cidrs))
    if not cidrs:
        raise ValueError("no IPv4 CIDR blocks found")
    return cidrs, max(floor, len(cidrs))


def wait_settled(ec2, pl_id, sleep=time.sleep):
    """Wait for the list to leave a *-in-progress state. Raises on a failed one."""
    for _ in range(POLL_ATTEMPTS):
        pl = ec2.describe_managed_prefix_lists(PrefixListIds=[pl_id])["PrefixLists"][0]
        state = pl["State"]
        if state.endswith("-complete"):
            return pl
        if state.endswith("-failed"):
            raise RuntimeError(f"{pl_id} entered {state}: {pl.get('StateMessage', '')}")
        sleep(POLL_SECONDS)
    raise TimeoutError(f"{pl_id} still {state} after {POLL_ATTEMPTS * POLL_SECONDS}s")


def current_cidrs(ec2, pl_id):
    entries = ec2.get_managed_prefix_list_entries(PrefixListId=pl_id)["Entries"]
    return sorted(e["Cidr"] for e in entries)


def create(ec2, name, cidrs, size, sleep=time.sleep):
    pl = ec2.create_managed_prefix_list(
        PrefixListName=name,
        AddressFamily="IPv4",
        MaxEntries=size,
        Entries=[{"Cidr": c} for c in cidrs],
        TagSpecifications=[{"ResourceType": "prefix-list", "Tags": [MANAGED_TAG, {"Key": "Name", "Value": name}]}],
    )["PrefixList"]
    wait_settled(ec2, pl["PrefixListId"], sleep)
    logger.info("created %s %s with %s", pl["PrefixListId"], name, cidrs)
    return pl["PrefixListId"]


def update(ec2, pl_id, name, cidrs, size, sleep=time.sleep):
    pl = wait_settled(ec2, pl_id, sleep)

    # EC2 refuses a resize and an entry change in the same call, so grow first.
    if size > pl["MaxEntries"]:
        ec2.modify_managed_prefix_list(PrefixListId=pl_id, CurrentVersion=pl["Version"], MaxEntries=size)
        pl = wait_settled(ec2, pl_id, sleep)
        logger.info("resized %s to %d entries", pl_id, size)

    have = set(current_cidrs(ec2, pl_id))
    add = sorted(set(cidrs) - have)
    remove = sorted(have - set(cidrs))
    if add or remove or pl["PrefixListName"] != name:
        kwargs = {"PrefixListId": pl_id, "CurrentVersion": pl["Version"], "PrefixListName": name}
        if add:
            kwargs["AddEntries"] = [{"Cidr": c} for c in add]
        if remove:
            kwargs["RemoveEntries"] = [{"Cidr": c} for c in remove]
        ec2.modify_managed_prefix_list(**kwargs)
        wait_settled(ec2, pl_id, sleep)
        logger.info("updated %s: added %s, removed %s", pl_id, add, remove)
    return pl_id


def delete(ec2, pl_id):
    try:
        ec2.delete_managed_prefix_list(PrefixListId=pl_id)
        logger.info("deleted %s", pl_id)
    except Exception as e:
        logger.error("delete %s failed (reason=prefix_list_delete_failed), leaving it: %s: %s",
                     pl_id, type(e).__name__, e)


def is_prefix_list_id(value):
    return isinstance(value, str) and value.startswith("pl-")


def handler(event, context, sleep=time.sleep):
    props = event.get("ResourceProperties", {})
    physical = event.get("PhysicalResourceId")
    ec2 = boto3.client("ec2")

    if event["RequestType"] == "Delete":
        # A create that failed before a list existed reports the log stream as
        # its physical id; there is nothing to delete then.
        if is_prefix_list_id(physical):
            delete(ec2, physical)
        cfn_send(event, context, "SUCCESS")
        return

    try:
        check_gateway_shape(props)
        name = props["Name"]
        cidrs, size = wanted_cidrs(ec2, props)
        if event["RequestType"] == "Update" and is_prefix_list_id(physical):
            pl_id = update(ec2, physical, name, cidrs, size, sleep)
        else:
            pl_id = create(ec2, name, cidrs, size, sleep)
        cfn_send(event, context, "SUCCESS", {"PrefixListId": pl_id, "Cidrs": ",".join(cidrs)}, physical_id=pl_id)
    except GatewayShapeError as e:
        logger.error("gateway shape rejected on %s (reason=gateway_shape_invalid): %s", event["RequestType"], e)
        cfn_send(event, context, "FAILED", reason=str(e))
    except Exception as e:
        logger.error("network details %s failed (reason=network_details_error): %s: %s",
                     event["RequestType"], type(e).__name__, e)
        cfn_send(event, context, "FAILED", reason=f"{type(e).__name__}: {e}")
