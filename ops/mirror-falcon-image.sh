#!/usr/bin/env bash
# Copy the CrowdStrike falcon-container sensor from CMS Artifactory into our ECR mirror.
#
#   ./ops/mirror-falcon-image.sh <tag> [env]
#   ./ops/mirror-falcon-image.sh 8.13.0-8303 test      # test account
#   ./ops/mirror-falcon-image.sh 8.13.0-8303 prod      # prod account (sandbox uses this one too)
#
# Needs creds for the target account and `docker login artifactory.cloud.cms.gov` first.
# arm64 only since that's all we run. Re-pushing an existing tag fails on purpose (IMMUTABLE repo).
set -euo pipefail

TAG="${1:?usage: $0 <tag> [test|prod]}"
ENV="${2:-test}"
case "$ENV" in test|prod) ;; *) echo "env must be test or prod (sandbox shares prod's repo)" >&2; exit 1 ;; esac

SRC="artifactory.cloud.cms.gov/crowdstrike-remote/falcon-container/release/falcon-container:${TAG}"
REGION="${AWS_REGION:-us-east-1}"
ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
REPO="bb-${ENV}-crowdstrike-falcon"
DST="${ACCOUNT}.dkr.ecr.${REGION}.amazonaws.com/${REPO}:${TAG}"

echo "account ${ACCOUNT}, copying ${SRC} -> ${DST}"
read -r -p "ok? [y/N] " ok; [[ "$ok" == y* ]] || exit 1

docker pull --platform linux/arm64 "$SRC"

# init copies these, no point pushing an image without them
docker run --rm --platform linux/arm64 --entrypoint /bin/bash "$SRC" -c \
  'test -f /entrypoint-ecs.sh && test -e /lib/ld-linux-aarch64.so.1' \
  || { echo "image is missing /entrypoint-ecs.sh or the aarch64 loader, stopping" >&2; exit 1; }

aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "${ACCOUNT}.dkr.ecr.${REGION}.amazonaws.com"
docker tag "$SRC" "$DST"
docker push "$DST"

aws ecr describe-images --repository-name "$REPO" --image-ids imageTag="$TAG" \
  --query 'imageDetails[0].{digest:imageDigest,pushed:imagePushedAt,size:imageSizeInBytes}' --output table
echo "done. set crowdstrike_falcon_image_tag = \"${TAG}\" if it's not the default."
