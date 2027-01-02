import gzip
import os
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "backup_postgres.sh"


def _write_fake_tool(bin_dir: Path, name: str, body: str) -> Path:
    tool = bin_dir / name
    tool.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    tool.chmod(0o755)
    return tool


def _write_fake_docker(bin_dir: Path, body: str) -> Path:
    return _write_fake_tool(bin_dir, "docker", body)


def _create_backup(backup_dir: Path, name: str, age_days: int, content: bytes = b"-- existing\n") -> Path:
    path = backup_dir / name
    path.write_bytes(gzip.compress(content))
    mtime = time.time() - (age_days * 86400)
    os.utime(path, (mtime, mtime))
    return path


def _make_dirs(root: Path) -> tuple[Path, Path, Path]:
    project_dir = root / "project"
    backup_dir = root / "backups"
    bin_dir = root / "bin"
    for directory in (project_dir, backup_dir, bin_dir):
        directory.mkdir()
    return project_dir, backup_dir, bin_dir


def _run_backup(
    project_dir: Path,
    backup_dir: Path,
    bin_dir: Path,
    extra_env: dict[str, str] | None = None,
    runner: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(project_dir),
    }
    if extra_env:
        env.update(extra_env)
    cmd = (runner or []) + [str(SCRIPT_PATH), str(project_dir), str(backup_dir)]
    return subprocess.run(
        cmd,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


class TestBackupPostgresScript(unittest.TestCase):
    def test_pg_dump_failure_exits_nonzero_and_preserves_old_backups(self):
        with tempfile.TemporaryDirectory() as tmp:
            project_dir, backup_dir, bin_dir = _make_dirs(Path(tmp))
            old_backup = _create_backup(backup_dir, "ops-dras-20200101-000000.sql.gz", age_days=20)
            _write_fake_docker(bin_dir, 'echo "pg_dump failed" >&2\nexit 14')

            result = _run_backup(project_dir, backup_dir, bin_dir)

            self.assertEqual(result.returncode, 14)
            self.assertIn("pg_dump pipeline failed with exit code 14", result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertEqual(sorted(p.name for p in backup_dir.iterdir()), [old_backup.name])
            self.assertEqual(gzip.decompress(old_backup.read_bytes()), b"-- existing\n")

    def test_empty_stdout_rejects_empty_gzip_and_preserves_old_backups(self):
        with tempfile.TemporaryDirectory() as tmp:
            project_dir, backup_dir, bin_dir = _make_dirs(Path(tmp))
            old_backup = _create_backup(backup_dir, "ops-dras-20200101-000000.sql.gz", age_days=20)
            _write_fake_docker(bin_dir, "exit 0")

            result = _run_backup(project_dir, backup_dir, bin_dir)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("decompressed SQL payload is empty", result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertEqual(sorted(p.name for p in backup_dir.iterdir()), [old_backup.name])
            self.assertEqual(gzip.decompress(old_backup.read_bytes()), b"-- existing\n")

    def test_valid_sql_writes_verified_archive_and_prunes_old_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_dir, backup_dir, bin_dir = _make_dirs(root)
            old_backup = _create_backup(backup_dir, "ops-dras-20200101-000000.sql.gz", age_days=20)
            recent_backup = _create_backup(backup_dir, "ops-dras-20261231-000000.sql.gz", age_days=2)
            args_file = root / "docker_args.txt"
            payload = "-- sample dump\nCREATE TABLE items (id INT);\nINSERT INTO items VALUES (1);\n"
            _write_fake_docker(
                bin_dir,
                f'printf "%s\\n" "$@" > "{args_file}"\nprintf %s "{payload}"',
            )

            result = _run_backup(
                project_dir,
                backup_dir,
                bin_dir,
                extra_env={"POSTGRES_USER": "custom_user", "POSTGRES_DB": "custom_db"},
            )

            self.assertEqual(result.returncode, 0, msg=result.stderr)
            output_path = Path(result.stdout.strip())
            self.assertEqual(output_path.parent, backup_dir)
            self.assertTrue(output_path.name.startswith("ops-dras-"))
            self.assertTrue(output_path.name.endswith(".sql.gz"))
            self.assertEqual(gzip.decompress(output_path.read_bytes()).decode("utf-8"), payload)
            self.assertEqual(stat.S_IMODE(output_path.stat().st_mode), 0o600)
            self.assertFalse(old_backup.exists())
            self.assertTrue(recent_backup.exists())
            self.assertEqual(
                sorted(p.name for p in backup_dir.iterdir()),
                sorted([recent_backup.name, output_path.name]),
            )
            self.assertEqual(
                args_file.read_text(encoding="utf-8").splitlines(),
                ["compose", "exec", "-T", "postgres", "pg_dump", "-U", "custom_user", "custom_db"],
            )

    def test_large_sql_payload_avoids_sigpipe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_dir, backup_dir, bin_dir = _make_dirs(root)
            payload_file = root / "payload.sql"
            payload = b"INSERT INTO logs VALUES ('payload-line');\n" * 4000
            payload_file.write_bytes(payload)
            _write_fake_docker(bin_dir, f'cat "{payload_file}"')

            result = _run_backup(project_dir, backup_dir, bin_dir)

            self.assertEqual(result.returncode, 0, msg=result.stderr)
            output_path = Path(result.stdout.strip())
            self.assertEqual(gzip.decompress(output_path.read_bytes()), payload)

    def test_invalid_retention_days_fails_before_running_dump(self):
        for bad_value in ("-1", "1.5", "abc"):
            with self.subTest(bad_value=bad_value), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                project_dir, backup_dir, bin_dir = _make_dirs(root)
                old_backup = _create_backup(backup_dir, "ops-dras-20200101-000000.sql.gz", age_days=20)
                marker = root / "docker_called"
                _write_fake_docker(bin_dir, f'touch "{marker}"\necho "SELECT 1;"')

                result = _run_backup(
                    project_dir,
                    backup_dir,
                    bin_dir,
                    extra_env={"BACKUP_RETENTION_DAYS": bad_value},
                )

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("BACKUP_RETENTION_DAYS", result.stderr)
                self.assertFalse(marker.exists())
                self.assertTrue(old_backup.exists())

    def test_invoked_via_sh_succeeds_and_propagates_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            project_dir, backup_dir, bin_dir = _make_dirs(Path(tmp))
            old_backup = _create_backup(backup_dir, "ops-dras-20200101-000000.sql.gz", age_days=20)
            _write_fake_docker(bin_dir, 'echo "pg_dump failed" >&2\nexit 14')

            failed = _run_backup(project_dir, backup_dir, bin_dir, runner=["sh"])

            self.assertEqual(failed.returncode, 14)
            self.assertEqual(sorted(p.name for p in backup_dir.iterdir()), [old_backup.name])

            _write_fake_docker(bin_dir, 'printf "SELECT 1;\\n"')
            succeeded = _run_backup(project_dir, backup_dir, bin_dir, runner=["sh"])

            self.assertEqual(succeeded.returncode, 0, msg=succeeded.stderr)
            output_path = Path(succeeded.stdout.strip())
            self.assertEqual(gzip.decompress(output_path.read_bytes()), b"SELECT 1;\n")
            self.assertFalse(old_backup.exists())

    def test_pruning_only_deletes_top_level_script_backups(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_dir, backup_dir, bin_dir = _make_dirs(root)
            aged_script_backup = _create_backup(backup_dir, "ops-dras-20200101-000000.sql.gz", age_days=20)
            manual_backup = _create_backup(backup_dir, "ops-dras-manual-before-upgrade.sql.gz", age_days=20)
            suffixed_backup = _create_backup(backup_dir, "ops-dras-20200101-000000-keep.sql.gz", age_days=20)
            spaced_backup = _create_backup(backup_dir, "ops-dras-my file.sql.gz", age_days=20)

            keep_dir = backup_dir / "keep"
            keep_dir.mkdir()
            nested_backup = _create_backup(keep_dir, "ops-dras-20200101-000000.sql.gz", age_days=20)

            outside_file = root / "outside.sql.gz"
            outside_file.write_bytes(gzip.compress(b"-- outside\n"))
            old_mtime = time.time() - (20 * 86400)
            os.utime(outside_file, (old_mtime, old_mtime))
            symlink_backup = backup_dir / "ops-dras-20200102-000000.sql.gz"
            symlink_backup.symlink_to(outside_file)

            dir_entry = backup_dir / "ops-dras-20200103-000000.sql.gz"
            dir_entry.mkdir()
            os.utime(dir_entry, (old_mtime, old_mtime))

            _write_fake_docker(bin_dir, 'printf "SELECT 1;\\n"')
            result = _run_backup(project_dir, backup_dir, bin_dir)

            self.assertEqual(result.returncode, 0, msg=result.stderr)
            self.assertFalse(aged_script_backup.exists())
            for preserved in (manual_backup, suffixed_backup, spaced_backup, nested_backup, outside_file, dir_entry):
                self.assertTrue(preserved.exists(), msg=f"expected {preserved} to be preserved")
            self.assertTrue(symlink_backup.is_symlink())

    def test_symlinked_backup_dir_is_pruned(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_dir, real_backup_dir, bin_dir = _make_dirs(root)
            aged_script_backup = _create_backup(real_backup_dir, "ops-dras-20200101-000000.sql.gz", age_days=20)
            manual_backup = _create_backup(real_backup_dir, "ops-dras-manual-before-upgrade.sql.gz", age_days=20)
            backup_link = root / "backups-link"
            backup_link.symlink_to(real_backup_dir)

            _write_fake_docker(bin_dir, 'printf "SELECT 1;\\n"')
            result = _run_backup(project_dir, backup_link, bin_dir)

            self.assertEqual(result.returncode, 0, msg=result.stderr)
            output_path = Path(result.stdout.strip())
            self.assertEqual(output_path.parent, backup_link)
            self.assertEqual(gzip.decompress(output_path.read_bytes()), b"SELECT 1;\n")
            self.assertFalse(aged_script_backup.exists())
            self.assertTrue(manual_backup.exists())

    def test_prune_failure_warns_that_new_backup_was_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            project_dir, backup_dir, bin_dir = _make_dirs(Path(tmp))
            _write_fake_docker(bin_dir, 'printf "SELECT 42;\\n"')
            _write_fake_tool(bin_dir, "find", 'echo "find failed" >&2\nexit 1')

            result = _run_backup(project_dir, backup_dir, bin_dir)

            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            self.assertIn("backup saved and verified at", result.stderr)
            self.assertIn("pruning old backups failed", result.stderr)
            files = list(backup_dir.iterdir())
            self.assertEqual(len(files), 1)
            self.assertEqual(gzip.decompress(files[0].read_bytes()), b"SELECT 42;\n")

    def test_same_second_collision_does_not_overwrite_existing_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            project_dir, backup_dir, bin_dir = _make_dirs(Path(tmp))
            _write_fake_tool(bin_dir, "date", 'echo "20260102-120000"')
            existing = _create_backup(
                backup_dir,
                "ops-dras-20260102-120000.sql.gz",
                age_days=1,
                content=b"-- original valid dump\n",
            )
            old_backup = _create_backup(backup_dir, "ops-dras-20200101-000000.sql.gz", age_days=20)
            _write_fake_docker(bin_dir, 'printf "SELECT 999;\\n"')

            result = _run_backup(project_dir, backup_dir, bin_dir)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("already exists", result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertEqual(gzip.decompress(existing.read_bytes()), b"-- original valid dump\n")
            self.assertTrue(old_backup.exists())
            self.assertEqual(sorted(p.name for p in backup_dir.iterdir()), sorted([existing.name, old_backup.name]))

    def test_link_failure_cleans_temp_and_preserves_old_backups(self):
        with tempfile.TemporaryDirectory() as tmp:
            project_dir, backup_dir, bin_dir = _make_dirs(Path(tmp))
            old_backup = _create_backup(backup_dir, "ops-dras-20200101-000000.sql.gz", age_days=20)
            _write_fake_docker(bin_dir, 'printf "SELECT 1;\\n"')
            _write_fake_tool(bin_dir, "ln", 'echo "ln: Permission denied" >&2\nexit 1')

            result = _run_backup(project_dir, backup_dir, bin_dir)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("failed to finalize backup", result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertEqual(sorted(p.name for p in backup_dir.iterdir()), [old_backup.name])

    def test_link_not_supported_falls_back_to_mv(self):
        with tempfile.TemporaryDirectory() as tmp:
            project_dir, backup_dir, bin_dir = _make_dirs(Path(tmp))
            old_backup = _create_backup(backup_dir, "ops-dras-20200101-000000.sql.gz", age_days=20)
            _write_fake_docker(bin_dir, 'printf "SELECT 7;\\n"')
            _write_fake_tool(bin_dir, "ln", 'echo "ln: Operation not supported" >&2\nexit 1')

            result = _run_backup(project_dir, backup_dir, bin_dir)

            self.assertEqual(result.returncode, 0, msg=result.stderr)
            output_path = Path(result.stdout.strip())
            self.assertEqual(gzip.decompress(output_path.read_bytes()), b"SELECT 7;\n")
            self.assertFalse(old_backup.exists())
            self.assertEqual(sorted(p.name for p in backup_dir.iterdir()), [output_path.name])

    def test_corrupt_gzip_is_rejected_and_preserves_old_backups(self):
        real_gzip = shutil.which("gzip")
        self.assertIsNotNone(real_gzip)
        with tempfile.TemporaryDirectory() as tmp:
            project_dir, backup_dir, bin_dir = _make_dirs(Path(tmp))
            old_backup = _create_backup(backup_dir, "ops-dras-20200101-000000.sql.gz", age_days=20)
            _write_fake_docker(bin_dir, 'printf "SELECT 1;\\n"')
            _write_fake_tool(
                bin_dir,
                "gzip",
                f'case "$*" in\n'
                f'  *-t*|*-dc*) exec "{real_gzip}" "$@" ;;\n'
                f'  *) cat >/dev/null; printf "not valid gzip"; exit 0 ;;\n'
                f'esac',
            )

            result = _run_backup(project_dir, backup_dir, bin_dir)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("integrity check", result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertEqual(sorted(p.name for p in backup_dir.iterdir()), [old_backup.name])

    def test_writes_to_temp_during_dump_and_prunes_only_after_final_exists(self):
        real_find = shutil.which("find")
        self.assertIsNotNone(real_find)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_dir, backup_dir, bin_dir = _make_dirs(root)
            old_backup = _create_backup(backup_dir, "ops-dras-20200101-000000.sql.gz", age_days=20)
            dump_snapshot = root / "during_dump.txt"
            find_snapshot = root / "during_find.txt"
            _write_fake_docker(
                bin_dir,
                f'ls -1 "{backup_dir}" > "{dump_snapshot}"\nprintf "SELECT 123;\\n"',
            )
            _write_fake_tool(
                bin_dir,
                "find",
                f'ls -1 "{backup_dir}" > "{find_snapshot}"\nexec "{real_find}" "$@"',
            )

            result = _run_backup(project_dir, backup_dir, bin_dir)

            self.assertEqual(result.returncode, 0, msg=result.stderr)
            output_path = Path(result.stdout.strip())
            during_dump = dump_snapshot.read_text(encoding="utf-8").splitlines()
            during_find = find_snapshot.read_text(encoding="utf-8").splitlines()
            self.assertTrue(any(".tmp." in name for name in during_dump), msg=during_dump)
            self.assertEqual([n for n in during_dump if n.endswith(".sql.gz")], [old_backup.name])
            self.assertFalse(any(".tmp." in name for name in during_find), msg=during_find)
            self.assertIn(output_path.name, during_find)
            self.assertFalse(old_backup.exists())

    def test_default_retention_is_14_days_and_env_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            project_dir, backup_dir, bin_dir = _make_dirs(Path(tmp))
            kept_13d = _create_backup(backup_dir, "ops-dras-20261220-000000.sql.gz", age_days=13)
            pruned_16d = _create_backup(backup_dir, "ops-dras-20261217-000000.sql.gz", age_days=16)
            _write_fake_docker(bin_dir, 'printf "SELECT 1;\\n"')

            result = _run_backup(project_dir, backup_dir, bin_dir)

            self.assertEqual(result.returncode, 0, msg=result.stderr)
            self.assertTrue(kept_13d.exists())
            self.assertFalse(pruned_16d.exists())

        with tempfile.TemporaryDirectory() as tmp:
            project_dir, backup_dir, bin_dir = _make_dirs(Path(tmp))
            kept_4d = _create_backup(backup_dir, "ops-dras-20261229-000000.sql.gz", age_days=4)
            pruned_6d = _create_backup(backup_dir, "ops-dras-20261227-000000.sql.gz", age_days=6)
            _write_fake_docker(bin_dir, 'printf "SELECT 1;\\n"')

            result = _run_backup(project_dir, backup_dir, bin_dir, extra_env={"BACKUP_RETENTION_DAYS": "5"})

            self.assertEqual(result.returncode, 0, msg=result.stderr)
            self.assertTrue(kept_4d.exists())
            self.assertFalse(pruned_6d.exists())


if __name__ == "__main__":
    unittest.main()
