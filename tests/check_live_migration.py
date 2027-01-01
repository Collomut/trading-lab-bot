"""Exercise the upgrade on disposable PostgreSQL, never a configured server.

Run from the repository root with initdb and postgres available on PATH.
Single-user mode starts no network listener. No connection URI is accepted.
"""
import ast
from pathlib import Path
import shutil
import subprocess
import tempfile


def check():
    postgres, initdb = shutil.which("postgres"), shutil.which("initdb")
    if not postgres or not initdb:
        raise RuntimeError("PostgreSQL server tools are required for the migration test")
    root = Path(__file__).resolve().parents[1]
    migration = (root / "migrations/002_live_journal.sql").read_text(encoding="utf8")
    source = ast.parse((root / "app/postgres_state_store.py").read_text(encoding="utf8"))
    method = next(node for node in ast.walk(source) if isinstance(node, ast.FunctionDef)
                  and node.name == "live_journal_ready")
    query = next(node.value for node in ast.walk(method) if isinstance(node, ast.Constant)
                 and "information_schema.columns" in str(node.value))
    with tempfile.TemporaryDirectory(prefix="lab-journal-") as directory:
        subprocess.run([initdb, "-D", directory, "-A", "reject", "--no-sync",
                        "--no-locale", "--encoding=UTF8"], check=True,
                       stdout=subprocess.DEVNULL, timeout=90)

        def run(sql, expected_error=False):
            statement = " ".join(line.strip() for line in sql.splitlines()
                                 if not line.strip().startswith("--"))
            result = subprocess.run([postgres, "--single", "-D", directory, "postgres"],
                                    input=statement + "\n", stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, errors="replace",
                                    timeout=45, check=True)
            if not expected_error and "ERROR:" in result.stdout:
                raise RuntimeError(result.stdout[-800:])
            return result.stdout

        run("""
            CREATE SCHEMA bot_private;
            CREATE TABLE bot_private.storage_migrations(id int PRIMARY KEY);
            CREATE TABLE bot_private.schema_migrations(
                version int PRIMARY KEY, applied_at text NOT NULL, description text NOT NULL);
            INSERT INTO bot_private.schema_migrations VALUES (1,'yesterday','import');
            CREATE TABLE bot_private.positions(asset text);
            INSERT INTO bot_private.positions VALUES ('only-a-test');
        """)
        assert "Verified V1 import required" in run(migration, expected_error=True)
        assert 'before = "0"' in run(f"SELECT count(*) AS before FROM ({query}) z;")
        run("INSERT INTO bot_private.storage_migrations VALUES (1);")
        run(migration)
        run("INSERT INTO bot_private.live_manual_state VALUES ('sample','{}');")
        run(migration)
        output = run(f"""
            SELECT count(*) AS ready_columns FROM ({query}) q WHERE is_updatable='YES';
            SELECT count(*) AS versions FROM bot_private.schema_migrations;
            SELECT count(*) AS preserved FROM bot_private.positions CROSS JOIN bot_private.live_manual_state;
        """)
        for expected in ('ready_columns = "18"', 'versions = "2"', 'preserved = "1"'):
            assert expected in output, output[-750:]
    print("Verified import prerequisite, journal readiness, repeat upgrade and record retention.")


if __name__ == "__main__":
    check()
