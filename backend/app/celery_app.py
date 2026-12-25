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
    # ---- 可靠性：默认配置下 worker 崩溃或进程被杀，任务会凭空消失或假装成功 ----
    # 任务执行完才 ack：worker 中途挂掉，消息会被重新投递（at-least-once）
    task_acks_late=True,
    # worker 丢失时把消息退回队列，而不是直接丢弃
    task_reject_on_worker_lost=True,
    # 长任务且每个任务都很重：一次只取一条，避免一个 worker 攒一堆任务在本地
    worker_prefetch_multiplier=1,
    # 挂死的任务不能永远占着 worker
    task_soft_time_limit=settings.celery_soft_time_limit,
    task_time_limit=settings.celery_time_limit,
    # broker 重启后 worker 自己恢复连接，不用人工重启容器
    broker_connection_retry_on_startup=True,
    # 结果只留一天，避免 Redis 里堆积历史结果
    result_expires=86400,
)


def _install_json_logging(**_kwargs) -> None:
    """worker 启动时会自行配置 logging，这里把它也收敛到统一的 JSON 输出"""
    setup_logging(include_celery=True)


after_setup_logger.connect(_install_json_logging, weak=False)
after_setup_task_logger.connect(_install_json_logging, weak=False)
