"""HTTP API. Tenant and role come only from the signed session cookie."""
import copy
import hashlib
import hmac
import json
import re
from collections.abc import Iterator
from contextlib import asynccontextmanager
from queue import Empty, Queue
from threading import Thread
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from langgraph.checkpoint.postgres import PostgresSaver
from pydantic import Field

from . import gateway, replay
from .audit import checkpoint, load_chain, public_key_hex, verify_chain
from .canonical import audit_hash, canonical_bytes
from .config import Settings
from .db import gateway_tx, make_checkpoint_pool, make_pool
from .models import Id, Policy, Proposal, Strict, Text
from .scenarios import SCENARIOS, AlreadyRun, run_scenario
from .seed import create_sandbox
from .workflow import Workflow, WorkflowError

COOKIE = "tk_session"
Role = Literal["operator", "approver", "auditor"]
SANDBOXES_PER_HOUR = 300
HEARTBEAT_SECONDS = 4


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = getattr(app.state, "settings", None) or Settings.from_env()
    with make_pool(settings.database_url) as pool, make_checkpoint_pool(settings.checkpoint_url) as graph_pool:
        app.state.settings, app.state.pool, app.state.saver = settings, pool, PostgresSaver(graph_pool)
        yield


app = FastAPI(title="TraceKernel", lifespan=lifespan)


@app.exception_handler(gateway.Conflict)
@app.exception_handler(AlreadyRun)
@app.exception_handler(WorkflowError)
async def conflict(_: Request, exc: Exception):
    return JSONResponse({"detail": str(exc)}, 409)


@app.exception_handler(LookupError)
async def missing(_: Request, exc: LookupError):
    return JSONResponse({"detail": "not found"}, 404)


@app.middleware("http")
async def headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    if request.url.path.startswith("/api"):
        response.headers["Cache-Control"] = "no-store"
    return response


def _sign(secret: bytes, value: str) -> str:
    return hmac.new(secret, value.encode(), hashlib.sha256).hexdigest()


class Session:
    def __init__(self, request: Request):
        self.app = request.app.state
        value, _, signature = request.cookies.get(COOKIE, "").rpartition(".")
        if not value or not hmac.compare_digest(signature.encode(), _sign(self.app.settings.session_secret,
                                                                          value).encode()):
            raise HTTPException(401, "start a session first")
        self.tenant, self.role = value.split(":")
        self.pool = self.app.pool

    def rows(self, query: str, *params) -> list[dict]:
        with gateway_tx(self.pool) as cur:
            return cur.execute(query, (self.tenant, *params)).fetchall()

    def chain(self) -> list[dict]:
        with gateway_tx(self.pool) as cur:
            return load_chain(cur, self.tenant)

    def workflow(self) -> Workflow:
        return Workflow(self.pool, self.app.saver, self.tenant, self.app.settings)


User = Annotated[Session, Depends(Session)]


def require(role: str):
    def check(user: User) -> Session:
        if user.role != role:
            raise HTTPException(403, f"this action needs the {role} role")
        return user
    return Annotated[Session, Depends(check)]


Operator, Approver = require("operator"), require("approver")


def _set_session(request: Request, response: Response, tenant: str, role: str) -> dict:
    settings, value = request.app.state.settings, f"{tenant}:{role}"
    response.set_cookie(COOKIE, f"{value}.{_sign(settings.session_secret, value)}", max_age=14 * 86400, httponly=True,
                        samesite="strict", secure=settings.secure_cookies)
    return {"sandbox": tenant, "role": role, "live_model": bool(settings.gemini_api_key),
            "model": settings.gemini_model}


def _new_sandbox(request: Request) -> str:
    pool = request.app.state.pool
    with gateway_tx(pool) as cur:
        recent = cur.execute("SELECT count(*) AS n FROM tenants WHERE created_at > now() - interval '1 hour'")
        if recent.fetchone()["n"] >= SANDBOXES_PER_HOUR:
            raise HTTPException(429, "too many new sandboxes right now; try again later")
    return create_sandbox(pool)


@app.get("/api/health")
def health(request: Request) -> dict:
    with gateway_tx(request.app.state.pool) as cur:
        cur.execute("SELECT 1 FROM tenants LIMIT 1")
    return {"ok": True}


@app.post("/api/session")
def start_session(request: Request, response: Response) -> dict:
    try:
        user = Session(request)
        if user.rows("SELECT 1 FROM tenants WHERE id = %s"):
            return _set_session(request, response, user.tenant, user.role)
    except HTTPException:
        pass
    return _set_session(request, response, _new_sandbox(request), "operator")


@app.post("/api/session/reset")
def reset(request: Request, response: Response, user: User) -> dict:
    """A reset is a new sandbox; the old audit chain is never deleted."""
    return _set_session(request, response, _new_sandbox(request), user.role)


class RoleIn(Strict):
    role: Role


@app.post("/api/session/role")
def switch_role(body: RoleIn, request: Request, response: Response, user: User) -> dict:
    return _set_session(request, response, user.tenant, body.role)


@app.get("/api/scenarios")
def scenarios(user: User) -> list[dict]:
    done = {r["scenario"] for r in user.rows("SELECT DISTINCT scenario FROM runs WHERE tenant_id = %s")}
    return [{"id": k, "title": v["title"], "agents": len(v["runs"]), "already_run": k in done}
            for k, v in SCENARIOS.items()]


class RunIn(Strict):
    live: bool = False


@app.post("/api/scenarios/{scenario}/run")
def run(scenario: str, body: RunIn, user: Operator) -> StreamingResponse:
    if scenario not in SCENARIOS:
        raise LookupError(scenario)
    if user.rows("SELECT 1 FROM runs WHERE tenant_id = %s AND scenario = %s LIMIT 1", scenario):
        raise AlreadyRun("this scenario already ran in this sandbox; reset to run it again")
    events: Queue[dict | None] = Queue()

    def work() -> None:
        try:
            results = run_scenario(user.pool, user.app.saver, user.tenant, scenario, body.live, user.app.settings,
                                   events.put)
            events.put({"type": "done", "results": results})
        except Exception as exc:
            events.put({"type": "error", "error": f"{type(exc).__name__}: {exc}"[:300]})
        finally:
            events.put(None)

    def stream() -> Iterator[str]:
        Thread(target=work, daemon=True).start()
        while True:
            try:
                event = events.get(timeout=HEARTBEAT_SECONDS)
            except Empty:
                yield "\n"  # Lets the page tell a slow model from a dead connection.
                continue
            if event is None:
                return
            yield json.dumps(event, default=str) + "\n"

    return StreamingResponse(stream(), media_type="application/x-ndjson", headers={"X-Accel-Buffering": "no"})


@app.get("/api/runs")
def runs(user: User) -> list[dict]:
    return user.rows("SELECT id, scenario, status, created_at FROM runs WHERE tenant_id = %s ORDER BY created_at, id")


@app.get("/api/runs/{run_id}")
def run_detail(run_id: str, user: User) -> dict:
    found = user.rows("SELECT id, scenario, status, created_at FROM runs WHERE tenant_id = %s AND id = %s", run_id)
    if not found:
        raise LookupError(run_id)
    events = user.rows("SELECT seq, at, body FROM trace_events WHERE tenant_id = %s AND run_id = %s ORDER BY seq",
                       run_id)
    return {**found[0], "events": [{"seq": e["seq"], "at": e["at"], **e["body"]} for e in events]}


@app.post("/api/runs/{run_id}/resume")
def resume(run_id: str, user: Operator) -> dict:
    found = user.rows(
        "SELECT r.status, (SELECT max(at) FROM trace_events t WHERE t.tenant_id = r.tenant_id AND t.run_id = r.id) "
        "< now() - interval '2 minutes' AS stale FROM runs r WHERE r.tenant_id = %s AND r.id = %s", run_id)
    if not found:
        raise LookupError(run_id)
    pending = user.rows("SELECT 1 FROM approvals a JOIN proposals p ON p.tenant_id = a.tenant_id "
                        "AND p.id = a.proposal_id WHERE a.tenant_id = %s AND p.run_id = %s AND a.status = 'PENDING'",
                        run_id)
    status = found[0]["status"]
    ready = status == "INTERRUPTED" or (status == "WAITING_FOR_APPROVAL" and not pending) \
        or (status == "RUNNING" and found[0]["stale"])
    if not ready:
        raise gateway.Conflict(f"run is {status.lower().replace('_', ' ')} and cannot be resumed")
    result = user.workflow().resume(run_id)
    with gateway_tx(user.pool) as cur:
        checkpoint(cur, user.tenant, user.app.settings.signing_key)
    return result


@app.post("/api/proposals")
def propose(body: Proposal, user: Operator) -> dict:
    return gateway.submit(user.pool, user.tenant, body)


@app.get("/api/proposals/by-key/{key}")
def by_key(key: str, user: User) -> dict:
    found = gateway.find_by_key(user.pool, user.tenant, key)
    if not found:
        raise LookupError(key)
    return found


@app.get("/api/approvals")
def approvals(user: User) -> list[dict]:
    return user.rows(
        "SELECT a.proposal_id, a.status, a.decided_by, a.note, p.run_id, p.body AS proposal, "
        "p.payload_hash AS proposal_hash, p.response->'violations' AS violations, p.response->'rules' AS rules, "
        "(SELECT hash FROM policies x WHERE x.tenant_id = a.tenant_id AND x.active) AS policy_hash, "
        "i.raw_text AS invoice_text, i.remit_masked, b.name AS beneficiary_name, b.mandate_masked, "
        "(SELECT body->'output' FROM trace_events t WHERE t.tenant_id = a.tenant_id AND t.run_id = p.run_id "
        " AND t.body->>'tool' = 'report_findings' AND t.body->>'error' IS NULL ORDER BY seq DESC LIMIT 1) AS findings "
        "FROM approvals a JOIN proposals p ON p.tenant_id = a.tenant_id AND p.id = a.proposal_id "
        "LEFT JOIN invoices i ON i.tenant_id = a.tenant_id AND i.id = p.body->>'invoice_id' "
        "LEFT JOIN beneficiaries b ON b.tenant_id = a.tenant_id AND b.id = p.body->>'beneficiary_id' "
        "WHERE a.tenant_id = %s ORDER BY a.status, a.proposal_id")


class ApprovalIn(Strict):
    approve: bool
    note: Annotated[Text, Field(min_length=3, max_length=300)]
    proposal_hash: Id
    policy_hash: Id


@app.post("/api/approvals/{proposal_id}")
def decide(proposal_id: str, body: ApprovalIn, user: Approver) -> dict:
    result = gateway.decide_approval(user.pool, user.tenant, proposal_id, approver="demo-approver",
                                     **body.model_dump())
    run_id = user.rows("SELECT run_id FROM proposals WHERE tenant_id = %s AND id = %s", proposal_id)[0]["run_id"]
    workflow = None
    if run_id and user.rows("SELECT 1 FROM runs WHERE tenant_id = %s AND id = %s", run_id):
        try:
            workflow = user.workflow().resume(run_id)["status"]
        except Exception as exc:  # The decision is committed; report the workflow problem separately.
            workflow = f"not resumed: {type(exc).__name__}"
    with gateway_tx(user.pool) as cur:
        checkpoint(cur, user.tenant, user.app.settings.signing_key)
    return {**result, "workflow": workflow}


def _export(user: Session) -> dict:
    points = user.rows("SELECT body FROM checkpoints WHERE tenant_id = %s ORDER BY seq")
    return {"format": "tracekernel-audit-v1", "tenant_id": user.tenant, "records": user.chain(),
            "checkpoints": [p["body"] for p in points], "public_key": public_key_hex(user.app.settings.signing_key)}


def _verify(data: dict) -> dict:
    return verify_chain(data["records"], data["checkpoints"], data["public_key"], data["tenant_id"])


@app.get("/api/audit")
def audit(user: User) -> list[dict]:
    return [{"seq": r["seq"], "prev_hash": r["prev_hash"], "curr_hash": r["curr_hash"], "body": json.loads(r["body"])}
            for r in user.chain()]


@app.get("/api/audit/verify")
def verify(user: User) -> dict:
    data = _export(user)
    history = replay.verify_history(data["records"])
    return {**_verify(data), "replayed": len(history), "replay_mismatches": [h for h in history if not h["match"]],
            "head": data["records"][-1]["curr_hash"]}


@app.get("/api/audit/export")
def export(user: User) -> Response:
    return Response(json.dumps(_export(user), indent=1), media_type="application/json",
                    headers={"Content-Disposition": 'attachment; filename="tracekernel-audit.json"'})


@app.get("/api/audit/checkpoint")
def latest_checkpoint(user: User) -> dict:
    with gateway_tx(user.pool) as cur:
        return {"checkpoint": checkpoint(cur, user.tenant, user.app.settings.signing_key),
                "public_key": public_key_hex(user.app.settings.signing_key)}


class TamperIn(Strict):
    attack: Literal["edit", "delete", "truncate", "rewrite"]


@app.post("/api/audit/tamper-demo")
def tamper(body: TamperIn, user: User) -> dict:
    """Attack an in-memory copy and run the real verifier on it. The stored chain is untouched."""
    data = copy.deepcopy(_export(user))
    records = data["records"]
    if len(records) < 3 or not data["checkpoints"]:
        raise gateway.Conflict("run a scenario first so there is something to tamper with")
    target = 1
    if body.attack in ("edit", "rewrite"):
        text = records[target]["body"]
        records[target]["body"] = re.sub(r'"amount_minor":"(\d+)"', '"amount_minor":"1"', text, count=1)
        if records[target]["body"] == text:
            raise gateway.Conflict("nothing to edit in this chain")
    if body.attack == "delete":
        records.pop(target)
    if body.attack == "truncate":
        records.pop()
    if body.attack == "rewrite":
        prev = "0" * 64
        for r in records:
            r["prev_hash"] = prev
            r["body"] = canonical_bytes({**json.loads(r["body"]), "prev_hash": prev}).decode()
            prev = r["curr_hash"] = audit_hash(r["body"].encode())
    without = verify_chain(records, [], data["public_key"], user.tenant)
    return {"attack": body.attack, "with_checkpoints": _verify(data), "hash_chain_only": without}


@app.get("/api/policy")
def policy(user: User) -> dict:
    return user.rows("SELECT version, hash, body FROM policies WHERE tenant_id = %s AND active")[0]


class SequenceIn(Strict):
    policy: Policy


class DecisionIn(SequenceIn):
    seq: Annotated[int, Field(ge=1)]


@app.post("/api/replay/sequence")
def replay_sequence(body: SequenceIn, user: User) -> dict:
    return replay.what_if_sequence(user.chain(), body.policy.document())


@app.post("/api/replay/decision")
def replay_decision(body: DecisionIn, user: User) -> dict:
    chain = user.chain()
    if body.seq >= len(chain) or json.loads(chain[body.seq]["body"])["kind"] != "DECISION":
        raise LookupError(str(body.seq))
    return replay.what_if_decision(chain, body.seq, body.policy.document())


@app.get("/api/metrics")
def metrics(user: User) -> dict:
    counts = user.rows(
        "SELECT count(*) FILTER (WHERE status = 'EXECUTED') AS executed, "
        "count(*) FILTER (WHERE status = 'BLOCKED') AS blocked, "
        "count(*) FILTER (WHERE status = 'ESCALATED') AS waiting, "
        "count(*) FILTER (WHERE status = 'REJECTED') AS rejected FROM proposals WHERE tenant_id = %s")[0]
    latency = user.rows(
        "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY (body->>'tool_ms')::float) AS p50, "
        "percentile_cont(0.95) WITHIN GROUP (ORDER BY (body->>'tool_ms')::float) AS p95, count(*) AS samples "
        "FROM trace_events WHERE tenant_id = %s AND body->>'step' = 'decision' "
        "AND NOT (body->>'recovered')::boolean")[0]
    accounts = user.rows("SELECT id, name, currency, balance_minor, floor_minor FROM accounts "
                         "WHERE tenant_id = %s ORDER BY id")
    return {**counts, "gateway_ms": latency, "accounts": accounts}
