# FreeHand Subagents MCP

Languages: [English](README.md) | [Русский](README.ru.md) | [Español](README.es.md) | [中文](README.zh-CN.md) | [हिन्दी](README.hi.md) | [Français](README.fr.md) | [العربية](README.ar.md)

通过独立的 MCP 服务器运行 FreeHand 子会话。FreeHand 使用现有的 MCP 客户端命令连接服务器；另一个 supervisor 进程负责管理子进程及其生命周期。

本仓库目前只支持 MCP 服务器，不包含 FreeHand 补丁工具，也不会修改已安装的 FreeHand 文件。

## 环境要求

- Python 3.9 或更高版本
- 已安装 FreeHand，且可通过 `freehand` 命令使用
- 使用下方安装命令需要 `uv`

此 Python 软件包没有运行时依赖。安装它不会修改 FreeHand 的安装内容。

## 安装

```bash
git clone https://github.com/evgenyigumnov/freehand-subagents-patch.git
cd freehand-subagents-patch
uv tool install .
```

## 快速开始

在 FreeHand 中注册服务器：

```bash
freehand mcp add subagents \
  --env 'FREEHAND_SESSION=${FREEHAND_SESSION}' \
  -- freehand-subagents-mcp
```

检查 FreeHand 是否能发现服务器工具：

```bash
freehand mcp tools subagents
```

通过 FreeHand 的 Bash 路径调用工具。参数必须是 JSON 对象。使用带引号的 here-document，将完整对象传给 `-`：

```bash
freehand mcp call subagents spawn_agent - <<'JSON'
{"task":"Review the error handling in src/ and report concrete issues.","fork_context":true}
JSON
```

多行任务文本的换行应在 JSON 字符串中编码为 `\n`。请使用 JSON 布尔值（`true` 或 `false`）；`-` 参数不会将普通文本转换成 JSON。

## MCP 工具

服务器提供六个工具：

- `spawn_agent`：启动一个 FreeHand 子会话并返回其 `agent_id`。
- `send_message`：将后续指令排入队列，在子会话完成当前轮次后发送。
- `wait_agent`：等待子会话或排队的后续指令完成；超时时返回当前状态。
- `get_agent_activity`：读取子会话近期活动的有限只读快照。
- `stop_agent`：停止子会话及其后代进程组，并丢弃排队的后续指令。
- `list_agents`：列出当前根会话拥有的子会话。

参数、示例、配置、生命周期详情、故障排除、取消注册以及从早期进程内 supervisor 版本升级的方法，请参阅 [MCP 指南](docs/mcp.md)。调用使用 JSON 对象；`list_agents` 接收空对象。
