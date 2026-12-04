"""Platform backends. get_platform() picks one by sys.platform."""

import sys

from .base import Platform, PlatformNotSupported

__all__ = ["Platform", "PlatformNotSupported", "get_platform"]


class _UnknownPlatform(Platform):
    name = "unknown"
    implemented = False
    phase2_plan = ("No backend exists for this operating system. The web layer can still be "
                   "reached through CDP (Chromium family) or Marionette (Firefox, Zen).")


def get_platform(sys_platform=None):
    """Return the backend instance for sys_platform (default sys.platform).
    Imports lazily so a Windows or Linux run never loads the macOS code."""
    plat = sys_platform if sys_platform is not None else sys.platform
    if plat == "darwin":
        from .macos import MacOSPlatform
        return MacOSPlatform()
    if plat in ("win32", "cygwin"):
        from .windows import WindowsPlatform
        return WindowsPlatform()
    if plat.startswith("linux"):
        from .linux import LinuxPlatform
        return LinuxPlatform()
    return _UnknownPlatform()
