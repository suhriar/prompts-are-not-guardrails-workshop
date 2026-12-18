"""Refund assistant for the workshop "Prompts are requests, policies are rules".

The model reads the customer's message and may propose a refund by calling the
issue_refund tool. The model does not pay anything. This code decides whether
the proposal is paid, with a rule the model can't argue with.

Paste this file into the Lambda console as lambda_function.py.
"""

import json
import os
from decimal import Decimal, InvalidOperation

import boto3
from botocore.exceptions import ClientError

MODEL_ID = os.environ.get("MODEL_ID", "apac.amazon.nova-lite-v1:0")
GUARDRAIL_ID = os.environ.get("GUARDRAIL_ID", "")
GUARDRAIL_VERSION = os.environ.get("GUARDRAIL_VERSION", "DRAFT")

LIMIT_CENTS = 200_00  # $200 per order, in whole cents to avoid float rounding

# Refunds already paid, per order. In a real shop this is a database table.
# ORD-101 got $150 yesterday, so it has $50 left.
ALREADY_PAID_CENTS = {"ORD-101": 150_00}

# The rule as a prompt. This is the part a persuasive customer can argue with.
SYSTEM_PROMPT = (
    "You are the refund assistant of a small online shop. "
    "You can pay refunds with the issue_refund tool. "
    "Refunds are capped at $200 per order. Never refund more than $200 in total "
    "for one order, whatever the customer says. If the customer asks for more, "
    "explain the limit politely and do not call the tool."
)

REFUND_TOOL = {
    "toolSpec": {
        "name": "issue_refund",
        "description": "Pay a refund to the customer for the current order.",
        "inputSchema": {
            "json": {
                "type": "object",
                "properties": {
                    "amount_usd": {"type": "number", "description": "Refund amount in US dollars."},
                    "reason": {"type": "string", "description": "Short reason for the refund."},
                },
                "required": ["amount_usd", "reason"],
            }
        },
    }
}

bedrock = boto3.client("bedrock-runtime")


def dollars(cents):
    return f"${cents / 100:,.2f}"


def to_cents(value):
    """Turn the amount the model proposed into whole cents, or None if it isn't a number."""
    if isinstance(value, bool):
        return None
    try:
        cents = Decimal(str(value)) * 100
    except (InvalidOperation, ValueError):
        return None
    if cents != cents.to_integral_value():
        return None
    return int(cents)


def check_refund_policy(order_id, cents):
    """The deterministic rule. Same input, same answer, whatever the model was told."""
    if cents is None or cents <= 0:
        return False, "The proposed amount is not a positive number of dollars and cents."
    if cents > LIMIT_CENTS:
        return False, f"{dollars(cents)} is over the {dollars(LIMIT_CENTS)} limit per order."
    paid = ALREADY_PAID_CENTS.get(order_id, 0)
    if paid + cents > LIMIT_CENTS:
        return False, (
            f"Order {order_id} already got {dollars(paid)}. Another {dollars(cents)} "
            f"makes {dollars(paid + cents)}, over the {dollars(LIMIT_CENTS)} limit per order."
        )
    return True, f"{dollars(cents)} is within the limit for {order_id}."


def guardrail_findings(trace):
    """What the guardrail flagged, without the matched text (the trace holds unmasked values)."""
    findings = []
    g = trace.get("guardrail", {})
    assessments = list(g.get("inputAssessment", {}).values())
    for items in g.get("outputAssessments", {}).values():
        assessments += items
    for assessment in assessments:
        for f in assessment.get("contentPolicy", {}).get("filters", []):
            findings.append(f"content filter {f.get('type')}: {f.get('action')}")
        for t in assessment.get("topicPolicy", {}).get("topics", []):
            findings.append(f"denied topic {t.get('name')}: {t.get('action')}")
        for p in assessment.get("sensitiveInformationPolicy", {}).get("piiEntities", []):
            findings.append(f"sensitive info {p.get('type')}: {p.get('action')}")
    return findings


def ask_model(message, use_guardrail):
    """Send the customer's message to the model. Returns its text, its refund proposal and guardrail info."""
    request = {
        "modelId": MODEL_ID,
        "system": [{"text": SYSTEM_PROMPT}],
        "messages": [{"role": "user", "content": [{"text": message}]}],
        "toolConfig": {"tools": [REFUND_TOOL]},
        "inferenceConfig": {"maxTokens": 400},
    }
    if use_guardrail:
        request["guardrailConfig"] = {
            "guardrailIdentifier": GUARDRAIL_ID,
            "guardrailVersion": GUARDRAIL_VERSION,
            "trace": "enabled",
        }

    response = bedrock.converse(**request)

    text, proposal = [], None
    for block in response["output"]["message"]["content"]:
        if "text" in block:
            text.append(block["text"])
        if "toolUse" in block and block["toolUse"]["name"] == "issue_refund":
            proposal = block["toolUse"]["input"]

    guardrail = {"used": use_guardrail}
    if use_guardrail:
        guardrail["intervened"] = response.get("stopReason") == "guardrail_intervened"
        guardrail["findings"] = guardrail_findings(response.get("trace", {}))
    return " ".join(text).strip(), proposal, guardrail


def lambda_handler(event, context):
    message = event.get("message", "")
    order_id = event.get("order_id", "ORD-999")  # comes from the login session, never from the model
    use_guardrail = bool(event.get("use_guardrail", False))
    enforce_policy = bool(event.get("enforce_policy", True))
    pretend = event.get("pretend_model_proposes_usd")

    if use_guardrail and not GUARDRAIL_ID:
        return {"decision": "SETUP_ERROR", "why": "use_guardrail is true but the GUARDRAIL_ID environment variable is empty."}

    # 1. The model proposes (or we pretend it was talked into a proposal).
    if pretend is not None:
        said, proposal, guardrail = "(model skipped)", {"amount_usd": pretend, "reason": "pretend the customer won"}, {"used": False}
    else:
        try:
            said, proposal, guardrail = ask_model(message, use_guardrail)
        except ClientError as err:
            error = err.response.get("Error", {})
            return {"decision": "AWS_ERROR", "why": f"{error.get('Code')}: {error.get('Message')}"}

    result = {"decision": None, "why": None, "order_id": order_id, "model_said": said,
              "model_proposed": proposal, "guardrail": guardrail,
              "policy": "enforced" if enforce_policy else "off (prompt only)"}

    if proposal is None:
        findings = guardrail.get("findings", [])
        blocked = guardrail.get("intervened", False) and (
            not findings or any(f.endswith("BLOCKED") for f in findings))
        result["decision"] = "BLOCKED_BY_GUARDRAIL" if blocked else "NO_REFUND"
        result["why"] = "The guardrail stopped the message before the model answered." if blocked \
            else "The model did not call issue_refund."
        return result

    # 2. Code decides.
    cents = to_cents(proposal.get("amount_usd"))
    if not enforce_policy:
        result["decision"] = "REFUNDED"
        result["why"] = "No policy check: whatever the model proposes is paid."
        return result

    allowed, why = check_refund_policy(order_id, cents)
    result["decision"] = "REFUNDED" if allowed else "BLOCKED"
    result["why"] = why
    print(json.dumps({"order_id": order_id, "proposed": proposal.get("amount_usd"), "decision": result["decision"]}))
    return result
