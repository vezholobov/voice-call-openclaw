import assert from "node:assert/strict";
import fs from "node:fs/promises";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import test from "node:test";

const TEST_E164 = ["+", "1", "555", "010", "0000"].join("");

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
  let registeredToolOpts = null;
  const registeredHttpRoutes = [];
  const api = {
    id: "novofon-voice-call",
    config: FULL_OPENCLAW_CONFIG,
    pluginConfig,
    logger: { info() {}, warn() {}, error() {}, debug() {} },
    registerTool(tool, opts) {
      registeredTool = tool;
      registeredToolOpts = opts;
    },
    registerHttpRoute(route) {
      registeredHttpRoutes.push(route);
    },
    onShutdown() {},
    ...overrides,
  };
  return {
    api,
    get registeredTool() {
      return typeof registeredTool === "function"
        ? registeredTool({ sessionKey: "agent:main:test-session", runId: "run-test" })
        : registeredTool;
    },
    get rawRegisteredTool() { return registeredTool; },
    get registeredToolOpts() { return registeredToolOpts; },
    get registeredHttpRoute() {
      // Back-compat: last registered route.
      return registeredHttpRoutes[registeredHttpRoutes.length - 1] ?? null;
    },
    get registeredHttpRoutes() { return registeredHttpRoutes; },
    // Pick a route by exact path. After the GREEN pass, multiple HTTP routes
    // are registered; tests that previously assumed "last route wins" must
    // name the route they want explicitly.
    routeForPath(path) {
      return registeredHttpRoutes.find((r) => r.path === path) ?? null;
    },
  };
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
    { callId: "11111111-1111-4111-8111-111111111111", from: TEST_E164, to: TEST_E164, webhookUrl: "" },
  );

  assert.equal(action.Action, "Originate");
  assert.equal(action.Channel, `PJSIP/${TEST_E164}@novofon-out`);
  assert.equal(action.Application, "AudioSocket");
  assert.equal(action.Data, "11111111-1111-4111-8111-111111111111,127.0.0.1:8090");
  assert.doesNotMatch(action.Channel, /Local|from-novofon/);
});

test("provider never reports an unknown in-memory call as completed", async () => {
  const { NovofonProvider } = await import("../dist/provider.js");
  const provider = new NovofonProvider({
    asteriskHost: "127.0.0.1",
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
  });

  const status = await provider.getCallStatus({ providerCallId: `PJSIP/${TEST_E164}@novofon-out` });

  assert.deepEqual(status, { status: "unknown", isTerminal: false, isUnknown: true });
});

test("provider marks an asynchronous AMI originate failure as terminal failed", async () => {
  const { NovofonProvider } = await import("../dist/provider.js");
  const provider = new NovofonProvider({
    asteriskHost: "127.0.0.1",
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
  });
  const callId = "12121212-1212-4212-8212-121212121212";
  const providerCallId = `PJSIP/${TEST_E164}@novofon-out`;
  provider.calls.set(providerCallId, {
    callId,
    providerCallId,
    direction: "outbound",
    from: TEST_E164,
    to: TEST_E164,
    state: "initiated",
    startedAt: Date.now(),
  });
  const events = [];
  provider.subscribe((event) => events.push(event));

  provider.handleAmiFrame([
    "Event: OriginateResponse",
    "Response: Failure",
    `Channel: ${providerCallId}`,
    "Reason: 0",
  ].join("\r\n"));

  assert.deepEqual(await provider.getCallStatus({ providerCallId }), { status: "failed", isTerminal: true });
  assert.equal(events.at(-1)?.type, "call.ended");
  assert.equal(events.at(-1)?.reason, "failed");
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
    to: "+15551230000",
    from: "+15551230000",
    task: "Узнать статус доставки заказа",
    status: "completed",
    createdAt: "2026-07-11T05:00:00.000Z",
    providerCallId: "PJSIP/+15551230000@novofon-out",
    transcript: [{ speaker: "callee", text: "Заказ приедет после 18:00", at: "2026-07-11T05:01:00.000Z" }],
    result: { success: true, summary: "Доставка будет после 18:00" },
  });
  const harness = makeApi({
    enabled: true,
    fromNumber: "+15551230000",
    sessionDir: tmp,
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });

  register(harness.api);
  const response = await harness.registeredTool.execute("tool-call-1", { action: "status", callId });

  assert.equal(response.details.session.status, "completed");
  assert.equal(response.details.session.result.summary, "Доставка будет после 18:00");
  assert.equal(response.details.session.transcript[0].text, "Заказ приедет после 18:00");
});

test("wait_for_result action waits until the bridge writes a terminal session", async () => {
  const { default: register } = await import("../dist/index.js");
  const { writeCallSession } = await import("../dist/session-store.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-sessions-"));
  const callId = "77777777-7777-4777-8777-777777777777";
  await writeCallSession(tmp, {
    callId,
    to: "+15551230000",
    from: "+15551230000",
    task: "Уточнить бронь",
    status: "active",
    createdAt: "2026-07-13T08:00:00.000Z",
  });
  const harness = makeApi({
    enabled: true,
    fromNumber: "+15551230000",
    sessionDir: tmp,
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });
  register(harness.api);

  const waiting = harness.registeredTool.execute("tool-call-wait", {
    action: "wait_for_result",
    callId,
    timeoutSeconds: 1,
    pollIntervalMs: 10,
  });
  setTimeout(() => {
    void writeCallSession(tmp, {
      callId,
      to: "+15551230000",
      from: "+15551230000",
      task: "Уточнить бронь",
      status: "completed",
      createdAt: "2026-07-13T08:00:00.000Z",
      transcript: [{ speaker: "callee", text: "Бронь подтверждена", at: "2026-07-13T08:02:00.000Z" }],
      result: { success: true, summary: "Бронь подтверждена" },
    });
  }, 30);

  const response = await waiting;

  assert.equal(response.details.terminal, true);
  assert.equal(response.details.session.status, "completed");
  assert.equal(response.details.session.result.summary, "Бронь подтверждена");
});

test("completion delivery enqueues a next-turn injection for the originating OpenClaw session", async () => {
  const { deliverCallCompletion } = await import("../dist/index.js");
  const { writeCallSession, readCallSession } = await import("../dist/session-store.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-sessions-"));
  const callId = "88888888-8888-4888-8888-888888888888";
  const session = {
    callId,
    to: "+15551230000",
    from: "+15551230000",
    task: "Подтвердить бронь",
    status: "completed",
    createdAt: "2026-07-13T08:10:00.000Z",
    transcript: [{ speaker: "callee", text: "Да, подтверждаем", at: "2026-07-13T08:12:00.000Z" }],
    result: { success: true, summary: "Гостиница подтвердила бронь" },
    delivery: { sessionKey: "agent:main:test-session", runId: "run-test", registeredAt: "2026-07-13T08:10:00.000Z" },
  };
  await writeCallSession(tmp, session);
  let capturedInjection = null;
  const fakeApi = {
    session: {
      workflow: {
        enqueueNextTurnInjection: async (injection) => {
          capturedInjection = injection;
          return { enqueued: true, id: "inj-1", sessionKey: injection.sessionKey };
        },
      },
    },
    logger: { info() {}, warn() {}, error() {} },
  };

  const result = await deliverCallCompletion(fakeApi, { sessionDir: tmp }, session, "test");
  const patched = await readCallSession(tmp, callId);

  assert.equal(result.enqueued, true);
  assert.equal(capturedInjection.sessionKey, "agent:main:test-session");
  assert.match(capturedInjection.text, /Гостиница подтвердила бронь/);
  assert.equal(patched.delivery.nextTurnInjection.enqueued, true);
  assert.equal(patched.delivery.nextTurnInjection.id, "inj-1");
});

test("bridge-events HTTP route records completion and queues delivery", async () => {
  const { default: register } = await import("../dist/index.js");
  const { writeCallSession, readCallSession } = await import("../dist/session-store.js");
  const { Readable, Writable } = await import("node:stream");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-sessions-"));
  const callId = "99999999-9999-4999-8999-999999999999";
  await writeCallSession(tmp, {
    callId,
    to: "+15551230000",
    from: "+15551230000",
    task: "Получить подтверждение",
    status: "completed",
    createdAt: "2026-07-13T08:20:00.000Z",
    result: { success: true, summary: "Подтверждение получено" },
    delivery: { sessionKey: "agent:main:test-session", registeredAt: "2026-07-13T08:20:00.000Z" },
  });
  const injections = [];
  const harness = makeApi(
    { enabled: true, fromNumber: "+15551230000", sessionDir: tmp, novofon: { asteriskAmiSecret: "dummy-secret" } },
    {
      session: { workflow: { enqueueNextTurnInjection: async (injection) => {
        injections.push(injection);
        return { enqueued: true, id: "inj-route", sessionKey: injection.sessionKey };
      } } },
    },
  );
  register(harness.api);

  const body = JSON.stringify({ callId, status: "completed" });
  const req = Readable.from([body]);
  req.method = "POST";
  req.url = "/voice/bridge-events";
  req.headers = { host: "localhost" };
  let statusCode = 0;
  let responseBody = "";
  const res = new Writable({
    write(chunk, _encoding, callback) { responseBody += chunk.toString(); callback(); },
  });
  res.writeHead = (code, headers) => { statusCode = code; res.headers = headers; return res; };
  res.end = (chunk) => { if (chunk) responseBody += chunk.toString(); res.emit("finish"); };

  const bridgeRoute = harness.routeForPath("/voice/bridge-events");
  assert.ok(bridgeRoute, "plugin must register /voice/bridge-events route");
  const handled = await bridgeRoute.handler(req, res);
  const patched = await readCallSession(tmp, callId);

  assert.equal(handled, true);
  assert.equal(statusCode, 200);
  assert.match(responseBody, /"ok"\s*:\s*true/);
  assert.equal(injections.length, 1);
  assert.equal(patched.delivery.nextTurnInjection.id, "inj-route");
});

test("bridge-events HTTP route rejects a non-terminal session", async () => {
  const { default: register } = await import("../dist/index.js");
  const { writeCallSession } = await import("../dist/session-store.js");
  const { Readable, Writable } = await import("node:stream");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-sessions-"));
  const callId = "dddddddd-dddd-4ddd-8ddd-dddddddddddd";
  await writeCallSession(tmp, {
    callId,
    to: "+15500000000",
    from: "+15500000004",
    task: "Принять сообщение",
    status: "active",
    createdAt: "2026-07-18T11:10:00.000Z",
  });
  const harness = makeApi({
    enabled: true,
    fromNumber: "+15500000000",
    sessionDir: tmp,
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });
  register(harness.api);

  const req = Readable.from([JSON.stringify({ callId, status: "completed" })]);
  req.method = "POST";
  req.url = "/voice/bridge-events";
  req.headers = { host: "localhost" };
  let statusCode = 0;
  let responseBody = "";
  const res = new Writable({
    write(chunk, _encoding, callback) { responseBody += chunk.toString(); callback(); },
  });
  res.writeHead = (code, headers) => { statusCode = code; res.headers = headers; return res; };
  res.end = (chunk) => { if (chunk) responseBody += chunk.toString(); res.emit("finish"); };

  const bridgeRoute = harness.routeForPath("/voice/bridge-events");
  const handled = await bridgeRoute.handler(req, res);

  assert.equal(handled, true);
  assert.equal(statusCode, 409);
  assert.match(responseBody, /"ok"\s*:\s*false/);
  assert.match(responseBody, /call_not_terminal/);
});

test("completion delivery waits for Telegram ACK and coalesces concurrent triggers", async () => {
  const { deliverCallCompletion } = await import("../dist/index.js");
  const { writeCallSession, readCallSession } = await import("../dist/session-store.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-sessions-"));
  const callId = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
  const session = {
    callId,
    to: "+15500000000",
    from: "+15500000001",
    caller: "+15500000001",
    direction: "inbound",
    task: "Принять сообщение",
    status: "completed",
    createdAt: "2026-07-18T08:10:00.000Z",
    transcript: [{ speaker: "callee", text: "Я Мария, выгул завершён, жду оплату", at: "2026-07-18T08:12:00.000Z" }],
    result: { success: true, summary: "Мария завершила выгул и ждёт оплату" },
    delivery: { sessionKey: "agent:main:telegram:group:-1001234567890:topic:4", registeredAt: "2026-07-18T08:10:00.000Z" },
  };
  await writeCallSession(tmp, session);
  let sends = 0;
  const notificationSender = async ({ route, text }) => {
    sends += 1;
    await new Promise((resolve) => setTimeout(resolve, 25));
    assert.deepEqual(route, { chatId: "-1001234567890", threadId: 4 });
    assert.match(text, /Мария завершила выгул/);
    return { messageId: "tg-101", chatId: route.chatId, threadId: route.threadId };
  };
  const fakeApi = { logger: { info() {}, warn() {}, error() {} } };

  const [first, second] = await Promise.all([
    deliverCallCompletion(fakeApi, { sessionDir: tmp, notificationSender }, session, "bridge-http-event"),
    deliverCallCompletion(fakeApi, { sessionDir: tmp, notificationSender }, session, "background-watcher"),
  ]);
  const patched = await readCallSession(tmp, callId);

  assert.equal(sends, 1, "parallel bridge/watcher triggers must produce one Telegram message");
  assert.equal(first.delivered, true);
  assert.equal(second.delivered, true);
  assert.equal(patched.delivery.telegram.messageId, "tg-101");
  assert.equal(typeof patched.delivery.telegram.sentAt, "string");

  await deliverCallCompletion(fakeApi, { sessionDir: tmp, notificationSender }, patched, "orphan-scanner");
  assert.equal(sends, 1, "a Telegram-ACKed completion must not be sent again");
});

test("failed Telegram completion remains pending and succeeds on retry", async () => {
  const { deliverCallCompletion } = await import("../dist/index.js");
  const { writeCallSession, readCallSession } = await import("../dist/session-store.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-sessions-"));
  const callId = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
  const session = {
    callId,
    to: "+15500000000",
    from: "+15500000002",
    direction: "inbound",
    task: "Принять сообщение",
    status: "completed",
    createdAt: "2026-07-18T09:10:00.000Z",
    result: { success: true, summary: "Нужно перезвонить" },
    delivery: { sessionKey: "agent:main:telegram:group:-1001234567890:topic:4", registeredAt: "2026-07-18T09:10:00.000Z" },
  };
  await writeCallSession(tmp, session);
  let attempts = 0;
  const notificationSender = async ({ route }) => {
    attempts += 1;
    if (attempts === 1) throw new Error("temporary Telegram outage");
    return { messageId: "tg-202", chatId: route.chatId, threadId: route.threadId };
  };
  const fakeApi = { logger: { info() {}, warn() {}, error() {} } };

  const failed = await deliverCallCompletion(fakeApi, { sessionDir: tmp, notificationSender }, session, "bridge-http-event");
  const pending = await readCallSession(tmp, callId);
  assert.equal(failed.delivered, false);
  assert.equal(pending.delivery.telegram.attempts, 1);
  assert.match(pending.delivery.telegram.error, /temporary Telegram outage/);
  assert.equal(pending.delivery.telegram.sentAt, undefined);

  const retried = await deliverCallCompletion(fakeApi, { sessionDir: tmp, notificationSender }, pending, "orphan-scanner");
  const delivered = await readCallSession(tmp, callId);
  assert.equal(retried.delivered, true);
  assert.equal(attempts, 2);
  assert.equal(delivered.delivery.telegram.attempts, 2);
  assert.equal(delivered.delivery.telegram.messageId, "tg-202");
  assert.equal(typeof delivered.delivery.telegram.sentAt, "string");
  assert.equal(delivered.delivery.telegram.error, undefined);
});

test("completion Telegram route falls back to the unique enabled main topic", async () => {
  const { resolveCompletionTelegramRoute } = await import("../dist/index.js");
  const cfg = {
    channels: {
      telegram: {
        groups: {
          "-1001234567890": {
            topics: {
              2: { enabled: true, agentId: "other" },
              4: { enabled: true, agentId: "main" },
            },
          },
        },
      },
    },
  };

  assert.deepEqual(resolveCompletionTelegramRoute(cfg), { chatId: "-1001234567890", threadId: 4 });
  assert.equal(
    resolveCompletionTelegramRoute(undefined, "agent:main:telegram:group:not-a-chat:topic:4"),
    undefined,
  );
});

test("orphan scanner retries an observed completion until Telegram ACK", async () => {
  const { scanUndeliveredCompletions } = await import("../dist/index.js");
  const { writeCallSession, readCallSession } = await import("../dist/session-store.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-sessions-"));
  const callId = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";
  await writeCallSession(tmp, {
    callId,
    to: "+15500000000",
    from: "+15500000003",
    direction: "inbound",
    task: "Принять сообщение",
    status: "completed",
    createdAt: "2026-07-18T10:10:00.000Z",
    result: { success: true, summary: "Повторная доставка" },
    delivery: {
      sessionKey: "agent:main:telegram:group:-1001234567890:topic:4",
      registeredAt: "2026-07-18T10:10:00.000Z",
      observedCompletedAt: "2026-07-18T10:11:00.000Z",
      telegram: {
        attempts: 1,
        lastAttemptAt: "2026-07-18T10:11:00.000Z",
        error: "temporary Telegram outage",
      },
    },
  });
  let sends = 0;
  await scanUndeliveredCompletions(
    { logger: { info() {}, warn() {}, error() {} } },
    { sessionDir: tmp },
    {
      cutoffMs: Date.parse("2026-07-18T10:00:00.000Z"),
      notificationSender: async ({ route }) => {
        sends += 1;
        return { messageId: "tg-303", chatId: route.chatId, threadId: route.threadId };
      },
    },
  );

  const delivered = await readCallSession(tmp, callId);
  assert.equal(sends, 1);
  assert.equal(delivered.delivery.telegram.attempts, 2);
  assert.equal(delivered.delivery.telegram.messageId, "tg-303");
  assert.equal(typeof delivered.delivery.telegram.sentAt, "string");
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
        from: TEST_E164,
        to: TEST_E164,
        webhookUrl: "",
      }),
      new Promise((_, reject) => setTimeout(() => reject(new Error("AMI response timed out")), 250)),
    ]);

    assert.equal(result.status, "initiated");
    assert.equal(result.providerCallId, `PJSIP/${TEST_E164}@novofon-out`);
  } finally {
    await provider.shutdown();
    await new Promise((resolve) => server.close(resolve));
  }
});

// ---------------------------------------------------------------------------
// Inbound completion text regression (short Telegram report).
// Covers: no status/task/transcript/callId leakage; parses callee name/msg
// from transcript when structured fields are absent; prefers structured
// fields when present; uses caller number for the callback hint when no
// separate callback number was given.
// ---------------------------------------------------------------------------

const INBOUND_CALLER = ["+", "7", "900", "111", "2233"].join("");
const INBOUND_CALLBACK = ["+", "7", "901", "444", "5566"].join("");

function makeInboundSession(overrides = {}) {
  return {
    callId: "abcdef00-1111-4222-8333-abcdefabcdef",
    to: "+155****0000",
    from: INBOUND_CALLER,
    caller: INBOUND_CALLER,
    direction: "inbound",
    task: "длиннющий phone-duty prompt ".repeat(40),
    status: "completed",
    createdAt: "2026-07-18T07:00:00.000Z",
    transcript: [
      { speaker: "assistant", text: "Здравствуйте, я личный ассистент Виталия. Чем могу помочь?", at: "2026-07-18T07:00:05.000Z" },
      { speaker: "callee", text: "Здравствуйте, я хотел с Виталием поговорить.", at: "2026-07-18T07:00:08.000Z" },
      { speaker: "assistant", text: "Подскажите, как вас зовут и по какому номеру перезвонить?", at: "2026-07-18T07:00:12.000Z" },
      { speaker: "callee", text: "Угу. А-а-а, передайте, что это была просто проверка связи и работы ассистента.", at: "2026-07-18T07:00:20.000Z" },
      { speaker: "assistant", text: "Как вас зовут и по какому номеру перезвонить?", at: "2026-07-18T07:00:24.000Z" },
    ],
    result: { success: true, summary: "Звонок завершён; см. transcript." },
    ...overrides,
  };
}

test("inbound completion text: short Telegram report for caller who did not introduce themselves", async () => {
  const { buildCompletionNotificationText } = await import("../dist/index.js");
  const session = makeInboundSession();

  const text = buildCompletionNotificationText(session);

  // Required 5-line shape.
  assert.equal(text, [
    "📞 Входящий звонок",
    "Кто: не представился",
    `С номера: ${INBOUND_CALLER}`,
    "Передал: Проверка связи и работы ассистента.",
    `Перезвонить: ${INBOUND_CALLER} (другой номер не оставил)`,
  ].join("\n"));

  // Hard negatives: no status / task / transcript / callId / fillers.
  assert.doesNotMatch(text, /status\s*:/i);
  assert.doesNotMatch(text, /task\s*:/i);
  assert.doesNotMatch(text, /задача\s*:/i);
  assert.doesNotMatch(text, /последние реплики/i);
  assert.doesNotMatch(text, /транскрипт/i);
  assert.doesNotMatch(text, /transcript_tail/i);
  assert.doesNotMatch(text, /callId\s*:/i);
  assert.doesNotMatch(text, /Угу/);
  assert.doesNotMatch(text, /А-а-а/);
  assert.doesNotMatch(text, /Hhmmmm/);
  assert.doesNotMatch(text, /Хм-м/);
});

test("inbound completion text: prefers structured caller fields over conflicting transcript fallback", async () => {
  const { buildCompletionNotificationText } = await import("../dist/index.js");
  const session = makeInboundSession({
    transcript: [
      { speaker: "callee", text: "Меня зовут Иван, я из другой компании.", at: "2026-07-18T07:00:08.000Z" },
    ],
    result: {
      success: true,
      callerName: "Сергей Петров",
      organization: "Альфа",
      message: "Хочет обсудить контракт завтра",
    },
  });

  const text = buildCompletionNotificationText(session);

  assert.equal(text, [
    "📞 Входящий звонок",
    "Кто: Сергей Петров · Альфа",
    `С номера: ${INBOUND_CALLER}`,
    "Передал: Хочет обсудить контракт завтра.",
    `Перезвонить: ${INBOUND_CALLER} (другой номер не оставил)`,
  ].join("\n"));
});

test("inbound completion text: separate callback number is shown as such", async () => {
  const { buildCompletionNotificationText } = await import("../dist/index.js");
  const session = makeInboundSession({
    result: { success: true, callerName: "Анна", callbackNumber: INBOUND_CALLBACK, message: "Перезвоните позже" },
  });

  const text = buildCompletionNotificationText(session);

  assert.equal(text, [
    "📞 Входящий звонок",
    "Кто: Анна",
    `С номера: ${INBOUND_CALLER}`,
    "Передал: Перезвоните позже.",
    `Перезвонить: ${INBOUND_CALLBACK}`,
  ].join("\n"));
});

test("inbound completion text: extracts name, organization, callback and message from one callee turn", async () => {
  const { buildCompletionNotificationText } = await import("../dist/index.js");
  const session = makeInboundSession({
    transcript: [{
      speaker: "callee",
      text: `Меня зовут Мария. Я из компании Альфа. Перезвонить можно по номеру ${INBOUND_CALLBACK}. Передайте, пожалуйста, что документы готовы.`,
      at: "2026-07-18T07:00:20.000Z",
    }],
    result: { success: true, summary: "Звонок завершён; см. transcript." },
  });

  assert.equal(buildCompletionNotificationText(session), [
    "📞 Входящий звонок",
    "Кто: Мария · Альфа",
    `С номера: ${INBOUND_CALLER}`,
    "Передал: Документы готовы.",
    `Перезвонить: ${INBOUND_CALLBACK}`,
  ].join("\n"));
});

test("inbound completion text: regex fallback parses callee message when structured message is absent", async () => {
  const { buildCompletionNotificationText } = await import("../dist/index.js");
  const session = makeInboundSession({
    result: { success: true, summary: "Звонок завершён; см. transcript." }, // generic summary must be ignored
  });

  const text = buildCompletionNotificationText(session);

  // The longest, content-bearing callee utterance wins after filler removal.
  assert.match(text, /Передал: Проверка связи и работы ассистента\./);
  assert.match(text, /Кто: не представился/);
});

test("outbound completion text: full format is unchanged", async () => {
  const { buildCompletionNotificationText } = await import("../dist/index.js");
  const session = {
    callId: "12345678-1234-4234-8234-123456789012",
    to: "+155****0011",
    from: "+155****0000",
    direction: "outbound",
    task: "Позвонить в ресторан и забронировать столик",
    status: "completed",
    createdAt: "2026-07-18T08:00:00.000Z",
    transcript: [
      { speaker: "assistant", text: "Здравствуйте, это звонок по брони.", at: "2026-07-18T08:00:05.000Z" },
      { speaker: "callee", text: "Столик на 19:00 подтверждаем.", at: "2026-07-18T08:00:10.000Z" },
    ],
    result: { success: true, summary: "Бронь подтверждена на 19:00" },
  };

  const text = buildCompletionNotificationText(session);

  // Outbound keeps the existing verbose format.
  assert.match(text, /Исходящий звонок завершён/);
  assert.match(text, /Статус: completed/);
  assert.match(text, /Задача: Позвонить в ресторан/);
  assert.match(text, /callId: 12345678-1234-4234-8234-123456789012/);
  assert.match(text, /Бронь подтверждена на 19:00/);
  assert.match(text, /Собеседник: Столик на 19:00 подтверждаем\./);
});
