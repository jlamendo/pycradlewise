#!/usr/bin/env python3
"""Validate the Cradlewise live-video (Janus videoroom) handshake against a real crib.

Run this BEFORE wiring the camera into Home Assistant — it confirms auth, the
videoRoom REST call, the Janus WebSocket handshake, ICE, and that decoded video
frames actually arrive.

Credentials are read from the environment (never pass a password on the CLI):

    export CRADLEWISE_EMAIL='you@example.com'
    export CRADLEWISE_PASSWORD='...'
    # optional: target a specific cradle id (else the first discovered is used)
    export CRADLEWISE_CRADLE_ID='...'

    pip install -e '.[video]'          # from the pycradlewise repo root
    python scripts/janus_video_probe.py

On success it prints the negotiated SDP/codec, grabs ~10 frames, and writes
``cradlewise_snapshot.jpg`` so you can eyeball the feed.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys

from pycradlewise import (
    CradlewiseAuth,
    CradlewiseClient,
    CradlewiseVideoClient,
    CradlewiseVideoStreamClient,
    get_app_config,
)


async def main() -> int:
    email = os.environ.get("CRADLEWISE_EMAIL")
    password = os.environ.get("CRADLEWISE_PASSWORD")
    if not email or not password:
        print("Set CRADLEWISE_EMAIL and CRADLEWISE_PASSWORD in the environment.")
        return 2

    logging.basicConfig(
        level=os.environ.get("CRADLEWISE_LOG", "INFO"),
        format="%(levelname)s %(name)s: %(message)s",
    )

    print("• loading app config (downloads APK once, then cached) …")
    app_config = await get_app_config()

    print("• authenticating (Cognito SRP + IAM) …")
    auth = CradlewiseAuth(email=email, password=password, app_config=app_config)
    await auth.authenticate()
    client = CradlewiseClient(auth)

    print("• discovering cradles …")
    cradles = await client.discover_cradles()
    if not cradles:
        print("No cradles found on this account.")
        return 1
    for cid, cradle in cradles.items():
        print(f"    {cradle.baby_name}: {cid} (baby_id={cradle.baby_id})")
    cradle_id = os.environ.get("CRADLEWISE_CRADLE_ID") or next(iter(cradles))
    baby_id = cradles[cradle_id].baby_id
    print(f"• using cradle {cradle_id} (baby_id={baby_id})")

    # Newer firmware uses the videoRoom (WebSocket) path; most cradles use the
    # MQTT-tunneled streaming path. Probe which one this cradle supports.
    use_mqtt = True
    try:
        print("• trying videoRoom (WebSocket) path …")
        details = await client.get_video_room_details(cradle_id, device_id="ha-probe-0001")
        print(f"    videoRoom supported: lb_endpoint={bool(details.get('lb_endpoint'))}")
        use_mqtt = not details.get("lb_endpoint")
    except Exception as err:
        print(f"    videoRoom not available ({err}); using MQTT streaming path.")

    if use_mqtt:
        cfg = await client.get_janus_client_config(cradle_id)
        redacted = {k: v for k, v in cfg.items() if k != "pin"}
        print(f"• videoStream (MQTT Janus) config: {redacted} (pin: {'set' if cfg.get('pin') else 'none'})")
        print("• connecting Janus streaming over AWS IoT MQTT (mTLS) + negotiating WebRTC …")
        cert_file = os.environ.get("CRADLEWISE_CERT_FILE")
        key_file = os.environ.get("CRADLEWISE_KEY_FILE")
        ca_file = os.environ.get("CRADLEWISE_CA_FILE")
        if cert_file and key_file:
            print(f"    using supplied device cert: {cert_file}")
            video = CradlewiseVideoStreamClient.from_cert_files(
                client, cradle_id, baby_id, cert_file, key_file, ca_file
            )
        else:
            print("    NOTE: no CRADLEWISE_CERT_FILE/KEY_FILE set — will try to provision "
                  "(POST /cradles/pairedUsers/v3); this 501s on older accounts. "
                  "Extract the cert from the phone (scripts/frida_dump_cert.js) and set "
                  "CRADLEWISE_CERT_FILE/CRADLEWISE_KEY_FILE.")
            video = CradlewiseVideoStreamClient(client, cradle_id, baby_id)
    else:
        print("• connecting Janus videoroom (WebSocket) + negotiating WebRTC …")
        video = CradlewiseVideoClient(client, cradle_id)
    try:
        track = await video.start(timeout=60)
        print(f"✓ media track acquired: kind={track.kind}")

        frame = None
        for i in range(10):
            frame = await asyncio.wait_for(track.recv(), timeout=15)
            if i == 0:
                print(f"✓ first frame: {frame.width}x{frame.height} pts={frame.pts}")
        print("✓ received 10 frames — live video is flowing.")

        if frame is not None:
            try:
                img = frame.to_image()
                img.save("cradlewise_snapshot.jpg")
                print("✓ wrote cradlewise_snapshot.jpg")
            except Exception as err:
                print(f"(snapshot save skipped: {err})")
        return 0
    finally:
        await video.stop()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
