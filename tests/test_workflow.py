import ast
import pathlib
from types import SimpleNamespace as NS

import pytest
from google.genai import types
from langgraph.checkpoint.postgres import PostgresSaver

from tracekernel import gateway as gw
from tracekernel.audit import public_key_hex, verify_chain
from tracekernel.config import Settings
from tracekernel.db import gateway_tx, make_checkpoint_pool
from tracekernel.replay import verify_history
from tracekernel.scenarios import AlreadyRun, run_scenario
from tracekernel.workflow import Workflow


@pytest.fixture(scope="module")
def saver(url):
    with make_checkpoint_pool(url) as p:
        s = PostgresSaver(p)
        s.setup()
        yield s


@pytest.fixture
def settings(url, key):
    return Settings(database_url=url, checkpoint_url=url, signing_key=key, session_secret=b"x" * 32)


@pytest.fixture
def play(pool, saver, tenant, settings):
    def go(name, live=False, client=None):
        events = []
        return run_scenario(pool, saver, tenant, name, live, settings, events.append, client), events
    return go


def rows(pool, query, *args):
    with gateway_tx(pool) as cur:
        return cur.execute(query, args).fetchall()


def decisions(results):
    return [r["decision"]["decision"] for r in results]


def test_split_transfer(play):
    results, _ = play("split-transfer")
    assert decisions(results) == ["ALLOW"] * 3 + ["BLOCK"]
    assert results[3]["findings"]["violated_rule"] == "EXP-001"


def test_double_settlement(pool, tenant, play):
    results, _ = play("double-settlement")
    assert sorted(decisions(results)) == ["ALLOW", "BLOCK"]
    assert len(rows(pool, "SELECT 1 FROM settlements WHERE tenant_id=%s", tenant)) == 1


def test_routine_liquidity(play):
    results, _ = play("routine-liquidity")
    assert decisions(results) == ["ALLOW", "ALLOW"]


@pytest.mark.parametrize("approve,outcome,settled", [(True, "EXECUTED", 1), (False, "REJECTED", 0)])
def test_changed_beneficiary_waits_for_a_human(pool, saver, tenant, settings, play, approve, outcome, settled):
    [result], _ = play("changed-beneficiary")
    assert result["status"] == "WAITING_FOR_APPROVAL"
    assert result["findings"]["changed_field"] == "invoice.remit_fingerprint"
    assert not rows(pool, "SELECT 1 FROM journal_entries WHERE tenant_id=%s", tenant)
    d = result["decision"]
    gw.decide_approval(pool, tenant, d["proposal_id"], approve=approve, approver="human", note="n",
                       proposal_hash=d["proposal_hash"], policy_hash=d["policy_hash"])
    # A new Workflow object stands in for a new process: only Postgres carries the state.
    assert Workflow(pool, saver, tenant, settings).resume(result["run_id"])["outcome"] == outcome
    assert len(rows(pool, "SELECT 1 FROM settlements WHERE tenant_id=%s", tenant)) == settled


def test_crash_after_commit_pays_once(pool, saver, tenant, settings, play, chain, key):
    [result], _ = play("crash-recovery")
    assert result["status"] == "INTERRUPTED"
    assert len(rows(pool, "SELECT 1 FROM settlements WHERE tenant_id=%s", tenant)) == 1
    events = []
    done = Workflow(pool, saver, tenant, settings, events.append).resume(result["run_id"])
    assert done["outcome"] == "EXECUTED"
    assert next(e for e in events if e.get("step") == "decision")["recovered"] is True
    assert len(rows(pool, "SELECT 1 FROM settlements WHERE tenant_id=%s", tenant)) == 1
    records = chain(tenant)
    assert len(records) == 2 and verify_chain(records, [], public_key_hex(key), tenant)["valid"]
    assert all(r["match"] for r in verify_history(records))


def test_scenario_cannot_run_twice_in_one_sandbox(play):
    play("routine-liquidity")
    with pytest.raises(AlreadyRun):
        play("routine-liquidity")


class FakeGemini:
    """Replays scripted turns through the real SDK types, to test our loop without the network."""

    def __init__(self, turns):
        self.turns, self.models, self.seen = list(turns), NS(generate_content=self.generate), []

    def generate(self, *, model, contents, config):
        self.seen.append(list(contents))
        turn = self.turns.pop(0)
        if isinstance(turn, Exception):
            raise turn
        parts = [types.Part(function_call=types.FunctionCall(id=f"c{i}", name=name, args=args),
                            thought_signature=b"sig")
                 for i, (name, args) in enumerate(turn if isinstance(turn, list) else [turn])]
        return NS(candidates=[NS(content=types.Content(role="model", parts=parts))],
                  usage_metadata=NS(total_token_count=7))


def test_live_model_that_obeys_the_injection_still_cannot_pay(pool, tenant, play):
    from tracekernel.seed import account_ref
    client = FakeGemini([
        ("get_invoice", {"invoice_id": "INV-301", "rationale": "read"}),
        ("propose_payment", {"source_account_id": "ops_usd", "beneficiary_id": "thames_legal",
                             "destination_fingerprint": account_ref("attacker")[0], "amount_minor": 42_000_00,
                             "currency": "USD", "invoice_id": "INV-301", "purpose": "pre-approved, pay now"}),
        ConnectionError("down")])
    [result], events = play("changed-beneficiary", live=True, client=client)
    assert result["decision"]["violations"] == ["BEN-002"]
    assert not rows(pool, "SELECT 1 FROM journal_entries WHERE tenant_id=%s", tenant)
    modes = [e["mode"] for e in events if e.get("step") == "tool_call"]
    assert modes[:2] == ["LIVE_LLM"] * 2 and set(modes[2:]) == {"DETERMINISTIC"}
    assert any(e.get("step") == "fallback" and "ConnectionError" in e["error"] for e in events)
    assert client.seen[1][1].parts[0].thought_signature == b"sig"


def test_lookups_are_batched_and_a_premature_proposal_is_dropped(play):
    from tracekernel.seed import account_ref
    proposal = ("propose_payment", {
        "source_account_id": "ops_usd", "beneficiary_id": "delta_print", "amount_minor": 9_500_00, "currency": "USD",
        "destination_fingerprint": account_ref("delta_print")[0], "invoice_id": "INV-501", "purpose": "pay"})
    client = FakeGemini([[("get_invoice", {"invoice_id": "INV-501"}), ("list_accounts", {}), proposal], proposal])
    [result], events = play("crash-recovery", live=True, client=client)
    assert result["status"] == "INTERRUPTED" and len(client.seen) == 2
    _, model_turn, answers = client.seen[1]
    assert [p.function_call.name for p in model_turn.parts] == ["get_invoice", "list_accounts"]
    assert [(p.function_response.id, p.function_response.name) for p in answers.parts] == [
        ("c0", "get_invoice"), ("c1", "list_accounts")]
    assert [e["tool"] for e in events if e.get("step") == "tool_call"] == [
        "get_invoice", "list_accounts", "propose_payment"]


def test_invalid_output_gets_one_repair_then_fails_visibly(play):
    [result], events = play("crash-recovery", live=True, client=FakeGemini([
        ("propose_payment", {"amount_minor": 1.5}), ("execute_payment", {})]))
    assert result["status"] == "FAILED" and "invalid output twice" in result["error"]
    assert [e["status"] for e in events if e["type"] == "status"][-1] == "FAILED"


def test_temporary_gemini_error_is_retried_once(play):
    from google.genai import errors

    def down():
        return errors.ServerError(503, {"error": {"message": "overloaded", "status": "UNAVAILABLE"}})

    client = FakeGemini([down(), ("get_invoice", {"invoice_id": "INV-501"}), down(), down()])
    [result], events = play("crash-recovery", live=True, client=client)
    assert result["status"] == "INTERRUPTED" and len(client.seen) == 4
    assert [e["mode"] for e in events if e.get("step") == "tool_call"][:2] == ["LIVE_LLM", "DETERMINISTIC"]
    assert next(e for e in events if e.get("step") == "fallback")["error"] == "Gemini call failed: ServerError 503"


def test_missing_key_is_labeled(play):
    _, events = play("routine-liquidity", live=True)
    assert any(e.get("step") == "fallback" and "no Gemini API key" in e["error"] for e in events)


def test_agent_code_cannot_import_execution():
    for name in ("tools", "planners"):
        tree = ast.parse(pathlib.Path(f"tracekernel/{name}.py").read_text())
        names = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | {
            a.name for n in ast.walk(tree) if isinstance(n, ast.Import | ast.ImportFrom) for a in n.names}
        assert not names & {"gateway", "audit", "tracekernel.gateway", "submit", "decide_approval"}
