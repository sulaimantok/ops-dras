"""Standalone persistent database-queue worker."""
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
import logging
import signal
from threading import Event

from sqlalchemy.exc import SQLAlchemyError

from app import create_app, db
from app.services.tasks import process_task

logger = logging.getLogger("ops-dras-worker")


def run_queue(app, task_type, stopping):
    with app.app_context():
        while not stopping.is_set():
            try:
                with db.worker_claim(task_type) as task:
                    if task:
                        logger.info("processing task %s (%s), attempt %s", task["id"], task["task_type"], task["attempts"])
                        process_task(app, task)
                if task:
                    continue
            except SQLAlchemyError:
                logger.exception("database error in %s queue", task_type)
                if app.extensions["ops_dras_db_engine"].dialect.name == "sqlite":
                    raise
            stopping.wait(app.config["WORKER_POLL_INTERVAL"])


def main():
    logging.basicConfig(level=logging.INFO)
    app = create_app()
    stopping = Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())

    with app.app_context():
        recovered = db.recover_interrupted_tasks()
        if recovered:
            logger.warning("requeued %s interrupted task(s)", recovered)

    with ThreadPoolExecutor(max_workers=2) as executor:
        queues = [executor.submit(run_queue, app, task_type, stopping) for task_type in ("backup", "restore")]
        done, _ = wait(queues, return_when=FIRST_EXCEPTION)
        stopping.set()
        for queue in done:
            queue.result()


if __name__ == "__main__":
    main()
