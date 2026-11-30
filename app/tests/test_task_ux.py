"""2026-11-30 用户试用反馈：任务顺序、章节号从标题认、长标题、排队提示、计划清单、zip 附件、管理员模型说明。"""
import io
import zipfile
from types import SimpleNamespace

from app.main import chapter_from_text
from app.pipelines.real.flow import PLAN_RULE, _unzip, task_header
from app.pipelines.base import Ctx
from app.tests.conftest import Client


def test_chapter_from_title():
    assert chapter_from_text("第六部分 主流应用系统落地开发 第 12 章 检索增强生成 RAG 系统开发 12.1 RAG") == 12
    assert chapter_from_text("编写6.1节 零样本/少样本提示") == 6
    assert chapter_from_text("12.3 检索策略、重排") == 12
    assert chapter_from_text("第1章表 1-6 换成最新型号") == 1
    for t in ("把 GPT-4.1 换成新的", "版本 2.5 的模型", "统一全书术语"):
        assert chapter_from_text(t) is None, t


def test_kind_order_and_nav(admin_client: Client):
    c = admin_client
    page = c.get("/tasks").text
    # 两种写书的在前，书周边的在后
    order = [page.index(f"/tasks/new?kind={k}") for k in ("maintain", "newchapter", "exercises", "slides")]
    assert order == sorted(order)
    form = c.get("/tasks/new").text
    order = [form.index(f'value="{k}"') for k in ("maintain", "newchapter", "exercises", "slides")]
    assert order == sorted(order)
    # 导航里不再有和「新建任务」按钮重复的「新建」；任务页旁边有书稿批注入口；首页铺满一屏
    assert '">新建</a>' not in page and "书稿批注</a>" in page and 'class="fit-page"' in page


def test_long_title_and_chapter_from_title(admin_client: Client):
    c = admin_client
    title = "第六部分 主流应用系统落地开发 第 12 章 检索增强生成 RAG 系统开发 " + "12.1 RAG 整体架构与适用场景 " * 8
    assert 100 < len(title) <= 300
    r = c.new_task(title=title, request="见附件")
    assert r.status_code == 303
    tid = int(r.headers["location"].rsplit("/", 1)[1])
    t = c.db.get_task(tid)
    assert t["title"] == title.strip() and t["params"]["chapter"] == 12
    # 习题没填章号、标题里也没有：要求填
    r = c.new_task(kind="exercises", title="出几道题", request="x")
    assert r.status_code == 400 and "章节号" in r.text


def test_queue_message_and_plan(admin_client: Client):
    c = admin_client
    r = c.new_task()
    tid = int(r.headers["location"].rsplit("/", 1)[1])
    page = c.get(f"/tasks/{tid}").text
    assert "马上开始" in page and "正在排队" not in page
    r2 = c.new_task(title="另一个", request="y", chapter=3)
    tid2 = int(r2.headers["location"].rsplit("/", 1)[1])
    assert "前面还有 1 个任务" in c.get(f"/tasks/{tid2}").text
    while c.worker.run_once():
        pass
    page = c.get(f"/tasks/{tid}").text
    # 假流水线发了计划：页面上是勾选清单，计划的 JSON 不进进度流水
    assert 'class="plan-completed">修改书稿' in page and "&#34;content&#34;" not in page
    # 进度在主栏，需求在侧栏
    assert page.index("progress-card") < page.index("req-card")


def test_prompt_asks_for_plan(tmp_path):
    ctx = Ctx(task={"id": 1, "title": "t", "branch": "agent/1-t", "request": "改", "params": {}},
              workdir=tmp_path, out_dir=tmp_path, log=lambda *_: None, cancelled=lambda: False)
    assert PLAN_RULE in task_header(SimpleNamespace(ctx=ctx, attachments_text=""), "维护")


def test_unzip_is_safe(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("textbook-writing/SKILL.md", "# skill")
        z.writestr("textbook-writing/references/style.md", "style")
        z.writestr("../evil.txt", "x")
        z.writestr("/abs.txt", "x")
    src = tmp_path / "a.zip"
    src.write_bytes(buf.getvalue())
    names = _unzip(src, tmp_path / "out")
    assert names == ["textbook-writing/SKILL.md", "textbook-writing/references/style.md"]
    assert not (tmp_path / "evil.txt").exists()
    assert (tmp_path / "out/textbook-writing/references/style.md").read_text() == "style"


def test_admin_no_longer_uses_server_key(admin_client: Client):
    """管理员没配模型时也用免费模型，不再花服务器 .env 里那把（管理员自己的）Key。"""
    import dataclasses
    c = admin_client
    c.worker.settings = dataclasses.replace(c.worker.settings, pipelines="real", shared_model_for="admin")
    tid = int(c.new_task().headers["location"].rsplit("/", 1)[1])
    while c.worker.run_once():
        pass
    msgs = [e["message"] for e in c.db.events_after(tid, 0)]
    assert any("免费" in m for m in msgs), msgs
    assert "OpenCode 免费模型" in c.get("/me/model").text or "免费" in c.get("/me/model").text


def test_model_picker(admin_client: Client):
    c = admin_client
    form = c.get("/tasks/new").text
    assert 'name="model"' in form and 'value="free"' in form
    r = c.new_task(model="free:opencode/glm-5.3-flash-free")
    tid = int(r.headers["location"].rsplit("/", 1)[1])
    assert c.db.get_task(tid)["params"]["model"] == "free:opencode/glm-5.3-flash-free"
    assert "glm-5.3-flash-free" in c.get(f"/tasks/{tid}").text
    r = c.new_task(title="另一个", model="mine:gpt-9")
    assert r.status_code == 400 and "模型" in r.text


def test_clean_summary_drops_noise():
    from app.render import clean_summary
    old = "\n".join([
        "## 维护 #15：第 12 章", "", "✅ 改稿完成：受影响章节编译通过，程序自检通过，全书编译通过。", "",
        "## 智能体的说明", "", "## 任务", "按目录整理第 12 章。", "",
        "## 改了什么", "| 文件 | 改动 |", "|---|---|", "| a.tex | x |", "",
        "## 没有改的（但相关）", "- 12.4 待写", "",
        "## 自检结果", "- 编译通过", "", "## 待人确认 / 拿不准的地方", "- 评估放哪", "",
        "## 提交", "`46734ea 重构`", "",
        "## 流水线自检（程序检查，不依赖模型自述）", "", "### 编译", "| 目标 |", "",
        "## 用量", "", "- DeepSeek 余额变化：0.81 元（8.64 → 7.83）", "- 联网检索：1 次"])
    s = clean_summary(old)
    for gone in ("维护 #15", "智能体的说明", "改了什么", "a.tex", "自检", "46734ea", "流水线", "余额"):
        assert gone not in s, gone
    for kept in ("✅ 改好了", "按目录整理第 12 章", "12.4 待写", "评估放哪", "## 用量", "联网检索"):
        assert kept in s, kept
    assert clean_summary(s) == s


def test_view_modes_markup(admin_client: Client):
    from app.main import view_event
    assert view_event({"level": "info", "message": "读 chapters/ch1/a.tex", "step": "写作"})["cls"] == "tool"
    assert view_event({"level": "info", "message": "开始执行", "step": "worker"})["cls"] == "info"
    e = view_event({"level": "info", "message": "booking 提交了任务", "step": "提交"})
    assert e["step"] == "新建" and "新建了任务" in e["message"]
    c = admin_client
    tid = int(c.new_task().headers["location"].rsplit("/", 1)[1])
    page = c.get(f"/tasks/{tid}").text
    assert 'data-view="thinking"' in page and 'data-view="verbose"' in page and "新建了任务" in page


def test_chapters_box_accepts_many(admin_client: Client):
    from app.main import chapters_from_text
    assert chapters_from_text("12、13") == [12, 13]
    assert chapters_from_text("第 12 章 和 第13章") == [12, 13]
    assert chapters_from_text("12.1 RAG 整体架构 Top 5 检索\n12.2 文档解析\n13.1 三种方法") == [12, 13]
    assert chapters_from_text("abc") == []
    c = admin_client
    toc = "12.1 RAG 整体架构与适用场景\n12.2 文档解析、分块\n13.1 微调概览"
    r = c.new_task(title="写第 12、13 章", chapter=toc)
    tid = int(r.headers["location"].rsplit("/", 1)[1])
    p = c.db.get_task(tid)["params"]
    assert p["chapter"] == 12 and p["chapters"] == [12, 13] and p["chapter_text"] == toc
    page = c.get(f"/tasks/{tid}").text
    assert "第 12、13 章" in page and "12.2 文档解析、分块" in page
    form = c.get("/tasks/new").text
    assert '<textarea name="chapter"' in form and "data-autogrow" in form
    assert c.new_task(title="x", chapter="没有数字").status_code == 400


def test_agent_header_has_chapters_and_toc(tmp_path):
    ctx = Ctx(task={"id": 1, "title": "t", "branch": "b", "request": "写",
                    "params": {"chapter": 12, "chapters": [12, 13], "chapter_text": "13.1 微调概览", "model": "free"}},
              workdir=tmp_path, out_dir=tmp_path, log=lambda *_: None, cancelled=lambda: False)
    head = task_header(SimpleNamespace(ctx=ctx, attachments_text=""), "写新内容")
    assert "第 12、13 章" in head and "13.1 微调概览" in head and "model=" not in head


def test_opencode_asks_for_thinking():
    from pathlib import Path
    import app.pipelines.real.opencode_runner as r
    assert '"--thinking"' in Path(r.__file__).read_text(encoding="utf-8")


def test_agent_words_render_markdown(admin_client: Client):
    c = admin_client
    tid = int(c.new_task().headers["location"].rsplit("/", 1)[1])
    c.db.add_event(tid, "写作", "## 做了什么\n- 把 **12.2** 改成对比表\n\n<script>alert(1)</script>", "say")
    c.db.add_event(tid, "写作", "先看 `02-naive.tex` 的结构", "think")
    page = c.get(f"/tasks/{tid}").text
    assert '<div class="md ev-md"><h2>做了什么</h2>' in page and "<strong>12.2</strong>" in page
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page
    assert "<code>02-naive.tex</code>" in page
