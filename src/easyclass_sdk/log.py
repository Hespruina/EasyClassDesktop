"""统一文件日志。"""
import logging
import sys
from logging.handlers import RotatingFileHandler

from . import paths


def setup_logging(name: str, level: int = logging.INFO) -> logging.Logger:
    paths.logs_dir()
    logger = logging.getLogger()
    logger.setLevel(level)
    if not any(isinstance(h, RotatingFileHandler) for h in logger.handlers):
        handler = RotatingFileHandler(
            paths.logs_dir() / f"{name}.log",
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        logger.addHandler(handler)
    if sys.stderr is not None and not any(isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler) for h in logger.handlers):
        stream = logging.StreamHandler()
        stream.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        logger.addHandler(stream)
    return logger
