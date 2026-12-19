# 接口文档

### 1. 职责边界

| 模块         | 负责                                                                                          |
| ------------ | --------------------------------------------------------------------------------------------- |
| A 编排       | 消息路由、任务拆解与委派、agent 运行循环(调模型 → 执行工具 → 回传结果)、与人交互、组装 prompt |
| B 运行时     | 沙箱、工具执行、LLM 调用封装、工具与 LLM 的事件日志                                           |
| C 记忆与评测 | 记忆的存储与检索、指标统计、测试集批量运行                                                    |

两条跨模块的约定:

- **记忆注入**:A 在组装 `messages` 时调用 C 的检索函数,B 不参与。
- **任务级事件**:任务的开始、结束、成败由 A 记录,格式与 B 的事件一致(见 5.1)。

### 2. 通用约定

- **包名**:`runtime`,例如 `from runtime import execute_tool`。
- **调用方式**:全部是同步函数,线程安全。需要并发时由调用方使用线程池。
- **标识符**:`agent_id` 和 `task_id` 是字符串,由 A 生成。B 只负责原样记录。
- **路径**:工具参数中的路径相对于该 agent 的工作目录,越界访问会被拒绝。
- **错误处理**:`execute_tool` 不抛异常,所有失败都通过 `ToolResult` 返回。
- **文件格式**:只处理纯文本(`.md`、`.txt`、代码文件)。

### 3. 公共数据结构

```python
@dataclass
class ToolResult:
    ok: bool
    output: str             # 返回给模型的文本,超过 8000 字符会截断
    error_type: str | None  # 成功时为 None
    duration_ms: int
```

| `error_type`        | 含义                                   |
| ------------------- | -------------------------------------- |
| `needs_approval`    | 关键操作未获批准,没有执行              |
| `invalid_args`      | 工具不存在,或参数不合法                |
| `permission_denied` | 路径越界,或操作被沙箱禁止              |
| `not_found`         | 文件或目录不存在                       |
| `timeout`           | 执行超时,进程已终止                    |
| `runtime_error`     | 代码运行出错,`output` 中包含 traceback |
| `network_error`     | 搜索、抓取或推送时网络失败             |
| `internal_error`    | 模块 B 自身的错误                      |

### 4. A 使用的接口

#### 4.1 沙箱

```python
create_sandbox(agent_id: str) -> SandboxInfo
reset_sandbox(agent_id: str) -> None
destroy_sandbox(agent_id: str, keep_memory: bool = True) -> None

@dataclass
class SandboxInfo:
    agent_id: str
    workspace_dir: Path   # agent 的私有文件系统
    memory_dir: Path      # 记忆目录,工具无法访问
```

- 创建 agent 时调用 `create_sandbox`。重复创建会返回已有的沙箱。
- `reset_sandbox` 清空工作目录,但保留记忆。

#### 4.2 工具

```python
list_tools() -> list[dict]

execute_tool(agent_id: str, task_id: str, name: str, args: dict,
             timeout_s: int = 60, approved: bool = False) -> ToolResult
```

- `list_tools` 返回 OpenAI 兼容的 function calling schema,可以直接传给模型。每个工具带有 `critical: bool` 字段。
- `name` 和 `args` 直接取自模型返回的 tool call。

#### 4.3 关键操作(HITL)

B 负责拦截,A 负责询问。

1. A 调用关键工具时,如果 `approved=False`,B 不执行,返回 `needs_approval`。
2. A 暂停任务,向人请求许可。
3. 获准后,A 以 `approved=True` 再次调用。被拒绝时,A 把结果告知模型。

#### 4.4 文件交接

沙箱之间互相隔离。agent 之间传文件只能使用 `share_file` 工具,文件会被复制到接收方工作目录的 `inbox/<发送方 agent_id>/` 下。A 负责通过消息通知接收方。

#### 4.5 LLM 调用

```python
chat(messages: list[dict], tools: list[dict] | None = None,
     agent_id: str | None = None, task_id: str | None = None,
     temperature: float = 0.7) -> LLMResponse

@dataclass
class LLMResponse:
    content: str | None
    tool_calls: list[dict]   # [{"id", "name", "args"}]
    usage: dict              # {"prompt_tokens", "completion_tokens"}
    duration_ms: int
```

重试、限流、超时和日志都在封装内部处理。项目中所有模型调用都应通过 `chat`。

### 5. C 使用的接口

#### 5.1 事件日志

每次工具调用和 LLM 调用结束后,B 向 `logs/events.jsonl` 追加一行:

```python
{
  "ts": "2026-10-30T10:30:00.123Z",  # 调用开始时间(UTC)
  "agent_id": "coder-1",
  "task_id": "t-42",
  "kind": "tool",                    # "tool" | "llm" | "task"
  "name": "run_python",              # 工具名或模型名
  "ok": false,
  "error_type": "runtime_error",
  "duration_ms": 812,
  "args_summary": "...",             # 最多 500 字符
  "output_summary": "...",           # 最多 500 字符
  "tokens": null                     # LLM 调用时为 {"prompt", "completion"}
}
```

需要实时处理时,可以注册回调:

```python
subscribe(callback: Callable[[dict], None]) -> None
```

#### 5.2 记忆目录

```python
memory_dir(agent_id: str) -> Path
```

- 每个 agent 有独立的记忆目录,内部的存储格式由 C 决定。
- agent 的工具无法访问该目录,只有 C 的代码可以读写。
- 重置沙箱不会清除记忆。

#### 5.3 批量评测

```python
reset_all(keep_memory: bool = True) -> None
```

- 仅在需要独立新工作区的边界调用。Mid Test 同场景的 Task 1、Task 2 必须保留聊天和工作区,不能在它们之间重置。C 的执行器在场景边界使用新子进程及新沙箱根目录。
- 单次工具调用崩溃不会影响其他沙箱,也不会中断评测进程。

### 6. 工具清单

`write_file` 和 `update_file` 成功时首行仍为 `Wrote <path>`，后续保留批量跳过提示。对 `.md` 和 `.txt`（忽略大小写），末尾追加写入后全文的估算值，如 `Approximate counts: 8 lines, 50 words, 32 words outside Markdown tables`。按空白分词，表格从含竖线的表头和分隔行开始。含中日韩文字时另附非空白字符数，如 `, 120 non-whitespace characters`。统计失败不影响写入，省略统计行。

`update_file` 二选一，传单项或非空的 `edits=[{old, new, count?}, ...]`。按顺序在内存中替换，后一项看到前一项的结果。每项从左到右匹配互不重叠的字面文本，次数必须恰好为正整数 `count`（默认 1）。批量操作跳过并列出换行符统一后新旧文本相同的项。拒绝空的 `old`、无变化的单项和整体无变化的批次。全部成功才写入。匹配失败时返回从 1 开始的项号、实际次数、行号及可能的相似行。

| 类别 | 工具          | 参数                               | 说明                               | 关键操作 |
| ---- | ------------- | ---------------------------------- | ---------------------------------- | -------- |
| 搜索 | `web_search`  | `query`, `max_results=5`           | 返回标题、链接和摘要               | 否       |
| 搜索 | `web_fetch`   | `url`                              | 抓取网页,转为纯文本                | 否       |
| 文件 | `read_file`   | `path`                             | 读取文件                           | 否       |
| 文件 | `write_file`  | `path`, `content`                  | 新建文件,已存在则覆盖              | 否       |
| 文件 | `update_file` | `path`, `old`, `new`, `count=1` 或 `path`, `edits` | 严格匹配并替换          | 否       |
| 文件 | `delete_file` | `path`                             | 删除文件                           | 是       |
| 文件 | `list_dir`    | `path="."`                         | 列出目录内容                       | 否       |
| 代码 | `run_python`  | `path` 或 `code`, `args=[]`        | 在沙箱内执行,返回 stdout 和 stderr | 否       |
| 代码 | `run_tests`   | `path="."`                         | 在沙箱内运行 pytest                | 否       |
| Git  | `git_commit`  | `message`                          | 提交工作目录中的全部改动           | 否       |
| Git  | `git_push`    | `remote="origin"`, `branch="main"` | 推送到 GitHub                      | 是       |
| 交接 | `share_file`  | `path`, `to_agent`                 | 把文件复制到对方的 `inbox/`        | 否       |

---

## English

Module B is the agent runtime. It gives each agent an isolated sandbox, runs tools through a single entry point, and wraps LLM calls. This document defines the boundaries and interfaces between modules A (orchestration), B (runtime), and C (memory and evaluation).

### 1. Responsibilities

| Module                | Owns                                                                                                                                           |
| --------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| A Orchestration       | Message routing, task decomposition and delegation, the agent loop (call model → run tool → return result), human interaction, prompt assembly |
| B Runtime             | Sandboxes, tool execution, the LLM wrapper, event logs for tool and LLM calls                                                                  |
| C Memory & Evaluation | Memory storage and retrieval, metrics, batch runs on the test set                                                                              |

Two cross-module agreements:

- **Memory injection**: A calls C's retrieval function when it builds `messages`. B is not involved.
- **Task-level events**: A records task start, end, and outcome, using the same format as B's events (see 5.1).

### 2. Conventions

- **Package**: `runtime`, e.g. `from runtime import execute_tool`.
- **Calling model**: All functions are synchronous and thread-safe. Callers use a thread pool when they need concurrency.
- **Identifiers**: `agent_id` and `task_id` are strings generated by A. B records them as given.
- **Paths**: Paths in tool arguments are relative to the agent's workspace. Access outside it is rejected.
- **Errors**: `execute_tool` never raises. Every failure comes back as a `ToolResult`.
- **File formats**: Plain text only (`.md`, `.txt`, source code).

### 3. Shared Types

```python
@dataclass
class ToolResult:
    ok: bool
    output: str             # text returned to the model, truncated at 8000 chars
    error_type: str | None  # None on success
    duration_ms: int
```

| `error_type`        | Meaning                                                      |
| ------------------- | ------------------------------------------------------------ |
| `needs_approval`    | Critical action not yet approved; nothing was executed       |
| `invalid_args`      | Unknown tool or invalid arguments                            |
| `permission_denied` | Path outside the workspace, or action blocked by the sandbox |
| `not_found`         | File or directory does not exist                             |
| `timeout`           | Execution timed out; the process was killed                  |
| `runtime_error`     | Code failed at runtime; `output` contains the traceback      |
| `network_error`     | Network failure during search, fetch, or push                |
| `internal_error`    | A bug in Module B itself                                     |

### 4. Interface for A

#### 4.1 Sandboxes

```python
create_sandbox(agent_id: str) -> SandboxInfo
reset_sandbox(agent_id: str) -> None
destroy_sandbox(agent_id: str, keep_memory: bool = True) -> None

@dataclass
class SandboxInfo:
    agent_id: str
    workspace_dir: Path   # the agent's private file system
    memory_dir: Path      # memory directory, not reachable by tools
```

- Call `create_sandbox` when an agent is created. Calling it again returns the existing sandbox.
- `reset_sandbox` clears the workspace and keeps the memory.

#### 4.2 Tools

```python
list_tools() -> list[dict]

execute_tool(agent_id: str, task_id: str, name: str, args: dict,
             timeout_s: int = 60, approved: bool = False) -> ToolResult
```

- `list_tools` returns OpenAI-compatible function calling schemas that can be passed straight to the model. Each tool carries a `critical: bool` field.
- `name` and `args` come directly from the model's tool call.

#### 4.3 Critical Actions (HITL)

B blocks the action; A asks the human.

1. When A calls a critical tool with `approved=False`, B does not run it and returns `needs_approval`.
2. A pauses the task and asks the human for permission.
3. If approved, A calls again with `approved=True`. If denied, A reports the refusal to the model.

#### 4.4 File Handoff

Sandboxes are isolated from one another. Agents can only exchange files through the `share_file` tool, which copies the file into `inbox/<sender agent_id>/` in the recipient's workspace. A is responsible for notifying the recipient by message.

#### 4.5 LLM Calls

```python
chat(messages: list[dict], tools: list[dict] | None = None,
     agent_id: str | None = None, task_id: str | None = None,
     temperature: float = 0.7) -> LLMResponse

@dataclass
class LLMResponse:
    content: str | None
    tool_calls: list[dict]   # [{"id", "name", "args"}]
    usage: dict              # {"prompt_tokens", "completion_tokens"}
    duration_ms: int
```

The wrapper handles retries, rate limits, timeouts, and logging. Every model call in the project should go through `chat`.

### 5. Interface for C

#### 5.1 Event Log

After each tool call and LLM call, B appends one line to `logs/events.jsonl`:

```python
{
  "ts": "2026-11-16T10:30:00.123Z",  # call start time (UTC)
  "agent_id": "coder-1",
  "task_id": "t-42",
  "kind": "tool",                    # "tool" | "llm" | "task"
  "name": "run_python",              # tool name or model name
  "ok": false,
  "error_type": "runtime_error",
  "duration_ms": 812,
  "args_summary": "...",             # up to 500 chars
  "output_summary": "...",           # up to 500 chars
  "tokens": null                     # {"prompt", "completion"} for LLM calls
}
```

To process events as they happen, register a callback:

```python
subscribe(callback: Callable[[dict], None]) -> None
```

#### 5.2 Memory Directory

```python
memory_dir(agent_id: str) -> Path
```

- Each agent has its own memory directory. C decides the storage format inside it.
- Agent tools cannot reach this directory. Only C's code reads and writes it.
- Resetting a sandbox does not clear its memory.

#### 5.3 Batch Evaluation

```python
reset_all(keep_memory: bool = True) -> None
```

- Reset only at independent workspace boundaries. Related Mid Test tasks share their team, dialogue and files. Module C uses a fresh process and sandbox root per scenario and never resets between its related tasks.
- A crashed tool call does not affect other sandboxes or stop the evaluation process.

### 6. Tool Reference

On success, `write_file` and `update_file` return `Wrote <path>` first, followed by any skipped edits. For `.md` and `.txt` (case-insensitive), they append estimates for the resulting file, e.g. `Approximate counts: 8 lines, 50 words, 32 words outside Markdown tables`. Words split on whitespace. A pipe header and delimiter row start a table. CJK text also gets a character count, e.g. `, 120 non-whitespace characters`. If counting fails, the write still succeeds without the counts line.

Use either a single replacement or a nonempty `edits=[{old, new, count?}, ...]` with `update_file`. Each edit sees the previous result in memory. Literal matches are counted left to right without overlap and must equal the positive integer `count` (default 1). Batches skip and list identical pairs after line-ending normalization. Empty anchors, unchanged single replacements and batches with no net change are rejected. Only a fully successful batch is written. Mismatches report the one-based edit index, actual count, line numbers and a similar line when available.

| Category | Tool          | Arguments                          | Description                                    | Critical |
| -------- | ------------- | ---------------------------------- | ---------------------------------------------- | -------- |
| Search   | `web_search`  | `query`, `max_results=5`           | Returns titles, links, and snippets            | No       |
| Search   | `web_fetch`   | `url`, `start_char=0`               | Cached source text, URL/status and pagination  | No       |
| Files    | `read_file`   | `path`                             | Reads a file                                   | No       |
| Files    | `write_file`  | `path`, `content`                  | Creates a file, overwriting any existing one   | No       |
| Files    | `update_file` | `path`, `old`, `new`, `count=1` or `path`, `edits` | Exact replacements          | No       |
| Files    | `delete_file` | `path`                             | Deletes a file                                 | Yes      |
| Files    | `list_dir`    | `path="."`                         | Lists a directory                              | No       |
| Code     | `run_python`  | `path` or `code`, `args=[]`        | Runs in the sandbox; returns stdout and stderr | No       |
| Code     | `run_tests`   | `path="."`                         | Runs pytest in the sandbox                     | No       |
| Git      | `git_commit`  | `message`                          | Commits all changes in the workspace           | No       |
| Git      | `git_push`    | `remote="origin"`, `branch="main"` | Pushes to GitHub                               | Yes      |
| Handoff  | `share_file`  | `path`, `to_agent`                 | Copies a file into the recipient's `inbox/`    | No       |

## Module C implementation / 记忆与评测接入

- `MemoryStore(root, namespace)` is a callable `(agent_id, task_text) -> str` and plugs into `Team(memory=store)`. It provides `add`, `retrieve`, and post-review `consolidate` with evidence provenance. See [memory and evaluation guide](memory_evaluation.md).
- `Team(..., on_trace=None)` and `Agent(..., on_trace=None)` add optional failure-isolated observers. Events include complete model-visible messages, tool results, human questions/answers, approvals, attempts and task boundaries before history trimming. Existing runtime event summaries remain unchanged.
- `RunResult.ok` and runtime task `ok` describe execution only. C reports independent acceptance (`passed`, `failed`, `unjudged`, `error`) and counts confirmed completion only when execution and acceptance both succeed.
- Use top-level goal wall time for total execution duration; do not sum nested subtask wall time. Count tokens from LLM events only. Validation, review and memory-consolidation calls are tagged separately.
- The team now primarily exchanges deliverables through `git_sync`, `git_submit`, `git_merge`, `git_publish`; `share_file` remains available. The CLI suite adapter uses the runtime's current tool registry rather than assuming this document's earlier tool list is exhaustive.

## Optional execution controls / 现场优化接口

评测 profile 默认启用显式 `finish` 交付验证、懒惰渐进式上下文压缩（lazy progressive compaction）、
共享 160 次模型调用预算、以及最多两轮各 20 次的差距驱动自动补做（gap-driven recovery）。
`Team.continue_goal(task_id, instruction)` 关联同一目标，使用剩余补做额度，不重新分配初始预算；
`group_message` 的简短继续命令也使用此入口。`group_message(text, new_goal=True)` 可显式开始独立任务，
配置中的顺序任务使用该选项。`RunResult` 包含 `attempts`、`tool_checks`、`delivery`、`progress` 和 `verification`。
trace 包含 `goal_recovery`、`goal_segment_finish`、`task_progress`、`finish_verification`、`task_resume`；
同目标人工接续的 runtime 任务日志采用 `kind=task_update`，原目标记录原位更新，旧验收/快照保留在 revisions。

Existing direct calls remain valid. Raw `AgentSpec` defaults keep `finalize_steps=0`,
`context_chars=0`, `defer_cleanup=False`, `completion="text"`; raw `Team` defaults to `goal_policy=None`.
The evaluation CLI applies a `standard` (`context_chars=80000`) or `classroom` (`context_chars=24000`, `network="off"`)
profile explicitly at its adapter layer.

```python
from orchestrator import Team
from orchestrator.budget import GoalPolicy

team = Team(runtime, members=members, lead="lead",
            goal_policy=GoalPolicy(max_model_calls=80, reserve_calls=8),
            spec_overrides={"max_steps": 40, "finalize_steps": 4,
                            "context_chars": 80000, "completion": "finish",
                            "defer_cleanup": True})
```

### Execution Control Knobs

| Scope | Knob | Default | What it bounds |
| --- | --- | --- | --- |
| `AgentSpec` | `max_steps` | `20` | Model calls per single task attempt (across human resumes). |
| `AgentSpec` | `deadline_s` | `None` | Active seconds per task attempt (human and teammate waits excluded). |
| `AgentSpec` | `tool_timeout_s` | `60` | Per-tool execution timeout passed to Module B (seconds). |
| `AgentSpec` | `max_repeat_errors` | `3` | Consecutive identical failing tool calls (same tool, args, error type; `finish` excluded) before stopping as `stuck`. |
| `AgentSpec` | `allow_ask_human` | `True` | Whether `ask_human` is exposed to this agent. |
| `AgentSpec` | `approval_tools` | `{"git_push", "delete_file"}` | Tools that pause for human approval before calling Module B. |
| `AgentSpec` | `finalize_steps` | `0` | Positive values enable closing by calls or time, whichever comes first. Closing blocks research, delegation and risky tools. The final turn exposes only `finish` or no tools in text mode. Profiles set `4`. |
| `AgentSpec` | `context_chars` | `0` | Serialized request character cap for lazy progressive compaction (`0` disables compaction and `read_evidence`). Profiles set `80000` (`standard`) or `24000` (`classroom`). |
| `AgentSpec` | `defer_cleanup` | `False` | Defers deletion of `.scratch/` and `.validation/` files created in the attempt until after delivery. |
| `AgentSpec` | `completion` | `"text"` | `"text"` ends on plain assistant text. Profiles use `"finish"` for verified delivery and review accounting. |
| `AgentSpec` | `model_retries` | `3` | In-place retries of one model call that failed transiently (Module B marks timeouts, dropped connections, 429 and 5xx with `exc.transient = True`). Retries resend the same request, so they use no extra step or goal call. |
| `AgentSpec` | `model_retry_wait_s` | `15` | First wait before such a retry; each later wait doubles. No wait starts if it would pass the task deadline or the goal's remaining active time. |
| `GoalPolicy` | `max_model_calls` | `120` | Logical model calls across the root goal's execution phase (profiles default `160`). |
| `GoalPolicy` | `active_seconds` | `600` | Cooperative goal time excluding human waits. New delegations stop with min(90 s, 20%) left. With `finalize_steps` enabled, closing starts at min(60 s, 20%) and the final turn at min(20 s for owner or 30 s for delegates, 10%). |
| `GoalPolicy` | `reserve_calls` | `8` | Calls reserved exclusively for the goal owner to integrate and deliver. |
| `GoalPolicy` | `max_subtasks` | `6` | Total delegated subtasks per root goal. |
| `GoalPolicy` | `max_dispatches_per_agent` | `2` | Delegations per target agent per root goal (+1 once if a subtask is interrupted). |
| `GoalPolicy` | `max_web_calls` | `24` | Uncached web search/fetch calls per root goal (cache hits are refunded). |
| `GoalPolicy` | `web_calls_per_agent` | `8` | Uncached web search/fetch calls per agent per root goal (hidden from schemas once exhausted). |
| `GoalPolicy` | `recovery_rounds` | `0` | Maximum gap-driven bounded recovery rounds after `OUT_OF_BUDGET` or `stuck` (profiles default `2`; stops early when a recovery round produces no new facts). |
| `GoalPolicy` | `recovery_calls` | `16` | Model call cap per recovery round (profiles default `20`). |
| `GoalPolicy` | `recovery_seconds` | `120` | Active seconds per owner-only recovery round. With `finalize_steps` enabled, closing starts at min(60 s, 35%) and the final turn at min(20 s, 15%) of this round left. |

Call `finish` alone with `summary`, `artifacts`, `checks`, `open_issues` and `review_findings`.
`resolved_issues` is optional. The schema asks for `review_findings` every time (`[]` if none), so
that leaving it out is not mistaken for a clean review; a call without it is still accepted.

- List material defects in reviewed work in `review_findings`, most serious first. Give each
  problem its own entry with the location, defect and proposed fix. Leave out checks that
  passed. Use `[]` for a clean review. The verification report and delivery retain these findings.
- The delegator assigns local IDs (`R1`, `R2`, …) to each teammate's findings. That teammate's
  `open_issues` remain visible as unnumbered limitations. If a teammate returns no findings,
  the delegator numbers its `open_issues` for backward compatibility. Nested outstanding
  issues always receive fresh IDs.
- Start each `resolved_issues` or `open_issues` entry with the IDs it addresses, e.g.
  `R1: corrected the total` or `R2, R3: unavailable offline`. Missing IDs cause a retry
  when possible. On the last attempt the program carries unnamed issues into the summary
  and open issues. An `open_issues` entry that names an ID from the agent's own teammates is
  numbered again for its delegator, even next to `review_findings`. An agent that stops early
  returns unnamed issues in `RunResult.outstanding_issues`.

Removed legacy evaluation keys (`context_mode`, `max_repeat_successes`, `tool_result_chars`,
`final_response_retries`, `final_response_calls`, and other unknown keys in `spec_overrides` or `goal_policy`)
are accepted, ignored, and logged once during suite validation for backward compatibility.

- `GoalPolicy` limits logical model calls, cooperative active time, subtask dispatches and
  research calls across the entire root goal, including model retries and lead consultations.
  Runtime HTTP retries within one `chat()` are not separate logical calls. New root goals
  receive fresh budgets; scene dialogue/workspaces remain intact.
- `goal_budget`, `goal_deadline`, and `unverified_finish` are unsuccessful stop reasons whose
  unfinished work is saved to the actor's branch and eligible for gap-driven bounded recovery.
- `context_chars` enables lazy progressive compaction and goal-scoped `read_evidence(id, offset=0)`
  with short sequential IDs (`e1`, `e2`, ...) shareable within a goal; each page returns up to
  12000 characters while raw traces remain complete.
- `model_request` traces include actual `messages`, `raw_messages`, `closing`, `budget`.
  `task_finish` includes `budget`; `llm` and task usage include `cached_tokens` and `reasoning_tokens`
  when reported (reasoning counts toward `LLM_MAX_TOKENS` but is not part of the reply).
- A failed `chat()` raises a `requests.RequestException` carrying `exc.transient`: `True` for timeouts,
  dropped connections, 429 and 5xx, `False` for other HTTP errors. Module B does not retry a stalled
  request itself (one more try only when a streamed reply breaks off); Module A decides whether there
  is time to wait and ask again.
- `web_fetch` supports `start_char`; web observations share a bounded per-scene cache and
  cache hits refund web budget. `LLM_EXTRA_BODY` cannot override protected request settings.
- Evaluation JSON supports `network`, `inputs`, `goal_policy`, and task `required_outputs`.
  Relative input paths resolve from the suite file. Classroom disables web tools while
  retaining the real model connection. `--mode offline` alone selects scripted responses.

Configuration, commands and limitations: [现场运行优化说明](现场运行优化说明.md).
