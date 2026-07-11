import asyncio
import base64
import importlib.util
import json
import pathlib
import tempfile
import types
import unittest
import uuid
BRIDGE_PATH = pathlib.Path(__file__).with_name("audiosocket_bridge.py")
spec = importlib.util.spec_from_file_location("audiosocket_bridge", BRIDGE_PATH)
bridge_mod = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(bridge_mod)


class DummyStore:
    def __init__(self):
        self.patches = []

    async def patch(self, call_id, **changes):
        self.patches.append({"call_id": call_id, **changes})


class FakeWebSocket:
    def __init__(self, events=None):
        self.sent = []
        self.events = list(events or [])
        self.closed = False

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    def __aiter__(self):
        self._iter = iter(self.events)
        return self

    async def __anext__(self):
        try:
            event = next(self._iter)
        except StopIteration:
            raise StopAsyncIteration
        return json.dumps(event)

    async def close(self):
        self.closed = True


class RealtimeBridgeGATests(unittest.IsolatedAsyncioTestCase):
    def make_bridge(self, *, store=None, ws=None):
        bridge = bridge_mod.RealtimeBridge(
            call_id="11111111-1111-4111-8111-111111111111",
            session={"language": "ru", "task": "Технический dry-run."},
            audio_type=0x10,
            payload_len=320,
            writer=None,
            api_key="test-key",
            model="gpt-realtime",
            voice="alloy",
            store=store or DummyStore(),
        )
        if ws is not None:
            bridge.ws = ws
        return bridge

    async def test_connect_uses_ga_realtime_shape_without_beta_header(self):
        fake_ws = FakeWebSocket()
        captured = {}
        original_connect = bridge_mod.websockets.connect

        async def fake_connect(url, *, additional_headers, **kwargs):
            captured["url"] = url
            captured["headers"] = additional_headers
            captured["kwargs"] = kwargs
            return fake_ws

        bridge_mod.websockets.connect = fake_connect
        try:
            bridge = self.make_bridge(store=DummyStore())
            await bridge.connect()
        finally:
            bridge_mod.websockets.connect = original_connect

        self.assertEqual(captured["url"], "wss://api.openai.com/v1/realtime?model=gpt-realtime")
        self.assertIn("Authorization", captured["headers"])
        self.assertNotIn("OpenAI-Beta", captured["headers"])

        session_update = fake_ws.sent[0]
        self.assertEqual(session_update["type"], "session.update")
        session = session_update["session"]
        self.assertEqual(session["type"], "realtime")
        self.assertEqual(session["model"], "gpt-realtime")
        self.assertEqual(session["output_modalities"], ["audio"])
        self.assertEqual(session["audio"]["input"]["format"], {"type": "audio/pcm", "rate": 24000})
        self.assertEqual(session["audio"]["output"]["format"], {"type": "audio/pcm", "rate": 24000})
        self.assertNotIn("modalities", session)
        self.assertNotIn("input_audio_format", session)

        response_create = fake_ws.sent[1]
        self.assertEqual(response_create["type"], "response.create")
        self.assertEqual(response_create["response"]["output_modalities"], ["audio"])
        self.assertIn("Технический dry-run", response_create["response"]["instructions"])
        self.assertNotIn("modalities", response_create["response"])

    async def test_receive_openai_accepts_ga_audio_and_transcript_deltas(self):
        pcm24 = b"\x00\x00" * 480  # 20 ms at 24 kHz; resamples to one 8 kHz AudioSocket frame.
        fake_ws = FakeWebSocket(
            [
                {"type": "response.output_audio.delta", "delta": base64.b64encode(pcm24).decode("ascii")},
                {"type": "response.output_audio_transcript.delta", "delta": "Аудио"},
                {"type": "response.output_audio_transcript.delta", "delta": "мост работает"},
                {"type": "response.output_audio_transcript.done", "transcript": "Аудиомост работает"},
                {"type": "response.done"},
            ]
        )
        store = DummyStore()
        bridge = self.make_bridge(store=store, ws=fake_ws)

        await bridge.receive_openai()

        try:
            payload = bridge.out_q.get_nowait()
        except asyncio.QueueEmpty:
            self.fail("GA response.output_audio.delta did not enqueue AudioSocket PCM")
        self.assertGreater(len(payload), 0)
        assistant_lines = [item["text"] for item in bridge.transcript if item["speaker"] == "assistant"]
        self.assertEqual(assistant_lines, ["Аудиомост работает"])
        self.assertTrue(any("transcript" in patch for patch in store.patches))

    async def test_close_completes_even_when_output_queue_is_full(self):
        fake_ws = FakeWebSocket()
        store = DummyStore()
        bridge = self.make_bridge(store=store, ws=fake_ws)
        for _ in range(bridge.out_q.maxsize):
            bridge.out_q.put_nowait(b"\x00" * 320)

        await asyncio.wait_for(bridge.close(status="completed"), timeout=0.2)

        self.assertTrue(fake_ws.closed)
        self.assertEqual(store.patches[-1]["status"], "completed")
        self.assertTrue(store.patches[-1]["result"]["success"])

    async def test_handle_client_starts_realtime_after_uuid_before_callee_speaks(self):
        call_id = "55555555-5555-4555-8555-555555555555"
        session_dir = pathlib.Path(tempfile.mkdtemp(prefix="novofon-live-session-"))
        (session_dir / f"{call_id}.json").write_text(
            json.dumps({"callId": call_id, "task": "Поздоровайся первым.", "status": "dialing"}),
            encoding="utf-8",
        )
        connected = asyncio.Event()

        class FakeRealtimeBridge:
            def __init__(self, **kwargs):
                self.call_id = kwargs["call_id"]
                self.closed = False

            async def connect(self):
                connected.set()

            async def receive_openai(self):
                await asyncio.Future()

            async def write_to_asterisk(self):
                await asyncio.Future()

            async def send_audio_from_asterisk(self, payload):
                pass

            async def close(self, status="completed", error=None):
                self.closed = True

        original_bridge = bridge_mod.RealtimeBridge
        bridge_mod.RealtimeBridge = FakeRealtimeBridge
        args = types.SimpleNamespace(
            session_dir=str(session_dir),
            session_wait=0.1,
            openai_api_key="test-key",
            model="gpt-realtime",
            voice="echo",
        )

        async def serve(reader, writer):
            await bridge_mod.handle_client(reader, writer, args)

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        try:
            host, port = server.sockets[0].getsockname()[:2]
            reader, writer = await asyncio.open_connection(host, port)
            writer.write(bridge_mod.packet(bridge_mod.TYPE_UUID, uuid.UUID(call_id).bytes))
            await writer.drain()
            try:
                await asyncio.wait_for(connected.wait(), timeout=0.2)
            finally:
                writer.write(bridge_mod.packet(bridge_mod.TYPE_TERMINATE))
                await writer.drain()
                writer.close()
                await writer.wait_closed()
        finally:
            bridge_mod.RealtimeBridge = original_bridge
            server.close()
            await server.wait_closed()
    async def test_handle_client_does_not_overwrite_realtime_connect_failure_with_completed(self):
        call_id = "66666666-6666-4666-8666-666666666666"
        session_dir = pathlib.Path(tempfile.mkdtemp(prefix="novofon-failed-session-"))
        (session_dir / f"{call_id}.json").write_text(
            json.dumps({"callId": call_id, "task": "Будет ошибка.", "status": "dialing"}),
            encoding="utf-8",
        )
        close_statuses = []

        class FailingRealtimeBridge:
            def __init__(self, **kwargs):
                pass

            async def connect(self):
                raise RuntimeError("realtime unavailable")

            async def close(self, status="completed", error=None):
                close_statuses.append((status, error))

        original_bridge = bridge_mod.RealtimeBridge
        bridge_mod.RealtimeBridge = FailingRealtimeBridge
        args = types.SimpleNamespace(
            session_dir=str(session_dir),
            session_wait=0.1,
            openai_api_key="test-key",
            model="gpt-realtime",
            voice="echo",
        )

        async def serve(reader, writer):
            await bridge_mod.handle_client(reader, writer, args)

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        try:
            host, port = server.sockets[0].getsockname()[:2]
            reader, writer = await asyncio.open_connection(host, port)
            writer.write(bridge_mod.packet(bridge_mod.TYPE_UUID, uuid.UUID(call_id).bytes))
            await writer.drain()
            await asyncio.sleep(0.05)
            writer.close()
            await writer.wait_closed()
        finally:
            bridge_mod.RealtimeBridge = original_bridge
            server.close()
            await server.wait_closed()

        self.assertEqual([status for status, _ in close_statuses], ["failed"])
        self.assertIn("realtime unavailable", close_statuses[0][1])

    async def test_handle_client_falls_back_when_session_file_is_missing(self):
        call_id = "77777777-7777-4777-8777-777777777777"
        session_dir = pathlib.Path(tempfile.mkdtemp(prefix="novofon-missing-session-"))
        # No session file written on disk -- plugin never created it.
        received_kwargs = {}

        class CapturingRealtimeBridge:
            def __init__(self, **kwargs):
                received_kwargs.update(kwargs)
                self.call_id = kwargs["call_id"]

            async def connect(self):
                pass

            async def receive_openai(self):
                await asyncio.Future()

            async def write_to_asterisk(self):
                await asyncio.Future()

            async def close(self, status="completed", error=None):
                pass

        original_bridge = bridge_mod.RealtimeBridge
        bridge_mod.RealtimeBridge = CapturingRealtimeBridge
        args = types.SimpleNamespace(
            session_dir=str(session_dir),
            session_wait=0.05,
            openai_api_key="test-key",
            model="gpt-realtime",
            voice="echo",
        )

        async def serve(reader, writer):
            await bridge_mod.handle_client(reader, writer, args)

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        try:
            host, port = server.sockets[0].getsockname()[:2]
            reader, writer = await asyncio.open_connection(host, port)
            writer.write(bridge_mod.packet(bridge_mod.TYPE_UUID, uuid.UUID(call_id).bytes))
            await writer.drain()
            # Give the server enough time to enter the fallback branch and
            # construct RealtimeBridge with the captured kwargs.
            await asyncio.sleep(0.2)
            writer.close()
            await writer.wait_closed()
        finally:
            bridge_mod.RealtimeBridge = original_bridge
            server.close()
            await server.wait_closed()

        self.assertEqual(received_kwargs.get("call_id"), call_id)
        fallback_session = received_kwargs.get("session") or {}
        self.assertNotIn("error", fallback_session)
        self.assertTrue(str(fallback_session.get("instructions") or fallback_session.get("task") or "").strip(),
                        "fallback session must carry default instructions/task so Realtime has context")

        fallback_path = session_dir / f"{call_id}.json"
        self.assertTrue(fallback_path.exists(),
                        "bridge must write a fallback session JSON when plugin file is missing")


if __name__ == "__main__":
    unittest.main()
