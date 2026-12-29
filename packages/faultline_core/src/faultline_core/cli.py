"""What the three processes share at their entry points: argument errors as configuration errors, and the check
for missing environment variables."""

import argparse
import os

from faultline_core.config import ConfigError, FaultlineConfig
from faultline_core.log import log
from faultline_core.notify import TOPIC_VARIABLE
from faultline_core.trackers import missing_credentials


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ConfigError(message)


def topic_variables(config: FaultlineConfig) -> tuple[str, ...]:
    return (TOPIC_VARIABLE,) if config.notifications is not None else ()


def report_missing(config: FaultlineConfig, variables: tuple[str, ...] = ()) -> bool:
    """Log each tracker credential and each of `variables` that the environment lacks; True when any is missing."""
    missing = missing_credentials(config, os.environ) + [name for name in variables if not os.environ.get(name)]
    for name in missing:
        log("error", error="configuration", detail=f"missing environment variable {name}")
    return bool(missing)
