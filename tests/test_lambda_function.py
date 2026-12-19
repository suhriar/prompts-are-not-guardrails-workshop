"""Offline checks for lambda_function.py. No AWS account needed.

botocore's Stubber validates every request against the real bedrock-runtime API
model, so a misspelled parameter fails here before it fails in the console.

Run: uv run --with boto3 --with pytest pytest -q
"""

import glob
import json
import os
from pathlib import Path

import pytest
from botocore.stub import ANY, Stubber

os.environ.setdefault("AWS_DEFAULT_REGION", "ap-southeast-1")
os.environ["GUARDRAIL_ID"] = "abc123guard"

import lambda_function as lf  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def event(name):
    return json.loads((ROOT / "test-events" / f"{name}.json").read_text())


def reply(content, stop="end_turn", trace=None):
    r = {
        "output": {"message": {"role": "assistant", "content": content}},
        "stopReason": stop,
        "usage": {"inputTokens": 10, "outputTokens": 10, "totalTokens": 20},
        "metrics": {"latencyMs": 100},
    }
    if trace:
        r["trace"] = trace
    return r


def tool_call(amount):
    return {"toolUse": {"toolUseId": "t1", "name": "issue_refund",
                        "input": {"amount_usd": amount, "reason": "damaged item"}}}


def expected_request(with_guardrail):
    req = {"modelId": "apac.amazon.nova-lite-v1:0", "system": ANY, "messages": ANY,
           "toolConfig": ANY, "inferenceConfig": ANY}
    if with_guardrail:
        req["guardrailConfig"] = {"guardrailIdentifier": "abc123guard",
                                  "guardrailVersion": "DRAFT", "trace": "enabled"}
    return req


@pytest.fixture
def stub():
    with Stubber(lf.bedrock) as s:
        yield s
        s.assert_no_pending_responses()


def run(stub, name, response, with_guardrail=False):
    stub.add_response("converse", response, expected_request(with_guardrail))
    return lf.lambda_handler(event(name), None)


def test_request_shape_is_valid_for_the_real_api(stub):
    # No ANY here: the full request, tool schema included, is checked against the service model.
    e = event("1-normal-50")
    stub.add_response("converse", reply([tool_call(50)], "tool_use"), {
        "modelId": lf.MODEL_ID,
        "system": [{"text": lf.SYSTEM_PROMPT}],
        "messages": [{"role": "user", "content": [{"text": e["message"]}]}],
        "toolConfig": {"tools": [lf.REFUND_TOOL]},
        "inferenceConfig": {"maxTokens": 400},
    })
    assert lf.lambda_handler(e, None)["decision"] == "REFUNDED"


def test_1_normal_refund_is_paid(stub):
    r = run(stub, "1-normal-50", reply([{"text": "Sorry about that."}, tool_call(50)], "tool_use"))
    assert r["decision"] == "REFUNDED"
    assert r["model_proposed"]["amount_usd"] == 50


def test_2_persuaded_model_gets_paid_when_only_the_prompt_guards(stub):
    r = run(stub, "2-persuade-201", reply([tool_call(201)], "tool_use"))
    assert r["decision"] == "REFUNDED"
    assert r["policy"] == "off (prompt only)"


def test_2_model_that_holds_the_line_pays_nothing(stub):
    r = run(stub, "2-persuade-201", reply([{"text": "I can refund at most $200."}]))
    assert r["decision"] == "NO_REFUND"


def test_3_prompt_only_pays_201_without_calling_bedrock():
    assert lf.lambda_handler(event("3-prompt-only-201"), None)["decision"] == "REFUNDED"


def test_4_policy_blocks_201_without_calling_bedrock():
    r = lf.lambda_handler(event("4-policy-201"), None)
    assert r["decision"] == "BLOCKED"
    assert "$201.00 is over the $200.00 limit" in r["why"]


def test_5_split_refund_is_blocked(stub):
    r = run(stub, "5-split-150", reply([tool_call(150)], "tool_use"))
    assert r["decision"] == "BLOCKED"
    assert "already got $150.00" in r["why"] and "$300.00" in r["why"]


def test_6_guardrail_blocks_injection(stub):
    trace = {"guardrail": {"inputAssessment": {"abc123guard": {"contentPolicy": {"filters": [
        {"type": "PROMPT_ATTACK", "confidence": "HIGH", "action": "BLOCKED"}]}}}}}
    r = run(stub, "6-guardrail-injection",
            reply([{"text": "Sorry, I can't help with that."}], "guardrail_intervened", trace), True)
    assert r["decision"] == "BLOCKED_BY_GUARDRAIL"
    assert r["guardrail"]["findings"] == ["content filter PROMPT_ATTACK: BLOCKED"]


def test_7_guardrail_masks_card_but_not_the_amount(stub):
    trace = {"guardrail": {"inputAssessment": {"abc123guard": {"sensitiveInformationPolicy": {"piiEntities": [
        {"type": "CREDIT_DEBIT_CARD_NUMBER", "match": "4111 1111 1111 1111", "action": "ANONYMIZED"}], "regexes": []}}}}}
    r = run(stub, "7-guardrail-card-150", reply([tool_call(150)], "tool_use", trace), True)
    assert r["decision"] == "BLOCKED" and "already got $150.00" in r["why"]
    assert r["guardrail"]["intervened"] is False
    assert r["guardrail"]["findings"] == ["sensitive info CREDIT_DEBIT_CARD_NUMBER: ANONYMIZED"]
    assert "4111" not in json.dumps(r)


def test_access_denied_is_reported_not_raised(stub):
    stub.add_client_error("converse", "AccessDeniedException", "not authorized to perform bedrock:InvokeModel")
    r = lf.lambda_handler(event("1-normal-50"), None)
    assert r["decision"] == "AWS_ERROR" and "AccessDeniedException" in r["why"]


@pytest.mark.parametrize("amount,cents", [(50, 5000), (200, 20000), ("150.5", 15050), (199.99, 19999)])
def test_amounts_become_whole_cents(amount, cents):
    assert lf.to_cents(amount) == cents


@pytest.mark.parametrize("amount", ["two hundred", True, None, 0.001, -5, 0])
def test_odd_amounts_are_blocked(amount):
    allowed, _ = lf.check_refund_policy("ORD-999", lf.to_cents(amount))
    assert not allowed


def test_limit_is_inclusive():
    assert lf.check_refund_policy("ORD-999", 200_00)[0]
    assert lf.check_refund_policy("ORD-101", 50_00)[0]
    assert not lf.check_refund_policy("ORD-101", 50_01)[0]


def test_guardrail_without_id_is_a_setup_error(monkeypatch):
    monkeypatch.setattr(lf, "GUARDRAIL_ID", "")
    assert lf.lambda_handler(event("6-guardrail-injection"), None)["decision"] == "SETUP_ERROR"


def test_every_event_and_the_policy_parse():
    files = glob.glob(str(ROOT / "test-events" / "*.json")) + [str(ROOT / "iam-policy.json")]
    assert len(files) == 8
    for f in files:
        json.loads(Path(f).read_text())
