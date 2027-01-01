# KiCad AI Assistant

KiCad AI Assistant 是一个 KiCad 动作插件，在 KiCad 内部直接嵌入了由大语言模型（LLM）驱动的聊天面板。插件内置 [MCP](https://modelcontextprotocol.io/) 服务器，并暴露了丰富的工具集，让 LLM 能够通过自然语言对话读取和编辑原理图与 PCB。

已在 **KiCad 10.0 / Linux & Windows** 上验证。

[![CI](https://github.com/paul356/KiCad-AI-Assistant/actions/workflows/ci.yml/badge.svg)](https://github.com/paul356/KiCad-AI-Assistant/actions/workflows/ci.yml)

**欢迎贡献！** Bug 报告、功能建议和 Pull Request 都非常欢迎——参见[贡献指南](#贡献指南)了解如何开始。

## 目录

- [KiCad AI Assistant](#kicad-ai-assistant)
  - [目录](#目录)
  - [前置条件](#前置条件)
  - [安装](#安装)
    - [1. 克隆仓库（可选）](#1-克隆仓库可选)
    - [2. 安装插件](#2-安装插件)
    - [3. 创建插件虚拟环境](#3-创建插件虚拟环境)
    - [4. 在 KiCad 中加载插件](#4-在-kicad-中加载插件)
  - [插件配置](#插件配置)
  - [独立 MCP 服务器](#独立-mcp-服务器)
  - [功能概览](#功能概览)
  - [工具列表](#工具列表)
    - [项目工具](#项目工具)
    - [符号库](#符号库)
    - [原理图编辑](#原理图编辑)
    - [原理图分组](#原理图分组)
    - [原理图分析](#原理图分析)
    - [层次化图纸](#层次化图纸)
    - [PCB 封装库](#pcb-封装库)
    - [PCB 查询](#pcb-查询)
    - [PCB 编辑](#pcb-编辑)
    - [PCB 布线](#pcb-布线)
    - [PCB 摆放](#pcb-摆放)
    - [PCB 分组](#pcb-分组)
    - [PCB 区域](#pcb-区域)
    - [DRC 与设计规则](#drc-与设计规则)
    - [版本管理与导出](#版本管理与导出)
    - [技能系统](#技能系统)
    - [KiCad IPC](#kicad-ipc)
  - [项目结构](#项目结构)
  - [常见问题](#常见问题)
  - [贡献指南](#贡献指南)
  - [许可证](#许可证)

## 前置条件

- KiCad 10.0 或更高版本
- [`uv`](https://github.com/astral-sh/uv) — 管理 Python 虚拟环境并自动安装所需 Python 版本
  - Linux/macOS：`curl -Lsf https://astral.sh/uv/install.sh | sh`
  - Windows：`powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`
- OpenAI、Anthropic、Amazon Bedrock 或兼容 LLM 提供商的 API Key（Ollama 不需要）

## 安装

### 1. 克隆仓库（可选）

仅当你需要从源码构建插件或参与项目开发时才需要此步骤。如果从 Releases 页面下载预构建的插件，可跳过此步骤。

```bash
git clone https://github.com/paul356/KiCad-AI-Assistant.git
cd KiCad-AI-Assistant
```

### 2. 安装插件

发布页提供两个压缩包：

- `kicad_ai_assistant.zip` — 用于手动安装和面板内更新器。
- `kicad_ai_assistant_pcm.zip` — 用于 KiCad 的插件与内容管理器（Plugin and Content Manager，"Install from File…"）。

两者安装的插件内容相同，但安装后的文件夹名不同（手动安装为 `kicad_ai_assistant/`，PCM 安装为 `com_github_paul356_kicad-ai-assistant/`）。下文的 `10.0` 是你的 KiCad `<major>.<minor>` 版本。设置 `KICAD_DOCUMENTS_HOME` 可在所有系统上覆盖文档目录。

| 系统 | 手动安装：`scripting/plugins` | PCM 安装：`3rdparty/plugins` |
|------|-------------------------------|------------------------------|
| Linux | `~/.local/share/kicad/10.0/scripting/plugins` | `~/.local/share/kicad/10.0/3rdparty/plugins` |
| macOS | `~/Documents/KiCad/10.0/scripting/plugins` | `~/Documents/KiCad/10.0/3rdparty/plugins` |
| Windows | `%USERPROFILE%\Documents\KiCad\10.0\scripting\plugins` | `%USERPROFILE%\Documents\KiCad\10.0\3rdparty\plugins` |

从 [Releases 页面](https://github.com/paul356/KiCad-AI-Assistant/releases) 下载 `kicad_ai_assistant.zip`，解压到上表对应的手动安装目录：

**Linux:**
```bash
KICAD_PLUGIN_DIR=~/.local/share/kicad/10.0/scripting/plugins
mkdir -p "$KICAD_PLUGIN_DIR"
unzip kicad_ai_assistant.zip -d "$KICAD_PLUGIN_DIR"
```

**macOS:**
```bash
KICAD_PLUGIN_DIR=~/Documents/KiCad/10.0/scripting/plugins
mkdir -p "$KICAD_PLUGIN_DIR"
unzip kicad_ai_assistant.zip -d "$KICAD_PLUGIN_DIR"
```

**Windows (PowerShell):**
```powershell
$KICAD_PLUGIN_DIR = "$env:USERPROFILE\Documents\KiCad\10.0\scripting\plugins"
New-Item -ItemType Directory -Force -Path $KICAD_PLUGIN_DIR
Expand-Archive -Path kicad_ai_assistant.zip -DestinationPath $KICAD_PLUGIN_DIR
```

压缩包已经包含 `kicad_ai_assistant/` 根目录。请保持这个名称，以便文档中的 `cd`/安装命令和手动安装约定保持一致；重命名已安装目录不受支持。不要把这个压缩包手工解压到 `3rdparty/plugins`——该目录由插件与内容管理器管理，手工复制的文件夹不算 PCM 安装。

**插件与内容管理器（PCM）：** 打开 **Preferences → Plugin and Content Manager → Install from File…**，选择 `kicad_ai_assistant_pcm.zip`。KiCad 会把它解压到 `<3rdparty>/plugins/com_github_paul356_kicad-ai-assistant/`；该包目录就是插件目录（`__init__.py` 直接位于其中）。不要自行解压这个压缩包。PCM 更新会保留 `.venv` 和 freerouting JAR（`keep_on_update`）；更新后请重新运行安装脚本，让虚拟环境安装匹配的 `kcaa` 版本。

或从源码构建：

```bash
# 在仓库根目录执行：
make dist-plugin          # 生成 dist/kicad_ai_assistant.zip（手动安装 + 更新器）
make dist-pcm             # 生成 dist/kicad_ai_assistant_pcm.zip（PCM 安装）

# Linux:
KICAD_PLUGIN_DIR=~/.local/share/kicad/10.0/scripting/plugins
mkdir -p "$KICAD_PLUGIN_DIR"
unzip dist/kicad_ai_assistant.zip -d "$KICAD_PLUGIN_DIR"

# macOS:
KICAD_PLUGIN_DIR=~/Documents/KiCad/10.0/scripting/plugins
mkdir -p "$KICAD_PLUGIN_DIR"
unzip dist/kicad_ai_assistant.zip -d "$KICAD_PLUGIN_DIR"
```

### 3. 创建插件虚拟环境

在已安装的插件目录中运行安装脚本，创建 `.venv`、从 PyPI 安装 `kcaa`、安装 **PyMuPDF**（以 `fitz` 导入，用于 PDF 导入），并下载 freerouting JAR。此步骤需要 `uv`；缺少时脚本会打印错误并以非零状态退出，请按 <https://docs.astral.sh/uv/getting-started/installation/> 或[前置条件](#前置条件)中的命令安装。`uv` 会自动安装所需的 Python 版本。

**Linux:**
```bash
cd ~/.local/share/kicad/10.0/scripting/plugins/kicad_ai_assistant
./setup_plugin.sh
```

**macOS:**
```bash
cd ~/Documents/KiCad/10.0/scripting/plugins/kicad_ai_assistant
./setup_plugin.sh
```

**Windows (PowerShell):**
```powershell
cd "$env:USERPROFILE\Documents\KiCad\10.0\scripting\plugins\kicad_ai_assistant"
.\setup_plugin.ps1
```

**Windows (命令提示符):**
```cmd
cd /d "%USERPROFILE%\Documents\KiCad\10.0\scripting\plugins\kicad_ai_assistant"
setup_plugin.bat
```

PCM 安装时，请在 `...\3rdparty\plugins\com_github_paul356_kicad-ai-assistant` 中运行同一个脚本。脚本会从插件目录路径自动检测 KiCad 版本。KiCad 已提供所有必要的环境变量（`KICAD_VERSION`、`KICAD*_DIR` 等），无需 `.env` 文件。

这些说明的简版也会随插件压缩包一起提供（`kicad_plugin/README.md`）。

### 4. 在 KiCad 中加载插件

1. 打开 KiCad 并加载你的项目。
2. 打开 **PCB 编辑器**。
3. 进入 **Preferences → Plugins**，启用 **Enable KiCad API**。面板需要该 IPC 套接字来执行 **Reload PCB**；未启用时该功能会失败，但直接编辑文件的功能仍然可用。本安装包未声明 IPC 运行时，因此 KiCad 不会提示启用，请手动开启。
4. 依次点击 **Tools → External Plugins → Refresh Plugins**。
5. 在插件列表中点击 **KiCad AI Assistant**，打开聊天面板。
6. 进入 **Server → Settings**，输入你的 LLM API Key。

## 插件配置

插件配置文件保存在 KiCad 用户配置目录下的 `kicad/<版本>/kcaa/` 中：

- Linux：`~/.config/kicad/10.0/kcaa/kicad_ai_assistant.json`
- macOS：`~/Library/Preferences/kicad/10.0/kcaa/kicad_ai_assistant.json`
- Windows：`%APPDATA%\kicad\10.0\kcaa\kicad_ai_assistant.json`

该文件在首次保存设置对话框时才会创建，在此之前不存在属于正常现象。

所有设置均可通过插件面板的 **Server → Settings** 修改：

| 设置项 | 说明 | 默认值 |
|--------|------|--------|
| `llm_provider` | LLM 提供商：`openai`、`anthropic`、`ollama` 或 `bedrock` | `openai` |
| `llm_api_key` | LLM API Key（以仅所有者可读权限存储）。`llm_provider` 为 `bedrock` 时，这里是作为 bearer token 使用的 Bedrock API key | *(空)* |
| `llm_model` | 模型名称。`llm_provider` 为 `bedrock` 时填模型或 inference-profile id —— 较新的 Claude 模型要用跨区域 profile 形式，例如 `us.anthropic.claude-opus-5-5`（把 `us.` 换成你所在的区域） | `gpt-4o` |
| `llm_base_url` | 自定义接口地址（覆盖提供商默认地址）；必须使用所选提供商对应的 API 格式 | *(使用提供商默认值)* |
| `llm_aws_region` | Bedrock 端点使用的 AWS region（同时用于 SigV4 签名） | `us-east-1` |
| `llm_aws_access_key_id` | AWS access key id —— 同时设置它和 secret 即改用 SigV4，不再使用 Bedrock API key | *(空)* |
| `llm_aws_secret_access_key` | SigV4 鉴权用的 AWS secret access key | *(空)* |
| `llm_aws_session_token` | 临时 AWS 凭证的可选 STS session token | *(空)* |
| `server_port` | 内置 MCP 服务器固定端口（`0` = 自动选择） | `0` |
| `mcp_tool_timeout_seconds` | MCP 工具调用的单次超时（秒）；超过后本轮对话以明确的超时错误结束。重启插件后生效 | `300` |
| `show_tool_log` | 默认显示工具调用日志面板 | `true` |
| `llm_context_tokens` | LLM 上下文窗口总 token 数 | `128000` |
| `llm_compact_threshold` | 上下文使用率超过此比例时触发压缩 | `0.70` |

### 支持的 LLM 提供商与 API 格式

插件实现了四种 LLM API 格式。`llm_provider` 选择插件使用的格式（通信协议），并**不会**自动适配任意厂商：

| `llm_provider` | 插件使用的 API 格式 |
|----------------|-------------------|
| `openai` | OpenAI Chat Completions API（`/chat/completions`），以及通过 `llm_base_url` 指定的任意 OpenAI 兼容端点 |
| `anthropic` | Anthropic Messages API |
| `ollama` | Ollama 原生 API（本地或自定义端点） |
| `bedrock` | Amazon Bedrock Runtime 原生 `InvokeModel` API，使用 Anthropic Messages 请求体（Claude 模型） |

- **自定义端点必须使用所选格式。** `llm_base_url`（**Server → Settings** 中的 Custom endpoint URL）会走所选提供商的代码路径，因此必须与该 API 格式匹配：`openai` 要求 OpenAI Chat Completions（例如 OpenAI 兼容网关），`anthropic` 要求 Anthropic Messages API，`ollama` 要求 Ollama 原生 API，`bedrock` 使用 Bedrock Runtime 的 `InvokeModel` API。
- **不支持其他厂商的原生 API 格式。** 插件不会在格式之间转换，也不会自动探测端点使用哪种 API。如果某个服务提供 OpenAI Chat Completions 兼容端点，请选择 `openai` 并填写其自定义 URL；原生 API 不属于上述四种格式的服务无法使用。
- **模型名称原样传递。** 插件不校验模型名；输入的模型必须存在于所选提供商/端点，并且支持工具调用（function calling）。若启用 **Model supports vision**，模型还必须支持图像输入。

**Server → Settings** 设置对话框中的提供商选择器上方也会显示同样的说明。

### Amazon Bedrock

Bedrock 请求走原生 Bedrock Runtime 的 `InvokeModel` API（而不是 OpenAI 兼容端点——后者只服务非 Claude 模型），使用 Anthropic Messages 格式。鉴权方式自动选择：

- **Bedrock API key** —— AWS 凭证字段留空，把 key 填入 `llm_api_key`；它作为 bearer token 发送。
- **AWS SigV4** —— 设置 `llm_aws_access_key_id` + `llm_aws_secret_access_key`（可选 `llm_aws_session_token`）；请求将按配置的 `llm_aws_region` 进行 SigV4 签名。

请使用账号/区域中已启用的模型 id —— 跨区域 inference-profile id 通常最省心，例如 `us.anthropic.claude-opus-5-5`，或带版本号的 id 如 `us.anthropic.claude-sonnet-4-5-20250929-v1:0`。可用 `aws bedrock list-inference-profiles --region <region>` 列出可用项。响应会以单块形式流式显示在聊天面板中，因为 Bedrock 的流式传输采用二进制分帧，插件的传输层不会解码。

## 独立 MCP 服务器

你也可以将 `kcaa` 作为独立 MCP 服务器运行，无需 KiCad 插件。适用于与其他 MCP 客户端集成（如 Claude Desktop、Cursor）。

在工作目录创建 `.env` 文件：

```dotenv
KICAD_SEARCH_PATHS=/home/user/pcb
KICAD_APP_PATH=/usr
KICAD_VERSION=10.0
KICAD_CONFIG_DIR=~/.config/kicad/10.0
KICAD_3RD_PARTY=~/.local/share/kicad/10.0/3rdparty
MCP_TRANSPORT=streamable-http
```

然后启动服务器：

```bash
kcaa
```

## 功能概览

- **原理图编辑** — 添加/删除符号、设置/重命名属性、绘制和删除导线、自动连接引脚
- **层次化图纸** — 创建、读取、更新、删除层次化图纸符号和图纸引脚
- **PCB 封装库** — 按名称、描述或标签搜索系统封装库索引；为原理图符号设置封装
- **PCB 同步** — 通过 KiCad IPC 接口触发"从原理图更新 PCB"操作
- **PCB 摆放** — 查询、移动、旋转、翻转、对齐、等间距分布封装；定义或清除板框
- **设计规则** — 查看和修改板级设计规则、网络类以及自定义 DRC 规则
- **DRC** — 调用无界面的 kicad-cli 运行设计规则检查，向助手返回结构化违规项
- **上下文管理** — 当 LLM 上下文接近上限时自动压缩历史消息
- **会话管理** — 保存、恢复、重置当前会话；保存快照以便回退修改
- **技能系统** — 通过用户可定义的 Markdown 技能文件，为 LLM 提供按需工作流指导

## 工具列表

**命名约定** — 前缀 `library_` 表示**库中的定义**；无前缀表示**已放置在板上或图中的实例**。带 `library_` 的工具不返回放置信息。

- `get_library_footprint` — 封装库中的封装**定义**；键为 `library_name` + `footprint_name`，返回焊盘/courtyard/属性；焊盘坐标为封装本地（footprint-local）坐标，没有板级放置锚点。
- `get_footprint` — **PCB 上已放置的封装**；键为 `pcb_path` + `references[]`（世界坐标、旋转、层、属性、焊盘）。
- `list_symbol_properties` — **原理图中已放置的符号**；键为 `schematic_path` + `references[]`（仅属性，不含几何、位置或网络）。
- `extract_schematic_netlist` — 返回**整份网表**，因此带有**每个**已放置符号的放置信息（`components[ref].units[n].position`、`rotation`、每个 unit 的 `body_bbox`、世界坐标 `pins`）；不是廉价的单点坐标查询。
- `find_component_connections` — **单个位号**的放置信息与连接（`project_path` + `component_ref`）；只返回该位号自己的 `component_info`（同样含 `units[n].position`），不返回整份网表。

### 项目工具

| 工具 | 说明 |
|------|------|
| `list_projects` | 查找并列出所有 KiCad 项目 |
| `get_project_structure` | 获取项目结构和文件列表 |
| `open_project` | 在 KiCad 中打开项目 |
| `create_project` | 在指定目录创建最小 KiCad 工程骨架（工程文件、空原理图、空双层板） |

### 符号库

| 工具 | 说明 |
|------|------|
| `sync_symbol_index` | 构建或刷新符号库索引 |
| `get_symbol_sync_status` | 查询符号索引构建进度 |
| `get_symbol_index_stats` | 获取符号索引统计信息 |
| `list_symbol_libraries` | 列出所有符号库；`list_library_symbols` 列出单个库中的符号（按 `library_name` 指定） |
| `search_library_symbols` | 全文搜索已索引的符号 |
| `get_library_symbol` | 按库名和符号名查找符号 |
| `list_library_symbols` | 列出单个库中的符号（按 `library_name` 指定）；`list_symbol_libraries` 列出所有符号库 |
| `get_library_symbol_pins` | 获取符号的引脚定义 |
| `create_symbol_library` | 新建 `.kicad_sym` 符号库（全局第三方或项目级）并在库表中注册 |
| `delete_symbol_library` | 删除空符号库（连同文件、库表条目和索引） |
| `add_symbols_to_library` | 将原理图缓存 `lib_symbols` 中的符号复制到已有符号库 |
| `remove_symbols_from_library` | 从符号库中删除指定符号定义并重新建立索引 |
| `update_library_symbol_pin` | 修改符号库定义中的引脚编号和/或引脚名称（保持文件其余字节不变） |
| `find_symbols_not_in_libraries` | 列出在所有可用符号库中都解析不到的原理图符号（只读） |

### 原理图编辑

| 工具 | 说明 |
|------|------|
| `add_symbol_to_schematic` | 在原理图上放置符号 |
| `create_symbol` | 在符号库中定义新符号（仅定义，不在原理图中放置） |
| `remove_symbol_from_schematic` | 按位号删除已放置的符号 |
| `set_symbol_property` | 设置已放置符号的属性字段和 DNP/BOM/板级/仿真标志 |
| `update_schematic_symbol_pin` | 修改原理图缓存 `lib_symbols` 中的引脚编号和/或引脚名称 |
| `update_schematic_symbol_from_library` | 从符号库刷新原理图缓存 `lib_symbols` 中的符号定义（图形、引脚、单元子符号和定义属性；已放置元件保留自身字段） |
| `rename_symbol` | 重命名已放置符号的位号 |
| `list_symbol_properties` | 列出已放置原理图符号的属性（名称 → 值），不含几何、位置或网络 |
| `get_symbol_text` | 读取已放置符号属性的文本字段几何信息（位置、旋转、对齐、可见性） |
| `set_symbol_text` | 设置已放置符号属性的文本字段几何信息（位置、旋转、对齐、可见性） |
| `delete_symbol_property` | 删除已放置符号的属性 |
| `check_reference_conflicts` | 检查重复的位号 |
| `schematic_plan_wiring` | 只读、确定性的网级连线方案（兼容平面原理图并支持层次多页：逐页连接/正交走线/junction/标签、local/global/hierarchical 语义、跳过项、冲突与跨页 unresolved） |
| `schematic_review_wiring` | 只读层次连线评审（full profile）：逐页逻辑/几何连通性、local/global/层次标签作用域、sheet pin 校验、短路、悬空线、junction 问题、美观指标、逐页 ERC 与叠加图 |
| `schematic_apply_wiring_plan` | 应用连线方案（子集、页过滤、策略/标签覆盖、冲突/unresolved/合法性校验，逐页原子写入 `.bak`，多文件失败回滚） |
| `delete_wire_from_schematic` | 按端点删除导线段 |
| `delete_junctions_from_schematic` | 按坐标删除连接点（junction） |
| `prune_orphan_junctions` | 删除没有引脚或标签连接、且最多只有一条导线或总线经过的孤立连接点 |
| `add_label_to_schematic` | 在指定位置添加局部、全局或层次网络标签；justify 随角度自动设置 |
| `list_labels_in_schematic` | 列出所有局部网络标签 |
| `delete_label_from_schematic` | 删除网络标签 |
| `add_no_connect` | 在引脚坐标处添加不连接（no-connect）标志 |
| `list_no_connects` | 列出所有不连接标志 |
| `remove_no_connect` | 按坐标删除不连接标志 |
| `get_schematic_sheet_info` | 获取图纸尺寸和网格信息 |

### 原理图摆放方案

| 工具 | 说明 |
|------|------|
| `assign_symbols_to_group` | 将符号分配到命名摆放分组（保存在 `placement_group` 属性中） |
| `list_symbol_groups` | 列出所有符号摆放分组及其成员数与边界框 |
| `get_symbol_group` | 获取分组的成员、位置、锚点和边界框 |
| `schematic_plan_placement` | 只读、确定性的流向感知摆放方案（兼容平面原理图并支持层次多页：逐页分组/行列/朝向、不透明 sheet block 平移、指标、预测的评审对齐状态 `predicted_review`/`predicted_review_clean`、违规项） |
| `schematic_review_placement` | 只读层次摆放评审：逐页硬性违规、sheet symbol 不透明块类检查、未分组/未放置/孤立符号、以摆放原点为基准且能检出真实偏移的对齐检查、朝向/同类/分组/间距指标与逐页叠加图 |
| `schematic_apply_placement_plan` | 应用方案（全量、子集、页/sheet block 选择或覆盖），校验层次指纹、导线与硬约束，逐页原子写入 `.bak`，多文件失败回滚 |

### 原理图分析

| 工具 | 说明 |
|------|------|
| `extract_schematic_netlist` | 从原理图提取网表 |
| `find_component_connections` | 查找元件的所有连接 |
| `run_erc` | 运行电气规则检查（调用无界面的 `kicad-cli`）并返回违规项 |
| `identify_circuit_patterns` | 识别常见电路模式 |
| `validate_project` | 项目基本验证 |

### 层次化图纸

| 工具 | 说明 |
|------|------|
| `list_sheet_symbols` | 列出原理图中所有层次化图纸符号 |
| `get_sheet_hierarchy` | 获取完整的图纸层次树 |
| `add_sheet_symbol` | 添加新的层次化图纸符号 |
| `remove_sheet_symbol` | 删除图纸符号（可选删除子文件） |
| `update_sheet_symbol` | 更新图纸符号的属性和几何信息 |
| `add_sheet_pin` | 向图纸符号添加层次化引脚 |
| `remove_sheet_pin` | 从图纸符号删除层次化引脚 |

### PCB 封装库

| 工具 | 说明 |
|------|------|
| `sync_footprint_index` | 构建或刷新封装库索引 |
| `get_footprint_sync_status` | 查询封装索引构建进度 |
| `list_footprint_libraries` | 列出所有可用封装库 |
| `search_library_footprints` | 按名称/描述/标签搜索封装 |
| `get_library_footprint` | 按库名 + 封装名获取封装库中的封装**定义**（焊盘、边界框等），不是板上的封装实例 |
| `list_library_footprints` | 列出单个库中的全部封装（名称及简要元数据）（支持 offset 分页） |
| `find_footprints_not_in_libraries` | 列出板上缺失于所有已索引库的封装 |
| `create_footprint_library` | 创建全局 3rdparty 或项目级封装库 |
| `add_footprints_to_library` | 将显式指定的板载封装导出到库 |
| `delete_footprint_library` | 删除空封装库（连同目录、库表条目和索引） |
| `remove_footprints_from_library` | 从封装库中删除指定封装并重新建立索引 |

### PCB 查询

| 工具 | 说明 |
|------|------|
| `get_board_info` | 获取 PCB 板基本信息 |
| `list_footprints` | 列出板上已放置的所有封装 |
| `get_footprint` | 获取板上已放置封装的详情（按 `references` 列表，每个位号一份结果；含焊盘、属性、Edge.Cuts 几何） |
| `get_footprint_bbox` | 获取封装的 courtyard 边界框 |
| `get_board_bounding_box` | 获取全板封装的联合边界框 |
| `list_nets` | 列出板上所有网络 |
| `list_tracks` | 列出走线段和圆弧，按连通性归并为走线，可按网络和层过滤 |
| `list_vias` | 列出过孔的位置、外径、孔径、层和网络，可按网络过滤 |
| `get_ratsnest` | 获取未布线飞线（ratsnest） |
| `score_placement` | 评估当前 PCB 摆放质量，并报告结构化合法性诊断（仅诊断，不计入 `J`） |
| `suggest_placement_order` | 获取推荐的封装放置顺序 |

### PCB 编辑

| 工具 | 说明 |
|------|------|
| `get_board_outline` | 读取板框（Edge.Cuts）图形元素 |
| `clear_board_outline` | 清除板框 |
| `add_board_outline_segment` | 向板框添加直线段 |
| `add_board_outline_arc` | 向板框添加圆弧 |
| `set_board_outline_rect` | 设置矩形板框（支持圆角） |
| `pcb_add_text` | 在丝印、装配或用户层添加板级文本（`gr_text`） |
| `pcb_list_text` | 列出板级文本，可按层过滤 |
| `pcb_update_text` | 修改板级文本的内容、层、位置、角度或样式 |
| `pcb_delete_text` | 按 uuid 删除板级文本 |
| `set_footprint_property` | 设置或创建封装的属性字段 |
| `get_footprint_text` | 读取封装文本字段的字号、笔画宽、位置、角度、对齐、层和可见性 |
| `set_footprint_text` | 设置封装文本字段的字号、笔画宽、位置、角度、对齐或可见性 |
| `add_footprints_to_pcb` | 从封装库批量导入封装并按焊盘逐一指定网络后放到板上 |
| `remove_footprints_from_pcb` | 按位号从板上删除封装（支持批量） |
| `sync_pcb_from_schematic` | 无界面纯文件方式将原理图元件+网络同步到板上，支持层次多页原理图（覆盖全部子页、逐器件 sheet 关联、完整层次网络；默认 dry-run） |

### PCB 布线

| 工具 | 说明 |
|------|------|
| `pcb_route_pad_to_pad` | 用带避障的布线器（PNS 推挤或网格 A*）在两个焊盘之间布一条走线，可跨层并通过过孔衔接 |
| `pcb_route_points` | 在同一网络的既有铜（焊盘、走线/圆弧、过孔）上任意两点间布线以进行局部修补；校验端点、将走线/圆弧内部端点切分为真实顶点，并沿用连通性与同网接触校验 |
| `pcb_route_plan` | 只读粗布规划（Stage A 拥塞图 + Stage B 子网分解/协商）：返回 `plan_id` 与简洁软意图报告，含网/子网粗粒度区域走廊、走廊层覆盖、优先级/难度/估算代价、过孔预算/偏好、迭代 `stopped_reason`/`overflow_trend`（默认 `max_iterations=10`、`stagnation_patience=4`）、不可布原因及失败分类/分组、建议动作与可操作热点；密集锚点/层序列/换层点仅在 `include_detailed_guide=True` 时返回；不写盘 |
| `pcb_route_preflight` | 对选定计划子网执行只读 PNS 预检/试运行，使用与执行相同的软走廊/覆盖请求与门禁：报告逐子网可行性及 `blocking_class`（`planning_unrouted`/`not_realizable_by_pns`/`actionable_constraint`）、阻塞原因、走廊/层/过孔/焊盘/位号/热点证据、失败分类与建议动作，并返回前后不变的板哈希；取消时返回结构化 `cancelled`，过期计划视为不可用且不驱逐条目；不写板/铜/备份/检查点，也不修改/清理计划注册表 |
| `pcb_route_replan` | 只读选择性重规划剩余/失败计划子网（`subnet_ids=None` 表示全部未执行项），可选部分 Stage-B 协商 `options`（`max_iterations`、`stagnation_patience`、`pres_fac_init`、`pres_fac_mult`、`pres_fac_cap`、`history_growth`、`via_penalty_mm`）合并校验；结构性 Stage-A 选项（`pitch_mm`、`track_width_mm`、`clearance_mm`、`via_diameter_mm`）需新建计划，变更会在修改前被拒绝；保留计划 id/板绑定/已执行集合/成功铜皮及未选中项/走廊，返回 `replanned_subnet_ids`、`superseded_entries`（新旧状态/分类）、更新后的选项/摘要/选中子网、`written_ids: []`、`failed_ids` 与剩余 id；不写铜、不清理注册表，不自动执行或触发 DRC→返工循环 |
| `pcb_route_execute` | 按计划执行选定子网的 PNS 细化布线（仅 Stage C），默认使用软走廊（走廊固定层序列与过孔预算；PNS 负责局部绕行与过孔位置容差），支持网/子网选择器与逐子网覆盖；执行前自动保存逐字节检查点并返回 `checkpoint_id`/哈希/`restore_guidance`，失败返回结构化分类/分组/建议动作，提供一致的已写/失败/剩余 id 别名，仅原子写入成功子网，不做自动重试/返工/回滚，拒绝失效计划与外部冲突 |
| `pcb_review_routing` | 只读布线评审报告：按类型分组的 DRC（含网络/位号归并）、未连接飞线对、长度/skew 规则违例、每网状态和可选叠加图 PNG；不写板、不自动返工 |
| `pcb_clear_affected_nets` | 报告或清理被移动封装焊盘所属网络的铜箔：默认只读（`dry_run=True`）列出每网走线/圆弧/过孔数量、层、坐标范围与连通性；显式 `dry_run=False` 时仅删除这些网络的 segment/arc/via，其它网络、封装和所有 zone 字节保持不变，沿用板级锁、原子写与 `.bak`，不自动重新规划 |
| `pcb_add_vias` | 一次写入添加一个或多个通孔过孔，写入前按网络类和间距规则校验 |
| `pcb_delete_tracks` | 按端点坐标删除走线段和圆弧 |
| `pcb_delete_vias` | 按 (x, y) 坐标删除过孔 |
| `pcb_get_length_report` | 只读测量已写入铜箔的长度（单网/组/差分对/整板）：焊盘到焊盘与全铜两种口径、分层时延、对内 skew/耦合度，并对照板子的 `.kicad_dru` 长度/skew 约束 |
| `pcb_route_diff_pair` | 把差分对作为一条走廊布线，展开为两条耦合走线：边到边间距取自对的网络类、转弯共圆心、换层过孔成对放置（`via_gap` 是下限而非上限）；板子要么得到完整的一对，要么保持字节不变 |
| `pcb_tune_length` | 用圆弧蛇形走线把网络调到绝对铜长，或把一组对齐到其中最长成员；`tolerance_mm` 必填，调谐只加长（不缩短网络、不删过孔），全有或全无，写后复测不合格即回滚 |
| `pcb_tune_diff_pair_skew` | 只在差分对短边的非耦合段内加长以收敛 skew；长边与耦合段铜箔保持不动，`max_uncoupled_mm` 传入时是硬上限，全有或全无，写后复测不合格即回滚 |
| `pcb_get_impedance` | 只读计算某一铜层走线的闭式阻抗：依据板子自身叠层数据给出 Hammerstad-Jensen 微带、嵌入微带、IPC-2141A 带状线与边缘耦合 `Zdiff`，响应中包含模型适用范围及超范围告警 |
| `pcb_solve_impedance` | 只读求解：用二分法求目标 `Z0` 的线宽，或目标 `Zdiff` 的间距（默认）/线宽，搜索区间限制在模型适用范围内；不可达时报告可达区间，绝不写入规则或网络类 |
| `set_stackup_layer` | 保持原格式地修改一个已存在的叠层记录的电介质厚度 `thickness_mm` 和/或相对介电常数 `epsilon_r`：写入前完成校验，保留文件其余每一个字节，仅在确有改动时写入 `.bak` 备份（结果字节完全相同时不写入、不生成备份），并让推导出的板厚及阻抗/长度读取工具立即反映修正后的叠层 |
| `set_board_layer_count` | 将板子的铜层数量和层角色改为 2/4/6 层预设，同时更新 `(layers ...)` 表和 `(setup (stackup ...))` 块；默认 `dry_run=True`，缺少叠层时创建标准 FR4 叠层，目标层数等于当前层数时为无操作，若被移除的层上仍有走线/过孔/焊盘/覆铜则拒绝并列出冲突，实际写入以原子方式完成并生成 `.bak` 备份 |

### PCB 摆放

| 工具 | 说明 |
|------|------|
| `set_footprint_position` | 批量移动/旋转一个或多个封装 |
| `flip_footprint` | 将封装在顶层/底层之间翻转 |
| `align_footprints` | 将封装对齐到同一坐标轴 |
| `distribute_footprints` | 沿坐标轴等间距分布封装 |
| `move_footprints_by_delta` | 将封装整体平移 (dx, dy) |
| `start_placement_job` | 启动后台解析摆放任务（全局求解 + 硬合法性闸：真实板框内含、keepout 与开孔）；默认 `dry_run=True`（只读）；闸失败时不写盘并返回结构化违规；报告摆放前后的同一目标函数值 |
| `pcb_plan_placement` | 计算只读、可审阅的摆放方案，返回逐封装 `from`/`to` 位移、目标对比与合法性载荷、绑定板文件指纹的 `plan_id`、规范化 `pcb_path` 与精确内部目标（TTL 1 小时、单次消费），不修改板文件；plan/apply 共用板级锁 |
| `pcb_apply_placement_plan` | 按 `pcb_path` 应用已审阅方案（全部可移动封装或 `refs` 子集）并支持逐封装 `overrides`；在最终精确位置重跑硬合法性闸，拒绝非法/过期/已消费/占用方案或写入失败，指纹校验通过后原子写盘并生成 `.bak` |
| `pcb_review_placement` | 只读摆放评审报告：复用 `score_placement` 的指标/indicators，附排序后的 blocking/diagnostic 合法性违例、HPWL/密度热点与可选叠加图 PNG；不写板、不自动返工 |
| `find_free_pcb_area` | 搜索板上不与已有封装重叠、不侵入 keepout 且位于真实板框内的空闲区域 |
| `get_placement_job_status` | 查询后台解析摆放任务状态 |
| `cancel_placement_job` | 请求取消后台解析摆放任务 |

目标函数、平滑代理、合法化保证与锁定语义见
[摆放目标指南](docs/pcb-placement.md)。显式的"摆放方案 → 评审 → 清理/检查点"外循环与停止判据见
[PCB 智能体工作流指南](docs/pcb-workflow.md)。

### PCB 分组

| 工具 | 说明 |
|------|------|
| `assign_footprints_to_group` | 将封装分配到摆放分组 |
| `list_footprint_groups` | 列出板上所有摆放分组 |
| `get_footprint_group` | 获取分组详情 |
| `move_footprint_group` | 平移已放置的分组 |
| `rotate_footprint_group` | 绕锚点旋转已放置的分组 |

### PCB 区域

| 工具 | 说明 |
|------|------|
| `list_zones` | 列出所有铜皮和禁布区 |
| `add_zone` | 添加铜皮或禁布区 |
| `delete_zone` | 按 UUID 删除区域 |
| `refill_zones` | 重新填充所有铜皮区域 |

### DRC 与设计规则

| 工具 | 说明 |
|------|------|
| `get_effective_design_rules` | 获取所有设计约束（板级规则、网络类、自定义规则） |
| `set_design_rules` | 更新板级设计规则最小值 |
| `set_net_class_rules` | 创建或更新网络类的设计参数 |
| `assign_nets_to_class` | 将网络分配到网络类 |
| `remove_nets_from_class` | 从网络类中移除网络（恢复为 Default） |
| `delete_net_class` | 删除网络类 |
| `add_custom_rule` | 向项目添加自定义 DRC 规则 |
| `del_custom_rule` | 按名称删除自定义 DRC 规则 |
| `run_drc_check` | 运行设计规则检查（调用无界面的 kicad-cli）并返回违规项 |
| `analyze_bom` | 分析物料清单 |
| `export_bom_csv` | 导出 BOM 为 CSV |

### 版本管理与导出

| 工具 | 说明 |
|------|------|
| `save_project_version` | 保存项目版本归档（原理图+PCB+项目文件） |
| `list_project_versions` | 列出已保存的项目版本归档 |
| `restore_project_version` | 将项目文件一起恢复到已保存的归档 |
| `save_pcb_checkpoint` | 保存绑定当前 SHA-256 的轻量、字节精确的板级检查点（可选 label/note/iteration）；存于有界的用户数据检查点目录，不污染项目/仓库 |
| `list_pcb_checkpoints` | 按时间倒序列出已保存的板级检查点（时间、label、note、iteration、hash、id）；不修改板文件 |
| `restore_pcb_checkpoint` | 校验 id/归档/内容 hash 后按检查点精确恢复板文件，并把当前板保存为 `.bak`；原子写且始终显式调用，不自动挑选最优轮次 |
| `save_schematic_checkpoint` | 保存绑定当前 SHA-256 的字节精确原理图检查点（label/note/iteration/keep），存于有界用户数据检查点目录，不污染项目 |
| `list_schematic_checkpoints` | 按时间倒序列出原理图检查点（时间、label、note、iteration、hash、id）；不修改原理图 |
| `restore_schematic_checkpoint` | 校验 id/归档/内容 hash 后按检查点字节精确恢复原理图，并把当前原理图保存为 `.kicad_sch.bak`；仅显式调用 |
| `generate_pcb_thumbnail` | 渲染 PCB 缩略图 |
| `export_pcb_layer_image` | 将整板或单个铜层渲染为图片返回给模型，仅在传入 `output_dir` 时才写出 PNG 文件 |

### 技能系统

| 工具 | 说明 |
|------|------|
| `list_skills` | 列出所有可用的技能文档 |
| `get_skill` | 获取技能文档的完整内容 |
| `add_skill` | 创建新的技能文档 |
| `append_to_skill` | 向已有技能追加内容 |
| `delete_skill` | 软删除技能文档 |

### KiCad IPC

| 工具 | 说明 |
|------|------|
| `check_kicad_ipc_connection` | 检查 KiCad IPC 套接字是否响应 |
| `save_document` | 保存 KiCad 中的活动文档 |
| `reload_kicad` | 在 KiCad 编辑器中显式重新加载文档的专用工具（PCB 通过 IPC；原理图在 IPC 支持时也可重载，KiCad 10 需手动 File → Revert；回合结束后的自动刷新仅限 PCB；失败后不要重试） |

## 项目结构

```
kcaa/
├── main.py                  # MCP 服务器入口
├── pyproject.toml           # 包元数据和依赖
├── run_tests.py             # 测试运行脚本
├── kcaa/                    # MCP 服务器包
│   ├── server.py            # 服务器初始化和工具注册
│   ├── context.py           # 请求上下文管理
│   ├── tools/               # 所有 MCP 工具实现
│   └── utils/               # 工具函数（config.py：Config 单例与 KiCad 路径）
├── kicad_plugin/            # KiCad 动作插件
│   ├── __init__.py          # 插件入口（KiCadAIPlugin）
│   ├── server_manager.py    # 启动/停止 kcaa 子进程
│   ├── llm_client.py        # LLM 代理工具调用循环（OpenAI / Anthropic）
│   ├── context_bridge.py    # 从 KiCad 收集当前项目路径
│   ├── settings.py          # 加载/保存插件配置
│   ├── autorouter.py        # FreeRouting 集成
│   ├── tool_registry.py     # 工具元数据和分类
│   ├── setup_plugin.sh      # Linux/macOS 安装脚本
│   ├── setup_plugin.ps1     # Windows PowerShell 安装脚本
│   ├── setup_plugin.bat     # Windows 批处理安装脚本
│   └── ui/                  # wxPython 聊天面板和设置对话框
├── docs/                    # 功能文档
└── tests/                   # 单元测试
```

## 常见问题

**插件未出现在 KiCad 中：**
- 手动安装：确认使用了文档中的目录名 `<documents>/kicad/<ver>/scripting/plugins/kicad_ai_assistant`（旧说明使用的是 `kicad_ai_plugin`），这样下面的命令才能正常工作。
- PCM 安装：确认 `<documents>/kicad/<ver>/3rdparty/plugins/com_github_paul356_kicad-ai-assistant` 存在，并且来自 `kicad_ai_assistant_pcm.zip`。
- 安装后执行 **Tools → External Plugins → Refresh Plugins**。
- Linux：检查 `setup_plugin.sh` 是否成功完成，并确认插件目录下存在 `.venv/bin/python`。
- Windows：检查 `setup_plugin.bat`（或 `setup_plugin.ps1`）是否成功完成，并确认插件目录下存在 `.venv/Scripts/python.exe`。
- 如果安装脚本失败，参见 [安装脚本排查说明](docs/troubleshooting.md#setup-script-fails-and-the-window-closes)。

**MCP 服务器启动失败：**
- Linux：查看 `~/.config/kicad/` 目录下的插件日志，排查 Python 报错信息。
- Windows：查看 `%APPDATA%/kicad/` 目录下的插件日志，排查 Python 报错信息。

**原理图编辑器编辑后未刷新（KiCad 10）：**
- 在 KiCad 10 中，显式调用 `reload_kicad` 工具无法通过 IPC 重载原理图。修改已经保存到磁盘，请在原理图编辑器中使用 **File → Revert（文件 → 还原）** 加载更改。不要为原理图调用或重试 `reload_kicad`；框架会把原理图刷新留给这一步手动操作。在支持原理图 IPC 重载的新版 KiCad 中，显式调用 `reload_kicad` 工具可按请求重载原理图；回合结束后的自动刷新仍仅限 PCB。

**达到工具调用最大迭代次数（Maximum tool-call iterations reached）：**
- 每个回合最多允许 60 轮工具调用。这是单回合的工作量上限，不是 `reload_kicad` 的重试次数（同一失败调用连续重复时，框架也会提前停止该回合）。复杂板级任务请分阶段完成——例如先完成并检查原理图，再进行摆放，最后布线——不要在单次请求中处理整块板。

**LLM API 报错：**
- 在 **Server → Settings** 中确认 API Key 填写正确。
- 检查 `llm_model` 是否为所选提供商支持的有效模型名称。

## 贡献指南

1. Fork 本仓库
2. 创建功能分支
3. 提交包含测试的修改
4. 发起 Pull Request **指向 `develop` 分支**

> **PR 要求：**
> - 一个 Pull Request 只能包含**一个**修复（fix）、增强（enhancement）或功能（feature）。如果有多个独立的修改，请分别提交为多个 Pull Request。
> - 修改需要包含测试。

> **分支说明：**
> - `develop` 分支用于稳定新特性——请先把修改通过 PR 提交到这里，经过测试和评审后再合入。
> - `main` 分支用于发布版本，在测试通过后，从 `develop` 合并到 `main` 完成发布。

## 许可证

本项目基于 MIT 许可证开源。
