"""Filesystem tests use disposable local objects. No real approval paths are consulted."""

import os
import sys
from contextlib import ExitStack

import pytest

from nexus.core import studio_ghabs_reviews as reviews

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux mount verification")
KEY = "e" * 64


@pytest.mark.parametrize(
    "problem",
    [
        "ok",
        "symlink",
        "hardlink",
        "directory",
        "fifo",
        "contents",
        "permissions",
        "uid",
        "acl",
        "unverified",
        "mount",
    ],
)
def test_marker(tmp_path, problem, monkeypatch):
    path = tmp_path / KEY
    if problem == "symlink":
        (tmp_path / "original").touch()
        path.symlink_to(tmp_path / "original")
    elif problem == "directory":
        path.mkdir()
    elif problem == "fifo":
        os.mkfifo(path)
    else:
        path.touch(mode=0o600)
    if problem == "hardlink":
        os.link(path, tmp_path / "copy")
    if problem == "contents":
        path.write_text("invalid")
    if problem == "permissions":
        path.chmod(0o666)
    with ExitStack() as stack:
        parent = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, parent)
        uid = os.geteuid()
        directory = reviews._verify(parent, uid, directory=True)
        mount = reviews._mount_id(parent)
        if problem == "acl":
            monkeypatch.setattr(os, "listxattr", lambda fd: ["system.posix_acl_access"])
        if problem == "unverified":

            def unavailable(fd):
                raise OSError

            monkeypatch.setattr(os, "listxattr", unavailable)
        if problem == "ok":
            assert reviews._marker(stack, parent, uid, KEY, mount, directory) == (
                path.stat().st_dev,
                path.stat().st_ino,
            )
        else:
            with pytest.raises(OSError):
                reviews._marker(
                    stack,
                    parent,
                    uid + (problem == "uid"),
                    KEY,
                    "other" if problem == "mount" else mount,
                    directory,
                )


@pytest.mark.parametrize("alias", range(5))
def test_independent_reviewer_evidence(monkeypatch, alias):
    # UID, mount ID, device, directory inode and marker inode must all be distinct.
    owner = [101, "a", 1, (1, 1), (1, 2)]
    atlas = [102, "b", 2, (2, 1), (2, 2)]
    monkeypatch.setattr(os, "geteuid", lambda: 999)
    monkeypatch.setattr(reviews, "_unprivileged", lambda status: True)
    monkeypatch.setattr(
        reviews, "_review", lambda stack, role, key: owner if role == "OWNER" else atlas
    )
    assert reviews.approved(KEY)
    atlas[alias] = owner[alias]
    assert not reviews.approved(KEY)


@pytest.mark.parametrize(
    "line,allowed",
    [
        ("", True),
        ("Uid:\t999\t0\t999\t999", False),
        ("CapPrm:\t0000000000200000", False),
        ("CapEff:\t0000000000000001", False),
        ("CapAmb:\t0000000000000002", False),
    ],
)
def test_privileged_service_cannot_verify_reviewers(monkeypatch, line, allowed):
    status = "Uid:\t999\t999\t999\t999\nCapPrm:\t0\nCapEff:\t0\nCapAmb:\t0\n" + line
    assert reviews._unprivileged(status) is allowed
    evidence = {"OWNER": [101, "a", 1, (1, 1), (1, 2)], "ATLAS": [102, "b", 2, (2, 1), (2, 2)]}
    monkeypatch.setattr(os, "geteuid", lambda: 999)
    monkeypatch.setattr(reviews, "_review", lambda stack, role, key: evidence[role])
    monkeypatch.setattr(reviews, "_unprivileged", lambda status: allowed)
    assert reviews.approved(KEY) is allowed


@pytest.mark.parametrize("uid", ["0", "-1", "65534", "self", "owner"])
def test_unusable_reviewer_identity(tmp_path, monkeypatch, uid):
    value = str(os.geteuid()) if uid == "self" else uid
    monkeypatch.setenv(reviews.PREFIX + "OWNER_UID", value)
    monkeypatch.setenv(reviews.PREFIX + "OWNER_DIR", str(tmp_path))
    # Reaching the directory walk would mean the identity was accepted.
    monkeypatch.setattr(reviews, "_verify", lambda *a, **kw: pytest.fail("identity accepted"))
    with ExitStack() as stack, pytest.raises((PermissionError, ValueError)):
        reviews._review(stack, "OWNER", KEY)


ROW = "40 1 8:16 / /review/owner ro - ext4 /dev/sdb ro"


@pytest.mark.parametrize(
    "rows,readonly,accepted",
    [
        ([ROW], True, True),
        ([ROW], False, False),
        ([ROW, "41 1 8:16 / /elsewhere rw - ext4 /dev/sdb rw"], True, False),  # Alias mount
        ([ROW.replace(" / /review", " /sub /review")], True, False),  # Bind of a subdirectory
        ([ROW.replace("/review/owner", "/other")], True, False),
        ([ROW.replace("ext4", "nfs4")], True, False),
        ([ROW.replace("ext4", "overlay")], True, False),
    ],
)
def test_mount_separation(monkeypatch, rows, readonly, accepted):
    from types import SimpleNamespace

    monkeypatch.setattr(reviews, "_mount_id", lambda fd: "40")
    monkeypatch.setattr(
        reviews, "Path", lambda path: SimpleNamespace(read_text=lambda: "\n".join(rows))
    )
    monkeypatch.setattr(
        os, "fstatvfs", lambda fd: SimpleNamespace(f_flag=os.ST_RDONLY if readonly else 0)
    )
    if accepted:
        assert reviews._mount(3, "/review/owner") == "40"
    else:
        with pytest.raises(PermissionError):
            reviews._mount(3, "/review/owner")


def test_fail_closed_on_unverified_directories(tmp_path, monkeypatch):
    with ExitStack() as stack:
        directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, directory)
        tmp_path.chmod(0o777)
        with pytest.raises(PermissionError):
            reviews._verify(directory, os.geteuid(), directory=True)
        with pytest.raises(PermissionError):
            reviews._mount(directory, tmp_path)
    for role in ("OWNER", "ATLAS"):
        monkeypatch.setenv(reviews.PREFIX + role + "_DIR", str(tmp_path))
        monkeypatch.setenv(reviews.PREFIX + role + "_UID", str(os.geteuid()))
    (tmp_path / KEY).touch()
    assert not reviews.approved(KEY)
    monkeypatch.delenv(reviews.PREFIX + "OWNER_UID")
    assert not reviews.approved(KEY)
