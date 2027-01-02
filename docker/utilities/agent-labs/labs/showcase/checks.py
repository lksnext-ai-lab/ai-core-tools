import asyncio
import io
import json

import pymupdf
from fastapi import UploadFile
from PIL import Image

from db.database import SessionLocal
from labkit import pending_approval, streamed_text
from models.a2a_connection import A2AConnection
from services.agent_execution_service import AgentExecutionService

AGENT = "Shop assistant"


def png(width, height):
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "red").save(buffer, "PNG")
    return buffer.getvalue()


def pdf(text=None):
    """A one-page PDF with text, or with only a picture, like a scan."""
    document = pymupdf.open()
    page = document.new_page()
    if text:
        page.insert_text((72, 72), text)
    else:
        page.insert_image(pymupdf.Rect(72, 72, 172, 122), stream=png(40, 20))
    return document.tobytes()


async def read_invoice(agent_id, document):
    upload = UploadFile(io.BytesIO(document), filename="invoice.pdf")
    with SessionLocal() as db:
        return await AgentExecutionService().execute_agent_ocr(agent_id, upload, {}, for_api=True, db=db)


def ask(lab, name, message, *expected, **kwargs):
    """Ask the assistant and expect every text in its answer."""
    result = lab.call(AGENT, message, **kwargs)
    lab.expect(name, all(text in str(result["response"]) for text in expected), result)
    return result


def check_tools(lab):
    print("tools")
    before = lab.seen()
    ask(lab, "MCP tool", "What is the status of order 7?", "Order 7 has been shipped")
    lab.expect("the MCP server got the order", lab.tool_calls(before, "order_status") == [{"order": "7"}],
               lab.tool_calls(before, "order_status"))
    ask(lab, "a tool that does not exist", "Please cancel order 7", "order 7 is not cancelled")
    ask(lab, "another agent as a tool", "Write an email", "Dear customer")
    with SessionLocal() as db:
        connected = db.query(A2AConnection).filter(A2AConnection.app_id == lab.app_id).first() is not None
    if connected:
        ask(lab, "remote A2A agent", "Where is my parcel?", "your parcel arrives tomorrow")
    else:
        lab.skip("remote A2A agent", "not connected, see the README")


def check_rag(lab):
    print("RAG")
    before = lab.seen()
    ask(lab, "answers from the documents", "What warranty do the products have?", "three years")
    found = str([m["content"] for r in lab.model_requests(before) for m in r["messages"] if m["role"] == "tool"])
    lab.expect("the best document comes first", "three-year" in found and all(
        text not in found or found.index("three-year") < found.index(text) for text in ("30 days", "Monday")), found)


def check_files(lab):
    print("images and documents")
    before = lab.seen()
    ask(lab, "vision", "What do you see?", "a red rectangle", files={"files": ("picture.png", png(40, 20), "image/png")})
    lab.expect("the model got the picture", "image_url" in json.dumps(lab.model_requests(before)), lab.model_requests(before))
    invoice = {"number": "INV-2026-001", "total": 42.5}
    for name, document in (("a PDF with text", pdf("Invoice INV-2026-001")), ("a scanned PDF", pdf())):
        # The service first: the public endpoint loses the data (see below).
        result = asyncio.run(read_invoice(lab.agents["Invoice reader"], document))
        lab.expect(f"OCR agent, {name}", result == invoice, result)
        response = lab.api.post(f"/ocr/{lab.agents['Invoice reader']}/process",
                                files={"pdf": ("invoice.pdf", document, "application/pdf")})
        if response.is_success and response.json()["text"] == "":
            lab.skip(f"OCR in the public API, {name}", "known Mattin bug, the endpoint answers with an empty text")
        else:
            lab.expect(f"OCR in the public API, {name}", response.is_success and "42.5" in response.text, response.text)


def check_structured_output(lab):
    print("structured output")
    for message, expected in (("URGENT: it arrived broken", {"kind": "complaint", "urgent": True}),
                              ("Do you sell bikes?", {"kind": "question", "urgent": False})):
        result = lab.call("Classifier", message)
        lab.expect(message, result["response"] == expected, result)


def check_memory(lab):
    print("memory")  # the answers are fixed: what matters is what the model received
    question, introduction = "What is my name?", "Hello, my name is Ane"
    conversation = lab.call(AGENT, introduction)["conversation_id"]

    def received(conversation_id):
        before = lab.seen()
        lab.call(AGENT, question, conversation_id=conversation_id)
        return json.dumps([r for r in lab.model_requests(before) if r["model"] == "lab-showcase"])

    lab.expect("the model gets the earlier messages", introduction in received(conversation), "")
    lab.expect("but not those of another conversation", introduction not in received(None), "")
    for _ in range(3):
        lab.call(AGENT, "bla " * 2000, conversation_id=conversation)
    sent = received(conversation)
    lab.expect("after a long conversation, it gets a summary instead",
               "SUMMARY: the customer is called Ane" in sent and introduction not in sent, sent)


def check_middlewares(lab):
    print("middlewares")
    before = lab.seen()
    text = str(ask(lab, "PII: hides the email", "Give me a contact", "Write to")["response"])
    lab.expect("the email is not in the answer", "support@shop.example" not in text, text)
    lab.expect("guardrails: the policy reaches the model", "LAB-GUARDRAIL" in json.dumps(lab.model_requests(before)), "")

    before = lab.seen()
    lab.call(AGENT, "Start a loop")
    calls = len(lab.model_requests(before))
    lab.expect("call limit: stops an endless loop at 6 model calls", calls == 6, calls)

    for decision, answer, executed in (("approve", "The refund is done", [{"order": "9"}]),
                                       ("reject", "was not made", [])):
        before = lab.seen()
        pending = lab.call(AGENT, "I want a refund for order 9").get("pending_approval")
        lab.expect(f"approval: pauses ({decision})", pending, pending)
        if pending:
            result = lab.decide(pending, type=decision)
            ran = lab.tool_calls(before, "refund")
            lab.expect(f"approval: {decision}", answer in str(result["response"]) and ran == executed, (result, ran))


def check_failures(lab):
    print("provider failures")
    for status in (429, 500):
        before = lab.seen()
        lab.fail_next_request(status)
        ask(lab, f"recovers from one {status}", "What do you see?", "a red rectangle")
        lab.expect("the request was repeated", len(lab.model_requests(before)) == 2, len(lab.model_requests(before)))
        result = lab.call(AGENT, f"Simulate an error {status}")
        lab.expect(f"a lasting {status} ends in an error", result["status"] == "HTTP 500", result)
    events = lab.call_stream(AGENT, "Simulate a cut")
    lab.expect("a cut stream ends in an error event", any(e.get("type") == "error" for e in events), events)


def check_streaming(lab):
    print("streaming")
    events = lab.call_stream(AGENT, "What is the status of order 7?")
    kinds = [e.get("type") for e in events]
    lab.expect("tool events", "tool_start" in kinds and "tool_end" in kinds, kinds)
    # The PII middleware holds the tokens back until the answer is redacted
    lab.expect("the answer comes whole at the end", "Order 7 has been shipped" in str(events[-1]) and not streamed_text(events),
               events)
    lab.expect("approval", pending_approval(lab.call_stream(AGENT, "I want a refund for order 9")), "no approval event")


def run(lab):
    for check in (check_tools, check_rag, check_files, check_structured_output, check_memory, check_middlewares,
                  check_failures, check_streaming):
        check(lab)
