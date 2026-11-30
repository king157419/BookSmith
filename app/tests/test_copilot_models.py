"""Copilot 账号只能用它开通的模型：登录时查、选模型时校验、跑任务前再查一次并自动换。"""
from app import model_creds, worker as worker_mod
from app.tests.conftest import Client
from app.tests.test_web import member


def _m(id_, picker=True, tools=True, state="enabled"):
    return {"id": id_, "model_picker_enabled": picker, "policy": {"state": state},
            "capabilities": {"limits": {"max_output_tokens": 1000, "max_prompt_tokens": 1000},
                             "supports": {"tool_calls": tools}}}


def test_copilot_models_filters_like_opencode(monkeypatch):
    data = {"data": [_m("gpt-4.1"), _m("claude-sonnet-5.5", picker=False), _m("gpt-5.4", state="disabled"),
                     _m("text-embedding", tools=False), _m("gpt-5.4-mini")]}
    monkeypatch.setattr(model_creds, "_http", lambda *a, **k: (200, data))
    assert model_creds.copilot_models("t") == ["gpt-4.1", "gpt-5.4-mini"]
    monkeypatch.setattr(model_creds, "_http", lambda *a, **k: (401, {"message": "Bad credentials"}))
    assert model_creds.copilot_models("t") == []

    def down(*a, **k):
        raise model_creds.CredError("连不上")
    monkeypatch.setattr(model_creds, "_http", down)
    assert model_creds.copilot_models("t") is None
    assert model_creds.pick_copilot_model(["gpt-4.1", "gpt-5.4"]) == "gpt-5.4"
    assert model_creds.pick_copilot_model(["gpt-4.1"], "gpt-4.1") == "gpt-4.1"
    assert model_creds.pick_copilot_model([]) is None


def test_login_offers_only_available_models(admin_client: Client, monkeypatch):
    m = member(admin_client)
    monkeypatch.setattr(model_creds, "device_start", lambda kind: {
        "kind": kind, "user_code": "ABCD-1234", "verify_url": "https://github.com/login/device",
        "device_code": "dc", "interval": 0, "expires_at": 9e12})
    monkeypatch.setattr(model_creds, "device_poll", lambda flow: {
        "mode": "copilot", "provider": "github-copilot", "account": "octo",
        "auth": {"type": "oauth", "refresh": "gho_x_token_1", "access": "gho_x_token_1", "expires": 0}})
    monkeypatch.setattr(model_creds, "copilot_models", lambda tok: ["gpt-4.1", "gpt-5.4-mini"])
    m.post("/me/model/login/copilot")
    assert m.get("/api/me/model/poll").json()["state"] == "done"
    uid = admin_client.db.get_user_by_name("teacher")["id"]
    cred = admin_client.worker.creds.get(uid)
    assert cred["model"] == "github-copilot/gpt-5.4-mini" and cred["available"] == ["gpt-4.1", "gpt-5.4-mini"]
    page = m.get("/me/model").text
    assert '<option value="claude-sonnet-5.5"' not in page and "实际开通的模型" in page
    r = m.post("/me/model/choose", {"model_id": "claude-sonnet-5.5"}, follow_redirects=True)
    assert "用不了 claude-sonnet-5.5" in r.text
    assert admin_client.worker.creds.get(uid)["model"] == "github-copilot/gpt-5.4-mini"


def _copilot_member(c: Client, model="github-copilot/claude-sonnet-5.5"):
    m = member(c)
    uid = c.db.get_user_by_name("teacher")["id"]
    c.worker.creds.save(uid, {"mode": "copilot", "provider": "github-copilot", "account": "octo", "model": model,
                                 "auth": {"type": "oauth", "refresh": "gho_y_token_2", "access": "gho_y_token_2",
                                          "expires": 0}})
    return m, uid


def test_worker_switches_to_available_copilot_model(admin_client: Client, monkeypatch):
    c = admin_client
    m, uid = _copilot_member(c)
    monkeypatch.setattr(worker_mod, "copilot_models", lambda tok: ["gpt-4.1", "gpt-5.4"])
    tid = int(m.new_task().headers["location"].rsplit("/", 1)[1])
    c.worker.run_once()
    msgs = [e["message"] for e in c.db.events_after(tid, 0)]
    assert any("用不了 claude-sonnet-5.5，改用 gpt-5.4" in x for x in msgs)
    assert c.worker.creds.get(uid)["model"] == "github-copilot/gpt-5.4"


def test_worker_fails_clearly_without_copilot(admin_client: Client, monkeypatch):
    c = admin_client
    m, uid = _copilot_member(c)
    monkeypatch.setattr(worker_mod, "copilot_models", lambda tok: [])
    tid = int(m.new_task().headers["location"].rsplit("/", 1)[1])
    c.worker.run_once()
    t = c.db.get_task(tid)
    assert t["status"] == "failed" and "没有可用的 Copilot 模型" in (t["summary"] or "")
