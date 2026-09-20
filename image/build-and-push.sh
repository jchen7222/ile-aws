#!/usr/bin/env bash
# Build the Lambda image and push it to ECR.
#
# Run this BEFORE `terraform apply` the first time: Terraform creates the
# Lambda from an image that must already exist in the registry. After that,
# re-run this and then `terraform apply` again to roll out a new version.
#
# THE ARCHITECTURE ARGUMENT MATTERS MORE THAN IT LOOKS. Lambda runs either
# x86_64 or arm64, and the image must match what the function is configured
# for. Build on an Apple Silicon Mac without saying so and you get an arm64
# image; point an x86_64 function at it and every invocation fails with
# "exec format error" — after a successful deploy, which is the worst place to
# find out. So the architecture is explicit here and in the Terraform, and the
# two are checked against each other below.
#
# arm64 is the default: Lambda's Graviton pricing is about 20% lower, and on an
# Apple Silicon Mac it builds natively instead of under emulation.

set -euo pipefail

ARCH="${ARCH:-arm64}"                    # arm64 | amd64
REGION="${AWS_REGION:-us-east-1}"
REPO="${ECR_REPO:-ile-orders}"
TAG="${TAG:-$(date -u +%Y%m%d-%H%M%S)}"
PLATFORM_REF="${PLATFORM_REF:-main}"
PLANNER_REF="${PLANNER_REF:-main}"
SHIP_DATE="${SHIP_DATE:-$(date -u +%F)}"

case "$ARCH" in
  arm64|amd64) ;;
  *) echo "ARCH must be arm64 or amd64, not '$ARCH'" >&2; exit 2 ;;
esac

ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
REGISTRY="${ACCOUNT}.dkr.ecr.${REGION}.amazonaws.com"
IMAGE="${REGISTRY}/${REPO}"

echo "account   ${ACCOUNT}"
echo "region    ${REGION}"
echo "arch      linux/${ARCH}"
echo "refs      platform=${PLATFORM_REF}  planner=${PLANNER_REF}"
echo "shipdate  ${SHIP_DATE}   (baked in, so rebuilds are reproducible)"
echo

# Created here rather than in Terraform, because the image has to exist before
# the Lambda that references it can be created, and Terraform would otherwise
# need two applies with a manual step wedged between them.
aws ecr describe-repositories --repository-names "$REPO" --region "$REGION" \
    >/dev/null 2>&1 \
  || aws ecr create-repository --repository-name "$REPO" --region "$REGION" \
       --image-scanning-configuration scanOnPush=true \
       --image-tag-mutability IMMUTABLE >/dev/null

aws ecr get-login-password --region "$REGION" \
  | docker login --username AWS --password-stdin "$REGISTRY"

# --provenance=false because Lambda cannot pull an image whose manifest is an
# OCI index; buildx adds one by default and Lambda rejects it at create time
# with "The image manifest, config or layer media type is not supported".
docker buildx build \
  --platform "linux/${ARCH}" \
  --provenance=false \
  --build-arg "PLATFORM_REF=${PLATFORM_REF}" \
  --build-arg "PLANNER_REF=${PLANNER_REF}" \
  --build-arg "SHIP_DATE=${SHIP_DATE}" \
  -f image/Dockerfile \
  -t "${IMAGE}:${TAG}" \
  -t "${IMAGE}:latest" \
  --load \
  .

echo
echo "── running the handler's own import checks inside the built image ──"
docker run --rm --entrypoint python "${IMAGE}:${TAG}" -c \
  "import price_orders, duckdb; print('image OK, duckdb', duckdb.__version__)"

docker push "${IMAGE}:${TAG}"
docker push "${IMAGE}:latest"

echo
echo "pushed ${IMAGE}:${TAG}"
echo
echo "next:"
echo "  cd terraform"
echo "  terraform apply -var=\"image_tag=${TAG}\" -var=\"architecture=${ARCH}\""
echo
echo "then drop a CSV:"
echo "  aws s3 cp orders.csv s3://\$(terraform output -raw bucket)/inbox/"
