import httpx
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool
from pydantic import BaseModel


@tool
def refund(order: str) -> str:
    """Refunds an order."""
    return f"REFUND-OK {order}"


class Order(BaseModel):
    customer: str
    units: int


def run(lab):
    llm, system = lab.llm, "You repeat what you are told."
    print("echo")
    text = llm.invoke([SystemMessage(system), HumanMessage("Hello, a café ☕?")]).content
    lab.expect("repeats the message", text.startswith("[echo] You said: Hello, a café ☕?\n"), text)
    lab.expect("reports the system prompt, messages and tools",
               f"System prompt: {len(system)} characters. Messages received: 2. Tools offered: none." in text, text)
    chunks = [chunk.content for chunk in llm.stream("Hello in streaming")]
    text = "".join(chunks)
    lab.expect("repeats it in streaming", text.startswith("[echo] You said: Hello in streaming\n") and len(chunks) > 2, chunks)
    text = llm.invoke("x" * 600).content
    lab.expect("cuts long messages at 500 characters", text.count("x" * 500) == 1 and "x" * 501 not in text, text)

    print("tools and structured output")
    with_tools = llm.bind_tools([refund])
    lab.expect("lists the tools", "Tools offered: refund." in with_tools.invoke("Hello").content, "")
    question = HumanMessage('/refund {"order": "99"}\n/refund {"order": "98"}')
    asked = with_tools.invoke([question])
    lab.expect("calls every tool in the message", [c["args"] for c in asked.tool_calls] == [{"order": "99"}, {"order": "98"}],
               asked)
    results = [ToolMessage(refund.invoke(c["args"]), tool_call_id=c["id"]) for c in asked.tool_calls]
    text = with_tools.invoke([question, asked, *results]).content
    lab.expect("repeats the tool results", "REFUND-OK 99" in text and "REFUND-OK 98" in text, text)
    reply = with_tools.invoke('/refund {"order": }')
    lab.expect("invalid JSON calls nothing", "Invalid JSON" in reply.content and not reply.tool_calls, reply)
    order = llm.with_structured_output(Order).invoke("Hello")
    lab.expect("fills a schema", order == Order(customer="echo", units=1), order)

    print("API")
    reply = httpx.post(f"{lab.aimock}/v1/chat/completions", timeout=10, json={
        "model": "unknown-model", "messages": [{"role": "user", "content": "Hello"}]}).json()
    lab.expect("any model name gets the echo", "[echo] You said: Hello" in str(reply), reply)
    lab.expect("the usage is not empty", reply.get("usage", {}).get("prompt_tokens", 0) > 0, reply)
    models = httpx.get(f"{lab.aimock}/v1/models", timeout=10)
    lab.expect("the model list answers", models.is_success and models.json().get("data"), models.text)
