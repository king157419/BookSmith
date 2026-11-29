"""失败的任务能"继续修改"、改动对比里的逐行意见、同一章重复提交时提醒。"""
import json

from app.tests.conftest import Client
from app.tests.test_web import member


def _tid(r) -> int:
    return int(r.headers["location"].rsplit("/", 1)[1])


def test_failed_task_can_continue_with_line_comments(admin_client: Client):
    c = admin_client
    m = member(c)
    tid = _tid(m.new_task(chapter=1))
    c.worker.run_once()
    branch = c.db.get_task(tid)["branch"]
    c.db.update_task(tid, status="failed", summary="## x\n\n❌ 需要人工处理：章节编译修复 3 次后仍失败。")

    page = m.get(f"/tasks/{tid}").text
    assert "这一轮没有完成" in page and "继续修改" in page and "章节编译修复 3 次后仍失败" in page

    comments = [{"file": "chapters/ch1/01.tex", "side": "new", "line": 12, "quote": "生成式 AI 是", "comment": "定义不准"}]
    r = m.post(f"/tasks/{tid}/reject", {"feedback": "", "line_comments": json.dumps(comments, ensure_ascii=False)})
    assert r.status_code == 303
    child = c.db.get_task(_tid(r))
    assert child["branch"] == branch and child["parent_id"] == tid and child["status"] == "queued"
    assert "`chapters/ch1/01.tex` 第 12 行：「生成式 AI 是」" in child["feedback"] and "定义不准" in child["feedback"]
    assert c.db.get_task(tid)["status"] == "rejected"


def test_continue_needs_some_feedback(admin_client: Client):
    c = admin_client
    m = member(c)
    tid = _tid(m.new_task())
    c.worker.run_once()
    r = m.post(f"/tasks/{tid}/reject", {"feedback": " ", "line_comments": "[]"})
    assert r.status_code == 303 and c.db.get_task(tid)["status"] == "awaiting_review"
    assert not c.db.child_tasks(tid)


def test_review_page_has_line_comment_buttons(admin_client: Client):
    c = admin_client
    m = member(c)
    tid = _tid(m.new_task())
    c.worker.run_once()
    page = m.get(f"/tasks/{tid}").text
    assert "写好了，等你审核" in page
    assert 'class="lc-add"' in page and 'data-side="new"' in page and "data-lc-form" in page


def test_duplicate_chapter_submission_is_flagged(admin_client: Client):
    c = admin_client
    m = member(c)
    first = _tid(m.new_task(kind="newchapter", title="第 16 章", request="写第 16 章", chapter=16))
    r = m.new_task(kind="newchapter", title="第 16 章又一次", request="写第 16 章", chapter=16)
    assert r.status_code == 409
    assert f"#{first}" in r.text and "我确认不是重复提交" in r.text
    assert len(c.db.list_tasks()) == 1
    # 别的章、别的类型不受影响
    assert m.new_task(kind="newchapter", title="第 15 章", request="写", chapter=15).status_code == 303
    assert m.new_task(kind="maintain", title="改 16 章", request="改", chapter=16).status_code == 303
    # 勾选确认后可以提交
    r = m.new_task(kind="newchapter", title="第 16 章另一节", request="写 16.4", chapter=16, confirm_dup=1)
    assert r.status_code == 303


def test_own_failed_task_is_suggested_instead_of_resubmitting(admin_client: Client):
    c = admin_client
    m = member(c)
    tid = _tid(m.new_task(chapter=3))
    c.worker.run_once()
    c.db.update_task(tid, status="failed")
    r = m.new_task(chapter=3)
    assert r.status_code == 409 and "继续修改" in r.text
