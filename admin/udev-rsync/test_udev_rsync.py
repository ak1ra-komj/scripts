"""Unit tests for udev_rsync."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import signal
import stat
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

    def test_rejects_unsafe_rsync_args_including_option_value_variants(self) -> None:
        for bad_arg in (
            "--remove-source-files",
            "--remove-source-files=1",
            "--remove-sent-files",
            "--remove-sent-files=yes",
        ):
            with self.subTest(bad_arg=bad_arg):
                cfg = _write_toml(
                    self.root,
                    "unsafe_rsync.toml",
                    f"""
                    [source]
                    path = "/mnt/data"
                    uuid = "{SRC_UUID}"

                    [target]
                    uuid = "{TGT_UUID}"

                    [rsync]
                    args = ["--archive", "{bad_arg}"]
                    """,
                )
                with self.assertRaisesRegex(ur.ConfigError, "unsafe option"):
                    ur.load_profile(cfg, paths=self.paths)

    def test_has_delete_detection_variants(self) -> None:
        delete_args = (
            "--delete",
            "--del",
            "--delete-before",
            "--delete-during",
            "--delete-delay",
            "--delete-after",
            "--delete-excluded",
            "--delete-missing-args",
            "--delete=1",
            "--del=1",
        )
        for arg in delete_args:
            with self.subTest(arg=arg):
                profile = ur.Profile(
                    name="data",
                    source=ur.SourceSpec(path=Path("/mnt/data"), uuid=SRC_UUID),
                    target=ur.TargetSpec(
                        uuid=TGT_UUID,
                        fstype="xfs",
                        mount=self.paths.default_mount("data"),
                        mount_options=ur.DEFAULT_MOUNT_OPTIONS,
                    ),
                    rsync_args=("--archive", arg),
                )
                self.assertTrue(profile.has_delete)

        non_delete_profile = ur.Profile(
            name="data",
            source=ur.SourceSpec(path=Path("/mnt/data"), uuid=SRC_UUID),
            target=ur.TargetSpec(
                uuid=TGT_UUID,
                fstype="xfs",
                mount=self.paths.default_mount("data"),
                mount_options=ur.DEFAULT_MOUNT_OPTIONS,
            ),
            rsync_args=("--archive", "--max-delete=100", "--bwlimit=50000", "--stats"),
        )
        self.assertFalse(non_delete_profile.has_delete)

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

    def test_spindown_and_notify_parsing_and_validation(self) -> None:
        cfg = _write_toml(
            self.root,
            "notify.toml",
            f"""
            [source]
            path = "/mnt/data"
            uuid = "{SRC_UUID}"

            [target]
            uuid = "{TGT_UUID}"
            spindown = true

            [notify]
            command = ["apprise", "-t", "{{profile}}: {{status}}", "-b", "{{message}}", "tgram://tok/chat"]
            on = ["failure", "success", "failure"]
            timeout = 45
            env = {{ HTTP_PROXY = "http://127.0.0.1:7890", HTTPS_PROXY = "http://127.0.0.1:7890" }}
            """,
        )
        profile = ur.load_profile(cfg, paths=self.paths)
        self.assertTrue(profile.target.spindown)
        self.assertIsNotNone(profile.notify)
        assert profile.notify is not None
        self.assertEqual(profile.notify.on, ("failure", "success"))
        self.assertEqual(profile.notify.timeout, 45)
        self.assertEqual(profile.notify.command[0], "apprise")
        self.assertEqual(
            profile.notify.env,
            (("HTTP_PROXY", "http://127.0.0.1:7890"), ("HTTPS_PROXY", "http://127.0.0.1:7890")),
        )

        base_cfg = f'[source]\npath = "/mnt/data"\nuuid = "{SRC_UUID}"\n[target]\nuuid = "{TGT_UUID}"\n'
        bad_cases = [
            ("spindown_str.toml", f'{base_cfg}spindown = "yes"\n', "target.spindown must be a boolean"),
            (
                "notify_bad_on.toml",
                f'{base_cfg}[notify]\ncommand = ["apprise"]\non = ["always"]\n',
                "invalid notify.on",
            ),
            (
                "notify_bool_timeout.toml",
                f'{base_cfg}[notify]\ncommand = ["apprise"]\ntimeout = true\n',
                "notify.timeout must be an integer",
            ),
            (
                "notify_high_timeout.toml",
                f'{base_cfg}[notify]\ncommand = ["apprise"]\ntimeout = 91\n',
                "notify.timeout must be an integer",
            ),
            (
                "notify_empty_cmd.toml",
                f"{base_cfg}[notify]\ncommand = []\n",
                "notify.command must be a non-empty list",
            ),
            (
                "notify_bad_env_key.toml",
                f'{base_cfg}[notify]\ncommand = ["apprise"]\nenv = {{ "BAD-KEY" = "1" }}\n',
                "invalid notify.env variable name",
            ),
            (
                "notify_bad_env_val.toml",
                f'{base_cfg}[notify]\ncommand = ["apprise"]\nenv = {{ PORT = 7890 }}\n',
                "notify.env.PORT must be a string",
            ),
        ]
        for filename, content, pattern in bad_cases:
            with self.subTest(filename=filename):
                bad_cfg = _write_toml(self.root, filename, content)
                with self.assertRaisesRegex(ur.ConfigError, pattern):
                    ur.load_profile(bad_cfg, paths=self.paths)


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

    def test_query_mounts_distinguishes_no_match_from_query_failure(self) -> None:
        with mock.patch.object(ur, "_run_cmd", return_value=_completed(["findmnt"], returncode=1)):
            self.assertEqual(ur.query_mounts(mountpoint=Path("/mnt/unmounted")), [])

        with (
            mock.patch.object(
                ur,
                "_run_cmd",
                return_value=_completed(["findmnt"], returncode=1, stderr="findmnt: can't read /proc/self/mountinfo"),
            ),
            self.assertRaisesRegex(ur.UdevRsyncError, "findmnt failed.*can't read"),
        ):
            ur.query_mounts(mountpoint=Path("/mnt/data"))

        with (
            mock.patch.object(ur, "_run_cmd", return_value=_completed(["findmnt"], returncode=2)),
            self.assertRaisesRegex(ur.UdevRsyncError, "findmnt failed.*exit code 2"),
        ):
            ur.query_mounts(mountpoint=Path("/mnt/data"))

        with (
            mock.patch.object(ur, "_run_cmd", return_value=_completed(["findmnt"], returncode=0, stdout="")),
            self.assertRaisesRegex(ur.UdevRsyncError, "returned empty output"),
        ):
            ur.query_mounts(mountpoint=Path("/mnt/data"))

        with (
            mock.patch.object(ur, "_run_cmd", return_value=_completed(["findmnt"], returncode=0, stdout="{}")),
            self.assertRaisesRegex(ur.UdevRsyncError, "unexpected findmnt JSON structure"),
        ):
            ur.query_mounts(mountpoint=Path("/mnt/data"))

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
            self.assertEqual(stat.S_IMODE(self.paths.profile_path("data").stat().st_mode), 0o644)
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

    def test_install_sets_0600_for_profiles_with_notify(self) -> None:
        cfg = _write_toml(
            self.root,
            "secret.toml",
            f"""
            [source]
            path = "/mnt/data"
            uuid = "{SRC_UUID}"

            [target]
            uuid = "{TGT_UUID}"

            [notify]
            command = ["apprise", "-b", "{{message}}", "tgram://secret-token/12345"]
            """,
        )
        with (
            mock.patch.object(ur, "_require_root"),
            mock.patch.object(ur, "_require_commands"),
            mock.patch.object(ur.os, "chown"),
            mock.patch.object(ur, "query_mounts", return_value=[]),
            mock.patch.object(ur, "_run_cmd", side_effect=self._mock_system_cmd),
        ):
            ur.install_profile(cfg, paths=self.paths, source_script=self.fake_script)

        mode = stat.S_IMODE(self.paths.profile_path("secret").stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_remove_refuses_when_target_mount_is_active(self) -> None:
        cfg = _write_toml(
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
        with (
            mock.patch.object(ur, "_require_root"),
            mock.patch.object(ur, "_require_commands"),
            mock.patch.object(ur.os, "chown"),
            mock.patch.object(ur, "query_mounts", return_value=[]),
            mock.patch.object(ur, "_run_cmd", side_effect=self._mock_system_cmd),
        ):
            ur.install_profile(cfg, paths=self.paths, source_script=self.fake_script)

        active = [
            ur.MountInfo(
                target=self.paths.default_mount("data"),
                source="/dev/sdb1",
                uuid=TGT_UUID,
                fstype="xfs",
            )
        ]
        commands: list[list[str]] = []

        def track_cmd(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            commands.append(args)
            return self._mock_system_cmd(args, **kwargs)

        with (
            mock.patch.object(ur, "_require_root"),
            mock.patch.object(ur, "_require_commands"),
            mock.patch.object(ur, "query_mounts", return_value=active),
            mock.patch.object(ur, "_run_cmd", side_effect=track_cmd),
            self.assertRaisesRegex(ur.UdevRsyncError, "still mounted"),
        ):
            ur.remove_profile("data", paths=self.paths)

        self.assertTrue(self.paths.profile_path("data").is_file())
        self.assertTrue(self.paths.udev_rule_path("data").is_file())
        self.assertTrue((self.paths.dropin_dir("data") / "10-device.conf").is_file())
        self.assertTrue(self.paths.unit_template_path.is_file())
        self.assertTrue(self.paths.runtime_path.is_file())
        self.assertTrue(self.paths.default_mount("data").is_dir())
        self.assertFalse(any(cmd[0] == "umount" for cmd in commands))

    def test_remove_refuses_when_target_uuid_is_mounted_elsewhere(self) -> None:
        cfg = _write_toml(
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
        with (
            mock.patch.object(ur, "_require_root"),
            mock.patch.object(ur, "_require_commands"),
            mock.patch.object(ur.os, "chown"),
            mock.patch.object(ur, "query_mounts", return_value=[]),
            mock.patch.object(ur, "_run_cmd", side_effect=self._mock_system_cmd),
        ):
            ur.install_profile(cfg, paths=self.paths, source_script=self.fake_script)

        def fake_query_mounts(*, mountpoint: Path | None = None, source: str | None = None) -> list[ur.MountInfo]:
            if source == f"UUID={TGT_UUID}":
                return [
                    ur.MountInfo(target=Path("/mnt/manual-backup"), source="/dev/sdb1", uuid=TGT_UUID, fstype="xfs")
                ]
            return []

        commands: list[list[str]] = []

        def track_cmd(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            commands.append(args)
            return self._mock_system_cmd(args, **kwargs)

        with (
            mock.patch.object(ur, "_require_root"),
            mock.patch.object(ur, "_require_commands"),
            mock.patch.object(ur, "query_mounts", side_effect=fake_query_mounts),
            mock.patch.object(ur, "_run_cmd", side_effect=track_cmd),
            self.assertRaisesRegex(ur.UdevRsyncError, r"still mounted at /mnt/manual-backup"),
        ):
            ur.remove_profile("data", paths=self.paths)

        self.assertTrue(self.paths.profile_path("data").is_file())
        self.assertTrue(self.paths.udev_rule_path("data").is_file())
        self.assertTrue((self.paths.dropin_dir("data") / "10-device.conf").is_file())
        self.assertFalse(any(cmd[0] == "umount" for cmd in commands))

    def test_install_failure_rolls_back_fresh_install(self) -> None:
        cfg = _write_toml(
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
        udev_attempts = 0

        def fail_first_udev_reload(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal udev_attempts
            if args == ["udevadm", "control", "--reload"]:
                udev_attempts += 1
                if udev_attempts == 1:
                    raise ur.UdevRsyncError("command failed (udevadm control --reload): boom")
            return self._mock_system_cmd(args)

        with (
            mock.patch.object(ur, "_require_root"),
            mock.patch.object(ur, "_require_commands"),
            mock.patch.object(ur.os, "chown"),
            mock.patch.object(ur, "query_mounts", return_value=[]),
            mock.patch.object(ur, "_run_cmd", side_effect=fail_first_udev_reload),
            self.assertRaisesRegex(ur.UdevRsyncError, "udevadm control --reload"),
        ):
            ur.install_profile(cfg, paths=self.paths, source_script=self.fake_script, logger=logging.getLogger("test"))

        self.assertFalse(self.paths.profile_path("data").exists())
        self.assertFalse(self.paths.runtime_path.exists())
        self.assertFalse(self.paths.unit_template_path.exists())
        self.assertFalse(self.paths.udev_rule_path("data").exists())
        self.assertFalse(self.paths.dropin_dir("data").exists())
        self.assertFalse(self.paths.profile_dir.exists())
        self.assertFalse(self.paths.default_mount("data").exists())
        self.assertEqual(udev_attempts, 2)

    def test_install_failure_preserves_preexisting_and_nonempty_directories(self) -> None:
        self.paths.profile_dir.mkdir(parents=True)
        existing_mount = self.paths.default_mount("data")
        existing_mount.mkdir(parents=True)
        self.paths.udev_rule_dir.mkdir(parents=True)
        self.paths.systemd_unit_dir.mkdir(parents=True)

        cfg = _write_toml(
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

        def fail_on_rule(path: Path, data: bytes, mode: int, *, uid: int = 0, gid: int = 0) -> None:
            if path == self.paths.udev_rule_path("data"):
                # Leave a stray file inside the newly created runtime_dir to verify non-empty dirs are kept.
                (self.paths.runtime_dir / "keep.txt").write_text("keep", encoding="utf-8")
                raise OSError("disk full")
            real_write_atomic(path, data, mode, uid=uid, gid=gid)

        real_write_atomic = ur._write_atomic
        with (
            mock.patch.object(ur, "_require_root"),
            mock.patch.object(ur, "_require_commands"),
            mock.patch.object(ur.os, "chown"),
            mock.patch.object(ur, "query_mounts", return_value=[]),
            mock.patch.object(ur, "_run_cmd", side_effect=self._mock_system_cmd),
            mock.patch.object(ur, "_write_atomic", side_effect=fail_on_rule),
            self.assertRaisesRegex(OSError, "disk full"),
        ):
            ur.install_profile(cfg, paths=self.paths, source_script=self.fake_script, logger=logging.getLogger("test"))

        self.assertTrue(self.paths.profile_dir.is_dir())
        self.assertTrue(existing_mount.is_dir())
        self.assertTrue(self.paths.runtime_dir.is_dir())
        self.assertTrue((self.paths.runtime_dir / "keep.txt").is_file())
        self.assertFalse(self.paths.runtime_path.exists())
        self.assertFalse(self.paths.profile_path("data").exists())

    def test_install_failure_restores_previous_files_on_update(self) -> None:
        cfg_v1 = _write_toml(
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
        with (
            mock.patch.object(ur, "_require_root"),
            mock.patch.object(ur, "_require_commands"),
            mock.patch.object(ur.os, "chown"),
            mock.patch.object(ur, "query_mounts", return_value=[]),
            mock.patch.object(ur, "_run_cmd", side_effect=self._mock_system_cmd),
        ):
            ur.install_profile(cfg_v1, paths=self.paths, source_script=self.fake_script)

        old_profile_text = self.paths.profile_path("data").read_text(encoding="utf-8")
        old_rule_text = self.paths.udev_rule_path("data").read_text(encoding="utf-8")
        old_runtime_text = self.paths.runtime_path.read_text(encoding="utf-8")

        new_script = self.root / "udev_rsync_v2.py"
        new_script.write_text("#!/usr/bin/python3 -B\n# v2\n", encoding="utf-8")
        cfg_v2 = _write_toml(
            self.root,
            "data.toml",
            f"""
            [source]
            path = "/mnt/data"
            uuid = "{SRC_UUID}"

            [target]
            uuid = "{TGT_UUID_2}"

            [notify]
            command = ["apprise", "-b", "{{message}}"]
            """,
        )

        real_write_atomic = ur._write_atomic

        def fail_on_rule(path: Path, data: bytes, mode: int, *, uid: int = 0, gid: int = 0) -> None:
            if path == self.paths.udev_rule_path("data") and TGT_UUID_2.encode("utf-8") in data:
                raise OSError("No space left on device")
            real_write_atomic(path, data, mode, uid=uid, gid=gid)

        with (
            mock.patch.object(ur, "_require_root"),
            mock.patch.object(ur, "_require_commands"),
            mock.patch.object(ur.os, "chown"),
            mock.patch.object(ur, "query_mounts", return_value=[]),
            mock.patch.object(ur, "_run_cmd", side_effect=self._mock_system_cmd),
            mock.patch.object(ur, "_write_atomic", side_effect=fail_on_rule),
            self.assertRaisesRegex(OSError, "No space left on device"),
        ):
            ur.install_profile(cfg_v2, paths=self.paths, source_script=new_script, logger=logging.getLogger("test"))

        self.assertEqual(self.paths.profile_path("data").read_text(encoding="utf-8"), old_profile_text)
        self.assertEqual(stat.S_IMODE(self.paths.profile_path("data").stat().st_mode), 0o644)
        self.assertEqual(self.paths.udev_rule_path("data").read_text(encoding="utf-8"), old_rule_text)
        self.assertEqual(self.paths.runtime_path.read_text(encoding="utf-8"), old_runtime_text)

    def test_install_incomplete_rollback_reports_modified_paths(self) -> None:
        cfg = _write_toml(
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
        real_write_atomic = ur._write_atomic

        def fail_on_rule(path: Path, data: bytes, mode: int, *, uid: int = 0, gid: int = 0) -> None:
            if path == self.paths.udev_rule_path("data"):
                raise OSError("disk full")
            real_write_atomic(path, data, mode, uid=uid, gid=gid)

        with (
            mock.patch.object(ur, "_require_root"),
            mock.patch.object(ur, "_require_commands"),
            mock.patch.object(ur.os, "chown"),
            mock.patch.object(ur, "query_mounts", return_value=[]),
            mock.patch.object(ur, "_run_cmd", side_effect=self._mock_system_cmd),
            mock.patch.object(ur, "_write_atomic", side_effect=fail_on_rule),
            mock.patch.object(
                ur,
                "_rollback_install",
                return_value=([f"{self.paths.profile_path('data')}: permission denied"], None),
            ),
            self.assertRaisesRegex(ur.UdevRsyncError, "rollback incomplete.*paths that may remain modified"),
        ):
            ur.install_profile(cfg, paths=self.paths, source_script=self.fake_script, logger=logging.getLogger("test"))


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

    def test_rsync_exit_24_fails_unmounts_and_preserves_exit_code(self) -> None:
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
            spindown = true

            [notify]
            command = ["apprise", "-t", "{{status}}:{{exit_code}}", "-b", "{{message}}"]
            """,
        )
        mounted = False
        notified: list[list[str]] = []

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
            mock.patch.object(ur, "_spindown_device") as spindown,
            mock.patch.object(
                ur.subprocess,
                "run",
                side_effect=lambda argv, **_kw: (notified.append(argv), _completed(argv))[1],
            ),
            self.assertRaises(ur.UdevRsyncError) as ctx,
        ):
            ur.run_profile("data", paths=self.paths, logger=logging.getLogger("test"))

        self.assertEqual(ctx.exception.exit_code, 24)
        self.assertIn("24", str(ctx.exception))
        self.assertFalse(mounted)
        spindown.assert_not_called()
        self.assertEqual(len(notified), 1)
        self.assertEqual(notified[0][2], "failure:24")
        self.assertIn("exit 24", notified[0][4])

    def test_mount_failure_does_not_unmount_existing_mount(self) -> None:
        target = ur.TargetSpec(
            uuid=TGT_UUID,
            fstype="xfs",
            mount=self.target_mount,
            mount_options=ur.DEFAULT_MOUNT_OPTIONS,
        )
        concurrent_mount = [ur.MountInfo(target=self.target_mount, source="/dev/sdb1", uuid=TGT_UUID, fstype="xfs")]
        commands: list[list[str]] = []

        def fake_run_cmd(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            commands.append(args)
            if args[0] == "mount":
                raise ur.UdevRsyncError("mount failed: already mounted")
            return _completed(args)

        with (
            mock.patch.object(ur, "_run_cmd", side_effect=fake_run_cmd),
            mock.patch.object(ur, "query_mounts", return_value=concurrent_mount),
            self.assertRaisesRegex(ur.UdevRsyncError, "mount failed"),
            ur._mounted_target(target, "/dev/sdb1", logging.getLogger("test")),
        ):
            self.fail("context body must not run when mount fails")

        self.assertEqual([cmd[0] for cmd in commands], ["mount"])

    def test_uuid_verification_failure_after_mount_unmounts_owned_device(self) -> None:
        target = ur.TargetSpec(
            uuid=TGT_UUID,
            fstype="xfs",
            mount=self.target_mount,
            mount_options=ur.DEFAULT_MOUNT_OPTIONS,
        )
        commands: list[list[str]] = []
        mounted = False

        def fake_run_cmd(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal mounted
            commands.append(args)
            if args[0] == "mount":
                mounted = True
            elif args[0] == "umount":
                mounted = False
            return _completed(args)

        def fake_query_mounts(*, mountpoint: Path | None = None, source: str | None = None) -> list[ur.MountInfo]:
            if mountpoint == self.target_mount and mounted:
                return [ur.MountInfo(target=self.target_mount, source="/dev/sdb1", uuid=TGT_UUID_2, fstype="xfs")]
            return []

        with (
            mock.patch.object(ur, "_run_cmd", side_effect=fake_run_cmd),
            mock.patch.object(ur, "query_mounts", side_effect=fake_query_mounts),
            self.assertRaisesRegex(ur.UdevRsyncError, "does not match profile target"),
            ur._mounted_target(target, "/dev/sdb1", logging.getLogger("test")),
        ):
            self.fail("context body must not run when verification fails")

        self.assertFalse(mounted)
        self.assertEqual([cmd[0] for cmd in commands], ["mount", "sync", "umount"])

        # Safety check: if a different device appears at the mountpoint, refuse to unmount it.
        commands.clear()
        other_device_mount = [ur.MountInfo(target=self.target_mount, source="/dev/sdc1", uuid=TGT_UUID_2, fstype="xfs")]
        with (
            mock.patch.object(ur, "_run_cmd", side_effect=fake_run_cmd),
            mock.patch.object(ur, "query_mounts", return_value=other_device_mount),
            self.assertRaisesRegex(ur.UdevRsyncError, "does not match profile target"),
            ur._mounted_target(target, "/dev/sdb1", logging.getLogger("test")),
        ):
            self.fail("context body must not run when verification fails")

        self.assertEqual([cmd[0] for cmd in commands], ["mount"])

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


class SpindownAndNotifyTests(unittest.TestCase):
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

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_spindown_resolves_parent_disk_and_checks_mounts(self) -> None:
        calls: list[list[str]] = []

        def fake_run_cmd(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            if args[:3] == ["lsblk", "-J", "-d"]:
                return _completed(
                    args,
                    stdout=json.dumps({"blockdevices": [{"path": "/dev/sdb1", "pkname": "sdb", "type": "part"}]}),
                )
            if args[:3] == ["lsblk", "-J", "-l"]:
                return _completed(
                    args,
                    stdout=json.dumps(
                        {
                            "blockdevices": [
                                {"path": "/dev/sdb", "type": "disk", "mountpoints": [None]},
                                {"path": "/dev/sdb1", "type": "part", "mountpoints": [None]},
                            ]
                        }
                    ),
                )
            return _completed(args)

        with (
            mock.patch.object(ur.shutil, "which", return_value="/usr/sbin/tool"),
            mock.patch.object(ur, "_run_cmd", side_effect=fake_run_cmd),
            mock.patch.object(ur, "_active_swap_devices", return_value=set()),
        ):
            result = ur._spindown_device("/dev/sdb1", logging.getLogger("test"))

        self.assertTrue(result.spun_down)
        self.assertIn(["lsblk", "-J", "-l", "-o", "PATH,TYPE,MOUNTPOINTS", "/dev/sdb"], calls)
        self.assertIn(["hdparm", "-y", "/dev/sdb"], calls)

    def test_spindown_refuses_when_mountpoints_list_contains_active_mount(self) -> None:
        def multi_mount(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if args[:3] == ["lsblk", "-J", "-d"]:
                return _completed(
                    args,
                    stdout=json.dumps({"blockdevices": [{"path": "/dev/sdb1", "pkname": "sdb", "type": "part"}]}),
                )
            if args[:3] == ["lsblk", "-J", "-l"]:
                return _completed(
                    args,
                    stdout=json.dumps(
                        {
                            "blockdevices": [
                                {"path": "/dev/sdb", "type": "disk", "mountpoints": [None]},
                                {
                                    "path": "/dev/sdb1",
                                    "type": "part",
                                    "mountpoints": [None, "/mnt/bind-a", "/mnt/bind-b"],
                                },
                            ]
                        }
                    ),
                )
            raise AssertionError(f"unexpected command: {args}")

        with (
            mock.patch.object(ur.shutil, "which", return_value="/usr/sbin/tool"),
            mock.patch.object(ur, "_run_cmd", side_effect=multi_mount),
            mock.patch.object(ur, "_active_swap_devices", return_value=set()),
        ):
            res = ur._spindown_device("/dev/sdb1", logging.getLogger("test"))
        self.assertFalse(res.spun_down)
        self.assertIn("/mnt/bind-a", res.detail or "")
        self.assertIn("/mnt/bind-b", res.detail or "")

    def test_spindown_refuses_when_dependent_device_or_swap_is_active(self) -> None:
        def lvm_holder(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if args[:3] == ["lsblk", "-J", "-d"]:
                return _completed(
                    args,
                    stdout=json.dumps({"blockdevices": [{"path": "/dev/sdb1", "pkname": "sdb", "type": "part"}]}),
                )
            if args[:3] == ["lsblk", "-J", "-l"]:
                return _completed(
                    args,
                    stdout=json.dumps(
                        {
                            "blockdevices": [
                                {"path": "/dev/sdb", "type": "disk", "mountpoint": None},
                                {"path": "/dev/sdb1", "type": "part", "mountpoint": None},
                                {"path": "/dev/sdb2", "type": "part", "mountpoint": None},
                                {"path": "/dev/mapper/vg0-data", "type": "lvm", "mountpoint": None},
                            ]
                        }
                    ),
                )
            raise AssertionError(f"unexpected command: {args}")

        with (
            mock.patch.object(ur.shutil, "which", return_value="/usr/sbin/tool"),
            mock.patch.object(ur, "_run_cmd", side_effect=lvm_holder),
            mock.patch.object(ur, "_active_swap_devices", return_value=set()),
        ):
            res = ur._spindown_device("/dev/sdb1", logging.getLogger("test"))
        self.assertFalse(res.spun_down)
        self.assertIn("vg0-data", res.detail or "")

        def unmounted_disk(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if args[:3] == ["lsblk", "-J", "-d"]:
                return _completed(
                    args,
                    stdout=json.dumps({"blockdevices": [{"path": "/dev/sdb1", "pkname": "sdb", "type": "part"}]}),
                )
            if args[:3] == ["lsblk", "-J", "-l"]:
                return _completed(
                    args,
                    stdout=json.dumps(
                        {
                            "blockdevices": [
                                {"path": "/dev/sdb", "type": "disk", "mountpoint": None},
                                {"path": "/dev/sdb1", "type": "part", "mountpoint": None},
                                {"path": "/dev/sdb2", "type": "part", "mountpoint": None},
                            ]
                        }
                    ),
                )
            raise AssertionError(f"unexpected command: {args}")

        swaps_file = self.root / "swaps"
        swaps_file.write_text(
            "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n"
            "/dev/sdb2                               partition\t8388604\t\t0\t\t-2\n",
            encoding="utf-8",
        )
        with (
            mock.patch.object(ur.shutil, "which", return_value="/usr/sbin/tool"),
            mock.patch.object(ur, "_run_cmd", side_effect=unmounted_disk),
            mock.patch.object(ur, "PROC_SWAPS_PATH", swaps_file),
        ):
            res = ur._spindown_device("/dev/sdb1", logging.getLogger("test"))
        self.assertFalse(res.spun_down)
        self.assertIn("/dev/sdb2", res.detail or "")

        # When /proc/swaps cannot be inspected, spindown must skip conservatively.
        with (
            mock.patch.object(ur.shutil, "which", return_value="/usr/sbin/tool"),
            mock.patch.object(ur, "_run_cmd", side_effect=unmounted_disk),
            mock.patch.object(ur, "PROC_SWAPS_PATH", self.root / "missing-swaps"),
        ):
            res = ur._spindown_device("/dev/sdb1", logging.getLogger("test"))
        self.assertFalse(res.spun_down)
        self.assertIn("cannot read", res.detail or "")

    def test_spindown_refuses_when_other_partition_mounted_or_unsupported_type(self) -> None:
        def mounted_sibling(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if args[:3] == ["lsblk", "-J", "-d"]:
                return _completed(
                    args,
                    stdout=json.dumps({"blockdevices": [{"path": "/dev/sdb1", "pkname": "sdb", "type": "part"}]}),
                )
            if args[:3] == ["lsblk", "-J", "-l"]:
                return _completed(
                    args,
                    stdout=json.dumps(
                        {
                            "blockdevices": [
                                {"path": "/dev/sdb", "type": "disk", "mountpoint": None},
                                {"path": "/dev/sdb1", "type": "part", "mountpoint": None},
                                {"path": "/dev/sdb2", "type": "part", "mountpoint": "/mnt/other"},
                            ]
                        }
                    ),
                )
            raise AssertionError(f"unexpected command: {args}")

        with (
            mock.patch.object(ur.shutil, "which", return_value="/usr/sbin/tool"),
            mock.patch.object(ur, "_run_cmd", side_effect=mounted_sibling),
        ):
            res = ur._spindown_device("/dev/sdb1", logging.getLogger("test"))
        self.assertFalse(res.spun_down)
        self.assertIn("/mnt/other", res.detail or "")

        def crypt_device(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if args[:3] == ["lsblk", "-J", "-d"]:
                return _completed(
                    args,
                    stdout=json.dumps(
                        {"blockdevices": [{"path": "/dev/mapper/crypt", "pkname": "sdb1", "type": "crypt"}]}
                    ),
                )
            raise AssertionError(f"unexpected command: {args}")

        with (
            mock.patch.object(ur.shutil, "which", return_value="/usr/sbin/tool"),
            mock.patch.object(ur, "_run_cmd", side_effect=crypt_device),
        ):
            res = ur._spindown_device("/dev/mapper/crypt", logging.getLogger("test"))
        self.assertFalse(res.spun_down)
        self.assertIn("unsupported", res.detail or "")

    def test_notify_expands_placeholders_safely_sets_env_and_redacts_logs(self) -> None:
        profile = ur.Profile(
            name="vault",
            source=ur.SourceSpec(path=Path("/mnt/vault"), uuid=SRC_UUID),
            target=ur.TargetSpec(
                uuid=TGT_UUID,
                fstype="xfs",
                mount=self.target_mount,
                mount_options=ur.DEFAULT_MOUNT_OPTIONS,
            ),
            rsync_args=ur.DEFAULT_RSYNC_ARGS,
            notify=ur.NotifySpec(
                command=(
                    "apprise",
                    "-t",
                    "{profile}@{hostname}: {status} ({duration})",
                    "-b",
                    '{"msg": "{message}"}',
                    "tgram://SUPER_SECRET_TOKEN/12345",
                ),
                on=("success",),
                timeout=15,
                env=(("HTTPS_PROXY", "http://127.0.0.1:7890"), ("UDEV_RSYNC_PROFILE", "ignored")),
            ),
        )
        # Include literal "{profile}" inside message to verify single-pass expansion (no double expansion).
        outcome = ur.RunOutcome(
            status="success",
            exit_code=0,
            duration_seconds=65.2,
            message="ok {profile}",
        )
        captured: dict[str, object] = {}

        def fake_subprocess_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            captured["argv"] = argv
            captured["env"] = kwargs["env"]
            captured["timeout"] = kwargs["timeout"]
            return _completed(argv, returncode=1, stderr="secret-stderr")

        logger = logging.getLogger("test.notify.redact")
        with (
            mock.patch.object(ur.socket, "gethostname", return_value="nas01"),
            mock.patch.object(ur.subprocess, "run", side_effect=fake_subprocess_run),
            self.assertLogs(logger, level="WARNING") as logs,
        ):
            ur._send_notify(profile, outcome, logger)

        self.assertEqual(
            captured["argv"],
            [
                "apprise",
                "-t",
                "vault@nas01: success (1m 05s)",
                "-b",
                '{"msg": "ok {profile}"}',
                "tgram://SUPER_SECRET_TOKEN/12345",
            ],
        )
        self.assertEqual(captured["timeout"], 15)
        env = captured["env"]
        assert isinstance(env, dict)
        self.assertEqual(env["UDEV_RSYNC_PROFILE"], "vault")
        self.assertEqual(env["UDEV_RSYNC_STATUS"], "success")
        self.assertEqual(env["UDEV_RSYNC_EXIT_CODE"], "0")
        self.assertEqual(env["UDEV_RSYNC_DURATION"], "1m 05s")
        self.assertEqual(env["UDEV_RSYNC_HOSTNAME"], "nas01")
        self.assertEqual(env["HTTPS_PROXY"], "http://127.0.0.1:7890")
        self.assertNotIn("SUPER_SECRET_TOKEN", "\n".join(logs.output))

        # Event filter: failure should be skipped when on=("success",).
        with mock.patch.object(ur.subprocess, "run") as run_mock:
            ur._send_notify(
                profile,
                ur.RunOutcome(status="failure", exit_code=23, duration_seconds=5, message="boom"),
                logger,
            )
        run_mock.assert_not_called()

    def test_run_profile_spindown_and_notify_on_success_and_failure(self) -> None:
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
            spindown = true

            [notify]
            command = ["apprise", "-t", "{{status}}", "-b", "{{message}}"]
            """,
        )

        # Case 1: success triggers spindown and success notification.
        mounted = False
        notified: list[list[str]] = []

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

        def fake_run_cmd(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            nonlocal mounted
            if args[0] == "mount":
                mounted = True
            elif args[0] == "umount":
                mounted = False
            return _completed(args)

        fake_popen = mock.MagicMock()
        fake_popen.wait.return_value = 0
        fake_popen.poll.return_value = 0

        with (
            mock.patch.object(ur, "_require_root"),
            mock.patch.object(ur, "_require_commands"),
            mock.patch.object(ur, "_resolve_target_device", return_value="/dev/sdb1"),
            mock.patch.object(ur, "query_mounts", side_effect=fake_query_mounts),
            mock.patch.object(ur, "_run_cmd", side_effect=fake_run_cmd),
            mock.patch.object(ur.subprocess, "Popen", return_value=fake_popen),
            mock.patch.object(ur, "_spindown_device", return_value=ur.SpindownResult(spun_down=True)) as spindown,
            mock.patch.object(
                ur.subprocess,
                "run",
                side_effect=lambda argv, **_kw: (notified.append(argv), _completed(argv))[1],
            ),
        ):
            rc = ur.run_profile("data", paths=self.paths, logger=logging.getLogger("test"))

        self.assertEqual(rc, 0)
        spindown.assert_called_once()
        self.assertEqual(len(notified), 1)
        self.assertEqual(notified[0][2], "success")
        self.assertIn("disk spun down", notified[0][4])

        # Case 2: rsync failure skips spindown, sends failure notification, and preserves exit code.
        notified.clear()
        fake_popen.wait.return_value = 23
        fake_popen.poll.return_value = 23

        with (
            mock.patch.object(ur, "_require_root"),
            mock.patch.object(ur, "_require_commands"),
            mock.patch.object(ur, "_resolve_target_device", return_value="/dev/sdb1"),
            mock.patch.object(ur, "query_mounts", side_effect=fake_query_mounts),
            mock.patch.object(ur, "_run_cmd", side_effect=fake_run_cmd),
            mock.patch.object(ur.subprocess, "Popen", return_value=fake_popen),
            mock.patch.object(ur, "_spindown_device") as spindown,
            mock.patch.object(
                ur.subprocess,
                "run",
                side_effect=lambda argv, **_kw: (notified.append(argv), _completed(argv))[1],
            ),
            self.assertRaises(ur.UdevRsyncError) as ctx,
        ):
            ur.run_profile("data", paths=self.paths, logger=logging.getLogger("test"))

        self.assertEqual(ctx.exception.exit_code, 23)
        spindown.assert_not_called()
        self.assertEqual(len(notified), 1)
        self.assertEqual(notified[0][2], "failure")
        self.assertIn("exit 23", notified[0][4])

        # Case 3: signal abort sends failure notification and re-raises SystemExit(143).
        notified.clear()
        fake_popen.wait.side_effect = [SystemExit(143), 0]
        fake_popen.poll.return_value = None

        with (
            mock.patch.object(ur, "_require_root"),
            mock.patch.object(ur, "_require_commands"),
            mock.patch.object(ur, "_resolve_target_device", return_value="/dev/sdb1"),
            mock.patch.object(ur, "query_mounts", side_effect=fake_query_mounts),
            mock.patch.object(ur, "_run_cmd", side_effect=fake_run_cmd),
            mock.patch.object(ur.subprocess, "Popen", return_value=fake_popen),
            mock.patch.object(ur, "_spindown_device") as spindown,
            mock.patch.object(
                ur.subprocess,
                "run",
                side_effect=lambda argv, **_kw: (notified.append(argv), _completed(argv))[1],
            ),
            self.assertRaises(SystemExit) as sig_ctx,
        ):
            ur.run_profile("data", paths=self.paths, logger=logging.getLogger("test"))

        self.assertEqual(sig_ctx.exception.code, 143)
        spindown.assert_not_called()
        self.assertEqual(len(notified), 1)
        self.assertEqual(notified[0][2], "failure")
        self.assertIn("signal 15", notified[0][4])


if __name__ == "__main__":
    unittest.main()
