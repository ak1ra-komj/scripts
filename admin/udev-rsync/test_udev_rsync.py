"""Unit tests for udev_rsync."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import udev_rsync as ur

SRC_UUID = "01234567-89ab-4cde-8f01-23456789abcd"
TGT_UUID = "fedcba98-7654-4321-8fed-cba987654321"
TGT_UUID_2 = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


def _make_paths(root: Path) -> ur.SystemPaths:
    return ur.SystemPaths(
        profile_dir=root / "etc" / "udev-rsync" / "profiles",
        mount_base=root / "mnt" / "udev-rsync",
        udev_rule_dir=root / "etc" / "udev" / "rules.d",
        systemd_unit_dir=root / "etc" / "systemd" / "system",
        runtime_dir=root / "usr" / "local" / "libexec" / "udev-rsync",
        lock_dir=root / "run" / "lock",
        python_bin=Path("/usr/bin/python3"),
    )


def _write_toml(directory: Path, name: str, content: str) -> Path:
    path = directory / name
    path.write_text(content, encoding="utf-8")
    return path


def _completed(
    args: list[str], *, returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=args, returncode=returncode, stdout=stdout, stderr=stderr)


class ProfileLoadingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.paths = _make_paths(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_minimal_profile_defaults_and_uuid_normalization(self) -> None:
        cfg = _write_toml(
            self.root,
            "data.toml",
            f"""
            [source]
            path = "/mnt/data"
            uuid = "{SRC_UUID.upper()}"

            [target]
            uuid = "{TGT_UUID.upper()}"
            """,
        )
        profile = ur.load_profile(cfg, paths=self.paths)
        self.assertEqual(profile.name, "data")
        self.assertEqual(profile.source.path, Path("/mnt/data"))
        self.assertEqual(profile.source.uuid, SRC_UUID)
        self.assertEqual(profile.target.uuid, TGT_UUID)
        self.assertEqual(profile.target.fstype, "xfs")
        self.assertEqual(profile.target.mount, self.paths.default_mount("data"))
        self.assertEqual(profile.target.mount_options, ur.DEFAULT_MOUNT_OPTIONS)
        self.assertEqual(profile.rsync_args, ur.DEFAULT_RSYNC_ARGS)
        self.assertTrue(profile.has_delete)

    def test_custom_options_and_spaces_in_rsync_args(self) -> None:
        cfg = _write_toml(
            self.root,
            "archive_01.toml",
            f"""
            [source]
            path = "/srv/media"
            uuid = "{SRC_UUID}"

            [target]
            uuid = "{TGT_UUID}"
            fstype = "ext4"
            mount = "/mnt/custom-archive"
            mount_options = ["noatime", "ro"]

            [rsync]
            args = ["--archive", "--exclude=My Cache Dir", "--stats"]
            """,
        )
        profile = ur.load_profile(cfg, paths=self.paths)
        self.assertEqual(profile.target.fstype, "ext4")
        self.assertEqual(profile.target.mount, Path("/mnt/custom-archive"))
        self.assertEqual(profile.target.mount_options_str, "noatime,ro")
        self.assertEqual(profile.rsync_args, ("--archive", "--exclude=My Cache Dir", "--stats"))
        self.assertFalse(profile.has_delete)

    def test_rejects_invalid_filenames(self) -> None:
        for bad in ("data.conf", ".toml", "-bad.toml", "Bad.toml", "a.b.toml", f"{'a' * 33}.toml"):
            with self.subTest(filename=bad), self.assertRaises(ur.ConfigError):
                ur.profile_name_from_path(self.root / bad)

    def test_rejects_same_source_and_target_uuid_ignoring_case(self) -> None:
        cfg = _write_toml(
            self.root,
            "dup.toml",
            f"""
            [source]
            path = "/mnt/data"
            uuid = "{SRC_UUID}"

            [target]
            uuid = "{SRC_UUID.upper()}"
            """,
        )
        with self.assertRaisesRegex(ur.ConfigError, "must differ"):
            ur.load_profile(cfg, paths=self.paths)

    def test_rejects_unknown_keys(self) -> None:
        cfg = _write_toml(
            self.root,
            "badkey.toml",
            f"""
            [source]
            path = "/mnt/data"
            uuid = "{SRC_UUID}"

            [target]
            uuid = "{TGT_UUID}"
            fs_type = "xfs"
            """,
        )
        with self.assertRaisesRegex(ur.ConfigError, "unknown key"):
            ur.load_profile(cfg, paths=self.paths)

    def test_rejects_overlapping_paths(self) -> None:
        for src, dst in (
            ("/mnt/data", "/mnt/data"),
            ("/mnt/data", "/mnt/data/sub"),
            ("/mnt/data/sub", "/mnt/data"),
        ):
            with self.subTest(src=src, dst=dst):
                cfg = _write_toml(
                    self.root,
                    "overlap.toml",
                    f"""
                    [source]
                    path = "{src}"
                    uuid = "{SRC_UUID}"

                    [target]
                    uuid = "{TGT_UUID}"
                    mount = "{dst}"
                    """,
                )
                with self.assertRaisesRegex(ur.ConfigError, "must not overlap"):
                    ur.load_profile(cfg, paths=self.paths)

    def test_rejects_non_canonical_paths_and_double_dash_in_rsync_args(self) -> None:
        for bad_path in ("/", "relative/path", "/mnt/data/", "/mnt/data/../other"):
            with self.subTest(bad_path=bad_path):
                cfg = _write_toml(
                    self.root,
                    "badpath.toml",
                    f"""
                    [source]
                    path = "{bad_path}"
                    uuid = "{SRC_UUID}"

                    [target]
                    uuid = "{TGT_UUID}"
                    """,
                )
                with self.assertRaises(ur.ConfigError):
                    ur.load_profile(cfg, paths=self.paths)

        cfg = _write_toml(
            self.root,
            "doubledash.toml",
            f"""
            [source]
            path = "/mnt/data"
            uuid = "{SRC_UUID}"

            [target]
            uuid = "{TGT_UUID}"

            [rsync]
            args = ["--archive", "--"]
            """,
        )
        with self.assertRaisesRegex(ur.ConfigError, "must not contain '--'"):
            ur.load_profile(cfg, paths=self.paths)

    def test_rejects_invalid_mount_options(self) -> None:
        cfg = _write_toml(
            self.root,
            "badopt.toml",
            f"""
            [source]
            path = "/mnt/data"
            uuid = "{SRC_UUID}"

            [target]
            uuid = "{TGT_UUID}"
            mount_options = ["noatime,nodev"]
            """,
        )
        with self.assertRaisesRegex(ur.ConfigError, "invalid target.mount_options"):
            ur.load_profile(cfg, paths=self.paths)


class TemplateAndSystemQueryTests(unittest.TestCase):
    def test_templates_preserve_systemd_and_udev_syntax(self) -> None:
        paths = ur.SystemPaths()
        profile = ur.Profile(
            name="data",
            source=ur.SourceSpec(path=Path("/mnt/data"), uuid=SRC_UUID),
            target=ur.TargetSpec(
                uuid=TGT_UUID,
                fstype="xfs",
                mount=paths.default_mount("data"),
                mount_options=ur.DEFAULT_MOUNT_OPTIONS,
            ),
            rsync_args=ur.DEFAULT_RSYNC_ARGS,
        )

        unit = ur._render_unit(paths)
        self.assertIn("ConditionPathExists=/etc/udev-rsync/profiles/%i.toml", unit)
        self.assertIn("ExecStart=/usr/bin/python3 -B /usr/local/libexec/udev-rsync/udev_rsync.py run %i", unit)

        rule = ur._render_udev_rule(profile, paths)
        self.assertIn(f'ACTION=="add|change", SUBSYSTEM=="block", ENV{{ID_FS_UUID}}=="{TGT_UUID}"', rule)
        self.assertIn('ENV{UDISKS_IGNORE}="1"', rule)
        self.assertIn('ACTION=="add", SUBSYSTEM=="block"', rule)
        self.assertIn('ENV{SYSTEMD_WANTS}+="udev-rsync@data.service"', rule)

        dropin = ur._render_device_dropin("dev-disk-by\\x2duuid-test.device")
        self.assertIn("BindsTo=dev-disk-by\\x2duuid-test.device", dropin)

    def test_query_mounts_parses_findmnt_json(self) -> None:
        payload = json.dumps(
            {
                "filesystems": [
                    {
                        "target": "/mnt/data",
                        "source": "/dev/sda1",
                        "uuid": SRC_UUID.upper(),
                        "fstype": "xfs",
                    }
                ]
            }
        )
        with mock.patch.object(ur, "_run_cmd", return_value=_completed(["findmnt"], stdout=payload)):
            mounts = ur.query_mounts(mountpoint=Path("/mnt/data"))

        self.assertEqual(len(mounts), 1)
        self.assertEqual(mounts[0].target, Path("/mnt/data"))
        self.assertEqual(mounts[0].uuid, SRC_UUID)
        self.assertEqual(mounts[0].fstype, "xfs")

    def test_resolve_target_device_rejects_duplicate_uuids(self) -> None:
        target = ur.TargetSpec(
            uuid=TGT_UUID,
            fstype="xfs",
            mount=Path("/mnt/udev-rsync/data"),
            mount_options=ur.DEFAULT_MOUNT_OPTIONS,
        )
        with (
            mock.patch.object(
                ur,
                "_run_cmd",
                return_value=_completed(["blkid"], stdout="/dev/sdb1\n/dev/sdc1\n"),
            ),
            self.assertRaisesRegex(ur.UdevRsyncError, "multiple block devices"),
        ):
            ur._resolve_target_device(target)

    def test_service_is_busy_handles_oneshot_activating_state(self) -> None:
        for state, expected in (
            ("active", True),
            ("activating", True),
            ("reloading", True),
            ("deactivating", True),
            ("inactive", False),
            ("failed", False),
        ):
            with (
                self.subTest(state=state),
                mock.patch.object(ur, "_run_cmd", return_value=_completed(["systemctl"], stdout=f"{state}\n")),
            ):
                self.assertEqual(ur._service_is_busy("udev-rsync@data.service"), expected)


class InstallAndRemoveTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.paths = _make_paths(self.root)
        self.fake_script = self.root / "udev_rsync.py"
        self.fake_script.write_text("#!/usr/bin/python3 -B\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _mock_system_cmd(self, args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["systemctl", "show"]:
            return _completed(args, stdout="inactive\n")
        if args[0] == "systemd-escape":
            return _completed(args, stdout="dev-disk-by\\x2duuid-mock.device\n")
        return _completed(args)

    def test_install_and_remove_lifecycle(self) -> None:
        cfg1 = _write_toml(
            self.root,
            "data.toml",
            f"""
            [source]
            path = "/mnt/data"
            uuid = "{SRC_UUID}"

            [target]
            uuid = "{TGT_UUID}"
            """,
        )
        cfg2 = _write_toml(
            self.root,
            "photos.toml",
            f"""
            [source]
            path = "/mnt/photos"
            uuid = "{SRC_UUID}"

            [target]
            uuid = "{TGT_UUID_2}"
            """,
        )

        with (
            mock.patch.object(ur, "_require_root"),
            mock.patch.object(ur, "_require_commands"),
            mock.patch.object(ur.os, "chown"),
            mock.patch.object(ur, "query_mounts", return_value=[]),
            mock.patch.object(ur, "_run_cmd", side_effect=self._mock_system_cmd),
        ):
            ur.install_profile(cfg1, paths=self.paths, source_script=self.fake_script)
            ur.install_profile(cfg2, paths=self.paths, source_script=self.fake_script)

            self.assertTrue(self.paths.profile_path("data").is_file())
            self.assertTrue(self.paths.runtime_path.is_file())
            self.assertTrue(self.paths.unit_template_path.is_file())
            self.assertTrue(self.paths.udev_rule_path("data").is_file())
            self.assertTrue((self.paths.dropin_dir("data") / "10-device.conf").is_file())
            self.assertTrue(self.paths.default_mount("data").is_dir())

            # Removing first profile keeps shared runtime and unit template.
            ur.remove_profile("data", paths=self.paths)
            self.assertFalse(self.paths.profile_path("data").exists())
            self.assertFalse(self.paths.udev_rule_path("data").exists())
            self.assertTrue(self.paths.unit_template_path.is_file())
            self.assertTrue(self.paths.runtime_path.is_file())

            # Removing last profile cleans up shared runtime and unit template.
            ur.remove_profile("photos", paths=self.paths)
            self.assertFalse(self.paths.unit_template_path.exists())
            self.assertFalse(self.paths.runtime_path.exists())

    def test_install_rejects_uuid_conflict_and_busy_service(self) -> None:
        cfg1 = _write_toml(
            self.root,
            "data.toml",
            f"""
            [source]
            path = "/mnt/data"
            uuid = "{SRC_UUID}"

            [target]
            uuid = "{TGT_UUID}"
            """,
        )
        cfg_conflict = _write_toml(
            self.root,
            "other.toml",
            f"""
            [source]
            path = "/mnt/other"
            uuid = "{SRC_UUID}"

            [target]
            uuid = "{TGT_UUID.upper()}"
            """,
        )

        with (
            mock.patch.object(ur, "_require_root"),
            mock.patch.object(ur, "_require_commands"),
            mock.patch.object(ur.os, "chown"),
            mock.patch.object(ur, "query_mounts", return_value=[]),
            mock.patch.object(ur, "_run_cmd", side_effect=self._mock_system_cmd),
        ):
            ur.install_profile(cfg1, paths=self.paths, source_script=self.fake_script)
            with self.assertRaisesRegex(ur.UdevRsyncError, "already used by profile 'data'"):
                ur.install_profile(cfg_conflict, paths=self.paths, source_script=self.fake_script)

        # Updating while unit is activating must be blocked.
        with (
            mock.patch.object(ur, "_require_root"),
            mock.patch.object(ur, "_require_commands"),
            mock.patch.object(ur, "_unit_active_state", return_value="activating"),
            self.assertRaisesRegex(ur.UdevRsyncError, "currently running"),
        ):
            ur.install_profile(cfg1, paths=self.paths, source_script=self.fake_script)


class RuntimeExecutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.paths = _make_paths(self.root)
        self.source_dir = self.root / "src"
        self.source_dir.mkdir()
        (self.source_dir / "file.txt").write_text("hello", encoding="utf-8")
        self.target_mount = self.paths.default_mount("data")
        self.target_mount.mkdir(parents=True)
        self.paths.profile_dir.mkdir(parents=True)
        _write_toml(
            self.paths.profile_dir,
            "data.toml",
            f"""
            [source]
            path = "{self.source_dir}"
            uuid = "{SRC_UUID}"

            [target]
            uuid = "{TGT_UUID}"
            mount = "{self.target_mount}"
            """,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_duplicate_trigger_skips_when_lock_is_held(self) -> None:
        lock_path = self.paths.lock_path("data")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with (
                mock.patch.object(ur, "_require_root"),
                mock.patch.object(ur, "_require_commands"),
                mock.patch.object(ur, "_preflight_checks") as preflight,
            ):
                rc = ur.run_profile("data", paths=self.paths, logger=logging.getLogger("test"))
            self.assertEqual(rc, 0)
            preflight.assert_not_called()
        finally:
            os.close(fd)

    def test_is_lock_held_detects_active_and_released_lock(self) -> None:
        lock_path = self.paths.lock_path("data")
        self.assertFalse(ur._is_lock_held(lock_path))
        with ur._exclusive_lock(lock_path) as acquired:
            self.assertTrue(acquired)
            self.assertTrue(ur._is_lock_held(lock_path))
        self.assertFalse(ur._is_lock_held(lock_path))

    def test_rsync_failure_still_unmounts_and_preserves_exit_code(self) -> None:
        mounted = False

        def fake_query_mounts(*, mountpoint: Path | None = None, source: str | None = None) -> list[ur.MountInfo]:
            if mountpoint == self.source_dir:
                return [ur.MountInfo(target=self.source_dir, source="/dev/sda1", uuid=SRC_UUID, fstype="xfs")]
            if source == "/dev/sdb1":
                return (
                    [ur.MountInfo(target=self.target_mount, source="/dev/sdb1", uuid=TGT_UUID, fstype="xfs")]
                    if mounted
                    else []
                )
            if mountpoint == self.target_mount:
                return (
                    [ur.MountInfo(target=self.target_mount, source="/dev/sdb1", uuid=TGT_UUID, fstype="xfs")]
                    if mounted
                    else []
                )
            return []

        def fake_run_cmd(
            args: list[str], *, check: bool = True, capture: bool = True
        ) -> subprocess.CompletedProcess[str]:
            nonlocal mounted
            if args[0] == "mount":
                mounted = True
                return _completed(args)
            if args[0] == "sync":
                return _completed(args)
            if args[0] == "umount":
                # Even if umount fails, original rsync error must not be masked.
                return _completed(args, returncode=1)
            return _completed(args)

        fake_popen = mock.MagicMock()
        fake_popen.wait.return_value = 23
        fake_popen.poll.return_value = 23

        with (
            mock.patch.object(ur, "_require_root"),
            mock.patch.object(ur, "_require_commands"),
            mock.patch.object(ur, "_resolve_target_device", return_value="/dev/sdb1"),
            mock.patch.object(ur, "query_mounts", side_effect=fake_query_mounts),
            mock.patch.object(ur, "_run_cmd", side_effect=fake_run_cmd),
            mock.patch.object(ur.subprocess, "Popen", return_value=fake_popen),
            mock.patch.object(ur.time, "sleep"),
        ):
            with self.assertRaises(ur.UdevRsyncError) as ctx:
                ur.run_profile("data", paths=self.paths, logger=logging.getLogger("test"))
            self.assertEqual(ctx.exception.exit_code, 23)

    def test_rsync_exit_24_and_clean_unmount_succeeds(self) -> None:
        mounted = False

        def fake_query_mounts(*, mountpoint: Path | None = None, source: str | None = None) -> list[ur.MountInfo]:
            if mountpoint == self.source_dir:
                return [ur.MountInfo(target=self.source_dir, source="/dev/sda1", uuid=SRC_UUID, fstype="xfs")]
            if mountpoint == self.target_mount:
                return (
                    [ur.MountInfo(target=self.target_mount, source="/dev/sdb1", uuid=TGT_UUID, fstype="xfs")]
                    if mounted
                    else []
                )
            return []

        def fake_run_cmd(
            args: list[str], *, check: bool = True, capture: bool = True
        ) -> subprocess.CompletedProcess[str]:
            nonlocal mounted
            if args[0] == "mount":
                mounted = True
            elif args[0] == "umount":
                mounted = False
            return _completed(args)

        fake_popen = mock.MagicMock()
        fake_popen.wait.return_value = 24
        fake_popen.poll.return_value = 24

        with (
            mock.patch.object(ur, "_require_root"),
            mock.patch.object(ur, "_require_commands"),
            mock.patch.object(ur, "_resolve_target_device", return_value="/dev/sdb1"),
            mock.patch.object(ur, "query_mounts", side_effect=fake_query_mounts),
            mock.patch.object(ur, "_run_cmd", side_effect=fake_run_cmd),
            mock.patch.object(ur.subprocess, "Popen", return_value=fake_popen),
        ):
            rc = ur.run_profile("data", paths=self.paths, logger=logging.getLogger("test"))
        self.assertEqual(rc, 0)
        self.assertFalse(mounted)

    def test_signal_terminates_rsync_and_unmounts_under_sig_ign(self) -> None:
        mounted = False
        unmount_sigterm_handler: object = None

        def fake_query_mounts(*, mountpoint: Path | None = None, source: str | None = None) -> list[ur.MountInfo]:
            if mountpoint == self.source_dir:
                return [ur.MountInfo(target=self.source_dir, source="/dev/sda1", uuid=SRC_UUID, fstype="xfs")]
            if mountpoint == self.target_mount:
                return (
                    [ur.MountInfo(target=self.target_mount, source="/dev/sdb1", uuid=TGT_UUID, fstype="xfs")]
                    if mounted
                    else []
                )
            return []

        def fake_run_cmd(
            args: list[str], *, check: bool = True, capture: bool = True
        ) -> subprocess.CompletedProcess[str]:
            nonlocal mounted, unmount_sigterm_handler
            if args[0] == "mount":
                mounted = True
            elif args[0] == "umount":
                unmount_sigterm_handler = signal.getsignal(signal.SIGTERM)
                mounted = False
            return _completed(args)

        fake_popen = mock.MagicMock()
        fake_popen.wait.side_effect = [SystemExit(143), 0]
        fake_popen.poll.return_value = None

        with (
            mock.patch.object(ur, "_require_root"),
            mock.patch.object(ur, "_require_commands"),
            mock.patch.object(ur, "_resolve_target_device", return_value="/dev/sdb1"),
            mock.patch.object(ur, "query_mounts", side_effect=fake_query_mounts),
            mock.patch.object(ur, "_run_cmd", side_effect=fake_run_cmd),
            mock.patch.object(ur.subprocess, "Popen", return_value=fake_popen),
            self.assertRaises(SystemExit) as ctx,
        ):
            ur.run_profile("data", paths=self.paths, logger=logging.getLogger("test"))

        self.assertEqual(ctx.exception.code, 143)
        fake_popen.terminate.assert_called_once()
        self.assertEqual(unmount_sigterm_handler, signal.SIG_IGN)
        self.assertFalse(mounted)

    def test_unmount_refuses_unexpected_uuid(self) -> None:
        target = ur.TargetSpec(
            uuid=TGT_UUID,
            fstype="xfs",
            mount=self.target_mount,
            mount_options=ur.DEFAULT_MOUNT_OPTIONS,
        )
        unexpected = [ur.MountInfo(target=self.target_mount, source="/dev/sdc1", uuid=TGT_UUID_2, fstype="xfs")]
        with (
            mock.patch.object(ur, "query_mounts", return_value=unexpected),
            mock.patch.object(ur, "_run_cmd") as run_cmd,
        ):
            ok = ur._unmount_target(target, logging.getLogger("test"))
        self.assertFalse(ok)
        run_cmd.assert_not_called()


if __name__ == "__main__":
    unittest.main()
