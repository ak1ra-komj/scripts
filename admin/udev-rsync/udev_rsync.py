#!/usr/bin/python3 -B
"""udev-triggered rsync mirror for dedicated removable/cold-storage disks.

Pure Python 3.11+ standard library single-file tool:
  - check   validate a <profile>.toml file
  - list    list installed profiles and their service state
  - install install or update a profile, systemd unit, and udev rule
  - remove  remove an installed profile (and shared files if last)
  - run     mount target disk, run rsync, sync and unmount
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import logging
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from string import Template
from types import FrameType
from typing import Any

APP_NAME = "udev-rsync"
MODULE_NAME = "udev_rsync"

DEFAULT_TARGET_FSTYPE = "xfs"
DEFAULT_MOUNT_OPTIONS = ("noatime", "nosuid", "nodev", "noexec")
DEFAULT_RSYNC_ARGS = (
    "--archive",
    "--numeric-ids",
    "--acls",
    "--xattrs",
    "--delete",
    "--one-file-system",
    "--stats",
)
DEFAULT_NOTIFY_ON = ("success", "failure")
DEFAULT_NOTIFY_TIMEOUT = 30
MAX_NOTIFY_TIMEOUT = 90
VALID_NOTIFY_EVENTS = frozenset({"success", "failure"})

RUNTIME_COMMANDS = ("rsync", "mount", "umount", "findmnt", "sync", "blkid")
INSTALL_COMMANDS = ("systemctl", "udevadm", "systemd-escape", "findmnt")
REMOVE_COMMANDS = ("systemctl", "udevadm", "findmnt")
ACTIVE_UNIT_STATES = frozenset({"active", "activating", "reloading", "deactivating"})
UNSAFE_RSYNC_OPTIONS = frozenset({"--remove-source-files", "--remove-sent-files"})
RSYNC_DELETE_OPTIONS = frozenset(
    {
        "--del",
        "--delete",
        "--delete-before",
        "--delete-during",
        "--delete-delay",
        "--delete-after",
        "--delete-excluded",
        "--delete-missing-args",
    }
)
PROC_SWAPS_PATH = Path("/proc/swaps")

PROFILE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
FSTYPE_RE = re.compile(r"^[a-z0-9_]+$")
MOUNT_OPTION_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.:=-]*$")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
NOTIFY_PLACEHOLDER_RE = re.compile(r"\{(profile|status|exit_code|duration|hostname|source|target_uuid|message)\}")

# Do not add mount-namespacing directives (e.g. PrivateTmp=yes, ProtectSystem=, ProtectHome=)
# to this unit: they create a private mount namespace and hide the target disk mount from the host.
SERVICE_TEMPLATE = Template(
    """\
[Unit]
Description=udev-triggered rsync mirror (%i)
Documentation=file:$profile_dir/%i.toml
After=local-fs.target
ConditionPathExists=$profile_dir/%i.toml

[Service]
Type=oneshot
ExecStart=$python_bin -B $runtime_path run %i
TimeoutStartSec=72h
TimeoutStopSec=2min
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=7
StandardOutput=journal
StandardError=journal
"""
)

UDEV_RULE_TEMPLATE = Template(
    """\
# Managed by $app_name install (profile: $profile)
ACTION=="add|change", SUBSYSTEM=="block", ENV{ID_FS_UUID}=="$target_uuid", ENV{ID_FS_TYPE}=="$target_fstype", ENV{UDISKS_IGNORE}="1"
ACTION=="add", SUBSYSTEM=="block", ENV{ID_FS_UUID}=="$target_uuid", ENV{ID_FS_TYPE}=="$target_fstype", TAG+="systemd", ENV{SYSTEMD_WANTS}+="$service_unit"
"""
)

DEVICE_DROPIN_TEMPLATE = Template(
    """\
[Unit]
BindsTo=$device_unit
After=$device_unit
"""
)


class UdevRsyncError(Exception):
    """User-facing operational error carrying an optional process exit code."""

    def __init__(self, message: str, *, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


class ConfigError(UdevRsyncError):
    """Invalid profile configuration."""


@dataclass(frozen=True)
class SystemPaths:
    """System-level paths used by install, remove, list, and run."""

    profile_dir: Path = Path(f"/etc/{APP_NAME}/profiles")
    mount_base: Path = Path(f"/mnt/{APP_NAME}")
    udev_rule_dir: Path = Path("/etc/udev/rules.d")
    systemd_unit_dir: Path = Path("/etc/systemd/system")
    runtime_dir: Path = Path(f"/usr/local/libexec/{APP_NAME}")
    lock_dir: Path = Path("/run/lock")
    python_bin: Path = Path("/usr/bin/python3")

    @property
    def unit_template_path(self) -> Path:
        return self.systemd_unit_dir / f"{APP_NAME}@.service"

    @property
    def runtime_path(self) -> Path:
        return self.runtime_dir / f"{MODULE_NAME}.py"

    def profile_path(self, name: str) -> Path:
        return self.profile_dir / f"{name}.toml"

    def default_mount(self, name: str) -> Path:
        return self.mount_base / name

    def service_unit(self, name: str) -> str:
        return f"{APP_NAME}@{name}.service"

    def dropin_dir(self, name: str) -> Path:
        return self.systemd_unit_dir / f"{self.service_unit(name)}.d"

    def udev_rule_path(self, name: str) -> Path:
        return self.udev_rule_dir / f"80-{APP_NAME}-{name}.rules"

    def lock_path(self, name: str) -> Path:
        return self.lock_dir / f"{APP_NAME}-{name}.lock"


DEFAULT_PATHS = SystemPaths()


@dataclass(frozen=True)
class SourceSpec:
    path: Path
    uuid: str


@dataclass(frozen=True)
class TargetSpec:
    uuid: str
    fstype: str
    mount: Path
    mount_options: tuple[str, ...]
    spindown: bool = False

    @property
    def mount_options_str(self) -> str:
        return ",".join(self.mount_options)


@dataclass(frozen=True)
class NotifySpec:
    command: tuple[str, ...]
    on: tuple[str, ...] = DEFAULT_NOTIFY_ON
    timeout: int = DEFAULT_NOTIFY_TIMEOUT
    env: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Profile:
    name: str
    source: SourceSpec
    target: TargetSpec
    rsync_args: tuple[str, ...]
    notify: NotifySpec | None = None

    @property
    def has_delete(self) -> bool:
        for arg in self.rsync_args:
            option = arg.split("=", 1)[0]
            if option in RSYNC_DELETE_OPTIONS or option.startswith("--delete-"):
                return True
        return False


@dataclass(frozen=True)
class MountInfo:
    target: Path
    source: str | None
    uuid: str | None
    fstype: str | None


@dataclass(frozen=True)
class SpindownResult:
    spun_down: bool
    detail: str | None = None


@dataclass(frozen=True)
class RunOutcome:
    status: str
    exit_code: int
    duration_seconds: float
    message: str


# ---------------------------------------------------------------------------
# Profile parsing and validation
# ---------------------------------------------------------------------------


def validate_profile_name(name: str) -> None:
    if not PROFILE_NAME_RE.fullmatch(name):
        raise ConfigError(f"invalid profile name {name!r}: use 1-32 chars from [a-z0-9_-], starting with [a-z0-9]")


def profile_name_from_path(config_path: Path) -> str:
    filename = config_path.name
    if not filename.endswith(".toml") or filename == ".toml":
        raise ConfigError(f"profile file must be named <profile>.toml: {config_path}")
    name = filename.removesuffix(".toml")
    validate_profile_name(name)
    return name


def _normalize_uuid(label: str, raw: object) -> str:
    if not isinstance(raw, str) or not UUID_RE.fullmatch(raw):
        raise ConfigError(f"{label} must be a valid UUID: {raw!r}")
    return raw.lower()


def _canonical_path(label: str, raw: object) -> Path:
    if not isinstance(raw, str) or not raw.startswith("/") or raw == "/":
        raise ConfigError(f"{label} must be an absolute path other than '/': {raw!r}")
    try:
        resolved = Path(raw).resolve(strict=False)
    except OSError as exc:
        raise ConfigError(f"cannot resolve {label} {raw!r}: {exc}") from exc
    if str(resolved) != raw:
        raise ConfigError(f"{label} must be canonical (no symlinks, '..', or trailing slash): {raw!r}")
    return resolved


def _require_table(data: Mapping[str, Any], key: str, config_path: Path) -> Mapping[str, Any]:
    value = data.get(key)
    if not isinstance(value, Mapping):
        raise ConfigError(f"{config_path}: missing or invalid [{key}] table")
    return value


def _reject_unknown_keys(table: Mapping[str, Any], allowed: frozenset[str], context: str) -> None:
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise ConfigError(f"{context}: unknown key(s): {', '.join(unknown)}")


def _parse_str_list(label: str, raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw or not all(isinstance(item, str) and item for item in raw):
        raise ConfigError(f"{label} must be a non-empty list of non-empty strings")
    return tuple(raw)


def _validate_rsync_args(config_path: Path, rsync_args: tuple[str, ...]) -> None:
    if "--" in rsync_args:
        raise ConfigError(f"{config_path}: rsync.args must not contain '--'")
    for arg in rsync_args:
        option = arg.split("=", 1)[0]
        if option in UNSAFE_RSYNC_OPTIONS:
            raise ConfigError(f"{config_path}: rsync.args must not contain unsafe option {arg!r}")


def _parse_notify(data: Mapping[str, Any], config_path: Path) -> NotifySpec | None:
    notify_tbl = data.get("notify")
    if notify_tbl is None:
        return None
    if not isinstance(notify_tbl, Mapping):
        raise ConfigError(f"{config_path}: [notify] must be a table")

    _reject_unknown_keys(notify_tbl, frozenset({"command", "on", "timeout", "env"}), f"{config_path} [notify]")
    command = _parse_str_list(f"{config_path}: notify.command", notify_tbl.get("command"))

    if "on" in notify_tbl:
        raw_on = _parse_str_list(f"{config_path}: notify.on", notify_tbl["on"])
        invalid = [event for event in raw_on if event not in VALID_NOTIFY_EVENTS]
        if invalid:
            raise ConfigError(
                f"{config_path}: invalid notify.on value(s): {', '.join(invalid)} (use 'success' and/or 'failure')"
            )
        on = tuple(dict.fromkeys(raw_on))
    else:
        on = DEFAULT_NOTIFY_ON

    if "timeout" in notify_tbl:
        timeout = notify_tbl["timeout"]
        if isinstance(timeout, bool) or not isinstance(timeout, int) or not (1 <= timeout <= MAX_NOTIFY_TIMEOUT):
            raise ConfigError(
                f"{config_path}: notify.timeout must be an integer between 1 and {MAX_NOTIFY_TIMEOUT}: {timeout!r}"
            )
    else:
        timeout = DEFAULT_NOTIFY_TIMEOUT

    env_items: list[tuple[str, str]] = []
    if "env" in notify_tbl:
        raw_env = notify_tbl["env"]
        if not isinstance(raw_env, Mapping):
            raise ConfigError(f"{config_path}: notify.env must be a table of string values")
        for key, value in raw_env.items():
            if not isinstance(key, str) or not ENV_NAME_RE.fullmatch(key):
                raise ConfigError(f"{config_path}: invalid notify.env variable name: {key!r}")
            if not isinstance(value, str):
                raise ConfigError(f"{config_path}: notify.env.{key} must be a string")
            env_items.append((key, value))

    return NotifySpec(command=command, on=on, timeout=timeout, env=tuple(env_items))


def load_profile(config_path: Path, *, paths: SystemPaths = DEFAULT_PATHS) -> Profile:
    """Load and validate a <profile>.toml file."""
    name = profile_name_from_path(config_path)
    try:
        raw_text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read profile file {config_path}: {exc}") from exc

    try:
        data = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{config_path}: invalid TOML: {exc}") from exc

    _reject_unknown_keys(data, frozenset({"source", "target", "rsync", "notify"}), str(config_path))

    source_tbl = _require_table(data, "source", config_path)
    _reject_unknown_keys(source_tbl, frozenset({"path", "uuid"}), f"{config_path} [source]")
    source_path = _canonical_path(f"{config_path}: source.path", source_tbl.get("path"))
    source_uuid = _normalize_uuid(f"{config_path}: source.uuid", source_tbl.get("uuid"))

    target_tbl = _require_table(data, "target", config_path)
    _reject_unknown_keys(
        target_tbl,
        frozenset({"uuid", "fstype", "mount", "mount_options", "spindown"}),
        f"{config_path} [target]",
    )
    target_uuid = _normalize_uuid(f"{config_path}: target.uuid", target_tbl.get("uuid"))
    if source_uuid == target_uuid:
        raise ConfigError(f"{config_path}: source.uuid and target.uuid must differ")

    fstype = target_tbl.get("fstype", DEFAULT_TARGET_FSTYPE)
    if not isinstance(fstype, str) or not FSTYPE_RE.fullmatch(fstype):
        raise ConfigError(f"{config_path}: invalid target.fstype: {fstype!r}")

    mount_raw = target_tbl.get("mount", str(paths.default_mount(name)))
    target_mount = _canonical_path(f"{config_path}: target.mount", mount_raw)
    if source_path.is_relative_to(target_mount) or target_mount.is_relative_to(source_path):
        raise ConfigError(f"{config_path}: source.path and target.mount must not overlap")

    if "mount_options" in target_tbl:
        mount_options = _parse_str_list(f"{config_path}: target.mount_options", target_tbl["mount_options"])
        for opt in mount_options:
            if not MOUNT_OPTION_RE.fullmatch(opt):
                raise ConfigError(f"{config_path}: invalid target.mount_options entry: {opt!r}")
    else:
        mount_options = DEFAULT_MOUNT_OPTIONS

    spindown = target_tbl.get("spindown", False)
    if not isinstance(spindown, bool):
        raise ConfigError(f"{config_path}: target.spindown must be a boolean: {spindown!r}")

    rsync_tbl = data.get("rsync")
    if rsync_tbl is None:
        rsync_args = DEFAULT_RSYNC_ARGS
    elif not isinstance(rsync_tbl, Mapping):
        raise ConfigError(f"{config_path}: [rsync] must be a table")
    else:
        _reject_unknown_keys(rsync_tbl, frozenset({"args"}), f"{config_path} [rsync]")
        if "args" in rsync_tbl:
            rsync_args = _parse_str_list(f"{config_path}: rsync.args", rsync_tbl["args"])
            _validate_rsync_args(config_path, rsync_args)
        else:
            rsync_args = DEFAULT_RSYNC_ARGS

    notify = _parse_notify(data, config_path)

    return Profile(
        name=name,
        source=SourceSpec(path=source_path, uuid=source_uuid),
        target=TargetSpec(
            uuid=target_uuid,
            fstype=fstype,
            mount=target_mount,
            mount_options=mount_options,
            spindown=spindown,
        ),
        rsync_args=rsync_args,
        notify=notify,
    )


# ---------------------------------------------------------------------------
# System command and filesystem helpers
# ---------------------------------------------------------------------------


def _require_root() -> None:
    if os.geteuid() != 0:
        raise UdevRsyncError("must be run as root")


def _require_commands(commands: Sequence[str]) -> None:
    missing = [cmd for cmd in commands if shutil.which(cmd) is None]
    if missing:
        raise UdevRsyncError(f"required command(s) not installed: {', '.join(missing)}")


def _run_cmd(
    args: Sequence[str],
    *,
    check: bool = True,
    capture: bool = True,
) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            list(args),
            check=False,
            capture_output=capture,
            text=True,
            errors="replace",
        )
    except OSError as exc:
        raise UdevRsyncError(f"failed to execute {args[0]}: {exc}") from exc

    if check and result.returncode != 0:
        detail = ((result.stderr or "").strip() or (result.stdout or "").strip()) or f"exit code {result.returncode}"
        raise UdevRsyncError(f"command failed ({' '.join(args)}): {detail}")
    return result


def query_mounts(*, mountpoint: Path | None = None, source: str | None = None) -> list[MountInfo]:
    """Query active mounts via findmnt --json."""
    cmd = ["findmnt", "-J", "-l", "-o", "TARGET,SOURCE,UUID,FSTYPE"]
    if mountpoint is not None:
        cmd.extend(["--mountpoint", str(mountpoint)])
    if source is not None:
        cmd.extend(["--source", source])

    result = _run_cmd(cmd, check=False)
    stdout = (result.stdout or "").strip()
    stderr = (result.stderr or "").strip()

    # util-linux findmnt exits 1 with empty stdout/stderr when no mount matches.
    if result.returncode == 1 and not stdout and not stderr:
        return []
    if result.returncode != 0:
        detail = stderr or stdout or f"exit code {result.returncode}"
        raise UdevRsyncError(f"findmnt failed ({' '.join(cmd)}): {detail}")
    if not stdout:
        raise UdevRsyncError(f"findmnt returned empty output ({' '.join(cmd)})")

    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise UdevRsyncError(f"failed to parse findmnt output: {exc}") from exc

    filesystems = payload.get("filesystems") if isinstance(payload, dict) else None
    if not isinstance(filesystems, list):
        raise UdevRsyncError("unexpected findmnt JSON structure")

    mounts: list[MountInfo] = []
    for entry in filesystems:
        if not isinstance(entry, dict):
            continue
        target = entry.get("target")
        if not isinstance(target, str):
            continue
        raw_uuid = entry.get("uuid")
        mounts.append(
            MountInfo(
                target=Path(target),
                source=entry.get("source"),
                uuid=raw_uuid.lower() if isinstance(raw_uuid, str) and raw_uuid else None,
                fstype=entry.get("fstype"),
            )
        )
    return mounts


def _resolve_target_device(target: TargetSpec) -> str:
    """Resolve the unique block device matching target.uuid and verify its fstype."""
    result = _run_cmd(["blkid", "-t", f"UUID={target.uuid}", "-o", "device"], check=False)
    devices = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if result.returncode != 0 or not devices:
        raise UdevRsyncError(f"no block device found with target UUID {target.uuid}")
    if len(devices) > 1:
        raise UdevRsyncError(f"multiple block devices share target UUID {target.uuid}: {', '.join(devices)}")

    device = devices[0]
    fstype_result = _run_cmd(["blkid", "-s", "TYPE", "-o", "value", device], check=False)
    actual_fstype = fstype_result.stdout.strip()
    if actual_fstype != target.fstype:
        raise UdevRsyncError(
            f"target filesystem type mismatch on {device}: expected {target.fstype}, found {actual_fstype or 'unknown'}"
        )
    return device


def _unit_active_state(service_unit: str) -> str:
    result = _run_cmd(["systemctl", "show", "-p", "ActiveState", "--value", service_unit], check=False)
    if result.returncode != 0:
        return "unknown"
    return result.stdout.strip() or "unknown"


def _service_is_busy(service_unit: str) -> bool:
    return _unit_active_state(service_unit) in ACTIVE_UNIT_STATES


def _is_lock_held(lock_path: Path) -> bool:
    if not lock_path.exists():
        return False
    try:
        fd = os.open(lock_path, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# Runtime execution (mount -> rsync -> sync & unmount)
# ---------------------------------------------------------------------------


@contextmanager
def _exclusive_lock(lock_path: Path) -> Generator[bool, None, None]:
    """Acquire a non-blocking exclusive flock; yields False if already held."""
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:
        raise UdevRsyncError(f"cannot open lock file {lock_path}: {exc}") from exc

    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


def _raise_on_signal(signum: int, _frame: FrameType | None) -> None:
    raise SystemExit(128 + signum)


@contextmanager
def _handle_signals(handler: Any) -> Generator[None, None, None]:
    signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    previous = {sig: signal.getsignal(sig) for sig in signals}
    for sig in signals:
        signal.signal(sig, handler)
    try:
        yield
    finally:
        for sig, prev in previous.items():
            signal.signal(sig, prev)


def _same_device(left: str | None, right: str | None) -> bool:
    if not left or not right:
        return False
    if left == right:
        return True
    try:
        return Path(left).resolve(strict=False) == Path(right).resolve(strict=False)
    except OSError:
        return False


def _unmount_target(
    target: TargetSpec,
    logger: logging.Logger,
    *,
    expected_source: str | None = None,
) -> bool:
    """Sync and unmount target.mount if it currently holds target.uuid (or expected_source)."""
    try:
        mounts = query_mounts(mountpoint=target.mount)
    except UdevRsyncError as exc:
        logger.error("%s", exc)
        return False

    if not mounts:
        return True
    if len(mounts) != 1:
        found = ", ".join(m.uuid or "unknown" for m in mounts)
        logger.warning("not unmounting unexpected filesystem at %s (UUID: %s)", target.mount, found)
        return False

    mount = mounts[0]
    uuid_matches = mount.uuid == target.uuid
    source_matches = expected_source is not None and _same_device(mount.source, expected_source)
    if not uuid_matches and not source_matches:
        logger.warning("not unmounting unexpected filesystem at %s (UUID: %s)", target.mount, mount.uuid or "unknown")
        return False

    ok = True
    logger.info("syncing and unmounting %s", target.mount)
    try:
        sync_res = _run_cmd(["sync", "-f", str(target.mount)], check=False, capture=False)
        if sync_res.returncode != 0:
            logger.error("sync -f failed for %s (exit code %d)", target.mount, sync_res.returncode)
            ok = False
    except UdevRsyncError as exc:
        logger.error("%s", exc)
        ok = False

    for attempt in range(3):
        try:
            umount_res = _run_cmd(["umount", "--", str(target.mount)], check=False, capture=False)
        except UdevRsyncError as exc:
            logger.error("%s", exc)
            return False
        if umount_res.returncode == 0:
            logger.info("unmounted %s", target.mount)
            return ok
        if attempt < 2:
            time.sleep(1)

    logger.error("failed to unmount %s after 3 attempts", target.mount)
    return False


@contextmanager
def _mounted_target(target: TargetSpec, device: str, logger: logging.Logger) -> Generator[None, None, None]:
    """Mount target device, verify mount identity, and guarantee sync+unmount on exit."""
    mounted = False
    verified = False
    try:
        logger.info("mounting %s (%s) at %s", device, target.uuid, target.mount)
        _run_cmd(
            [
                "mount",
                "-t",
                target.fstype,
                "-o",
                target.mount_options_str,
                device,
                str(target.mount),
            ],
            check=True,
            capture=False,
        )
        mounted = True

        mounts = query_mounts(mountpoint=target.mount)
        if len(mounts) != 1 or mounts[0].uuid != target.uuid or mounts[0].fstype != target.fstype:
            raise UdevRsyncError(f"mounted filesystem at {target.mount} does not match profile target")
        verified = True

        yield
    except BaseException:
        if mounted:
            with _handle_signals(signal.SIG_IGN):
                _unmount_target(target, logger, expected_source=None if verified else device)
        raise
    else:
        with _handle_signals(signal.SIG_IGN):
            cleaned = _unmount_target(target, logger)
        if not cleaned:
            raise UdevRsyncError(f"failed to finalize target mount {target.mount}")


def _preflight_checks(profile: Profile) -> str:
    """Verify source and target preconditions; return the resolved target block device."""
    target_mount = profile.target.mount
    if target_mount.is_symlink() or not target_mount.is_dir():
        raise UdevRsyncError(f"target mount point is not a directory: {target_mount}")

    source_mounts = query_mounts(mountpoint=profile.source.path)
    if len(source_mounts) != 1:
        raise UdevRsyncError(f"source is not a single mounted filesystem: {profile.source.path}")
    if source_mounts[0].uuid != profile.source.uuid:
        raise UdevRsyncError(
            f"source UUID mismatch at {profile.source.path}: "
            f"expected {profile.source.uuid}, found {source_mounts[0].uuid or 'unknown'}"
        )

    if profile.has_delete:
        try:
            with os.scandir(profile.source.path) as entries:
                if next(entries, None) is None:
                    raise UdevRsyncError(
                        f"source filesystem is empty; refusing destructive sync: {profile.source.path}"
                    )
        except OSError as exc:
            raise UdevRsyncError(f"cannot read source directory {profile.source.path}: {exc}") from exc

    device = _resolve_target_device(profile.target)
    if query_mounts(source=device):
        raise UdevRsyncError(f"target device {device} ({profile.target.uuid}) is already mounted")
    if query_mounts(mountpoint=target_mount):
        raise UdevRsyncError(f"target mount point is already mounted: {target_mount}")
    return device


def _run_rsync(profile: Profile, logger: logging.Logger) -> int:
    command = [
        "rsync",
        *profile.rsync_args,
        "--",
        f"{profile.source.path}/",
        f"{profile.target.mount}/",
    ]
    logger.info("mirroring %s/ to %s/", profile.source.path, profile.target.mount)
    try:
        child = subprocess.Popen(command)
    except OSError as exc:
        raise UdevRsyncError(f"failed to start rsync: {exc}") from exc

    try:
        rc = child.wait()
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()

    if rc == 24:
        raise UdevRsyncError(
            "rsync partial transfer: some source files vanished during transfer (exit code 24)",
            exit_code=rc,
        )
    if rc != 0:
        raise UdevRsyncError(f"rsync failed with exit code {rc}", exit_code=rc)
    logger.info("mirror completed")
    return rc


def _format_duration(seconds: float) -> str:
    total = max(0, round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def _lsblk_json(args: Sequence[str]) -> list[dict[str, Any]]:
    res = _run_cmd(["lsblk", "-J", *args], check=False)
    if res.returncode != 0 or not res.stdout.strip():
        detail = (res.stderr or res.stdout or "").strip() or f"exit code {res.returncode}"
        raise UdevRsyncError(f"lsblk failed: {detail}")
    try:
        payload = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise UdevRsyncError(f"failed to parse lsblk output: {exc}") from exc
    devices = payload.get("blockdevices")
    if not isinstance(devices, list):
        raise UdevRsyncError("unexpected lsblk JSON structure")
    return [entry for entry in devices if isinstance(entry, dict)]


def _active_swap_devices(swaps_path: Path | None = None) -> set[str]:
    """Return active swap device paths listed in /proc/swaps."""
    path = PROC_SWAPS_PATH if swaps_path is None else swaps_path
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise UdevRsyncError(f"cannot read {path}: {exc}") from exc

    devices: set[str] = set()
    for line in lines[1:]:
        fields = line.split()
        if fields:
            devices.add(fields[0])
    return devices


def _spindown_device(device: str, logger: logging.Logger) -> SpindownResult:
    """Best-effort standby spindown for the whole disk backing `device`."""
    missing = [cmd for cmd in ("lsblk", "hdparm") if shutil.which(cmd) is None]
    if missing:
        detail = f"required command(s) not installed: {', '.join(missing)}"
        logger.warning("skipping spindown for %s: %s", device, detail)
        return SpindownResult(spun_down=False, detail=detail)

    try:
        dev_entries = _lsblk_json(["-d", "-o", "PATH,PKNAME,TYPE", device])
    except UdevRsyncError as exc:
        logger.warning("skipping spindown for %s: %s", device, exc)
        return SpindownResult(spun_down=False, detail=str(exc))

    if len(dev_entries) != 1:
        detail = f"could not inspect block device {device}"
        logger.warning("skipping spindown: %s", detail)
        return SpindownResult(spun_down=False, detail=detail)

    entry = dev_entries[0]
    dev_type = entry.get("type")
    if dev_type == "disk":
        disk = str(entry.get("path") or device)
    elif dev_type == "part":
        pkname = entry.get("pkname")
        if not isinstance(pkname, str) or not pkname or "/" in pkname:
            detail = f"cannot determine parent disk for {device}"
            logger.warning("skipping spindown: %s", detail)
            return SpindownResult(spun_down=False, detail=detail)
        disk = f"/dev/{pkname}"
    else:
        detail = f"unsupported block device type {dev_type or 'unknown'!r} for {device}"
        logger.warning("skipping spindown: %s", detail)
        return SpindownResult(spun_down=False, detail=detail)

    try:
        disk_entries = _lsblk_json(["-l", "-o", "PATH,TYPE,MOUNTPOINTS", disk])
    except UdevRsyncError as exc:
        logger.warning("skipping spindown for %s: %s", disk, exc)
        return SpindownResult(spun_down=False, detail=str(exc))

    if not disk_entries or disk_entries[0].get("type") != "disk" or not _same_device(disk_entries[0].get("path"), disk):
        detail = f"resolved parent {disk} is not a whole disk"
        logger.warning("skipping spindown: %s", detail)
        return SpindownResult(spun_down=False, detail=detail)

    disk_paths: list[str] = []
    active_mounts: list[str] = []
    dependents: list[str] = []
    for index, item in enumerate(disk_entries):
        item_path = item.get("path")
        if not isinstance(item_path, str) or not item_path:
            detail = f"incomplete lsblk output for {disk}"
            logger.warning("skipping spindown: %s", detail)
            return SpindownResult(spun_down=False, detail=detail)
        disk_paths.append(item_path)

        mountpoint = item.get("mountpoint")
        if mountpoint:
            active_mounts.append(str(mountpoint))
        mountpoints = item.get("mountpoints")
        if isinstance(mountpoints, list):
            for mp in mountpoints:
                if mp and str(mp) not in active_mounts:
                    active_mounts.append(str(mp))

        item_type = item.get("type")
        if index > 0 and item_type != "part":
            dependents.append(f"{item_path} ({item_type or 'unknown'})")
        if item.get("children"):
            dependents.append(f"{item_path} (children)")

    if active_mounts:
        detail = f"active mount(s) remain on {disk}: {', '.join(active_mounts)}"
        logger.warning("refusing to spin down %s: %s", disk, detail)
        return SpindownResult(spun_down=False, detail=detail)

    if dependents:
        detail = f"active dependent block device(s) remain on {disk}: {', '.join(dependents)}"
        logger.warning("refusing to spin down %s: %s", disk, detail)
        return SpindownResult(spun_down=False, detail=detail)

    try:
        active_swaps = _active_swap_devices()
    except UdevRsyncError as exc:
        logger.warning("skipping spindown for %s: %s", disk, exc)
        return SpindownResult(spun_down=False, detail=str(exc))

    matched_swaps = sorted(
        swap_dev for swap_dev in active_swaps if any(_same_device(swap_dev, dev_path) for dev_path in disk_paths)
    )
    if matched_swaps:
        detail = f"active swap device(s) remain on {disk}: {', '.join(matched_swaps)}"
        logger.warning("refusing to spin down %s: %s", disk, detail)
        return SpindownResult(spun_down=False, detail=detail)

    try:
        res = _run_cmd(["hdparm", "-y", disk], check=False)
    except UdevRsyncError as exc:
        logger.warning("hdparm -y %s failed: %s", disk, exc)
        return SpindownResult(spun_down=False, detail=str(exc))

    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip() or f"exit code {res.returncode}"
        logger.warning("hdparm -y %s failed: %s", disk, detail)
        return SpindownResult(spun_down=False, detail=detail)

    logger.info("spun down %s (standby)", disk)
    return SpindownResult(spun_down=True)


def _expand_notify_placeholders(arg: str, context: Mapping[str, str]) -> str:
    return NOTIFY_PLACEHOLDER_RE.sub(lambda match: context[match.group(1)], arg)


def _send_notify(profile: Profile, outcome: RunOutcome, logger: logging.Logger) -> None:
    """Invoke the optional [notify] command hook; never raises or alters run exit code."""
    notify = profile.notify
    if notify is None or outcome.status not in notify.on:
        return

    context = {
        "profile": profile.name,
        "status": outcome.status,
        "exit_code": str(outcome.exit_code),
        "duration": _format_duration(outcome.duration_seconds),
        "hostname": socket.gethostname(),
        "source": str(profile.source.path),
        "target_uuid": profile.target.uuid,
        "message": outcome.message,
    }
    argv = [_expand_notify_placeholders(arg, context) for arg in notify.command]
    env = os.environ.copy()
    env.update(notify.env)
    for key, value in context.items():
        env[f"UDEV_RSYNC_{key.upper()}"] = value

    # Never log full argv because notify.command may contain URLs or tokens.
    executable = argv[0]
    with _handle_signals(signal.SIG_IGN):
        try:
            result = subprocess.run(
                argv,
                check=False,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=notify.timeout,
                env=env,
            )
        except subprocess.TimeoutExpired:
            logger.warning("notification command %s timed out after %ds", executable, notify.timeout)
            return
        except OSError as exc:
            logger.warning("failed to execute notification command %s: %s", executable, exc)
            return

    if result.returncode != 0:
        logger.warning("notification command %s exited with code %d", executable, result.returncode)
    else:
        logger.info("notification sent via %s", executable)


def run_profile(
    profile_name: str,
    *,
    paths: SystemPaths = DEFAULT_PATHS,
    logger: logging.Logger | None = None,
) -> int:
    """Execute one mirror run for an installed profile."""
    validate_profile_name(profile_name)
    _require_root()
    _require_commands(RUNTIME_COMMANDS)

    log = logger or logging.getLogger(f"{APP_NAME}[{profile_name}]")
    profile = load_profile(paths.profile_path(profile_name), paths=paths)

    with _exclusive_lock(paths.lock_path(profile.name)) as acquired:
        if not acquired:
            log.info("another run is active; skipping duplicate trigger")
            return 0

        started_at = time.monotonic()
        warnings: list[str] = []
        spun_down = False
        try:
            device = _preflight_checks(profile)
            with _handle_signals(_raise_on_signal), _mounted_target(profile.target, device, log):
                _run_rsync(profile, log)

            if profile.target.spindown:
                spindown_res = _spindown_device(device, log)
                if spindown_res.spun_down:
                    spun_down = True
                elif spindown_res.detail:
                    warnings.append(f"spindown skipped/failed: {spindown_res.detail}")
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
            duration = time.monotonic() - started_at
            detail = f"aborted by signal {code - 128} (exit {code})" if code > 128 else f"aborted (exit {code})"
            outcome = RunOutcome(
                status="failure",
                exit_code=code,
                duration_seconds=duration,
                message=f"{profile.name}: mirror {detail} after {_format_duration(duration)}",
            )
            _send_notify(profile, outcome, log)
            raise
        except (UdevRsyncError, OSError) as exc:
            code = exc.exit_code if isinstance(exc, UdevRsyncError) else 1
            duration = time.monotonic() - started_at
            outcome = RunOutcome(
                status="failure",
                exit_code=code,
                duration_seconds=duration,
                message=f"{profile.name}: mirror failed after {_format_duration(duration)} (exit {code}): {exc}",
            )
            _send_notify(profile, outcome, log)
            raise

        duration = time.monotonic() - started_at
        summary = (
            f"{profile.name}: mirror completed in {_format_duration(duration)} "
            f"({profile.source.path} -> {profile.target.uuid})"
        )
        parts = [summary, "target unmounted"]
        if spun_down:
            parts.append("disk spun down")
        message = "; ".join(parts)
        if warnings:
            message = f"{message}; warnings: {'; '.join(warnings)}"

        outcome = RunOutcome(
            status="success",
            exit_code=0,
            duration_seconds=duration,
            message=message,
        )
        _send_notify(profile, outcome, log)
    return 0


# ---------------------------------------------------------------------------
# Profile management (check, list, install, remove)
# ---------------------------------------------------------------------------


def _ensure_root_dir(path: Path, mode: int) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, mode)
    os.chown(path, 0, 0)


def _missing_dirs(path: Path) -> list[Path]:
    """Return path and any missing ancestor directories in top-down creation order."""
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    missing.reverse()
    return missing


def _ensure_tracked_dir(path: Path, created_dirs: list[Path], *, mode: int | None = None) -> None:
    missing = _missing_dirs(path)
    try:
        if mode is not None:
            _ensure_root_dir(path, mode)
        else:
            path.mkdir(parents=True, exist_ok=True)
    finally:
        for directory in missing:
            if directory.exists() and directory not in created_dirs:
                created_dirs.append(directory)


def _write_atomic(path: Path, data: bytes, mode: int, *, uid: int = 0, gid: int = 0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(temp_path, mode)
        os.chown(temp_path, uid, gid)
        os.replace(temp_path, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temp_path.unlink()


@dataclass(frozen=True)
class _FileBackup:
    path: Path
    existed: bool
    data: bytes | None = None
    mode: int = 0o644
    uid: int = 0
    gid: int = 0


def _snapshot_file(path: Path, *, include_data: bool = True) -> _FileBackup:
    try:
        st = path.stat()
    except FileNotFoundError:
        return _FileBackup(path=path, existed=False)
    data = path.read_bytes() if include_data else None
    return _FileBackup(
        path=path,
        existed=True,
        data=data,
        mode=stat.S_IMODE(st.st_mode),
        uid=st.st_uid,
        gid=st.st_gid,
    )


def _rollback_install(
    backups: Sequence[_FileBackup],
    created_dirs: Sequence[Path],
    *,
    reload_daemons: bool,
) -> tuple[list[str], str | None]:
    file_errors: list[str] = []
    for backup in reversed(backups):
        try:
            if backup.existed:
                if backup.data is not None:
                    _write_atomic(backup.path, backup.data, backup.mode, uid=backup.uid, gid=backup.gid)
                else:
                    os.chmod(backup.path, backup.mode)
                    os.chown(backup.path, backup.uid, backup.gid)
            else:
                backup.path.unlink(missing_ok=True)
        except OSError as exc:
            file_errors.append(f"{backup.path}: {exc}")

    for directory in reversed(created_dirs):
        with contextlib.suppress(OSError):
            directory.rmdir()

    reload_error: str | None = None
    if reload_daemons:
        try:
            _reload_daemons()
        except (UdevRsyncError, OSError) as exc:
            reload_error = str(exc)

    return file_errors, reload_error


def _render_unit(paths: SystemPaths) -> str:
    return SERVICE_TEMPLATE.substitute(
        profile_dir=paths.profile_dir,
        python_bin=paths.python_bin,
        runtime_path=paths.runtime_path,
    )


def _render_udev_rule(profile: Profile, paths: SystemPaths) -> str:
    return UDEV_RULE_TEMPLATE.substitute(
        app_name=APP_NAME,
        profile=profile.name,
        target_uuid=profile.target.uuid,
        target_fstype=profile.target.fstype,
        service_unit=paths.service_unit(profile.name),
    )


def _render_device_dropin(device_unit: str) -> str:
    return DEVICE_DROPIN_TEMPLATE.substitute(device_unit=device_unit)


def _reload_daemons() -> None:
    _run_cmd(["systemctl", "daemon-reload"])
    _run_cmd(["udevadm", "control", "--reload"])


def _installed_profiles(paths: SystemPaths, *, exclude: str | None = None) -> list[Profile]:
    if not paths.profile_dir.is_dir():
        return []
    profiles: list[Profile] = []
    for path in sorted(paths.profile_dir.glob("*.toml")):
        name = profile_name_from_path(path)
        if name == exclude:
            continue
        profiles.append(load_profile(path, paths=paths))
    return profiles


def check_profile(
    config_file: Path,
    *,
    paths: SystemPaths = DEFAULT_PATHS,
    logger: logging.Logger | None = None,
) -> Profile:
    if not config_file.is_file():
        raise UdevRsyncError(f"profile file not found: {config_file}")
    profile = load_profile(config_file, paths=paths)
    log = logger or logging.getLogger(APP_NAME)
    log.info("profile %r is valid", profile.name)
    log.info("source: %s (%s)", profile.source.path, profile.source.uuid)
    log.info(
        "target: %s (%s, options=%s, spindown=%s) -> %s",
        profile.target.uuid,
        profile.target.fstype,
        profile.target.mount_options_str,
        "yes" if profile.target.spindown else "no",
        profile.target.mount,
    )
    log.info("rsync: %s", " ".join(profile.rsync_args))
    if profile.notify is not None:
        env_note = f", env={len(profile.notify.env)} var(s)" if profile.notify.env else ""
        log.info(
            "notify: on=%s, timeout=%ds, executable=%s (%d arg(s)%s)",
            ",".join(profile.notify.on),
            profile.notify.timeout,
            profile.notify.command[0],
            len(profile.notify.command) - 1,
            env_note,
        )
    return profile


def list_profiles(*, paths: SystemPaths = DEFAULT_PATHS) -> list[Profile]:
    profiles = _installed_profiles(paths)
    if not profiles:
        print(f"No profiles installed in {paths.profile_dir}")
        return profiles

    has_systemctl = shutil.which("systemctl") is not None
    for profile in profiles:
        state = _unit_active_state(paths.service_unit(profile.name)) if has_systemctl else "unknown"
        print(
            f"{profile.name}\t[{state}]\t{profile.source.path} -> "
            f"UUID={profile.target.uuid} ({profile.target.fstype}) @ {profile.target.mount}"
        )
    return profiles


def install_profile(
    config_file: Path,
    *,
    paths: SystemPaths = DEFAULT_PATHS,
    source_script: Path | None = None,
    logger: logging.Logger | None = None,
) -> Profile:
    _require_root()
    _require_commands(INSTALL_COMMANDS)
    if not config_file.is_file():
        raise UdevRsyncError(f"profile file not found: {config_file}")

    log = logger or logging.getLogger(APP_NAME)
    profile = load_profile(config_file, paths=paths)

    for existing in _installed_profiles(paths, exclude=profile.name):
        if existing.target.uuid == profile.target.uuid:
            raise UdevRsyncError(f"target UUID {profile.target.uuid} is already used by profile {existing.name!r}")
        if existing.target.mount == profile.target.mount:
            raise UdevRsyncError(
                f"target mount point {profile.target.mount} is already used by profile {existing.name!r}"
            )

    service_unit = paths.service_unit(profile.name)
    if _service_is_busy(service_unit) or _is_lock_held(paths.lock_path(profile.name)):
        raise UdevRsyncError(f"{service_unit} is currently running; wait for it to finish before updating")
    if query_mounts(mountpoint=profile.target.mount):
        raise UdevRsyncError(f"target mount point is currently mounted: {profile.target.mount}")

    # Resolve and render everything before modifying system files.
    escaped = _run_cmd(
        [
            "systemd-escape",
            "--path",
            "--suffix=device",
            f"/dev/disk/by-uuid/{profile.target.uuid}",
        ]
    )
    device_unit = escaped.stdout.strip()
    if not device_unit:
        raise UdevRsyncError("systemd-escape returned an empty device unit name")
    unit_text = _render_unit(paths)
    rule_text = _render_udev_rule(profile, paths)
    dropin_text = _render_device_dropin(device_unit)

    script_src = (source_script or Path(__file__)).resolve()
    if not script_src.is_file():
        raise UdevRsyncError(f"cannot locate runtime script to install: {script_src}")

    update_runtime = not (paths.runtime_path.exists() and paths.runtime_path.samefile(script_src))
    try:
        script_bytes = script_src.read_bytes() if update_runtime else None
    except OSError as exc:
        raise UdevRsyncError(f"cannot read {script_src}: {exc}") from exc

    config_dest = paths.profile_path(profile.name)
    update_config = not (config_dest.exists() and config_dest.samefile(config_file))
    try:
        config_bytes = config_file.read_bytes() if update_config else None
    except OSError as exc:
        raise UdevRsyncError(f"cannot read {config_file}: {exc}") from exc

    profile_mode = 0o600 if profile.notify is not None else 0o644
    rule_path = paths.udev_rule_path(profile.name)
    dropin_dir = paths.dropin_dir(profile.name)
    dropin_path = dropin_dir / "10-device.conf"

    backups: list[_FileBackup] = []
    created_dirs: list[Path] = []
    daemon_reload_attempted = False

    try:
        _ensure_tracked_dir(paths.profile_dir, created_dirs, mode=0o755)
        _ensure_tracked_dir(paths.runtime_dir, created_dirs, mode=0o755)
        _ensure_tracked_dir(paths.udev_rule_dir, created_dirs)
        _ensure_tracked_dir(paths.systemd_unit_dir, created_dirs)
        _ensure_tracked_dir(profile.target.mount, created_dirs, mode=0o700)

        if script_bytes is not None:
            backups.append(_snapshot_file(paths.runtime_path))
            _write_atomic(paths.runtime_path, script_bytes, 0o755)

        if config_bytes is not None:
            backups.append(_snapshot_file(config_dest))
            _write_atomic(config_dest, config_bytes, profile_mode)
        else:
            backups.append(_snapshot_file(config_dest, include_data=False))
            os.chmod(config_dest, profile_mode)
            os.chown(config_dest, 0, 0)

        backups.append(_snapshot_file(paths.unit_template_path))
        _write_atomic(paths.unit_template_path, unit_text.encode("utf-8"), 0o644)

        backups.append(_snapshot_file(rule_path))
        _write_atomic(rule_path, rule_text.encode("utf-8"), 0o644)

        _ensure_tracked_dir(dropin_dir, created_dirs, mode=0o755)
        backups.append(_snapshot_file(dropin_path))
        _write_atomic(dropin_path, dropin_text.encode("utf-8"), 0o644)

        daemon_reload_attempted = True
        _reload_daemons()
    except (UdevRsyncError, OSError) as exc:
        if backups or created_dirs or daemon_reload_attempted:
            file_errors, reload_error = _rollback_install(backups, created_dirs, reload_daemons=daemon_reload_attempted)
            if file_errors:
                touched = ", ".join(str(backup.path) for backup in backups) or "none"
                reload_note = f"; daemon reload failed: {reload_error}" if reload_error else ""
                raise UdevRsyncError(
                    f"installation of profile {profile.name!r} failed ({exc}); "
                    f"rollback incomplete ({'; '.join(file_errors)}{reload_note}); "
                    f"paths that may remain modified: {touched}"
                ) from exc
            if reload_error:
                raise UdevRsyncError(
                    f"installation of profile {profile.name!r} failed ({exc}); "
                    f"modified files were rolled back, but daemon reload failed ({reload_error})"
                ) from exc
            log.warning(
                "installation of profile %r failed; rolled back %d modified file(s)", profile.name, len(backups)
            )
        raise

    if profile.target.spindown and shutil.which("hdparm") is None:
        log.warning("target.spindown is enabled, but 'hdparm' was not found in PATH")
    if profile.notify is not None and shutil.which(profile.notify.command[0]) is None:
        log.warning("notify.command executable not found in PATH: %s", profile.notify.command[0])

    log.info("installed profile %r", profile.name)
    log.info("config: %s", config_dest)
    log.info("udev rule: %s", rule_path)
    log.info("mount point: %s", profile.target.mount)
    log.info("test with: systemctl start %s", service_unit)
    return profile


def remove_profile(
    profile_name: str,
    *,
    paths: SystemPaths = DEFAULT_PATHS,
    logger: logging.Logger | None = None,
) -> None:
    _require_root()
    _require_commands(REMOVE_COMMANDS)
    validate_profile_name(profile_name)

    log = logger or logging.getLogger(APP_NAME)
    service_unit = paths.service_unit(profile_name)
    if _service_is_busy(service_unit) or _is_lock_held(paths.lock_path(profile_name)):
        raise UdevRsyncError(f"{service_unit} is currently running; wait for it to finish before removing")

    config_path = paths.profile_path(profile_name)
    if not config_path.is_file():
        raise UdevRsyncError(f"profile is not installed: {profile_name}")

    profile = load_profile(config_path, paths=paths)
    active_mounts = query_mounts(mountpoint=profile.target.mount)
    if active_mounts:
        sources = ", ".join(m.source or m.uuid or "unknown" for m in active_mounts)
        raise UdevRsyncError(
            f"target mount point {profile.target.mount} is still mounted ({sources}); "
            f"unmount it before removing profile {profile_name!r}"
        )

    uuid_mounts = query_mounts(source=f"UUID={profile.target.uuid}")
    if uuid_mounts:
        targets = ", ".join(str(m.target) for m in uuid_mounts)
        raise UdevRsyncError(
            f"target filesystem {profile.target.uuid} is still mounted at {targets}; "
            f"unmount it before removing profile {profile_name!r}"
        )

    config_path.unlink()
    paths.udev_rule_path(profile_name).unlink(missing_ok=True)
    dropin_dir = paths.dropin_dir(profile_name)
    (dropin_dir / "10-device.conf").unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        dropin_dir.rmdir()

    remaining = sorted(paths.profile_dir.glob("*.toml")) if paths.profile_dir.is_dir() else []
    if not remaining:
        paths.unit_template_path.unlink(missing_ok=True)
        paths.runtime_path.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            paths.runtime_dir.rmdir()

    _reload_daemons()

    log.info("removed profile %r", profile_name)
    if not remaining:
        log.info("removed shared runtime and unit template (no profiles remain)")
    log.info("if the target disk is attached, unplug and replug it to clear existing udev properties")


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=Path(sys.argv[0]).name,
        description="Mirror a source filesystem to a dedicated target disk via udev + systemd + rsync.",
        epilog=(
            "Target disks must already be formatted with target.fstype (default: xfs); "
            "this tool never partitions or formats disks."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_check = subparsers.add_parser("check", help="validate a <profile>.toml file without modifying the system")
    p_check.add_argument("profile_file", type=Path, help="path to <profile>.toml")

    subparsers.add_parser("list", help="list installed profiles and their systemd state")

    p_install = subparsers.add_parser("install", help="install or update a profile (requires root)")
    p_install.add_argument("profile_file", type=Path, help="path to <profile>.toml")

    p_remove = subparsers.add_parser(
        "remove",
        help="remove a profile; removes shared unit/runtime on last removal (requires root)",
    )
    p_remove.add_argument("profile", help="installed profile name")

    p_run = subparsers.add_parser("run", help="run mirror for an installed profile (requires root)")
    p_run.add_argument("profile", help="installed profile name")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(name)s: %(levelname)s: %(message)s")
    args = build_parser().parse_args(argv)

    logger = logging.getLogger(f"{APP_NAME}[{args.profile}]" if args.command == "run" else APP_NAME)
    try:
        match args.command:
            case "check":
                check_profile(args.profile_file, logger=logger)
            case "list":
                list_profiles()
            case "install":
                install_profile(args.profile_file, logger=logger)
            case "remove":
                remove_profile(args.profile, logger=logger)
            case "run":
                return run_profile(args.profile, logger=logger)
    except (UdevRsyncError, OSError) as exc:
        logger.error("%s", exc)
        return exc.exit_code if isinstance(exc, UdevRsyncError) else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
