#!/usr/bin/env python3
"""
Where things live on this host. Nothing in the dashboard may assume one
distribution's layout: tools are looked up on PATH (plus the sbin
directories a service's PATH can lack), and the application's own files are
found relative to this module, wherever it was installed.
"""

import os
import re
import shutil

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("CLABD_DATA_DIR", "/var/lib/clab-dashboard")

_EXTRA = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def find(*names):
    """Absolute path of the first of names found; the bare first name when
    none is (the call then fails with a clear 'not found' when used)."""
    path = os.environ.get("PATH", "") + ":" + _EXTRA
    for n in names:
        p = shutil.which(n, path=path)
        if p:
            return p
    return names[0]


# Every XRd Control Plane container uses about 4000 inotify instances of the
# host's one pool. Common defaults (128, 8192) run out after two or three
# nodes and the rest exit at boot, so the pool is raised before a deploy.
INOTIFY = "/proc/sys/fs/inotify/"
INOTIFY_MIN = {"max_user_instances": 64000, "max_user_watches": 64000}


def raise_inotify(topo_path, log):
    """Make room for XRd containers when this topology has any. Only ever raises."""
    try:
        with open(topo_path) as fh:
            if not re.search(r"\b(cisco_)?xrd\b", fh.read()):
                return
    except OSError:
        return
    for key, want in INOTIFY_MIN.items():
        try:
            with open(INOTIFY + key) as fh:
                have = int(fh.read())
            if have < want:
                with open(INOTIFY + key, "w") as fh:
                    fh.write(str(want))
                log("host: fs.inotify.%s raised from %d to %d for XRd (until the next reboot)"
                    % (key, have, want))
        except (OSError, ValueError) as exc:
            log("WARNING: could not raise fs.inotify.%s to %d (%s) - XRd nodes may exit at boot"
                % (key, want, exc))
