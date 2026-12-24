# Studio 只读审计

## A. 事实清单

### 1. 后端 `port/src/freehand/studio.py`（3135 行）
- 顶层函数/类：`_clip:344`、`_int:349`、`_clock:357`、`_chinese:364`、`_t:368`、`_clean_autopilot:372`、`_workspace_entries:444`、`_doing_text:476`、`class Studio:496`。
- 进入验收：worker turn 结束 `_task_turn_finished:1432-1452` 置 `status=review`、`review_pending=True` 并入队 review；`_run_review:1832-1876`，无结论按 `review_retries` 自动重验；手工 `review_task:2920-2931`。
- review 三分支：接受 `_tool_accept:2333-2352`（review/doing→done，写 `review_note`，触发 autopilot merge）；继续 `_tool_continue:2354-2376`（仅 review，向 worker 会话 `_send_to:2366` 后→doing、`review_pending=False`）；退回 `_tool_return:2378-2391`（review/doing→todo，清 `worker`/`turn_open`、`review_note=reason`）。
- 调度器：`_dispatch:1530-1574`；上限取 `settings.concurrency`（默认 2，范围 `MIN/MAX_CONCURRENCY=1/6`：`studio.py:47,531,558`）；`running` 只数 doing，`busy_workers` 含 doing/review，`slots=limit-running`；todo 按 priority/seq 排序，跳过 `_blocked_by`，优先 assignee→依赖任务的 worker→空闲 worker；`_enqueue_locked:1458-1466` 按 chat/group/secretary/review/pm/brief 优先级排队。
- 依赖/after：`_blocked_by:680-683` 只阻塞仍存在且非 done 的 `depends_on`；`_tool_propose:2173-2189` 校验 `after` 索引；`_create_plan_locked:2134-2152` 把 `after` 映射为前序任务 id 并合并已有 `depends_on`；`_check_cycles_locked:707-719` 环检测；`_dep_lines_locked:720-729` 把已完成依赖摘要交给 worker。
- worker 状态/落盘/快照：持久化只存 `state.workers[*].session`（`_load:617-619`、`_save:628-632`）；运行时 `worker_live:513` 由 `_worker_states:1487-1528` 算 idle/running/review/queued/offline；快照 `snapshot:2581-2696`，`_worker_view:2522-2533` 输出 `id/name/group/group_name/state/task_id/tasks/steps/cost/doing`，任务附 `blocked_by`（2604），`concurrency:2662-2664`，`iteration.blocked` 统计 `todo` 且阻塞数（2612-2618）。

### 2. 前端 `port/src/freehand/web/studio.js`（2008 行）/ `studio.css`（362 行）
- 主要渲染：`build:84`、`drawBar:237`、`drawTeam:296`、`drawBoard:402`、`drawGitView:447`、`taskCard:509`、`drawSupervisor:763`、`drawMonitor:1027`、`drawAutopilot:1097`、`drawSettings:1315`、`drawApprovals:1536`、`drawGroupChat:1680`、`drawFeed:1708`、`drawHistory:1793`、`apply:1856`、`render:1907`。
- 点击/提交/轮询入口：add-task submit `studio.js:188`、`submitAddTask:370`、`act:1778`、`sendChat:1758`、各 change 监听 1110-1252/1347-1435、`poll:1947-1958`（`/api/studio/state?since=`，1200ms/6000ms）、`openStudio:1960`、`closeStudio:1973`、`init:1982`、nav `1985`、Esc `1994`、语言变更 `MutationObserver:2001-2002`。
- 字段核对：前端读 `concurrency` 239-246、`tasks` 417-438、`team.workers` 342-357/618/1048-1052、`blocked_by/depends_on` 525-567、`approval.tasks[].after` 1569；`WORKER_STATES:27-28` 与后端五种 state 一致，未见明显字段名不一致。注意 `studio.js:469` 的 `w.task_status` 读的是 `git.worktrees[]`（后端 `_read_git_info:1350` 提供），不是 `_worker_view`。CSS 均为 `.stu-*` 选择器（`studio.css:1-362`），与 JS 类名对应。

### 3. 测试覆盖 `port/tests/test_studio*.py`
- 文件：`test_studio.py`(418)、`test_studio_autopilot.py`(357)、`test_studio_effort.py`(66)、`test_studio_phase2.py`(258)、`test_studio_phase3.py`(321)。
- 已覆盖：审批→派发→accept→done（`test_studio.py:27,85`）；concurrency=1 排队与手动 done/retry（`:85`）；stop→review→retry 再 accept（`:142`）；role models（`:185`）；secretary/settings（`:216`）；supervisor 快照/验收内容（`:249`）；supervisor approvals 合并（`:290`）；无结论 review 与手工 review_task 再验收、new_iteration（`:352`）。
- autopilot：自动批准/合并/轮转（`test_studio_autopilot.py:59`）、self 上限与聊天等待（`:146`）、prefs/auto merge queue（`:207`）、上游检查（`:246`）、subagent 后续（`:275`）、recover subagent（`:348`）；effort：默认/迁移（`test_studio_effort.py:19,49`）。
- phase2：subagent（`38,69,89`）、群聊/secretary（`113`）、worktrees/pm/git（`168`）、edit_task+自动 review_retry（`225`）；phase3：优先级/`after` 阻塞/依赖交接/时间线（`72`）、lead 任务工具/依赖环/删除/stop 守卫（`143`）、重启恢复 review/过期审批（`203`）、重启回队（`246`）、reset_worker（`285`）。
- 未覆盖：`_tool_continue` 的 review→doing 分支（所有测试无 `continue_task`）；`_tool_return` 的 review/doing→todo 分支（无 `return_task`）；`_tool_accept` 对 doing 的接受；直接 `depends_on`（`add_task`/`edit_task`）阻塞派发的端到端断言（仅测 after 映射、编辑结构/环/删除解阻）；worker 的 `queued/offline` 快照状态与 review 的 error/max_steps/cancelled 分支。

### 4. 测试命令
- `README.md:247-249`：`uv sync --extra dev`、`uv run pyflakes src tests`、`uv run pytest -q`；`pyproject.toml:46,68-71` 声明 pytest dev 依赖与 `[tool.pytest.ini_options]`（无 pytest.ini）。
- 定向：`cd port && uv run --extra dev python -m pytest tests/test_studio*.py -q`（当前基线 `27 passed in 32.34s`）。

## B. 唯一最小可验证改进候选
- 位置：`port/src/freehand/studio.py:2178-2182`（`_tool_propose` 的 `after` 解析）。
- 做法：只接受真正的整数索引（`type(value) is int`，在 `int(value)` 前拒绝 bool/float/str），否则抛现有 `"after contains a non-integer"`；保持 JSON schema `integer` 语义与后续映射不变。
- 为什么值得做：现在 `True`→1、`1.9`→1、`"2"`→2 会被静默接受，`after` 声明为整数索引却可能绑定到错误前置任务，造成隐蔽的错误依赖/阻塞；改动仅一个解析循环。
- 验证命令：`cd port && uv run --extra dev python -m pytest tests/test_studio_phase3.py::test_propose_rejects_non_integer_after_index -q`。
- 先失败后通过的新 pytest（加入 `tests/test_studio_phase3.py`；当前会失败，因为 `True`/`1.9` 被接受）：
```python
def test_propose_rejects_non_integer_after_index(client):
    sup = client.hub.studio
    for bad in (True, 1.9, "1"):
        with pytest.raises(ValueError, match="after contains a non-integer"):
            sup._tool_propose({"tasks": [{"title": "A"}, {"title": "B", "after": [bad]}]})
    ok = json.loads(sup._tool_propose({"tasks": [{"title": "A"}, {"title": "B", "after": [0]}]}))
    assert ok["ok"] is True and ok["created"] == ["T1", "T2"]
```
