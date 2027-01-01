"""Run scheduled backup admission, retention, and notification delivery."""
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
import logging
import signal
from threading import Event

from sqlalchemy.exc import SQLAlchemyError

from app import create_app
from app.services.backup_retention import run_retention
from app.services.backup_scheduler import enqueue_due
from app.services.failure_notifications import deliver_next

logger = logging.getLogger(__name__)


def _run(app, stopping, operation, interval):
    with app.app_context():
        while not stopping.is_set():
            try:
                operation()
            except SQLAlchemyError:
                logger.error("Database error in %s", operation.__name__)
            stopping.wait(interval)


def _send_pending():
    for _ in range(20):
        if not deliver_next():
            break


def main():
    app = create_app()
    if app.extensions["ops_dras_db_engine"].dialect.name != "postgresql":
        raise SystemExit("The backup-policy worker requires PostgreSQL")
    stopping = Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())
    interval = app.config["POLICY_WORKER_INTERVAL"]
    with ThreadPoolExecutor(max_workers=3) as executor:
        jobs = [
            executor.submit(_run, app, stopping, operation, delay)
            for operation, delay in (
                (enqueue_due, interval),
                (_send_pending, interval),
                (run_retention, app.config["RETENTION_WORKER_INTERVAL"]),
            )
        ]
        done, _ = wait(jobs, return_when=FIRST_EXCEPTION)
        stopping.set()
        for job in done:
            job.result()


if __name__ == "__main__":
    main()
