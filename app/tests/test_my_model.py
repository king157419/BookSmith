"""每人自己的模型（自带 Key / 账号登录）和 PDF 选中批注。"""
import json
import os
from pathlib import Path

from app import model_creds
from app.pipelines.base import Ctx
from app.pipelines.real.common import mask
from app.pipelines.real.opencode_runner import OpenCodeRunner, RunResult
from app.tests.conftest import Client
from app.tests.test_web import member


def _ctx(tmp_path, cred=None, saved=None):
    return Ctx(task={}, workdir=tmp_path, out_dir=tmp_path, log=lambda *_: None, cancelled=lambda: False,
               model=cred, save_model=(saved.append if saved is not None else None))


# ------------------------------------------------------------------ runner
def test_runner_uses_members_own_key(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOKSMITH_MODEL_API_KEY", "server-admin-key-123")
    monkeypatch.setenv("BOOKSMITH_OPENCODE_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("BOOKSMITH_OPENCODE_CONFIG", raising=False)
    cred = model_creds.build_key_cred("kimi", "kimi-k2", "sk-member-own-key-9876")
    runner = OpenCodeRunner(_ctx(tmp_path, cred))
    assert runner.model == "byok/kimi-k2" and runner.api_key == "sk-member-own-key-9876"

    def call(prompt, title, files, step, env):
        cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        prov = cfg["provider"]["byok"]
        assert prov["npm"] == "@ai-sdk/openai-compatible" and "kimi-k2" in prov["models"]
        assert prov["options"]["baseURL"] == "https://api.moonshot.cn/v1"
        assert Path(prov["options"]["apiKey"][6:-1]).read_text(encoding="utf-8") == "sk-member-own-key-9876"
        assert env.get("OPENCODE_DISABLE_DEFAULT_PLUGINS") == "1"
        assert "server-admin-key-123" not in json.dumps(env)
        return RunResult(ok=True)

    monkeypatch.setattr(runner, "_run_once", call)
    assert runner.run("hi", title="t").ok
    assert "sk-member-own-key-9876" not in mask("key=sk-member-own-key-9876")


def test_runner_chatgpt_login_saves_rotated_token(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOKSMITH_OPENCODE_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("BOOKSMITH_OPENCODE_CONFIG", raising=False)
    cred = {"mode": "chatgpt", "provider": "openai", "model": "openai/gpt-5.4", "account": "a@b.c",
            "auth": {"type": "oauth", "refresh": "old-refresh-token-1", "access": "old-access-token-1",
                     "expires": 1, "accountId": "acc"}}
    saved = []
    runner = OpenCodeRunner(_ctx(tmp_path, cred, saved))
    auth_file = tmp_path / "home" / ".local" / "share" / "opencode" / "auth.json"

    def call(prompt, title, files, step, env):
        cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        assert cfg == {"model": "openai/gpt-5.4", "small_model": "openai/gpt-5.4"}
        assert "OPENCODE_DISABLE_DEFAULT_PLUGINS" not in env      # 登录插件必须加载
        data = json.loads(auth_file.read_text(encoding="utf-8"))
        assert data == {"openai": cred["auth"]}
        if os.name == "posix":
            assert auth_file.stat().st_mode & 0o777 == 0o600
        # 模拟 OpenCode 刷新令牌并写回
        data["openai"] = {**data["openai"], "refresh": "new-refresh-token-2", "access": "new-access-token-2"}
        auth_file.write_text(json.dumps(data), encoding="utf-8")
        return RunResult(ok=True)

    monkeypatch.setattr(runner, "_run_once", call)
    assert runner.run("hi", title="t").ok
    assert not auth_file.exists()
    assert saved and saved[-1]["auth"]["refresh"] == "new-refresh-token-2"
    assert "***" in mask("x new-refresh-token-2 old-access-token-1")


def test_runner_removes_stale_auth_for_key_runs(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOKSMITH_OPENCODE_HOME", str(tmp_path / "home"))
    auth_file = tmp_path / "home" / ".local" / "share" / "opencode" / "auth.json"
    auth_file.parent.mkdir(parents=True)
    auth_file.write_text('{"openai": {"type": "oauth"}}', encoding="utf-8")
    runner = OpenCodeRunner(_ctx(tmp_path, model_creds.build_key_cred("deepseek", "", "sk-abcdefgh1234")))
    assert runner.model == "deepseek/deepseek-flash"

    def call(prompt, title, files, step, env):
        assert not auth_file.exists()
        return RunResult(ok=True)

    monkeypatch.setattr(runner, "_run_once", call)
    assert runner.run("hi", title="t").ok


# ------------------------------------------------------------------ 网页
def test_member_must_configure_model_when_real(admin_client: Client, monkeypatch):
    c = admin_client
    m = member(c)
    c.app.state.settings.pipelines = "real"          # 只检查策略；这里不跑任务
    c.app.state.settings.member_default_model = ""   # 关掉免费兜底：成员必须自己配
    r = m.new_task()
    assert r.status_code == 400 and "我的模型" in r.text
    assert "还没有配置自己的模型" in m.get("/tasks/new").text
    # 管理员没配也一样：任何情况下都不用服务器的 Key 垫付（和 worker 一致）
    assert c.new_task().status_code == 400
    c.app.state.settings.shared_model_for = "all"     # 老的「全员共用服务器模型」开关也不再放行
    assert m.new_task().status_code == 400
    assert "服务器" not in m.get("/me/model").text.split("还没配")[1][:80]
    c.app.state.settings.shared_model_for = "admin"

    monkeypatch.setattr(model_creds, "test_key", lambda cred: "测试通过")
    r = m.post("/me/model/key", {"preset": "deepseek", "model_id": "", "api_key": "sk-member-secret-4321"})
    assert r.status_code == 303
    page = m.get("/me/model").text
    assert "4321" in page and "sk-member-secret-4321" not in page
    uid = c.db.get_user_by_name("teacher")["id"]
    f = c.app.state.settings.credentials_dir / f"{uid}.json"
    assert json.loads(f.read_text(encoding="utf-8"))["api_key"] == "sk-member-secret-4321"
    if os.name == "posix":
        assert f.stat().st_mode & 0o777 == 0o600
    assert m.new_task().status_code == 303
    # 别人看不到
    assert "4321" not in c.get("/me/model").text
    # 删除
    assert m.post("/me/model/delete").status_code == 303 and not f.exists()


def test_bad_key_is_not_saved(admin_client: Client, monkeypatch):
    m = member(admin_client)

    def fail(cred):
        raise model_creds.CredError("Key 无效或没有权限（401）")

    monkeypatch.setattr(model_creds, "test_key", fail)
    r = m.post("/me/model/key", {"preset": "kimi", "model_id": "", "api_key": "sk-wrong-key-0000"})
    assert r.status_code == 400 and "Key 无效" in r.text and "sk-wrong-key-0000" not in r.text
    assert not list(admin_client.app.state.settings.credentials_dir.glob("*.json"))


def test_device_login_flow(admin_client: Client, monkeypatch):
    m = member(admin_client)
    monkeypatch.setattr(model_creds, "device_start", lambda kind: {
        "kind": kind, "user_code": "ABCD-1234", "verify_url": "https://github.com/login/device",
        "device_code": "dc", "interval": 0, "expires_at": 9e12})
    answers = [None, {"mode": "copilot", "provider": "github-copilot", "account": "octo",
                      "auth": {"type": "oauth", "refresh": "gho_secret_token_x", "access": "gho_secret_token_x", "expires": 0}}]
    monkeypatch.setattr(model_creds, "device_poll", lambda flow: answers.pop(0))
    monkeypatch.setattr(model_creds, "copilot_models", lambda tok: None)  # 不联网
    assert m.post("/me/model/login/copilot").status_code == 303
    page = m.get("/me/model").text
    assert "ABCD-1234" in page and "data-device-poll" in page
    assert m.get("/api/me/model/poll").json()["state"] == "pending"
    d = m.get("/api/me/model/poll").json()
    assert d["state"] == "done" and "octo" in d["message"]
    page = m.get("/me/model").text
    assert "GitHub Copilot（octo）" in page and "gho_secret_token_x" not in page
    assert m.post("/me/model/choose", {"model_id": "gpt-5.4"}).status_code == 303
    uid = admin_client.db.get_user_by_name("teacher")["id"]
    assert admin_client.app.state.settings.credentials_dir.joinpath(f"{uid}.json").read_text(encoding="utf-8").count("github-copilot/gpt-5.4") == 1


# ------------------------------------------------------------------ 批注
def test_annotations_on_task_pdf(admin_client: Client):
    c = admin_client
    tid = int(c.new_task().headers["location"].rsplit("/", 1)[1])
    c.worker.run_once()
    pdf = next(a for a in c.db.list_artifacts(tid) if a["kind"] == "pdf")
    api = f"/api/artifacts/{pdf['id']}/annotations"
    m = member(c)
    r = m.post(api, {"page": "3", "quote": "Transformer  由 编码器 组成", "comment": "这里少了解码器",
                     "rects": json.dumps([[0.1, 0.2, 0.5, 0.03]])})
    assert r.status_code == 200, r.text
    ann = r.json()["annotation"]
    assert ann["page"] == 3 and ann["quote"] == "Transformer 由 编码器 组成" and ann["can_delete"]
    # 所有人都能看到
    lst = c.get(api).json()["annotations"]
    assert len(lst) == 1 and lst[0]["username"] == "teacher"
    # 别的成员不能删，管理员可以
    m2 = member(c, "student2", "student-pass-2")
    assert m2.post(f"/api/annotations/{ann['id']}/delete").status_code == 403
    # 改批注状态只许作者、对应章负责人、管理员（2026-12 修：以前任何人都能改）
    assert m2.post(f"/api/annotations/{ann['id']}/resolve").status_code == 403
    assert m.post(f"/api/annotations/{ann['id']}/resolve").json()["status"] == "resolved"
    # 校验
    assert m.post(api, {"page": "0", "quote": "x", "comment": "y", "rects": "[]"}).status_code == 400
    assert m.post(api, {"page": "1", "quote": "x", "comment": "", "rects": "[]"}).status_code == 400
    assert m.post(api, {"page": "1", "comment": "y"}, csrf=False).status_code == 403
    anon = Client(__import__("fastapi.testclient", fromlist=["TestClient"]).TestClient(c.app), c.app)
    assert anon.get(api).status_code == 401
    assert c.post(f"/api/annotations/{ann['id']}/delete").status_code == 200
    assert c.get(api).json()["annotations"] == []


def test_book_page_and_annotations_to_task(admin_client: Client):
    c = admin_client
    assert "还没有可以批注的全书" in c.get("/book").text
    tid = int(c.new_task().headers["location"].rsplit("/", 1)[1])
    c.worker.run_once()
    out = c.app.state.settings.tasks_dir / str(tid) / "全书.pdf"
    out.write_bytes(b"%PDF-1.4 fake book")
    aid = c.db.add_artifact(tid, "全书.pdf", str(out), "pdf")
    c.db.update_task(tid, status="merged")
    m = member(c)
    page = m.get("/book").text
    assert "data-pdfv" in page and f"artifacts/{aid}" in page and 'data-mode="book"' in page
    ids = [m.post(f"/api/artifacts/{aid}/annotations",
                  {"page": str(p), "quote": q, "comment": cm, "rects": "[]"}).json()["annotation"]["id"]
           for p, q, cm in [(12, "参数量 175B", "改成最新数据"), (30, "图 5-2", "框重叠了")]]
    form = m.get(f"/tasks/new?ann={ids[0]},{ids[1]}").text
    assert "第 12 页「参数量 175B」：改成最新数据（teacher）" in form and "annotation_ids" in form
    r = m.new_task(title="按批注修改书稿", request="见批注", annotation_ids=f"{ids[0]},{ids[1]}")
    assert r.status_code == 303
    new_tid = int(r.headers["location"].rsplit("/", 1)[1])
    lst = m.get(f"/api/artifacts/{aid}/annotations").json()["annotations"]
    assert {a["status"] for a in lst} == {"used"} and {a["used_in_task"] for a in lst} == {new_tid}


def test_member_falls_back_to_free_model(admin_client: Client):
    c = admin_client
    m = member(c)
    c.app.state.settings.pipelines = "real"
    assert c.app.state.settings.member_default_model == "opencode/deepseek-v4.1-flash-free"
    page = m.get("/me/model").text
    assert "先用免费模型" in page and "deepseek-v4.1-flash-free" in page
    assert "还没有配置自己的模型" not in m.get("/tasks/new").text
    assert m.new_task().status_code == 303


def test_runner_free_model_needs_no_key(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOKSMITH_MODEL_API_KEY", "server-admin-key-123")
    monkeypatch.setenv("BOOKSMITH_OPENCODE_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("BOOKSMITH_OPENCODE_CONFIG", raising=False)
    cred = model_creds.free_cred("opencode/deepseek-v4.1-flash-free")
    assert model_creds.describe(cred) == "OpenCode 免费模型 · deepseek-v4.1-flash-free"
    runner = OpenCodeRunner(_ctx(tmp_path, cred))
    assert runner.model == "opencode/deepseek-v4.1-flash-free" and runner.api_key == ""

    def call(prompt, title, files, step, env):
        cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        assert cfg["model"] == "opencode/deepseek-v4.1-flash-free"
        assert "apiKey" not in json.dumps(cfg) and "server-admin-key-123" not in json.dumps(env)
        return RunResult(ok=True)

    monkeypatch.setattr(runner, "_run_once", call)
    assert runner.run("hi", title="t").ok


def test_free_model_fails_over_when_silent(tmp_path, monkeypatch):
    from app.pipelines.real import opencode_runner as R
    monkeypatch.setenv("BOOKSMITH_OPENCODE_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("BOOKSMITH_OPENCODE_CONFIG", raising=False)
    monkeypatch.delenv("BOOKSMITH_FREE_MODELS", raising=False)
    monkeypatch.setattr(R.time, "sleep", lambda s: None)
    R._FREE_PREF.update(model=None, until=0.0)
    logs = []
    ctx = Ctx(task={}, workdir=tmp_path, out_dir=tmp_path, log=lambda st, m: logs.append(m), cancelled=lambda: False,
              model=model_creds.free_cred("opencode/deepseek-v4.1-flash-free"))
    runner = OpenCodeRunner(ctx)
    tried = []

    def call(prompt, title, files, step, env):
        tried.append(json.loads(env["OPENCODE_CONFIG_CONTENT"])["model"])
        if len(tried) == 1:                      # 第一个不响应
            return RunResult(ok=False, no_response=True, error="180s 内模型没有任何响应")
        if len(tried) == 2:                      # 第二个一开口就报服务器错误
            return RunResult(ok=False, steps=0, error="Unexpected server error")
        return RunResult(ok=True, steps=3)

    monkeypatch.setattr(runner, "_run_once", call)
    r = runner.run("hi", title="t", retries=0)   # 换模型不占重试次数
    assert r.ok and tried == ["opencode/deepseek-v4.1-flash-free", "opencode/glm-5.3-flash-free",
                              "opencode/nemotron-3.5-lightning-free"]
    assert any("换成 glm-5.3-flash-free" in m for m in logs)
    # 30 分钟内的新任务直接从能用的模型开始
    assert OpenCodeRunner(ctx).model == "opencode/nemotron-3.5-lightning-free"
    R._FREE_PREF.update(model=None, until=0.0)
    # 全部不响应：给出明确提示并失败
    runner2 = OpenCodeRunner(ctx)
    monkeypatch.setattr(runner2, "_run_once",
                        lambda *a: RunResult(ok=False, no_response=True, error="没有响应"))
    assert not runner2.run("hi", title="t", retries=0).ok
    assert any("所有免费模型都没有响应" in m for m in logs)
