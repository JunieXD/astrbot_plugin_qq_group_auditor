import asyncio
from types import SimpleNamespace

import pytest

from qq_group_auditor.pacing import ActionGuard


@pytest.mark.asyncio
async def test_overlapping_reads_share_transport_but_not_mutable_results(tmp_path):
    guard = ActionGuard(tmp_path / "state.json")
    bot = SimpleNamespace(_wsr_api_clients={"123": object()})
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def invoke():
        calls.append(True)
        started.set()
        await release.wait()
        return {"message": [{"text": "original"}]}

    async def read():
        return await guard.read(bot, "get_msg", {"message_id": "7"}, invoke)

    first = asyncio.create_task(read())
    await started.wait()
    second = asyncio.create_task(read())
    await asyncio.sleep(0)
    release.set()
    a, b = await asyncio.gather(first, second)
    a["message"][0]["text"] = "changed"
    assert b["message"][0]["text"] == "original" and len(calls) == 1
    await read()
    assert len(calls) == 2 and not guard._reads


@pytest.mark.asyncio
async def test_cancelling_one_waiter_keeps_other_waiter_alive(tmp_path):
    guard = ActionGuard(tmp_path / "state.json")
    bot = object()
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def invoke():
        calls.append(True)
        started.set()
        await release.wait()
        return 42

    first = asyncio.create_task(guard.read(bot, "get_msg", {}, invoke))
    await started.wait()
    second = asyncio.create_task(guard.read(bot, "get_msg", {}, invoke))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    assert await second == 42 and len(calls) == 1 and not guard._reads


@pytest.mark.asyncio
async def test_all_waiters_cancel_transport_and_failures_are_not_cached(tmp_path):
    guard = ActionGuard(tmp_path / "state.json")
    started, stopped = asyncio.Event(), asyncio.Event()
    bot = object()

    async def slow():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    task = asyncio.create_task(guard.read(bot, "get_msg", {}, slow))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await stopped.wait()
    assert not guard._reads

    async def fail():
        raise ConnectionError("failed")

    with pytest.raises(ConnectionError):
        await guard.read(bot, "get_msg", {}, fail)
    assert not guard._reads


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [{"no_cache": True}, {}])
async def test_fresh_permission_reads_are_never_shared(tmp_path, params):
    guard = ActionGuard(tmp_path / "state.json")
    calls = []

    async def invoke():
        calls.append(True)
        await asyncio.sleep(0)
        return {}

    bot = object()
    await asyncio.gather(*(guard.read(bot, "get_group_member_info", params, invoke) for _ in range(2)))
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_reconnection_and_account_boundaries_do_not_share(tmp_path):
    guard = ActionGuard(tmp_path / "state.json")
    bot = SimpleNamespace(_wsr_api_clients={"123": object()})
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def invoke():
        calls.append(True)
        started.set()
        await release.wait()
        return {}

    first = asyncio.create_task(guard.read(bot, "get_msg", {}, invoke))
    await started.wait()
    bot._wsr_api_clients = {"123": object()}
    second = asyncio.create_task(guard.read(bot, "get_msg", {}, invoke))
    third = asyncio.create_task(guard.read(bot, "get_msg", {"self_id": "456"}, invoke))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(first, second, third)
    assert len(calls) == 3 and not guard._reads
