# -*- coding: utf-8 -*-
"""日志工具"""

import logging
from datetime import datetime
from pathlib import Path


def setup_logger(name="MyLauncher", log_dir=None):
    logger = logging.getLogger(name)
    # 避免重复添加 handler
    if logger.handlers:
        return logger
    if log_dir is None:
        # 打包后写入 exe 目录/logs（可移植），开发时写入项目 logs
        from utils import get_base_dir

        log_dir = get_base_dir() / "logs"
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"launcher_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
    logger.setLevel(logging.DEBUG)
    try:
        fh = logging.FileHandler(str(log_file), encoding="utf-8")
        fh.setLevel(logging.DEBUG)
    except Exception:
        fh = None
    ch = logging.StreamHandler()
    ch.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    if fh:
        fh.setFormatter(formatter)
        logger.addHandler(fh)
    ch.setFormatter(formatter)
    logger.addHandler(ch)
    return logger
