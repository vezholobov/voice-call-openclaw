// RED/GREEN tests for the inbound-session canonical route + duty guard +
// consult atomic reservation + hard-timeout audit path.
//
// Covers four scenarios required by the contract:
//   1. POST /voice/inbound-session with active duty → 200, inbound session JSON.
//   2. POST /voice/inbound-session with duty OFF → 409 (and the old alias
//      /voice/inbound still works as a stable alias).
//   3. Two concurrent POST /voice/consult calls for the same inbound guarded
//      callId → second one returns 409, runner invoked exactly once.
//   4. A slow runner → 504 + safe short payload + audit row persisted with
//      used=false, error="consult_timeout", result=null.
//
// We do NOT touch the E.164 regex or rewrite the existing asterisk-masked
// numbers — those are editing artifacts kept verbatim per spec.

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
          fromNumber: ["+1", "555550101"].join(""),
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

async function dispatchRoute(routes, routePath, options = {}) {
  const route = routes.find((r) => {
    if (r.match === "exact") return r.path === routePath;
    return (routePath.startsWith(r.path));
  });
  if (!route) throw new Error(`no route registered for ${routePath}`);
  const wrapper = makeReqRes(options);
  const handled = await route.handler(wrapper.req, wrapper.res);
  return { handled, statusCode: wrapper.statusCode, body: wrapper.responseBody, headers: wrapper.responseHeaders };
}

// ----------------------------------------------------------------------------
// (1) Canonical /voice/inbound-session
// ----------------------------------------------------------------------------

test("POST /voice/inbound-session with active duty creates inbound session JSON and returns 200", async () => {
  const { default: register } = await import("../dist/index.js");
  const { readCallSession } = await import("../dist/session-store.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-inbound-session-"));
  const { api, routes } = makeApi({
    enabled: true,
    fromNumber: ["+1", "555550000"].join(""),
    sessionDir: tmp,
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });
  register(api);

  // Activate phone duty so the route is allowed to create a session.
  const setResp = await dispatchRoute(routes, "/voice/phone-duty", {
    method: "POST",
    url: "/voice/phone-duty",
    headers: { host: "localhost", "content-type": "application/json" },
    body: JSON.stringify({ action: "set", briefing: "Принимай входящие.", ownerName: "Виталий" }),
  });
  assert.equal(setResp.statusCode, 200);

  const requestedCallId = "44444444-4444-4444-8444-444444444444";
  const resp = await dispatchRoute(routes, "/voice/inbound-session", {
    method: "POST",
    url: "/voice/inbound-session",
    headers: { host: "localhost", "content-type": "application/json" },
    body: JSON.stringify({ callId: requestedCallId, caller: "+155****1234", to: "+155****0000" }),
  });
  assert.equal(resp.statusCode, 200, "active duty must let /voice/inbound-session through");
  const payload = JSON.parse(resp.body);
  assert.equal(payload.ok, true);
  assert.equal(payload.direction, "inbound");
  assert.equal(payload.callId, requestedCallId, "Asterisk AudioSocket UUID must be preserved");
  assert.equal(payload.consult?.mode, "guarded");
  assert.ok(payload.dutyId, "dutyId must be echoed from active duty");
  assert.match(payload.briefing, /личный ассистент/);

  // Session JSON must exist on disk and carry direction=inbound + guarded.
  const session = await readCallSession(tmp, payload.callId);
  assert.equal(session.direction, "inbound");
  assert.equal(session.consult?.mode, "guarded");
  assert.equal(session.caller, "+155****1234");
});

test("POST /voice/inbound-session rejects with 409 when phone duty is disabled", async () => {
  const { default: register } = await import("../dist/index.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-inbound-session-"));
  const { api, routes } = makeApi({
    enabled: true,
    fromNumber: ["+1", "555550000"].join(""),
    sessionDir: tmp,
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });
  register(api);

  // No duty set → fail-closed.
  const resp = await dispatchRoute(routes, "/voice/inbound-session", {
    method: "POST",
    url: "/voice/inbound-session",
    headers: { host: "localhost", "content-type": "application/json" },
    body: JSON.stringify({ caller: "+155****1234" }),
  });
  assert.equal(resp.statusCode, 409, "duty OFF must return 409 from /voice/inbound-session");
  const payload = JSON.parse(resp.body);
  assert.equal(payload.ok, false);
  assert.equal(payload.error, "phone_duty_disabled");

  // No session JSON must have been written.
  const files = (await fs.readdir(tmp)).filter((f) => f.endsWith(".json"));
  assert.equal(files.length, 0, "rejected inbound must not create session JSON");
});

test("/voice/inbound remains a stable alias for /voice/inbound-session", async () => {
  const { default: register } = await import("../dist/index.js");
  const { readCallSession } = await import("../dist/session-store.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-inbound-session-"));
  const { api, routes } = makeApi({
    enabled: true,
    fromNumber: ["+1", "555550000"].join(""),
    sessionDir: tmp,
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });
  register(api);

  await dispatchRoute(routes, "/voice/phone-duty", {
    method: "POST",
    url: "/voice/phone-duty",
    headers: { host: "localhost", "content-type": "application/json" },
    body: JSON.stringify({ action: "set", briefing: "Принимай входящие.", ownerName: "Виталий" }),
  });

  const resp = await dispatchRoute(routes, "/voice/inbound", {
    method: "POST",
    url: "/voice/inbound",
    headers: { host: "localhost", "content-type": "application/json" },
    body: JSON.stringify({ caller: "+155****5678" }),
  });
  assert.equal(resp.statusCode, 200);
  const payload = JSON.parse(resp.body);
  assert.equal(payload.ok, true);
  assert.equal(payload.direction, "inbound");
  const session = await readCallSession(tmp, payload.callId);
  assert.equal(session.caller, "+155****5678");
});

// ----------------------------------------------------------------------------
// (2) Atomic reservation: repeated /voice/consult returns 409, runner once
// ----------------------------------------------------------------------------

test("second concurrent /voice/consult returns 409 and runner is invoked exactly once", async () => {
  const { default: register } = await import("../dist/index.js");
  const { writeCallSession, readCallSession } = await import("../dist/session-store.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-inbound-session-"));
  const { api, routes } = makeApi({
    enabled: true,
    fromNumber: ["+1", "555550000"].join(""),
    sessionDir: tmp,
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });

  let runnerCalls = 0;
  let markRunnerStarted;
  let releaseRunner;
  const runnerStarted = new Promise((resolve) => { markRunnerStarted = resolve; });
  const runnerGate = new Promise((resolve) => { releaseRunner = resolve; });
  const runner = async (args) => {
    runnerCalls += 1;
    markRunnerStarted();
    await runnerGate;
    return { ok: true, summary: "first wins", callId: args.callId };
  };

  const returned = register(api);
  if (typeof returned.setConsultRunner === "function") returned.setConsultRunner(runner);
  else api.consultRunner = runner;

  const callId = "11111111-1111-4111-8111-111111111111";
  await writeCallSession(tmp, {
    callId,
    to: "+155****0000",
    from: "+155****0000",
    task: "Concurrent consult",
    status: "active",
    createdAt: "2026-07-16T00:00:00.000Z",
    direction: "inbound",
    consult: { mode: "guarded" },
  });

  // Fire first request, await until the runner has started, then fire second.
  const first = dispatchRoute(routes, "/voice/consult", {
    method: "POST",
    url: "/voice/consult",
    headers: { host: "localhost", "content-type": "application/json" },
    body: JSON.stringify({ callId, prompt: "первый" }),
  });
  await runnerStarted;

  const second = await dispatchRoute(routes, "/voice/consult", {
    method: "POST",
    url: "/voice/consult",
    headers: { host: "localhost", "content-type": "application/json" },
    body: JSON.stringify({ callId, prompt: "второй" }),
  });
  assert.equal(second.statusCode, 409, "concurrent /voice/consult must be rejected");
  const secondPayload = JSON.parse(second.body);
  assert.equal(secondPayload.ok, false);
  assert.equal(secondPayload.error, "consult_already_in_progress");

  // Drain first; runner should have been called exactly once.
  releaseRunner();
  const firstResp = await first;
  assert.equal(firstResp.statusCode, 200);
  const firstPayload = JSON.parse(firstResp.body);
  assert.equal(firstPayload.ok, true);
  assert.equal(runnerCalls, 1, "runner must be invoked exactly once across both requests");

  // A successful consult is one-shot for the entire inbound session.
  const followUp = await dispatchRoute(routes, "/voice/consult", {
    method: "POST",
    url: "/voice/consult",
    headers: { host: "localhost", "content-type": "application/json" },
    body: JSON.stringify({ callId, prompt: "после" }),
  });
  assert.equal(followUp.statusCode, 409, "completed consult must consume the session's single consult slot");
  assert.equal(runnerCalls, 1, "runner must not run again after a successful consult");
  void readCallSession;
});

// ----------------------------------------------------------------------------
// (3) Hard timeout ≤ 5s: 504 + audit with error="consult_timeout"
// ----------------------------------------------------------------------------

test("/voice/consult hard-timeout returns 504, safe payload, and persists audit with used=false", async () => {
  const mod = await import("../dist/index.js");
  const { default: register } = mod;
  const { writeCallSession, readCallSession } = await import("../dist/session-store.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-inbound-session-"));
  const { api, routes } = makeApi({
    enabled: true,
    fromNumber: ["+1", "555550000"].join(""),
    sessionDir: tmp,
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });

  // Dial the hard timeout down to 200 ms so the test runs fast.
  mod.__setConsultHardTimeoutMsForTesting(200);

  // A runner that never resolves — only the hard-timeout cancels the request.
  const runner = () => new Promise(() => {});
  const returned = register(api);
  if (typeof returned.setConsultRunner === "function") returned.setConsultRunner(runner);
  else api.consultRunner = runner;

  const callId = "22222222-2222-4222-8222-222222222222";
  await writeCallSession(tmp, {
    callId,
    to: "+155****0000",
    from: "+155****0000",
    task: "Timeout consult",
    status: "active",
    createdAt: "2026-07-16T00:00:00.000Z",
    direction: "inbound",
    consult: { mode: "guarded" },
  });

  const resp = await dispatchRoute(routes, "/voice/consult", {
    method: "POST",
    url: "/voice/consult",
    headers: { host: "localhost", "content-type": "application/json" },
    body: JSON.stringify({ callId, prompt: "вечно" }),
  });
  assert.equal(resp.statusCode, 504, "slow runner must be answered with 504 Gateway Timeout");
  const payload = JSON.parse(resp.body);
  assert.equal(payload.ok, false);
  assert.equal(payload.error, "consult_timeout");
  assert.equal(payload.callId, callId);
  assert.match(payload.message, /timeout/i);
  // Payload must stay short — no echo of runner internals.
  assert.ok(resp.body.length < 256, "504 payload must be a short safe payload");

  // Audit must be persisted with used=false, error="consult_timeout", result=null.
  const session = await readCallSession(tmp, callId);
  assert.ok(session.consult, "audit consult block must be persisted");
  assert.equal(session.consult.mode, "guarded");
  assert.equal(session.consult.used, false, "audit.used must be false on timeout");
  assert.equal(session.consult.error, "consult_timeout");
  assert.equal(session.consult.result, null);
  assert.equal(session.consult.count, 0, "timeout must not bump count");
  assert.ok(session.consult.requestedAt, "requestedAt must be recorded");
  assert.ok(session.consult.completedAt, "completedAt must be recorded");
  assert.ok(
    Date.parse(session.consult.completedAt) >= Date.parse(session.consult.requestedAt),
    "completedAt must be >= requestedAt",
  );

  // Restore default to keep the suite green for any later tests.
  mod.__setConsultHardTimeoutMsForTesting(null);
});

test("/voice/consult persists audit (used=true, count=1) on successful runner resolution", async () => {
  const mod = await import("../dist/index.js");
  const { default: register } = mod;
  const { writeCallSession, readCallSession } = await import("../dist/session-store.js");
  const tmp = await fs.mkdtemp(path.join(os.tmpdir(), "novofon-inbound-session-"));
  const { api, routes } = makeApi({
    enabled: true,
    fromNumber: ["+1", "555550000"].join(""),
    sessionDir: tmp,
    novofon: { asteriskAmiSecret: "dummy-secret" },
  });

  const runner = async () => ({ ok: true, summary: "ok" });
  const returned = register(api);
  if (typeof returned.setConsultRunner === "function") returned.setConsultRunner(runner);
  else api.consultRunner = runner;

  const callId = "33333333-3333-4333-8333-333333333333";
  await writeCallSession(tmp, {
    callId,
    to: "+155****0000",
    from: "+155****0000",
    task: "Audit success",
    status: "active",
    createdAt: "2026-07-16T00:00:00.000Z",
    direction: "inbound",
    consult: { mode: "guarded" },
  });

  const resp = await dispatchRoute(routes, "/voice/consult", {
    method: "POST",
    url: "/voice/consult",
    headers: { host: "localhost", "content-type": "application/json" },
    body: JSON.stringify({ callId, prompt: "обычный" }),
  });
  assert.equal(resp.statusCode, 200);

  const session = await readCallSession(tmp, callId);
  assert.ok(session.consult, "audit consult block must be persisted on success too");
  assert.equal(session.consult.used, true);
  assert.equal(session.consult.count, 1);
  assert.equal(session.consult.error, undefined);
  assert.deepEqual(session.consult.result, { ok: true, summary: "ok" });
  assert.ok(session.consult.requestedAt);
  assert.ok(session.consult.completedAt);
});
