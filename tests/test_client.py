"""Tests for the CoAP client module."""

import asyncio
import hashlib
import json
import logging
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiocoap import CONTENT, Message
from aiocoap.error import NetworkError

from philips_airctrl.coap import client as client_module
from philips_airctrl.coap.client import Client, ClientNotInitialisedError
from philips_airctrl.coap.encryption import DigestMismatchError, EncryptionContext


class FakeObservation:
    """Stand-in for aiocoap's ClientObservation with its cancellation rules.

    Iteration blocks until a response or error is pushed and ends on demand.
    Like aiocoap 0.4.17, an error or the device ending the observation marks it
    cancelled, and cancelling twice fails. Only explicit ``cancel()`` calls
    from the client are recorded on the ``cancel`` mock.
    """

    _END = object()

    def __init__(self) -> None:
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self.cancelled = False
        self.cancel = MagicMock(side_effect=self._cancel)

    def _cancel(self) -> None:
        assert not self.cancelled, "ClientObservation cancelled twice"
        self.cancelled = True

    def push(self, item: Any) -> None:
        if isinstance(item, BaseException):
            # aiocoap's ClientObservation.error() cancels the observation itself.
            self.cancelled = True
        self._queue.put_nowait(item)

    def end(self) -> None:
        self.cancelled = True
        self._queue.put_nowait(self._END)

    def __aiter__(self) -> "FakeObservation":
        return self

    async def __anext__(self) -> Any:
        item = await self._queue.get()
        if item is self._END:
            raise StopAsyncIteration
        if isinstance(item, BaseException):
            raise item
        return item


def _response(reported: str, max_age: Any = 60, *, successful: bool = True) -> MagicMock:
    """Build a response whose payload "decrypts" to the given reported state."""
    response = MagicMock()
    response.payload.decode.return_value = f'{{"state": {{"reported": {reported}}}}}'
    response.opt.max_age = max_age
    response.code.is_successful.return_value = successful
    return response


def _requester(
    reported: str | None = None,
    *,
    max_age: Any = 60,
    error: Any = None,
    successful: bool = True,
) -> MagicMock:
    """Build a requester with a FakeObservation and a first-response future.

    Like aiocoap, the first response is a future, so it can be awaited,
    waited on, cancelled and completed late. With ``reported=None`` and no
    ``error`` it stays pending.
    """
    requester = MagicMock()
    requester.observation = FakeObservation()
    requester.response = asyncio.get_running_loop().create_future()
    if error is not None:
        requester.response.set_exception(error)
    elif reported is not None:
        requester.response.set_result(_response(reported, max_age, successful=successful))
    return requester


async def _until(condition: Callable[[], bool]) -> None:
    """Yield to the event loop until ``condition()`` holds."""
    for _ in range(2000):
        if condition():
            return
        await asyncio.sleep(0.001)
    raise AssertionError("condition not reached")


def _observing_client() -> tuple[Client, MagicMock, MagicMock]:
    """Return a client whose context and encryption are mocks (identity decrypt)."""
    client = Client("192.168.1.100")
    context = MagicMock()
    encryption = MagicMock()
    encryption.decrypt.side_effect = lambda payload: payload
    client._client_context = context
    client._encryption_context = encryption
    return client, context, encryption


def _once_only_context() -> AsyncMock:
    """Context mock that raises aiocoap 0.4.17's AttributeError on a second shutdown."""
    context = AsyncMock()
    calls = 0

    async def _shutdown() -> None:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise AttributeError("'NoneType' object has no attribute 'values'")
        await asyncio.sleep(0)

    context.shutdown.side_effect = _shutdown
    return context


class TestClient:
    def test_init(self):
        client = Client("192.168.1.100", 5683)
        assert client.host == "192.168.1.100"
        assert client.port == 5683
        assert client._client_context is None
        assert client._encryption_context is None

    def test_init_default_port(self):
        client = Client("192.168.1.100")
        assert client.port == 5683

    def test_class_attributes(self):
        assert Client.STATUS_PATH == "/sys/dev/status"
        assert Client.CONTROL_PATH == "/sys/dev/control"
        assert Client.SYNC_PATH == "/sys/dev/sync"

    @pytest.mark.asyncio
    async def test_create_factory_method(self):
        with patch.object(Client, "_init", new_callable=AsyncMock) as mock_init:
            client = await Client.create("192.168.1.100", 5684)
            assert isinstance(client, Client)
            assert client.host == "192.168.1.100"
            assert client.port == 5684
            mock_init.assert_called_once()

    async def test_create_omitted_transports_uses_default_context(self):
        mock_context = AsyncMock()
        with (
            patch(
                "philips_airctrl.coap.client.Context.create_client_context",
                new_callable=AsyncMock,
                return_value=mock_context,
            ) as mock_create_ctx,
            patch.object(Client, "_sync", new_callable=AsyncMock),
        ):
            await Client.create("192.168.1.100")

        mock_create_ctx.assert_awaited_once_with()

    @pytest.mark.parametrize("sync", [True, False])
    async def test_create_forwards_transports_independently_of_sync(self, sync):
        mock_context = AsyncMock()
        with (
            patch(
                "philips_airctrl.coap.client.Context.create_client_context",
                new_callable=AsyncMock,
                return_value=mock_context,
            ) as mock_create_ctx,
            patch.object(Client, "_sync", new_callable=AsyncMock) as mock_sync,
        ):
            await Client.create("192.168.1.100", sync=sync, transports=["simple6"])

        mock_create_ctx.assert_awaited_once_with(transports=["simple6"])
        if sync:
            mock_sync.assert_awaited_once()
        else:
            mock_sync.assert_not_awaited()

    async def test_async_context_manager_forwards_copied_transports(self):
        mock_context = AsyncMock()
        caller_transports = ["simple6"]
        client = Client("192.168.1.100", transports=caller_transports)
        caller_transports.append("udp6")

        with (
            patch(
                "philips_airctrl.coap.client.Context.create_client_context",
                new_callable=AsyncMock,
                return_value=mock_context,
            ) as mock_create_ctx,
            patch.object(Client, "_sync", new_callable=AsyncMock),
        ):
            async with client:
                pass

        mock_create_ctx.assert_awaited_once_with(transports=["simple6"])

    async def test_transports_is_keyword_only(self):
        with pytest.raises(TypeError):
            Client("192.168.1.100", 5683, ["simple6"])  # type: ignore[misc]
        with pytest.raises(TypeError):
            await Client.create("192.168.1.100", 5683, ["simple6"])  # type: ignore[misc]

    @pytest.mark.asyncio
    async def test_async_context_manager(self):
        with patch.object(Client, "_init", new_callable=AsyncMock) as mock_init:
            async with Client("192.168.1.100") as client:
                assert isinstance(client, Client)
                mock_init.assert_called_once()
                # Set up a mock context so shutdown works
                mock_context = AsyncMock()
                client._client_context = mock_context

            mock_context.shutdown.assert_awaited_once()
            assert client._client_context is None

    @pytest.mark.asyncio
    async def test_async_context_manager_no_context(self):
        with patch.object(Client, "_init", new_callable=AsyncMock):
            async with Client("192.168.1.100"):
                pass  # shutdown with no _client_context should not raise

    @pytest.mark.asyncio
    async def test_shutdown(self):
        client = Client("192.168.1.100")
        mock_context = AsyncMock()
        client._client_context = mock_context

        await client.shutdown()
        mock_context.shutdown.assert_awaited_once()
        assert client._client_context is None

    @pytest.mark.asyncio
    async def test_shutdown_twice_is_noop(self):
        client = Client("192.168.1.100")
        mock_context = _once_only_context()
        client._client_context = mock_context

        await client.shutdown()
        await client.shutdown()

        mock_context.shutdown.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_concurrent_shutdown_is_noop(self):
        client = Client("192.168.1.100")
        mock_context = _once_only_context()
        client._client_context = mock_context

        await asyncio.gather(client.shutdown(), client.shutdown())

        mock_context.shutdown.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_shutdown_no_context(self):
        client = Client("192.168.1.100")
        await client.shutdown()

    @pytest.mark.asyncio
    async def test_cancelled_shutdown_finishes_and_is_awaited_again(self):
        client = Client("192.168.1.100")
        context = AsyncMock()
        started, release = asyncio.Event(), asyncio.Event()
        finished = False

        async def _blocking_shutdown() -> None:
            nonlocal finished
            started.set()
            await release.wait()
            finished = True

        context.shutdown.side_effect = _blocking_shutdown
        client._client_context = context

        first = asyncio.create_task(client.shutdown())
        await started.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert not finished

        events: list[str] = []

        async def _second_caller() -> None:
            await client.shutdown()
            events.append("second returned" if finished else "second returned early")

        second = asyncio.create_task(_second_caller())
        for _ in range(5):
            await asyncio.sleep(0)
        assert not second.done()  # waits for the in-flight teardown
        release.set()
        await second

        assert finished
        assert events == ["second returned"]
        context.shutdown.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_concurrent_shutdown_waits_for_teardown(self):
        client = Client("192.168.1.100")
        context = AsyncMock()
        release = asyncio.Event()
        context.shutdown.side_effect = release.wait
        client._client_context = context

        callers = [asyncio.create_task(client.shutdown()) for _ in range(2)]
        for _ in range(5):
            await asyncio.sleep(0)
        assert not any(c.done() for c in callers)
        release.set()
        await asyncio.gather(*callers)

        context.shutdown.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_shutdown_error_reaches_waiting_callers_then_noop(self):
        client = Client("192.168.1.100")
        context = AsyncMock()
        started, release = asyncio.Event(), asyncio.Event()

        async def _failing_shutdown() -> None:
            started.set()
            await release.wait()
            raise OSError("boom")

        context.shutdown.side_effect = _failing_shutdown
        client._client_context = context

        callers = [asyncio.create_task(client.shutdown()) for _ in range(2)]
        await started.wait()
        release.set()
        results = await asyncio.gather(*callers, return_exceptions=True)

        assert [type(r) for r in results] == [OSError, OSError]
        await client.shutdown()  # finished teardown: no-op, error not re-raised
        context.shutdown.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_shutdown_error_after_cancel_is_retrieved(self, caplog):
        client = Client("192.168.1.100")
        context = AsyncMock()
        started, release = asyncio.Event(), asyncio.Event()

        async def _failing_shutdown() -> None:
            started.set()
            await release.wait()
            raise OSError("boom")

        context.shutdown.side_effect = _failing_shutdown
        client._client_context = context

        caller = asyncio.create_task(client.shutdown())
        await started.wait()
        teardown = client._shutdown_task
        assert teardown is not None
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        with caplog.at_level(logging.DEBUG, logger="philips_airctrl.coap.client"):
            release.set()
            await asyncio.wait({teardown})

        assert "CoAP context shutdown failed" in caplog.text
        assert not client._pending_shutdowns
        await client.shutdown()  # no-op, the logged error is not re-raised
        context.shutdown.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_shutdown_after_reinit_tears_down_new_context(self):
        client = Client("192.168.1.100")
        old, new = AsyncMock(), AsyncMock()
        client._client_context = old
        await client.shutdown()

        client._client_context = new
        await client.shutdown()

        old.shutdown.assert_awaited_once()
        new.shutdown.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_reinit_during_teardown_keeps_old_teardown_referenced(self):
        client = Client("192.168.1.100")
        old, new = AsyncMock(), AsyncMock()
        started, release = asyncio.Event(), asyncio.Event()

        async def _blocking_shutdown() -> None:
            started.set()
            await release.wait()

        old.shutdown.side_effect = _blocking_shutdown
        client._client_context = old

        first = asyncio.create_task(client.shutdown())
        await started.wait()
        old_teardown = client._shutdown_task
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        client._client_context = new  # re-initialised before the old teardown ended
        await client.shutdown()
        assert client._pending_shutdowns == {old_teardown}

        release.set()
        assert old_teardown is not None
        await asyncio.wait({old_teardown})

        assert not client._pending_shutdowns
        old.shutdown.assert_awaited_once()
        new.shutdown.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_sync(self):
        client = Client("192.168.1.100")

        mock_context = MagicMock()
        mock_response = MagicMock()
        mock_response.payload.decode.return_value = "ABCD1234"

        mock_requester = MagicMock()

        async def mock_response_coro():
            return mock_response

        mock_requester.response = mock_response_coro()
        mock_context.request.return_value = mock_requester

        mock_encryption = MagicMock()

        client._client_context = mock_context
        client._encryption_context = mock_encryption

        with patch("os.urandom") as mock_urandom:
            mock_urandom.return_value = b"\x12\x34\x56\x78"
            await client._sync()

            mock_context.request.assert_called_once()
            call_args = mock_context.request.call_args[0][0]
            assert call_args.payload == b"12345678"
            mock_encryption.set_client_key.assert_called_once_with("ABCD1234")

    @pytest.mark.asyncio
    async def test_get_status(self):
        client = Client("192.168.1.100")

        mock_context = MagicMock()
        mock_response = MagicMock()
        mock_response.payload.decode.return_value = "encrypted_payload"
        mock_response.opt.max_age = 120

        mock_requester = MagicMock()

        async def mock_response_coro():
            return mock_response

        mock_requester.response = mock_response_coro()
        mock_context.request.return_value = mock_requester

        mock_encryption = MagicMock()
        decrypted_payload = '{"state": {"reported": {"power": true, "mode": "auto"}}}'
        mock_encryption.decrypt.return_value = decrypted_payload

        client._client_context = mock_context
        client._encryption_context = mock_encryption

        status, max_age = await client.get_status()

        mock_context.request.assert_called_once()
        call_args = mock_context.request.call_args[0][0]
        assert call_args.opt.observe == 0
        # Default observe=True leaves the registration in place (no cancel).
        mock_requester.observation.cancel.assert_not_called()
        mock_encryption.decrypt.assert_called_once_with("encrypted_payload")
        assert status == {"power": True, "mode": "auto"}
        assert max_age == 120

    @pytest.mark.asyncio
    async def test_get_status_without_observe(self):
        client = Client("192.168.1.100")

        mock_context = MagicMock()
        mock_response = MagicMock()
        mock_response.payload.decode.return_value = "encrypted_payload"
        mock_response.opt.max_age = 120

        mock_requester = MagicMock()
        mock_requester.observation.cancelled = False

        async def mock_response_coro():
            return mock_response

        mock_requester.response = mock_response_coro()
        mock_context.request.return_value = mock_requester

        mock_encryption = MagicMock()
        decrypted_payload = '{"state": {"reported": {"power": true, "mode": "auto"}}}'
        mock_encryption.decrypt.return_value = decrypted_payload

        client._client_context = mock_context
        client._encryption_context = mock_encryption

        status, max_age = await client.get_status(observe=False)

        mock_context.request.assert_called_once()
        call_args = mock_context.request.call_args[0][0]
        # The Observe option is still sent (the device requires it to respond),
        # but the observation is immediately cancelled for a one-shot read so no
        # lingering server-side subscription remains.
        assert call_args.opt.observe == 0
        mock_requester.observation.cancel.assert_called_once_with()
        mock_encryption.decrypt.assert_called_once_with("encrypted_payload")
        assert status == {"power": True, "mode": "auto"}
        assert max_age == 120

    @pytest.mark.asyncio
    async def test_get_status_without_observe_skips_an_observation_already_ended(self):
        client, context, _ = _observing_client()
        requester = _requester('{"power": true}')
        # The device answered without Observe, so aiocoap already ended it.
        requester.observation.end()
        context.request.return_value = requester

        status, _ = await client.get_status(observe=False)

        assert status == {"power": True}
        requester.observation.cancel.assert_not_called()

    @pytest.mark.asyncio
    async def test_get_status_no_max_age(self):
        client = Client("192.168.1.100")

        mock_context = MagicMock()
        mock_response = MagicMock()
        mock_response.payload.decode.return_value = "encrypted_payload"
        mock_opt = MagicMock()
        del mock_opt.max_age
        mock_response.opt = mock_opt

        mock_requester = MagicMock()

        async def mock_response_coro():
            return mock_response

        mock_requester.response = mock_response_coro()
        mock_context.request.return_value = mock_requester

        mock_encryption = MagicMock()
        decrypted_payload = '{"state": {"reported": {"power": true}}}'
        mock_encryption.decrypt.return_value = decrypted_payload

        client._client_context = mock_context
        client._encryption_context = mock_encryption

        status, max_age = await client.get_status()

        assert status == {"power": True}
        assert max_age == 60

    @pytest.mark.asyncio
    async def test_get_status_network_error(self):
        client = Client("192.168.1.100")

        mock_context = MagicMock()
        mock_requester = MagicMock()

        async def mock_response_coro():
            raise NetworkError("connection failed")

        mock_requester.response = mock_response_coro()
        mock_context.request.return_value = mock_requester

        client._client_context = mock_context
        client._encryption_context = MagicMock()

        with pytest.raises(NetworkError):
            await client.get_status()

    @pytest.mark.asyncio
    async def test_set_control_value(self):
        client = Client("192.168.1.100")

        with patch.object(client, "set_control_values", new_callable=AsyncMock) as mock_set:
            mock_set.return_value = True

            result = await client.set_control_value("power", True)

            mock_set.assert_called_once_with(
                data={"power": True},
                retry_count=5,
                resync=True,
            )
            assert result is True

    @pytest.mark.asyncio
    async def test_set_control_values_success(self):
        client = Client("192.168.1.100")

        mock_context = MagicMock()
        mock_response = MagicMock()
        mock_response.payload = b'{"status": "success"}'

        mock_requester = MagicMock()

        async def mock_response_coro():
            return mock_response

        mock_requester.response = mock_response_coro()
        mock_context.request.return_value = mock_requester

        mock_encryption = MagicMock()
        mock_encryption.encrypt.return_value = "encrypted_payload"

        client._client_context = mock_context
        client._encryption_context = mock_encryption

        data = {"power": True, "mode": "auto"}
        result = await client.set_control_values(data)

        mock_context.request.assert_called_once()
        call_args = mock_context.request.call_args[0][0]
        assert call_args.payload == b"encrypted_payload"

        mock_encryption.encrypt.assert_called_once()
        encrypted_call_args = mock_encryption.encrypt.call_args[0][0]
        payload_data = json.loads(encrypted_call_args)
        assert payload_data == {
            "state": {
                "desired": {
                    "CommandType": "app",
                    "DeviceId": "",
                    "EnduserId": "",
                    "power": True,
                    "mode": "auto",
                }
            }
        }
        assert result is True

    @pytest.mark.asyncio
    async def test_set_control_values_failure_no_retry(self):
        client = Client("192.168.1.100")

        mock_context = MagicMock()
        mock_encryption = MagicMock()
        mock_encryption.encrypt.return_value = "encrypted"

        mock_response = MagicMock()
        mock_response.payload = b'{"status": "failed"}'
        mock_requester = MagicMock()

        async def coro():
            return mock_response

        mock_requester.response = coro()
        mock_context.request.return_value = mock_requester

        client._client_context = mock_context
        client._encryption_context = mock_encryption

        result = await client.set_control_values({"power": True}, retry_count=0, resync=False)
        assert result is False

    @pytest.mark.asyncio
    async def test_set_control_values_failure_with_resync(self):
        client = Client("192.168.1.100")

        mock_context = MagicMock()
        mock_encryption = MagicMock()
        mock_encryption.encrypt.return_value = "encrypted"

        # First call fails, second succeeds
        responses = [b'{"status": "failed"}', b'{"status": "success"}']
        response_idx = 0

        def make_requester():
            nonlocal response_idx
            mock_response = MagicMock()
            mock_response.payload = responses[min(response_idx, len(responses) - 1)]
            response_idx += 1
            mock_requester = MagicMock()

            async def coro():
                return mock_response

            mock_requester.response = coro()
            return mock_requester

        mock_context.request.side_effect = lambda _: make_requester()

        client._client_context = mock_context
        client._encryption_context = mock_encryption

        sync_called = False

        async def mock_sync():
            nonlocal sync_called
            sync_called = True

        client._sync = mock_sync

        with patch("philips_airctrl.coap.client.asyncio.sleep", new_callable=AsyncMock) as mock_sl:
            result = await client.set_control_values({"power": True}, retry_count=1, resync=True)

        assert result is True
        assert sync_called is True
        mock_sl.assert_called_once_with(0.5)

    @pytest.mark.asyncio
    async def test_set_control_values_iterative_retry_exhaustion(self):
        """Test that iterative retry exhausts all attempts with sleep between them."""
        client = Client("192.168.1.100")

        mock_context = MagicMock()
        mock_encryption = MagicMock()
        mock_encryption.encrypt.return_value = "encrypted"

        request_count = 0

        def make_requester():
            nonlocal request_count
            request_count += 1
            mock_response = MagicMock()
            mock_response.payload = b'{"status": "failed"}'
            mock_requester = MagicMock()

            async def coro():
                return mock_response

            mock_requester.response = coro()
            return mock_requester

        mock_context.request.side_effect = lambda _: make_requester()

        client._client_context = mock_context
        client._encryption_context = mock_encryption

        async def mock_sync():
            pass

        client._sync = mock_sync

        with patch("philips_airctrl.coap.client.asyncio.sleep", new_callable=AsyncMock) as mock_sl:
            result = await client.set_control_values({"power": True}, retry_count=3, resync=False)

        assert result is False
        # Initial attempt + 3 retries = 4 total requests
        assert request_count == 4
        # Sleep called between retries (3 times, not after final attempt)
        assert mock_sl.call_count == 3

    @pytest.mark.asyncio
    async def test_observe_status(self):
        client, context, _ = _observing_client()
        first = _requester('{"power": true}')
        context.request.side_effect = [first]
        first.observation.push(_response('{"power": false}'))
        first.observation.end()

        results = [status async for status in client.observe_status()]

        assert results == [{"power": True}, {"power": False}]
        # The device ended the observation, so the client must not cancel it again.
        first.observation.cancel.assert_not_called()

    @pytest.mark.asyncio
    async def test_init_method(self):
        with (
            patch("philips_airctrl.coap.client.Context") as mock_ctx_class,
            patch.object(Client, "_sync", new_callable=AsyncMock) as mock_sync,
        ):
            mock_ctx_class.create_client_context = AsyncMock(return_value=MagicMock())
            client = Client("192.168.1.100")
            await client._init()

            mock_ctx_class.create_client_context.assert_called_once()
            assert client._encryption_context is not None
            mock_sync.assert_called_once()

    @pytest.mark.asyncio
    async def test_init_method_sync_false(self):
        """When sync=False, _init() must NOT call _sync()."""
        with (
            patch("philips_airctrl.coap.client.Context") as mock_ctx_class,
            patch.object(Client, "_sync", new_callable=AsyncMock) as mock_sync,
        ):
            mock_ctx_class.create_client_context = AsyncMock(return_value=MagicMock())
            client = Client("192.168.1.100")
            await client._init(sync=False)

            mock_ctx_class.create_client_context.assert_called_once()
            assert client._encryption_context is not None
            mock_sync.assert_not_called()

    @pytest.mark.asyncio
    async def test_create_factory_method_sync_false(self):
        """Client.create(..., sync=False) should skip the handshake."""
        with patch.object(Client, "_init", new_callable=AsyncMock) as mock_init:
            client = await Client.create("192.168.1.100", sync=False)
            assert isinstance(client, Client)
            mock_init.assert_called_once_with(sync=False)

    @pytest.mark.asyncio
    async def test_create_factory_method_sync_true_default(self):
        """Client.create() without sync kwarg should perform the sync."""
        with patch.object(Client, "_init", new_callable=AsyncMock) as mock_init:
            client = await Client.create("192.168.1.100")
            assert isinstance(client, Client)
            mock_init.assert_called_once_with(sync=True)

    def test_info_path_constant(self):
        assert Client.INFO_PATH == "/sys/dev/info"

    @pytest.mark.asyncio
    async def test_get_device_info(self):
        """get_device_info() sends a plain GET to INFO_PATH and returns parsed dict."""
        client = Client("192.168.1.100")

        mock_context = MagicMock()
        mock_response = MagicMock()
        device_info_payload = '{"modelid": "CX7550/01", "name": "My Fan", "device_id": "abc123"}'
        mock_response.payload.decode.return_value = device_info_payload

        mock_requester = MagicMock()

        async def mock_response_coro():
            return mock_response

        mock_requester.response = mock_response_coro()
        mock_context.request.return_value = mock_requester

        client._client_context = mock_context

        result = await client.get_device_info()

        mock_context.request.assert_called_once()
        call_args = mock_context.request.call_args[0][0]
        # The request URI should point to INFO_PATH on the device host
        assert call_args.get_request_uri().endswith(Client.INFO_PATH)
        # No observe option should be set (plain GET, not an observe GET)
        assert call_args.opt.observe is None
        assert result == {"modelid": "CX7550/01", "name": "My Fan", "device_id": "abc123"}

    @pytest.mark.asyncio
    async def test_get_device_info_no_encryption(self):
        """get_device_info() must NOT use the encryption context."""
        client = Client("192.168.1.100")

        mock_context = MagicMock()
        mock_response = MagicMock()
        mock_response.payload.decode.return_value = '{"modelid": "AC1715/10"}'

        mock_requester = MagicMock()

        async def mock_response_coro():
            return mock_response

        mock_requester.response = mock_response_coro()
        mock_context.request.return_value = mock_requester

        mock_encryption = MagicMock()
        client._client_context = mock_context
        client._encryption_context = mock_encryption

        await client.get_device_info()

        mock_encryption.decrypt.assert_not_called()
        mock_encryption.encrypt.assert_not_called()

    @pytest.mark.asyncio
    async def test_get_device_info_network_error(self):
        """NetworkError from the transport is propagated by get_device_info()."""
        client = Client("192.168.1.100")

        mock_context = MagicMock()
        mock_requester = MagicMock()

        async def mock_response_coro():
            raise NetworkError("connection failed")

        mock_requester.response = mock_response_coro()
        mock_context.request.return_value = mock_requester

        client._client_context = mock_context

        with pytest.raises(NetworkError):
            await client.get_device_info()


class TestClientNotInitialised:
    """Requests made before the context exists or after shutdown() fail with a clear error."""

    @pytest.mark.asyncio
    async def test_get_status_before_init_raises(self):
        client = Client("192.168.1.100")
        with pytest.raises(ClientNotInitialisedError, match="Client not initialised"):
            await client.get_status()

    @pytest.mark.asyncio
    async def test_set_control_values_before_init_raises(self):
        client = Client("192.168.1.100")
        with pytest.raises(ClientNotInitialisedError):
            await client.set_control_values({"pwr": "1"})

    def test_error_is_runtime_error(self):
        assert issubclass(ClientNotInitialisedError, RuntimeError)

    @pytest.mark.asyncio
    async def test_requests_after_shutdown_raise(self):
        client, context, _ = _observing_client()
        context.shutdown = AsyncMock()

        await client.shutdown()

        with pytest.raises(ClientNotInitialisedError):
            await client.get_device_info()
        with pytest.raises(ClientNotInitialisedError):
            await client.get_status()
        with pytest.raises(ClientNotInitialisedError):
            await client.set_control_values({"pwr": "1"})
        with pytest.raises(ClientNotInitialisedError):
            await anext(client.observe_status())

    @pytest.mark.asyncio
    async def test_create_passes_host_and_port(self):
        context = MagicMock()
        context.shutdown = AsyncMock()
        with patch("philips_airctrl.coap.client.Context") as mock_ctx_class:
            mock_ctx_class.create_client_context = AsyncMock(return_value=context)
            client = await Client.create(host="192.168.1.100", port=5684, sync=False)
            mock_ctx_class.create_client_context.assert_awaited_once()
        assert (client.host, client.port) == ("192.168.1.100", 5684)
        await client.shutdown()
        context.shutdown.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_create_sync_is_keyword_only(self):
        with (
            patch.object(Client, "_init", new_callable=AsyncMock),
            pytest.raises(TypeError),
        ):
            await Client.create("192.168.1.100", 5683, False)  # type: ignore[misc]


class TestObserveStatusRenewal:
    """Observe renewal and cleanup for issue #34."""

    @pytest.mark.asyncio
    async def test_renews_on_the_same_session_and_cancels_the_old_observation(self):
        client, context, _ = _observing_client()
        first = _requester('{"power": true}')
        second = _requester('{"power": false}')
        context.request.side_effect = [first, second]
        second.observation.push(_response('{"power": true}'))

        with patch.object(client, "_sync", new_callable=AsyncMock) as sync:
            stream = client.observe_status(renew_interval=0.01)
            results = [await anext(stream) for _ in range(3)]
            await stream.aclose()

        assert results == [{"power": True}, {"power": False}, {"power": True}]
        assert context.request.call_count == 2
        assert all(c.args[0].opt.observe == 0 for c in context.request.call_args_list)
        first.observation.cancel.assert_called_once_with()
        second.observation.cancel.assert_called_once_with()
        sync.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_default_interval_follows_max_age(self):
        client, context, _ = _observing_client()
        first = _requester('{"power": true}', max_age=1)
        second = _requester('{"power": false}')
        context.request.side_effect = [first, second]
        loop = asyncio.get_running_loop()

        stream = client.observe_status()
        await anext(stream)
        started = loop.time()
        assert await anext(stream) == {"power": False}
        await stream.aclose()

        assert 0.9 <= loop.time() - started < 5
        first.observation.cancel.assert_called_once_with()

    @pytest.mark.parametrize(
        ("max_age", "expected"),
        [(30, 30), (None, 60), (0, 60), (-5, 60), (True, 60), ("60", 60)],
    )
    def test_max_age_falls_back_for_unusable_values(self, max_age, expected):
        assert Client._max_age(_response("{}", max_age)) == expected

    def test_max_age_falls_back_when_the_option_is_missing(self):
        response = MagicMock()
        response.opt = object()
        assert Client._max_age(response) == 60

    @pytest.mark.asyncio
    async def test_renewal_with_an_unchanged_status_is_not_yielded(self):
        client, context, _ = _observing_client()
        first = _requester('{"power": true}')
        second = _requester('{"power": true}')
        context.request.side_effect = [first, second]
        second.observation.push(_response('{"power": false}'))

        stream = client.observe_status(renew_interval=0.01)
        results = [await anext(stream) for _ in range(2)]
        await stream.aclose()

        assert results == [{"power": True}, {"power": False}]
        assert context.request.call_count == 2

    @pytest.mark.asyncio
    async def test_failed_renewal_raises_and_cancels_both_observations(self):
        client, context, _ = _observing_client()
        first = _requester('{"power": true}')
        second = _requester(error=NetworkError("unreachable"))
        context.request.side_effect = [first, second]

        stream = client.observe_status(renew_interval=0.01)
        await anext(stream)
        with pytest.raises(NetworkError):
            await anext(stream)

        first.observation.cancel.assert_called_once_with()
        second.observation.cancel.assert_called_once_with()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("late", ['{"power": false}', '{"power": true}'])
    async def test_unanswered_renewal_is_kept_and_its_late_answer_yielded(self, late):
        # AWS_Philips_AIR_Combo@86 pushes only to the newest token and answers
        # a registration on its next state change, possibly minutes later. The
        # late answer is yielded like a notification, even when unchanged.
        client, context, _ = _observing_client()
        first = _requester('{"power": true}')
        second = _requester(None)
        context.request.side_effect = [first, second]

        with patch.object(client_module, "RENEWAL_TIMEOUT", 0):
            stream = client.observe_status(renew_interval=0.2)
            assert await anext(stream) == {"power": True}
            waiting = asyncio.ensure_future(anext(stream))
            await _until(lambda: first.observation.cancelled)
            assert not waiting.done()
            assert not second.response.cancelled()
            second.response.set_result(_response(late))
            assert await waiting == json.loads(late)
            second.observation.push(_response('{"power": "push"}'))
            assert await anext(stream) == {"power": "push"}
            second.observation.cancel.assert_not_called()
            await stream.aclose()

        assert context.request.call_count == 2
        first.observation.cancel.assert_called_once_with()
        second.observation.cancel.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_next_unanswered_renewal_replaces_the_kept_one(self):
        client, context, _ = _observing_client()
        first = _requester('{"power": true}')
        second = _requester(None)
        third = _requester(None)
        context.request.side_effect = [first, second, third]

        with patch.object(client_module, "RENEWAL_TIMEOUT", 0):
            stream = client.observe_status(renew_interval=0.1)
            await anext(stream)
            late = asyncio.ensure_future(anext(stream))
            await _until(lambda: second.observation.cancelled)
            assert second.response.cancelled()
            third.response.set_result(_response('{"power": false}'))
            assert await late == {"power": False}
            await stream.aclose()

        assert context.request.call_count == 3
        first.observation.cancel.assert_called_once_with()
        second.observation.cancel.assert_called_once_with()
        third.observation.cancel.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_error_answer_to_a_kept_renewal_raises(self):
        client, context, _ = _observing_client()
        first = _requester('{"power": true}')
        second = _requester(None)
        context.request.side_effect = [first, second]

        with patch.object(client_module, "RENEWAL_TIMEOUT", 0):
            stream = client.observe_status(renew_interval=0.2)
            await anext(stream)
            late = asyncio.ensure_future(anext(stream))
            await _until(lambda: first.observation.cancelled)
            second.response.set_exception(NetworkError("unreachable"))
            with pytest.raises(NetworkError):
                await late

        first.observation.cancel.assert_called_once_with()
        second.observation.cancel.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_closing_while_a_renewal_is_kept_drops_it(self):
        client, context, _ = _observing_client()
        first = _requester('{"power": true}')
        second = _requester(None)
        context.request.side_effect = [first, second]

        with patch.object(client_module, "RENEWAL_TIMEOUT", 0):
            stream = client.observe_status(renew_interval=0.2)
            await anext(stream)
            late = asyncio.ensure_future(anext(stream))
            await _until(lambda: first.observation.cancelled)
            late.cancel()
            with pytest.raises(asyncio.CancelledError):
                await late

        assert second.response.cancelled()
        second.observation.cancel.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_cancelling_during_a_renewal_cancels_both_observations(self):
        client, context, _ = _observing_client()
        first = _requester('{"power": true}')
        second = _requester(None)
        context.request.side_effect = [first, second]

        stream = client.observe_status(renew_interval=0.01)
        await anext(stream)
        waiting = asyncio.ensure_future(anext(stream))
        await _until(lambda: context.request.call_count == 2)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting

        assert second.response.cancelled()
        first.observation.cancel.assert_called_once_with()
        second.observation.cancel.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_error_on_the_old_token_during_a_renewal_is_dropped(self):
        client, context, _ = _observing_client()
        first = _requester('{"power": true}')
        second = _requester(None)

        def request(_: Any) -> MagicMock:
            if context.request.call_count == 1:
                return first
            first.observation.push(NetworkError("late error on the old token"))
            return second

        context.request.side_effect = request

        with patch.object(client_module, "RENEWAL_TIMEOUT", 0.02):
            stream = client.observe_status(renew_interval=0.01)
            await anext(stream)
            late = asyncio.ensure_future(anext(stream))
            await _until(lambda: first.observation.cancelled)
            second.response.set_result(_response('{"power": false}'))
            assert await late == {"power": False}
            await stream.aclose()

    @pytest.mark.asyncio
    async def test_push_to_the_old_token_during_a_renewal_is_yielded(self):
        client, context, _ = _observing_client()
        first = _requester('{"power": true}')
        second = _requester(None)

        def request(_: Any) -> MagicMock:
            if context.request.call_count == 1:
                return first
            first.observation.push(_response('{"power": false}'))
            return second

        context.request.side_effect = request

        with patch.object(client_module, "RENEWAL_TIMEOUT", 0.02):
            stream = client.observe_status(renew_interval=0.2)
            await anext(stream)
            assert await anext(stream) == {"power": False}
            await stream.aclose()

        first.observation.cancel.assert_called_once_with()
        assert second.response.cancelled()

    @pytest.mark.asyncio
    async def test_late_answer_during_the_next_renewal_is_yielded(self):
        client, context, _ = _observing_client()
        first = _requester('{"power": true}')
        second = _requester(None)
        third = _requester(None)

        def request(_: Any) -> MagicMock:
            if context.request.call_count == 1:
                return first
            if context.request.call_count == 2:
                return second
            second.response.set_result(_response('{"power": "answer"}'))
            second.observation.push(_response('{"power": "push"}'))
            return third

        context.request.side_effect = request

        with patch.object(client_module, "RENEWAL_TIMEOUT", 0.02):
            stream = client.observe_status(renew_interval=0.05)
            await anext(stream)
            assert await anext(stream) == {"power": "answer"}
            assert await anext(stream) == {"power": "push"}
            await stream.aclose()

        assert context.request.call_count == 3
        second.observation.cancel.assert_called_once_with()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("renew_interval", [0, False])
    async def test_zero_renew_interval_disables_renewal(self, renew_interval):
        client, context, _ = _observing_client()
        first = _requester('{"power": true}', max_age=None)
        context.request.side_effect = [first]

        with patch.object(client_module, "DEFAULT_MAX_AGE", 0.01):
            stream = client.observe_status(renew_interval=renew_interval)
            await anext(stream)
            waiting = asyncio.ensure_future(anext(stream))
            await asyncio.sleep(0.05)
        assert context.request.call_count == 1
        first.observation.push(_response('{"power": false}'))
        assert await waiting == {"power": False}
        await stream.aclose()

        first.observation.cancel.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_cancelling_the_initial_registration_drops_it(self):
        client, context, _ = _observing_client()
        first = _requester(None)
        context.request.side_effect = [first]

        waiting = asyncio.ensure_future(anext(client.observe_status()))
        await _until(lambda: context.request.call_count == 1)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting

        assert first.response.cancelled()
        first.observation.cancel.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_timeout_from_the_observation_itself_propagates(self):
        client, context, _ = _observing_client()
        first = _requester('{"power": true}')
        context.request.side_effect = [first]
        first.observation.push(TimeoutError("transport timeout"))

        stream = client.observe_status(renew_interval=60)
        await anext(stream)
        with pytest.raises(TimeoutError, match="transport timeout"):
            await anext(stream)

        assert context.request.call_count == 1
        # aiocoap ended the observation with the error; no second cancel.
        first.observation.cancel.assert_not_called()

    @pytest.mark.asyncio
    async def test_early_break_cancels_once(self):
        client, context, _ = _observing_client()
        first = _requester('{"power": true}')
        context.request.side_effect = [first]

        stream = client.observe_status()
        async for _ in stream:
            break
        await stream.aclose()

        first.observation.cancel.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_failed_initial_response_cancels_once(self, caplog):
        client, context, _ = _observing_client()
        first = _requester(error=NetworkError("unreachable"))
        context.request.side_effect = [first]

        with pytest.raises(NetworkError):
            await anext(client.observe_status())

        first.observation.cancel.assert_called_once_with()
        assert "network error while observing status" in caplog.text

    @pytest.mark.asyncio
    async def test_rejects_a_negative_renew_interval(self):
        client, _, _ = _observing_client()
        with pytest.raises(ValueError, match="renew_interval"):
            await anext(client.observe_status(renew_interval=-1))

    @pytest.mark.asyncio
    async def test_device_ending_a_renewal_does_not_cancel_twice(self):
        client, context, _ = _observing_client()
        first = _requester('{"power": true}')
        second = _requester('{"power": false}')
        context.request.side_effect = [first, second]
        second.observation.end()

        stream = client.observe_status(renew_interval=0.01)
        results = [status async for status in stream]

        assert results == [{"power": True}, {"power": False}]
        first.observation.cancel.assert_called_once_with()
        second.observation.cancel.assert_not_called()

    @pytest.mark.asyncio
    async def test_network_error_on_the_observation_propagates(self):
        client, context, _ = _observing_client()
        first = _requester('{"power": true}')
        context.request.side_effect = [first]
        first.observation.push(NetworkError("link lost"))

        stream = client.observe_status(renew_interval=60)
        await anext(stream)
        # Callers rely on NetworkError (not an AssertionError) to reconnect.
        with pytest.raises(NetworkError):
            await anext(stream)

        first.observation.cancel.assert_not_called()


def _corrupted_push(encryption: EncryptionContext, reported: str) -> str:
    """Encrypt a status, put two NUL bytes into the ciphertext, re-sign it.

    This mirrors a push captured from an AMF870 (firmware
    AWS_Philips_AIR_Combo@86): the digest is computed over the corrupted
    string, so the digest check passes and bytes.fromhex() fails.
    """
    payload = encryption.encrypt(f'{{"state": {{"reported": {reported}}}}}')
    key, ciphertext = payload[:8], payload[8:-64]
    ciphertext = ciphertext[:40] + "\x00\x00" + ciphertext[42:]
    digest = hashlib.sha256((key + ciphertext).encode()).hexdigest().upper()
    return key + ciphertext + digest


def _unreadable(marker: str = "corrupted") -> Any:
    """Identity decrypt that fails like a corrupted push for payloads containing ``marker``."""

    def decrypt(payload: str) -> str:
        if marker in payload:
            raise ValueError("non-hexadecimal number found in fromhex() arg at position 40")
        return payload

    return decrypt


class TestObserveStatusUndecryptablePush:
    """A successful status response that cannot be decrypted is skipped (#44)."""

    def test_corrupted_push_fails_in_decrypt_after_the_digest_check(self):
        encryption = EncryptionContext()
        encryption.set_client_key("0000000A")
        with pytest.raises(ValueError, match="non-hexadecimal number found in fromhex"):
            encryption.decrypt(_corrupted_push(encryption, '{"power": true}'))

    @pytest.mark.asyncio
    async def test_unreadable_registration_response_waits_for_the_next_push(self, caplog):
        # Push-only firmware answers the registration GET with the next push,
        # so a corrupted push can arrive as the registration response.
        client, context, encryption = _observing_client()
        first = _requester('{"power": "corrupted"}')
        context.request.side_effect = [first]
        first.observation.push(_response('{"power": false}'))
        encryption.decrypt.side_effect = _unreadable()

        stream = client.observe_status(renew_interval=60)
        with caplog.at_level(logging.WARNING, logger="philips_airctrl.coap.client"):
            assert await anext(stream) == {"power": False}
        first.observation.cancel.assert_not_called()
        await stream.aclose()

        assert context.request.call_count == 1
        first.observation.cancel.assert_called_once_with()
        (record,) = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert record.getMessage() == (
            "skipping an unreadable registration status: "
            "non-hexadecimal number found in fromhex() arg at position 40"
        )
        assert "corrupted" not in record.getMessage()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [
            ValueError("non-hexadecimal number found in fromhex() arg at position 40"),
            DigestMismatchError(),
            json.JSONDecodeError("Expecting value", "", 0),
        ],
    )
    async def test_unreadable_notification_is_skipped(self, error, caplog):
        client, context, encryption = _observing_client()
        first = _requester('{"power": true}')
        context.request.side_effect = [first]
        bad = _response('{"power": "corrupted"}')
        first.observation.push(bad)
        first.observation.push(_response('{"power": false}'))

        def decrypt(payload: str) -> str:
            if payload == bad.payload.decode.return_value:
                raise error
            return payload

        encryption.decrypt.side_effect = decrypt
        stream = client.observe_status(renew_interval=60)
        results = [await anext(stream) for _ in range(2)]
        first.observation.cancel.assert_not_called()
        await stream.aclose()

        assert results == [{"power": True}, {"power": False}]
        assert context.request.call_count == 1
        assert "skipping an unreadable notification status" in caplog.text
        first.observation.cancel.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_unreadable_renewal_response_is_skipped(self, caplog):
        client, context, encryption = _observing_client()
        first = _requester('{"power": true}')
        second = _requester('{"power": "corrupted"}')
        context.request.side_effect = [first, second]
        second.observation.push(_response('{"power": false}'))
        encryption.decrypt.side_effect = _unreadable()

        stream = client.observe_status(renew_interval=0.01)
        results = [await anext(stream) for _ in range(2)]
        second.observation.cancel.assert_not_called()
        await stream.aclose()

        assert results == [{"power": True}, {"power": False}]
        assert "skipping an unreadable renewal status" in caplog.text
        first.observation.cancel.assert_called_once_with()
        second.observation.cancel.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_skipped_registration_then_readable_renewal_is_the_first_yield(self):
        client, context, encryption = _observing_client()
        first = _requester('{"power": "corrupted"}')
        second = _requester('{"power": true}')
        context.request.side_effect = [first, second]
        encryption.decrypt.side_effect = _unreadable()

        stream = client.observe_status(renew_interval=0.01)
        assert await anext(stream) == {"power": True}
        await stream.aclose()

        assert context.request.call_count == 2
        first.observation.cancel.assert_called_once_with()
        second.observation.cancel.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_unreadable_registration_then_device_end_yields_nothing(self):
        client, context, encryption = _observing_client()
        first = _requester('{"power": "corrupted"}')
        context.request.side_effect = [first]
        first.observation.end()
        encryption.decrypt.side_effect = _unreadable()

        results = [status async for status in client.observe_status(renew_interval=60)]

        assert results == []
        assert context.request.call_count == 1
        # The device ended the observation itself; no second cancel.
        first.observation.cancel.assert_not_called()

    @pytest.mark.asyncio
    async def test_unreadable_error_response_still_raises(self):
        client, context, encryption = _observing_client()
        first = _requester("{}", successful=False)
        context.request.side_effect = [first]
        encryption.decrypt.side_effect = DigestMismatchError()

        with pytest.raises(DigestMismatchError):
            await anext(client.observe_status())

        first.observation.cancel.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_readable_status_without_state_reported_still_raises(self):
        client, context, _ = _observing_client()
        response = _response("{}")
        response.payload.decode.return_value = '{"state": {}}'
        first = MagicMock()
        first.observation = FakeObservation()

        first.response = asyncio.get_running_loop().create_future()
        first.response.set_result(response)
        context.request.side_effect = [first]

        with pytest.raises(KeyError, match="reported"):
            await anext(client.observe_status())

        first.observation.cancel.assert_called_once_with()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("corrupted_first", [True, False], ids=["registration", "notification"])
    async def test_real_corrupted_push_is_skipped_end_to_end(self, corrupted_first):
        client, context, _ = _observing_client()
        encryption = EncryptionContext()
        encryption.set_client_key("0000000A")
        client._encryption_context = encryption

        def message(payload: str) -> Message:
            return Message(code=CONTENT, payload=payload.encode())

        def encrypted(reported: str) -> Message:
            return message(encryption.encrypt(f'{{"state": {{"reported": {reported}}}}}'))

        corrupted = message(_corrupted_push(encryption, '{"power": true}'))
        if corrupted_first:
            first_response, pushes = corrupted, [encrypted('{"power": false}')]
            expected = [{"power": False}]
        else:
            first_response = encrypted('{"power": true}')
            pushes = [corrupted, encrypted('{"power": false}')]
            expected = [{"power": True}, {"power": False}]

        first = MagicMock()
        first.observation = FakeObservation()

        first.response = asyncio.get_running_loop().create_future()
        first.response.set_result(first_response)
        for push in pushes:
            first.observation.push(push)
        context.request.side_effect = [first]

        stream = client.observe_status(renew_interval=60)
        results = [await anext(stream) for _ in expected]
        first.observation.cancel.assert_not_called()
        await stream.aclose()

        assert results == expected
        first.observation.cancel.assert_called_once_with()
