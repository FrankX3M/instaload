"""Keep default bot tests independent of the optional worker dependencies."""

import importlib.util
import sys
from pathlib import Path

worker = Path(__file__).resolve().parent
if (
    sys.platform != "linux"
    or sys.version_info < (3, 11)
    or any(
        importlib.util.find_spec(m) is None
        for m in ("dotenv", "requests", "yt_dlp", "instaloader")
    )
):
    collect_ignore = ["tests", "integration"]
else:
    sys.path[:0] = [str(worker), str(worker / "tests")]
