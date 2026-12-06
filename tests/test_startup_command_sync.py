import asyncio
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("OWNER_ID", "704453350384730237")
os.environ.setdefault("DATABASE_PATH", os.path.join(tempfile.gettempdir(), "nilive-sync-test-scratch.db"))
os.environ.setdefault("DISCORD_TOKEN", "test.token.value-with-no-credential")

import main


@pytest.fixture(autouse=True)
def runtime_catalog_sink(monkeypatch):
    # Sync orchestration remains isolated from DB; persistence has integration coverage.
    monkeypatch.setattr("utils.command_catalog.invalidate_runtime_catalog", AsyncMock())
    publisher = AsyncMock()
    monkeypatch.setattr("utils.command_catalog.publish_runtime_catalog", publisher)
    return publisher


@pytest.mark.asyncio
async def test_startup_sync_runs_once_after_success_and_skips_repeated_ready(monkeypatch):
    sync = AsyncMock(return_value=[object(), object()])
    monkeypatch.setattr(main.bot.tree, "sync", sync)
    monkeypatch.setattr(main.bot, "_startup_commands_synced", False, raising=False)

    assert len(await main.sync_startup_commands()) == 2
    assert await main.sync_startup_commands() is None
    sync.assert_awaited_once()


@pytest.mark.asyncio
async def test_concurrent_ready_callbacks_coalesce_startup_sync(monkeypatch):
    async def slow_sync():
        await asyncio.sleep(0.01)
        return [object()]

    sync = AsyncMock(side_effect=slow_sync)
    monkeypatch.setattr(main.bot.tree, "sync", sync)
    monkeypatch.setattr(main.bot, "_startup_commands_synced", False, raising=False)

    results = await asyncio.gather(*(main.sync_startup_commands() for _ in range(5)))
    assert sum(result is not None for result in results) == 1
    sync.assert_awaited_once()


@pytest.mark.asyncio
async def test_startup_sync_failure_is_reported_and_retryable(monkeypatch):
    sync = AsyncMock(side_effect=[RuntimeError("Discord API unavailable"), [object()]])
    monkeypatch.setattr(main.bot.tree, "sync", sync)
    monkeypatch.setattr(main.bot, "_startup_commands_synced", False, raising=False)

    with pytest.raises(RuntimeError, match="unavailable"):
        await main.sync_startup_commands()
    assert main.bot._startup_commands_synced is False
    assert len(await main.sync_startup_commands()) == 1
    assert main.bot._startup_commands_synced is True
    assert sync.await_count == 2


@pytest.mark.asyncio
async def test_failed_forced_sync_invalidates_previous_manifest(monkeypatch):
    invalidate = AsyncMock()
    monkeypatch.setattr("utils.command_catalog.invalidate_runtime_catalog", invalidate, raising=False)
    monkeypatch.setattr(main.bot.tree, "sync", AsyncMock(side_effect=RuntimeError("failed sync")))
    with pytest.raises(RuntimeError):
        await main.sync_startup_commands(force=True)
    invalidate.assert_awaited_once()


@pytest.mark.asyncio
async def test_reload_invalidates_before_tree_mutation_and_does_not_publish_unsynced_tree(monkeypatch, runtime_catalog_sink):
    from types import SimpleNamespace
    events = []
    async def invalidate(*args): events.append('invalidate')
    async def reload_extension(*args): events.append('reload')
    monkeypatch.setattr("utils.command_catalog.invalidate_runtime_catalog", invalidate, raising=False)
    monkeypatch.setattr(main.bot, "reload_extension", reload_extension)
    ctx = SimpleNamespace(send=AsyncMock())
    await main.reload.callback(ctx, "economy")
    assert events == ['invalidate', 'reload']
    runtime_catalog_sink.assert_not_awaited()
