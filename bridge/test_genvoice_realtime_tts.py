import asyncio
import base64
import json
import unittest
from unittest.mock import AsyncMock, patch

from bridge.genvoice_realtime_tts import GenVoiceRealtimeTtsClient


class FakeWebSocket:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.sent = []
        self.closed = False

    async def send(self, raw):
        event = json.loads(raw)
        self.sent.append(event)
        if event["event"] == "session.begin":
            await self.incoming.put(json.dumps({"event": "session.created", "session_id": "sess-1"}))
        elif event["event"] == "interrupt":
            # These bytes were already in flight and must never reach playback.
            await self.incoming.put(
                json.dumps({"event": "audio.chunk", "audio": base64.b64encode(b"late").decode("ascii")})
            )
            await self.incoming.put(json.dumps({"event": "generation.interrupted"}))
        elif event["event"] == "ping":
            await self.incoming.put(json.dumps({"event": "pong"}))

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self.incoming.get()
        if item is None:
            raise StopAsyncIteration
        return item

    async def close(self):
        self.closed = True
        await self.incoming.put(None)


class GenVoiceRealtimeTtsClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ws = FakeWebSocket()
        self.connect_patch = patch(
            "bridge.genvoice_realtime_tts.websockets.connect",
            new=AsyncMock(return_value=self.ws),
        )
        self.connect_patch.start()

    async def asyncTearDown(self):
        self.connect_patch.stop()

    def make_client(self):
        return GenVoiceRealtimeTtsClient(
            api_key="test-key",
            voice_id="voice-1",
            output_format="pcm_8000",
            speed=1.0,
            first_chunk_threshold=50,
            subsequent_chunk_threshold=80,
            ping_interval=0,
        )

    async def test_connect_sends_production_session_begin(self):
        client = self.make_client()
        await client.connect()
        begin = self.ws.sent[0]
        self.assertEqual(begin["event"], "session.begin")
        self.assertEqual(begin["api_key"], "test-key")
        self.assertEqual(begin["voice_id"], "voice-1")
        self.assertEqual(begin["output_format"], "pcm_8000")
        self.assertEqual(begin["buffer_config"]["first_chunk_threshold"], 50)
        self.assertEqual(begin["buffer_config"]["subsequent_chunk_threshold"], 80)
        await client.close()

    async def test_streams_audio_while_text_is_still_arriving(self):
        client = self.make_client()
        await client.connect()
        await client.start_utterance()
        await client.send_text_delta("Здравствуйте, это первая часть ")
        await self.ws.incoming.put(
            json.dumps({"event": "audio.chunk", "audio": base64.b64encode(b"pcm-one").decode("ascii")})
        )
        chunks = client.audio_chunks()
        self.assertEqual(await anext(chunks), b"pcm-one")
        await client.send_text_delta("и вторая часть.", flush=True)
        await client.finish_utterance()
        await self.ws.incoming.put(json.dumps({"event": "generation.complete"}))
        with self.assertRaises(StopAsyncIteration):
            await anext(chunks)
        sent_types = [event["event"] for event in self.ws.sent]
        self.assertEqual(sent_types[:4], ["session.begin", "text.chunk", "text.chunk", "text.end"])
        await client.close()

    async def test_interrupt_drains_and_discards_inflight_audio(self):
        client = self.make_client()
        await client.connect()
        await client.start_utterance()
        await client.send_text_delta("Длинная фраза, которую перебили.")
        await self.ws.incoming.put(
            json.dumps({"event": "audio.chunk", "audio": base64.b64encode(b"queued").decode("ascii")})
        )
        await client.interrupt()
        chunks = client.audio_chunks()
        with self.assertRaises(StopAsyncIteration):
            await anext(chunks)
        self.assertIn("interrupt", [event["event"] for event in self.ws.sent])
        await client.close()

    async def test_server_error_reaches_audio_consumer(self):
        client = self.make_client()
        await client.connect()
        await client.start_utterance()
        chunks = client.audio_chunks()
        await self.ws.incoming.put(json.dumps({"event": "error", "code": "rate_limited", "message": "slow down"}))
        with self.assertRaisesRegex(RuntimeError, "rate_limited"):
            await anext(chunks)
        await client.close()


if __name__ == "__main__":
    unittest.main()
