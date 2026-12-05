#!/usr/bin/env bash
# Builds, packages and publishes this app to the AWS Serverless Application
# Repository. Run by buildspec-publish.yml.
#
# Idempotent on the SemanticVersion in template.yaml. Whether that version is
# already published is decided up front by asking the application, never by
# reading `sam publish`'s error text: a published version is skipped, an
# unpublished one is published, and any failure of either step fails the script.
# Bump SemanticVersion to cut a release.
#
# Env: SAM_PACKAGE_BUCKET (SAR-readable bucket), APP_NAME, MAKE_PUBLIC
# (true|false), AWS_REGION.
set -euo pipefail

# The Serverless Application Repository API throttles readily.
export AWS_RETRY_MODE=adaptive AWS_MAX_ATTEMPTS=10

: "${SAM_PACKAGE_BUCKET:?}" "${APP_NAME:?}" "${AWS_REGION:?}"
cd "$(dirname "$0")/.."

# The ApplicationId is derived, not looked up: ListApplications is throttled
# hard enough to fail a publish.
account=$(aws sts get-caller-identity --query Account --output text)
app_id="arn:aws:serverlessrepo:${AWS_REGION}:${account}:applications/${APP_NAME}"

version=$(awk '$1 == "SemanticVersion:" { print $2; exit }' template.yaml)
[ -n "$version" ] || { echo "no SemanticVersion in template.yaml" >&2; exit 1; }

# 0 = published, 1 = not published (the application or this version is not
# there). Anything else (throttling, access denied, an outage) is neither and
# stops the script rather than guessing.
published() {
  local out status=0
  out=$(aws serverlessrepo get-application --application-id "$app_id" \
    --semantic-version "$version" --region "$AWS_REGION" 2>&1) || status=$?
  if [ "$status" -eq 0 ]; then
    return 0
  fi
  if grep -q '(NotFoundException)' <<<"$out"; then
    return 1
  fi
  echo "$out" >&2
  echo "could not tell whether ${APP_NAME} ${version} is published (aws exited ${status})" >&2
  exit 1
}

cfn-lint template.yaml

if published; then
  echo "${APP_NAME} ${version} is already published; not publishing again."
else
  sam build
  sam package --s3-bucket "$SAM_PACKAGE_BUCKET" --output-template-file packaged.yaml
  sam publish --template packaged.yaml --region "$AWS_REGION"
  echo "Published ${APP_NAME} ${version}."
fi

if [ "${MAKE_PUBLIC:-false}" = "true" ]; then
  aws serverlessrepo put-application-policy \
    --application-id "$app_id" \
    --statements Principals='*',Actions='Deploy'
  echo "Granted public Deploy on $app_id"
fi
