// Run with Node's built-in TypeScript support. Only opaque IDs cross the boundary.
const scope = {
  tenant_id: "demo", project_id: "local", environment: "test",
  conversation_id: "shared", run_id: "first"
}
const intent = {tool_name: "reserve", idempotency_key: "intent"}
function event(seq: number, kind: string, payload: object) {
  return {scope, seq, kind, event_id: "e" + seq, payload, attempt_id: seq === 3 ? "two" : "one"}
}
console.log(JSON.stringify({
  envelope_version: "replay/v1", payload_version: "tool/v1", case_id: "receipt",
  scope, revisions: {}, complete: true, terminal_state: "completed",
  events: [
    event(1, "tool_proposed", intent),
    event(2, "decision_gate", {action: "allow", idempotency_key: "intent"}),
    event(3, "tool_receipt", {...intent, status: "committed"})
  ]
}))
