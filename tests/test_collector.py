import asyncio
import struct
import unittest

from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer

from esp32_collector.collector import FrameHub, Settings, create_app, send_frames
from esp32_collector.protocol import decode_frame, decode_packet


JPEG = b"\xff\xd8test image\xff\xd9"


async def receive_frame(socket):
    message = await socket.receive(timeout=2)
    if message.type != WSMsgType.BINARY:
        raise AssertionError(f"Expected a binary frame, got {message.type}")
    return decode_frame(message.data)


class CollectorTests(unittest.IsolatedAsyncioTestCase):
    async def test_esp32_audio_preserves_capture_gaps_and_pcm_order(self):
        image_forwarded = asyncio.Event()
        received = asyncio.get_running_loop().create_future()
        pcm = b"\x01\x00" * 320

        async def capture(_request):
            return web.Response(body=JPEG, content_type="image/jpeg")

        async def microphone(request):
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            await image_forwarded.wait()
            for sequence, clock_ms in ((10, 0xFFFFFFF0), (11, 0xFFFFFFF0), (13, 0x3A)):
                await socket.send_bytes(struct.pack("<IIHH", sequence, clock_ms, 320, 0) + pcm)
            async for _ in socket:
                pass
            return socket

        async def sink(request):
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            audio = []
            async for message in socket:
                if message.type != WSMsgType.BINARY:
                    continue
                header, body = decode_packet(message.data)
                if header.get("kind") != "audio":
                    image_forwarded.set()
                else:
                    audio.append((header, bytes(body)))
                    if len(audio) == 3 and not received.done():
                        received.set_result(audio)
            return socket

        mock = web.Application()
        mock.router.add_get("/capture", capture)
        mock.router.add_get("/ws_audio_v2", microphone)
        mock.router.add_get("/ingest", sink)
        async with TestServer(mock) as device:
            settings = Settings(
                str(device.make_url("/capture")),
                publish_url=str(device.make_url("/ingest").with_scheme("ws")),
                audio_url=str(device.make_url("/ws_audio_v2").with_scheme("ws")),
            )
            async with TestServer(create_app(settings)):
                packets = await asyncio.wait_for(received, 2)
                start = packets[0][0]["timestamp_ns"]
                self.assertEqual([h["timestamp_ns"] - start for h, _ in packets], [0, 20_000_000, 74_000_000])
                self.assertEqual([h["audio_seq"] for h, _ in packets], [1, 2, 4])
                self.assertTrue(all(body == pcm for _, body in packets))

    async def test_snapshot_recovers_and_fans_out_unchanged_jpeg(self):
        attempts = 0

        async def snapshot(_request):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise web.HTTPServiceUnavailable()
            return web.Response(
                body=JPEG, content_type="image/jpeg", headers={"X-Timestamp": "123.45"}
            )

        camera_app = web.Application()
        camera_app.router.add_get("/capture", snapshot)
        async with TestServer(camera_app) as camera:
            settings = Settings(str(camera.make_url("/capture")), fps=30)
            async with TestClient(TestServer(create_app(settings))) as client:
                async with client.ws_connect("/frames") as first, client.ws_connect("/frames") as second:
                    packets = await asyncio.gather(receive_frame(first), receive_frame(second))
                    later, _ = await receive_frame(first)
                    for header, jpg in packets:
                        self.assertEqual(jpg, JPEG)
                        self.assertEqual(header["camera_timestamp"], "123.45")
                        self.assertEqual(header["stream_id"], later["stream_id"])
                    self.assertGreater(later["frame_id"], packets[0][0]["frame_id"])
                    self.assertGreater(later["timestamp_ns"], packets[0][0]["timestamp_ns"])
                    response = await client.get("/health")
                    status = await response.json()
                    self.assertEqual(status["capture_errors"], 1)
                    self.assertEqual(status["subscribers"], 2)

    async def test_esp32_style_mjpeg_is_forwarded_to_outbound_websocket(self):
        started = asyncio.Event()
        received = asyncio.get_running_loop().create_future()

        async def sink(request):
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            started.set()
            async for message in socket:
                if message.type == WSMsgType.BINARY and not received.done():
                    received.set_result(decode_frame(message.data))
            return socket

        async def stream(request):
            await started.wait()
            response = web.StreamResponse(
                headers={"Content-Type": "multipart/x-mixed-replace;boundary=esp32cam"}
            )
            await response.prepare(request)
            part_header = (
                b"\r\n--esp32cam\r\nContent-Type: image/jpeg\r\n"
                + f"Content-Length: {len(JPEG)}\r\nX-Timestamp: 42.5\r\n\r\n".encode()
            )
            await response.write(part_header + JPEG)
            # The firmware writes the next separator with the next frame.
            # A complete JPEG must reach the receiver before that separator.
            await asyncio.wait_for(asyncio.shield(received), 1)
            await response.write(b"\r\n--esp32cam--\r\n")
            await response.write_eof()
            return response

        mock = web.Application()
        mock.router.add_get("/ingest", sink)
        mock.router.add_get("/stream", stream)
        async with TestServer(mock) as device:
            settings = Settings(
                str(device.make_url("/stream")),
                mode="mjpeg",
                publish_url=str(device.make_url("/ingest").with_scheme("ws")),
            )
            async with TestServer(create_app(settings)):
                header, jpeg = await asyncio.wait_for(received, 2)
                self.assertEqual(jpeg, JPEG)
                self.assertEqual(header["camera_timestamp"], "42.5")

    async def test_stalled_socket_does_not_hold_up_other_subscribers(self):
        class StalledSocket:
            def __init__(self):
                self.sending = asyncio.Event()

            async def send_bytes(self, _packet):
                self.sending.set()
                await asyncio.Future()

            async def __aiter__(self):
                yield await asyncio.Future()

        hub = FrameHub()
        stalled = StalledSocket()
        task = asyncio.create_task(send_frames(stalled, hub, timeout=0.05))
        try:
            await asyncio.sleep(0)
            hub.publish(JPEG, None)
            await asyncio.wait_for(stalled.sending.wait(), 1)
            with hub.subscribe() as fast:
                for expected in range(2, 12):
                    hub.publish(JPEG, None)
                    self.assertEqual(decode_frame(fast.get_nowait())[0]["frame_id"], expected)
                self.assertEqual(hub.replaced_frames, 9)
            with self.assertRaises(asyncio.TimeoutError):
                await task
            self.assertEqual(hub.status()["subscribers"], 0)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
