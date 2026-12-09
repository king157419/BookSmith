"""流水线接口（docs/04-架构与接口.md「流水线接口」）与注册表。

写一条真实流水线只需要：
1. 实现一个类，带 `kind` 属性和 `run(ctx) -> Result` 方法；
2. 在 `app/pipelines/real.py`（或 real/ 包）里放一个模块级列表 `PIPELINES = [MaintainPipeline(), ...]`；
3. 设环境变量 `BOOKSMITH_PIPELINES=real`。

worker 负责的事（流水线不用管）：
- 建分支和 worktree（ctx.workdir 已经检出 `agent/<id>-<slug>`），打回的子任务沿用同一分支；
- 运行结束后把 worktree 里没提交的改动自动提交一次；
- status 为 awaiting_review 时，生成相对 master 的 `changes.diff` 产物（流水线不必自己出 diff）；
- 把 Result.artifacts 里不在 out_dir 下的文件复制进 out_dir 再登记；
- 捕获异常（记为 failed）、处理取消、合并后清理 worktree；
- 整个任务的总时限（ctx.deadline，到点 ctx.cancelled() 变真，记为失败、保留分支）；
- 续做的子任务开工前把最新主干合进分支（冲突说明放在 task["merge_note"]，task_header 会带上）。

流水线要做的事：
- 在 ctx.workdir 里改书稿并 git 提交（可用 `app.bookrepo.BookRepo.commit_all`）；
- 产物（PDF/PPTX/MD…）写进 ctx.out_dir；
- 用 ctx.log(step, message) 汇报进度（网页实时显示），长循环里经常检查 ctx.cancelled()；
- 返回 Result。status='awaiting_outline' 时，summary 就是大纲草稿（Markdown），
  用户确认/修改后 ctx.task["outline"] 会是确认后的大纲，任务重新排队再次调用 run。

ctx.task 是 tasks 表一行转成的 dict，另加 `params`（已解析的 params_json），
其中 `params["attachments"]` 是上传附件列表 [{"name","path","size"}]。
打回产生的子任务：`task["parent_id"]` 指向原任务，`task["feedback"]` 是审核意见，
`task["outline"]` 沿用原任务的大纲。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol, runtime_checkable

RESULT_STATUSES = ("awaiting_review", "awaiting_outline", "failed")


@dataclass
class Ctx:
    task: dict                         # tasks 表一行（含 params、outline、feedback）
    workdir: Path                      # 本任务专用的书稿 git worktree（分支 agent/<id>-<slug>）
    out_dir: Path                      # 本任务产物目录（DATA_DIR/tasks/<id>/）
    log: Callable[..., None]           # log(step, message[, level])；level 见 OpenCodeRunner._emit
    cancelled: Callable[[], bool]
    # 提交人自己的模型（app/model_creds.py 的凭据 dict）；None 表示用服务器 .env 里的模型
    model: dict | None = None
    # 账号登录（ChatGPT）运行后令牌会轮换：OpenCodeRunner 用它把新的 auth 条目存回去
    save_model: Callable[[dict], None] | None = None
    # 章节分工：提交人能改的章号；None 表示不受限制（管理员，或没有分工表）
    allowed_chapters: list[int] | None = None
    # 智能体的计划（OpenCode 的 todowrite）：[{"content": "…", "status": "pending|in_progress|completed|cancelled"}]，
    # 网页任务页顶部实时显示成勾选清单
    plan: Callable[[list[dict]], None] | None = None
    # 整个任务的截止时间（time.time() 秒）；None 表示不限。到点后 ctx.cancelled() 返回真，
    # 正在跑的编译/智能体被杀掉；快到点时 OpenCodeRunner 不再开新会话（抛 TaskTimedOut）
    deadline: float | None = None
    # True：没有提交人自己的模型时绝不回退到服务器 .env 里的 Key（worker 总是设 True）
    forbid_server_model: bool = False


@dataclass
class Result:
    status: str                        # 'awaiting_review' | 'awaiting_outline' | 'failed'
    summary: str                       # 给人看的"改了什么、为什么、自检结果"（Markdown）
    artifacts: list[dict] = field(default_factory=list)   # [{"name","path","kind"}]
    cost: dict | None = None           # 可选：模型用量（词元、花费），worker 写入 tasks.cost_json


@runtime_checkable
class Pipeline(Protocol):
    kind: str

    def run(self, ctx: Ctx) -> Result: ...


class PipelineCancelled(Exception):
    """流水线发现 ctx.cancelled() 为真时可以抛这个异常，worker 会把任务记为已取消。"""


class TaskTimedOut(PipelineCancelled):
    """整个任务到了总时限（或剩下的时间不够再开一个智能体会话）。worker 记为失败、保留分支。"""


# ---------------- 注册表 ----------------
_REGISTRY: dict[str, Pipeline] = {}


def register(pipeline: Pipeline) -> Pipeline:
    if not getattr(pipeline, "kind", None):
        raise ValueError("pipeline 缺少 kind")
    _REGISTRY[pipeline.kind] = pipeline
    return pipeline


def get_pipeline(kind: str) -> Pipeline | None:
    return _REGISTRY.get(kind)


def registered_kinds() -> list[str]:
    return sorted(_REGISTRY)


def clear_registry() -> None:
    _REGISTRY.clear()
