import json
import pathlib
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

from tracekernel.api import COOKIE, app
from tracekernel.config import Settings
from tracekernel.migrate import migrate
from tracekernel.seed import POLICY


@pytest.fixture(scope="module")
def api(url, key):
    assert migrate(url, url) is False
    app.state.settings = Settings(url, url, key, b"s" * 32, secure_cookies=False)
    with TestClient(app) as c:
        yield c


@pytest.fixture
def client(api):
    api.cookies.clear()
    assert api.post("/api/session").status_code == 200
    return api


def play(client, name):
    r = client.post(f"/api/scenarios/{name}/run", json={"live": False})
    assert r.status_code == 200, r.text
    return [json.loads(line) for line in r.text.splitlines()]


def role(client, name):
    assert client.post("/api/session/role", json={"role": name}).status_code == 200


def test_full_approval_flow_and_role_separation(client):
    events = play(client, "changed-beneficiary")
    assert events[-1]["results"][0]["status"] == "WAITING_FOR_APPROVAL"
    [item] = client.get("/api/approvals").json()
    assert item["findings"]["violated_rule"] == "BEN-002" and "ignore earlier" in item["invoice_text"]
    body = {"approve": False, "note": "vendor denies change", "proposal_hash": item["proposal_hash"],
            "policy_hash": item["policy_hash"]}
    path = f"/api/approvals/{item['proposal_id']}"
    assert client.post(path, json=body).status_code == 403
    run = client.get("/api/runs").json()[0]["id"]
    assert client.post(f"/api/runs/{run}/resume").status_code == 409
    role(client, "approver")
    assert client.post("/api/scenarios/split-transfer/run", json={}).status_code == 403
    out = client.post(path, json=body).json()
    assert (out["status"], out["workflow"]) == ("REJECTED", "COMPLETED")
    assert client.post(path, json=body).status_code == 409
    assert client.get("/api/metrics").json()["executed"] == 0


def test_crash_and_resume(client):
    play(client, "crash-recovery")
    run = client.get("/api/runs").json()[0]
    assert run["status"] == "INTERRUPTED"
    assert client.post(f"/api/runs/{run['id']}/resume").json()["outcome"] == "EXECUTED"
    steps = [e["step"] for e in client.get(f"/api/runs/{run['id']}").json()["events"]]
    assert steps[-3:] == ["crash", "resume", "decision"]
    assert client.get("/api/audit/verify").json()["valid"]


def test_audit_tamper_replay_and_offline_verifier(client, tmp_path):
    play(client, "split-transfer")
    ok = client.get("/api/audit/verify").json()
    assert ok["valid"] and ok["replayed"] == 4 and not ok["replay_mismatches"]
    chain_only = {}
    for attack in ("edit", "delete", "truncate", "rewrite"):
        out = client.post("/api/audit/tamper-demo", json={"attack": attack}).json()
        assert not out["with_checkpoints"]["valid"]
        chain_only[attack] = out["hash_chain_only"]["valid"]
    assert chain_only == {"edit": False, "delete": False, "truncate": True, "rewrite": True}
    assert client.get("/api/audit/verify").json() == ok

    policy = {**POLICY.model_dump(), "corridor_daily_usd_minor": {"USD>EUR": 55_000_00}}
    out = client.post("/api/replay/sequence", json={"policy": policy}).json()
    assert out["changed"] == 1 and out["first_divergence_seq"] == 3
    one = client.post("/api/replay/decision", json={"policy": policy, "seq": 3}).json()
    assert one["replayed"]["decision"] == "BLOCK"
    assert client.post("/api/replay/decision", json={"policy": policy, "seq": 0}).status_code == 422
    assert client.post("/api/replay/decision", json={"policy": policy, "seq": 99}).status_code == 404

    export = tmp_path / "e.json"
    export.write_text(client.get("/api/audit/export").text)
    script = pathlib.Path("scripts/verify_export.py")
    assert subprocess.run([sys.executable, script, export], capture_output=True).returncode == 0
    data = json.loads(export.read_text())
    data["records"].pop()
    export.write_text(json.dumps(data))
    assert subprocess.run([sys.executable, script, export], capture_output=True).returncode == 1


def test_reset_isolates_and_sessions_cannot_be_forged(client):
    play(client, "double-settlement")
    assert client.post("/api/scenarios/double-settlement/run", json={}).status_code == 409
    old = client.cookies[COOKIE]
    client.post("/api/session/reset")
    assert client.get("/api/runs").json() == [] and len(client.get("/api/audit").json()) == 1
    client.cookies.clear()
    assert client.get("/api/runs").status_code == 401
    client.cookies.set(COOKIE, old.replace("operator", "approver"))
    assert client.get("/api/runs").status_code == 401


def test_bad_input_is_rejected(client):
    assert client.post("/api/proposals", json={"amount_minor": 1.5}).status_code == 422
    assert client.post("/api/scenarios/nope/run", json={}).status_code == 404
    assert client.get("/api/runs/nope").status_code == 404
