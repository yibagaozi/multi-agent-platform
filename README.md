# multi-agent-platform

多 Agent 编排、工具沙箱，以及可配置的记忆与场景评测。

最新修复：[单次对话自动交付](docs/单次对话自动交付修复.md)。默认提高单次额度，
自动补做和最终空回复补答都归入原目标，结束时附真实成果与检查摘要。

聊天界面（流式回复、网页内回答追问、交付文件查看与下载）：

```powershell
.\.venv\Scripts\python.exe -m evaluation web
```

打开 [本机任务工作台](http://127.0.0.1:8765)。选择场景后，可执行预设任务，
也可输入自己的任务。默认读取项目 `.env`；真实模型使用 Docker 沙箱。
可先选择「离线演示」验证界面。详细操作见 [聊天界面说明](docs/chat_ui.md)。

现场任务接入、无搜索模式、共享预算、收尾与缓存见
[现场运行优化说明](docs/现场运行优化说明.md)。`evaluation prepare` 只导入任务；
`evaluation run --profile classroom` 使用真实模型并默认关闭搜索/抓取。

记忆和评测的安装、Mid Test 运行、未来测试配置、接口及指标口径见
[使用说明](docs/memory_evaluation.md)。模块边界见 [接口文档](docs/module_api.md)。
已完成内容、验证证据和老师要求的对应关系见 [模块 C 完成情况](docs/模块C完成情况与作业要求对应.md)。
当前 Mid Test 联调已停止，已确认问题、责任分工和修复验收条件见 [问题交接](docs/Mid_Test_问题交接.md)；运行记录和产物仅保留在本机，不随代码提交。

离线验证（不调用模型 API）：

```powershell
python -m pip install -r requirements.txt
python -m evaluation run --suite evaluation/examples/offline-suite.json --mode offline --sandbox local --human unattended --judge off --consolidate off
```

真实测试（需配置 HKGAI/DeepSeek 环境变量并启动 Docker）：

```powershell
docker build -t multi-agent-sandbox -f runtime/Dockerfile .
python -m evaluation run --suite evaluation/suites/midtest/suite.json --human interactive --memory on
```

每个场景使用新的工作区；同场景任务连续执行并保留成果。运行记录和报告默认保存在 `.evaluation/`，离线结果不代表已经通过老师的 Mid Test。
