#!/usr/bin/env bash
set -euo pipefail
root=$(cd "$(dirname "$0")" && pwd)
image=${1:?usage: build-predictor.sh IMAGE_TAG [OCI_ARCHIVE]}
archive=${2:-}

options=(--platform linux/amd64 --tag "$image" --file "$root/Dockerfile.predictor")
if [[ -n "$archive" ]]; then
  work=$(mktemp -d "$(dirname "$archive")/.predictor-oci.XXXXXX")
  trap 'rm -rf "$work"' EXIT
  docker buildx build "${options[@]}" --provenance=false --sbom=false \
    --output "type=oci,dest=$work/image.tar,name=$image" "$root"
  mv "$work/image.tar" "$archive"
else
  docker buildx build "${options[@]}" --load "$root"
fi
