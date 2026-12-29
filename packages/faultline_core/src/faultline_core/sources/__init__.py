"""Log source adapters and the registry that opens the source of each configured application.

`ADAPTERS` maps a source config's `type` to the adapter class built over a shared `httpx.AsyncClient` whose
`base_url` is the source's `url`; a `unix:///path` URL is reached through that socket. The `jsonlines` and `journald`
adapters have no URL and take no client. `docs/sources.md` states how to add an adapter.
"""

from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from urllib.parse import urlsplit

import httpx

from faultline_core.config import FaultlineConfig, JournaldConfig, JsonLinesConfig
from faultline_core.sources.base import Source
from faultline_core.sources.docker import Docker
from faultline_core.sources.elasticsearch import Elasticsearch
from faultline_core.sources.journald import Journald
from faultline_core.sources.jsonlines import JsonLines
from faultline_core.sources.loki import Loki
from faultline_core.sources.victorialogs import VictoriaLogs

ADAPTERS = {"victorialogs": VictoriaLogs, "loki": Loki, "elasticsearch": Elasticsearch, "docker": Docker}


@asynccontextmanager
async def open_sources(
    config: FaultlineConfig, transport: httpx.AsyncBaseTransport | None = None
) -> AsyncIterator[Mapping[str, Source]]:
    """The source of each application by name; applications with the same `url` share one client, closed on exit."""
    async with AsyncExitStack() as stack:
        clients: dict[str, httpx.AsyncClient] = {}
        sources: dict[str, Source] = {}
        for application in config.applications:
            if isinstance(application.source, JsonLinesConfig):
                sources[application.name] = JsonLines()
                continue
            if isinstance(application.source, JournaldConfig):
                sources[application.name] = Journald()
                continue
            url = application.source.url
            if url not in clients:
                clients[url] = await stack.enter_async_context(_client(url, transport))
            sources[application.name] = ADAPTERS[application.source.type](clients[url])
        yield sources


def _client(url: str, transport: httpx.AsyncBaseTransport | None) -> httpx.AsyncClient:
    parts = urlsplit(url)
    if parts.scheme == "unix":
        return httpx.AsyncClient(
            base_url="http://docker", transport=transport or httpx.AsyncHTTPTransport(uds=parts.path)
        )
    return httpx.AsyncClient(base_url=url, **({} if transport is None else {"transport": transport}))
