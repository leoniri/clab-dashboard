#!/usr/bin/env python3
"""
Vendor router images -> containerlab images.

Vendors ship virtual routers as disk images or installer ISOs, not as
containers. containerlab runs them through vrnetlab: a container that boots
the VM with QEMU. This module turns an uploaded vendor file into such an image:

  installer ISO  (IOS-XE: c8000v, csr1000v)
      boot the ISO headless in QEMU with an empty disk attached as IDE (vrnetlab
      attaches its disk as IDE, the install must match); the installer writes
      IOS-XE to the disk and reboots; "Press RETURN to get started" on the
      serial console means the disk is ready; stop QEMU; compact the disk
  qcow2 disk image
      used as is
  then
      vrnetlab `make docker-build` in a private copy of the vrnetlab tree
      (never in the user's checkout), with an explicit tag so an existing
      image is only replaced when asked to

Cisco IOS XRd is the exception: it is a container image, shipped as a .tgz that
wraps the real `docker save` archive together with Cisco's signature:

  XRd .tgz (as downloaded, or the .dockerv1.tgz from inside it)
      check Cisco's signature, then
      control plane: docker load - containerlab runs it as it is (kind cisco_xrd)
      vRouter: its data ports are PCI-only, so vrnetlab puts the container in a
      small VM (kind cisco_xrd_vrouter)

Platform and version come from the file itself where possible (the IOS-XE ISO
carries <platform>-mono-universalk9.<version>.SPA.pkg), else from the name.
"""

import hashlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import tarfile
import time
import urllib.request
import sysbin

DOCKER = sysbin.find("docker")
QEMU = sysbin.find("qemu-system-x86_64")
QEMU_IMG = sysbin.find("qemu-img")
ISOINFO = sysbin.find("isoinfo")
RSYNC = sysbin.find("rsync")
MAKE = sysbin.find("make")
OPENSSL = sysbin.find("openssl")

BUILD_DIR = "/var/lib/clab-dashboard/builds"
# The vrnetlab tree used to package VM images: CLABD_VRNETLAB, else a checkout
# already on the host, else one cloned into the data directory on first use.
VRNETLAB_URL = "https://github.com/srl-labs/vrnetlab.git"
VRNETLAB_CANDIDATES = [os.environ.get("CLABD_VRNETLAB", ""),
                       os.path.join(sysbin.DATA_DIR, "vrnetlab"), "/opt/vrnetlab",
                       "/root/vrnetlab"]


def vrnetlab_src(log=None):
    for d in VRNETLAB_CANDIDATES:
        if d and os.path.isdir(os.path.join(d, "cisco")) and os.path.isdir(os.path.join(d, "common")):
            return d
    dest = os.path.join(sysbin.DATA_DIR, "vrnetlab")
    if log:
        log("  no vrnetlab checkout on this host - cloning %s" % VRNETLAB_URL)
    _stream([sysbin.find("git"), "clone", "--depth", "1", VRNETLAB_URL, dest], log or (lambda x: None))
    return dest
INSTALL_TIMEOUT = 40 * 60
TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+-]{0,160}\.(iso|qcow2|tgz|tar\.gz|tar)$", re.I)
VER = r"(\d+\.\d+\.\d+[a-z]?)"
# a version in a file name: not glued to a word before it (universalk9.17.12.05b
# must give 17.12.05b, not 9.17.12)
NVER = r"(?<![0-9A-Za-z])(\d+\.\d+\.\d+[a-z]?)(?![0-9])"

PLATFORMS = {
    "c8000v": {
        "label": "Cisco Catalyst 8000V (IOS-XE)", "kind": "cisco_c8000v",
        "dir": "cisco/c8000v", "repo": "vrnetlab/cisco_c8000v",
        "iso": re.compile(r"^/c8000v-mono-universalk9\.%s\.SPA\.pkg$" % VER),
        "name": re.compile(r"c8000v.*?%s" % NVER, re.I),
        "qcow2": "c8000v-universalk9.{v}.qcow2", "make": ["MODE=autonomous"],
        "inputs": ("iso", "qcow2"), "verified": "iso",
    },
    "csr1000v": {
        "label": "Cisco CSR 1000v (IOS-XE)", "kind": "cisco_csr1000v",
        "dir": "cisco/csr1000v", "repo": "vrnetlab/cisco_csr1000v",
        "iso": re.compile(r"^/csr1000v-mono-universalk9\.%s\.SPA\.pkg$" % VER),
        "name": re.compile(r"csr1000v.*?%s" % NVER, re.I),
        "qcow2": "csr1000v-universalk9.{v}.qcow2", "make": [],
        "inputs": ("iso", "qcow2"), "verified": None,
    },
    "n9kv": {
        "label": "Cisco Nexus 9000v (NX-OS)", "kind": "cisco_n9kv",
        "dir": "cisco/n9kv", "repo": "vrnetlab/cisco_n9kv",
        "iso": None, "name": re.compile(r"n9kv-(.+?)\.qcow2$", re.I),
        # Cisco's own download names -> vrnetlab's n9kv-<model>-<version> tag
        "names": [
            (re.compile(r"^nexus(9\d{3})v(?:64)?[.-](\d+\.\d+\.\d+(?:\.[A-Za-z0-9]+)*)\.qcow2$", re.I),
             lambda m: "%s-%s" % (m.group(1), m.group(2))),
            (re.compile(r"^nxosv(?:-final)?[.-](\d+\.\d+\.\d+(?:\.[A-Za-z0-9]+)*)\.qcow2$", re.I),
             lambda m: m.group(1)),
        ],
        "qcow2": "n9kv-{v}.qcow2", "make": [], "inputs": ("qcow2",), "verified": "qcow2",
    },
    "xrv9k": {
        "label": "Cisco IOS XRv 9000 (IOS-XR)", "kind": "cisco_xrv9k",
        "dir": "cisco/xrv9k", "repo": "vrnetlab/cisco_xrv9k",
        "iso": None, "name": re.compile(r"xrv9k.*?(?<![0-9A-Za-z])(\d+\.\d+\.\d+)(?![0-9])", re.I),
        "qcow2": "xrv9k-fullk9-x-{v}.qcow2", "make": [], "inputs": ("qcow2",), "verified": None,
    },
    "xrd-vrouter": {
        "label": "Cisco IOS XRd vRouter (IOS-XR)", "kind": "cisco_xrd_vrouter",
        "dir": "cisco/xrd-vrouter", "repo": "vrnetlab/cisco_xrd-vrouter",
        "iso": None, "name": re.compile(r"xrd-vrouter.*?%s" % NVER, re.I),
        "container": "xrd-vrouter", "inputs": ("tgz", "tar"), "verified": "tgz",
    },
    "xrd-control-plane": {
        "label": "Cisco IOS XRd Control Plane (IOS-XR)", "kind": "cisco_xrd",
        "dir": None, "repo": "ios-xr/xrd-control-plane",
        "iso": None, "name": re.compile(r"xrd-control-plane.*?%s" % NVER, re.I),
        "container": "xrd-control-plane", "inputs": ("tgz", "tar"), "verified": "tgz",
    },
}


def file_type(name):
    """The upload type of a file name; .tar.gz and .tgz are the same thing."""
    name = name.lower()
    return "tgz" if name.endswith(".tar.gz") else name.rsplit(".", 1)[-1]


def is_container(name):
    return file_type(name) in ("tgz", "tar")


def space_needed(name, size):
    """Free disk (bytes) a build of this upload needs at its peak."""
    if not is_container(name):
        # upload + a 16 GB sparse install disk that fills to a few GB + the
        # compacted copy + the docker image layers, and headroom for labs
        return size * 3 + 12 * 1024**3
    if guess(name)[0] == "xrd-control-plane":
        return size * 10 + 4 * 1024**3        # unpacked archive + the loaded image
    return size * 10 + 20 * 1024**3           # + the VM disk, twice, and its image layer


class VendorError(Exception):
    pass


def platforms():
    out = []
    for key, p in PLATFORMS.items():
        out.append({"id": key, "label": p["label"], "kind": p["kind"], "repo": p["repo"],
                    "inputs": list(p["inputs"]), "verified": p["verified"]})
    return out


def _run(cmd, timeout=120):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    except Exception as exc:                              # noqa: BLE001
        return 1, "", str(exc)


def guess(name):
    """(platform, version) from a file name alone - a hint before uploading."""
    ext = file_type(name)
    for key, p in PLATFORMS.items():
        for rx, fmt in p.get("names", []):
            m = rx.match(name)
            if m and ext in p["inputs"]:
                return key, fmt(m)
    for key, p in PLATFORMS.items():
        m = p["name"].search(name)
        if m and ext in p["inputs"]:
            return key, m.group(1)
    for key, p in PLATFORMS.items():
        if p["name"].search(name):
            return key, None
    return None, None


def detect(path, platform=None, version=None):
    """(platform, version, how) from the file's content, falling back to its name,
    then to what the user picked (qcow2 only - an ISO is always read)."""
    name = os.path.basename(path)
    ext = file_type(name)
    if ext == "iso":
        rc, out, err = _run([ISOINFO, "-R", "-f", "-i", path], timeout=120)
        if rc != 0:
            raise VendorError("not a readable ISO image: %s" % (err.strip() or "isoinfo failed"))
        for key, p in PLATFORMS.items():
            if not p["iso"]:
                continue
            for line in out.splitlines():
                m = p["iso"].match(line.strip())
                if m:
                    return key, m.group(1), "from %s inside the ISO" % line.strip().lstrip("/")
        raise VendorError("this ISO is not an installer this dashboard can convert. Supported "
                          "installer ISOs: " + ", ".join(p["label"] for p in PLATFORMS.values()
                                                         if "iso" in p["inputs"]))
    if ext == "qcow2":
        rc, out, _ = _run([QEMU_IMG, "info", path], timeout=60)
        if rc != 0 or "file format: qcow2" not in out:
            raise VendorError("not a qcow2 disk image")
        key, ver = guess(name)
        if key and ver:
            return key, ver, "from the file name"
        if platform in PLATFORMS and "qcow2" in PLATFORMS[platform]["inputs"] and version:
            return platform, version, "as chosen in the upload form"
        raise VendorError("cannot tell the platform from the file name %s - pick the platform "
                          "and a tag in the form" % name)
    if ext in ("tgz", "tar"):
        return detect_container(path, platform, version)
    raise VendorError("only .iso, .qcow2 and XRd .tgz files are supported")


def image_exists(ref):
    rc, _, _ = _run([DOCKER, "image", "inspect", ref], timeout=30)
    return rc == 0


def check(name, tag):
    """Pre-upload check the UI calls first: platform guess and tag conflicts."""
    if not NAME_RE.match(name or ""):
        raise VendorError("the file must be a .iso, .qcow2 or XRd .tgz with a plain file name")
    key, ver = guess(name)
    res = {"platform": key, "version": ver, "platforms": platforms()}
    if key:
        p = PLATFORMS[key]
        res["label"] = p["label"]
        res["accepts"] = file_type(name) in p["inputs"]
        t = tag or ver
        if t:
            ref = "%s:%s" % (p["repo"], t)
            res["ref"] = ref
            res["exists"] = image_exists(ref)
    return res


# --------------------------------------------------------------------------
# the build
# --------------------------------------------------------------------------

def _stream(cmd, log, cwd=None, timeout=3600, every=None):
    """Run cmd, log its output; every=N logs only every Nth line (noisy tools)."""
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, bufsize=1, cwd=cwd)
    t0, n = time.time(), 0
    for line in p.stdout:
        n += 1
        line = line.rstrip()
        if line and (every is None or n % every == 0 or re.search(r"error|ERROR|fail", line)):
            log("  " + line[-240:])
        if time.time() - t0 > timeout:
            p.kill()
            raise VendorError("%s timed out after %d s" % (os.path.basename(cmd[0]), timeout))
    p.wait()
    if p.returncode != 0:
        raise VendorError("%s exited with %d" % (" ".join(cmd[:3]), p.returncode))


def install_iso(iso, disk, log):
    """Run the IOS-XE installer ISO onto disk; returns when IOS-XE is up."""
    rc, _, err = _run([QEMU_IMG, "create", "-f", "qcow2", disk, "16G"])
    if rc != 0:
        raise VendorError("qemu-img create: %s" % err.strip())
    cmd = [QEMU, "-enable-kvm", "-cpu", "host", "-smp", "2", "-m", "4096",
           "-drive", "if=ide,file=%s,format=qcow2" % disk,
           "-cdrom", iso, "-boot", "order=dc", "-nographic", "-nic", "none"]
    log("$ " + " ".join(cmd))
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, start_new_session=True)
    os.set_blocking(p.stdout.fileno(), False)
    t0, last_log, buf, milestones = time.time(), 0, b"", set()
    marks = [(b"Installing", "installer running"), (b"Rebooting", "installer finished, rebooting"),
             (b"System booted in", "IOS-XE booting from the new disk"),
             (b"Press RETURN to get started", None)]
    try:
        while True:
            if p.poll() is not None:
                raise VendorError("qemu exited (%s) before IOS-XE came up" % p.returncode)
            try:
                chunk = p.stdout.read(65536)
            except (BlockingIOError, TypeError):
                chunk = None
            if chunk:
                buf = (buf + chunk)[-200000:]
                for pat, msg in marks:
                    if pat in buf and pat not in milestones:
                        milestones.add(pat)
                        if msg:
                            log("  %s (%ds)" % (msg, time.time() - t0))
                if b"Press RETURN to get started" in buf:
                    log("  IOS-XE is up on the new disk (%ds) - stopping the VM" % (time.time() - t0))
                    break
            if time.time() - last_log > 30:
                tail = buf[-400:].decode("utf-8", "replace").replace("\r", "\n")
                lines = [l.strip() for l in tail.split("\n") if l.strip()]
                log("  ... %ds%s" % (time.time() - t0, (": " + lines[-1][:120]) if lines else ""))
                last_log = time.time()
            if time.time() - t0 > INSTALL_TIMEOUT:
                raise VendorError("the installer did not finish within %d min" % (INSTALL_TIMEOUT // 60))
            time.sleep(0.5)
    finally:
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGTERM)
            try:
                p.wait(timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait()


def _build_tree(p, work, log):
    """A private copy of the vrnetlab tree; returns the platform's directory in it."""
    tree = os.path.join(work, "vrnetlab")
    _stream([RSYNC, "-a", "--exclude", "*.qcow2", "--exclude", "*.iso", "--exclude", "*.tgz",
             "--exclude", "*.tar", "--exclude", "*.vmdk", "--exclude", "cidfile", "--exclude", ".venv",
             vrnetlab_src(log).rstrip("/") + "/", tree + "/"], log)
    pdir = os.path.join(tree, p["dir"])
    if not os.path.isdir(pdir):
        raise VendorError("vrnetlab has no %s directory" % p["dir"])
    return pdir


def _build_vm(src, p, version, tag, ref, work, log):
    """ISO / qcow2 -> vrnetlab image."""
    ext = file_type(src)
    qcow = os.path.join(work, p["qcow2"].format(v=version))
    if ext == "iso":
        log("step 1/3: installing %s from the ISO onto a new disk" % p["label"])
        raw = os.path.join(work, "install-disk.qcow2")
        install_iso(src, raw, log)
        log("  compacting the disk")
        _stream([QEMU_IMG, "convert", "-O", "qcow2", raw, qcow], log)
        os.remove(raw)
        os.remove(src)              # the uploaded ISO is no longer needed
        log("  disk ready: %s (%.1f GB)" % (os.path.basename(qcow), os.path.getsize(qcow) / 1024**3))
    else:
        log("step 1/3: qcow2 disk image - no install needed")
        if os.path.basename(src) != os.path.basename(qcow):
            os.rename(src, qcow)

    log("step 2/3: preparing a private vrnetlab build tree")
    pdir = _build_tree(p, work, log)
    shutil.move(qcow, os.path.join(pdir, os.path.basename(qcow)))

    log("step 3/3: building %s with vrnetlab (this boots the router once more to "
        "prepare it - a few minutes)" % ref)
    cmd = [MAKE, "-C", pdir, "IMAGE=%s" % os.path.basename(qcow), "VERSION=%s" % tag] \
        + p["make"] + ["docker-build"]
    log("$ " + " ".join(cmd))
    _stream(cmd, log, timeout=3600)


# --------------------------------------------------------------------------
# IOS XRd: a container image, not a disk
# --------------------------------------------------------------------------
# Archives are only ever streamed: members are picked by name and written to
# file names chosen here, so nothing in an upload can decide where it lands,
# and the verify script Cisco puts in the package is never run (we are root).

INNER_RE = re.compile(r"(^|/)[A-Za-z0-9_.+-]+\.dockerv1\.tgz$")
IMAGE_REF_RE = re.compile(r"^[a-z0-9][a-z0-9._/-]{0,200}:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
XRD_VER_RE = re.compile(r"^\d+\.\d+\.\d+[A-Za-z0-9.]*")
# Cisco's CA certificates for XRd, pinned to the hashes in Cisco's own verify script
CISCO_CA_URL = "http://www.cisco.com/security/pki/certs/"
CISCO_CA = {
    "crrca.cer": "1997ba40d0d6fafb672c67d5200d0c0846b540d1e431634c2a8923508b2974c0",
    "xrcrrsca.cer": "c86f7c94650ba37ac0f0a31fe132f375447d90a5319f455298b5620142a1da3e",
}
CA_DIR = os.path.join(sysbin.DATA_DIR, "cisco-ca")


def is_wrapper(path):
    """True for a Cisco download that has the docker archive inside it."""
    try:
        with tarfile.open(path, "r|*") as tf:
            for n, m in enumerate(tf):
                if INNER_RE.search(m.name):
                    return True
                if n > 20 or m.size > 50 * 1024**2:
                    return False
    except (tarfile.TarError, OSError, EOFError):
        pass
    return False


def _manifest(tf):
    """The first manifest.json entry of a `docker save` archive opened as a stream."""
    for m in tf:
        if m.name == "manifest.json" and m.isreg() and m.size < 1024**2:
            data = json.loads(tf.extractfile(m).read().decode("utf-8"))
            if isinstance(data, list) and data and isinstance(data[0], dict):
                return data[0]
            break
    return None


def image_ref(path):
    """(image reference recorded in the archive, inside a Cisco package?)"""
    try:
        man, wrapped = None, False
        with tarfile.open(path, "r|*") as tf:
            for m in tf:
                if INNER_RE.search(m.name) and m.isreg():
                    wrapped = True
                    with tarfile.open(fileobj=tf.extractfile(m), mode="r|*") as inner:
                        man = _manifest(inner)
                    break
                if m.size > 50 * 1024**2:
                    break
        if not wrapped:
            with tarfile.open(path, "r|*") as tf:
                man = _manifest(tf)
    except (tarfile.TarError, OSError, EOFError, ValueError) as exc:
        raise VendorError("not a readable .tgz / .tar archive: %s" % exc)
    if not man:
        raise VendorError("no docker image in this archive - upload the XRd .tgz the way "
                          "Cisco ships it")
    ref = (man.get("RepoTags") or [""])[0]
    return (ref if IMAGE_REF_RE.match(ref) else ""), wrapped


def detect_container(path, platform=None, version=None):
    ref, _ = image_ref(path)
    repo, _, itag = ref.rpartition(":")
    for key, p in PLATFORMS.items():
        if p.get("container") and repo.rsplit("/", 1)[-1] == p["container"]:
            m = XRD_VER_RE.match(itag)
            ver = m.group(0) if m else (guess(os.path.basename(path))[1] or version)
            if not ver:
                raise VendorError("cannot tell the version of this %s - give the image a tag"
                                  % p["label"])
            return key, ver, "from the image inside the archive"
    raise VendorError("this archive holds %s, not Cisco XRd. Load ready-made images with "
                      "'Load an image archive' instead" % (ref or "an image without a name"))


def _unpack(src, work, log):
    """Take the docker archive (+ signature, certificate) out of a Cisco package."""
    got = {}
    want = [("image", INNER_RE, None), ("sig", re.compile(r"\.dockerv1\.tgz\.signature$"), 1024**2),
            ("crt", re.compile(r"\.crt$"), 1024**2)]
    with tarfile.open(src, "r|*") as tf:
        for m in tf:
            for key, rx, limit in want:
                if key not in got and m.isreg() and rx.search(m.name) and (not limit or m.size <= limit):
                    got[key] = os.path.join(work, "xrd-package." + key)
                    with open(got[key], "wb") as fh:
                        shutil.copyfileobj(tf.extractfile(m), fh, 4 * 1024**2)
                    log("  unpacked %s (%.1f MB)" % (os.path.basename(m.name), m.size / 1024**2))
                    break
    return got


def _ca_certs(work):
    """Cisco's root and sub CA as PEM files; None when they cannot be fetched."""
    os.makedirs(CA_DIR, exist_ok=True)
    out = []
    for name, sha in CISCO_CA.items():
        path = os.path.join(CA_DIR, name)
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError:
            data = b""
        if hashlib.sha256(data).hexdigest() != sha:
            try:
                with urllib.request.urlopen(CISCO_CA_URL + name, timeout=20) as r:
                    data = r.read(1024**2)
            except (OSError, ValueError):
                return None
            if hashlib.sha256(data).hexdigest() != sha:
                return None
            with open(path, "wb") as fh:
                fh.write(data)
        pem = os.path.join(work, name + ".pem")
        form = "PEM" if b"-----BEGIN" in data else "DER"
        rc, _, _ = _run([OPENSSL, "x509", "-inform", form, "-in", path, "-out", pem])
        if rc != 0:
            return None
        out.append(pem)
    return out


def verify_signature(got, work, log):
    """Cisco's documented check: certificate chain, then the image's signature.
    A bad signature stops the build; one that cannot be checked is only reported."""
    if not (got.get("sig") and got.get("crt")):
        log("  WARNING: no Cisco signature in this file - its origin was not checked")
        return False
    ca = _ca_certs(work)
    if not ca:
        log("  WARNING: could not fetch Cisco's CA certificates from www.cisco.com - "
            "signature not checked")
        return False
    root, sub = ca
    for cmd, what in (
            ([OPENSSL, "verify", "-CAfile", root, sub], "Cisco's CA chain"),
            ([OPENSSL, "verify", "-CAfile", root, "-untrusted", sub, got["crt"]],
             "the certificate in the package"),
            ([OPENSSL, "smime", "-verify", "-binary", "-in", got["sig"], "-inform", "DER",
              "-content", got["image"], "-noverify", "-nointern", "-certfile", got["crt"],
              "-out", "/dev/null"], "the image signature")):
        rc, out, err = _run(cmd, timeout=300)
        if rc != 0:
            raise VendorError("%s is not valid - the download is damaged or was changed (%s)"
                              % (what, ((err or out).strip().splitlines() or ["openssl failed"])[-1][:160]))
    log("  signature OK: signed by Cisco")
    return True


def repack(src, dst, ref):
    """Rewrite a docker archive as a plain .tar that names its image `ref`.
    vrnetlab reads the name with a pattern that only fits docker's own compact
    manifest.json; Cisco's has spaces in it."""
    found = False
    with tarfile.open(src, "r|*") as tin, tarfile.open(dst, "w|", format=tarfile.PAX_FORMAT) as tout:
        for m in tin:
            if m.name == "repositories":
                continue                      # the pre-manifest index, with the old name
            if m.name == "manifest.json" and m.isreg():
                man = json.loads(tin.extractfile(m).read().decode("utf-8"))[:1]
                man[0]["RepoTags"] = [ref]
                data = json.dumps(man, separators=(",", ":")).encode("utf-8")
                m.size = len(data)
                tout.addfile(m, io.BytesIO(data))
                found = True
            else:
                tout.addfile(m, tin.extractfile(m) if m.isreg() else None)
    if not found:
        raise VendorError("no manifest.json in the image archive")


def _build_xrd(src, p, version, tag, ref, work, log):
    vrouter = p["dir"] is not None
    log("step 1/3: unpacking and checking the Cisco package")
    if is_wrapper(src):
        got = _unpack(src, work, log)
        os.remove(src)                        # only the image inside is needed now
    else:
        got = {"image": src}
    verify_signature(got, work, log)
    if not vrouter:
        log("step 2/3: preparing the image as %s" % ref)
        tar = os.path.join(work, "image.tar")
        repack(got["image"], tar, ref)
        log("step 3/3: loading it into docker (the control plane needs no VM around it)")
        _stream([DOCKER, "load", "-i", tar], log, timeout=1200)
        return

    if not os.path.exists("/dev/kvm"):
        raise VendorError("XRd vRouter runs inside a small VM, and this host has no /dev/kvm - "
                          "enable (nested) virtualisation, or use XRd Control Plane instead")
    free = _mem_available_mb()
    if free and free < 5120:
        raise VendorError("not enough free memory: the build runs a 4 GB VM, %.1f GB is free"
                          % (free / 1024))
    log("step 2/3: preparing the image and a private vrnetlab build tree")
    pdir = _build_tree(p, work, log)
    tar = "xrd-vrouter-%s.tar" % version
    repack(got["image"], os.path.join(pdir, tar), "ios-xr/xrd-vrouter:%s" % version)
    os.remove(got["image"])

    # vrnetlab tags the image before the VM is baked into it, so a build that
    # fails half way would leave a broken image under the real name
    tmp_tag = "clabd-build-" + os.path.basename(work)
    tmp_ref = "%s:%s" % (p["repo"], tmp_tag)
    log("step 3/3: building %s with vrnetlab (prepares an Ubuntu VM with XRd inside; it "
        "downloads Ubuntu and Docker - several minutes, mostly silent)" % ref)
    cmd = [MAKE, "-C", pdir, "IMAGE=%s" % tar, "VERSION=%s" % tmp_tag, "docker-build"]
    log("$ " + " ".join(cmd))
    try:
        _stream(cmd, log, timeout=3600)
        rc, _, err = _run([DOCKER, "tag", tmp_ref, ref])
        if rc != 0:
            raise VendorError("docker tag: %s" % err.strip()[:200])
    finally:
        try:                                  # left behind only when the build failed
            with open(os.path.join(pdir, "cidfile")) as fh:
                _run([DOCKER, "rm", "-f", fh.read().strip()])
        except OSError:
            pass
        if image_exists(tmp_ref):
            _run([DOCKER, "image", "rm", tmp_ref])


def build(src, platform, version, tag, log, replace=False, boottest=True, avoid_subnets=()):
    """The whole pipeline for an uploaded file. Cleans up after itself."""
    p = PLATFORMS[platform]
    tag = tag or version
    if not tag or not TAG_RE.match(tag):
        raise VendorError("bad image tag %r" % tag)
    ref = "%s:%s" % (p["repo"], tag)
    if image_exists(ref) and not replace:
        raise VendorError("%s already exists - choose another tag or allow replacing it" % ref)
    work = os.path.dirname(src)
    t0 = time.time()
    try:
        if p.get("container"):
            _build_xrd(src, p, version, tag, ref, work, log)
        else:
            _build_vm(src, p, version, tag, ref, work, log)
        if not image_exists(ref):
            raise VendorError("the build finished but %s does not exist" % ref)
        rc, out, _ = _run([DOCKER, "image", "inspect", "-f", "{{.Size}}", ref])
        size = int(out.strip() or 0)
        log("ready: %s (%.1f GB, containerlab kind %s) after %d min - %s"
            % (ref, size / 1024**3, p["kind"], (time.time() - t0) // 60,
               "use it in a topology file with this kind; the builder has no config template for it"
               if p["kind"] in NO_HEALTH else
               "it is in the builder palette and can be used in any topology"))
    finally:
        # our own scratch directory: the upload, the disks and the build tree
        shutil.rmtree(work, ignore_errors=True)
        log("cleaned up %s" % work)
    if boottest:
        boot_test(ref, p["kind"], log, avoid_subnets)
    else:
        log("boot test skipped - use 'boot test' on the image to check it later")


# --------------------------------------------------------------------------
# boot test: does the image actually come up in containerlab?
# --------------------------------------------------------------------------
# A build finishing only proves the image exists. The test starts it as a
# one-node lab (in BUILD_DIR, outside the lab scan roots, so it never shows up
# as a lab), waits for vrnetlab's health check, logs in with the credentials
# containerlab really gave it and runs "show version". The lab is always torn
# down again - with --cleanup, which also removes its own private mgmt network.

CLAB = sysbin.find("clab", "containerlab")
TESTS_FILE = "/var/lib/clab-dashboard/image-tests.json"
BOOT = {    # kind -> netmiko driver, boot timeout (s), RAM needed (MB)
    "cisco_c8000v":      ("cisco_xe", 900, 4096),
    "cisco_csr1000v":    ("cisco_xe", 900, 4096),
    "cisco_n9kv":        ("cisco_nxos", 1200, 10240),
    "cisco_xrv9k":       ("cisco_xr", 1800, 16384),
    "cisco_xrd_vrouter": ("cisco_xr", 900, 8192),
    "cisco_xrd":         ("cisco_xr", 600, 2048),
}
# plain containers without a health check: "up" means SSH lets us in
NO_HEALTH = ("cisco_xrd",)
BOOT_ENV = {"USERNAME": "clab", "PASSWORD": "clab@123"}


def boot_kind(ref, kind):
    """The kind to boot-test an image as; the builder has no template for some."""
    if not kind and re.search(r"(^|/)xrd-control-plane:", ref or ""):
        return "cisco_xrd"
    return kind


def load_tests():
    try:
        with open(TESTS_FILE) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _save_test(ref, res):
    tests = load_tests()
    tests[ref] = res
    os.makedirs(os.path.dirname(TESTS_FILE), exist_ok=True)
    tmp = TESTS_FILE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(tests, fh, indent=1, sort_keys=True)
    os.replace(tmp, TESTS_FILE)


def _free_subnet(avoid):
    import ipaddress
    used = [ipaddress.ip_network(a, strict=False) for a in avoid if a]
    rc, out, _ = _run([DOCKER, "network", "ls", "-q"])
    if rc == 0 and out.split():
        rc, out, _ = _run([DOCKER, "network", "inspect", "-f",
                           "{{range .IPAM.Config}}{{.Subnet}} {{end}}"] + out.split())
        for s in out.split():
            try:
                used.append(ipaddress.ip_network(s, strict=False))
            except ValueError:
                pass
    for third in range(254, 199, -1):
        net = ipaddress.ip_network("172.31.%d.0/24" % third)
        if not any(net.overlaps(u) for u in used):
            return str(net)
    raise VendorError("no free 172.31.200-254.0/24 subnet for the boot test")


def _mem_available_mb():
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return 0


def _login_version(cname, driver):
    """Log in with the credentials the node was started with: (user, show version)."""
    rc, out, _ = _run([DOCKER, "inspect", "-f", "{{json .Config.Cmd}} {{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", cname])
    cmd_json, _, ip = out.strip().rpartition(" ")
    try:
        cmd = json.loads(cmd_json or "[]") or []
    except ValueError:
        cmd = []
    creds = {cmd[i][2:]: cmd[i + 1] for i in range(len(cmd) - 1)
             if cmd[i] in ("--username", "--password")}
    user = creds.get("username") or BOOT_ENV["USERNAME"]
    pw = creds.get("password") or BOOT_ENV["PASSWORD"]
    from netmiko import ConnectHandler
    conn = ConnectHandler(device_type=driver, host=ip, username=user, password=pw,
                          conn_timeout=30, auth_timeout=30, fast_cli=False)
    try:
        ver = conn.send_command("show version", read_timeout=90)
    finally:
        conn.disconnect()
    return user, ver


def boot_test(ref, kind, log, avoid_subnets=()):
    """Start ref as a one-node lab and check it boots. Returns the result dict
    (also stored in TESTS_FILE); raises VendorError when it does not boot."""
    if kind not in BOOT:
        raise VendorError("no boot test for kind %s" % kind)
    driver, timeout, ram = BOOT[kind]
    free = _mem_available_mb()
    if free and free < ram + 2048:
        raise VendorError("not enough free memory for a boot test: %s needs about %d GB, "
                          "%.1f GB is free - stop a lab and test again"
                          % (ref, ram // 1024, free / 1024))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    name = "clabd-boottest-%s" % stamp[-6:]
    work = os.path.join(BUILD_DIR, "boottest-" + stamp)
    os.makedirs(work, exist_ok=True)
    subnet = _free_subnet(avoid_subnets)
    topo = os.path.join(work, "%s.clab.yml" % name)
    with open(topo, "w") as fh:
        fh.write("# throw-away lab: containerlab dashboard image boot test\n"
                 "name: %s\nmgmt:\n  network: %s-mgmt\n  ipv4-subnet: %s\n"
                 "topology:\n  nodes:\n    dut:\n      kind: %s\n      image: %s\n"
                 "      env:\n%s"
                 % (name, name, subnet, kind, ref,
                    "".join("        %s: \"%s\"\n" % kv for kv in BOOT_ENV.items())))
    cname = "clab-%s-dut" % name
    t0 = time.time()
    res = {"ok": False, "when": time.strftime("%Y-%m-%d %H:%M"), "kind": kind}
    try:
        log("boot test: starting %s as a one-node lab (%s, mgmt %s)" % (ref, name, subnet))
        _stream([CLAB, "deploy", "-t", topo], log, every=25, timeout=600)
        last, status = 0, ""
        while time.time() - t0 < timeout:
            rc, out, _ = _run([DOCKER, "inspect", "-f",
                               "{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}",
                               cname], timeout=20)
            status = out.strip()
            if status == "running healthy":
                break
            if kind in NO_HEALTH and status.startswith("running"):
                try:
                    user, ver = _login_version(cname, driver)
                    break
                except Exception:                       # noqa: BLE001 - still booting
                    pass
            if not status.startswith("running"):
                raise VendorError("the container stopped (%s)" % (status or "gone"))
            if time.time() - last > 30:
                log("  booting ... %ds" % (time.time() - t0))
                last = time.time()
            time.sleep(5)
        else:
            raise VendorError("not healthy after %d min" % (timeout // 60))
        boot_s = int(time.time() - t0)
        if kind not in NO_HEALTH:
            log("  healthy after %ds - logging in" % boot_s)
            user, ver = _login_version(cname, driver)
        vline = next((l.strip() for l in ver.splitlines()
                      if re.search(r"(Software|NXOS|NX-OS|IOS XR|IOS XE).*[Vv]ersion|^\s*NXOS: version|"
                                   r"Cisco IOS XE Software|Cisco IOS XR Software", l)), "")
        log("  logged in as %s - %s" % (user, vline or "show version answered"))
        res.update({"ok": True, "boot_s": boot_s, "version": vline[:160], "login": user})
        log("boot test PASSED: %s boots in containerlab in %ds and accepts SSH logins" % (ref, boot_s))
        return res
    except Exception as exc:                            # noqa: BLE001
        res["error"] = str(exc).splitlines()[0][:300] if str(exc) else exc.__class__.__name__
        rc, out, _ = _run([DOCKER, "logs", "--tail", "400", cname], timeout=30)
        tail = [l for l in out.splitlines()
                if re.search(r"ERROR|WARN|error|fail|timeout|Traceback|spins|restart", l)][-12:]
        if tail:
            log("  last warnings from the node's boot log:")
            for l in tail:
                log("    " + l[-200:])
        res["log"] = tail
        log("boot test FAILED: %s - %s" % (ref, res["error"]))
        raise VendorError("%s did not pass the boot test: %s" % (ref, res["error"]))
    finally:
        _save_test(ref, res)
        _run([CLAB, "destroy", "-t", topo, "--cleanup"], timeout=300)
        shutil.rmtree(work, ignore_errors=True)
        log("boot test lab removed")
