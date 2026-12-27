"""Restrict a single Linux download process, never the main worker."""

import resource
import runpy
import sys

if __name__ == "__main__":
    limit = int(sys.argv.pop(1))
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    for existing in (soft, hard):
        if existing != resource.RLIM_INFINITY:
            limit = min(limit, existing)
    resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
    runpy.run_module("yt_dlp", run_name="__main__", alter_sys=True)
