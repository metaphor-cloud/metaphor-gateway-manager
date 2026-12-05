"""Behavior tests for the ASG EIP/ENI manager, exercised against moto."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

import eip_manager as app

REGION = "us-east-1"
AZ_A = "us-east-1a"
AZ_B = "us-east-1b"


@pytest.fixture
def aws():
    with mock_aws():
        yield


def make_cfg(**overrides):
    env = {
        "PUBLIC_SECURITY_GROUP": overrides.pop("public_sg", "sg-placeholder"),
        "ASG_NAME": overrides.pop("asg_name", "test-asg"),
        "STACK_NAME": "test",
    }
    env.update({k.upper(): str(v) for k, v in overrides.items()})
    return app.Config(env=env)


def setup_network(ec2, azs):
    vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
    sg = ec2.create_security_group(GroupName="public", Description="public", VpcId=vpc)["GroupId"]
    subnets = []
    for i, az in enumerate(azs):
        sn = ec2.create_subnet(
            VpcId=vpc, CidrBlock=f"10.0.{i}.0/24", AvailabilityZone=az)["Subnet"]["SubnetId"]
        subnets.append(sn)
    return vpc, sg, subnets


def run_instance(ec2, subnet_id):
    return ec2.run_instances(
        ImageId="ami-12345678", MinCount=1, MaxCount=1, SubnetId=subnet_id,
    )["Instances"][0]["InstanceId"]


def alloc_eips(ec2, n):
    return [ec2.allocate_address(Domain="vpc")["AllocationId"] for _ in range(n)]


def addr(ec2, alloc_id):
    return ec2.describe_addresses(AllocationIds=[alloc_id])["Addresses"][0]


def all_alloc_ids(ec2):
    return {a["AllocationId"] for a in ec2.describe_addresses()["Addresses"]}


# --------------------------------------------------------------------------- #
# AZ-map partitioning
# --------------------------------------------------------------------------- #

def test_build_az_map_partitions_pool_by_subnet_order(aws):
    clients = app.Clients()
    _, sg, subnets = setup_network(clients.ec2, [AZ_A, AZ_B])
    eips = alloc_eips(clients.ec2, 4)
    cfg = make_cfg(
        public_sg=sg, public_subnets=",".join(subnets),
        eips_per_az=2, eip_allocation_ids=",".join(eips),
    )
    az_map = app.build_az_map(cfg, clients)
    assert az_map[AZ_A]["pool"] == eips[0:2]
    assert az_map[AZ_B]["pool"] == eips[2:4]
    assert az_map[AZ_A]["subnet"] == subnets[0]
    assert az_map[AZ_B]["subnet"] == subnets[1]


def test_build_az_map_empty_pool_when_eips_per_az_zero(aws):
    clients = app.Clients()
    _, sg, subnets = setup_network(clients.ec2, [AZ_A])
    cfg = make_cfg(public_sg=sg, public_subnets=subnets[0], eips_per_az=0)
    az_map = app.build_az_map(cfg, clients)
    assert az_map[AZ_A]["pool"] == []


# --------------------------------------------------------------------------- #
# launch
# --------------------------------------------------------------------------- #

def test_launch_claims_free_pool_eip(aws):
    clients = app.Clients()
    _, sg, subnets = setup_network(clients.ec2, [AZ_A])
    (eip,) = alloc_eips(clients.ec2, 1)
    cfg = make_cfg(public_sg=sg, public_subnets=subnets[0], eips_per_az=1, eip_allocation_ids=eip)
    iid = run_instance(clients.ec2, subnets[0])

    app.launch(cfg, clients, iid)

    eni = app.get_managed_eni(cfg, clients, iid)
    assert eni is not None
    assert addr(clients.ec2, eip)["NetworkInterfaceId"] == eni["NetworkInterfaceId"]
    # No transient allocated: still exactly the one pool EIP.
    assert all_alloc_ids(clients.ec2) == {eip}


def test_launch_allocates_transient_when_pool_exhausted(aws):
    clients = app.Clients()
    _, sg, subnets = setup_network(clients.ec2, [AZ_A])
    (eip,) = alloc_eips(clients.ec2, 1)
    cfg = make_cfg(public_sg=sg, public_subnets=subnets[0], eips_per_az=1, eip_allocation_ids=eip)
    iid1 = run_instance(clients.ec2, subnets[0])
    iid2 = run_instance(clients.ec2, subnets[0])

    app.launch(cfg, clients, iid1)   # claims the one pool EIP
    app.launch(cfg, clients, iid2)   # pool exhausted -> transient

    allocs = all_alloc_ids(clients.ec2)
    assert len(allocs) == 2
    transient = (allocs - {eip}).pop()
    eni2 = app.get_managed_eni(cfg, clients, iid2)
    assert addr(clients.ec2, transient)["NetworkInterfaceId"] == eni2["NetworkInterfaceId"]
    tags = {t["Key"]: t["Value"] for t in addr(clients.ec2, transient)["Tags"]}
    assert tags[cfg.tag_key("auto-allocated")] == "true"


def test_launch_allocates_transient_when_pool_is_exhausted(aws):
    # The transient path is reached by exhausting a configured pool, NOT by
    # EipsPerAz=0 - that now means single-ENI and allocates nothing (see below).
    clients = app.Clients()
    _, sg, subnets = setup_network(clients.ec2, [AZ_A])
    (eip,) = alloc_eips(clients.ec2, 1)
    cfg = make_cfg(public_sg=sg, public_subnets=subnets[0], eips_per_az=1, eip_allocation_ids=eip)
    first = run_instance(clients.ec2, subnets[0])
    second = run_instance(clients.ec2, subnets[0])
    app.launch(cfg, clients, first)

    app.launch(cfg, clients, second)

    allocs = all_alloc_ids(clients.ec2)
    assert len(allocs) == 2, "the pool EIP plus one transient"
    eni = app.get_managed_eni(cfg, clients, second)
    transient = (allocs - {eip}).pop()
    assert addr(clients.ec2, transient)["NetworkInterfaceId"] == eni["NetworkInterfaceId"]


def test_launch_single_eni_allocates_nothing(aws):
    # EipsPerAz=0 is single-ENI: the gateway uses its primary ENI's auto-assigned
    # public IPv4, so launch must create no managed ENI and allocate no EIP. It
    # previously allocated a per-instance EIP here, which made "0" cost an address
    # per running instance and quietly capped how many stacks fit in the quota.
    clients = app.Clients()
    _, sg, subnets = setup_network(clients.ec2, [AZ_A])
    cfg = make_cfg(public_sg=sg, public_subnets=subnets[0], eips_per_az=0)
    iid = run_instance(clients.ec2, subnets[0])

    app.launch(cfg, clients, iid)

    assert all_alloc_ids(clients.ec2) == set(), "single-ENI mode must not allocate an EIP"
    assert app.get_managed_eni(cfg, clients, iid) is None, "single-ENI mode must not create an ENI"


def test_terminate_single_eni_is_a_noop(aws):
    clients = app.Clients()
    _, sg, subnets = setup_network(clients.ec2, [AZ_A])
    cfg = make_cfg(public_sg=sg, public_subnets=subnets[0], eips_per_az=0)
    iid = run_instance(clients.ec2, subnets[0])
    app.launch(cfg, clients, iid)

    app.terminate(cfg, clients, iid)

    assert all_alloc_ids(clients.ec2) == set()
    assert app.get_managed_eni(cfg, clients, iid) is None


def test_launch_deletes_eni_on_error(aws):
    clients = app.Clients()
    _, sg, subnets = setup_network(clients.ec2, [AZ_A])
    (eip,) = alloc_eips(clients.ec2, 1)
    cfg = make_cfg(public_sg=sg, public_subnets=subnets[0], eips_per_az=1, eip_allocation_ids=eip)
    iid = run_instance(clients.ec2, subnets[0])
    clients.ec2.associate_address = Mock(side_effect=RuntimeError("boom"))

    with pytest.raises(RuntimeError):
        app.launch(cfg, clients, iid)

    # ENI was cleaned up; nothing left tagged for this instance.
    assert app.get_managed_eni(cfg, clients, iid) is None


def test_launch_honors_device_index_and_tag_namespace(aws):
    clients = app.Clients()
    _, sg, subnets = setup_network(clients.ec2, [AZ_A])
    (eip,) = alloc_eips(clients.ec2, 1)
    cfg = make_cfg(
        public_sg=sg, public_subnets=subnets[0], eips_per_az=1, eip_allocation_ids=eip,
        eni_device_index=2, tag_namespace="acme",
    )
    iid = run_instance(clients.ec2, subnets[0])

    app.launch(cfg, clients, iid)

    enis = clients.ec2.describe_network_interfaces(Filters=[
        {"Name": "tag:acme:instance", "Values": [iid]},
    ])["NetworkInterfaces"]
    assert len(enis) == 1
    assert enis[0]["Attachment"]["DeviceIndex"] == 2


# --------------------------------------------------------------------------- #
# terminate
# --------------------------------------------------------------------------- #

def create_asg_with_instances(asg_name, subnet_id, count):
    asg = boto3.client("autoscaling", region_name=REGION)
    asg.create_launch_configuration(
        LaunchConfigurationName=f"{asg_name}-lc", ImageId="ami-12345678", InstanceType="t3.micro")
    asg.create_auto_scaling_group(
        AutoScalingGroupName=asg_name, LaunchConfigurationName=f"{asg_name}-lc",
        MinSize=count, MaxSize=count, DesiredCapacity=count, VPCZoneIdentifier=subnet_id)
    group = asg.describe_auto_scaling_groups(AutoScalingGroupNames=[asg_name])["AutoScalingGroups"][0]
    return [i["InstanceId"] for i in group["Instances"]]


def test_terminate_migrates_pool_eip_to_successor_and_releases_transient(aws):
    clients = app.Clients()
    _, sg, subnets = setup_network(clients.ec2, [AZ_A])
    (eip,) = alloc_eips(clients.ec2, 1)
    asg_name = "refresh-asg"
    iids = create_asg_with_instances(asg_name, subnets[0], 2)

    cfg = make_cfg(
        public_sg=sg, public_subnets=subnets[0], asg_name=asg_name,
        eips_per_az=1, eip_allocation_ids=eip,
    )

    old, new = iids[0], iids[1]
    app.launch(cfg, clients, old)   # claims pool EIP
    app.launch(cfg, clients, new)   # gets a transient
    new_transient = (all_alloc_ids(clients.ec2) - {eip}).pop()

    app.terminate(cfg, clients, old)

    # Pool EIP migrated onto the successor's managed ENI.
    new_eni = app.get_managed_eni(cfg, clients, new)
    assert addr(clients.ec2, eip)["NetworkInterfaceId"] == new_eni["NetworkInterfaceId"]
    # Successor's transient was released.
    with pytest.raises(ClientError):
        clients.ec2.describe_addresses(AllocationIds=[new_transient])
    # Old instance's managed ENI is gone.
    assert app.get_managed_eni(cfg, clients, old) is None


def test_terminate_deregisters_from_target_group(aws):
    clients = app.Clients()
    vpc, sg, subnets = setup_network(clients.ec2, [AZ_A])
    (eip,) = alloc_eips(clients.ec2, 1)
    asg_name = "dereg-asg"
    iids = create_asg_with_instances(asg_name, subnets[0], 2)
    tg = clients.elb.create_target_group(
        Name="tg", Protocol="HTTP", Port=80, VpcId=vpc, TargetType="instance",
    )["TargetGroups"][0]["TargetGroupArn"]
    old, new = iids[0], iids[1]
    clients.elb.register_targets(TargetGroupArn=tg, Targets=[{"Id": old, "Port": 80}])

    cfg = make_cfg(
        public_sg=sg, public_subnets=subnets[0], asg_name=asg_name,
        eips_per_az=1, eip_allocation_ids=eip, target_group_arn=tg, target_port=80,
    )
    app.launch(cfg, clients, old)
    app.launch(cfg, clients, new)

    app.terminate(cfg, clients, old)

    health = clients.elb.describe_target_health(TargetGroupArn=tg)["TargetHealthDescriptions"]
    assert all(h["Target"]["Id"] != old for h in health)


def test_terminate_releases_transient_eip(aws):
    # Reach the transient by exhausting a one-EIP pool with a second instance, not
    # via EipsPerAz=0, which no longer allocates anything.
    clients = app.Clients()
    _, sg, subnets = setup_network(clients.ec2, [AZ_A])
    (eip,) = alloc_eips(clients.ec2, 1)
    cfg = make_cfg(public_sg=sg, public_subnets=subnets[0], eips_per_az=1, eip_allocation_ids=eip)
    first = run_instance(clients.ec2, subnets[0])
    second = run_instance(clients.ec2, subnets[0])
    app.launch(cfg, clients, first)
    app.launch(cfg, clients, second)
    transient = (all_alloc_ids(clients.ec2) - {eip}).pop()

    app.terminate(cfg, clients, second)

    with pytest.raises(ClientError):
        clients.ec2.describe_addresses(AllocationIds=[transient])
    assert app.get_managed_eni(cfg, clients, second) is None
    # The pool EIP belongs to the surviving instance and must be untouched.
    assert eip in all_alloc_ids(clients.ec2)


def test_terminate_keeps_pool_eip_allocated(aws):
    clients = app.Clients()
    _, sg, subnets = setup_network(clients.ec2, [AZ_A])
    eips = alloc_eips(clients.ec2, 2)
    cfg = make_cfg(
        public_sg=sg, public_subnets=subnets[0], eips_per_az=2,
        eip_allocation_ids=",".join(eips),
    )
    iid = run_instance(clients.ec2, subnets[0])
    app.launch(cfg, clients, iid)
    claimed = next(a for a in eips if addr(clients.ec2, a).get("AssociationId"))

    app.terminate(cfg, clients, iid)

    # Pool EIP still exists and is now free (disassociated, not released).
    a = addr(clients.ec2, claimed)
    assert a["AllocationId"] == claimed
    assert not a.get("AssociationId")
    assert app.get_managed_eni(cfg, clients, iid) is None


# --------------------------------------------------------------------------- #
# handler
# --------------------------------------------------------------------------- #

def _hook_event(iid, hook, transition):
    return {"detail": {
        "EC2InstanceId": iid,
        "LifecycleHookName": hook,
        "AutoScalingGroupName": "test-asg",
        "LifecycleTransition": f"autoscaling:EC2_INSTANCE_{transition}",
    }}


def _fake_clients(monkeypatch):
    fake = SimpleNamespace(ec2=Mock(), asg=Mock(), elb=Mock())
    monkeypatch.setattr(app, "Clients", lambda: fake)
    monkeypatch.setattr(app, "Config", lambda: SimpleNamespace())
    return fake


def test_handler_abandons_a_failed_launch(monkeypatch):
    # CONTINUE here would put a gateway with no ENI/EIP InService.
    fake = _fake_clients(monkeypatch)
    monkeypatch.setattr(app, "launch", Mock(side_effect=RuntimeError("boom")))

    app.handler(_hook_event("i-abc", "launch-hook", "LAUNCHING"), None)

    fake.asg.complete_lifecycle_action.assert_called_once_with(
        LifecycleHookName="launch-hook", AutoScalingGroupName="test-asg",
        InstanceId="i-abc", LifecycleActionResult="ABANDON")


def test_handler_continues_a_successful_launch(monkeypatch):
    fake = _fake_clients(monkeypatch)
    monkeypatch.setattr(app, "launch", Mock())

    app.handler(_hook_event("i-abc", "launch-hook", "LAUNCHING"), None)

    fake.asg.complete_lifecycle_action.assert_called_once_with(
        LifecycleHookName="launch-hook", AutoScalingGroupName="test-asg",
        InstanceId="i-abc", LifecycleActionResult="CONTINUE")


def test_handler_continues_a_failed_terminate(monkeypatch):
    fake = _fake_clients(monkeypatch)
    monkeypatch.setattr(app, "terminate", Mock(side_effect=RuntimeError("boom")))

    app.handler(_hook_event("i-xyz", "terminate-hook", "TERMINATING"), None)

    fake.asg.complete_lifecycle_action.assert_called_once_with(
        LifecycleHookName="terminate-hook", AutoScalingGroupName="test-asg",
        InstanceId="i-xyz", LifecycleActionResult="CONTINUE")


def test_handler_abandons_when_the_az_has_no_public_subnet(aws):
    # Real launch() against moto: the instance's AZ is not in PUBLIC_SUBNETS,
    # which is the misconfiguration that used to leave it InService with no EIP.
    clients = app.Clients()
    _, sg, subnets = setup_network(clients.ec2, [AZ_A, AZ_B])
    cfg = make_cfg(public_sg=sg, public_subnets=subnets[0], eips_per_az=1,
                   eip_allocation_ids=",".join(alloc_eips(clients.ec2, 1)))
    iid = run_instance(clients.ec2, subnets[1])
    clients.asg = Mock()

    with patch.object(app, "Clients", return_value=clients), \
            patch.object(app, "Config", return_value=cfg):
        app.handler(_hook_event(iid, "launch-hook", "LAUNCHING"), None)

    assert clients.asg.complete_lifecycle_action.call_args.kwargs["LifecycleActionResult"] == "ABANDON"
    assert app.get_managed_eni(cfg, clients, iid) is None


def test_handler_dispatches_terminate(monkeypatch):
    fake = SimpleNamespace(ec2=Mock(), asg=Mock(), elb=Mock())
    monkeypatch.setattr(app, "Clients", lambda: fake)
    monkeypatch.setattr(app, "Config", lambda: SimpleNamespace())
    term = Mock()
    monkeypatch.setattr(app, "terminate", term)
    monkeypatch.setattr(app, "launch", Mock(side_effect=AssertionError("should not launch")))

    event = {"detail": {
        "EC2InstanceId": "i-xyz",
        "LifecycleHookName": "terminate-hook",
        "AutoScalingGroupName": "test-asg",
        "LifecycleTransition": "autoscaling:EC2_INSTANCE_TERMINATING",
    }}
    app.handler(event, None)

    term.assert_called_once()
    assert term.call_args[0][2] == "i-xyz"
    fake.asg.complete_lifecycle_action.assert_called_once()


# --------------------------------------------------------------------------- #
# pool wait (EipsPerAz>=2)
# --------------------------------------------------------------------------- #

def _pool_of_two_fully_held(clients):
    """One AZ, EipsPerAz=2, both pool EIPs held by running gateways."""
    _, sg, subnets = setup_network(clients.ec2, [AZ_A])
    eips = alloc_eips(clients.ec2, 2)
    cfg = make_cfg(
        public_sg=sg, public_subnets=subnets[0], eips_per_az=2,
        eip_allocation_ids=",".join(eips),
    )
    holders = [run_instance(clients.ec2, subnets[0]) for _ in range(2)]
    for iid in holders:
        app.launch(cfg, clients, iid)
    return cfg, subnets, eips, holders


def test_pool_launch_waits_for_a_slot_instead_of_a_transient(aws, monkeypatch):
    # Terminate-first replacement: the new gateway launches while the outgoing
    # one still holds its slot. It must wait and take that slot, not a transient.
    clients = app.Clients()
    cfg, subnets, eips, holders = _pool_of_two_fully_held(clients)
    outgoing_eip = next(a for a in eips if addr(clients.ec2, a)["NetworkInterfaceId"]
                        == app.get_managed_eni(cfg, clients, holders[0])["NetworkInterfaceId"])
    sleeps = []

    def outgoing_terminates(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            app.terminate(cfg, clients, holders[0])

    monkeypatch.setattr(app.time, "sleep", outgoing_terminates)
    new = run_instance(clients.ec2, subnets[0])

    app.launch(cfg, clients, new, deadline=app.time.monotonic() + 600)

    assert all_alloc_ids(clients.ec2) == set(eips)
    assert addr(clients.ec2, outgoing_eip)["NetworkInterfaceId"] == \
        app.get_managed_eni(cfg, clients, new)["NetworkInterfaceId"]
    assert len(sleeps) == 2


def test_pool_launch_heartbeats_while_waiting(aws, monkeypatch):
    clients = app.Clients()
    cfg, subnets, _, holders = _pool_of_two_fully_held(clients)
    monkeypatch.setattr(app, "HEARTBEAT_SECONDS", 0)
    calls = []

    def sleep(_):
        calls.append(1)
        if len(calls) == 3:
            app.terminate(cfg, clients, holders[1])

    monkeypatch.setattr(app.time, "sleep", sleep)
    heartbeat = Mock()

    app.launch(cfg, clients, run_instance(clients.ec2, subnets[0]),
               heartbeat=heartbeat, deadline=app.time.monotonic() + 600)

    assert heartbeat.call_count == 3


def test_pool_launch_fails_when_no_slot_frees_by_the_deadline(aws, monkeypatch):
    # Fail closed: no transient, the ENI is cleaned up, and the raise makes the
    # handler ABANDON so the instance never enters service off-pool.
    clients = app.Clients()
    cfg, subnets, eips, _ = _pool_of_two_fully_held(clients)
    monkeypatch.setattr(app.time, "sleep", Mock())
    new = run_instance(clients.ec2, subnets[0])

    with pytest.raises(app.PoolExhausted):
        app.launch(cfg, clients, new, deadline=app.time.monotonic() + 1)

    assert all_alloc_ids(clients.ec2) == set(eips)
    assert app.get_managed_eni(cfg, clients, new) is None


def test_pool_exhausted_launch_is_abandoned_by_the_handler(aws, monkeypatch):
    clients = app.Clients()
    cfg, subnets, _, _ = _pool_of_two_fully_held(clients)
    monkeypatch.setattr(app.time, "sleep", Mock())
    monkeypatch.setattr(app, "DEADLINE_MARGIN_SECONDS", 0)
    clients.asg = Mock()
    new = run_instance(clients.ec2, subnets[0])
    context = SimpleNamespace(get_remaining_time_in_millis=lambda: 1000)

    with patch.object(app, "Clients", return_value=clients), \
            patch.object(app, "Config", return_value=cfg):
        app.handler(_hook_event(new, "launch-hook", "LAUNCHING"), context)

    assert clients.asg.complete_lifecycle_action.call_args.kwargs["LifecycleActionResult"] == "ABANDON"


def test_handler_heartbeats_the_launch_hook(monkeypatch):
    fake = _fake_clients(monkeypatch)
    monkeypatch.setattr(app, "launch", lambda cfg, clients, iid, heartbeat, deadline: heartbeat())

    app.handler(_hook_event("i-abc", "launch-hook", "LAUNCHING"), None)

    fake.asg.record_lifecycle_action_heartbeat.assert_called_once_with(
        LifecycleHookName="launch-hook", AutoScalingGroupName="test-asg", InstanceId="i-abc")


def test_handler_derives_the_deadline_from_the_lambda_context(monkeypatch):
    _fake_clients(monkeypatch)
    launch = Mock()
    monkeypatch.setattr(app, "launch", launch)
    context = SimpleNamespace(get_remaining_time_in_millis=lambda: 900_000)

    before = app.time.monotonic()
    app.handler(_hook_event("i-abc", "launch-hook", "LAUNCHING"), context)

    deadline = launch.call_args.kwargs["deadline"]
    assert before + 900 - app.DEADLINE_MARGIN_SECONDS - 1 <= deadline <= \
        app.time.monotonic() + 900 - app.DEADLINE_MARGIN_SECONDS


def test_claim_skips_a_slot_taken_concurrently(aws, monkeypatch):
    # Two launches saw the same slot free; the loser must not steal it.
    clients = app.Clients()
    _, sg, subnets = setup_network(clients.ec2, [AZ_A])
    eips = alloc_eips(clients.ec2, 2)
    cfg = make_cfg(public_sg=sg, public_subnets=subnets[0], eips_per_az=2,
                   eip_allocation_ids=",".join(eips))
    winner = run_instance(clients.ec2, subnets[0])
    app.launch(cfg, clients, winner)
    winner_eni = app.get_managed_eni(cfg, clients, winner)["NetworkInterfaceId"]
    taken = next(a for a in eips if addr(clients.ec2, a).get("AssociationId"))
    free = next(a for a in eips if a != taken)
    loser_eni = clients.ec2.create_network_interface(SubnetId=subnets[0])["NetworkInterface"]["NetworkInterfaceId"]
    # Stale view: both slots looked free when the loser listed them.
    monkeypatch.setattr(app, "find_free_pool_eips", lambda clients, pool: [taken, free])

    assert app.claim_free_pool_eip(clients, eips, loser_eni) == free
    assert addr(clients.ec2, taken)["NetworkInterfaceId"] == winner_eni
    assert addr(clients.ec2, free)["NetworkInterfaceId"] == loser_eni


def test_eips_per_az_one_still_uses_a_transient(aws, monkeypatch):
    # EipsPerAz=1 keeps its launch-first contract: transient now, migrated slot
    # on terminate. It must not wait.
    clients = app.Clients()
    _, sg, subnets = setup_network(clients.ec2, [AZ_A])
    (eip,) = alloc_eips(clients.ec2, 1)
    cfg = make_cfg(public_sg=sg, public_subnets=subnets[0], eips_per_az=1, eip_allocation_ids=eip)
    app.launch(cfg, clients, run_instance(clients.ec2, subnets[0]))
    monkeypatch.setattr(app.time, "sleep", Mock(side_effect=AssertionError("must not wait")))

    app.launch(cfg, clients, run_instance(clients.ec2, subnets[0]))

    assert len(all_alloc_ids(clients.ec2)) == 2


# --------------------------------------------------------------------------- #
# A pool that cannot be read is not an empty pool
# --------------------------------------------------------------------------- #

def _throttle():
    return ClientError({"Error": {"Code": "RequestLimitExceeded", "Message": "slow down"}}, "DescribeAddresses")


def _flaky_describe_addresses(clients, failures, error=_throttle):
    """Make describe_addresses fail `failures` times (None: always), then work."""
    real = clients.ec2
    clients.ec2 = Mock(wraps=real)
    state = {"left": failures}

    def describe(**kw):
        if state["left"] is None or state["left"] > 0:
            if state["left"] is not None:
                state["left"] -= 1
            raise error()
        return real.describe_addresses(**kw)

    clients.ec2.describe_addresses.side_effect = describe
    return real


def _one_az_pool(clients, per_az):
    _, sg, subnets = setup_network(clients.ec2, [AZ_A])
    eips = alloc_eips(clients.ec2, per_az)
    cfg = make_cfg(public_sg=sg, public_subnets=subnets[0], eips_per_az=per_az,
                   eip_allocation_ids=",".join(eips))
    return cfg, subnets, eips


@pytest.mark.parametrize("per_az", [1, 2])
def test_a_transient_lookup_error_is_retried_and_never_allocates_a_transient(aws, monkeypatch, per_az):
    clients = app.Clients()
    cfg, subnets, eips = _one_az_pool(clients, per_az)
    real = _flaky_describe_addresses(clients, failures=3)
    sleeps = Mock()
    monkeypatch.setattr(app.time, "sleep", sleeps)
    iid = run_instance(real, subnets[0])

    app.launch(cfg, clients, iid, deadline=app.time.monotonic() + 600)

    assert sleeps.call_count == 3, "each failed lookup waited and tried again"
    assert all_alloc_ids(real) == set(eips), "no transient EIP was allocated"
    eni = app.get_managed_eni(cfg, clients, iid)
    assert addr(real, eni["Association"]["AllocationId"])["AllocationId"] in eips


def test_a_lookup_that_keeps_failing_fails_the_launch_without_calling_the_pool_exhausted(aws, monkeypatch, caplog):
    clients = app.Clients()
    cfg, subnets, eips = _one_az_pool(clients, 1)
    real = _flaky_describe_addresses(clients, failures=None)
    monkeypatch.setattr(app.time, "sleep", Mock())
    iid = run_instance(real, subnets[0])

    with pytest.raises(app.PoolLookupFailed) as e:
        app.launch(cfg, clients, iid, deadline=app.time.monotonic() + 1)

    assert not isinstance(e.value, app.PoolExhausted)
    assert all_alloc_ids(real) == set(eips)
    assert app.get_managed_eni(cfg, clients, iid) is None, "the ENI was cleaned up"
    assert "reason=pool_lookup_failed" in caplog.text
    assert "reason=pool_lookup_exhausted" in caplog.text
    assert "reason=pool_exhausted" not in caplog.text


def test_a_pool_allocation_that_does_not_exist_fails_at_once(aws, monkeypatch):
    clients = app.Clients()
    cfg, subnets, eips = _one_az_pool(clients, 1)
    real = clients.ec2
    cfg.user_eips = ["eipalloc-0000000000000dead"]
    cfg.eips_per_az = 1
    sleeps = Mock()
    monkeypatch.setattr(app.time, "sleep", sleeps)
    iid = run_instance(real, subnets[0])

    with pytest.raises(app.PoolLookupFailed) as e:
        app.launch(cfg, clients, iid)

    assert e.value.permanent
    sleeps.assert_not_called()
    assert all_alloc_ids(real) == set(eips), "no transient in place of the bad slot"


def test_find_free_pool_eips_does_not_swallow_an_api_error(aws):
    clients = app.Clients()
    cfg, subnets, eips = _one_az_pool(clients, 2)
    _flaky_describe_addresses(clients, failures=None)
    with pytest.raises(app.PoolLookupFailed):
        app.find_free_pool_eips(clients, eips)


# --------------------------------------------------------------------------- #
# An event for another group, and a function that cannot be configured
# --------------------------------------------------------------------------- #

def test_an_event_for_another_group_is_ignored_and_logged(monkeypatch, caplog):
    monkeypatch.setenv("ASG_NAME", "mine-asg")
    built = Mock()
    monkeypatch.setattr(app, "Config", built)
    monkeypatch.setattr(app, "Clients", built)
    asg = Mock()
    monkeypatch.setattr(app.boto3, "client", lambda name, **kw: asg)
    event = _hook_event("i-other", "launch-hook", "LAUNCHING")
    event["detail"]["AutoScalingGroupName"] = "someone-elses-asg"

    app.handler(event, None)

    built.assert_not_called()
    asg.complete_lifecycle_action.assert_not_called()
    assert "reason=foreign_asg" in caplog.text and "someone-elses-asg" in caplog.text


def test_an_event_for_this_group_is_still_served(monkeypatch):
    monkeypatch.setenv("ASG_NAME", "test-asg")
    fake = _fake_clients(monkeypatch)
    launch = Mock()
    monkeypatch.setattr(app, "launch", launch)

    app.handler(_hook_event("i-abc", "launch-hook", "LAUNCHING"), None)

    launch.assert_called_once()
    fake.asg.complete_lifecycle_action.assert_called_once()


def test_a_config_error_abandons_a_launch_and_says_why(monkeypatch, caplog):
    monkeypatch.delenv("ASG_NAME", raising=False)
    monkeypatch.delenv("PUBLIC_SECURITY_GROUP", raising=False)
    asg = Mock()
    monkeypatch.setattr(app.boto3, "client", lambda name, **kw: asg)

    app.handler(_hook_event("i-abc", "launch-hook", "LAUNCHING"), None)

    asg.complete_lifecycle_action.assert_called_once_with(
        LifecycleHookName="launch-hook", AutoScalingGroupName="test-asg",
        InstanceId="i-abc", LifecycleActionResult="ABANDON")
    assert "reason=config_error" in caplog.text


def test_a_config_error_does_not_hold_a_terminating_instance(monkeypatch):
    monkeypatch.delenv("ASG_NAME", raising=False)
    monkeypatch.delenv("PUBLIC_SECURITY_GROUP", raising=False)
    asg = Mock()
    monkeypatch.setattr(app.boto3, "client", lambda name, **kw: asg)

    app.handler(_hook_event("i-abc", "terminate-hook", "TERMINATING"), None)

    assert asg.complete_lifecycle_action.call_args.kwargs["LifecycleActionResult"] == "CONTINUE"


def test_a_config_error_on_an_incomplete_event_is_logged_not_guessed_at(monkeypatch, caplog):
    monkeypatch.delenv("ASG_NAME", raising=False)
    monkeypatch.delenv("PUBLIC_SECURITY_GROUP", raising=False)
    asg = Mock()
    monkeypatch.setattr(app.boto3, "client", lambda name, **kw: asg)

    app.handler({"detail": {"EC2InstanceId": "i-abc"}}, None)

    asg.complete_lifecycle_action.assert_not_called()
    assert "reason=event_incomplete" in caplog.text
