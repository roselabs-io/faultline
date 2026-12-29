"""`faultline-mcp`: the read-only incident tools over stdio or loopback Streamable HTTP."""

import asyncio
import os
import sys
from pathlib import Path

from faultline_core.cli import ArgumentParser, report_missing
from faultline_core.config import DEFAULT_CONFIG_PATH, ConfigError, FaultlineConfig, load_config
from faultline_core.log import log
from faultline_core.trackers import open_trackers
from faultline_mcp.local_http import serve as serve_local_mcp
from faultline_mcp.server import create_server


def main() -> int:
    parser = ArgumentParser(prog="faultline-mcp")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    try:
        args = parser.parse_args()
        config = load_config(args.config)
    except ConfigError as error:
        log("error", error="configuration", detail=str(error))
        return 1
    if report_missing(config):
        return 1
    asyncio.run(_serve(config, args.transport))
    return 0


async def _serve(config: FaultlineConfig, transport: str) -> None:
    async with open_trackers(config, os.environ) as trackers:
        if transport == "stdio":
            await create_server(config, trackers).run_stdio_async()
        else:
            await serve_local_mcp(config, trackers)


if __name__ == "__main__":
    sys.exit(main())
