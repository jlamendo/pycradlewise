"""Tests for pycradlewise.mqtt."""

import asyncio
import json
from unittest.mock import MagicMock, patch

import pytest

from pycradlewise.mqtt import CradlewiseMqtt, MQTT_AVAILABLE

CONNECT_KW = dict(
    cert_pem=b"-----BEGIN CERTIFICATE-----\nx\n-----END CERTIFICATE-----\n",
    key_pem=b"-----BEGIN RSA PRIVATE KEY-----\nx\n-----END RSA PRIVATE KEY-----\n",
    device_id="dev-1",
    iot_endpoint="test-endpoint.iot.us-east-1.amazonaws.com",
)


class TestCradlewiseMqtt:
    def test_init(self):
        mqtt = CradlewiseMqtt()
        assert mqtt.available is False
        assert mqtt._connected is False
        assert mqtt._connection is None

    @pytest.mark.asyncio
    async def test_connect_without_awsiotsdk(self):
        mqtt = CradlewiseMqtt()
        with patch("pycradlewise.mqtt.MQTT_AVAILABLE", False):
            await mqtt.connect(
                cradle_ids=["c1"], on_state_update=lambda cid, state: None, **CONNECT_KW
            )
        assert mqtt._connected is False

    @pytest.mark.asyncio
    @pytest.mark.skipif(not MQTT_AVAILABLE, reason="awsiotsdk not installed")
    async def test_connect_without_endpoint(self):
        mqtt = CradlewiseMqtt()
        kw = {**CONNECT_KW, "iot_endpoint": None}
        await mqtt.connect(cradle_ids=["c1"], on_state_update=lambda cid, state: None, **kw)
        assert mqtt._connected is False

    @pytest.mark.asyncio
    @pytest.mark.skipif(not MQTT_AVAILABLE, reason="awsiotsdk not installed")
    async def test_connect_success(self):
        mqtt = CradlewiseMqtt()

        mock_connection = MagicMock()
        mock_future = MagicMock()
        mock_future.result.return_value = None
        mock_connection.connect.return_value = mock_future
        mock_connection.subscribe.return_value = (mock_future, 1)
        mock_connection.publish.return_value = (mock_future, 1)

        with patch.object(mqtt, "_build_connection", return_value=mock_connection):
            await mqtt.connect(
                cradle_ids=["cradle-1"], on_state_update=lambda cid, state: None,
                **CONNECT_KW,
            )

        assert mqtt._connected is True
        assert mqtt.available is True
        # Three shadow topics per cradle (get/accepted + update/accepted + update/rejected)
        assert mock_connection.subscribe.call_count == 3
        # One shadow/get request per cradle
        assert mock_connection.publish.call_count == 1

    @pytest.mark.asyncio
    @pytest.mark.skipif(not MQTT_AVAILABLE, reason="awsiotsdk not installed")
    async def test_connect_failure(self):
        mqtt = CradlewiseMqtt()

        mock_connection = MagicMock()
        mock_future = MagicMock()
        mock_future.result.side_effect = Exception("Connection refused")
        mock_connection.connect.return_value = mock_future

        with patch.object(mqtt, "_build_connection", return_value=mock_connection):
            await mqtt.connect(
                cradle_ids=["c1"], on_state_update=lambda cid, state: None, **CONNECT_KW
            )

        assert mqtt._connected is False
        assert mqtt.available is False

    @pytest.mark.asyncio
    @pytest.mark.skipif(not MQTT_AVAILABLE, reason="awsiotsdk not installed")
    async def test_disconnect(self):
        mqtt = CradlewiseMqtt()
        mqtt._connected = True
        mock_connection = MagicMock()
        mock_future = MagicMock()
        mock_future.result.return_value = None
        mock_connection.disconnect.return_value = mock_future
        mqtt._connection = mock_connection

        await mqtt.disconnect()
        assert mqtt._connected is False
        assert mqtt._connection is None
        mock_connection.disconnect.assert_called_once()

    @pytest.mark.asyncio
    async def test_disconnect_when_not_connected(self):
        mqtt = CradlewiseMqtt()
        await mqtt.disconnect()  # Should not raise

    @pytest.mark.asyncio
    @pytest.mark.skipif(not MQTT_AVAILABLE, reason="awsiotsdk not installed")
    async def test_reconnect(self):
        mqtt = CradlewiseMqtt()
        mqtt._connected = True
        mock_connection = MagicMock()
        mock_future = MagicMock()
        mock_future.result.return_value = None
        mock_connection.disconnect.return_value = mock_future
        mock_connection.connect.return_value = mock_future
        mock_connection.subscribe.return_value = (mock_future, 1)
        mock_connection.publish.return_value = (mock_future, 1)
        mqtt._connection = mock_connection

        with patch.object(mqtt, "_build_connection", return_value=mock_connection):
            await mqtt.reconnect(
                cradle_ids=["c1"], on_state_update=lambda cid, state: None, **CONNECT_KW
            )

        mock_connection.disconnect.assert_called_once()
        assert mqtt._connected is True

    def test_on_interrupted(self):
        mqtt = CradlewiseMqtt()
        mqtt._connected = True
        mqtt._on_interrupted(None, Exception("network error"))
        assert mqtt._connected is False

    def test_on_resumed(self):
        mqtt = CradlewiseMqtt()
        mqtt._connected = False
        # session retained → connected, no resubscribe needed
        mqtt._on_resumed(None, 0, True)
        assert mqtt._connected is True

    @pytest.mark.asyncio
    @pytest.mark.skipif(not MQTT_AVAILABLE, reason="awsiotsdk not installed")
    async def test_publish_desired_wraps_state_desired(self):
        """publish_desired sends {"state":{"desired":...}} to the cradle's shadow/update."""
        mqtt = CradlewiseMqtt()
        mqtt._connected = True
        mock_connection = MagicMock()
        mock_future = MagicMock()
        mock_future.result.return_value = None
        mock_connection.publish.return_value = (mock_future, 1)
        mqtt._connection = mock_connection

        ok = await mqtt.publish_desired("cradle-1", {"actuator": {"on": True}})

        assert ok is True
        kwargs = mock_connection.publish.call_args[1]
        assert kwargs["topic"] == "$aws/things/cradle-1/shadow/update"
        assert json.loads(kwargs["payload"]) == {
            "state": {"desired": {"actuator": {"on": True}}}
        }

    @pytest.mark.asyncio
    async def test_publish_desired_when_not_connected(self):
        mqtt = CradlewiseMqtt()
        assert await mqtt.publish_desired("c1", {"x": 1}) is False

    def test_rejected_callback_does_not_dispatch_state(self):
        """A rejected payload must never be merged into cradle state."""
        mqtt = CradlewiseMqtt()
        dispatched = []
        mqtt._on_state_update = lambda cid, state: dispatched.append(state)
        cb = mqtt._make_rejected_callback("c1")
        cb("$aws/things/c1/shadow/update/rejected", b'{"code":400,"message":"nope"}')
        assert dispatched == []

    def test_extract_reported_get_accepted(self):
        data = {"state": {"reported": {"babyPresent": True}}}
        assert CradlewiseMqtt._extract_reported(
            "$aws/things/c1/shadow/get/accepted", data
        ) == {"babyPresent": True}

    def test_extract_reported_update_delta(self):
        data = {"state": {"reported": {"babySleepState": 3}}, "version": 7}
        assert CradlewiseMqtt._extract_reported(
            "$aws/things/c1/shadow/update/accepted", data
        ) == {"babySleepState": 3}

    @pytest.mark.asyncio
    @pytest.mark.skipif(not MQTT_AVAILABLE, reason="awsiotsdk not installed")
    async def test_subscribe_callback_parses_shadow(self):
        """The MQTT message callback parses shadow payloads and dispatches to the loop."""
        mqtt = CradlewiseMqtt()
        mqtt._loop = asyncio.get_running_loop()

        received = {}

        def on_update(cradle_id, state):
            received["cradle_id"] = cradle_id
            received["state"] = state

        mqtt._on_state_update = on_update
        mock_connection = MagicMock()
        mock_future = MagicMock()
        mock_future.result.return_value = None
        mqtt._connection = mock_connection

        callbacks = []

        def fake_subscribe(topic, qos, callback):
            callbacks.append(callback)
            return (mock_future, 1)

        mock_connection.subscribe.side_effect = fake_subscribe

        await mqtt._subscribe_cradle("cradle-1")

        payload = json.dumps(
            {"state": {"reported": {"babyPresent": True, "detectedCradleMode": "Normal"}}}
        ).encode()
        callbacks[0]("$aws/things/cradle-1/shadow/get/accepted", payload)
        await asyncio.sleep(0)  # let call_soon_threadsafe run

        assert received["cradle_id"] == "cradle-1"
        assert received["state"]["babyPresent"] is True
        assert received["state"]["detectedCradleMode"] == "Normal"

    @pytest.mark.asyncio
    @pytest.mark.skipif(not MQTT_AVAILABLE, reason="awsiotsdk not installed")
    async def test_subscribe_callback_handles_bad_json(self):
        """Callback should not crash on invalid JSON."""
        mqtt = CradlewiseMqtt()
        mqtt._loop = asyncio.get_running_loop()
        mqtt._on_state_update = lambda cid, state: None

        mock_connection = MagicMock()
        mock_future = MagicMock()
        mock_future.result.return_value = None
        mqtt._connection = mock_connection

        callbacks = []
        mock_connection.subscribe.side_effect = (
            lambda topic, qos, callback: (callbacks.append(callback), (mock_future, 1))[1]
        )

        await mqtt._subscribe_cradle("c1")
        callbacks[0]("topic", b"not json")  # Should not raise

    @pytest.mark.skipif(not MQTT_AVAILABLE, reason="awsiotsdk not installed")
    def test_build_connection(self):
        mqtt = CradlewiseMqtt()
        with patch("pycradlewise.mqtt.mqtt_connection_builder") as mock_builder:
            mock_builder.mtls_from_bytes.return_value = MagicMock()
            mqtt._build_connection(
                CONNECT_KW["cert_pem"], CONNECT_KW["key_pem"], "dev-1",
                "test-endpoint.iot.us-east-1.amazonaws.com",
            )

            mock_builder.mtls_from_bytes.assert_called_once()
            kwargs = mock_builder.mtls_from_bytes.call_args[1]
            assert kwargs["endpoint"] == "test-endpoint.iot.us-east-1.amazonaws.com"
            assert kwargs["port"] == 8883
            assert kwargs["client_id"] == "dev-1"
            assert kwargs["clean_session"] is True
