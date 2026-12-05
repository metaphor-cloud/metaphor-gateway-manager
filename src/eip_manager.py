"""ASG EIP/ENI manager Lambda.

Attaches a public ENI + Elastic IP to each Auto Scaling Group instance on
launch and cleans up (or migrates) it on terminate, driven by ASG lifecycle
hooks delivered through EventBridge.

The egress-IP contract is governed by ``EIPS_PER_AZ``:

  0    single-ENI. No managed ENI and no EIP: the instance egresses from its
       primary ENI's auto-assigned public IPv4, so it must launch in a public
       subnet. launch() and terminate() do nothing.
  1    1-slot pool per AZ. A new instance during a refresh allocates a
       transient EIP (the pool slot is still held by the outgoing instance).
       When the old instance terminates, ``migrate_pool_on_terminate`` moves
       the slot to the same-AZ successor and releases the transient, so the
       AZ's stable IP returns post-refresh.
  >=2  N-slot pool per AZ (blue/green). A new instance claims a currently-free
       pool slot; the old instance keeps its slot until terminate, then
       returns it to the pool. No transient EIPs. Egress IP is always one of
       the configured pool EIPs. When every slot is held - a terminate-first
       replacement launches while the outgoing instance is still draining -
       the launch waits inside its lifecycle hook for a slot to free, and
       ABANDONs if none does before the function's deadline. The instance
       therefore only enters service holding a pool EIP.

``EIP_ALLOCATION_IDS`` is a flat list partitioned by ``PUBLIC_SUBNETS`` order:
the first ``EIPS_PER_AZ`` allocations belong to subnet 0, the next
``EIPS_PER_AZ`` to subnet 1, and so on.

Configuration is entirely via environment variables so the same code can be
deployed against any ASG; defaults reproduce common NAT-appliance behavior.
"""

import logging
import os
import time

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Pool wait (EipsPerAz>=2). The launch hook's HeartbeatTimeout is 300s, so a
# heartbeat every 60s keeps it alive with margin; the deadline margin leaves the
# function time to clean up and complete the hook before Lambda kills it.
POOL_POLL_SECONDS = 10
HEARTBEAT_SECONDS = 60
DEADLINE_MARGIN_SECONDS = 60
# Used when the handler has no Lambda context to read a deadline from.
DEFAULT_POOL_WAIT_SECONDS = 600


class PoolExhausted(Exception):
    """No pool slot freed before the launch deadline."""


class PoolLookupFailed(Exception):
    """The pool's state could not be read. Distinct from an empty pool: an API
    error says nothing about whether a slot is free, so it must never lead to a
    transient EIP or to pool_exhausted. `permanent` marks an answer retrying
    cannot change (an allocation id that does not exist)."""

    def __init__(self, message, permanent=False):
        super().__init__(message)
        self.permanent = permanent


# describe_addresses answers that no amount of waiting fixes.
PERMANENT_LOOKUP_CODES = ("InvalidAllocationID.NotFound", "InvalidAllocationID.Malformed",
                          "InvalidParameterValue")


class Config:
    """Runtime configuration sourced from environment variables."""

    def __init__(self, env=None):
        env = env if env is not None else os.environ
        self.public_subnets = [s.strip() for s in env.get("PUBLIC_SUBNETS", "").split(",") if s.strip()]
        self.public_sg = env["PUBLIC_SECURITY_GROUP"]
        self.asg_name = env["ASG_NAME"]
        # Name/tag prefix for created resources; falls back to the ASG name.
        self.name_prefix = env.get("STACK_NAME") or self.asg_name
        self.eips_per_az = int(env.get("EIPS_PER_AZ", "0"))
        raw_eips = env.get("EIP_ALLOCATION_IDS", "")
        self.user_eips = [e.strip() for e in raw_eips.split(",") if e.strip()]
        self.device_index = int(env.get("ENI_DEVICE_INDEX", "1"))
        self.disable_src_dest = env.get("DISABLE_SRC_DEST_CHECK", "true").strip().lower() in ("1", "true", "yes")
        self.tag_namespace = env.get("TAG_NAMESPACE", "metaphor").strip() or "metaphor"
        self.target_group_arn = env.get("TARGET_GROUP_ARN", "").strip()
        self.target_port = int(env.get("TARGET_PORT", "6081"))

    def tag_key(self, suffix):
        return f"{self.tag_namespace}:{suffix}"


class Clients:
    """boto3 clients, grouped so tests can construct them inside a moto mock."""

    def __init__(self):
        self.ec2 = boto3.client("ec2")
        self.asg = boto3.client("autoscaling")
        self.elb = boto3.client("elbv2")


def build_az_map(cfg, clients):
    """Map each public subnet's AZ to its subnet id and EIP pool.

    Pools are ``EIPS_PER_AZ``-sized slices of ``EIP_ALLOCATION_IDS`` taken in
    ``PUBLIC_SUBNETS`` order. With ``EIPS_PER_AZ=0`` every pool is empty.
    """
    subs = clients.ec2.describe_subnets(SubnetIds=cfg.public_subnets)["Subnets"]
    subs_sorted = sorted(subs, key=lambda s: cfg.public_subnets.index(s["SubnetId"]))
    az_map = {}
    for i, s in enumerate(subs_sorted):
        start = i * cfg.eips_per_az
        pool = cfg.user_eips[start:start + cfg.eips_per_az] if cfg.eips_per_az > 0 else []
        az_map[s["AvailabilityZone"]] = {"subnet": s["SubnetId"], "pool": pool}
    return az_map


def make_tags(cfg, iid):
    return [
        {"Key": "Name", "Value": f"{cfg.name_prefix}-public-{iid}"},
        {"Key": cfg.tag_key("managed"), "Value": "true"},
        {"Key": cfg.tag_key("instance"), "Value": iid},
        {"Key": cfg.tag_key("stack-name"), "Value": cfg.name_prefix},
    ]


def create_and_attach_eni(cfg, clients, iid, subnet_id, tags):
    """Create a public ENI, attach it to the instance, and (optionally) clear
    source/dest check on both it and the instance's primary ENI."""
    eni = clients.ec2.create_network_interface(
        SubnetId=subnet_id,
        Groups=[cfg.public_sg],
        Description=f"{cfg.name_prefix} public ENI - {iid}",
        TagSpecifications=[{"ResourceType": "network-interface", "Tags": tags}],
    )
    ni = eni["NetworkInterface"]["NetworkInterfaceId"]
    if cfg.disable_src_dest:
        clients.ec2.modify_network_interface_attribute(NetworkInterfaceId=ni, SourceDestCheck={"Value": False})
    clients.ec2.attach_network_interface(NetworkInterfaceId=ni, InstanceId=iid, DeviceIndex=cfg.device_index)
    for _ in range(30):
        st = clients.ec2.describe_network_interfaces(NetworkInterfaceIds=[ni])["NetworkInterfaces"][0]
        if st.get("Attachment", {}).get("Status") == "attached":
            break
        time.sleep(1)
    if cfg.disable_src_dest:
        attached = clients.ec2.describe_network_interfaces(Filters=[
            {"Name": "attachment.instance-id", "Values": [iid]},
        ])["NetworkInterfaces"]
        for p in attached:
            if p.get("Attachment", {}).get("DeviceIndex") == 0:
                clients.ec2.modify_network_interface_attribute(
                    NetworkInterfaceId=p["NetworkInterfaceId"], SourceDestCheck={"Value": False})
    return ni


def find_free_pool_eips(clients, pool):
    """Return the AllocationIds of the pool's unassociated EIPs, in pool order.
    Raises PoolLookupFailed when the pool cannot be read: an empty list means the
    pool is fully held, and an API failure must not look like that."""
    if not pool:
        return []
    try:
        addrs = clients.ec2.describe_addresses(AllocationIds=pool)["Addresses"]
    except Exception as e:
        code = e.response.get("Error", {}).get("Code", "") if isinstance(e, ClientError) else ""
        permanent = code in PERMANENT_LOOKUP_CODES
        logger.error("describe_addresses for pool %s failed (reason=pool_lookup_failed permanent=%s): %s: %s",
                     pool, permanent, type(e).__name__, e)
        raise PoolLookupFailed(f"{type(e).__name__}: {e}", permanent=permanent) from e
    free = {a["AllocationId"] for a in addrs if not a.get("AssociationId")}
    return [p for p in pool if p in free]


def lookup_pool(clients, pool, iid, az, heartbeat, deadline):
    """find_free_pool_eips, retried within the launch's own wait budget until it
    can tell. Gives up at the deadline (or at once for a permanent answer) with
    PoolLookupFailed, which the handler turns into ABANDON."""
    started = time.monotonic()
    last_beat = started
    while True:
        try:
            return find_free_pool_eips(clients, pool)
        except PoolLookupFailed as e:
            now = time.monotonic()
            if e.permanent or now + POOL_POLL_SECONDS >= deadline:
                logger.error("cannot read the pool in %s for %s after %.0fs (reason=pool_lookup_exhausted): %s",
                             az, iid, now - started, e)
                raise
            if heartbeat and now - last_beat >= HEARTBEAT_SECONDS:
                heartbeat()
                last_beat = now
            time.sleep(POOL_POLL_SECONDS)


def claim_free_pool_eip(clients, pool, ni, lookup=None):
    """Associate the first free pool EIP with ``ni`` and return its AllocationId,
    or None when every slot is held. ``lookup`` replaces find_free_pool_eips
    (the launch passes a retrying one).

    AllowReassociation=False makes the claim atomic: two launches in one AZ can
    both see the same slot free, and with reassociation allowed the second would
    silently take it from the first. Here the loser gets
    Resource.AlreadyAssociated and moves on to the next slot."""
    for alloc_id in (lookup or find_free_pool_eips)(clients, pool):
        try:
            clients.ec2.associate_address(AllocationId=alloc_id, NetworkInterfaceId=ni, AllowReassociation=False)
            return alloc_id
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != "Resource.AlreadyAssociated":
                raise
            logger.info("pool EIP %s was claimed concurrently; trying the next slot (reason=slot_race)", alloc_id)
    return None


def wait_for_pool_eip(clients, pool, ni, iid, az, heartbeat, deadline):
    """Block until a pool slot frees and is claimed for ``ni``; raise
    PoolExhausted at ``deadline`` (a time.monotonic() value).

    A terminate-first replacement launches while the outgoing instance still
    holds its slot through ELB draining and its terminate hook. The terminate
    hook returns the slot to the pool, so waiting here, rather than allocating a
    transient, keeps the egress IP set to exactly the configured pool."""
    started = time.monotonic()
    last_beat = started
    logger.info("pool in %s fully held (%d EIP(s)); %s waiting for a slot to free (reason=pool_wait)",
                az, len(pool), iid)
    lookup = lambda c, p: lookup_pool(c, p, iid, az, heartbeat, deadline)  # noqa: E731
    while True:
        alloc_id = claim_free_pool_eip(clients, pool, ni, lookup=lookup)
        if alloc_id:
            logger.info("claimed pool EIP %s for %s in %s after %.0fs", alloc_id, iid, az,
                        time.monotonic() - started)
            return alloc_id
        now = time.monotonic()
        if now + POOL_POLL_SECONDS >= deadline:
            logger.error("no pool EIP freed in %s within %.0fs for %s (reason=pool_exhausted)",
                         az, now - started, iid)
            raise PoolExhausted(f"no pool EIP freed in {az} for {iid}")
        if heartbeat and now - last_beat >= HEARTBEAT_SECONDS:
            heartbeat()
            last_beat = now
        time.sleep(POOL_POLL_SECONDS)


def allocate_transient(cfg, clients, iid, az):
    """Allocate a fresh EIP tagged so terminate() knows to release it."""
    tags = make_tags(cfg, iid) + [
        {"Key": cfg.tag_key("auto-allocated"), "Value": "true"},
        {"Key": cfg.tag_key("role"), "Value": "transient"},
        {"Key": cfg.tag_key("az-slot"), "Value": az},
    ]
    eip = clients.ec2.allocate_address(
        Domain="vpc", TagSpecifications=[{"ResourceType": "elastic-ip", "Tags": tags}])
    logger.info("allocated transient EIP %s for %s in %s", eip["AllocationId"], iid, az)
    return eip["AllocationId"]


def launch(cfg, clients, iid, heartbeat=None, deadline=None):
    # EipsPerAz=0 is SINGLE-ENI mode: the gateway runs on its primary ENI in a
    # public subnet and uses the auto-assigned public IPv4, so there is no managed
    # ENI to create and no address to associate. Nothing to do here.
    #
    # This is why the mode has to be single-ENI rather than dual-ENI-without-EIP:
    # AWS auto-assigns a public IPv4 only to the PRIMARY interface at launch, never
    # to a secondary attachment. A managed ENI at DeviceIndex=1 can therefore only
    # reach the internet via an associated EIP, so "no EIP" and "second interface"
    # are mutually exclusive.
    if cfg.eips_per_az == 0:
        logger.info("single-ENI mode (EipsPerAz=0): no managed ENI or EIP for %s; "
                    "egress uses the primary ENI's auto-assigned public IPv4", iid)
        return

    r = clients.ec2.describe_instances(InstanceIds=[iid])
    az = r["Reservations"][0]["Instances"][0]["Placement"]["AvailabilityZone"]
    az_map = build_az_map(cfg, clients)
    if az not in az_map:
        raise Exception(f"no public subnet in AZ {az} for instance {iid}")
    subnet_id = az_map[az]["subnet"]
    pool = az_map[az]["pool"]
    ni = create_and_attach_eni(cfg, clients, iid, subnet_id, make_tags(cfg, iid))
    if deadline is None:
        deadline = time.monotonic() + DEFAULT_POOL_WAIT_SECONDS
    try:
        # A pool that cannot be read is retried inside the launch's wait budget
        # and then fails the launch: it is never a reason to allocate a transient.
        alloc_id = claim_free_pool_eip(
            clients, pool, ni, lookup=lambda c, p: lookup_pool(c, p, iid, az, heartbeat, deadline))
        if alloc_id:
            logger.info("claimed pool EIP %s for %s in %s", alloc_id, iid, az)
        elif cfg.eips_per_az >= 2 and pool:
            alloc_id = wait_for_pool_eip(clients, pool, ni, iid, az, heartbeat, deadline)
        else:
            if pool:
                logger.info("pool in %s exhausted (%d EIP(s) all associated); allocating transient for %s",
                            az, len(pool), iid)
            else:
                logger.info("no pool configured for %s (EipsPerAz=0); allocating per-instance EIP for %s", az, iid)
            alloc_id = allocate_transient(cfg, clients, iid, az)
            clients.ec2.associate_address(AllocationId=alloc_id, NetworkInterfaceId=ni)
        logger.info("launch complete for %s in %s with EIP %s", iid, az, alloc_id)
    except Exception as e:
        logger.error("launch failed for %s, deleting ENI %s: %s", iid, ni, e)
        try:
            clients.ec2.delete_network_interface(NetworkInterfaceId=ni)
        except Exception as cleanup_err:
            logger.error("ENI cleanup for %s failed: %s", iid, cleanup_err)
        raise


def find_successor(cfg, clients, terminating_iid, az):
    """Find another in-service Healthy instance in the same AZ within the ASG."""
    try:
        g = clients.asg.describe_auto_scaling_groups(
            AutoScalingGroupNames=[cfg.asg_name])["AutoScalingGroups"][0]
    except Exception as e:
        logger.error("describe_auto_scaling_groups(%s) failed: %s", cfg.asg_name, e)
        return None
    for i in g.get("Instances", []):
        if (i["InstanceId"] != terminating_iid and
                i.get("AvailabilityZone") == az and
                i.get("LifecycleState") == "InService" and
                i.get("HealthStatus") == "Healthy"):
            return i["InstanceId"]
    return None


def get_managed_eni(cfg, clients, iid):
    enis = clients.ec2.describe_network_interfaces(Filters=[
        {"Name": f"tag:{cfg.tag_key('managed')}", "Values": ["true"]},
        {"Name": f"tag:{cfg.tag_key('instance')}", "Values": [iid]},
    ])["NetworkInterfaces"]
    return enis[0] if enis else None


def migrate_pool_on_terminate(cfg, clients, iid):
    """EipsPerAz=1 only: move the pool EIP from this terminating instance to the
    same-AZ successor (which currently holds a transient EIP) so the AZ's stable
    IP returns post-refresh. For EipsPerAz=0 there is no pool to move; for
    EipsPerAz>=2 the successor already holds a different pool EIP and the
    terminating instance's pool EIP simply returns to the pool via the normal
    disassociate-but-don't-release path in terminate()."""
    if cfg.eips_per_az != 1:
        return
    try:
        inst = clients.ec2.describe_instances(InstanceIds=[iid])["Reservations"][0]["Instances"][0]
    except Exception as e:
        logger.error("describe_instances(%s) failed: %s", iid, e)
        return
    az = inst["Placement"]["AvailabilityZone"]
    pool = build_az_map(cfg, clients).get(az, {}).get("pool", [])
    if not pool:
        return
    slot = pool[0]
    try:
        slot_addr = clients.ec2.describe_addresses(AllocationIds=[slot])["Addresses"][0]
    except Exception as e:
        logger.error("describe_addresses(%s) failed: %s", slot, e)
        return
    # Only migrate if the terminating instance currently holds the slot EIP.
    # Compare against its managed ENI rather than the address's InstanceId, which
    # is not populated for EIPs associated via a network interface.
    term_eni = get_managed_eni(cfg, clients, iid)
    if not term_eni or slot_addr.get("NetworkInterfaceId") != term_eni["NetworkInterfaceId"]:
        return
    successor_iid = find_successor(cfg, clients, iid, az)
    if not successor_iid:
        logger.warning("no same-AZ successor for %s; pool EIP %s will return to pool unowned", iid, slot)
        return
    succ_eni = get_managed_eni(cfg, clients, successor_iid)
    if not succ_eni:
        logger.warning("successor %s has no managed ENI; cannot migrate pool EIP %s", successor_iid, slot)
        return
    succ_eni_id = succ_eni["NetworkInterfaceId"]
    succ_alloc_before = succ_eni.get("Association", {}).get("AllocationId")
    if cfg.target_group_arn:
        try:
            clients.elb.deregister_targets(
                TargetGroupArn=cfg.target_group_arn, Targets=[{"Id": iid, "Port": cfg.target_port}])
            logger.info("deregistered %s from %s", iid, cfg.target_group_arn)
        except Exception as e:
            logger.error("deregister_targets for %s failed: %s", iid, e)
    try:
        clients.ec2.associate_address(AllocationId=slot, NetworkInterfaceId=succ_eni_id, AllowReassociation=True)
        logger.info("migrated pool EIP %s from %s to %s ENI %s", slot, iid, successor_iid, succ_eni_id)
    except Exception as e:
        logger.error("associate_address slot %s -> successor %s failed: %s", slot, successor_iid, e)
        return
    if succ_alloc_before and succ_alloc_before != slot:
        try:
            a = clients.ec2.describe_addresses(AllocationIds=[succ_alloc_before])["Addresses"][0]
            tag_dict = {t["Key"]: t["Value"] for t in a.get("Tags", [])}
            if tag_dict.get(cfg.tag_key("auto-allocated")) == "true":
                clients.ec2.release_address(AllocationId=succ_alloc_before)
                logger.info("released successor transient EIP %s", succ_alloc_before)
        except Exception as e:
            logger.error("releasing successor transient %s failed: %s", succ_alloc_before, e)


def terminate(cfg, clients, iid):
    # Single-ENI mode never created a managed ENI or associated an address, so
    # there is nothing to migrate, disassociate, release or delete. Returning early
    # keeps terminate() from issuing describe calls whose only possible answer is
    # "none", and matches launch()'s no-op.
    if cfg.eips_per_az == 0:
        logger.info("single-ENI mode (EipsPerAz=0): nothing to clean up for %s", iid)
        return

    try:
        migrate_pool_on_terminate(cfg, clients, iid)
    except Exception as e:
        logger.error("migrate_pool_on_terminate(%s) failed: %s", iid, e)
    enis = clients.ec2.describe_network_interfaces(Filters=[
        {"Name": f"tag:{cfg.tag_key('managed')}", "Values": ["true"]},
        {"Name": f"tag:{cfg.tag_key('instance')}", "Values": [iid]},
    ])
    for n in enis["NetworkInterfaces"]:
        ni = n["NetworkInterfaceId"]
        if n.get("Association"):
            aid = n["Association"].get("AssociationId")
            alid = n["Association"].get("AllocationId")
            # An EIP already migrated to a successor ENI (the EipsPerAz=1 path)
            # must not be disassociated here - only act on EIPs still on this ENI.
            on_this_eni = True
            if alid:
                try:
                    cur = clients.ec2.describe_addresses(AllocationIds=[alid])["Addresses"][0]
                    on_this_eni = cur.get("NetworkInterfaceId") == ni
                except Exception as e:
                    logger.error("could not inspect EIP %s: %s", alid, e)
            if aid and on_this_eni:
                try:
                    clients.ec2.disassociate_address(AssociationId=aid)
                except Exception as e:
                    logger.error("disassociate %s failed: %s", aid, e)
                if alid:
                    try:
                        addr = clients.ec2.describe_addresses(AllocationIds=[alid])["Addresses"][0]
                        tag_dict = {t["Key"]: t["Value"] for t in addr.get("Tags", [])}
                        if tag_dict.get(cfg.tag_key("auto-allocated")) == "true":
                            clients.ec2.release_address(AllocationId=alid)
                            logger.info("released auto-allocated EIP %s", alid)
                        else:
                            logger.info("returned pool EIP %s to pool (kept allocated)", alid)
                    except Exception as e:
                        logger.error("could not inspect/release EIP %s: %s", alid, e)
            elif alid and not on_this_eni:
                logger.info("EIP %s already migrated off ENI %s; leaving associated", alid, ni)
        if n.get("Attachment"):
            try:
                clients.ec2.detach_network_interface(AttachmentId=n["Attachment"]["AttachmentId"], Force=True)
                for _ in range(30):
                    s = clients.ec2.describe_network_interfaces(NetworkInterfaceIds=[ni])["NetworkInterfaces"][0]
                    if s["Status"] == "available":
                        break
                    time.sleep(1)
            except Exception as e:
                logger.error("detaching ENI %s for %s failed: %s", ni, iid, e)
        try:
            clients.ec2.delete_network_interface(NetworkInterfaceId=ni)
        except Exception as e:
            logger.error("deleting ENI %s for %s failed: %s", ni, iid, e)
        logger.info("cleaned up ENI %s for %s", ni, iid)


HOOK_FIELDS = ("EC2InstanceId", "LifecycleHookName", "AutoScalingGroupName", "LifecycleTransition")


def complete_without_config(d, reason, err):
    """The function could not be set up. Complete the hook anyway when the event
    says enough to: ABANDON a launch (CONTINUE would put an instance with no
    managed ENI or EIP InService) and CONTINUE a terminate (holding a dying
    instance cannot help it). Otherwise the hook sits out its HeartbeatTimeout."""
    iid = d.get("EC2InstanceId")
    logger.error("cannot run the EIP manager for %s (reason=%s): %s: %s", iid, reason, type(err).__name__, err)
    missing = [k for k in HOOK_FIELDS if not d.get(k)]
    if missing:
        logger.error("cannot complete the lifecycle action (reason=event_incomplete): missing %s", ", ".join(missing))
        return
    result = "ABANDON" if "LAUNCHING" in d["LifecycleTransition"] else "CONTINUE"
    try:
        boto3.client("autoscaling").complete_lifecycle_action(
            LifecycleHookName=d["LifecycleHookName"], AutoScalingGroupName=d["AutoScalingGroupName"],
            InstanceId=iid, LifecycleActionResult=result)
        logger.info("completed the lifecycle action for %s with %s (reason=%s)", iid, result, reason)
    except Exception as e:
        logger.error("could not complete the lifecycle action for %s (reason=complete_failed): %s: %s",
                     iid, type(e).__name__, e)


def handler(event, context):
    d = event.get("detail", {})
    asg = d.get("AutoScalingGroupName")
    # The EventBridge rule is the first filter; this is the second. An event for
    # another group must not act on its instance or complete its hook.
    expected = os.environ.get("ASG_NAME")
    if expected and asg != expected:
        logger.warning("ignoring %s for group %s, this function serves %s (reason=foreign_asg)",
                       d.get("EC2InstanceId"), asg, expected)
        return
    try:
        cfg = Config()
        clients = Clients()
    except Exception as e:
        complete_without_config(d, "config_error", e)
        return
    missing = [k for k in HOOK_FIELDS if not d.get(k)]
    if missing:
        logger.error("ignoring an event with no %s (reason=event_incomplete)", ", ".join(missing))
        return
    iid = d["EC2InstanceId"]
    hook = d["LifecycleHookName"]
    launching = "LAUNCHING" in d["LifecycleTransition"]
    # A launch that failed must ABANDON, not CONTINUE: CONTINUE puts an instance
    # with no managed ENI or EIP InService, GWLB hashes flows to it and they
    # blackhole for as long as the ASG thinks it is healthy. ABANDON
    # makes the ASG terminate it - the terminate hook then cleans up whatever the
    # partial launch left - and launch a replacement. A failed TERMINATE still
    # CONTINUEs: holding a dying instance cannot make its cleanup succeed.
    result = "CONTINUE"

    def heartbeat():
        try:
            clients.asg.record_lifecycle_action_heartbeat(
                LifecycleHookName=hook, AutoScalingGroupName=asg, InstanceId=iid)
        except Exception as e:
            logger.warning("lifecycle heartbeat for %s failed (reason=heartbeat_failed): %s", iid, e)

    deadline = None
    if context is not None:
        deadline = (time.monotonic() + context.get_remaining_time_in_millis() / 1000
                    - DEADLINE_MARGIN_SECONDS)
    try:
        if launching:
            launch(cfg, clients, iid, heartbeat=heartbeat, deadline=deadline)
        else:
            terminate(cfg, clients, iid)
    except Exception as e:
        if launching:
            result = "ABANDON"
        logger.error("handler error for %s (%s), completing hook with %s: reason=%s: %s",
                     iid, d["LifecycleTransition"], result, type(e).__name__, e)
    finally:
        clients.asg.complete_lifecycle_action(
            LifecycleHookName=hook, AutoScalingGroupName=asg,
            InstanceId=iid, LifecycleActionResult=result)
