// RED tests for the phone-duty control plane + outbound fast-path invariants +
// /voice/consult HTTP route in the Novofon voice-call plugin.
//
// These tests describe the agreed architecture for inbound guarded consult:
//   1. /voice/phone-duty route supports set/get/disable with an active briefing
//      and a fixed "личный ассистент" framing.
//   2. Existing outbound voice_call_novofon keeps direction=outbound and
//      consult.mode=off so the existing fast path is untouched.
//   3. /voice/consult HTTP route re-verifies direction + consult.mode from the
//      session JSON and delegates to an injectable agent runner. Outbound or
//      non-guarded sessions are rejected without invoking the runner.
//
// Tests do not depend on any live API; HTTP is mocked via the openclaw plugin
// harness exactly the same way novofon-plugin.test.mjs does.

import assert from "node:assert/strict";
import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { Readable, Writable } from "node:stream";

const FULL_OPENCLAW_CONFIG = {
  meta: { lastTouchedVersion: "test" },
  models: {},
  plugins: {
    entries: {
      "novofon-voice-call": {
        enabled: true,
        config: {
          enabled: true,
          fromNumber: "+15555550101",
          novofon: { asteriskAmiSecret: "dummy-secret" },
        },
      },
    },
  },
};

function makeApi(pluginConfig, overrides = {}) {
  const routes = [];
  let toolFactory = null;
  let toolOpts = null;
  const api = {
    id: "novofon-voice-call",
    config: FULL_OPENCLAW_CONFIG,
    pluginConfig,
    logger: { info() {}, warn() {}, error() {}, debug() {} },
    registerTool(tool, opts) {
      toolFactory = tool;
      toolOpts = opts;
    },
    registerHttpRoute(route) {
      routes.push(route);
    },
    onShutdown() {},
    ...overrides,
  };
  return {
    api,
    routes,
    get registeredTool() {
      if (typeof toolFactory !== "function") return null;
      return toolFactory({ sessionKey: "agent:main:test-session", runId: "run-test" });
    },
    get registeredToolOpts() { return toolOpts; },
  };
}

function makeReqRes({ method = "POST", url = "/", headers = { host: "localhost" }, body = "" } = {}) {
  const req = Readable.from([body]);
  req.method = method;
  req.url = url;
  req.headers = headers;
  let statusCode = 0;
  let responseHeaders = {};
  let responseBody = "";
  const res = new Writable({
    write(chunk, _encoding, callback) { responseBody += chunk.toString(); callback(); },
  });
  res.writeHead = (code, headers) => { statusCode = code; responseHeaders = headers || {}; return res; };
  res.end = (chunk) => {
    if (chunk) responseBody += chunk.toString();
    res.emit("finish");
  };
  return {
    req,
    res,
    get statusCode() { return statusCode; },
    get responseBody() { return responseBody; },
    get responseHeaders() { return responseHeaders; },
  };
}

async function dispatchRoute(routes, path, options = {}) {
  const route = routes.find((r) => {
    if (r.match === "exact") return r.path === path;
    return (path.startsWith(r.path));
  });
  if (!route) throw new Error(`no route registered for ${path}`);
  // Use the wrapper returned by makeReqRes to read the closure-captured
  // statusCode / responseBody / responseHeaders — the inner `res` is a
  // Writable stream without those properties.
  const wrapper = makeReqRes(options);
  const handled = await route.handler(wrapper.req, wrapper.res);
  return { handled, statusCode: wrapper.statusCode, body: wrapper.responseBody, headers: wrapper.responseHeaders };
}

// ----------------------------------------------------------------------------
// (1) Phone-duty control plane: /voice/phone-duty with set/get/disable + briefing
// ----------------------------------------------------------------------------

test("/voice/phone-duty registers as an HTTP route on plugin init", async () => {
  const { default: register } = await import("../dist/index.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-phone-duty-"));
  const { api, routes } = makeApi({
    enabled: true,
    fromNumber: "+15550100000",
    sessionDir: tmp,
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });

  register(api);

  const route = routes.find((r) => r.path === "/voice/phone-duty");
  assert.ok(route, "expected /voice/phone-duty HTTP route to be registered");
  assert.equal(route.match ?? "exact", "exact");
});

test("/voice/phone-duty disable returns no active duty and rejects bad actions", async () => {
  const { default: register } = await import("../dist/index.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-phone-duty-"));
  const { api, routes } = makeApi({
    enabled: true,
    fromNumber: "+15550100000",
    sessionDir: tmp,
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });
  register(api);

  const noDuty = await dispatchRoute(routes, "/voice/phone-duty", {
    method: "GET",
    url: "/voice/phone-duty",
  });
  assert.equal(noDuty.statusCode, 200);
  const noDutyPayload = JSON.parse(noDuty.body);
  assert.equal(noDutyPayload.active, false);
  assert.equal(noDutyPayload.duty, null);

  const badAction = await dispatchRoute(routes, "/voice/phone-duty", {
    method: "POST",
    url: "/voice/phone-duty",
    headers: { host: "localhost", "content-type": "application/json" },
    body: JSON.stringify({ action: "teleport" }),
  });
  assert.equal(badAction.statusCode, 400);
  const badActionPayload = JSON.parse(badAction.body);
  assert.equal(badActionPayload.ok, false);
});

test("/voice/phone-duty set then get returns active briefing with личный ассистент framing", async () => {
  const { default: register } = await import("../dist/index.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-phone-duty-"));
  const { api, routes } = makeApi({
    enabled: true,
    fromNumber: "+15550100000",
    sessionDir: tmp,
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });
  register(api);

  const briefingText = "Слушай входящие звонки; передавай мне суть и перезванивай абоненту.";

  const setResp = await dispatchRoute(routes, "/voice/phone-duty", {
    method: "POST",
    url: "/voice/phone-duty",
    headers: { host: "localhost", "content-type": "application/json" },
    body: JSON.stringify({
      action: "set",
      ownerName: "Виталий",
      briefing: briefingText,
    }),
  });
  assert.equal(setResp.statusCode, 200);
  const setPayload = JSON.parse(setResp.body);
  assert.equal(setPayload.ok, true);
  assert.equal(setPayload.active, true);
  // The control plane must stamp the fixed identity phrase so the bridge's
  // greeting / system prompt stays consistent regardless of operator wording.
  assert.match(setPayload.duty.briefing, /личный ассистент/);
  assert.match(setPayload.duty.briefing, /Виталий/);
  assert.equal(setPayload.duty.ownerName, "Виталий");
  assert.ok(setPayload.duty.dutyId, "dutyId must be present");

  const getResp = await dispatchRoute(routes, "/voice/phone-duty", {
    method: "GET",
    url: "/voice/phone-duty",
  });
  assert.equal(getResp.statusCode, 200);
  const getPayload = JSON.parse(getResp.body);
  assert.equal(getPayload.active, true);
  assert.equal(getPayload.duty.dutyId, setPayload.duty.dutyId);
  assert.match(getPayload.duty.briefing, /личный ассистент/);
});

test("/voice/phone-duty set without briefing uses the permanent secretary briefing", async () => {
  const { default: register } = await import("../dist/index.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-phone-duty-default-"));
  const { api, routes } = makeApi({
    enabled: true,
    fromNumber: ["+1", "555550000"].join(""),
    sessionDir: tmp,
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });
  register(api);

  const response = await dispatchRoute(routes, "/voice/phone-duty", {
    method: "POST",
    url: "/voice/phone-duty",
    headers: { host: "localhost", "content-type": "application/json" },
    body: JSON.stringify({ action: "set", ownerName: "Виталий" }),
  });
  assert.equal(response.statusCode, 200);
  const duty = JSON.parse(response.body).duty;
  assert.match(duty.briefing, /Здравствуйте, я личный ассистент Виталия/);
  assert.match(duty.briefing, /имя, организацию, цель звонка/);
  assert.match(duty.briefing, /обязательств от моего имени не давай/);
  assert.match(duty.briefing, /краткий итог/i);
});

test("/voice/phone-duty disable clears the active briefing so the bridge fail-closes", async () => {
  const { default: register } = await import("../dist/index.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-phone-duty-"));
  const { api, routes } = makeApi({
    enabled: true,
    fromNumber: "+15550100000",
    sessionDir: tmp,
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });
  register(api);

  await dispatchRoute(routes, "/voice/phone-duty", {
    method: "POST",
    url: "/voice/phone-duty",
    headers: { host: "localhost", "content-type": "application/json" },
    body: JSON.stringify({ action: "set", briefing: "Принимай звонки.", ownerName: "Виталий" }),
  });

  const disableResp = await dispatchRoute(routes, "/voice/phone-duty", {
    method: "POST",
    url: "/voice/phone-duty",
    headers: { host: "localhost", "content-type": "application/json" },
    body: JSON.stringify({ action: "disable" }),
  });
  assert.equal(disableResp.statusCode, 200);
  const disablePayload = JSON.parse(disableResp.body);
  assert.equal(disablePayload.ok, true);
  assert.equal(disablePayload.active, false);
  assert.equal(disablePayload.duty, null);

  const afterGet = await dispatchRoute(routes, "/voice/phone-duty", {
    method: "GET",
    url: "/voice/phone-duty",
  });
  const afterPayload = JSON.parse(afterGet.body);
  assert.equal(afterPayload.active, false);
  assert.equal(afterPayload.duty, null);
});

test("phone-duty helper exported from plugin returns active duty without HTTP", async () => {
  const mod = await import("../dist/index.js");
  assert.equal(typeof mod.getActivePhoneDuty, "function",
    "plugin must export getActivePhoneDuty() so the bridge and tests can read it without HTTP");

  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-phone-duty-"));
  const { api, routes } = makeApi({
    enabled: true,
    fromNumber: "+15555500000",
    sessionDir: tmp,
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });
  mod.default(api);

  const initial = await mod.getActivePhoneDuty({ sessionDir: tmp });
  assert.equal(initial.active, false);

  await dispatchRoute(routes, "/voice/phone-duty", {
    method: "POST",
    url: "/voice/phone-duty",
    headers: { host: "localhost", "content-type": "application/json" },
    body: JSON.stringify({ action: "set", briefing: "Слушай входящие.", ownerName: "Виталий" }),
  });

  const active = await mod.getActivePhoneDuty({ sessionDir: tmp });
  assert.equal(active.active, true);
  assert.match(active.duty.briefing, /личный ассистент/);
});

test("phone_duty_set carries the tool session into inbound post-call delivery", async () => {
  const { default: register } = await import("../dist/index.js");
  const { readCallSession } = await import("../dist/session-store.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-phone-duty-"));
  const harness = makeApi({
    enabled: true,
    fromNumber: ["+1", "555550000"].join(""),
    sessionDir: tmp,
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });
  register(harness.api);
  const tool = harness.registeredTool;

  await tool.execute("duty-tool-call", {
    action: "phone_duty_set",
    briefing: "Принимай сообщения.",
  });
  const created = await tool.execute("inbound-tool-call", {
    action: "inbound_session_create",
    caller: "12345",
    callId: "44444444-4444-4444-8444-444444444444",
  });
  const session = await readCallSession(tmp, created.details.callId);
  assert.equal(session.delivery?.sessionKey, "agent:main:test-session");
  assert.equal(session.delivery?.runId, "run-test");
  assert.equal(session.delivery?.toolCallId, "duty-tool-call");
});

// ----------------------------------------------------------------------------
// (2) Outbound fast path: voice_call_novofon keeps direction=outbound +
//     consult.mode=off so the existing bridge code is unaffected.
// ----------------------------------------------------------------------------

test("outbound voice_call_novofon persists direction=outbound and consult.mode=off in session JSON", async () => {
  const { default: register } = await import("../dist/index.js");
  const { readCallSession } = await import("../dist/session-store.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-phone-duty-"));
  const harness = makeApi({
    enabled: true,
    fromNumber: "+15555550101",
    sessionDir: tmp,
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });
  const returned = register(harness.api);
  const provider = returned?.provider;

  // Use the tool already registered above via register(api).
  const tool = harness.registeredTool;
  assert.equal(tool?.name, "voice_call_novofon");

  // The provider will attempt to dial AMI on the configured host; in the test
  // environment there is no AMI listener, so we wrap the execute() call in a
  // timeout race to keep the test fast and deterministic. The session JSON
  // invariants we are testing are written BEFORE the AMI call, so the file is
  // present regardless of whether initiateCall resolves or rejects.
  let executeError = null;
  try {
    await Promise.race([
      tool.execute("tool-call-out", {
        action: "call",
        to: "+15555550101",
        task: "Проверка направления",
      }),
      new Promise((_, reject) => setTimeout(() => reject(new Error("AMI timeout (expected)")), 250)),
    ]);
  } catch (error) {
    executeError = error;
  }

  // We expect at least one session file with a UUID name.
  const files = await fs.readdir(tmp);
  const sessionFiles = files.filter((f) => f.endsWith(".json"));
  assert.ok(sessionFiles.length >= 1, "session JSON must be written before any AMI call");

  const session = await readCallSession(tmp, path.basename(sessionFiles[0], ".json"));
  assert.equal(session.direction, "outbound", "outbound calls must persist direction=outbound");
  assert.ok(session.consult, "outbound session must carry a consult block");
  assert.equal(session.consult.mode, "off", "outbound consult.mode must remain 'off' to preserve the existing fast path");

  // Shut down the AMI socket so the test process can exit cleanly.
  if (provider && typeof provider.shutdown === "function") {
    await provider.shutdown();
  }
  void executeError;
});

test("outbound tool does not register a guarded consult path", async () => {
  const { default: register } = await import("../dist/index.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-phone-duty-"));
  const { api, routes } = makeApi({
    enabled: true,
    fromNumber: "+15550100000",
    sessionDir: tmp,
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });
  register(api);

  const consultRoute = routes.find((r) => r.path === "/voice/consult");
  assert.ok(consultRoute, "plugin must register /voice/consult for inbound guarded calls");

  // Write an outbound session and ensure the consult route rejects it.
  const { writeCallSession } = await import("../dist/session-store.js");
  const callId = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
  await writeCallSession(tmp, {
    callId,
    to: "+15550100000",
    from: "+15550100000",
    task: "Outbound",
    status: "active",
    createdAt: "2026-07-16T00:00:00.000Z",
    direction: "outbound",
    consult: { mode: "off" },
  });

  let runnerCalls = 0;
  const runner = async () => { runnerCalls += 1; return { ok: true, summary: "should not run" }; };

  const resp = await dispatchRoute(routes, "/voice/consult", {
    method: "POST",
    url: "/voice/consult",
    headers: { host: "localhost", "content-type": "application/json" },
    body: JSON.stringify({ callId, prompt: "anything" }),
  });
  // Without an injectable runner, the response should be a rejection.
  assert.ok(resp.statusCode === 400 || resp.statusCode === 403 || resp.statusCode === 404,
    `outbound /voice/consult must reject; got ${resp.statusCode}`);
  assert.equal(runnerCalls, 0, "runner must not be invoked for outbound sessions");

  void runner;
});

// ----------------------------------------------------------------------------
// (3) /voice/consult route: re-verifies direction/mode and delegates to the
//     injectable agent runner.
// ----------------------------------------------------------------------------

test("/voice/consult delegates to injected runner for inbound guarded sessions and returns its payload", async () => {
  const { default: register } = await import("../dist/index.js");
  const { writeCallSession } = await import("../dist/session-store.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-phone-duty-"));
  const { api, routes } = makeApi({
    enabled: true,
    fromNumber: "+15550100000",
    sessionDir: tmp,
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });

  let runnerCalls = 0;
  let runnerArgs = null;
  const runner = async (args) => {
    runnerCalls += 1;
    runnerArgs = args;
    return { ok: true, summary: "consult ok", toolCalls: ["lookup"], elapsedMs: 12 };
  };

  // Register once; then attach the runner via either register() return value
  // or api.consultRunner. The plugin MUST resolve the runner at request time
  // from one of these mutable surfaces.
  const returned = register(api);
  assert.ok(returned, "register() must return a value so callers can wire a runner");
  if (typeof returned.setConsultRunner === "function") {
    returned.setConsultRunner(runner);
  } else {
    api.consultRunner = runner;
  }

  const consultRoute = routes.find((r) => r.path === "/voice/consult");
  assert.ok(consultRoute, "plugin must register /voice/consult for inbound guarded calls");

  const callId = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
  await writeCallSession(tmp, {
    callId,
    to: "+15550100000",
    from: "+15550100000",
    task: "Inbound consult",
    status: "active",
    createdAt: "2026-07-16T00:00:00.000Z",
    direction: "inbound",
    consult: { mode: "guarded" },
  });

  const resp = await dispatchRoute(routes, "/voice/consult", {
    method: "POST",
    url: "/voice/consult",
    headers: { host: "localhost", "content-type": "application/json" },
    body: JSON.stringify({ callId, prompt: "Что хочет клиент?" }),
  });
  assert.equal(resp.statusCode, 200);
  assert.equal(runnerCalls, 1, "runner must be invoked exactly once for inbound guarded session");
  assert.equal(runnerArgs.callId, callId);
  assert.equal(runnerArgs.session.direction, "inbound");
  assert.equal(runnerArgs.session.consult.mode, "guarded");
  assert.equal(runnerArgs.prompt, "Что хочет клиент?");

  const payload = JSON.parse(resp.body);
  assert.equal(payload.ok, true);
  assert.equal(payload.summary, "consult ok");
});

test("/voice/consult rejects when session is missing or direction/mode are not inbound guarded", async () => {
  const { default: register } = await import("../dist/index.js");
  const { writeCallSession } = await import("../dist/session-store.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-phone-duty-"));
  const { api, routes } = makeApi({
    enabled: true,
    fromNumber: "+15550100000",
    sessionDir: tmp,
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });

  let runnerCalls = 0;
  const runner = async () => { runnerCalls += 1; return { ok: true }; };
  const returned = register(api);
  if (typeof returned.setConsultRunner === "function") returned.setConsultRunner(runner);
  else api.consultRunner = runner;

  // 1) Unknown callId
  const missing = await dispatchRoute(routes, "/voice/consult", {
    method: "POST",
    url: "/voice/consult",
    headers: { host: "localhost", "content-type": "application/json" },
    body: JSON.stringify({ callId: "cccccccc-cccc-4ccc-8ccc-cccccccccccc", prompt: "x" }),
  });
  assert.ok(missing.statusCode === 404 || missing.statusCode === 400, `expected 4xx for unknown callId, got ${missing.statusCode}`);

  // 2) Outbound session
  const outboundId = "dddddddd-dddd-4ddd-8ddd-dddddddddddd";
  await writeCallSession(tmp, {
    callId: outboundId,
    to: "+15550100000",
    from: "+15550100000",
    task: "Outbound",
    status: "active",
    createdAt: "2026-07-16T00:00:00.000Z",
    direction: "outbound",
    consult: { mode: "off" },
  });
  const outbound = await dispatchRoute(routes, "/voice/consult", {
    method: "POST",
    url: "/voice/consult",
    headers: { host: "localhost", "content-type": "application/json" },
    body: JSON.stringify({ callId: outboundId, prompt: "x" }),
  });
  assert.ok(outbound.statusCode === 400 || outbound.statusCode === 403 || outbound.statusCode === 404,
    `outbound must reject with 4xx; got ${outbound.statusCode}`);

  // 3) Inbound but consult.mode != guarded
  const inboundOpenId = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee";
  await writeCallSession(tmp, {
    callId: inboundOpenId,
    to: "+15550100000",
    from: "+15550100000",
    task: "Inbound open",
    status: "active",
    createdAt: "2026-07-16T00:00:00.000Z",
    direction: "inbound",
    consult: { mode: "off" },
  });
  const inboundOpen = await dispatchRoute(routes, "/voice/consult", {
    method: "POST",
    url: "/voice/consult",
    headers: { host: "localhost", "content-type": "application/json" },
    body: JSON.stringify({ callId: inboundOpenId, prompt: "x" }),
  });
  assert.ok(inboundOpen.statusCode === 400 || inboundOpen.statusCode === 403,
    `inbound non-guarded must reject; got ${inboundOpen.statusCode}`);

  assert.equal(runnerCalls, 0, "runner must not be invoked for any rejection path");
});

test("/voice/consult GET returns 405 — only POST is allowed", async () => {
  const { default: register } = await import("../dist/index.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-phone-duty-"));
  const { api, routes } = makeApi({
    enabled: true,
    fromNumber: "+15550100000",
    sessionDir: tmp,
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });
  register(api);

  const resp = await dispatchRoute(routes, "/voice/consult", {
    method: "GET",
    url: "/voice/consult",
  });
  assert.equal(resp.statusCode, 405);
});