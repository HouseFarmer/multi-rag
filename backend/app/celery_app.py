from celery import Celery
from celery.signals import after_setup_logger, after_setup_task_logger

from .config import settings
from .observability import setup_logging

celery = Celery(
    "multirag",
    broker=settings.redis_url,
    backend=settings.redis_url,
    include=["app.tasks"],
)

celery.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
)


def _install_json_logging(**_kwargs) -> None:
    """worker 启动时会自行配置 logging，这里把它也收敛到统一的 JSON 输出"""
    setup_logging(include_celery=True)


after_setup_logger.connect(_install_json_logging, weak=False)
after_setup_task_logger.connect(_install_json_logging, weak=False)
