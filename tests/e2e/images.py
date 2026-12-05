import os

CORE = os.environ.get("E2E_CORE_IMAGE", "bluerobotics/blueos-core:master")
# linux/arm/v7 runs the 32-bit userland of the core image on a 64-bit kernel, like BlueOS on a 32-bit Raspberry Pi OS
CORE_PLATFORM = os.environ.get("E2E_CORE_PLATFORM", "")
BOOTSTRAP = os.environ.get("E2E_BOOTSTRAP_IMAGE", "bluerobotics/blueos-bootstrap:master")
