"""The run's read of every configured application from its checkpoint position."""

from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping
from contextlib import aclosing
from datetime import datetime

from faultline_core.checkpoint import ApplicationState, Checkpoint
from faultline_core.config import ApplicationConfig, FaultlineConfig
from faultline_core.entry import Entry
from faultline_core.sources import Source

Handler = Callable[[ApplicationConfig, AsyncIterator[Entry], Checkpoint], Awaitable[None]]


async def read_since_checkpoint(
    config: FaultlineConfig, sources: Mapping[str, Source], handle: Handler, now: datetime
) -> None:
    """One run's read: each application's error entries from its checkpoint position, passed to `handle` as a stream.

    The checkpoint file (`config.checkpoint_path`) is loaded at the start. Applications are read one after the other
    from the source named for them in `sources`; `handle` receives the application, its entries and the checkpoint,
    whose rate-cap state it may change. An application without a position is given the instant its read starts
    from, and each entry `handle` takes from the stream advances the position past it. The file is saved once, after
    `handle` has returned for every application; an exception from a source or from `handle` propagates before
    the save, so the file keeps the previous positions and the next run reads the same entries again.
    """
    checkpoint = Checkpoint.load(config.checkpoint_path)
    for application in config.applications:
        state = checkpoint.state(application.name)
        state.processed_until = start = state.since(now)
        async with aclosing(_advancing(state, sources[application.name].errors(application, start, state))) as entries:
            await handle(application, entries, checkpoint)
    checkpoint.save(config.checkpoint_path)


async def _advancing(
    state: ApplicationState, entries: AsyncGenerator[Entry, None]
) -> AsyncGenerator[Entry, None]:
    async with aclosing(entries):
        async for entry in entries:
            state.advance(entry.timestamp)
            yield entry
