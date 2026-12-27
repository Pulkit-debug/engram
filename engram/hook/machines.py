"""Disks, queues and the scheduler on a server. Often reached through ssh."""

from __future__ import annotations

import re

from engram.hook.intent import DESTRUCTIVE, CommandIntent, _none
from engram.hook.shell import SimpleCommand

_DISK = re.compile(r"(?:of=)?(/dev/(?!null|zero|full|u?random|stdout|stderr|tty|fd|shm|loop)\S+)")
# Tools that erase a disk: always (None), or only with one of these words.
_ERASES: dict[str, frozenset[str] | None] = {
    **dict.fromkeys(("mkfs", "mke2fs", "blkdiscard", "shred", "dd", *(
        f"mkfs.{fs}" for fs in ("ext2", "ext3", "ext4", "xfs", "btrfs", "vfat", "fat", "ntfs",
                                "exfat", "f2fs"))), None),
    "wipefs": frozenset({"-a", "--all", "-af", "-fa"}),
    "sgdisk": frozenset({"-Z", "--zap-all", "-z", "--zap", "-o", "--clear", "-d", "--delete"}),
    "sfdisk": frozenset({"--delete"}),
    "parted": frozenset({"rm", "mklabel", "mktable"}),
    "cryptsetup": frozenset({"luksFormat", "luksErase", "erase"}),
    "mdadm": frozenset({"--zero-superblock"}),
}
_VOLUMES = ("lvremove", "vgremove", "pvremove")
_DRY = frozenset({"--no-act", "-n", "--test", "-t", "--dry-run"})


def _gone(cmd: SimpleCommand, op: str, targets: list[str]) -> CommandIntent:
    return CommandIntent(op, targets[0] if targets else "", True, op, op_class=DESTRUCTIVE,
                         targets=targets, cwd=cmd.cwd)


def disk(cmd: SimpleCommand) -> CommandIntent:
    tool, args = cmd.argv[0], cmd.argv[1:]
    needs = _ERASES[tool]
    disks = [m[1] for m in map(_DISK.fullmatch, args) if m]
    if tool == "dd":                         # reading a disk is harmless
        disks = [m[1] for m in map(_DISK.fullmatch, args) if m and m[0].startswith("of=")]
    if not disks or _DRY & set(args) or (needs is not None and not needs & set(args)):
        return _none(f"{tool} erases no disk")
    return _gone(cmd, f"{tool} (erases a disk)", disks)


def volume(cmd: SimpleCommand) -> CommandIntent:
    names = [t for t in cmd.argv[1:] if not t.startswith("-")]
    if not names or _DRY & set(cmd.argv[1:]):
        return _none(f"{cmd.argv[0]} without a volume")
    return _gone(cmd, cmd.argv[0], names)


def btrfs(cmd: SimpleCommand) -> CommandIntent:
    args = cmd.argv[1:]
    if args[:1] not in (["subvolume"], ["sub"]) or args[1:2] not in (["delete"], ["del"]):
        return _none("btrfs without a delete")
    return _gone(cmd, "btrfs subvolume delete", [t for t in args[2:] if not t.startswith("-")])


def kafka(cmd: SimpleCommand) -> CommandIntent:
    args = cmd.argv[1:]
    tool = cmd.argv[0].removesuffix(".sh")
    if "--delete" not in args and tool != "kafka-delete-records":
        return _none(f"{tool} without a delete")
    names = [args[i + 1] for i, t in enumerate(args[:-1]) if t in ("--topic", "--group")]
    intent = _gone(cmd, f"{tool} --delete", names)
    intent.hints += [args[i + 1] for i, t in enumerate(args[:-1]) if t == "--bootstrap-server"]
    return intent


def crontab(cmd: SimpleCommand) -> CommandIntent:
    if not any(re.fullmatch(r"-[a-z]*r[a-z]*", t) for t in cmd.argv[1:]):
        return _none("crontab without -r")
    return _gone(cmd, "crontab -r", [])


HANDLERS = {
    **dict.fromkeys(_ERASES, disk), **dict.fromkeys(_VOLUMES, volume), "btrfs": btrfs,
    **dict.fromkeys((f"kafka-{name}{ext}" for name in ("topics", "consumer-groups", "delete-records")
                     for ext in ("", ".sh")), kafka),
    "crontab": crontab,
}
