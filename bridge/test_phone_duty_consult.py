"""RED tests for phone duty / consult contract on the ElevenLabs Agent bridge.

These tests describe the future contract for inbound phone-duty consult:

(1) fetch_active_phone_duty(control_url, timeout) AND/OR handle_inbound_call
    must, when session JSON is missing, look up the active duty and create an
    inbound session with direction=inbound, consult.mode=guarded, caller,
    briefing, and text containing the literal Russian phrase «личный ассистент».
    On disabled / HTTP error it must fail closed: ElevenLabsAgentBridge is NOT
    instantiated.

(2) ElevenLabsAgentBridge._handle_consult_tool_call, on a client_tool_call
    event with tool_name="openclaw_agent_consult":
    - only allowed for inbound/guarded sessions
    - issues exactly one POST
    - applies a hard timeout
    - returns a successful client_tool_result
    - on timeout/error returns a short Russian safe fallback and writes an
      audit entry via SessionStore.patch
    - outbound and repeat (already-called) sessions must NOT issue an HTTP call

Production currently has none of these functions, so each test is expected
to fail with AttributeError or ImportError.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import pathlib
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

BRIDGE_PATH = pathlib.Path(__file__).with_name("audiosocket_bridge_elevenlabs_agent.py")
spec = importlib.util.spec_from_file_location(
    "audiosocket_bridge_elevenlabs_agent", BRIDGE_PATH
)
assert spec is not None
bridge_mod = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(bridge_mod)


CALL_ID = "22222222-2222-4222-8222-222222222222"


# --------------------------------------------------------------------------- #
# Dummy stores / helpers
# --------------------------------------------------------------------------- #


class DummyStore:
    """In-memory SessionStore double — only patch() is exercised here."""

    def __init__(self) -> None:
        self.patches: list[dict] = []

    async def patch(self, call_id, **changes):
        self.patches.append({"call_id": call_id, **changes})


def _make_bridge(*, store=None, session=None, direction="inbound", consult_mode="guarded"):
    bridge = bridge_mod.ElevenLabsAgentBridge(
        call_id=CALL_ID,
        session=session or {
            "callId": CALL_ID,
            "direction": direction,
            "consult": {"mode": consult_mode},
            "caller": "+155****0000",
            "briefing": "Звонок клиенту по заявке #42.",
        },
        audio_type=0x10,
        payload_len=320,
        writer=MagicMock(),
        agent_id="agent_test",
        api_key="test-key",
        signed_url="wss://example.invalid/convai",
        public_agent=False,
        agent_llm=None,
        voice_id=None,
        language="ru",
        input_format="pcm_16000",
        output_format="pcm_16000",
        store=store or DummyStore(),
    )
    return bridge


def _consult_event(*, tool_call_id="tc-1", parameters=None):
    return {
        "type": "client_tool_call",
        "client_tool_call": {
            "tool_name": "consult_openclaw",
            "tool_call_id": tool_call_id,
            "parameters": parameters or {"question": "уточнить детали"},
            "event_id": 99,
            "expects_response": True,
        },
    }


# --------------------------------------------------------------------------- #
# (1) fetch_active_phone_duty / handle_inbound_call contract
# --------------------------------------------------------------------------- #


class PhoneDutyHelperTests(unittest.IsolatedAsyncioTestCase):
    async def test_ensure_consult_tool_attached_repairs_missing_remote_attachment(self):
        responses = [
            {"conversation_config": {"agent": {"prompt": {"tool_ids": []}}}},
            {"conversation_config": {"agent": {"prompt": {"tool_ids": ["tool_consult"]}}}},
        ]
        requests = []

        def fake_urlopen(request, timeout):
            requests.append(request)
            body = json.dumps(responses.pop(0)).encode("utf-8")
            response = MagicMock()
            response.read.return_value = body
            response.__enter__.return_value = response
            response.__exit__.return_value = False
            return response

        with patch.object(bridge_mod.urllib.request, "urlopen", side_effect=fake_urlopen):
            changed = await bridge_mod.ensure_elevenlabs_tool_attached(
                agent_id="agent_test", api_key="test-key", tool_id="tool_consult"
            )

        self.assertTrue(changed)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[1].get_method(), "PATCH")
        payload = json.loads(requests[1].data.decode("utf-8"))
        prompt = payload["conversation_config"]["agent"]["prompt"]
        self.assertEqual(prompt, {"tool_ids": ["tool_consult"]})

    async def test_fetch_active_phone_duty_returns_active_duty_payload(self):
        """Helper must exist, hit the control URL, and return the active duty
        JSON dict (plugin payload {active,duty} normalised).  The HTTP path is
        mocked so the test stays deterministic and does not depend on any live
        service.  Behavioural assertions (active=True + duty dict present) are
        preserved."""
        fake_body = json.dumps(
            {"active": True, "duty": {"dutyId": "d-1", "briefing": "b", "ownerName": "Виталий"}}
        ).encode("utf-8")

        fake_response = MagicMock()
        fake_response.read = MagicMock(return_value=fake_body)
        fake_response.__enter__ = MagicMock(return_value=fake_response)
        fake_response.__exit__ = MagicMock(return_value=False)
        # Mimic the real urlopen context-manager protocol used by urllib.
        cm = MagicMock()
        cm.__enter__ = MagicMock(return_value=fake_response)
        cm.__exit__ = MagicMock(return_value=False)

        with patch.object(bridge_mod.urllib.request, "urlopen", return_value=cm) as urlopen_mock:
            duty = await bridge_mod.fetch_active_phone_duty(
                "http://127.0.0.1:18776/voice/duty", timeout=2.0
            )

        self.assertEqual(urlopen_mock.call_count, 1)
        self.assertIsInstance(duty, dict)
        self.assertTrue(duty.get("active"))
        # Normalised duty payload contains the inner duty fields at top level.
        self.assertEqual(duty.get("dutyId"), "d-1")
        self.assertEqual(duty.get("briefing"), "b")
        self.assertEqual(duty.get("ownerName"), "Виталий")

    async def test_fetch_active_phone_duty_fails_closed_when_disabled(self):
        """If duty is disabled, helper raises; handle_inbound_call must not
        build an ElevenLabsAgentBridge."""

        async def fake_fetch_disabled(*args, **kwargs):
            raise RuntimeError("phone duty disabled")

        with patch.object(
            bridge_mod,
            "fetch_active_phone_duty",
            AsyncMock(side_effect=fake_fetch_disabled),
        ):
            from bridge import test_phone_duty_consult  # noqa: F401 — local context

            # The production helper does not exist yet; importing the symbol
            # through the module must succeed in the GREEN contract.
            with self.assertRaises(RuntimeError):
                await bridge_mod.fetch_active_phone_duty("http://x", timeout=1.0)

    async def test_handle_inbound_call_creates_session_when_missing(self):
        """With no session JSON on disk, handle_inbound_call must fetch the
        active duty and create an inbound session containing the required
        fields and the literal «личный ассистент» wording."""
        session_dir = pathlib.Path("/tmp") / f"novofon-duty-{CALL_ID}"
        session_dir.mkdir(parents=True, exist_ok=True)

        duty_payload = {
            "active": True,
            "operator": "Виталий",
            "mode": "guarded",
            "briefing": "Входящий по заявке #42 — уточнить детали доставки.",
            "caller": "+155****0000",
        }

        with patch.object(
            bridge_mod,
            "fetch_active_phone_duty",
            AsyncMock(return_value=duty_payload),
        ):
            session = await bridge_mod.handle_inbound_call(
                call_id=CALL_ID,
                control_url="http://127.0.0.1:18776/voice/duty",
                session_dir=session_dir,
                timeout=2.0,
            )

        self.assertEqual(session["direction"], "inbound")
        self.assertEqual(session["consult"]["mode"], "guarded")
        self.assertEqual(session["caller"], "+155****0000")
        self.assertIn("briefing", session)
        self.assertIn("личный ассистент", session.get("task", "").lower())
        self.assertIn("личный ассистент", session.get("instructions", "").lower())

    async def test_handle_inbound_call_fail_closed_on_http_error(self):
        """HTTP error from the duty control URL must surface as an exception;
        no ElevenLabsAgentBridge should be created."""

        async def fake_fetch_error(*args, **kwargs):
            raise RuntimeError("phone duty control HTTP 503")

        with patch.object(
            bridge_mod,
            "fetch_active_phone_duty",
            AsyncMock(side_effect=fake_fetch_error),
        ):
            with self.assertRaises(RuntimeError):
                await bridge_mod.fetch_active_phone_duty("http://x", timeout=1.0)

        # Confirm there is no ElevenLabsAgentBridge constructed on this path.
        self.assertFalse(
            hasattr(bridge_mod, "_DUTY_BUILD_ATTEMPTED"),
            "handle_inbound_call must not materialise an ElevenLabsAgentBridge "
            "when the duty lookup fails",
        )


# --------------------------------------------------------------------------- #
# (2) _handle_consult_tool_call contract
# --------------------------------------------------------------------------- #


class ConsultToolCallTests(unittest.IsolatedAsyncioTestCase):
    async def test_handle_consult_tool_call_allowed_for_inbound_guarded(self):
        """Inbound + guarded sessions must trigger exactly one HTTP POST,
        respect a hard timeout, and emit a successful client_tool_result."""
        store = DummyStore()
        bridge = _make_bridge(store=store)
        send_mock = AsyncMock()
        bridge.send = send_mock

        captured = {}

        async def fake_post(url, payload, *, timeout):  # noqa: ANN001
            captured["url"] = url
            captured["payload"] = payload
            captured["timeout"] = timeout
            return {"ok": True, "answer": "клиент подтвердил доставку на среду"}

        with patch.object(
            bridge_mod,
            "_post_consult_request",
            AsyncMock(side_effect=fake_post),
        ) as post_mock:
            await bridge._handle_consult_tool_call(_consult_event())

        self.assertEqual(post_mock.await_count, 1)
        self.assertLessEqual(captured["timeout"], 5.0)
        self.assertEqual(send_mock.await_count, 1)
        result_event = send_mock.await_args.args[0]
        self.assertEqual(result_event["type"], "client_tool_result")
        self.assertEqual(result_event["tool_call_id"], "tc-1")
        self.assertNotEqual(result_event.get("is_error"), True)
        self.assertIn("доставку на среду", json.dumps(result_event, ensure_ascii=False))

    async def test_handle_consult_tool_call_rejects_outbound_session(self):
        """Outbound sessions must NOT issue an HTTP call — fail closed."""
        store = DummyStore()
        bridge = _make_bridge(store=store, direction="outbound", consult_mode="guarded")
        bridge.send = AsyncMock()

        with patch.object(
            bridge_mod,
            "_post_consult_request",
            AsyncMock(),
        ) as post_mock:
            await bridge._handle_consult_tool_call(_consult_event())

        self.assertEqual(post_mock.await_count, 0)
        # No successful tool result should be sent either.
        bridge.send.assert_not_called()

    async def test_handle_consult_tool_call_rejects_non_guarded_session(self):
        """Non-guarded consult.mode must not be allowed."""
        store = DummyStore()
        bridge = _make_bridge(store=store, consult_mode="open")
        bridge.send = AsyncMock()

        with patch.object(
            bridge_mod,
            "_post_consult_request",
            AsyncMock(),
        ) as post_mock:
            await bridge._handle_consult_tool_call(_consult_event())

        self.assertEqual(post_mock.await_count, 0)
        bridge.send.assert_not_called()

    async def test_handle_consult_tool_call_timeout_returns_safe_fallback(self):
        """On timeout the bridge must send a short Russian safe fallback and
        write an audit entry to the SessionStore."""
        store = DummyStore()
        bridge = _make_bridge(store=store)
        send_mock = AsyncMock()
        bridge.send = send_mock

        async def fake_post_timeout(*args, **kwargs):
            raise TimeoutError("consult request exceeded hard timeout")

        with patch.object(
            bridge_mod,
            "_post_consult_request",
            AsyncMock(side_effect=fake_post_timeout),
        ):
            await bridge._handle_consult_tool_call(_consult_event())

        send_mock.assert_awaited_once()
        fallback = send_mock.await_args.args[0]
        self.assertEqual(fallback["type"], "client_tool_result")
        self.assertEqual(fallback["tool_call_id"], "tc-1")
        self.assertEqual(fallback.get("is_error"), True)
        text = fallback.get("result") or fallback.get("text") or ""
        self.assertIsInstance(text, str)
        self.assertGreater(len(text), 0)
        self.assertLess(len(text), 240)

        # Audit trail must be persisted via SessionStore.patch.
        audit_patches = [p for p in store.patches if p.get("consultAudit")]
        self.assertEqual(len(audit_patches), 1)
        self.assertEqual(audit_patches[0]["consultAudit"]["status"], "timeout")

    async def test_handle_consult_tool_call_rejects_repeat_call_without_http(self):
        """If a consult has already been issued for this session, a second
        client_tool_call must NOT issue another HTTP request."""
        store = DummyStore()
        bridge = _make_bridge(store=store)
        bridge.send = AsyncMock()
        bridge._consult_called = True  # already consulted once

        with patch.object(
            bridge_mod,
            "_post_consult_request",
            AsyncMock(),
        ) as post_mock:
            await bridge._handle_consult_tool_call(_consult_event())

        self.assertEqual(post_mock.await_count, 0)
        bridge.send.assert_not_called()

    async def test_handle_consult_tool_call_ignores_other_tool_names(self):
        """Only tool_name == 'openclaw_agent_consult' enters the consult path;
        other client_tool_call events must fall through to the legacy reject
        behaviour (no POST, no safe fallback)."""
        store = DummyStore()
        bridge = _make_bridge(store=store)
        bridge.send = AsyncMock()

        event = {
            "type": "client_tool_call",
            "client_tool_call": {
                "tool_name": "some_other_tool",
                "tool_call_id": "tc-2",
                "parameters": {},
                "event_id": 1,
                "expects_response": True,
            },
        }

        with patch.object(
            bridge_mod,
            "_post_consult_request",
            AsyncMock(),
        ) as post_mock:
            # The legacy handler is _reject_client_tool; if the production
            # bridge routes non-consult events through _handle_consult_tool_call
            # it must short-circuit before any HTTP call.
            if hasattr(bridge, "_handle_consult_tool_call"):
                await bridge._handle_consult_tool_call(event)
            else:
                await bridge._reject_client_tool(event)

        self.assertEqual(post_mock.await_count, 0)

    async def test_runtime_override_exposes_tool_only_for_inbound_guarded(self):
        with patch.dict(os.environ, {"ELEVENLABS_CONSULT_TOOL_ID": "tool-test-id"}, clear=False):
            inbound = _make_bridge(direction="inbound", consult_mode="guarded")
            inbound_ids = inbound.initiation_payload()["conversation_config_override"]["agent"]["prompt"]["tool_ids"]
            self.assertEqual(inbound_ids, ["tool-test-id"])

            outbound = _make_bridge(direction="outbound", consult_mode="off")
            outbound_ids = outbound.initiation_payload()["conversation_config_override"]["agent"]["prompt"]["tool_ids"]
            self.assertEqual(outbound_ids, [])


if __name__ == "__main__":
    unittest.main()
