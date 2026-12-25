"""Verify offline reviewer attestations from independent Linux mounts."""

import os
import re
import stat
from contextlib import ExitStack
from pathlib import Path

PREFIX = "NEXUS_STUDIO_GHABS_"


def _mount_id(fd):
    info = Path(f"/proc/self/fdinfo/{fd}").read_text()
    return next(line.split()[1] for line in info.splitlines() if line.startswith("mnt_id:"))


def _mount(fd, path):
    """Require a dedicated, read-only local filesystem without alias mounts."""
    mount_id = _mount_id(fd)
    mounts = [line.split() for line in Path("/proc/self/mountinfo").read_text().splitlines()]
    row = next(fields for fields in mounts if fields[0] == mount_id)
    if (
        row[3] != "/"
        or row[4] != str(path)
        or row[row.index("-") + 1] not in {"ext4", "xfs"}
        or not os.fstatvfs(fd).f_flag & os.ST_RDONLY
        or sum(fields[2] == row[2] for fields in mounts) != 1
    ):
        raise PermissionError
    return mount_id


def _verify(fd, uid, *, directory):
    record = os.fstat(fd)
    if record.st_uid != uid or record.st_mode & 0o7022:
        raise PermissionError
    if directory:
        if not stat.S_ISDIR(record.st_mode):
            raise PermissionError
    elif (
        not stat.S_ISREG(record.st_mode)
        or record.st_size
        or record.st_nlink != 1
        or record.st_mode & 0o111
    ):
        raise PermissionError
    if any("acl" in attr.lower() for attr in os.listxattr(fd)):
        raise PermissionError
    return record.st_dev, record.st_ino


def _review(stack, role, key):
    uid = int(os.environ[PREFIX + role + "_UID"])
    path = Path(os.environ[PREFIX + role + "_DIR"])
    if (
        uid <= 0
        # Accounts outside this user namespace all appear as the overflow UID.
        or uid == int(Path("/proc/sys/kernel/overflowuid").read_text())
        or uid == os.geteuid()
        or not path.is_absolute()
        or path.anchor != "/"
        or ".." in path.parts
        or path == Path("/")
    ):
        raise PermissionError
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    parent = None
    for part in path.parts:
        if parent is not None:
            _verify(parent, 0, directory=True)
        parent = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
        stack.callback(os.close, parent)
    directory = _verify(parent, uid, directory=True)
    mount = _mount(parent, path)
    marker = _marker(stack, parent, uid, key, mount, directory)
    return uid, mount, directory[0], directory, marker


def _marker(stack, parent, uid, key, mount, directory):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    # Check type before opening so a device or FIFO cannot be used as evidence.
    before = os.stat(key, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode):
        raise PermissionError
    fd = os.open(key, flags, dir_fd=parent)
    stack.callback(os.close, fd)
    marker = _verify(fd, uid, directory=False)
    if (
        marker != (before.st_dev, before.st_ino)
        or marker[0] != directory[0]
        or _mount_id(fd) != mount
    ):
        raise PermissionError
    return marker


def _unprivileged(status):
    """Studio must not be able to act as a reviewer or change mounts and ownership."""
    fields = dict(line.split(":", 1) for line in status.splitlines() if ":" in line)
    return len(set(fields["Uid"].split())) == 1 and not any(
        int(fields[name], 16) for name in ("CapPrm", "CapEff", "CapAmb")
    )


def approved(key):
    """No fallback when the host cannot establish reviewer independence."""
    if not re.fullmatch("[0-9a-f]{64}", key):
        return False
    try:
        if os.geteuid() == 0 or not _unprivileged(Path("/proc/thread-self/status").read_text()):
            return False
        with ExitStack() as stack:
            owner = _review(stack, "OWNER", key)
            atlas = _review(stack, "ATLAS", key)
            return all(a != b for a, b in zip(owner, atlas, strict=True))
    except (
        OSError,
        ValueError,
        KeyError,
        AttributeError,
        StopIteration,
        IndexError,
        NotImplementedError,
    ):
        return False
