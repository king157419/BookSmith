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


def test_admin_model_page_says_what_runs(admin_client: Client):
    page = admin_client.get("/me/model").text
    assert "不用配，已经能用" in page
