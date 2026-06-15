"""MQTT real-time connection to Cradlewise via AWS IoT Core.

The cradle reports its telemetry into an AWS IoT **device shadow**. We connect with
**mTLS** using the account's provisioned device certificate (port 8883) — the Cognito
SigV4 / WebSocket path is denied by the account's IoT policy (the broker accepts the
TLS then immediately hangs up). The cert's policy authorizes the ``$aws/things/<id>/
shadow/*`` topics (but NOT the app's ``<id>/cradle_state`` real-time topic), so we read
state from the shadow: an initial ``shadow/get`` plus live ``shadow/update/documents``
pushes. ``state.reported`` carries the same camelCase keys the models expect.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable

_LOGGER = logging.getLogger(__name__)

MQTT_AVAILABLE = True
try:
    from awscrt import mqtt as crt_mqtt
    from awsiot import mqtt_connection_builder
except ImportError:
    MQTT_AVAILABLE = False

_PORT = 8883
_KEEP_ALIVE = 30
_CONNECT_TIMEOUT = 15
_OP_TIMEOUT = 10


class CradlewiseMqtt:
    """Manages the AWS IoT mTLS connection and reads each cradle's device shadow."""

    def __init__(self) -> None:
        self._connection = None
        self._connected = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._cradle_ids: list[str] = []
        self._on_state_update: Callable[[str, dict], None] | None = None

    @property
    def available(self) -> bool:
        return MQTT_AVAILABLE and self._connected

    async def connect(
        self,
        *,
        cert_pem: bytes,
        key_pem: bytes,
        device_id: str,
        cradle_ids: list[str],
        on_state_update: Callable[[str, dict], None],
        iot_endpoint: str | None,
    ) -> None:
        """Connect via mTLS and subscribe to each cradle's shadow.

        ``device_id`` is the provisioned AWS IoT device id, used as the (stable) MQTT
        client id. The device CA from provisioning is intentionally NOT supplied — it is
        the device CA, not the broker's server CA; awscrt's default trust store verifies
        the Amazon-Root-signed endpoint.
        """
        if not MQTT_AVAILABLE:
            _LOGGER.info("awsiotsdk not installed — MQTT unavailable")
            return
        if not iot_endpoint:
            _LOGGER.warning("No IoT endpoint provided — MQTT unavailable")
            return

        self._loop = asyncio.get_running_loop()
        self._cradle_ids = list(cradle_ids)
        self._on_state_update = on_state_update

        try:
            self._connection = await asyncio.to_thread(
                self._build_connection, cert_pem, key_pem, device_id, iot_endpoint
            )
            await asyncio.to_thread(self._connection.connect().result, _CONNECT_TIMEOUT)
            self._connected = True
            _LOGGER.info("Connected to Cradlewise MQTT (mTLS) as %s", device_id)
        except Exception:
            _LOGGER.warning("Failed to connect to MQTT", exc_info=True)
            self._connected = False
            return

        for cradle_id in self._cradle_ids:
            await self._subscribe_cradle(cradle_id)
        await self.request_shadows()

    def _build_connection(
        self, cert_pem: bytes, key_pem: bytes, device_id: str, endpoint: str
    ):
        return mqtt_connection_builder.mtls_from_bytes(
            cert_bytes=cert_pem,
            pri_key_bytes=key_pem,
            endpoint=endpoint,
            port=_PORT,
            client_id=device_id,
            clean_session=True,
            keep_alive_secs=_KEEP_ALIVE,
            on_connection_interrupted=self._on_interrupted,
            on_connection_resumed=self._on_resumed,
        )

    async def _subscribe_cradle(self, cradle_id: str) -> None:
        # get/accepted = response to our shadow/get; update/accepted = live pushes on
        # every shadow change (its "reported" is a delta, merged by the coordinator).
        # update/rejected = the broker's response when one of OUR desired-state writes is
        # refused — logged only, never merged into state.
        # NOTE: update/documents is NOT authorized for this cert's IoT policy — a denied
        # SUBSCRIBE makes the broker drop the whole connection. The app's
        # "<id>/cradle_state" topic is likewise unauthorized, so the alert-type fields it
        # carries are unavailable here — by design.
        state_cb = self._make_callback(cradle_id)
        rejected_cb = self._make_rejected_callback(cradle_id)
        subscriptions = (
            (f"$aws/things/{cradle_id}/shadow/get/accepted", state_cb),
            (f"$aws/things/{cradle_id}/shadow/update/accepted", state_cb),
            (f"$aws/things/{cradle_id}/shadow/update/rejected", rejected_cb),
        )
        for topic, callback in subscriptions:
            try:
                sub_future, _ = self._connection.subscribe(
                    topic=topic, qos=crt_mqtt.QoS.AT_LEAST_ONCE, callback=callback
                )
                await asyncio.to_thread(sub_future.result, _OP_TIMEOUT)
                _LOGGER.debug("Subscribed to %s", topic)
            except Exception:
                _LOGGER.warning("Failed to subscribe to %s", topic, exc_info=True)

    def _make_callback(self, cradle_id: str) -> Callable:
        def _on_message(topic, payload, **kwargs):  # runs on the MQTT thread
            try:
                reported = self._extract_reported(topic, json.loads(payload))
                if reported and self._loop and not self._loop.is_closed():
                    self._loop.call_soon_threadsafe(
                        self._on_state_update, cradle_id, reported
                    )
            except Exception:
                _LOGGER.debug("Failed to parse MQTT message on %s", topic)

        return _on_message

    def _make_rejected_callback(self, cradle_id: str) -> Callable:
        def _on_rejected(topic, payload, **kwargs):  # runs on the MQTT thread
            # shadow/update/rejected carries {"code","message","clientToken"}, not state —
            # surface it so a refused control write is diagnosable, but never merge it.
            try:
                detail = payload.decode(errors="replace")
            except Exception:
                detail = "<unreadable>"
            _LOGGER.warning(
                "Cradlewise shadow update rejected for %s: %s", cradle_id, detail
            )

        return _on_rejected

    @staticmethod
    def _extract_reported(topic: str, data: dict) -> dict | None:
        """Pull the reported state out of a shadow payload.

        Both get/accepted (full state) and update/accepted (changed-fields delta) use
        ``{"state": {"reported": {...}}}``; the coordinator merges either shape.
        """
        return data.get("state", {}).get("reported", data)

    async def request_shadows(self) -> None:
        """Publish an empty shadow/get for each cradle to fetch the current state."""
        if not self._connection:
            return
        for cradle_id in self._cradle_ids:
            try:
                pub_future, _ = self._connection.publish(
                    topic=f"$aws/things/{cradle_id}/shadow/get",
                    payload="{}",
                    qos=crt_mqtt.QoS.AT_LEAST_ONCE,
                )
                await asyncio.to_thread(pub_future.result, 5)
            except Exception:
                _LOGGER.debug("Failed to request shadow for %s", cradle_id)

    async def publish_desired(self, cradle_id: str, desired: dict) -> bool:
        """Write a desired-state shadow update for one cradle.

        Controls the crib exactly the way the official app does (its ``SendEvents``
        helper): publish ``{"state": {"desired": <partial>}}`` to
        ``$aws/things/<id>/shadow/update``. The crib reconciles desired→reported and
        echoes the new reported state back on the update/accepted subscription we already
        hold, so a caller can treat its local write as optimistic and let the next push
        reconcile it. Returns True if the broker acknowledged the publish.
        """
        if not self._connection or not self._connected:
            _LOGGER.warning("Cannot publish desired state: MQTT not connected")
            return False
        payload = json.dumps({"state": {"desired": desired}})
        try:
            pub_future, _ = self._connection.publish(
                topic=f"$aws/things/{cradle_id}/shadow/update",
                payload=payload,
                qos=crt_mqtt.QoS.AT_LEAST_ONCE,
            )
            await asyncio.to_thread(pub_future.result, _OP_TIMEOUT)
            _LOGGER.debug("Published desired for %s: %s", cradle_id, payload)
            return True
        except Exception:
            _LOGGER.warning(
                "Failed to publish desired state for %s", cradle_id, exc_info=True
            )
            return False

    def _on_interrupted(self, connection, error, **kwargs):
        _LOGGER.warning("MQTT connection interrupted: %s", error)
        self._connected = False

    def _on_resumed(self, connection, return_code, session_present, **kwargs):
        _LOGGER.info(
            "MQTT connection resumed (code=%s, session_present=%s)",
            return_code,
            session_present,
        )
        self._connected = True
        # clean_session: a resumed connection has no retained subscriptions, so
        # re-subscribe (and re-request shadows) from the event loop.
        if not session_present and self._loop and not self._loop.is_closed():
            asyncio.run_coroutine_threadsafe(self._resubscribe(), self._loop)

    async def _resubscribe(self) -> None:
        for cradle_id in self._cradle_ids:
            await self._subscribe_cradle(cradle_id)
        await self.request_shadows()

    async def disconnect(self) -> None:
        if self._connection:
            try:
                await asyncio.to_thread(self._connection.disconnect().result, 5)
            except Exception:
                pass
        self._connection = None
        self._connected = False

    async def reconnect(
        self,
        *,
        cert_pem: bytes,
        key_pem: bytes,
        device_id: str,
        cradle_ids: list[str],
        on_state_update: Callable[[str, dict], None],
        iot_endpoint: str | None,
    ) -> None:
        await self.disconnect()
        await self.connect(
            cert_pem=cert_pem,
            key_pem=key_pem,
            device_id=device_id,
            cradle_ids=cradle_ids,
            on_state_update=on_state_update,
            iot_endpoint=iot_endpoint,
        )
