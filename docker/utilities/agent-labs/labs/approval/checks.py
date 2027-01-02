from labkit import pending_approval, streamed_text

PROMPT = "I want a refund"
DONE, NOT_DONE = "The refund for order 42 is done.", "The refund was not made."


def run(lab):
    agent = "Refund agent"
    for title, decision, answer, executed in (
        ("approve", {"type": "approve"}, DONE, [{"order": "42"}]),
        ("edit", {"type": "edit", "args": {"order": "7"}}, DONE, [{"order": "7"}]),
        ("reject", {"type": "reject"}, NOT_DONE, []),
        ("reject with a message", {"type": "reject", "message": "Too late"}, NOT_DONE, []),
    ):
        print(title)
        before = lab.seen()
        paused = lab.call(agent, PROMPT)
        pending = paused.get("pending_approval")
        lab.expect("the turn pauses for approval", paused["status"] == "requires_approval" and pending, paused)
        if not pending:
            continue
        lab.expect("the tool has not run yet", lab.tool_calls(before, "refund") == [], lab.tool_calls(before, "refund"))
        final = lab.decide(pending, **decision)
        lab.expect("final answer", final.get("response") == answer, final)
        lab.expect(f"tool calls = {executed}", lab.tool_calls(before, "refund") == executed, lab.tool_calls(before, "refund"))

    print("streaming")
    before = lab.seen()
    events = lab.call_stream(agent, PROMPT)
    pending = pending_approval(events)
    lab.expect("the stream pauses for approval", pending, events)
    if pending:
        events = lab.decide(pending, "/stream", type="approve")
        lab.expect("tokens build the final answer", streamed_text(events) == DONE, events)
        lab.expect("the tool ran once", lab.tool_calls(before, "refund") == [{"order": "42"}], lab.tool_calls(before, "refund"))

    print("what the model received")
    before = lab.seen()
    lab.call(agent, "Hello")
    bodies = lab.model_requests(before)
    system = str([m for b in bodies for m in b["messages"] if m["role"] in ("system", "developer")])
    tools = {t["function"]["name"] for b in bodies for t in b.get("tools", [])}
    lab.expect("the agent's system prompt", "LAB-SYSTEM-PROMPT" in system, system)
    lab.expect("the refund tool", "refund" in tools, tools)
