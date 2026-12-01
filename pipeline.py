"""Defensive review of a single, explicitly selected local Git repository."""
import argparse
import json
import logging
from pathlib import Path
import shutil
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from queue import Queue

RULES = Path(__file__).with_name("rules.yml")
STOP = object()


def record(database, agent, status, detail=""):
    logging.info("%s: %s", agent, status)
    with closing(sqlite3.connect(database, autocommit=True)) as connection:
        connection.execute("INSERT INTO events(agent, status, detail) VALUES (?, ?, ?)",
                           (agent, status, detail))


def clone(source, run_dir):
    snapshot = run_dir / "snapshot"
    subprocess.run(["git", "clone", "--no-local", "--", str(source), str(snapshot)],
                   check=True, capture_output=True, timeout=120)
    return snapshot


def scan(snapshot, run_dir):
    report = run_dir / "semgrep.json"
    executable = shutil.which("semgrep")
    if executable is None:
        raise RuntimeError("Semgrep отсутствует в PATH")
    with report.open("x", encoding="utf-8") as output:
        subprocess.run(
            [executable, "scan", "--config", str(RULES), "--metrics=off",
             "--disable-version-check", "--json", "--strict", "."],
            cwd=snapshot, stdout=output, check=True, timeout=180,
        )
    return report


def review(report, run_dir):
    data = json.loads(report.read_text(encoding="utf-8"))
    if data.get("errors"):
        raise RuntimeError("Semgrep сообщил об ошибках сканирования")
    lines = ["# Материалы для ручной проверки", "",
             "Статический анализ. Каждое срабатывание требует проверки.", ""]
    for result in data["results"]:
        path = json.dumps(result["path"], ensure_ascii=False)
        rule = json.dumps(result["check_id"], ensure_ascii=False)
        lines.append(f"- {path}, строка {result['start']['line']}, правило {rule}")
    if not data["results"]:
        lines.append("Срабатываний по локальному набору правил нет.")
    (run_dir / "review.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def worker(name, database, run_dir, action, source, incoming=None, outgoing=None):
    # SQLite is the durable handoff. The queue only wakes the next worker.
    try:
        record(database, name, "waiting")
        if incoming is not None:
            producer, notification = incoming
            if notification.get() is STOP:
                record(database, name, "skipped")
                return False
            with closing(sqlite3.connect(database, autocommit=True)) as connection:
                artifact = connection.execute(
                    "SELECT detail FROM events WHERE agent = ? AND status = 'done'",
                    (producer,),
                ).fetchone()
            source = Path(artifact[0])
        record(database, name, "running")
        artifact = action(source, run_dir)
        record(database, name, "done", str(artifact) if artifact else "")
        if outgoing is not None:
            outgoing.put(True)
        return True
    except Exception as error:
        record(database, name, "failed", f"{type(error).__name__}: {error}")
        return False
    finally:
        if outgoing is not None:
            outgoing.put(STOP)


def run(source, run_dir):
    run_dir.mkdir(parents=True, exist_ok=False)
    database = run_dir / "agents.sqlite3"
    with closing(sqlite3.connect(database, autocommit=True)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("""CREATE TABLE events (
            id INTEGER PRIMARY KEY,
            time TEXT DEFAULT CURRENT_TIMESTAMP,
            agent TEXT NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL
        )""")
    first = Queue()
    second = Queue()
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = [
            pool.submit(worker, "review", database, run_dir, review, None, ("scan", second)),
            pool.submit(worker, "scan", database, run_dir, scan, None, ("clone", first), second),
            pool.submit(worker, "clone", database, run_dir, clone, source, outgoing=first),
        ]
        return all([job.result() for job in jobs])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    source = args.repository.resolve(strict=True)
    output = args.output.resolve()
    if output.is_relative_to(source):
        parser.error("Каталог результатов должен находиться вне репозитория")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    return 0 if run(source, output) else 1


if __name__ == "__main__":
    raise SystemExit(main())
