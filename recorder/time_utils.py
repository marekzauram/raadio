"""Optional explicit timezone for hosts whose system timezone cannot be changed."""

import os
from zoneinfo import ZoneInfo


def local_timezone():
    name = os.environ.get("RAADIO_TIMEZONE")
    return ZoneInfo(name) if name else None
