# AMI reply-vs-event parser notes

Asterisk Manager Interface ships line-oriented frames separated by
`\r\n\r\n`. A frame for an `Action` we issued looks like:

```text
Response: Success
ActionID: novofon-...
Message: Originate successfully queued
```

A frame for a passive event looks like:

```text
Event: Newchannel
Privilege: call,all
Channel: PJSIP/...
...
```

The first marker for a reply is `Response:`, not `Event:`. A parser
that mistakes a reply frame for an event keeps waiting for a follow-up
frame that never comes. Symptom: the call tool writes the session JSON
with `status=queued` and never advances to `initiated`, and the user's
tool reports `blocked_tool_call` indefinitely.

## Correct rule (in code)

```ts
const isReply = Object.prototype.hasOwnProperty.call(fields, "response");
if (isReply) {
  const actionId = fields.actionid;
  this.pendingActions.get(actionId)?.(fields);
}
```

## Regression test

`plugin/test/novofon-plugin.test.mjs` ships a fake AMI TCP server that
emits both `Response: Success` and `Event: Newchannel` and asserts that
the Originate action resolves. The full `success/failure/error/Pong`
behaviour is covered as well.
