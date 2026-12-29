# app/workers/worker_settings.py
import logging
import os
from arq import cron                      # 🔥 импорт cron
from arq.connections import RedisSettings
from urllib.parse import urlparse

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    force=True
)

from app.config import settings
from app.workers.catalog_tasks import (
    sync_catalog_task,
    process_removal_requests_task,
    sync_catalog_delta_task,
    restore_stocks_task  # 🔥 ДОБАВИЛИ
)
from app.workers.chat_tasks import poll_crm_tasks, process_chat_event   # 🔥 оба
from app.workers.order_tasks import process_order_task

parsed = urlparse(settings.redis_url)
redis_settings = RedisSettings(
    host=parsed.hostname or "redis",
    port=parsed.port or 6379,
    database=int(parsed.path.lstrip('/') or 0),
    password=parsed.password,
)

worker_role = os.getenv("WORKER_ROLE", "all").lower()

# 🔥 Дефолты ДО веток, чтобы всегда существовали
CRON_JOBS = []
QUEUE_NAME = "arq:queue"

if worker_role == "catalog":
    WORKER_FUNCTIONS = [sync_catalog_task, sync_catalog_delta_task,
                        process_removal_requests_task, restore_stocks_task]
    QUEUE_NAME = "arq:queue:catalog"
    CRON_JOBS = [
        cron(sync_catalog_delta_task, minute={0, 30}, run_at_startup=False),
        cron(restore_stocks_task, minute=set(range(0, 60, 20)), run_at_startup=False),
    ]
elif worker_role == "chat":
    WORKER_FUNCTIONS = [poll_crm_tasks, process_chat_event]
    QUEUE_NAME = "arq:queue:chat"
    CRON_JOBS = [cron(poll_crm_tasks, second=set(range(0, 60, 5)), run_at_startup=True)]
elif worker_role == "fulfillment":
    WORKER_FUNCTIONS = [process_order_task]
    QUEUE_NAME = "arq:queue:fulfillment"
else:
    WORKER_FUNCTIONS = [
        sync_catalog_task,
        process_removal_requests_task,
        restore_stocks_task,  # 🔥 ДОБАВИЛИ
        poll_crm_tasks,
        process_chat_event,
        process_order_task
    ]
    QUEUE_NAME = "arq:queue"
    CRON_JOBS = [
        cron(restore_stocks_task, minute=set(range(0, 60, 20)), run_at_startup=False)
    ]


class WorkerSettings:
    functions = WORKER_FUNCTIONS
    redis_settings = redis_settings
    cron_jobs = CRON_JOBS
    queue_name = QUEUE_NAME
    job_timeout = 1800 if worker_role == "catalog" else 300
    retry_jobs = worker_role != "catalog"
    max_tries = 3
    health_check_interval = 10
