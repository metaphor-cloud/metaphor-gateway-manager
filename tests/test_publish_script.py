"""scripts/publish.sh decides whether to publish by asking the application, not by
reading sam's error text. aws, sam and cfn-lint are stubs that log their calls."""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "publish.sh"

AWS = """#!/usr/bin/env bash
echo "aws $*" >> "$LOG"
case "$1 $2" in
  "sts get-caller-identity") echo 123456789012 ;;
  "serverlessrepo get-application")
    case "$GET" in
      found) echo '{}' ;;
      missing) echo "An error occurred (NotFoundException) when calling the GetApplication operation: x" >&2; exit 254 ;;
      other) echo "An error occurred (TooManyRequestsException) when calling the GetApplication operation" >&2; exit 254 ;;
    esac ;;
esac
"""

TOOL = """#!/usr/bin/env bash
echo "$(basename "$0") $*" >> "$LOG"
if [ "$(basename "$0") $1" = "sam publish" ] && [ -n "${PUBLISH_FAILS:-}" ]; then
  echo "$PUBLISH_FAILS" >&2
  exit 1
fi
"""


def run(tmp_path, get, make_public="false", publish_fails=""):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in (("aws", AWS), ("sam", TOOL), ("cfn-lint", TOOL)):
        f = bin_dir / name
        f.write_text(body)
        f.chmod(0o755)
    log = tmp_path / "log"
    log.write_text("")
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", LOG=str(log), GET=get,
               SAM_PACKAGE_BUCKET="b", APP_NAME="app", AWS_REGION="us-east-1", MAKE_PUBLIC=make_public,
               PUBLISH_FAILS=publish_fails)
    r = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)
    return r, log.read_text().splitlines()


def test_a_published_version_is_skipped(tmp_path):
    r, calls = run(tmp_path, "found")
    assert r.returncode == 0 and "already published" in r.stdout
    assert not any(c.startswith(("sam build", "sam package", "sam publish")) for c in calls)


def test_an_unpublished_version_is_published(tmp_path):
    r, calls = run(tmp_path, "missing")
    assert r.returncode == 0
    assert [c.split()[1] for c in calls if c.startswith("sam ")] == ["build", "package", "publish"]


def test_any_publish_failure_fails_the_script_even_if_it_says_exists(tmp_path):
    r, _ = run(tmp_path, "missing", publish_fails="Version 0.4.0 already exists")
    assert r.returncode == 1


def test_not_being_able_to_tell_stops_the_script_before_publishing(tmp_path):
    r, calls = run(tmp_path, "other")
    assert r.returncode == 1 and "could not tell" in r.stderr
    assert not any(c.startswith("sam publish") for c in calls)


def test_the_public_grant_runs_whether_or_not_it_published(tmp_path):
    for get in ("found", "missing"):
        r, calls = run(tmp_path, get, make_public="true")
        assert r.returncode == 0
        assert any(c.startswith("aws serverlessrepo put-application-policy") for c in calls)
