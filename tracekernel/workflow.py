"""LangGraph workflow: plan -> submit -> (investigate) -> (wait for human) -> finish.

A resumed node restarts from its beginning, so the proposal and its idempotency
key are checkpointed by `plan` before `submit` runs, and `submit` checks execution
state first. No node that can move money has a retry policy.
"""
import time
from collections.abc import Callable
from typing import TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool
from pydantic import ValidationError

from . import gateway, tools
from .db import gateway_tx
from .models import Proposal
from .planners import AGENTS, DeterministicPlanner, GeminiPlanner, LLMUnavailable, Task

MAX_STEPS = 9


class SimulatedCrash(Exception):
    """Injected after the gateway commits and before the workflow checkpoints."""


class WorkflowError(Exception):
    pass


class RunState(TypedDict, total=False):
    run_id: str
    agent: str
    goal: str
    params: dict
    live: bool
    crash_after_commit: bool
    proposal: dict
    decision: dict
    findings: dict
    outcome: str


class Workflow:
    def __init__(self, pool: ConnectionPool, saver: BaseCheckpointSaver, tenant: str, settings=None,
                 emit: Callable[[dict], None] = lambda event: None, before_submit: Callable[[], None] = lambda: None,
                 llm_client=None):
        self.pool, self.tenant, self.settings, self.emit = pool, tenant, settings, emit
        self.before_submit, self.llm_client = before_submit, llm_client
        graph = StateGraph(RunState)
        for name in ("plan", "submit", "investigate", "wait_for_human", "finish"):
            graph.add_node(name, getattr(self, name))
        graph.add_edge(START, "plan")
        graph.add_edge("plan", "submit")
        graph.add_conditional_edges("submit", lambda s: "finish" if s["decision"]["decision"] == "ALLOW"
                                    else "investigate", ["finish", "investigate"])
        graph.add_conditional_edges("investigate", lambda s: "wait_for_human"
                                    if s["decision"]["decision"] == "ESCALATE" else "finish",
                                    ["wait_for_human", "finish"])
        graph.add_edge("wait_for_human", "finish")
        graph.add_edge("finish", END)
        self.graph = graph.compile(checkpointer=saver)

    def _config(self, run_id: str) -> dict:
        return {"configurable": {"thread_id": f"{self.tenant}:{run_id}"}}

    def start(self, state: RunState) -> dict:
        return self._invoke(state["run_id"], state)

    def resume(self, run_id: str) -> dict:
        """Continue from the last checkpoint after a crash or a human decision."""
        snapshot = self.graph.get_state(self._config(run_id))
        if not snapshot.next:
            raise WorkflowError("run has nothing to resume")
        self.trace(run_id, "workflow", "resume", output={"from_node": snapshot.next[0]})
        waiting = any(task.interrupts for task in snapshot.tasks)
        return self._invoke(run_id, Command(resume=True) if waiting else None)

    def _invoke(self, run_id: str, value) -> dict:
        self._status(run_id, "RUNNING")
        try:
            out = self.graph.invoke(value, self._config(run_id), durability="sync")
        except SimulatedCrash as exc:
            self.trace(run_id, "workflow", "crash", error=str(exc))
            self._status(run_id, "INTERRUPTED")
            return {"status": "INTERRUPTED"}
        except Exception as exc:
            self.trace(run_id, "workflow", "error", error=f"{type(exc).__name__}: {exc}"[:500])
            self._status(run_id, "FAILED")
            raise
        status = "WAITING_FOR_APPROVAL" if "__interrupt__" in out else "COMPLETED"
        self._status(run_id, status)
        return {"status": status, "decision": out.get("decision"), "findings": out.get("findings"),
                "outcome": out.get("outcome")}

    def _status(self, run_id: str, status: str) -> None:
        with gateway_tx(self.pool) as cur:
            cur.execute("UPDATE runs SET status = %s WHERE tenant_id = %s AND id = %s", (status, self.tenant, run_id))
        self.emit({"type": "status", "run_id": run_id, "status": status})

    def trace(self, run_id: str, agent: str, step: str, **fields) -> None:
        body = {"agent": agent, "step": step, **fields}
        with gateway_tx(self.pool) as cur:
            row = cur.execute("INSERT INTO trace_events (tenant_id, run_id, body) VALUES (%s,%s,%s) "
                              "RETURNING seq, at::text", (self.tenant, run_id, Jsonb(body))).fetchone()
        self.emit({"type": "trace", "run_id": run_id, **row, **body})

    def _reserve_llm_call(self) -> None:
        with gateway_tx(self.pool) as cur:
            mine = cur.execute(
                "INSERT INTO llm_usage VALUES ((now() AT TIME ZONE 'UTC')::date, %s, 1) ON CONFLICT (day, tenant_id) "
                "DO UPDATE SET calls = llm_usage.calls + 1 RETURNING calls", (self.tenant,)).fetchone()["calls"]
            total = cur.execute("SELECT sum(calls) AS n FROM llm_usage "
                                "WHERE day = (now() AT TIME ZONE 'UTC')::date").fetchone()["n"]
        if mine > self.settings.llm_sandbox_cap or total > self.settings.llm_daily_cap:
            raise LLMUnavailable("live model usage cap reached")

    def _run_agent(self, run_id: str, task: Task, live: bool, finish: Callable[[str, dict], dict]) -> dict:
        fallback, planner = DeterministicPlanner(), None
        if live and self.settings and (self.settings.gemini_api_key or self.llm_client):
            planner = GeminiPlanner(self.settings.gemini_api_key, self.settings.gemini_model, self._reserve_llm_call,
                                    self.llm_client)
        elif live:
            self.trace(run_id, task.agent, "fallback", mode="DETERMINISTIC", error="no Gemini API key configured")
        planner = planner or fallback
        allowed, repairs = AGENTS[task.agent][1], 0
        for _ in range(MAX_STEPS):
            began = time.perf_counter()
            try:
                call = planner.next(task)
            except LLMUnavailable as exc:
                self.trace(run_id, task.agent, "fallback", mode="DETERMINISTIC", error=str(exc))
                planner = fallback
                continue
            planned = time.perf_counter()
            done, error, result = False, None, {}
            try:
                if call.tool not in allowed:
                    raise ValueError(f"tool {call.tool} is not available to this agent")
                done = call.tool in tools.TERMINAL
                result = finish(call.tool, call.args) if done else tools.call(self.pool, self.tenant, call.tool,
                                                                              call.args)
            except (ValidationError, ValueError, KeyError, TypeError) as exc:
                done, repairs = False, repairs + 1
                error = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()) \
                    if isinstance(exc, ValidationError) else f"{type(exc).__name__}: {exc}"
                result = {"error": error}
            self.trace(run_id, task.agent, "tool_call", mode=planner.mode, model=planner.model, tool=call.tool,
                       input=call.args, output=result, rationale=call.rationale, error=error, tokens=call.tokens,
                       plan_ms=round((planned - began) * 1000, 1),
                       tool_ms=round((time.perf_counter() - planned) * 1000, 1))
            if done:
                return result
            if repairs > 1:
                raise WorkflowError(f"{task.agent} agent produced invalid output twice: {error}")
            task.history.append((call, result))
        raise WorkflowError(f"{task.agent} agent did not finish within {MAX_STEPS} steps")

    def plan(self, s: RunState) -> dict:
        def finish(tool: str, args: dict) -> dict:
            proposal = Proposal(**args, action=tools.ACTIONS[tool], agent_id=s["agent"], run_id=s["run_id"],
                                idempotency_key=f"{s['run_id']}:proposal")
            return proposal.model_dump(mode="json")

        return {"proposal": self._run_agent(s["run_id"], Task(s["agent"], s["goal"], s["params"]), s["live"], finish)}

    def submit(self, s: RunState) -> dict:
        proposal = Proposal(**s["proposal"])
        began = time.perf_counter()
        decision = gateway.find_by_key(self.pool, self.tenant, proposal.idempotency_key)
        recovered = decision is not None
        if not recovered:
            self.before_submit()
            began = time.perf_counter()
            decision = gateway.submit(self.pool, self.tenant, proposal)
            if s.get("crash_after_commit"):
                raise SimulatedCrash("process stopped after the gateway committed, before the workflow saved progress")
        shown = ("decision", "decision_id", "proposal_id", "violations", "policy_version", "audit")
        self.trace(s["run_id"], "gateway", "decision", mode="DETERMINISTIC", output={
            **{k: decision[k] for k in shown}, "failed": [r for r in decision["rules"] if r["outcome"] != "PASS"]},
                   recovered=recovered, tool_ms=round((time.perf_counter() - began) * 1000, 1))
        return {"decision": decision}

    def investigate(self, s: RunState) -> dict:
        decision = s["decision"]

        def finish(_: str, args: dict) -> dict:
            if set(args) != set(tools.TERMINAL["report_findings"]["parameters"]["required"]):
                raise ValueError("report_findings needs exactly its four fields")
            if args["violated_rule"] not in decision["violations"]:
                raise ValueError(f"violated_rule must be one of {decision['violations']}")
            return {k: str(v)[:600] for k, v in args.items()}

        task = Task("investigator", f"Explain why this proposal got {decision['decision']} and what to do next.",
                    {"proposal_id": decision["proposal_id"]})
        return {"findings": self._run_agent(s["run_id"], task, s["live"], finish)}

    def wait_for_human(self, s: RunState) -> dict:
        interrupt({"proposal_id": s["decision"]["proposal_id"]})
        with gateway_tx(self.pool) as cur:  # The database, not the resume value, says what the human decided.
            row = cur.execute("SELECT p.status, a.status AS approval FROM proposals p JOIN approvals a "
                              "ON a.tenant_id = p.tenant_id AND a.proposal_id = p.id "
                              "WHERE p.tenant_id = %s AND p.id = %s",
                              (self.tenant, s["decision"]["proposal_id"])).fetchone()
        if row["approval"] == "PENDING":
            raise WorkflowError("no human decision has been recorded")
        self.trace(s["run_id"], "human", "approval", output=row)
        return {"outcome": row["status"]}

    def finish(self, s: RunState) -> dict:
        return {"outcome": s.get("outcome") or s["decision"]["status"]}
