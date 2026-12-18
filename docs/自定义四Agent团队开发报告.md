# 自定义四 Agent 团队开发报告

日期：2026-11-26。

第一版已实现，可在网页中创建和保存四角色团队，随后提交独立任务。沿用现有 Team、工具、Docker、人工问答、记忆整理和评测流程。本次只做离线验证，没有调用付费模型 API，也没有重跑 Mid Test。

## 如何开始使用

当前任务结束后关闭旧工作台服务，在项目根目录重新启动：

```powershell
.\.venv\Scripts\python.exe -m evaluation web
```

打开 `http://127.0.0.1:8765`，按 `Ctrl+F5` 刷新，然后新建会话：

1. 在「日常任务 → 选择团队」选择「新建自定义四人团队」。
2. 填写负责人及三名成员的名称与职责，可填写团队名称。
3. 保存团队；也可直接填写任务后开始，程序会先保存模板。
4. 按需填写验收要求，或在高级设置中开启联网研究、修改调用额度。
5. 开始后可在「查看本次团队」查看角色，按实际追问或审批操作，结束后查看文件和报告。

没有改变已有 `.env`、Docker 镜像和依赖配置。真实执行仍需要可用模型配置与 Docker。浏览器表单和模板管理本身不调用模型。

## 新增和保留的行为

| 开发约定 | 当前实现 |
| --- | --- |
| 四名自定义角色 | 固定内部 ID `lead/member1/member2/member3`，角色原文进入现有 worker 提示词，不限制角色名称领域 |
| 委派关系 | 负责人可以委派给三名成员，成员不继续委派 |
| 团队与任务分开 | 日常任务必须填写正文，空输入不会启动预设测试 |
| 本地模板 | 服务器生成 UUID；保存后不可原地改写，编辑后另存为新模板 |
| 高级设置 | 预算、联网和离线演示折叠；保留默认值和后端校验 |
| Mid Test | 独立入口，三个场景和六项原任务、角色、验收清单保留 |
| 旧接口和自定义 suite | 不含 `team_source` 的请求保留原语义，`--suite` 继续可用 |
| 人工问答和审批 | 沿用原交互；职责文本不能新增工具或取消关键操作审批 |
| 独立验收 | 用户选填要求转为 criteria，无要求的目标为未评定；正常回答不自动通过 |
| 连续任务 | 同会话继续使用同一 Team、聊天和工作区 |
| 会话快照 | 创建时保存团队、任务、参数和隔离策略，历史回放不依赖当前模板列表 |

## 为什么暂不跨会话复用经验

当前 MemoryStore 会检索 requirement 和 project_state，但尚无足够的项目范围过滤。直接按模板 ID 共用 namespace，会把旧任务的预算、需求或项目进度带入新项目。

因此采用原开发约定允许的安全方案：**所有新日常任务使用会话级 namespace**。scene ID 为模板／预设场景 ID 加本次会话 ID，原 MemoryStore 无需修改。

- 同一会话：保留记忆、聊天和成果。
- 同一模板的新会话：模板可以复用，记忆、聊天和文件重新隔离。
- 不同模板或修改角色：生成新身份，不复制原项目记忆。
- 原 Mid Test 和旧 HTTP 场景请求：保持原场景级记忆行为。

页面、`team.json` 和报告明确标注 `session_namespace` 与跨会话复用未启用。这也暂时隔离了可迁移的成功／失败经验，是第一版的已知取舍。后续应先实现项目范围过滤，再单独验证并开放跨会话经验复用。

## 数据和接口

新增 `evaluation/team_templates.py`，集中处理字段校验、模板原子写入、合法读取和场景转换；没有复制或重写执行器。

| 接口 | 用途 |
| --- | --- |
| `GET /api/team-templates` | 列出本地团队和角色预览 |
| `POST /api/team-templates` | 接受可选 name、四项 title/prompt，返回服务器生成的模板 |
| `POST /api/sessions`，team_source=custom | 通过保存的模板 ID 提交任务，可提供验收要求 |
| 同接口，team_source=preset | 复用预设角色处理新任务 |
| 同接口，team_source=midtest | 使用原始任务和验收清单 |

自定义请求不能同时选择 scenario/task；未知字段、非法 ID、空文本、错误类型、过长输入、错误人数及离线自定义启动请求均在创建 worker 前拒绝。角色文字仅作为角色提示，不作为路径、工具定义或 Docker 启动参数。

长度限制按 Unicode 字符计：团队名 80、角色名 60、职责 2000、任务 20000；验收要求最多 20 项，每项 2000。HTTP 总请求上限仍为 100 KB。页面展示通过 textContent 创建，输入的 HTML 标签不会执行。

示例请求体：`evaluation/examples/travel-team.json`，只含角色描述，不含任务答案、密钥或运行数据。

默认保存位置：

```text
.evaluation/ui/team-templates/custom-<uuid>.json
.evaluation/ui/chat-<id>/team.json
.evaluation/ui/chat-<id>/ui-job.json
.evaluation/ui/chat-<id>/chat-events.jsonl
.evaluation/ui/chat-<id>/scenarios/<scene-id>/config.json
.evaluation/ui/chat-<id>/scenarios/<scene-id>/result.json
.evaluation/ui/chat-<id>/scenarios/<scene-id>/artifacts/
.evaluation/ui/memory/<scene-id>/
```

模板和数据库均在执行沙箱挂载范围之外，并随 `.evaluation/` 被 Git 忽略。team.json 可在文件列表下载；其中没有 API Key。既有 Token 统计继续复用，不新增重复统计。

## 验证结果

验证全部使用模拟响应、本地工具或被拦截的浏览器请求，不调用真实模型。

| 检查 | 结果与证据 |
| --- | --- |
| 团队、网页、交付、优化、记忆、评测与编排兼容性 | 183 项通过；`.evaluation/custom-team-final.xml` |
| 最后增加的 Mid Test 参数边界及团队专项 | 47 项通过；`.evaluation/custom-team-final-fix.xml`；与上一组有重叠，不能相加计数 |
| 四角色原文和委派 | 模拟 runtime 中四个成员各自收到原始角色；负责人完成三成员委派 |
| 连续任务和独立验收 | 第二任务可读第一任务文件和聊天；无验收要求的两个目标均为 unjudged |
| 模板与记忆隔离 | 模板跨 Application 重建可读取；另存生成新 ID；新会话读不到旧项目需求 |
| Mid Test 保留 | 原 suite 没被修改，三个场景共六项任务和 criteria 保持原样；未做真实六任务运行 |
| 浏览器操作 | 保存后刷新、另存团队、空任务拒绝、自定义离线拒绝、角色预览与发言名、独立 Mid Test 入口通过 |
| 显示安全与样式 | 原始 HTML 不执行，Markdown、流式去重、深浅主题和移动端宽度检查通过 |

主要回归命令：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_team_templates.py tests/test_web.py tests/test_goal_delivery.py tests/test_classroom_optimizations.py tests/test_memory.py tests/test_evaluation.py tests/test_team.py -q
node tests/web_render_checks.mjs
```

浏览器检查需本机 Playwright 和浏览器，或通过 `PLAYWRIGHT_MODULE` / `CHROME_PATH` 指定已有安装；应用本身不增加前端依赖。

## 已知限制

- 未执行真实 API / Docker 自定义团队联调；离线通过不能证明任意任务都能完成。
- 跨会话长期经验复用暂未启用；不是恢复中断执行的功能。
- 一次只允许一个活动会话；结束当前会话后再创建下一个。运行中的角色不可修改。
- 自定义任务的内容验收依赖用户给定标准和现有独立评审；实时信息仍需联网和可靠来源。
- 不提供自动生成角色、任意人数、模板原地修改、账户或云端服务。

本次代码保留在本地工作区，没有自动 commit 或推送远程。
