#!/usr/bin/env bash
# Starts BlueOS bootstrap and core (master, arm64) in docker on this host, with the virtual Navigator binds.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")" && pwd)
CORE=${CORE_IMAGE:-bluerobotics/blueos-core:master}
BOOTSTRAP=${BOOTSTRAP_IMAGE:-bluerobotics/blueos-bootstrap:master}
CONFIG_DIR=/root/.config/blueos
mkdir -p $CONFIG_DIR/bootstrap /var/logs/blueos
docker pull -q "$CORE" >/dev/null & docker pull -q "$BOOTSTRAP" >/dev/null & wait
jq --arg image "${CORE%:*}" --arg tag "${CORE##*:}" '
  .core.image = $image | .core.tag = $tag
  | .core.binds["/var/lib/vnav/cpuinfo"] = {bind: "/proc/cpuinfo", mode: "ro"}
  | .core.binds["/run/vnav-dt"] = {bind: "/run/vnav-dt", mode: "ro"}
  | .core.environment = ["BLUEOS_DISABLE_PATCHES=navigator,dwc2,i2c4"]' \
  "$ROOT/startup.json.default" > $CONFIG_DIR/bootstrap/startup.json
docker run -d -t --restart unless-stopped --name blueos-bootstrap --net=host \
    -v $CONFIG_DIR/bootstrap:/root/.config/bootstrap \
    -v /var/run/docker.sock:/var/run/docker.sock -v /var/logs/blueos:/var/logs/blueos \
    -e BLUEOS_CONFIG_PATH=$CONFIG_DIR "$BOOTSTRAP"
