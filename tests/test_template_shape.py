"""Shape of template.yaml: what the functions' timeouts, IAM and log groups must
keep holding. Behaviour is tested against the modules; these catch the wiring
around them, which no module test can see."""

import re
from pathlib import Path

import pytest
import yaml

import ami_updater
import eip_cleanup
import gossip_secret
import nat_cutover
import network_details

TEMPLATE = Path(__file__).resolve().parent.parent / "template.yaml"


class Loader(yaml.SafeLoader):
    """CloudFormation tags load as plain data; the tests read structure, not values."""


def _tag(loader, suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return {suffix: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {suffix: loader.construct_sequence(node, deep=True)}
    return {suffix: loader.construct_mapping(node, deep=True)}


Loader.add_multi_constructor("!", _tag)


@pytest.fixture(scope="module")
def template():
    return yaml.load(TEMPLATE.read_text(), Loader=Loader)


def functions(template):
    return {k: v for k, v in template["Resources"].items() if v["Type"] == "AWS::Serverless::Function"}


def statements(function):
    for p in function["Properties"].get("Policies", []):
        stmts = p["Statement"] if "Statement" in p else []
        for s in stmts:
            if isinstance(s, dict) and "Effect" in s:
                yield s


def actions(stmt):
    a = stmt["Action"]
    return [a] if isinstance(a, str) else a


# --- the cutover's time ------------------------------------------------------

def test_the_cutover_timeout_is_the_budget_the_code_divides(template):
    timeout = template["Resources"]["NatCutoverFunction"]["Properties"]["Timeout"]
    assert nat_cutover.DEFAULT_TOTAL_SECONDS == timeout


def test_the_forward_window_covers_a_healthy_boot(template):
    timeout = template["Resources"]["NatCutoverFunction"]["Properties"]["Timeout"]
    forward = timeout - nat_cutover.RESTORE_RESERVE_SECONDS
    ready = nat_cutover.Config(env={"NAT_ASG_NAMES": "a", "EGRESS_ENI_IDS": "e"}, asg="a").ready_timeout
    assert forward >= ready, "the ready wait would be cut short by the reserve from the first second"


def test_the_documented_launch_hook_outlives_the_function_and_its_heartbeats(template):
    timeout = template["Resources"]["NatCutoverFunction"]["Properties"]["Timeout"]
    doc = template["Parameters"]["NatAsgNames"]["Description"] + TEMPLATE.parent.joinpath("README.md").read_text()
    hook = [int(n) for n in re.findall(r"HeartbeatTimeout:? (\d+)", doc)]
    assert hook, "the launch hook's HeartbeatTimeout is documented"
    assert all(h >= timeout for h in hook), "the hook must not time out while the function still works"
    cfg = nat_cutover.Config(env={"NAT_ASG_NAMES": "a", "EGRESS_ENI_IDS": "e"}, asg="a")
    assert cfg.heartbeat_seconds * 2 <= min(hook), "at least one heartbeat is missable"


def test_the_restore_reserve_covers_a_detach_an_attach_and_the_hook(template):
    assert nat_cutover.RESTORE_RESERVE_SECONDS >= (
        nat_cutover.DETACH_TIMEOUT_SECONDS + nat_cutover.ATTACH_TIMEOUT_SECONDS + nat_cutover.COMPLETE_MARGIN_SECONDS)


@pytest.mark.parametrize("name,module", [
    ("GossipSecretFunction", gossip_secret),
    ("NetworkDetailsFunction", network_details),
    ("EipCleanupFunction", eip_cleanup),
    ("AmiUpdaterFunction", ami_updater),
])
def test_a_custom_resource_function_outlives_its_slowest_failed_response(template, name, module):
    worst = module.SEND_ATTEMPTS * module.SEND_TIMEOUT_SECONDS + sum(
        module.SEND_BACKOFF_SECONDS * a for a in range(1, module.SEND_ATTEMPTS))
    assert template["Resources"][name]["Properties"]["Timeout"] >= worst + 30


# --- IAM ---------------------------------------------------------------------

# Resource '*' without a condition is for reads, and for these two, whose targets
# are the caller's own untagged Elastic IPs.
UNSCOPED_WRITES = {"ec2:AssociateAddress", "ec2:DisassociateAddress"}


def test_only_reads_and_the_named_exceptions_are_granted_on_every_resource(template):
    for fname, f in functions(template).items():
        for s in statements(f):
            if s["Resource"] != "*" or "Condition" in s:
                continue
            for a in actions(s):
                service, name = a.split(":")
                assert name.startswith(("Describe", "Get", "List")) or a in UNSCOPED_WRITES, \
                    f"{fname}: {a} is granted on '*'"


def test_no_statement_grants_a_whole_service(template):
    for fname, f in functions(template).items():
        for s in statements(f):
            assert not any(a.endswith(":*") or a == "*" for a in actions(s)), fname


def test_the_eip_manager_scopes_what_it_destroys_by_the_stack_tag(template):
    destructive = {"ec2:DeleteNetworkInterface", "ec2:ReleaseAddress"}
    seen = set()
    for s in statements(template["Resources"]["EipManagerFunction"]):
        hit = destructive & set(actions(s))
        if hit:
            seen |= hit
            assert "ec2:ResourceTag/metaphor:stack-name" in s["Condition"]["StringEquals"]
    assert seen == destructive


def test_the_eip_cleanup_scopes_what_it_destroys_by_the_stack_tag(template):
    seen = set()
    for s in statements(template["Resources"]["EipCleanupFunction"]):
        for a in actions(s):
            if a in ("ec2:ReleaseAddress", "ec2:DeleteNetworkInterface"):
                seen.add(a)
                assert "ec2:ResourceTag/metaphor:stack-name" in s["Condition"]["StringEquals"]
    assert seen == {"ec2:ReleaseAddress", "ec2:DeleteNetworkInterface"}


def test_the_gossip_secret_may_touch_only_the_one_parameter(template):
    (s,) = list(statements(template["Resources"]["GossipSecretFunction"]))
    assert s["Resource"]["Sub"].endswith("parameter/flow/${GatewayStackName}/gossip-hmac")


def test_the_ami_updater_reads_one_marketplace_product_only(template):
    reads = [s for s in statements(template["Resources"]["AmiUpdaterFunction"])
             if "ssm:GetParametersByPath" in actions(s)]
    assert len(reads) == 1
    resource = reads[0]["Resource"]["Sub"]
    assert resource.endswith("parameter/aws/service/marketplace/prod-34beghzp66pd4*")


def test_every_arn_names_a_partition_that_is_not_hard_coded_where_cloudformation_allows(template):
    # A list parameter can only become ARNs through Fn::Join, whose delimiter is a
    # literal. Those few statements keep arn:aws and region/account wildcards,
    # pinned by the interface IDs and group names; nothing else may.
    text = TEMPLATE.read_text()
    literal = re.findall(r"arn:aws:[a-z0-9-]+:\*:\*:", text)
    assert len(literal) == 6, "a new region/account wildcard ARN needs a reason"


# --- logs --------------------------------------------------------------------

def test_every_function_logs_to_a_group_with_fourteen_days_retention(template):
    for name, f in functions(template).items():
        dep = f["DependsOn"]
        group = template["Resources"][dep]
        assert group["Type"] == "AWS::Logs::LogGroup", name
        assert group["Properties"]["RetentionInDays"] == 14, name


def pipeline_template():
    return yaml.load((TEMPLATE.parent / "cfn" / "pipeline.yml").read_text(), Loader=Loader)


def test_the_pipeline_trigger_stays_within_codepipelines_eight_patterns():
    # CodePipeline rejects a trigger with more than 8 file path patterns, and
    # CloudFormation only finds out at update time, when it rolls back.
    triggers = pipeline_template()["Resources"]["Pipeline"]["Properties"]["Triggers"]
    for trigger in triggers:
        for push in trigger["GitConfiguration"]["Push"]:
            assert len(push["FilePaths"]["Includes"]) <= 8


def test_the_pipeline_rules_use_only_rule_functions():
    # A Rules block may use the rule-specific intrinsics only. Fn::Join there
    # is refused when the change set is created.
    text = (TEMPLATE.parent / "cfn" / "pipeline.yml").read_text()
    rules = text[text.index("\nRules:"):text.index("\nConditions:")]
    assert "!Join" not in rules and "Fn::Join" not in rules and "!Sub" not in rules
