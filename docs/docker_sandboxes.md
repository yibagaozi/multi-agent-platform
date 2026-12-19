# Docker 沙箱管理

真实模型模式需要 Docker 和 Docker Compose。每个会话的沙箱工作区下生成 `compose.json`，
由 Compose 创建角色服务。Docker Desktop 显示可折叠的 `multi-agent-platform-<工作区哈希>` 分组，
展开可查看四个角色。不同会话使用不同分组，保留原有的工作区和无网络隔离。

默认镜像为 `multi-agent-sandbox:2`。首次运行缺少镜像时会自动构建。
可提前运行 `docker build -t multi-agent-sandbox:2 -f runtime/Dockerfile .`。
若通过 `SANDBOX_IMAGE` 指定其他镜像，请事先构建或拉取该镜像。

正常退出仍会删除本次进程使用的容器。异常退出可能留下容器，分组本身不提供故障回收。
历史容器可用以下命令先预览，再执行清理：

```powershell
.\.venv\Scripts\python.exe scripts/cleanup_sandbox_containers.py
.\.venv\Scripts\python.exe scripts/cleanup_sandbox_containers.py --apply
```

脚本只删除已经退出、镜像为 `multi-agent-sandbox` 或其带标签版本（如 `multi-agent-sandbox:2`）、容器名哈希与角色目录匹配，且工作区和
团队仓库挂载均属于本仓库的容器。不使用强制删除，不删除宿主机文件、镜像或数据卷。
运行中、暂停中和其他项目的容器不在清理范围内。清理前后清单保存在
`.evaluation/container-cleanup/`，用于核对其他项目的容器是否保留。

旧容器不能直接修改分组标签。迁移需要重建容器；工作区中的成果与记忆仍保存在宿主机。
容器内部未写入挂载目录的临时文件不会随重建保留。
