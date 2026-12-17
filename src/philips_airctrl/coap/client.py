"""Client to interact with the aiocoap library."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import TYPE_CHECKING, Any, Self, cast

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from types import TracebackType

from aiocoap import Context, Message, Unreliable
from aiocoap.error import NetworkError
from aiocoap.numbers.codes import GET, POST

from philips_airctrl.coap.encryption import DigestMismatchError, EncryptionContext

logger: logging.Logger = logging.getLogger(__name__)

RETRY_DELAY = 0.5
# Max-Age (seconds) assumed when a response carries no usable value; CoAP's
# default Max-Age is also 60 (RFC 7252 §5.10.5).
DEFAULT_MAX_AGE = 60
# How long a renewal waits for its first response before it is kept unanswered.
RENEWAL_TIMEOUT = 10.0


def _discard(future: asyncio.Future[Message]) -> None:
    """Cancel a pending future, or retrieve a finished one's error so asyncio does not log it."""
    if not future.done():
        future.cancel()
    elif not future.cancelled():
        future.exception()


class ClientNotInitialisedError(RuntimeError):
    """Raised when a request is made before the client context exists or after ``shutdown()``."""

    def __init__(self) -> None:
        super().__init__(
            "Client not initialised or already shut down; "
            "use 'await Client.create(...)' or 'async with Client(...)'"
        )


class Client:
    STATUS_PATH = "/sys/dev/status"
    CONTROL_PATH = "/sys/dev/control"
    SYNC_PATH = "/sys/dev/sync"
    INFO_PATH = "/sys/dev/info"

    def __init__(
        self,
        host: str,
        port: int = 5683,
        *,
        transports: list[str] | None = None,
    ) -> None:
        """Initialise client configuration without opening a CoAP context yet.

        Args:
            host: Device address.
            port: Device CoAP port.
            transports: Optional list of aiocoap client transport names (for
                example ``["simple6"]``). Overrides ``AIOCOAP_CLIENT_TRANSPORT``
                when provided; ``None`` preserves aiocoap defaults.
        """
        self.host = host
        self.port = port
        self._transports: list[str] | None = list(transports) if transports is not None else None
        self._client_context: Context | None = None
        self._encryption_context: EncryptionContext | None = None
        # The teardown in flight, if any, and every pending teardown: asyncio
        # only keeps weak references to tasks, so a teardown replaced by a
        # re-initialised client's one must stay referenced until it finishes.
        self._shutdown_task: asyncio.Task[None] | None = None
        self._pending_shutdowns: set[asyncio.Task[None]] = set()

    async def _init(self, sync: bool = True) -> None:
        if self._transports is None:
            self._client_context = await Context.create_client_context()
        else:
            self._client_context = await Context.create_client_context(
                transports=list(self._transports)
            )
        self._encryption_context = EncryptionContext()
        if sync:
            await self._sync()

    @property
    def _context(self) -> Context:
        if self._client_context is None:
            raise ClientNotInitialisedError
        return self._client_context

    @property
    def _encryption(self) -> EncryptionContext:
        if self._encryption_context is None:
            raise ClientNotInitialisedError
        return self._encryption_context

    @classmethod
    async def create(
        cls,
        host: str,
        port: int = 5683,
        *,
        sync: bool = True,
        transports: list[str] | None = None,
    ) -> Self:
        """Create a client and its CoAP context.

        Args:
            host: Device address.
            port: Device CoAP port.
            sync: When ``True`` (the default), perform the encrypted sync
                handshake. Pass ``False`` to only read plaintext resources
                such as ``/sys/dev/info``.
            transports: Optional list of aiocoap client transport names (for
                example ``["simple6"]``). Overrides ``AIOCOAP_CLIENT_TRANSPORT``
                when provided; ``None`` preserves aiocoap defaults. Independent
                of ``sync``.
        """
        obj = cls(host, port, transports=transports)
        await obj._init(sync=sync)
        return obj

    async def __aenter__(self) -> Self:
        await self._init()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.shutdown()

    async def shutdown(self) -> None:
        """Shut down the CoAP context.

        Safe to call repeatedly and concurrently: the context is detached and its
        teardown runs once, in a task owned by the client, so the same aiocoap
        ``Context`` is never shut down twice (aiocoap raises ``AttributeError`` on
        a second ``Context.shutdown()``, and a cancelled one is left half torn
        down). Every caller that arrives while the teardown runs awaits it and
        receives its error, if any. Cancelling a caller propagates to that caller
        only; the teardown keeps running. Once it has finished, further calls are
        no-ops. New requests after shutdown raise ``ClientNotInitialisedError``.
        """
        context, self._client_context = self._client_context, None
        if context is not None:
            started = asyncio.create_task(context.shutdown())
            self._shutdown_task = started
            self._pending_shutdowns.add(started)
            started.add_done_callback(self._shutdown_done)
        in_flight = self._shutdown_task
        if in_flight is not None and not in_flight.done():
            await asyncio.shield(in_flight)

    def _shutdown_done(self, task: asyncio.Task[None]) -> None:
        """Release a finished teardown and retrieve its error.

        Retrieving the error keeps asyncio from reporting it as never retrieved
        when every caller was cancelled before the teardown finished.
        """
        self._pending_shutdowns.discard(task)
        if self._shutdown_task is task:
            self._shutdown_task = None
        if not task.cancelled() and (exc := task.exception()) is not None:
            logger.debug("CoAP context shutdown failed: %r", exc)

    async def _sync(self) -> None:
        logger.debug("syncing")
        sync_request = os.urandom(4).hex().upper()
        request = Message(
            code=POST,
            transport_tuning=Unreliable,
            uri=f"coap://{self.host}:{self.port}{self.SYNC_PATH}",
            payload=sync_request.encode(),
        )
        response = await self._context.request(request).response
        client_key = response.payload.decode()
        logger.debug("synced: %s", client_key)
        self._encryption.set_client_key(client_key)

    async def get_status(self, observe: bool = True) -> tuple[dict[str, Any], int]:
        """Fetch the device status once.

        Philips devices only serve the status resource through the CoAP Observe
        mechanism, so the Observe option is always sent to elicit a response.
        The ``observe`` flag controls what happens to that registration after
        the first response is received.

        Args:
            observe: When ``True`` (the default), the registered observation is
                left in place, preserving the historical behaviour. Pass
                ``observe=False`` for one-shot reads (discovery probes, bounded
                polling, single status checks) to immediately cancel the
                observation after the first response. This avoids leaving a
                lingering server-side subscription on devices that have a
                limited number of observer slots.

        Returns:
            A tuple of the reported state dict and the CoAP ``max_age`` value.
        """
        logger.debug("retrieving status")
        request = Message(
            code=GET,
            transport_tuning=Unreliable,
            uri=f"coap://{self.host}:{self.port}{self.STATUS_PATH}",
        )
        request.opt.observe = 0
        requester = self._context.request(request)
        try:
            response = await requester.response
        except NetworkError:
            logger.error("network error while retrieving status")
            raise
        if not observe:
            # One-shot read: cancel the observation so no lingering
            # server-side subscription remains on the device.
            logger.debug("cancelling one-shot observation")
            self._cancel_observation(requester)
        payload_encrypted = response.payload.decode()
        payload = self._encryption.decrypt(payload_encrypted)
        logger.debug("status: %s", payload)
        state_reported = json.loads(payload)
        max_age = self._max_age(response)
        logger.debug("max age = %s", max_age)
        return cast("dict[str, Any]", state_reported["state"]["reported"]), max_age

    @staticmethod
    def _max_age(response: Any) -> int:
        """Return the response's Max-Age, falling back to DEFAULT_MAX_AGE.

        A missing, non-integer or non-positive value falls back, so a renewal
        schedule built on it can never become a busy loop.
        """
        try:
            max_age = response.opt.max_age
        except AttributeError:
            logger.debug("no max age found in CoAP options")
            return DEFAULT_MAX_AGE
        if isinstance(max_age, bool) or not isinstance(max_age, int) or max_age <= 0:
            return DEFAULT_MAX_AGE
        return max_age

    @staticmethod
    def _cancel_observation(requester: Any) -> None:
        """Cancel a requester's observation unless aiocoap already ended it.

        aiocoap cancels an observation itself when it ends with an error or
        the device stops it, and asserts against a second cancel.
        """
        if not requester.observation.cancelled:
            requester.observation.cancel()

    def _decrypt_status(self, response: Any) -> dict[str, Any]:
        payload = self._encryption.decrypt(response.payload.decode())
        logger.debug("observation status: %s", payload)
        status = json.loads(payload)
        return cast("dict[str, Any]", status["state"]["reported"])

    def _read_observed_status(self, response: Any, source: str) -> dict[str, Any] | None:
        """Decrypt an observed status, or return ``None`` if it cannot be read.

        Some firmware occasionally sends a status whose ciphertext is not valid
        hex (for example NUL bytes inside it) with a digest computed over the
        corrupted string. Such a status cannot be read, but the observation
        itself is still healthy, so it is logged and skipped instead of ending
        the stream. Only successful responses are skipped: an error response
        carries no encrypted status, so its error still propagates.
        """
        try:
            return self._decrypt_status(response)
        except (DigestMismatchError, ValueError) as err:
            if not response.code.is_successful():
                raise
            logger.warning("skipping an unreadable %s status: %s", source, err)
            return None

    async def _register_status_observation(
        self, timeout: float | None = None
    ) -> tuple[Any, Message | None]:
        """Register an Observe on the status resource and wait for its first response.

        With ``timeout``, returns ``None`` as the response when unanswered in
        time; its future stays pending. A failure or cancellation cancels the
        registration before it propagates.
        """
        request = Message(
            code=GET,
            transport_tuning=Unreliable,
            uri=f"coap://{self.host}:{self.port}{self.STATUS_PATH}",
        )
        request.opt.observe = 0
        requester = self._context.request(request)
        try:
            done, _ = await asyncio.wait({requester.response}, timeout=timeout)
            response: Message | None = requester.response.result() if done else None
        except BaseException as err:
            if isinstance(err, NetworkError):
                logger.error("network error while observing status")
            self._cancel_observation(requester)
            _discard(requester.response)
            raise
        return requester, response

    async def observe_status(
        self, *, renew_interval: float | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield the device status, then every status the device pushes.

        Philips devices drop an Observe registration that is not renewed, so
        the stream would otherwise go silent after a few minutes while the
        device stays reachable. The registration is renewed every Max-Age
        seconds of the latest registration response (RFC 7641 §3.3.1), or
        every ``renew_interval`` seconds when given; ``0`` disables renewal.
        Each renewal sends a new token on the same session and cancels the
        replaced observation. A renewal answered in time is only yielded when
        its status changed.

        Push-only firmware (``AWS_Philips_AIR_Combo@86``) answers only on a
        state change and pushes only to the newest token, so a renewal
        unanswered after ``RENEWAL_TIMEOUT`` stays the active observation and
        its late answer is yielded like a notification.

        A successful status response that cannot be decrypted, including the
        registration response, is logged and skipped, and the observation
        continues, so the first status yielded is the first readable one and
        may come from a later notification or renewal. Error responses, a
        status without ``state.reported`` and network errors still raise, so
        callers can reconnect. A device that stops answering does not raise;
        callers that need liveness should use their own timeout.

        The observation is cancelled whenever the generator exits.

        Raises:
            ValueError: If ``renew_interval`` is negative.
        """
        if renew_interval is not None and renew_interval < 0:
            raise ValueError("renew_interval must not be negative")
        loop = asyncio.get_running_loop()
        logger.debug("observing status")
        requester, response = await self._register_status_observation()
        pending_response: asyncio.Future[Message] | None = None
        next_notification: asyncio.Future[Message] | None = None
        try:
            last_status = self._read_observed_status(response, "registration")
            interval = renew_interval or self._max_age(response)
            # Start the renewal clock before yielding, so time the caller spends
            # on the first status does not delay the first renewal.
            deadline = loop.time() + interval if renew_interval != 0 else None
            notifications = aiter(requester.observation)
            if last_status is not None:
                yield last_status
            while True:
                if next_notification is None:
                    next_notification = asyncio.ensure_future(anext(notifications))
                waiting = {next_notification}
                if pending_response is not None:
                    waiting.add(pending_response)
                timeout = None if deadline is None else max(deadline - loop.time(), 0)
                done, _ = await asyncio.wait(
                    waiting, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
                )
                if pending_response is not None and pending_response in done:
                    response = pending_response.result()
                    pending_response = None
                    logger.debug("late answer to a status observation renewal")
                    interval = renew_interval or self._max_age(response)
                    deadline = loop.time() + interval
                    status = self._read_observed_status(response, "renewal")
                elif next_notification in done:
                    finished, next_notification = next_notification, None
                    try:
                        response = finished.result()
                    except StopAsyncIteration:
                        # The device ended the observation: stop rather than
                        # re-register against a resource that refuses Observe.
                        return
                    status = self._read_observed_status(response, "notification")
                else:
                    logger.debug("renewing status observation")
                    new_requester, response = await self._register_status_observation(
                        timeout=RENEWAL_TIMEOUT
                    )
                    # Statuses that reached the replaced observation while the
                    # renewal waited are still yielded, oldest first: aiocoap
                    # settles the first response before any notification.
                    arrived = []
                    for future in (pending_response, next_notification):
                        if future is None:
                            continue
                        if future.done() and not future.cancelled() and not future.exception():
                            arrived.append(future.result())
                        else:
                            _discard(future)
                    next_notification = None
                    self._cancel_observation(requester)
                    requester = new_requester
                    notifications = aiter(requester.observation)
                    pending_response = requester.response if response is None else None
                    for item in arrived:
                        status = self._read_observed_status(item, "notification")
                        if status is not None:
                            last_status = status
                            yield status
                    if response is None:
                        logger.debug(
                            "status observation renewal unanswered after %s seconds, keeping it",
                            RENEWAL_TIMEOUT,
                        )
                        deadline = loop.time() + interval
                        continue
                    interval = renew_interval or self._max_age(response)
                    deadline = loop.time() + interval
                    status = self._read_observed_status(response, "renewal")
                    if status == last_status:
                        continue
                if status is None:
                    continue
                last_status = status
                yield status
        finally:
            if next_notification is not None:
                _discard(next_notification)
            if pending_response is not None:
                _discard(pending_response)
            self._cancel_observation(requester)

    async def set_control_value(
        self, key: str, value: Any, retry_count: int = 5, resync: bool = True
    ) -> bool | None:
        return await self.set_control_values(
            data={key: value}, retry_count=retry_count, resync=resync
        )

    async def set_control_values(
        self, data: dict[str, Any], retry_count: int = 5, resync: bool = True
    ) -> bool | None:
        state_desired = {
            "state": {
                "desired": {
                    "CommandType": "app",
                    "DeviceId": "",
                    "EnduserId": "",
                    **data,
                }
            }
        }
        payload = json.dumps(state_desired)
        logger.debug("REQUEST: %s", payload)
        payload_encrypted = self._encryption.encrypt(payload)

        for attempt in range(retry_count + 1):
            request = Message(
                code=POST,
                transport_tuning=Unreliable,
                uri=f"coap://{self.host}:{self.port}{self.CONTROL_PATH}",
                payload=payload_encrypted.encode(),
            )
            response = await self._context.request(request).response
            logger.debug("RESPONSE: %s", response.payload)
            result = json.loads(response.payload)
            if result.get("status") == "success":
                return True
            if resync:
                logger.debug("set_control_value failed. resyncing...")
                await self._sync()
            if attempt < retry_count:
                logger.debug("set_control_value failed. retrying...")
                await asyncio.sleep(RETRY_DELAY)

        logger.error("set_control_value failed: %s", data)
        return False

    async def get_device_info(self) -> dict[str, Any]:
        """Read the plaintext /sys/dev/info resource without encryption.

        This endpoint is available on all Philips firmware variants and does not
        require the encrypted sync handshake.  It is particularly useful for
        push-only firmware (e.g. ``AWS_Philips_AIR_Combo`` used by CX7550/01)
        that never answers a direct ``GET`` of ``/sys/dev/status``.

        Returns:
            A dict containing the device identity fields returned by the device
            (typically ``modelid``, ``name``, ``device_id``, etc.).

        Raises:
            aiocoap.error.NetworkError: If the device is unreachable.
        """
        logger.debug("retrieving device info")
        request = Message(
            code=GET,
            transport_tuning=Unreliable,
            uri=f"coap://{self.host}:{self.port}{self.INFO_PATH}",
        )
        requester = self._context.request(request)
        try:
            response = await requester.response
        except NetworkError:
            logger.error("network error while retrieving device info")
            raise
        payload = response.payload.decode()
        logger.debug("device info: %s", payload)
        return dict(json.loads(payload))
