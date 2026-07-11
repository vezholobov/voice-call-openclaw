import assert from "node:assert/strict";
import fs from "node:fs/promises";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import test from "node:test";

const FULL_OPENCLAW_CONFIG = {
  meta: { lastTouchedVersion: "test" },
  models: {},
  plugins: {
    entries: {
      "novofon-voice-call": {
        enabled: true,
        config: {
          enabled: true,
          fromNumber: "+15550100000",
          novofon: { asteriskAmiSecret: "dummy-secret" },
        },
      },
    },
  },
};

function makeApi(pluginConfig, overrides = {}) {
  let registeredTool = null;
  const api = {
    id: "novofon-voice-call",
    config: FULL_OPENCLAW_CONFIG,
    pluginConfig,
    logger: { info() {}, warn() {}, error() {}, debug() {} },
    registerTool(tool) {
      registeredTool = tool;
    },
    onShutdown() {},
    ...overrides,
  };
  return { api, get registeredTool() { return registeredTool; } };
}

test("register reads api.pluginConfig, not the full OpenClaw config", async () => {
  const { default: register } = await import("../dist/index.js");
  const { api } = makeApi({
    enabled: true,
    fromNumber: "+15550100000",
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });

  const result = register(api);

  assert.equal(result.config.fromNumber, "+15550100000");
  assert.equal(result.config.novofon.asteriskAmiPort, 15038);
});

test("register exposes an executable agent tool with a restaurant-booking task field", async () => {
  const { default: register } = await import("../dist/index.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-sessions-"));
  const harness = makeApi({
    enabled: true,
    fromNumber: "+15550100000",
    sessionDir: tmp,
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });

  register(harness.api);

  assert.equal(harness.registeredTool?.name, "voice_call_novofon");
  assert.equal(typeof harness.registeredTool?.execute, "function");
  const paramsJson = JSON.stringify(harness.registeredTool?.parameters ?? {});
  assert.match(paramsJson, /task/);
  assert.match(paramsJson, /restaurant/i);
});

test("provider builds outbound AMI Originate directly to PJSIP and AudioSocket", async () => {
  const mod = await import("../dist/provider.js");
  assert.equal(typeof mod.buildOriginateAction, "function");
  const action = mod.buildOriginateAction(
    {
      asteriskHost: "__AST_HOST__",
      asteriskAmiPort: 15038,
      asteriskAmiUser: "openclaw-agent",
      asteriskAmiSecret: "dummy-secret",
      sipEndpoint: "novofon-out",
      dialplanContext: "from-novofon",
      dialplanExtension: "100",
      dialplanPriority: 1,
      audioSocketVariable: "AUDIO_SOCKET",
      audioSocketHost: "127.0.0.1",
      audioSocketPort: 8090,
      webhookAllowFrom: [],
      skipWebhookIpAllowlist: false,
    },
    { callId: "11111111-1111-4111-8111-111111111111", from: "+15550100000", to: "+15550100000", webhookUrl: "" },
  );

  assert.equal(action.Action, "Originate");
  assert.equal(action.Channel, "PJSIP/+15550100000@novofon-out");
  assert.equal(action.Application, "AudioSocket");
  assert.equal(action.Data, "11111111-1111-4111-8111-111111111111,127.0.0.1:8090");
  assert.doesNotMatch(action.Channel, /Local|from-novofon/);
});

test("session store persists the live-call mission for the AudioSocket bridge", async () => {
  const { writeCallSession, readCallSession } = await import("../dist/session-store.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-sessions-"));
  const session = {
    callId: "22222222-2222-4222-8222-222222222222",
    to: "+15550100000",
    from: "+15550100000",
    task: "Позвони в ресторан Астория и закажи столик завтра на 19:00; если занято — предложи другое время.",
    status: "queued",
    createdAt: "2026-07-10T20:00:00.000Z",
  };

  const file = await writeCallSession(tmp, session);
  const loaded = await readCallSession(tmp, session.callId);

  assert.equal(path.basename(file), `${session.callId}.json`);
  assert.equal(loaded.task, session.task);
  assert.equal(loaded.status, "queued");
});

test("status action returns saved session result and transcript", async () => {
  const { default: register } = await import("../dist/index.js");
  const { writeCallSession } = await import("../dist/session-store.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-sessions-"));
  const callId = "44444444-4444-4444-8444-444444444444";
  await writeCallSession(tmp, {
    callId,
    to: "+15550100000",
    from: "+15550100000",
    task: "Узнать статус доставки заказа",
    status: "completed",
    createdAt: "2026-07-11T05:00:00.000Z",
    transcript: [{ speaker: "callee", text: "Заказ приедет после 18:00", at: "2026-07-11T05:01:00.000Z" }],
    result: { success: true, summary: "Доставка будет после 18:00" },
  });
  const harness = makeApi({
    enabled: true,
    fromNumber: "+15550100000",
    sessionDir: tmp,
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });

  register(harness.api);
  const response = await harness.registeredTool.execute("tool-call-1", { action: "status", callId });

  assert.equal(response.details.session.status, "completed");
  assert.equal(response.details.session.result.summary, "Доставка будет после 18:00");
  assert.equal(response.details.session.transcript[0].text, "Заказ приедет после 18:00");
});

test("provider resolves AMI Response frames for Login and Originate", async () => {
  const { NovofonProvider } = await import("../dist/provider.js");
  const server = net.createServer((socket) => {
    let buffer = "";
    socket.setEncoding("utf8");
    socket.write("Asterisk Call Manager/5.0.6\r\n\r\n");
    socket.on("data", (chunk) => {
      buffer += chunk;
      let idx;
      while ((idx = buffer.indexOf("\r\n\r\n")) !== -1) {
        const frame = buffer.slice(0, idx);
        buffer = buffer.slice(idx + 4);
        const actionId = frame.match(/^ActionID: (.+)$/m)?.[1] ?? "missing-action-id";
        if (/^Action: Login$/m.test(frame)) {
          socket.write(`Response: Success\r\nActionID: ${actionId}\r\nMessage: Authentication accepted\r\n\r\n`);
        } else if (/^Action: Originate$/m.test(frame)) {
          socket.write(`Response: Success\r\nActionID: ${actionId}\r\nMessage: Originate successfully queued\r\n\r\n`);
        }
      }
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const port = server.address().port;
  const provider = new NovofonProvider({
    asteriskHost: "127.0.0.1",
    asteriskAmiPort: port,
    asteriskAmiUser: "openclaw-agent",
    asteriskAmiSecret: "dummy-secret",
    sipEndpoint: "novofon-out",
    dialplanContext: "from-novofon",
    dialplanExtension: "100",
    dialplanPriority: 1,
    audioSocketVariable: "AUDIO_SOCKET",
    audioSocketHost: "127.0.0.1",
    audioSocketPort: 8090,
    webhookAllowFrom: [],
    skipWebhookIpAllowlist: false,
  });

  try {
    const result = await Promise.race([
      provider.initiateCall({
        callId: "33333333-3333-4333-8333-333333333333",
        from: "+15550100000",
        to: "+15550100000",
        webhookUrl: "",
      }),
      new Promise((_, reject) => setTimeout(() => reject(new Error("AMI response timed out")), 250)),
    ]);

    assert.equal(result.status, "initiated");
    assert.equal(result.providerCallId, "PJSIP/+15550100000@novofon-out");
  } finally {
    await provider.shutdown();
    await new Promise((resolve) => server.close(resolve));
  }
});
