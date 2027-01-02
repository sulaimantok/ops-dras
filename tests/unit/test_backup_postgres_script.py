import gzip
import os
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "backup_postgres.sh"


def _write_fake_docker(bin_dir: Path, body: str) -> Path:
    docker = bin_dir / "docker"
    docker.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    docker.chmod(0o755)
    return docker


def _create_backup(backup_dir: Path, name: str, age_days: int, content: bytes = b"-- existing\n") -> Path:
    path = backup_dir / name
    path.write_bytes(gzip.compress(content))
    mtime = time.time() - (age_days * 86400)
    os.utime(path, (mtime, mtime))
    return path


def _run_backup(
    project_dir: Path,
    backup_dir: Path,
    bin_dir: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(project_dir),
    }
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [str(SCRIPT_PATH), str(project_dir), str(backup_dir)],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


class TestBackupPostgresScript(unittest.TestCase):
    def test_pg_dump_failure_exits_nonzero_and_preserves_old_backups(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_dir = root / "project"
            backup_dir = root / "backups"
            bin_dir = root / "bin"
            for d in (project_dir, backup_dir, bin_dir):
                d.mkdir()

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
            root = Path(tmp)
            project_dir = root / "project"
            backup_dir = root / "backups"
            bin_dir = root / "bin"
            for d in (project_dir, backup_dir, bin_dir):
                d.mkdir()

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
            project_dir = root / "project"
            backup_dir = root / "backups"
            bin_dir = root / "bin"
            for d in (project_dir, backup_dir, bin_dir):
                d.mkdir()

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
            project_dir = root / "project"
            backup_dir = root / "backups"
            bin_dir = root / "bin"
            for d in (project_dir, backup_dir, bin_dir):
                d.mkdir()

            payload_file = root / "payload.sql"
            payload = (b"INSERT INTO logs VALUES ('payload-line');\n" * 4000)
            payload_file.write_bytes(payload)
            _write_fake_docker(bin_dir, f'cat "{payload_file}"')

            result = _run_backup(project_dir, backup_dir, bin_dir)

            self.assertEqual(result.returncode, 0, msg=result.stderr)
            output_path = Path(result.stdout.strip())
            self.assertEqual(gzip.decompress(output_path.read_bytes()), payload)

    def test_invalid_retention_days_fails_before_running_dump(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_dir = root / "project"
            backup_dir = root / "backups"
            bin_dir = root / "bin"
            for d in (project_dir, backup_dir, bin_dir):
                d.mkdir()

            old_backup = _create_backup(backup_dir, "ops-dras-20200101-000000.sql.gz", age_days=20)
            marker = root / "docker_called"
            _write_fake_docker(bin_dir, f'touch "{marker}"\necho "SELECT 1;"')

            result = _run_backup(project_dir, backup_dir, bin_dir, extra_env={"BACKUP_RETENTION_DAYS": "-1"})

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("BACKUP_RETENTION_DAYS", result.stderr)
            self.assertFalse(marker.exists())
            self.assertTrue(old_backup.exists())


if __name__ == "__main__":
    unittest.main()
