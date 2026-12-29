"""`faultline-alerts`: the Grafana alert webhook server."""

import asyncio
import os
import sys
from contextlib import AsyncExitStack
from pathlib import Path

import uvicorn

from faultline_alerts.intake import SECRET_VARIABLE, Intake
from faultline_core.cli import ArgumentParser, report_missing, topic_variables
from faultline_core.config import DEFAULT_CONFIG_PATH, AlertsConfig, ConfigError, FaultlineConfig, load_config
from faultline_core.log import log
from faultline_core.notify import open_notifier
from faultline_core.trackers import open_by_name


def main() -> int:
    parser = ArgumentParser(prog="faultline-alerts")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    try:
        args = parser.parse_args()
        config = load_config(args.config)
    except ConfigError as error:
        log("error", error="configuration", detail=str(error))
        return 1
    if config.alerts is None:
        log("error", error="configuration", detail="alerts: not configured")
        return 1
    if report_missing(config, (SECRET_VARIABLE, *topic_variables(config))):
        return 1
    asyncio.run(_serve(config, config.alerts))
    return 0


async def _serve(config: FaultlineConfig, alerts: AlertsConfig) -> None:
    async with AsyncExitStack() as stack:
        trackers = await stack.enter_async_context(open_by_name({"alerts": alerts.tracker}, os.environ))
        notifier = None
        if config.notifications is not None:
            notifier = await stack.enter_async_context(open_notifier(config.notifications, config.checkpoint_path))
        pm_header = alerts.pm_header or config.pm_header
        intake = Intake(alerts, pm_header, trackers["alerts"], os.environ[SECRET_VARIABLE], notifier)
        # Without uvicorn's access log, stdout holds only faultline's JSON events; `Intake` logs each request.
        options = {"host": alerts.host, "port": alerts.port, "log_level": "info", "access_log": False}
        server = uvicorn.Server(uvicorn.Config(intake.app(), **options))
        await server.serve()


if __name__ == "__main__":
    sys.exit(main())
