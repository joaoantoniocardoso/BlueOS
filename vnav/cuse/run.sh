#!/bin/bash
# Runs the whole spike inside one privileged container. Needs docker. Never touches host /dev/i2c-* or /dev/spidev*.
set -eu
DIR=$(cd "$(dirname "$0")" && pwd)
NAME=vnav-cuse-spike-$$
trap 'docker rm -f $NAME >/dev/null 2>&1 || true' EXIT
docker run --rm --privileged --name $NAME -v "$DIR":/spike ubuntu:24.04 bash /spike/inside.sh
