"""Live-video WebRTC client for the Cradlewise Smart Crib.

Reverse-engineered from the Cradlewise Android app (``com.cradlewise.nini.app``):
the live feed is a **Janus videoroom** stream. The app:

1. ``GET /cradles/{cradleId}/videoRoom?deviceId=...`` → ``VideoRoomResponse``
   (``lb_endpoint`` WebSocket URL, ``room_id``, ``pin``, ``opaque_id``,
   ``video_room_auth_secret``).
2. Opens a WebSocket to ``lb_endpoint`` (subprotocol ``janus-protocol``) with signed
   ``X-*`` headers (see :func:`build_ws_auth_headers`).
3. Janus flow: ``create`` session → ``attach`` ``janus.plugin.videoroom`` → ``join`` as
   *publisher* to enumerate feeds → pick the cradle's publisher → attach a second
   (subscriber) handle → ``join`` as *subscriber* to that feed → Janus sends an SDP
   **offer** → we reply with an **answer** → ICE (Google STUN + a fixed Amazon TURN
   relay, creds ``user`` / ``root``) → ``start``.

This module reproduces that flow with :mod:`aiortc` as the answering peer and exposes
the received :class:`aiortc.mediastreams.MediaStreamTrack` so callers (e.g. a Home
Assistant camera) can consume or re-publish the H.264 video.

Requires the ``video`` extra: ``pip install 'pycradlewise[video]'``.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

import aiohttp

from .auth import CradlewiseAuth
from .client import CradlewiseClient
from .exceptions import CradlewiseApiError, CradlewiseError

try:  # the heavy media stack is optional
    from aiortc import (
        RTCConfiguration,
        RTCIceCandidate,
        RTCIceServer,
        RTCPeerConnection,
        RTCSessionDescription,
    )
    from aiortc.sdp import candidate_from_sdp

    AIORTC_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised only without the extra
    AIORTC_AVAILABLE = False

try:  # AWS IoT MQTT transport (ships with awsiotsdk, a hard dependency)
    from awscrt import auth as crt_auth
    from awscrt import mqtt as crt_mqtt
    from awsiot import mqtt_connection_builder

    MQTT_AVAILABLE = True
except ImportError:  # pragma: no cover
    MQTT_AVAILABLE = False

_LOGGER = logging.getLogger(__name__)

# ICE servers, hardcoded in the app (WebRtcConstants.IceServer / AmazonTurnCred).
GOOGLE_STUN = "stun:stun.l.google.com:19302"
AMAZON_TURN = "turn:ec2-34-226-215-23.compute-1.amazonaws.com:3478"
TURN_USERNAME = "user"
TURN_PASSWORD = "root"

# WebSocket auth (WebSocketController.createWebSocket / AwsSignature).
_X_ORIGIN_VALUE = "20000"
_SIGNED_KEYS = "X-Origin,X-CId,X-DId,X-Timestamp,X-SId"
_JANUS_SUBPROTOCOL = "janus-protocol"
_VIDEOROOM_PLUGIN = "janus.plugin.videoroom"

_KEEPALIVE_SECS = 25
_STEP_TIMEOUT = 20.0


def _now_utc_z() -> str:
    """UTC timestamp matching the app's getLocalTimeInUTCZ.

    The app uses ``SimpleDateFormat("yyyyMMddHHmmssSSSSSS")`` + ``"Z"`` (compact, e.g.
    ``20260615034851000525Z``) — NOT ISO-8601. The videoRoom server independently
    parses ``X-Timestamp`` for freshness in exactly this format, so an ISO-8601 value
    makes the WebSocket upgrade fail with 403 even though the HMAC signature is valid.
    """
    dt = datetime.now(timezone.utc)
    return dt.strftime("%Y%m%d%H%M%S") + f"{dt.microsecond // 1000:06d}" + "Z"


def build_ws_auth_headers(
    cradle_id: str, device_id: str, auth_secret: str
) -> dict[str, str]:
    """Build the signed ``X-*`` + ``Authorization`` headers for the Janus WebSocket.

    Reproduces ``AwsSignature.generateHmacSignature``:
    canonical = "\\n".join(f"{key.lower()}:{value}" for key in X-Signed-Keys);
    sha = sha256_hex(canonical); Authorization = "HMAC " + hmac_sha256_hex(secret, sha).
    """
    headers = {
        "X-Origin": _X_ORIGIN_VALUE,
        "X-CId": cradle_id,
        "X-DId": device_id,
        "X-Timestamp": _now_utc_z(),
        "X-SId": str(uuid.uuid4()),
        "X-Signed-Keys": _SIGNED_KEYS,
    }
    canonical = "\n".join(
        f"{key.lower()}:{headers[key]}" for key in _SIGNED_KEYS.split(",")
    )
    sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    sig = hmac.new(auth_secret.encode("utf-8"), sha.encode("utf-8"), hashlib.sha256).hexdigest()
    headers["Authorization"] = f"HMAC {sig}"
    return headers


def _txn() -> str:
    return uuid.uuid4().hex[:12]


class CradlewiseVideoClient:
    """Subscribe to a cradle's Janus videoroom feed and expose the video track.

    Usage::

        client = CradlewiseClient(auth)
        video = CradlewiseVideoClient(client, cradle_id)
        track = await video.start()          # waits until the media track arrives
        frame = await track.recv()           # aiortc VideoFrame (decoded)
        ...
        await video.stop()
    """

    def __init__(
        self,
        client: CradlewiseClient,
        cradle_id: str,
        *,
        device_id: str | None = None,
        on_track: Callable[[Any], None] | None = None,
    ) -> None:
        if not AIORTC_AVAILABLE:
            raise CradlewiseError(
                "aiortc is not installed; install with: pip install 'pycradlewise[video]'"
            )
        self._client = client
        self._cradle_id = cradle_id
        # The app sends a per-install device id; any stable UUID works for our client.
        self._device_id = device_id or f"ha-{uuid.uuid4().hex[:12]}"
        self._on_track = on_track

        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._pc: RTCPeerConnection | None = None
        self._recv_task: asyncio.Task | None = None
        self._keepalive_task: asyncio.Task | None = None

        self._session_id: int | None = None
        self._pub_handle: int | None = None
        self._sub_handle: int | None = None
        self._private_id: int | None = None
        self._feed_id: int | None = None
        self._room_id: int | str | None = None
        self._pin: str = ""

        # transaction -> queue of matching messages
        self._pending: dict[str, asyncio.Queue] = {}
        # Janus trickles its ICE candidates immediately after the SDP offer — before
        # _answer creates self._pc. Buffer those early arrivals and flush them once the
        # PC + remoteDescription exist (see _answer / _add_remote_candidate).
        self._pending_cands: list[dict[str, Any]] = []
        self._ice_ready: bool = False
        self._track_ready: asyncio.Future | None = None
        self.track: Any = None

    # ── public API ────────────────────────────────────────────────────────

    async def start(self, timeout: float = 45.0) -> Any:
        """Run the full handshake and return the received video MediaStreamTrack."""
        self._track_ready = asyncio.get_running_loop().create_future()
        await self._connect_ws()
        self._recv_task = asyncio.ensure_future(self._receive_loop())
        try:
            await asyncio.wait_for(self._handshake(), timeout=timeout)
            self.track = await asyncio.wait_for(self._track_ready, timeout=timeout)
        except Exception:
            await self.stop()
            raise
        self._keepalive_task = asyncio.ensure_future(self._keepalive_loop())
        return self.track

    async def stop(self) -> None:
        for task in (self._keepalive_task, self._recv_task):
            if task:
                task.cancel()
        if self._pc:
            try:
                await self._pc.close()
            except Exception:
                pass
        if self._ws and not self._ws.closed:
            await self._ws.close()
        if self._session and not self._session.closed:
            await self._session.close()

    # ── connection / signaling ──────────────────────────────────────────────

    async def _connect_ws(self) -> None:
        await self._client.auth.ensure_valid()
        details = await self._client.get_video_room_details(
            self._cradle_id, self._device_id
        )
        lb_endpoint = details.get("lb_endpoint")
        secret = details.get("video_room_auth_secret")
        self._room_id = details.get("room_id")
        self._pin = details.get("pin") or ""
        self._opaque_id = details.get("opaque_id") or f"ha-{uuid.uuid4().hex[:8]}"
        if not lb_endpoint or not secret:
            raise CradlewiseApiError(
                f"videoRoom response missing lb_endpoint/secret: {details}"
            )
        headers = build_ws_auth_headers(self._cradle_id, self._device_id, secret)
        _LOGGER.debug("Connecting Janus WS %s (room=%s)", lb_endpoint, self._room_id)
        self._session = aiohttp.ClientSession()
        self._ws = await self._session.ws_connect(
            lb_endpoint, protocols=(_JANUS_SUBPROTOCOL,), headers=headers, heartbeat=None
        )

    async def _send(self, msg: dict[str, Any]) -> None:
        assert self._ws is not None
        _LOGGER.debug("→ janus %s", msg.get("janus"))
        await self._ws.send_str(json.dumps(msg))

    async def _request(
        self, msg: dict[str, Any], accept: Callable[[dict], bool]
    ) -> dict[str, Any]:
        """Send a message with a transaction id and await the matching reply.

        Skips intermediate ``ack`` frames; raises on ``error``.
        """
        transaction = msg.setdefault("transaction", _txn())
        queue: asyncio.Queue = asyncio.Queue()
        self._pending[transaction] = queue
        try:
            await self._send(msg)
            while True:
                reply = await asyncio.wait_for(queue.get(), timeout=_STEP_TIMEOUT)
                if reply.get("janus") == "ack":
                    continue
                if reply.get("janus") == "error" or reply.get("error"):
                    raise CradlewiseApiError(f"Janus error: {reply}")
                pd_err = (
                    reply.get("plugindata", {}).get("data", {}).get("error")
                )
                if pd_err:
                    raise CradlewiseApiError(f"videoroom error: {pd_err}")
                if accept(reply):
                    return reply
        finally:
            self._pending.pop(transaction, None)

    async def _handshake(self) -> None:
        # 1) create session
        reply = await self._request(
            {"janus": "create"}, lambda m: m.get("janus") == "success"
        )
        self._session_id = reply["data"]["id"]

        # 2) attach videoroom plugin (publisher handle)
        reply = await self._request(
            {
                "janus": "attach",
                "plugin": _VIDEOROOM_PLUGIN,
                "session_id": self._session_id,
                "opaque_id": self._opaque_id,
            },
            lambda m: m.get("janus") == "success",
        )
        self._pub_handle = reply["data"]["id"]

        # 3) join the room as publisher to enumerate the cradle's feed
        joined = await self._request(
            {
                "janus": "message",
                "session_id": self._session_id,
                "handle_id": self._pub_handle,
                "body": {
                    "request": "join",
                    "ptype": "publisher",
                    "room": self._room_id,
                    "pin": self._pin,
                    "display": f"{self._device_id}_{int(datetime.now(timezone.utc).timestamp()*1000)}_ha",
                },
            },
            lambda m: m.get("plugindata", {}).get("data", {}).get("videoroom")
            == "joined",
        )
        data = joined["plugindata"]["data"]
        self._private_id = data.get("private_id")
        publishers = data.get("publishers") or []
        if not publishers:
            raise CradlewiseError(
                "No publishers in the video room yet — is the cradle awake/streaming?"
            )
        # The crib is normally the only publisher; prefer one whose display mentions it.
        feed = next(
            (p for p in publishers if self._cradle_id in str(p.get("display", ""))),
            publishers[0],
        )
        self._feed_id = feed["id"]
        _LOGGER.debug("Cradle feed id=%s (private_id=%s)", self._feed_id, self._private_id)

        # 4) attach a second handle for the subscriber
        reply = await self._request(
            {
                "janus": "attach",
                "plugin": _VIDEOROOM_PLUGIN,
                "session_id": self._session_id,
                "opaque_id": self._opaque_id,
            },
            lambda m: m.get("janus") == "success",
        )
        self._sub_handle = reply["data"]["id"]

        # 5) join as subscriber → Janus answers with an SDP offer (in jsep)
        offer_msg = await self._request(
            {
                "janus": "message",
                "session_id": self._session_id,
                "handle_id": self._sub_handle,
                "body": {
                    "request": "join",
                    "ptype": "subscriber",
                    "room": self._room_id,
                    "pin": self._pin,
                    "private_id": self._private_id,
                    "feed": self._feed_id,
                    "streams": [{"feed": self._feed_id}],
                },
            },
            lambda m: m.get("jsep", {}).get("type") == "offer",
        )
        await self._answer(offer_msg["jsep"]["sdp"])

    async def _answer(self, offer_sdp: str) -> None:
        # The hardcoded Amazon TURN relay (WebRtcConstants) is dead — unreachable on
        # both UDP and TCP — and only adds ALLOCATE-timeout latency to gathering.
        # Google STUN (server-reflexive) is enough to reach the cloud Janus media
        # server from an ordinary (endpoint-independent / cone) NAT.
        config = RTCConfiguration(iceServers=[RTCIceServer(urls=GOOGLE_STUN)])
        pc = RTCPeerConnection(configuration=config)
        self._pc = pc

        @pc.on("track")
        def _on_track(track):  # noqa: ANN001
            _LOGGER.info("Received %s track from cradle", track.kind)
            if track.kind == "video" and not self._track_ready.done():
                self._track_ready.set_result(track)
            if self._on_track:
                self._on_track(track)

        @pc.on("connectionstatechange")
        async def _on_state():
            _LOGGER.debug("PC connection state: %s", pc.connectionState)
            if pc.connectionState == "failed" and not self._track_ready.done():
                self._track_ready.set_exception(
                    CradlewiseError("WebRTC connection failed (ICE)")
                )

        await pc.setRemoteDescription(
            RTCSessionDescription(sdp=offer_sdp, type="offer")
        )
        # remoteDescription is set, so addIceCandidate is valid now. Flush any of
        # Janus's trickle candidates that arrived during the handshake (before
        # self._pc existed) — without this its only routable media address is lost
        # and ICE stays in "checking" until Janus hangs up.
        self._ice_ready = True
        pending, self._pending_cands = self._pending_cands, []
        for cand in pending:
            await self._add_remote_candidate(cand)

        answer = await pc.createAnswer()
        # aiortc completes ICE gathering before this returns, so the answer SDP is
        # already non-trickle (candidates embedded).
        await pc.setLocalDescription(answer)

        # 6) start: send the SDP answer back to Janus
        await self._send(
            {
                "janus": "message",
                "session_id": self._session_id,
                "handle_id": self._sub_handle,
                "transaction": _txn(),
                "body": {"request": "start", "room": self._room_id},
                "jsep": {"type": "answer", "sdp": pc.localDescription.sdp},
            }
        )

    async def _add_remote_candidate(self, cand: dict[str, Any]) -> None:
        """Apply a trickled ICE candidate from Janus to the peer connection.

        Janus begins trickling candidates the moment it sends the offer — before
        :meth:`_answer` has created ``self._pc`` / called ``setRemoteDescription``.
        Buffer anything that arrives early and flush it from ``_answer`` once ICE is
        ready; otherwise Janus's candidates (its only routable media address, which
        rotates every session) are dropped and ICE never leaves ``checking``.
        """
        if cand.get("completed"):
            return
        if not self._ice_ready or not self._pc:
            self._pending_cands.append(cand)
            return
        sdp = cand.get("candidate")
        if not sdp:
            return
        try:
            ice = candidate_from_sdp(sdp.split(":", 1)[1] if sdp.startswith("candidate:") else sdp)
            ice.sdpMid = cand.get("sdpMid")
            ice.sdpMLineIndex = cand.get("sdpMLineIndex")
            await self._pc.addIceCandidate(ice)
        except Exception as err:  # pragma: no cover
            _LOGGER.debug("Failed to add remote candidate %s: %s", cand, err)

    async def _receive_loop(self) -> None:
        assert self._ws is not None
        try:
            async for raw in self._ws:
                if raw.type != aiohttp.WSMsgType.TEXT:
                    continue
                msg = json.loads(raw.data)
                transaction = msg.get("transaction")
                janus = msg.get("janus")

                # route trickled candidates from Janus into aiortc
                if janus == "trickle":
                    await self._add_remote_candidate(msg.get("candidate", {}))
                    continue

                if transaction and transaction in self._pending:
                    await self._pending[transaction].put(msg)
                    continue

                # async, unsolicited events (webrtcup, media, hangup, slowlink…)
                if janus in ("webrtcup", "media", "slowlink"):
                    _LOGGER.debug("janus async: %s", janus)
                elif janus in ("hangup", "detached", "timeout"):
                    _LOGGER.info("janus session ended: %s", janus)
                    if not self._track_ready.done():
                        self._track_ready.set_exception(
                            CradlewiseError(f"Janus ended session: {janus}")
                        )
        except asyncio.CancelledError:
            raise
        except Exception as err:  # pragma: no cover
            _LOGGER.debug("receive loop error: %s", err)

    async def _keepalive_loop(self) -> None:
        try:
            while self._ws and not self._ws.closed and self._session_id:
                await asyncio.sleep(_KEEPALIVE_SECS)
                await self._send(
                    {
                        "janus": "keepalive",
                        "session_id": self._session_id,
                        "transaction": _txn(),
                    }
                )
        except asyncio.CancelledError:
            raise
        except Exception as err:  # pragma: no cover
            _LOGGER.debug("keepalive stopped: %s", err)


def _ice_config() -> "RTCConfiguration":
    return RTCConfiguration(
        iceServers=[
            RTCIceServer(urls=GOOGLE_STUN),
            RTCIceServer(
                urls=AMAZON_TURN, username=TURN_USERNAME, credential=TURN_PASSWORD
            ),
        ]
    )


class CradlewiseVideoStreamClient:
    """Subscribe to a cradle's live feed via Janus over AWS IoT MQTT.

    The REST ``getJanusClientConfig`` → ``/cradles/{id}/videoStream`` returns the Janus
    ``stream_id``/``pin`` plus the MQTT topics, and the Janus ``streaming`` plugin is
    driven over the AWS IoT MQTT broker (publish to ``janus_request_topic``, responses
    on ``janus_response_topic`` and ``session_topic_prefix+session_id``).

    Flow: ``create`` → ``attach janus.plugin.streaming`` → ``watch(id, pin)`` →
    Janus offer → :mod:`aiortc` answer → ``start`` → ICE (Google STUN + Amazon TURN).

    .. note::
       This MQTT/streaming path needs a device certificate that is **authorized for the
       Janus video topics**. Certs minted by the standard ``pairedUsers/v3`` provisioning
       (:mod:`pycradlewise.certs`) only receive the device-shadow IoT policy — *not* the
       video topics — so this client fails at the ``from-janus`` subscribe (the broker
       drops the connection). Unless you can supply a video-authorized cert (e.g. one
       extracted from the official app), prefer :class:`CradlewiseVideoClient`, which
       streams over the videoRoom WebSocket and needs no device cert. This client is
       kept for completeness and for firmware/accounts that expose such a cert.
    """

    def __init__(
        self,
        client: CradlewiseClient,
        cradle_id: str,
        baby_id: int | str,
        *,
        device_id: str = "ha-cradlewise-bridge",
        cert_pem: bytes | None = None,
        key_pem: bytes | None = None,
        ca_pem: bytes | None = None,
        on_track: Callable[[Any], None] | None = None,
    ) -> None:
        if not AIORTC_AVAILABLE:
            raise CradlewiseError(
                "aiortc is not installed; install with: pip install 'pycradlewise[video]'"
            )
        if not MQTT_AVAILABLE:
            raise CradlewiseError("awsiotsdk (awscrt/awsiot) is not available")
        self._client = client
        self._cradle_id = cradle_id
        self._baby_id = baby_id
        self._device_id = device_id
        # Pre-supplied AWS IoT device cert/key (e.g. pulled from the phone). When set,
        # we skip provisioning (the /cradles/pairedUsers/v3 endpoint 501s on older
        # accounts). The cert's CN/thing determines the MQTT client_id, so we leave the
        # broker to use the cert identity.
        self._cert_pem = cert_pem
        self._key_pem = key_pem
        self._ca_pem = ca_pem
        self._on_track = on_track

        self._cfg: dict[str, Any] = {}
        self._conn = None
        self._pc: RTCPeerConnection | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._inbox: asyncio.Queue | None = None
        self._pending: dict[str, asyncio.Queue] = {}
        self._tasks: list[asyncio.Task] = []
        self._session_id: int | None = None
        self._handle: int | None = None
        self._track_ready: asyncio.Future | None = None
        self.track: Any = None

    @classmethod
    def from_cert_files(
        cls,
        client: CradlewiseClient,
        cradle_id: str,
        baby_id: int | str,
        cert_path: str,
        key_path: str,
        ca_path: str | None = None,
        **kwargs,
    ) -> "CradlewiseVideoStreamClient":
        """Build a client using a device cert/key already on disk (PEM files)."""
        import pathlib

        cert = pathlib.Path(cert_path).read_bytes()
        key = pathlib.Path(key_path).read_bytes()
        ca = pathlib.Path(ca_path).read_bytes() if ca_path else None
        return cls(
            client, cradle_id, baby_id, cert_pem=cert, key_pem=key, ca_pem=ca, **kwargs
        )

    async def start(self, timeout: float = 60.0) -> Any:
        self._loop = asyncio.get_running_loop()
        self._track_ready = self._loop.create_future()
        self._inbox = asyncio.Queue()

        await self._client.auth.ensure_valid()
        self._cfg = await self._client.get_janus_client_config(self._cradle_id)
        for key in ("janus_request_topic", "janus_response_topic", "stream_id"):
            if not self._cfg.get(key) and self._cfg.get(key) != 0:
                raise CradlewiseApiError(f"videoStream config missing {key}: {self._cfg}")

        await self._connect_mqtt()
        await self._subscribe(self._cfg["janus_response_topic"])
        self._tasks.append(asyncio.ensure_future(self._dispatch_loop()))
        try:
            await asyncio.wait_for(self._handshake(), timeout=timeout)
            self.track = await asyncio.wait_for(self._track_ready, timeout=timeout)
        except Exception:
            await self.stop()
            raise
        self._tasks.append(asyncio.ensure_future(self._keepalive_loop()))
        return self.track

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        if self._pc:
            try:
                await self._pc.close()
            except Exception:
                pass
        if self._conn:
            try:
                await asyncio.to_thread(self._conn.disconnect().result, 5)
            except Exception:
                pass

    # ── MQTT transport ───────────────────────────────────────────────────────

    async def _connect_mqtt(self) -> None:
        endpoint = self._client.auth.app_config.iot_endpoint
        if not endpoint:
            raise CradlewiseApiError("No iot_endpoint in app config")

        # AWS IoT here authenticates with X.509 device certs (mTLS), not Cognito
        # WebSocket. Prefer the cert supplied to the constructor (already provisioned +
        # active); only provision/download if none was given. Re-provisioning on every
        # connect would mint a fresh, not-yet-active cert and fail TLS negotiation.
        if self._cert_pem and self._key_pem:
            cert_pem, key_pem, ca_pem = self._cert_pem, self._key_pem, self._ca_pem
        else:
            from .certs import get_device_certs

            cert_pem, key_pem, ca_pem = await get_device_certs(
                self._client, self._baby_id, self._device_id
            )

        def _build():
            # IMPORTANT: use a UNIQUE MQTT client_id per connection. AWS IoT evicts
            # duplicate client_ids, so reusing the device_id collides with the phone /
            # prior sessions and the broker resets the TLS connection. A fresh id per
            # attempt avoids that entirely (the cert's IoT policy allows any client_id).
            kwargs = dict(
                cert_bytes=cert_pem,
                pri_key_bytes=key_pem,
                endpoint=endpoint,
                client_id=f"{self._device_id}-{uuid.uuid4().hex[:8]}",
                clean_session=True,
                keep_alive_secs=30,
                # MUST pin 8883: awscrt's default (443 + ALPN x-amzn-mqtt-ca) fails TLS
                # negotiation here; the crib app uses plain mTLS on 8883.
                port=8883,
            )
            if ca_pem:
                kwargs["ca_bytes"] = ca_pem
            kwargs["on_connection_interrupted"] = (
                lambda connection, error, **k: _LOGGER.warning(
                    "MQTT interrupted: %s", error
                )
            )
            kwargs["on_connection_resumed"] = (
                lambda connection, return_code, session_present, **k: _LOGGER.warning(
                    "MQTT resumed: rc=%s session_present=%s", return_code, session_present
                )
            )
            return mqtt_connection_builder.mtls_from_bytes(**kwargs)

        # A freshly provisioned cert can take a few seconds to activate, and AWS IoT may
        # reset rapid reconnects (duplicate client-id / throttling) — retry with backoff.
        last_err: Exception | None = None
        for attempt in range(3):
            self._conn = await asyncio.to_thread(_build)
            try:
                await asyncio.to_thread(self._conn.connect().result, 30)
                _LOGGER.debug("Connected to AWS IoT MQTT via mTLS (%s)", endpoint)
                return
            except Exception as err:  # awscrt TLS/connect errors
                last_err = err
                # Few attempts only: AWS IoT rate-limits bursty connects of the same
                # cert. The client_id is unique per attempt (avoids duplicate-id resets).
                _LOGGER.warning("MQTT connect attempt %d failed: %s", attempt + 1, err)
                await asyncio.sleep(4 + attempt * 6)
        raise CradlewiseApiError(f"AWS IoT mTLS connect failed: {last_err}")

    async def _subscribe(self, topic: str) -> None:
        def _on_msg(topic, payload, **kwargs):  # noqa: ANN001 - awscrt callback
            try:
                msg = json.loads(payload)
            except Exception:
                return
            if self._loop and self._inbox is not None:
                self._loop.call_soon_threadsafe(self._inbox.put_nowait, msg)

        fut, _ = self._conn.subscribe(
            topic=topic, qos=crt_mqtt.QoS.AT_LEAST_ONCE, callback=_on_msg
        )
        await asyncio.to_thread(fut.result, 10)
        _LOGGER.debug("Subscribed %s", topic)

    async def _publish(self, msg: dict[str, Any]) -> None:
        msg.setdefault("transaction", _txn())
        payload = json.dumps(msg)
        _LOGGER.debug("→ janus %s (txn %s)", msg.get("janus"), msg["transaction"])
        fut, _ = self._conn.publish(
            topic=self._cfg["janus_request_topic"],
            payload=payload,
            qos=crt_mqtt.QoS.AT_LEAST_ONCE,
        )
        await asyncio.to_thread(fut.result, 10)

    async def _request(
        self, msg: dict[str, Any], accept: Callable[[dict], bool]
    ) -> dict[str, Any]:
        transaction = msg.setdefault("transaction", _txn())
        queue: asyncio.Queue = asyncio.Queue()
        self._pending[transaction] = queue
        try:
            await self._publish(msg)
            while True:
                reply = await asyncio.wait_for(queue.get(), timeout=_STEP_TIMEOUT)
                janus = reply.get("janus")
                if janus == "ack":
                    continue
                if janus == "error" or reply.get("error"):
                    raise CradlewiseApiError(f"Janus error: {reply}")
                pd = reply.get("plugindata", {}).get("data", {})
                if pd.get("error") or pd.get("error_code"):
                    raise CradlewiseApiError(f"streaming error: {pd}")
                if accept(reply):
                    return reply
        finally:
            self._pending.pop(transaction, None)

    # ── Janus streaming flow ─────────────────────────────────────────────────

    async def _handshake(self) -> None:
        reply = await self._request(
            {"janus": "create"}, lambda m: m.get("janus") == "success"
        )
        self._session_id = reply["data"]["id"]
        # session-scoped events arrive on this topic
        await self._subscribe(
            f"{self._cfg['session_topic_prefix']}{self._session_id}"
        )

        reply = await self._request(
            {
                "janus": "attach",
                "plugin": "janus.plugin.streaming",
                "session_id": self._session_id,
            },
            lambda m: m.get("janus") == "success",
        )
        self._handle = reply["data"]["id"]

        offer = await self._request(
            {
                "janus": "message",
                "session_id": self._session_id,
                "handle_id": self._handle,
                "body": {
                    "request": "watch",
                    "id": int(self._cfg["stream_id"]),
                    "pin": self._cfg.get("pin", ""),
                },
            },
            lambda m: m.get("jsep", {}).get("type") == "offer",
        )
        await self._answer(offer["jsep"]["sdp"])

    async def _answer(self, offer_sdp: str) -> None:
        pc = RTCPeerConnection(configuration=_ice_config())
        self._pc = pc

        @pc.on("track")
        def _on_track(track):  # noqa: ANN001
            _LOGGER.info("Received %s track from cradle", track.kind)
            if track.kind == "video" and self._track_ready and not self._track_ready.done():
                self._track_ready.set_result(track)
            if self._on_track:
                self._on_track(track)

        @pc.on("connectionstatechange")
        async def _on_state():
            _LOGGER.debug("PC state: %s", pc.connectionState)
            if pc.connectionState == "failed" and self._track_ready and not self._track_ready.done():
                self._track_ready.set_exception(CradlewiseError("ICE failed"))

        await pc.setRemoteDescription(RTCSessionDescription(sdp=offer_sdp, type="offer"))
        answer = await pc.createAnswer()
        await pc.setLocalDescription(answer)  # aiortc finishes ICE gathering here

        await self._publish(
            {
                "janus": "message",
                "session_id": self._session_id,
                "handle_id": self._handle,
                "body": {"request": "start"},
                "jsep": {"type": "answer", "sdp": pc.localDescription.sdp},
            }
        )

    async def _add_remote_candidate(self, cand: dict[str, Any]) -> None:
        if not self._pc or cand.get("completed") or not cand.get("candidate"):
            return
        try:
            sdp = cand["candidate"]
            ice = candidate_from_sdp(
                sdp.split(":", 1)[1] if sdp.startswith("candidate:") else sdp
            )
            ice.sdpMid = cand.get("sdpMid")
            ice.sdpMLineIndex = cand.get("sdpMLineIndex")
            await self._pc.addIceCandidate(ice)
        except Exception as err:  # pragma: no cover
            _LOGGER.debug("bad remote candidate %s: %s", cand, err)

    async def _dispatch_loop(self) -> None:
        assert self._inbox is not None
        try:
            while True:
                msg = await self._inbox.get()
                janus = msg.get("janus")
                transaction = msg.get("transaction")
                sid = msg.get("session_id")
                # ignore other clients sharing the from-janus topic
                if sid and self._session_id and sid != self._session_id:
                    continue
                if janus == "trickle":
                    await self._add_remote_candidate(msg.get("candidate", {}))
                    continue
                if transaction and transaction in self._pending:
                    self._pending[transaction].put_nowait(msg)
                    continue
                if janus in ("hangup", "detached", "timeout"):
                    _LOGGER.info("janus ended: %s", janus)
                    if self._track_ready and not self._track_ready.done():
                        self._track_ready.set_exception(
                            CradlewiseError(f"Janus ended: {janus}")
                        )
        except asyncio.CancelledError:
            raise
        except Exception as err:  # pragma: no cover
            _LOGGER.debug("dispatch loop error: %s", err)

    async def _keepalive_loop(self) -> None:
        try:
            while self._session_id:
                await asyncio.sleep(_KEEPALIVE_SECS)
                await self._publish(
                    {"janus": "keepalive", "session_id": self._session_id}
                )
        except asyncio.CancelledError:
            raise
        except Exception as err:  # pragma: no cover
            _LOGGER.debug("keepalive stopped: %s", err)
