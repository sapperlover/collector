"""Optional loopback observer for an evaluation run's return events."""

import asyncio
from collections import deque
from contextlib import asynccontextmanager, suppress
from importlib.resources import files

from aiohttp import web

from .collector import SOCKET_ERRORS, close_socket, run_socket
from .events import ReturnEvents


EVENT_LIMIT = 50
SEND_TIMEOUT = 2.0


class EvaluationView:
    def __init__(self):
        self.events = ReturnEvents(lambda _stream, _frame: None)
        self.case_id = None
        self.state = "waiting"
        self.recent: deque[str] = deque(maxlen=EVENT_LIMIT)
        self.subscribers: set[asyncio.Queue[str]] = set()
        self.sockets: set[web.WebSocketResponse] = set()

    def start_case(self, case_id: str, events: ReturnEvents) -> None:
        self.events = events
        self.case_id = case_id
        self.state = "running"

    def publish(self, event_type: str, line: str) -> None:
        if event_type == "metric":
            return
        self.recent.append(line)
        for queue in self.subscribers:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(line)

    async def returned(self, request):
        socket = web.WebSocketResponse(heartbeat=20, compress=False, max_msg_size=1024)
        await socket.prepare(request)
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=EVENT_LIMIT)
        for line in self.recent:
            queue.put_nowait(line)
        self.sockets.add(socket)
        self.subscribers.add(queue)
        try:
            with suppress(*SOCKET_ERRORS):
                await run_socket(socket, queue, socket.send_str, SEND_TIMEOUT)
        finally:
            self.subscribers.discard(queue)
            self.sockets.discard(socket)
            await close_socket(socket, SEND_TIMEOUT, drain=False)
        return socket

    async def summary(self, _request):
        events = self.events
        evaluation = {"case_id": self.case_id, "state": self.state}
        summary = await events.summary()
        return web.json_response({**summary, "evaluation": evaluation})

    async def shutdown(self, _app):
        await asyncio.gather(*(close_socket(socket, SEND_TIMEOUT, code=1001, drain=False)
                               for socket in list(self.sockets)))

    @asynccontextmanager
    async def running(self, port: int):
        html = files("esp32_collector").joinpath("event_view.html").read_text(encoding="utf-8")
        html = html.replace('data-mode="live"', 'data-mode="evaluation"', 1)

        async def page(_request):
            return web.Response(text=html, content_type="text/html")

        app = web.Application()
        app.router.add_get("/event-view", page)
        app.router.add_get("/event-summary", self.summary)
        app.router.add_get("/events", self.returned)
        app.on_shutdown.append(self.shutdown)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", port).start()
            yield f"http://127.0.0.1:{runner.addresses[0][1]}/event-view"
        finally:
            await runner.cleanup()
