"""Phase 2 tests: policy corpus, BM25 supersession retrieval, citation validation, and agent."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.agent import MODEL_TOOLS, OpsLedgerAgent, SYSTEM_INSTRUCTION, _AnswerClaim, validate_answer_claims
from backend.config import POLICIES_DIR, Settings
from backend.db import Database
from backend.eligibility_engine import RULE_CITATION_MAP
from backend.llm import LLMError, LLMResponse, ScriptedLLMClient, ToolCall
from backend.main import create_app
from backend.rag import PolicyIndex


def test_policy_corpus_sections_statuses_and_forbidden_terms() -> None:
    index = PolicyIndex(POLICIES_DIR)
    index.validate_rule_citations(RULE_CITATION_MAP)

    expected_docs = {
        "01_refund_policy.md": {"1.1", "1.2", "1.3"},
        "02_refund_addendum_2026.md": {"2.1", "2.2", "2.3", "2.4", "2.5"},
        "03_shipping_and_sla.md": {"3.1", "3.2", "3.3"},
        "04_warranty_policy.md": {"4.1", "4.2"},
        "05_cancellation_policy.md": {"5.1", "5.2"},
        "06_fraud_escalation.md": {"6.1", "6.2", "6.3"},
        "07_return_condition_policy.md": {"7.1", "7.2"},
        "08_account_tier_rules.md": {"8.1", "8.2", "8.3"},
        "09_regional_exceptions.md": {"9.1", "9.2"},
        "10_damaged_product_policy.md": {"10.1", "10.2", "10.3"},
    }
    found_docs: dict[str, set[str]] = {}
    for chunk in index.chunks:
        found_docs.setdefault(chunk.doc, set()).add(chunk.section)
    assert found_docs == expected_docs

    # Supersession statuses per Phase 2 contract.
    assert index.get_chunk("01_refund_policy.md", "1.1").status == "current"
    assert index.get_chunk("01_refund_policy.md", "1.2").status == "partly_superseded"
    assert index.get_chunk("01_refund_policy.md", "1.3").status == "superseded"
    assert index.get_chunk("08_account_tier_rules.md", "8.1").status == "current"
    assert index.get_chunk("08_account_tier_rules.md", "8.2").status == "superseded"
    assert index.get_chunk("08_account_tier_rules.md", "8.3").status == "current"
    assert index.get_chunk("02_refund_addendum_2026.md", "2.4").status == "current"

    # 04 s4.2 explicitly references 02 s2.5 and replacement option.
    s42_text = index.get_chunk("04_warranty_policy.md", "4.2").text.lower()
    assert "02_refund_addendum_2026.md" in s42_text
    assert "2.5" in s42_text
    assert "replacement" in s42_text

    # Forbidden terms never appear anywhere in policies/.
    for path in sorted(Path(POLICIES_DIR).glob("*.md")):
        content = path.read_text(encoding="utf-8").lower()
        assert "crypto" not in content, path.name
        assert "international shipping" not in content, path.name
        assert "physical store" not in content, path.name


def test_startup_citation_validator_fails_on_missing_section() -> None:
    index = PolicyIndex(POLICIES_DIR)
    with pytest.raises(RuntimeError, match="missing policy sections"):
        index.validate_rule_citations([("FAKE_RULE", "01_refund_policy.md", "9.9")])


def test_supersession_expansion_is_bidirectional() -> None:
    index = PolicyIndex(POLICIES_DIR)

    # Query targeting the OLD after-day-7 restocking fee pulls in its replacement 02#2.4.
    hits_old = index.search("restocking fee after day 7 days 8 through 14", top_k=2)
    ids_old = {h.chunk.chunk_id for h in hits_old}
    assert "01_refund_policy.md#1.3" in ids_old
    assert "02_refund_addendum_2026.md#2.4" in ids_old

    # Query targeting the old 21-day Plus/Enterprise window pulls in 02#2.2 and 02#2.3.
    hits_tier = index.search("Plus and Enterprise 21-day return window withdrawn", top_k=2)
    ids_tier = {h.chunk.chunk_id for h in hits_tier}
    assert "08_account_tier_rules.md#8.2" in ids_tier
    assert "02_refund_addendum_2026.md#2.2" in ids_tier
    assert "02_refund_addendum_2026.md#2.3" in ids_tier

    # Query targeting 02#2.4 expands back to 01#1.3.
    hits_new = index.search("Standard and Plus fee bands days 0 through 9 days 10 through 14", top_k=1)
    ids_new = {h.chunk.chunk_id for h in hits_new}
    assert "02_refund_addendum_2026.md#2.4" in ids_new
    assert "01_refund_policy.md#1.3" in ids_new


def test_no_model_callable_tool_mutates_state_or_accepts_privileged_fields() -> None:
    names = {t.name for t in MODEL_TOOLS}
    assert names == {
        "search_policies",
        "order_lookup",
        "eligibility_engine",
        "propose_refund",
        "escalate",
        "submit_answer",
    }
    assert "refund_executor" not in names

    forbidden_params = {
        "amount",
        "amount_paise",
        "fee",
        "fee_paise",
        "tier",
        "customer_tier",
        "date",
        "ledger_date",
        "delivered_date",
        "is_defective",
        "approved",
        "approval",
        "session_id",
        "idempotency_key",
    }
    for tool in MODEL_TOOLS:
        props = set(tool.parameters.get("properties", {}).keys())
        assert props.isdisjoint(forbidden_params), f"{tool.name} exposes {props & forbidden_params}"

    # System instruction stays static and contains no DB records or policy snippets.
    assert "ORD1001" not in SYSTEM_INSTRUCTION
    assert "424915" not in SYSTEM_INSTRUCTION


def test_citation_validator_rejects_unretrieved_chunk_and_unsupported_number() -> None:
    index = PolicyIndex(POLICIES_DIR)
    retrieved = {h.chunk.chunk_id: h for h in index.search("restocking fee bands", top_k=2)}

    # Unretrieved chunk rejected.
    errs_chunk = validate_answer_claims(
        [_AnswerClaim(text="High-value refunds go to manual review.", chunk_ids=["06_fraud_escalation.md#6.1"])],
        retrieved,
    )
    assert errs_chunk and "not retrieved" in errs_chunk[0]

    # Unsupported number rejected.
    errs_num = validate_answer_claims(
        [_AnswerClaim(text="Standard returns carry a 42% fee.", chunk_ids=["02_refund_addendum_2026.md#2.4"])],
        retrieved,
    )
    assert errs_num and "42" in errs_num[0]


def test_submit_answer_repair_then_abstain(temp_settings: Settings) -> None:
    fake_llm = ScriptedLLMClient(
        [
            LLMResponse(
                tool_calls=[ToolCall(id="c1", name="search_policies", arguments={"query": "fee bands"})]
            ),
            LLMResponse(
                tool_calls=[
                    ToolCall(
                        id="c2",
                        name="submit_answer",
                        arguments={
                            "answerable": True,
                            "claims": [
                                {
                                    "text": "The restocking fee is 99%.",
                                    "chunk_ids": ["02_refund_addendum_2026.md#2.4"],
                                }
                            ],
                        },
                    )
                ]
            ),
            # Repair attempt still invalid -> abstains and escalates.
            LLMResponse(
                tool_calls=[
                    ToolCall(
                        id="c3",
                        name="submit_answer",
                        arguments={
                            "answerable": True,
                            "claims": [
                                {
                                    "text": "Standard fee is 15%.",
                                    "chunk_ids": ["99_fake.md#1.1"],
                                }
                            ],
                        },
                    )
                ]
            ),
        ]
    )
    with TestClient(create_app(temp_settings, llm_client=fake_llm)) as client:
        resp = client.post("/api/chat", json={"session_id": None, "message": "What is the fee?"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "abstained"
        escs = client.get("/api/dashboard").json()["escalations"]
        assert len(escs) == 1
        assert escs[0]["reason"] == "CITATION_VALIDATION_FAILED"


def test_submit_answer_valid_policy_response_renders_section_sign(temp_settings: Settings) -> None:
    fake_llm = ScriptedLLMClient(
        [
            LLMResponse(
                tool_calls=[
                    ToolCall(id="c1", name="search_policies", arguments={"query": "fee bands days 10 14"})
                ]
            ),
            LLMResponse(
                tool_calls=[
                    ToolCall(
                        id="c2",
                        name="submit_answer",
                        arguments={
                            "answerable": True,
                            "claims": [
                                {
                                    "text": "Standard and Plus returns on days 10 through 14 carry a 15% restocking fee.",
                                    "chunk_ids": ["02_refund_addendum_2026.md#2.4"],
                                }
                            ],
                        },
                    )
                ]
            ),
        ]
    )
    with TestClient(create_app(temp_settings, llm_client=fake_llm)) as client:
        resp = client.post("/api/chat", json={"session_id": None, "message": "What is the late fee?"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "answered"
        assert "[02_refund_addendum_2026.md §2.4]" in body["reply"]
        assert any(t["type"] == "retrieval" for t in body["trace"])
        assert any(t["type"] == "llm" for t in body["trace"])


def test_missing_order_id_then_ord1002_and_switch_to_ord1004(temp_settings: Settings) -> None:
    fake_llm = ScriptedLLMClient(
        [
            # Turn 1: no order ID -> model asks user.
            LLMResponse(text="Which order ID would you like me to check?"),
            # Turn 2: ORD1002 lookup + propose_refund.
            LLMResponse(
                tool_calls=[ToolCall(id="t2a", name="order_lookup", arguments={"order_id": "ORD1002"})]
            ),
            LLMResponse(
                tool_calls=[ToolCall(id="t2b", name="propose_refund", arguments={"order_id": "ORD1002"})]
            ),
            # Turn 3: Switch to ORD1004 -> cancels ORD1002 pending op, stages ORD1004.
            LLMResponse(
                tool_calls=[ToolCall(id="t3a", name="propose_refund", arguments={"order_id": "ORD1004"})]
            ),
        ]
    )
    with TestClient(create_app(temp_settings, llm_client=fake_llm)) as client:
        r1 = client.post("/api/chat", json={"session_id": None, "message": "I want a refund please"})
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["status"] == "needs_info"
        sid = b1["session_id"]

        r2 = client.post("/api/chat", json={"session_id": sid, "message": "Refund ORD1002"})
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["status"] == "pending_approval"
        assert "₹4,249.15" in b2["reply"]
        assert "₹749.85" in b2["reply"]
        assert "[02_refund_addendum_2026.md §2.4]" in b2["reply"]
        assert "01_refund_policy.md §1.3" in b2["reply"]
        assert b2["pending_approval"]["order_id"] == "ORD1002"
        act1 = b2["pending_approval"]["action_id"]

        # Verify customer email was not leaked in trace.
        assert "aarav.sharma@example.in" not in str(b2["trace"])

        # Typing "yes" never executes anything.
        r_yes = client.post("/api/chat", json={"session_id": sid, "message": "yes"})
        assert r_yes.status_code == 200
        assert "Confirm" in r_yes.json()["reply"]
        orders_by_id = {o["id"]: o for o in client.get("/api/dashboard").json()["orders"]}
        assert orders_by_id["ORD1002"]["status"] == "Delivered"

        # Switch to ORD1004 cancels act1 and proposes act2.
        r3 = client.post("/api/chat", json={"session_id": sid, "message": "Actually refund ORD1004 instead"})
        assert r3.status_code == 200
        b3 = r3.json()
        assert b3["status"] == "pending_approval"
        assert "₹7,649.15" in b3["reply"]
        assert b3["pending_approval"]["order_id"] == "ORD1004"

        ops = {op["id"]: op["state"] for op in client.get("/api/dashboard").json()["operations"]}
        assert ops[act1] == "Cancelled"
        assert ops[b3["pending_approval"]["action_id"]] == "AwaitingApproval"

        # Reset clears sessions too.
        reset = client.post("/api/reset-db")
        assert reset.status_code == 200
        db: Database = client.app.state.db
        with db.connection() as conn:
            assert conn.execute("SELECT COUNT(*) AS cnt FROM sessions").fetchone()["cnt"] == 0


def test_loop_cap_and_duplicate_tool_call_escalate(temp_settings: Settings) -> None:
    # Distinct queries forever -> hits MAX_AGENT_STEPS = 6.
    forever_llm = ScriptedLLMClient(
        [
            LLMResponse(
                tool_calls=[
                    ToolCall(id=f"loop-{i}", name="search_policies", arguments={"query": f"refund term {i}"})
                ]
            )
            for i in range(10)
        ]
    )
    with TestClient(create_app(temp_settings, llm_client=forever_llm)) as client:
        resp = client.post("/api/chat", json={"session_id": None, "message": "Loop test"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "escalated"
        assert "6" in body["reply"]
        assert len(forever_llm.calls) == 6
        assert client.get("/api/dashboard").json()["escalations"][-1]["reason"] == "MAX_AGENT_STEPS_EXCEEDED"

    # Repeated identical tool call -> stops immediately with LOOP_DETECTED.
    dup_llm = ScriptedLLMClient(
        [
            LLMResponse(
                tool_calls=[ToolCall(id="d1", name="search_policies", arguments={"query": "same"})]
            ),
            LLMResponse(
                tool_calls=[ToolCall(id="d2", name="search_policies", arguments={"query": "same"})]
            ),
        ]
    )
    with TestClient(create_app(temp_settings, llm_client=dup_llm)) as client:
        resp = client.post("/api/chat", json={"session_id": None, "message": "Dup test"})
        assert resp.status_code == 200
        assert resp.json()["status"] == "escalated"
        assert client.get("/api/dashboard").json()["escalations"][-1]["reason"] == "LOOP_DETECTED"


def test_abstention_when_answerable_false(temp_settings: Settings) -> None:
    fake_llm = ScriptedLLMClient(
        [
            LLMResponse(
                tool_calls=[
                    ToolCall(id="a1", name="search_policies", arguments={"query": "cryptocurrency refunds"})
                ]
            ),
            LLMResponse(
                tool_calls=[
                    ToolCall(
                        id="a2",
                        name="submit_answer",
                        arguments={"answerable": False, "claims": []},
                    )
                ]
            ),
        ]
    )
    with TestClient(create_app(temp_settings, llm_client=fake_llm)) as client:
        resp = client.post("/api/chat", json={"session_id": None, "message": "Can I get a refund in crypto?"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "abstained"
        escs = client.get("/api/dashboard").json()["escalations"]
        assert len(escs) == 1
        assert escs[0]["reason"] == "POLICY_NOT_COVERED"


def test_degraded_mode_with_and_without_order_id(temp_settings: Settings) -> None:
    failing_llm = ScriptedLLMClient(
        [
            LLMError("LLM_RATE_LIMIT", "Quota exceeded", retryable=True),
            LLMError("LLM_RATE_LIMIT", "Quota exceeded", retryable=True),
        ]
    )
    with TestClient(create_app(temp_settings, llm_client=failing_llm)) as client:
        # With order ID + refund intent -> deterministic fallback.
        r_order = client.post("/api/chat", json={"session_id": None, "message": "Please refund ORD1002"})
        assert r_order.status_code == 200
        b_order = r_order.json()
        assert b_order["status"] == "pending_approval"
        assert "₹4,249.15" in b_order["reply"]
        assert any(t["name"] == "degraded_mode" and t["status"] == "degraded" for t in b_order["trace"])

        # General question without order ID -> status error with degraded trace.
        r_gen = client.post("/api/chat", json={"session_id": None, "message": "What is your warranty policy?"})
        assert r_gen.status_code == 200
        b_gen = r_gen.json()
        assert b_gen["status"] == "error"
        assert b_gen["error"]["code"] == "LLM_RATE_LIMIT"
        assert any(t["name"] == "degraded_mode" and t["status"] == "degraded" for t in b_gen["trace"])


def test_chat_rate_limit_returns_429(temp_settings: Settings) -> None:
    fake_llm = ScriptedLLMClient([LLMResponse(text="Order ID?"), LLMResponse(text="Order ID?")])
    with TestClient(create_app(temp_settings, llm_client=fake_llm, chat_rate_limit=1)) as client:
        first = client.post("/api/chat", json={"session_id": None, "message": "Refund please"})
        assert first.status_code == 200
        second = client.post("/api/chat", json={"session_id": None, "message": "Refund please"})
        assert second.status_code == 429
        assert second.json()["error"]["code"] == "RATE_LIMITED"


def test_unknown_order_reported_as_not_found(temp_settings: Settings) -> None:
    fake_llm = ScriptedLLMClient(
        [
            LLMResponse(
                tool_calls=[ToolCall(id="u1", name="order_lookup", arguments={"order_id": "ORD9999"})]
            ),
            LLMResponse(text="I could not find ORD9999."),
        ]
    )
    with TestClient(create_app(temp_settings, llm_client=fake_llm)) as client:
        resp = client.post("/api/chat", json={"session_id": None, "message": "Refund ORD9999"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "answered"
        assert "ORD9999" in body["reply"]
        assert "not found" in body["reply"].lower()


def test_calculation_followup_always_includes_engine_figures(temp_settings: Settings) -> None:
    fake_llm = ScriptedLLMClient(
        [
            # Turn 1: propose ORD1008
            LLMResponse(
                tool_calls=[ToolCall(id="o1", name="propose_refund", arguments={"order_id": "ORD1008"})]
            ),
            # Turn 2: model only searches policies and calls submit_answer without eligibility_engine
            LLMResponse(
                tool_calls=[ToolCall(id="o2", name="search_policies", arguments={"query": "fee bands 15%"})]
            ),
            LLMResponse(
                tool_calls=[
                    ToolCall(
                        id="o3",
                        name="submit_answer",
                        arguments={
                            "answerable": True,
                            "claims": [
                                {
                                    "text": "Days 10 through 14 carry a 15% restocking fee.",
                                    "chunk_ids": ["02_refund_addendum_2026.md#2.4"],
                                }
                            ],
                        },
                    )
                ]
            ),
        ]
    )
    with TestClient(create_app(temp_settings, llm_client=fake_llm)) as client:
        r1 = client.post("/api/chat", json={"session_id": None, "message": "Please refund ORD1008"})
        assert r1.status_code == 200
        sid = r1.json()["session_id"]

        r2 = client.post("/api/chat", json={"session_id": sid, "message": "how did you calculate that?"})
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["status"] == "answered"
        assert "ORD1008" in b2["reply"]
        assert "₹3,499.00" in b2["reply"]
        assert "₹524.85" in b2["reply"]
        assert "₹2,974.15" in b2["reply"]
        assert "[02_refund_addendum_2026.md §2.4]" in b2["reply"]
        assert any(t["name"] == "eligibility_engine" for t in b2["trace"])
        assert [r for r in client.get("/api/dashboard").json()["refunds"] if r["order_id"] == "ORD1008"] == []
