import inspect
import logging
import re
import sys
from typing import Literal

from loguru import logger


def _redact(text: str) -> str:
    text = re.sub(r"(?i)([?&](?:key|token|access_token)=)[^&\s]+", r"\1[redacted]", text)
    return re.sub(
        r"(?i)((?:authorization|cookie|x-goog-api-key)\s*:\s*|__Secure-[^= ]+=).*",
        r"\1[redacted]",
        text,
    )


def setup_logging(level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]) -> None:
    """Send all logging, the standard library's included, to one loguru sink on stderr."""
    logger.remove()
    logger.configure(patcher=lambda record: record.update(message=_redact(record["message"])))

    logger.add(
        sys.stderr,
        level=level,
        colorize=True,
        backtrace=True,
        diagnose=False,  # would print local values, cookies among them
        enqueue=False,
    )

    _setup_logging_intercept()

    logger.debug("Logger initialized.")


def _setup_logging_intercept() -> None:
    """Setup standard logging library interceptor to redirect to loguru"""

    class InterceptHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            # Get corresponding Loguru level if it exists.
            try:
                level: str | int = logger.level(record.levelname).name
            except ValueError:
                level = record.levelno

            # Find caller from where originated the logged message.
            frame, depth = inspect.currentframe(), 0
            while frame:
                filename = frame.f_code.co_filename
                is_logging = filename == logging.__file__
                is_frozen = "importlib" in filename and "_bootstrap" in filename
                if depth > 0 and not is_logging and not is_frozen:
                    break
                frame = frame.f_back
                depth += 1

            logger.opt(depth=depth, exception=record.exc_info).log(level, record.getMessage())

    # Remove all existing handlers and add our interceptor
    logging.basicConfig(handlers=[InterceptHandler()], level="DEBUG", force=True)
