# 记忆与场景评测使用说明

目标是运行真实的多 Agent 开放任务，保留证据并衡量结果。离线脚本只验证基础设施，不代表已经通过老师的测试。

最新的单次额度、自动补做、同目标接续和交付摘要见 [单次对话自动交付修复](单次对话自动交付修复.md)。
新建配置默认单 Agent 60 次调用；旧 JSON 中显式写入的 40 次仍保留。

新增入口：`evaluation prepare --zip <任务包> --out <新目录>`，再用
`evaluation run --suite <suite.json> --profile classroom --env-file .env` 执行。
该模式仍用真实模型和 Docker，默认禁止搜索/抓取。预算、收尾、缓存及数据导入
见 [现场运行优化说明](现场运行优化说明.md)。普通 `run/compare` 默认采用 standard
共享预算；裸 `Team` 默认调用行为保持兼容。

## 安装与快速验证

在仓库根目录执行（Windows PowerShell）：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m evaluation run --suite evaluation/examples/offline-suite.json --mode offline --sandbox local --human unattended --judge off --consolidate off
```

示例连续执行两个文本文件任务，第二个读取并修改第一个的成果。此模式不调用模型 API；工具和本地 Git 交接仍使用真实运行时。

## 运行 Mid Test

`evaluation/suites/midtest/suite.json` 已导入老师提供的三个场景、四角色提示词和六个任务。角色及任务正文保留原文；验收清单是本项目的解释，不是老师公布的评分细则。

也可以重新导入原 ZIP：

```powershell
.\.venv\Scripts\python.exe -m evaluation import-midtest --zip 'C:\Users\86135\Downloads\Mid_Test.zip' --out .evaluation/suites/midtest
```

启动 Docker Desktop。默认镜像缺失时会自动构建，也可提前运行 `docker build -t multi-agent-sandbox:2 -f runtime/Dockerfile .`。在当前终端配置老师提供的 HKGAI 或 DeepSeek 环境变量。沿用 `runtime/config.py` 的 `HKGAI_KEY`、`HKGAI_URL`、`HKGAI_MODEL_NAME` 或 `LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL`，不要把真实密钥写入配置或提交 Git。执行：

```powershell
.\.venv\Scripts\python.exe -m evaluation run --suite evaluation/suites/midtest/suite.json --human interactive --memory on
```

也可以复制 `.env.example` 为已被 Git 忽略的 `.env`，填写后显式读取；读取的设置仅传给工作进程，不写入报告或场景快照：

```powershell
.\.venv\Scripts\python.exe -m evaluation run --suite evaluation/suites/midtest/suite.json --env-file .env --human interactive --memory on
```

环境文件只接受模型连接、超时及镜像设置，按文本解析，不执行其中的命令。仅有 `.env` 文件并不会自动加载，必须传 `--env-file`。

Windows 上 Requests 也会读取系统注册表代理。如该代理导致课程 API 的 TLS 连接中断，可在 `.env` 中设置 `LLM_TRUST_ENV=false`，仅让模型客户端直连；默认仍为 true，其他搜索和抓取工具的代理行为不变。也可通过当前进程环境变量设置。

默认使用 Docker、真实模型、人工交互、模型评审和经验提取。缺少密钥、Docker 或预构建镜像时保存 blocked 结果，不伪造通过；Docker 和镜像预检查各限时 15 秒，避免卡在运行时没有超时的自动构建中。返回码 0 表示所有目标都正常执行且通过验收；未评定、失败或阻塞返回 2。

每个场景在独立子进程和新沙箱目录中运行。同一场景的所有任务共用一个 Team、聊天与工作区，任务之间不重置。这样也避开现有 Windows `reset_all()` 删除只读 Git 对象失败的问题；本模块未修复该运行时函数。可执行沙箱默认位于仓库 `.evaluation/workspaces/<run_id>/<场景哈希>/`，与报告目录分离，避免 Windows Git 对深层目录的长度限制；可用 `--workspace-root` 指定较短目录。

人工问题和关键操作审批继续由原编排模块处理。`--human unattended` 声明无人在线，默认拒绝关键操作；这种运行条件单独记录，不能与真实人工交互直接混算。

## 加入未来测试

新建 JSON，使用 `version: 1` 和 `scenarios` 列表。每个场景包括：

- `id`：英文字母/数字开头，其余允许字母、数字、下划线或连字符。
- `lead`：负责人 Agent ID。
- `members`：每个成员有 `id`、`title`、`prompt`；可选 `tools`（运行时工具名）、`delegates_to`（Agent ID 列表）、`can_ask_human`。
- `tasks`：按顺序排列，每项有 `id`、`prompt`、`checks`、`criteria`。
- 可选 `spec_overrides`：现有 AgentSpec 参数，默认 `max_steps=40`、`deadline_s=600`；`max_depth` 默认 3。

成员默认拥有全部现有运行时工具（无搜索模式会进一步过滤）；默认只有负责人可以委派给其他成员，只有负责人能直接提出普通人类问题。其他成员通过现有 `ask_pm` 工具咨询负责人；这个工具名保留兼容，负责人不一定是软件 PM。

`checks` 支持：

```json
[
  {"type": "file_exists", "path": "**/*.html"},
  {"type": "file_contains", "agent_id": "lead", "path": "report.md", "text": "Sources"},
  {"type": "run_tests", "agent_id": "dev", "args": {"path": "."}, "timeout_s": 60},
  {"type": "run_python", "agent_id": "dev", "args": {"path": "verify.py"}, "expected_contains": "OK"}
]
```

文件检查面向任务结束时的产物快照；`agent_id` 省略时检查任意成员。执行检查必须指定 Agent，通过沙箱工具执行，不在主机直接运行生成代码。

`criteria` 使用 `{"id":"sources","description":"关键主张有可核查来源"}`。模型根据原任务、用户实际回答、工具观察、产物和规则检查逐项评审，输出证据 ID。无法验证时应返回 `unjudged`，格式或网络错误记为 `error`。没有任何检查/标准的任务也为未评定。

未来测试可以增加任意场景和任务，不要求仍为三个场景或每场景两项。ZIP 导入器专门处理当前老师的 Mid Test 结构；其他结构用同一 JSON 配置描述。

## 记忆接口与证据

```python
from memory import MemoryStore

store = MemoryStore(".evaluation/memory", namespace="my-team")
# 传给 Team(..., memory=store)；调用形状为 (agent_id, task_text) -> str。
```

`add(agent_id, content, *, category, source_task, evidence, acceptance='unjudged', tags=None)` 保存经验。`evidence` 是带 `id`、`kind`、`text` 的字典列表。

- `success` 必须有 passed 验收及 `kind=acceptance` 的证据。
- `failure` 必须有具体 `kind=error` 证据。
- `requirement` 必须有 `kind=human` 的确认；项目偏好不升级为通用方法。
- `project_state` 保存源项目上下文，检索时提示重新确认适用性。

`retrieve()` 默认返回相关度最高的三条，最多 3000 字符，使用英文词和中文二元字符匹配，无相关记录返回空字符串。每个命名空间、每个 Agent 独立 SQLite 文件，不需要向量服务。不要把存储目录放在可执行工作区内。

`consolidate(agent_id, task_id, *, acceptance, evidence, chat)` 在任务评审后调用原运行时模型提取最多五条经验。模型只能引用输入中存在的证据 ID；提取失败不阻断下一任务。提取发生在回调之外，避免模型日志触发递归。

## 完整记录与指标

新增的 `Agent(..., on_trace=callback)`、`Team(..., on_trace=callback)` 是可选接口。回调接收 JSON 可序列化事件，包括 `event`、`agent_id`、`task_id`、时间，以及模型输入/输出、工具结果、人类问答或任务结果。Agent 事件有 `attempt_id`，可区分重试与暂停恢复。回调得到独立拷贝，异常不改变执行结果。

默认结果目录：`.evaluation/runs/<run_id>/`。包含配置、模型名与参数、初始和最终记忆快照、每场景的完整 `trace.jsonl`、带阶段的 `events.jsonl`、任务产物快照、`result.json`、`report.json` 和 `report.md`。完整日志和产物不会提交 Git。

产物归档不截断文件；评审输入设置预算，单文件最多约 24000 字符、所有文件约 120000 字符，超限/二进制内容有明确标记。原始完整文件仍可人工检查。子任务的产物快照是在父目标结束后取得，不能把后来的修改当成该子任务已完成的证据。

- `execution_ok` 仅表示执行正常结束，不代表完成需求。
- `acceptance_status` 为 `passed`、`failed`、`unjudged`、`error`。
- 确认完成比例 = 正常执行且验收通过的数量 / 全部已分配数量。未评定、评审错误、阻塞仍在分母；存在这些状态时，报告标为暂定值。
- 总执行时间只加总顶层任务总耗时，包含人工等待，不重复累加子任务。每 Agent 活跃时间包含重试和负责人咨询，另行展示。
- Token 只计 LLM 调用事件。`execution`、`validation`、`review`、`consolidation` 分阶段记录，避免与任务汇总重复；额外调用耗时单列。

生成或重建报告：

```powershell
.\.venv\Scripts\python.exe -m evaluation report --run-dir .evaluation/runs/<run_id>
```

对比长期经验检索的作用：

```powershell
.\.venv\Scripts\python.exe -m evaluation compare --suite evaluation/suites/midtest/suite.json --human interactive
```

两组从同一记忆快照开始，分别使用独立记忆目录和新工作区。off 只关闭长期检索，两组都保留场景内上下文、都可继续提取经验，且不修改原记忆库。对照报告提供配对任务结果。人类回答、联网资料和模型采样可能不同，单次差异不能直接证明因果。

## 测试与真实联调

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_memory.py tests/test_evaluation.py
```

真实 Mid Test 需要可用的模型 Key、Docker、网络和人工交互。模块离线验收与六个真实任务的验收分别记录。已知原测试中的 Windows 重置和 Unix shell 路径问题需要运行时组员处理，容器验证需要 Docker 服务在线。
