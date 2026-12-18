# 一句话生成四 Agent 团队开发报告

日期：2026-11-27。第一版已实现，验证使用模拟模型和本机假 API，没有调用付费模型，也没有重跑 Mid Test。

## 使用方式

当前任务结束后重启聊天服务，浏览器按 `Ctrl+F5` 刷新。无需增加依赖、修改 `.env` 或重建 Docker 镜像。

1. 日常任务 → 新建自定义四人团队。
2. 在新增的团队需求框中输入分工，例如“组建四人旅行团队，分别负责统筹、交通、住宿和预算”。
3. 点击「生成四个角色」。已有角色时会确认一次是否替换。
4. 检查或修改回填的团队名称与四张角色卡。
5. 按原流程保存团队，输入底部业务任务后开始。

生成角色本身是一次模型调用；生成草稿不等于执行任务。离线演示会拒绝此模型调用，仍可手动填写。

## 实现与接口

新增 `evaluation/team_draft.py`，负责输入校验、一次模型调用、完整 JSON 解析、复用模板校验，以及一次性子进程入口。原 Team、工具、模板保存、会话创建及 Mid Test suite 均复用现有实现。

`POST /api/team-draft` 只接受一个 prompt 字段；去除首尾空白后长度为 1–4000 Unicode 字符。成功返回与保存接口一致的 name/members 草稿，四个成员仅含 title/prompt，不含 ID、权限、委派或预算配置。

| 情况 | HTTP 行为 |
| --- | --- |
| 非空合法请求且生成通过完整校验 | 200，返回可编辑草稿 |
| 空值、错误类型、超长文本或未知字段 | 400，不启动生成进程 |
| 已有生成请求进行中 | 409，不启动第二次调用 |
| 超时、服务不可达、空回复、非法 JSON 或角色校验失败 | 502，统一显示“生成失败，请重试或手动填写” |

人数、名称和职责长度复用 normalize_template()。模型返回第五人、空职责或额外权限字段时整体拒绝，不截断、不补角色、不追加 JSON 修复调用。只解析完整 JSON 对象，可去除包裹整个结果的一层代码围栏；不猜测混杂说明中的 JSON，不执行代码。

## 配置隔离与开销记录

Web 服务通过继承环境将 Application.environment 交给一次性 Python 子进程。凭据不在命令行、stdin 请求或 HTTP 响应中；HTTP 线程不修改 os.environ、runtime.config 或共享模型连接。

子进程调用现有 runtime.chat，tools=None；不创建 Team、工作区或 Docker 容器。父进程使用 subprocess.run(timeout=120)，本次子进程的输出上限为 4096 tokens。业务层只调用一次；原客户端的有限网络重试维持原行为，因此不能将其解释为任何网络情况下都只发送一个 HTTP 请求。

服务使用独立非阻塞锁，失败和成功均释放。原始 stderr、模型文本与网络异常不会回传客户端；日志记录安全的错误类别。

开销保存在 `.evaluation/ui/team-draft-events.jsonl`（自定义 --out 时位于对应目录）。现有 LLM 事件记录 agent_id=team-draft、模型名、tokens 和耗时；额外结果事件无 Token，不重复计数。子进程关闭原文摘要，日志不保存提示文本、认证头或原始网络错误。该文件位于会话目录之外，不会混入 Mid Test 成绩或后续任务执行 Token。

## 页面行为

- 独立团队需求框，底部业务任务框和验收要求不会被覆盖。
- 生成中禁用重复生成、保存、开始任务和团队切换；结束后恢复原状态。
- 四人结果全部通过客户端校验后才一次性回填，失败时原草稿完整保留。
- 草稿可继续编辑，保存沿用 saveTeam() 与现有模板接口。
- 输入的 HTML 仅作为文本进入表单，不被执行。
- 手动填写、旧模板、Mid Test、文件目录树、搜索与下载保持可用。

## 验证与限制

验证结果：专项 48 项通过（`.evaluation/team-draft-v1.xml`）；最终合并回归 144 项通过（`.evaluation/team-draft-final.xml`），两组存在重叠，不相加计数。离线浏览器回归通过，另补查了非法 JSON 后不追加修复调用。

专项检查见 `tests/test_team_draft.py`，包含两类团队需求、输入边界、严格 JSON、角色与权限校验、一次调用、工具关闭、并发 409、超时、错误脱敏、锁释放、Host/Origin 及子进程环境隔离。子进程实际调用了本机假流式 API，验证 4096 输出上限、模型配置、单独的 24/42 测试 Token 和脱敏事件日志；这些是测试数据，不是真实模型开销。

浏览器回归见 `tests/web_render_checks.mjs`，覆盖成功回填、失败保留、替换确认、取消、重复点击、按钮恢复、任务与验收内容保留、离线拒绝，以及原有团队、Mid Test、Markdown 和文件树功能。

验收命令：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_team_draft.py tests/test_team_templates.py tests/test_web.py tests/test_goal_delivery.py tests/test_classroom_optimizations.py -q
node tests/web_render_checks.mjs
```

真实 DeepSeek/HKGAI 角色生成尚未联调，沿用此前“只做离线验证”的约束。生成角色质量仍取决于当前模型及需求描述；建议用户确认角色后再开始业务任务。手动配置始终可用。此次未新增跨会话经验复用，也未提供多轮组队聊天或中断恢复。

本次改动保留在本地工作区，没有自动 commit 或推送。
