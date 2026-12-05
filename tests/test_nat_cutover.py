from unittest.mock import Mock, patch

import boto3
import pytest
from moto import mock_aws

import nat_cutover as app

AZ = "us-east-1a"


@pytest.fixture
def aws():
    with mock_aws():
        yield


class FakeTime:
    """A clock that only moves when the code sleeps, plus a hook to change the
    world (an instance tagging itself) at a chosen sleep."""

    def __init__(self, on_sleep=None):
        self.now = 0.0
        self.sleeps = 0
        self.on_sleep = on_sleep or (lambda n: None)

    def clock(self):
        return self.now

    def sleep(self, s):
        self.sleeps += 1
        self.now += s
        self.on_sleep(self.sleeps)


def world():
    ec2 = boto3.client("ec2", region_name="us-east-1")
    vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
    sn = ec2.create_subnet(VpcId=vpc, CidrBlock="10.0.1.0/24", AvailabilityZone=AZ)["Subnet"]["SubnetId"]
    egress = ec2.create_network_interface(SubnetId=sn)["NetworkInterface"]["NetworkInterfaceId"]
    return ec2, sn, egress


def launch(ec2, sn):
    return ec2.run_instances(ImageId="ami-12345678", MinCount=1, MaxCount=1, SubnetId=sn)["Instances"][0]["InstanceId"]


def tag(ec2, iid, state):
    ec2.create_tags(Resources=[iid], Tags=[{"Key": app.STATE_TAG, "Value": state}])


def holder(ec2, eni_id):
    e = ec2.describe_network_interfaces(NetworkInterfaceIds=[eni_id])["NetworkInterfaces"][0]
    return e.get("Attachment", {}).get("InstanceId")


def cfg(eni_id):
    return app.Config(env={
        "NAT_ASG_NAMES": "asg", "EGRESS_ENI_IDS": eni_id, "READY_TIMEOUT_SECONDS": "60",
        "EGRESS_TIMEOUT_SECONDS": "60", "POLL_SECONDS": "10", "HEARTBEAT_SECONDS": "30",
    }, asg="asg")


def clients_with_mock_asg():
    c = app.Clients()
    c.asg = Mock()
    return c


def detail(iid, transition="LAUNCHING"):
    return {"EC2InstanceId": iid, "LifecycleHookName": "launch-hook", "AutoScalingGroupName": "asg",
            "LifecycleActionToken": "tok", "LifecycleTransition": f"autoscaling:EC2_INSTANCE_{transition}"}


def run(c, conf, iid, t):
    """handler() with injected config, clients and time."""
    hook = app.Hook(conf, c, detail(iid), clock=t.clock)
    result = "ABANDON"
    try:
        app.cutover(conf, c, hook, iid, sleep=t.sleep, clock=t.clock)
        result = "CONTINUE"
    except Exception:
        pass
    hook.complete(result)
    return result


def completed_with(c):
    return c.asg.complete_lifecycle_action.call_args.kwargs["LifecycleActionResult"]


def test_first_launch_attaches_the_egress_eni_and_continues(aws):
    ec2, sn, egress = world()
    new = launch(ec2, sn)
    c = clients_with_mock_asg()
    t = FakeTime(on_sleep=lambda n: tag(ec2, new, "ready") if n == 1 else
                 (tag(ec2, new, "egress") if holder(ec2, egress) == new else None))

    assert run(c, cfg(egress), new, t) == "CONTINUE"
    assert holder(ec2, egress) == new
    e = ec2.describe_network_interfaces(NetworkInterfaceIds=[egress])["NetworkInterfaces"][0]
    assert e["Attachment"]["DeviceIndex"] == 1
    inst = ec2.describe_instances(InstanceIds=[new])["Reservations"][0]["Instances"][0]
    assert app.primary_eni(inst)
    assert completed_with(c) == "CONTINUE"


def test_refresh_moves_the_eni_from_the_old_instance(aws):
    ec2, sn, egress = world()
    old = launch(ec2, sn)
    ec2.attach_network_interface(NetworkInterfaceId=egress, InstanceId=old, DeviceIndex=1)
    new = launch(ec2, sn)
    c = clients_with_mock_asg()
    t = FakeTime(on_sleep=lambda n: tag(ec2, new, "ready") if n == 1 else
                 (tag(ec2, new, "egress") if holder(ec2, egress) == new else None))

    assert run(c, cfg(egress), new, t) == "CONTINUE"
    assert holder(ec2, egress) == new


def test_a_new_instance_that_never_gets_ready_is_abandoned_and_the_eni_stays(aws):
    ec2, sn, egress = world()
    old = launch(ec2, sn)
    ec2.attach_network_interface(NetworkInterfaceId=egress, InstanceId=old, DeviceIndex=1)
    new = launch(ec2, sn)
    c = clients_with_mock_asg()

    assert run(c, cfg(egress), new, FakeTime()) == "ABANDON"
    assert holder(ec2, egress) == old, "the old instance must keep serving"
    assert completed_with(c) == "ABANDON"


def test_egress_never_confirmed_restores_the_eni_to_the_old_instance(aws):
    ec2, sn, egress = world()
    old = launch(ec2, sn)
    ec2.attach_network_interface(NetworkInterfaceId=egress, InstanceId=old, DeviceIndex=1)
    new = launch(ec2, sn)
    c = clients_with_mock_asg()
    t = FakeTime(on_sleep=lambda n: tag(ec2, new, "ready") if n == 1 else None)

    assert run(c, cfg(egress), new, t) == "ABANDON"
    assert holder(ec2, egress) == old


def test_a_redelivered_event_does_not_move_the_eni_again(aws):
    ec2, sn, egress = world()
    new = launch(ec2, sn)
    ec2.attach_network_interface(NetworkInterfaceId=egress, InstanceId=new, DeviceIndex=1)
    tag(ec2, new, "egress")
    c = clients_with_mock_asg()
    c.ec2 = Mock(wraps=c.ec2)

    assert run(c, cfg(egress), new, FakeTime()) == "CONTINUE"
    c.ec2.detach_network_interface.assert_not_called()
    c.ec2.attach_network_interface.assert_not_called()


def test_heartbeats_are_sent_while_waiting(aws):
    ec2, sn, egress = world()
    new = launch(ec2, sn)
    c = clients_with_mock_asg()

    run(c, cfg(egress), new, FakeTime())
    assert c.asg.record_lifecycle_action_heartbeat.call_count >= 1


def test_terminating_events_are_ignored(monkeypatch):
    fake = Mock()
    monkeypatch.setattr(app, "Clients", lambda: fake)
    assert app.handler({"detail": detail("i-x", "TERMINATING")}, None) == {"status": "ignored"}
    fake.asg.complete_lifecycle_action.assert_not_called()


def test_handler_always_completes_even_on_an_unexpected_error(monkeypatch):
    fake = Mock()
    monkeypatch.setattr(app, "Clients", lambda: fake)
    real_config = app.Config
    monkeypatch.setattr(app, "Config", lambda **kw: real_config(env={"NAT_ASG_NAMES": "asg", "EGRESS_ENI_IDS": "eni-1"}, **kw))
    monkeypatch.setattr(app, "cutover", Mock(side_effect=RuntimeError("boom")))
    assert app.handler({"detail": detail("i-x")}, None) == {"status": "ABANDON"}
    assert fake.asg.complete_lifecycle_action.call_args.kwargs["LifecycleActionResult"] == "ABANDON"


# --------------------------------------------------------------------------- #
# A refresh whose replacements keep failing their cutover
# --------------------------------------------------------------------------- #

import datetime as _dt


def _asg_with(refresh_status, abandons_since_start):
    start = _dt.datetime(2026, 9, 30, 12, 0, tzinfo=_dt.timezone.utc)
    acts = [{"StartTime": start + _dt.timedelta(minutes=10 - i), "StatusCode": "Cancelled",
             "Description": "Launching a new EC2 instance: i-x",
             "StatusMessage": "Lifecycle Action with token t was abandoned"} for i in range(abandons_since_start)]
    acts.append({"StartTime": start - _dt.timedelta(minutes=5), "StatusCode": "Cancelled",
                 "Description": "Launching a new EC2 instance: i-old",
                 "StatusMessage": "Lifecycle Action with token t was abandoned"})
    asg = Mock()
    asg.describe_instance_refreshes.return_value = {"InstanceRefreshes": [
        {"InstanceRefreshId": "r-1", "Status": refresh_status, "StartTime": start}]}
    pager = Mock()
    pager.paginate.return_value = [{"Activities": acts}]
    asg.get_paginator.return_value = pager
    return asg


def _clients(asg):
    c = Mock()
    c.asg = asg
    return c


def test_the_first_abandon_of_a_refresh_allows_another_attempt():
    c = _clients(_asg_with("InProgress", 0))
    assert app.stop_failing_refresh(cfg("eni-1"), c, "asg") is False
    c.asg.cancel_instance_refresh.assert_not_called()


def test_the_second_abandon_cancels_the_refresh():
    c = _clients(_asg_with("InProgress", 1))
    assert app.stop_failing_refresh(cfg("eni-1"), c, "asg") is True
    c.asg.cancel_instance_refresh.assert_called_once_with(AutoScalingGroupName="asg")


def test_a_cancelled_refresh_is_published_to_the_update_topic():
    c = _clients(_asg_with("InProgress", 1))
    conf = cfg("eni-1")
    conf.notify_topic_arn = "arn:aws:sns:ap-southeast-2:1:stack-ami-updates"
    app.stop_failing_refresh(conf, c, "asg")
    kw = c.sns.publish.call_args.kwargs
    assert kw["TopicArn"] == conf.notify_topic_arn
    assert "r-1" in kw["Message"] and "reason=refresh_cancelled" in kw["Message"]
    assert len(kw["Subject"]) <= 100


def test_a_refresh_that_is_allowed_another_attempt_publishes_nothing():
    c = _clients(_asg_with("InProgress", 0))
    conf = cfg("eni-1")
    conf.notify_topic_arn = "arn:aws:sns:ap-southeast-2:1:t"
    app.stop_failing_refresh(conf, c, "asg")
    c.sns.publish.assert_not_called()


def test_a_failed_publish_does_not_undo_the_cancellation():
    c = _clients(_asg_with("InProgress", 1))
    c.sns.publish.side_effect = RuntimeError("throttled")
    conf = cfg("eni-1")
    conf.notify_topic_arn = "arn:aws:sns:ap-southeast-2:1:t"
    assert app.stop_failing_refresh(conf, c, "asg") is True
    c.asg.cancel_instance_refresh.assert_called_once()


def test_no_topic_means_no_publish():
    c = _clients(_asg_with("InProgress", 1))
    app.stop_failing_refresh(cfg("eni-1"), c, "asg")
    c.sns.publish.assert_not_called()


def test_abandons_before_the_refresh_started_do_not_count():
    # One abandon predates the refresh in every fixture; only this refresh's count.
    c = _clients(_asg_with("InProgress", 0))
    app.stop_failing_refresh(cfg("eni-1"), c, "asg")
    c.asg.cancel_instance_refresh.assert_not_called()


def test_no_refresh_in_progress_means_nothing_to_cancel():
    # A health replacement with the old gateway gone must keep trying.
    c = _clients(_asg_with("Successful", 5))
    assert app.stop_failing_refresh(cfg("eni-1"), c, "asg") is False
    c.asg.cancel_instance_refresh.assert_not_called()


def test_handler_checks_the_refresh_only_after_an_abandon(monkeypatch):
    fake = Mock()
    monkeypatch.setattr(app, "Clients", lambda: fake)
    real_config = app.Config
    monkeypatch.setattr(app, "Config", lambda **kw: real_config(env={"NAT_ASG_NAMES": "asg", "EGRESS_ENI_IDS": "eni-1"}, **kw))
    stop = Mock()
    monkeypatch.setattr(app, "stop_failing_refresh", stop)

    monkeypatch.setattr(app, "cutover", Mock())
    app.handler({"detail": detail("i-x")}, None)
    stop.assert_not_called()

    monkeypatch.setattr(app, "cutover", Mock(side_effect=app.CutoverFailed("state_ready_timeout")))
    app.handler({"detail": detail("i-x")}, None)
    stop.assert_called_once()


# --------------------------------------------------------------------------- #
# One function, several NAT-only groups
# --------------------------------------------------------------------------- #

def test_each_group_moves_its_own_egress_interface():
    c = app.Config(env={"NAT_ASG_NAMES": "stack-nat-a, stack-nat-b", "EGRESS_ENI_IDS": "eni-a,eni-b"},
                   asg="stack-nat-b")
    assert c.eni_id == "eni-b"
    assert c.egress_enis == {"stack-nat-a": "eni-a", "stack-nat-b": "eni-b"}


def test_unpaired_lists_are_rejected():
    with pytest.raises(ValueError, match="2 entries but EGRESS_ENI_IDS has 1"):
        app.Config(env={"NAT_ASG_NAMES": "stack-nat-a,stack-nat-b", "EGRESS_ENI_IDS": "eni-a"}, asg="stack-nat-a")


def test_a_launch_in_an_unmapped_group_is_abandoned_without_touching_anything(monkeypatch, caplog):
    fake = Mock()
    monkeypatch.setattr(app, "Clients", lambda: fake)
    real_config = app.Config
    monkeypatch.setattr(app, "Config", lambda **kw: real_config(env={"NAT_ASG_NAMES": "other", "EGRESS_ENI_IDS": "eni-1"}, **kw))
    cutover = Mock()
    monkeypatch.setattr(app, "cutover", cutover)
    monkeypatch.setattr(app, "stop_failing_refresh", Mock())

    assert app.handler({"detail": detail("i-x")}, None) == {"status": "ABANDON"}
    cutover.assert_not_called()
    assert fake.asg.complete_lifecycle_action.call_args.kwargs["LifecycleActionResult"] == "ABANDON"
    assert "reason=unknown_group" in caplog.text


# --------------------------------------------------------------------------- #
# One deadline for the whole cutover
# --------------------------------------------------------------------------- #

def _budget(t, total):
    return app.Budget(total, clock=t.clock)


def _cutover(c, conf, iid, t, budget):
    hook = app.Hook(conf, c, detail(iid), clock=t.clock)
    try:
        app.cutover(conf, c, hook, iid, budget=budget, sleep=t.sleep, clock=t.clock)
        result = "CONTINUE"
    except Exception as e:
        result = f"ABANDON:{e}"
    hook.complete("CONTINUE" if result == "CONTINUE" else "ABANDON")
    return result


def test_the_budget_keeps_a_restore_reserve_back_from_the_forward_steps():
    t = FakeTime()
    b = _budget(t, 900)
    assert b.forward(10_000) == 900 - app.RESTORE_RESERVE_SECONDS
    assert b.restore(10_000) == 900 - app.COMPLETE_MARGIN_SECONDS
    assert b.forward(30) == 30
    t.now = 900 - app.RESTORE_RESERVE_SECONDS + 5
    assert b.forward(10_000) == 0
    assert b.restore(10_000) > 0, "the reserve is still there to restore with"


def test_waiting_for_ready_stops_at_the_forward_deadline_not_the_configured_cap(aws):
    ec2, sn, egress = world()
    new = launch(ec2, sn)
    c = clients_with_mock_asg()
    conf = cfg(egress)
    conf.ready_timeout = 10_000
    t = FakeTime()

    result = _cutover(c, conf, new, t, _budget(t, app.RESTORE_RESERVE_SECONDS + 100))

    assert result == "ABANDON:state_ready_deadline"
    assert t.now <= 110, "the wait ended with the forward window, long before the cap"


def test_a_stalled_attach_is_cut_off_early_enough_to_restore_the_eni(aws):
    # The ENI has left the old instance and the attach to the new one never lands.
    # The attach wait is bounded by the forward window, so the reserve is left for
    # the restore and the ENI is back on the old instance before the deadline.
    ec2, sn, egress = world()
    old = launch(ec2, sn)
    ec2.attach_network_interface(NetworkInterfaceId=egress, InstanceId=old, DeviceIndex=1)
    new = launch(ec2, sn)
    tag(ec2, new, "ready")
    c = clients_with_mock_asg()
    real = c.ec2
    c.ec2 = Mock(wraps=real)

    def attach(**kw):
        if kw["InstanceId"] == new:
            return {}
        return real.attach_network_interface(**kw)

    c.ec2.attach_network_interface.side_effect = attach
    t = FakeTime()
    total = 400
    conf = cfg(egress)

    result = _cutover(c, conf, new, t, _budget(t, total))

    assert result.startswith("ABANDON:attach_"), result
    assert holder(ec2, egress) == old
    assert t.now <= total - app.COMPLETE_MARGIN_SECONDS, "the hook still has its margin to complete in"
    assert completed_with(c) == "ABANDON"


# --------------------------------------------------------------------------- #
# detach(): the previous holder is known before anything waits
# --------------------------------------------------------------------------- #

def test_a_detach_that_never_completes_leaves_the_eni_on_the_old_instance(aws):
    ec2, sn, egress = world()
    old = launch(ec2, sn)
    ec2.attach_network_interface(NetworkInterfaceId=egress, InstanceId=old, DeviceIndex=1)
    new = launch(ec2, sn)
    tag(ec2, new, "ready")
    c = clients_with_mock_asg()
    c.ec2 = Mock(wraps=c.ec2)
    c.ec2.detach_network_interface.side_effect = lambda **kw: {}   # accepted, never done
    t = FakeTime()

    result = _cutover(c, cfg(egress), new, t, _budget(t, 900))

    assert result == "ABANDON:detach_timeout"
    assert holder(ec2, egress) == old
    assert completed_with(c) == "ABANDON"


def test_a_slow_detach_is_undone_by_reattaching_to_the_previous_holder(aws):
    # EC2 did detach the ENI, but the wait never saw it become available. Before
    # the fix `previous` was still None here, restore() returned at once and the
    # ENI stayed in limbo while the old gateway kept serving without it.
    ec2, sn, egress = world()
    old = launch(ec2, sn)
    ec2.attach_network_interface(NetworkInterfaceId=egress, InstanceId=old, DeviceIndex=1)
    new = launch(ec2, sn)
    tag(ec2, new, "ready")
    c = clients_with_mock_asg()
    real = c.ec2
    c.ec2 = Mock(wraps=real)
    stale = {"on": False}

    def detach(**kw):
        real.detach_network_interface(**kw)
        stale["on"] = True   # from here until restore, the API still says in-use
        return {}

    def describe(**kw):
        out = real.describe_network_interfaces(**kw)
        if stale["on"] and kw.get("NetworkInterfaceIds") == [egress]:
            for n in out["NetworkInterfaces"]:
                n["Status"] = "in-use"
        return out

    c.ec2.detach_network_interface.side_effect = detach
    c.ec2.describe_network_interfaces.side_effect = describe
    real_restore = app.restore

    def restore(*a, **kw):
        stale["on"] = False
        return real_restore(*a, **kw)

    t = FakeTime()
    with patch.object(app, "restore", restore):
        result = _cutover(c, cfg(egress), new, t, _budget(t, 900))

    assert result == "ABANDON:detach_timeout"
    assert holder(ec2, egress) == old, "the ENI went back to the instance it came from"
    assert ec2.describe_network_interfaces(NetworkInterfaceIds=[egress])["NetworkInterfaces"][0][
        "Attachment"]["DeviceIndex"] == 1


def test_restore_handles_an_eni_that_is_still_detaching(aws):
    ec2, sn, egress = world()
    old = launch(ec2, sn)
    c = clients_with_mock_asg()
    conf = cfg(egress)
    states = iter(["detaching", "detaching", "available"])
    real_eni = app.eni

    def fake_eni(clients, eni_id):
        e = real_eni(clients, eni_id)
        s = next(states, "available")
        if s == "detaching":
            e["Attachment"] = {"InstanceId": old, "AttachmentId": "eni-attach-1", "Status": "detaching"}
            e["Status"] = "in-use"
        else:
            e.pop("Attachment", None)
            e["Status"] = "available"
        return e

    t = FakeTime()
    hook = app.Hook(conf, c, detail(old), clock=t.clock)
    with patch.object(app, "eni", fake_eni), patch.object(app, "attach") as attach:
        app.restore(conf, c, hook, _budget(t, 900), old, sleep=t.sleep, clock=t.clock)

    attach.assert_called_once()
    assert attach.call_args.args[-1] == old


def test_restore_does_nothing_when_the_eni_never_left(aws):
    ec2, sn, egress = world()
    old = launch(ec2, sn)
    ec2.attach_network_interface(NetworkInterfaceId=egress, InstanceId=old, DeviceIndex=1)
    c = clients_with_mock_asg()
    c.ec2 = Mock(wraps=c.ec2)
    t = FakeTime()

    app.restore(cfg(egress), c, app.Hook(cfg(egress), c, detail(old)), _budget(t, 900), old,
                sleep=t.sleep, clock=t.clock)

    c.ec2.detach_network_interface.assert_not_called()
    c.ec2.attach_network_interface.assert_not_called()


# --------------------------------------------------------------------------- #
# A function that cannot be configured still completes the hook
# --------------------------------------------------------------------------- #

def _no_env(monkeypatch):
    monkeypatch.delenv("NAT_ASG_NAMES", raising=False)
    monkeypatch.delenv("EGRESS_ENI_IDS", raising=False)


def test_a_config_error_abandons_the_launch_and_says_why(monkeypatch, caplog):
    _no_env(monkeypatch)
    asg = Mock()
    monkeypatch.setattr(app.boto3, "client", lambda name, **kw: asg)

    out = app.handler({"detail": detail("i-x")}, None)

    assert out == {"status": "ABANDON"}
    kw = asg.complete_lifecycle_action.call_args.kwargs
    assert kw["LifecycleActionResult"] == "ABANDON" and kw["LifecycleActionToken"] == "tok"
    assert kw["InstanceId"] == "i-x"
    assert "reason=config_error" in caplog.text


def test_a_mismatched_group_list_is_a_config_error_not_a_hung_launch(monkeypatch, caplog):
    monkeypatch.setenv("NAT_ASG_NAMES", "a,b")
    monkeypatch.setenv("EGRESS_ENI_IDS", "eni-1")
    asg = Mock()
    monkeypatch.setattr(app.boto3, "client", lambda name, **kw: asg)

    assert app.handler({"detail": detail("i-x")}, None) == {"status": "ABANDON"}
    assert asg.complete_lifecycle_action.call_args.kwargs["LifecycleActionResult"] == "ABANDON"
    assert "reason=config_error" in caplog.text and "2 entries but EGRESS_ENI_IDS has 1" in caplog.text


def test_an_event_too_thin_to_complete_is_logged_and_left_to_the_hook_timeout(monkeypatch, caplog):
    _no_env(monkeypatch)
    asg = Mock()
    monkeypatch.setattr(app.boto3, "client", lambda name, **kw: asg)
    d = detail("i-x")
    del d["LifecycleActionToken"]

    assert app.handler({"detail": d}, None) == {"status": "error"}
    asg.complete_lifecycle_action.assert_not_called()
    assert "reason=event_incomplete" in caplog.text


def test_the_handler_takes_its_deadline_from_the_lambda_context(monkeypatch):
    fake = Mock()
    monkeypatch.setattr(app, "Clients", lambda: fake)
    real_config = app.Config
    monkeypatch.setattr(app, "Config", lambda **kw: real_config(env={"NAT_ASG_NAMES": "asg", "EGRESS_ENI_IDS": "eni-1"}, **kw))
    seen = {}
    monkeypatch.setattr(app, "cutover", lambda cfg, clients, hook, iid, budget=None, **kw: seen.update(b=budget))
    context = Mock()
    context.get_remaining_time_in_millis.return_value = 700_000

    app.handler({"detail": detail("i-x")}, context)

    b = seen["b"]
    now = app.time.monotonic()
    assert 700 - app.RESTORE_RESERVE_SECONDS - 5 <= b.forward_end - now <= 700 - app.RESTORE_RESERVE_SECONDS
