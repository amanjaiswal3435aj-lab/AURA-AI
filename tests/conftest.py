"""Shared test fixtures and cleanup."""

import logging

import pytest

from aura.core.config import get_settings


@pytest.fixture(autouse=True)
def reset_aura_runtime_state():
    """Prevent cached settings and open log handlers leaking between tests."""
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()

    logger = logging.getLogger("aura")
    for handler in tuple(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
