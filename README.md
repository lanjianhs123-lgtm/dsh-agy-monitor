# DSH × Antigravity Monitor (`dsh-agy-monitor`)

面向 **DeepSeek Harness (DSH) Lead + Antigravity CLI (`agy -p`)** 协作工作模式的轻量派单桥接器与原生无黑框桌面实时轨迹监视台。

核心理念：**尽量少用付费 DSH（只做任务归类、脱敏与薄调度），把重活主力交给 Antigravity，并以 1:1 对话轨迹的方式实时旁观每一步思考、工具调用与子任务回传。**

---

## 核心特性

### 1. 实时对话与执行轨迹监视（默认首屏）
- **左侧现场列表**：自动聚合活跃与历史的 `AGY 对话` 和 `DSH 会话`，运行中任务呼吸灯置顶，支持按类型筛选与关键词搜索。
- **中央沉浸式轨迹流（1.5 秒自动刷新）**：
  - **`AGY 对话`**：清晰呈现 DSH 派发指令 → Antigravity 每一步思考（耗时与 thinking token）、读文件 / 改代码 / 跑命令 / 搜索工具调用（点击可展开完整参数与输出）→ 流式回复与 429 自动切换记录。
  - **`DSH 会话`**：呈现用户指令 → DSH `reasoning` 思考链（可折叠记忆展开态）→ 配对的工具调用与结果输出；当 DSH 调用 `ask_agy.py` 时，**自动穿透内嵌对应的 Antigravity 实时子轨迹**。
- **跟随最新**：默认追踪当前活跃现场，向上翻阅历史记录时不强制拉到底。

### 2. 一键接管 DSH 开的 Antigravity 会话
- **图形接管（`接管会话` / 左下角 `AGY 接管控制台`）**：无黑框拉起官方 Antigravity Web Hub（`agy --hub --hub-port 4400`，`http://127.0.0.1:4400`），可总览并继续与任意 CLI 会话对话。
- **终端直达（`终端直达`）**：打开独立交互式终端执行 `agy --resume <conversation_id>`，直接切入指定会话上下文。

### 3. 原生无黑框 Windows 桌面客户端
- 基于 `pywebview` + `EdgeWebView2` 封装，通过 `pythonw.exe` 启动，**彻底消除 CMD 黑框闪烁**。
- **单实例防多开**、高 DPI 适配、多尺寸高清 `.ico` 图标、**深/浅双主题联动 Windows 原生标题栏**。
- **一键置顶迷你小窗**：点击右上角 `置顶小窗`，自动缩成 `740×218` 屏幕角落置顶悬浮条，随时盯盘。
- 若本机 WebView2 环境异常，自动回退为 Edge/Chrome `--app` 无地址栏独立窗口。

### 3. 健康体检与统计审计视图
- 一键切换 `统计审计` 视图：查看 **每派 1 单 DSH 自转步数**、**绕开 AGY 的未派单会话花费**、**AGY 派单成功率与真实报错**、**DSH 自读搜 / 轮询次数**。
- 明确区分 **单次峰值上下文** 与 **多步累计缓存重读**（避免将 N 步累加缓存误认为单次窗口体积）。
- 区分账号额度渠道（`deepseek-account` 默认 ¥0）与按量 API 估算单价（表内标 `~`），支持一键全部设为 ¥0 或自定义单价。

### 4. `ask_agy.py` 轻量派单桥接器
- 纯 Python 标准库实现，严格调用官方未修改的 `agy -p --output-format stream-json`。
- 自动处理 Windows UTF-8 中文编码与无告警执行模式（避免 Windows 下 `--mode auto` 沙盒回退告警）。
- **实时流式轨迹落盘**：写入 `~/.agy-bridge/traces/<dispatch_id>.jsonl` 与 `~/.agy-bridge/live_state.json`。
- **增量记账**：自动按 `conversation_id` 计算本轮真实 Token 与耗时增量（`delta_usage` / `delta_duration_seconds`），防止多轮续接重复叠加。
- **429 自动故障转移**：遇到配额/429 错误默认自动切换备选模型（如 `sonnet`）重试一次，并在日志与界面中完整保留真实报错原因。

---

## 目录结构

```text
dsh-agy-monitor/
├── ask_agy.py                  # DSH -> agy -p 轻量派单桥接器（纯标准库）
├── dashboard/
│   ├── server.py               # 本地 HTTP 服务、轨迹解析与健康审计后端
│   ├── desktop_app.pyw         # 无 CMD 黑框原生 Windows 桌面客户端入口
│   ├── index.html              # 双模式前端界面（实时轨迹 + 统计审计 + 迷你小窗）
│   ├── generate_icon.py        # 多尺寸高清图标生成脚本
│   ├── app_icon.ico            # 桌面应用图标
│   ├── favicon.svg             # 矢量图标
│   └── fonts/                  # 自托管 Fira Sans / Fira Code woff2 字体
├── templates/
│   └── AGENTS.example.md       # 薄 Lead 协作规则模板（可按需复制到你的工作区）
├── launch.bat                  # 通用无黑框启动脚本
├── install_shortcut.ps1        # 一键在桌面创建无黑框快捷方式
├── requirements.txt            # 桌面端可选依赖
├── LICENSE                     # MIT License
└── .gitignore
```

---

## 快速开始

### 环境要求
- **Python 3.14+**（内置 `compression.zstd` 标准库；若使用旧版 Python，请额外安装 `zstandard`）
- 本机已安装官方 Antigravity CLI（`agy`），可通过 `PATH`、`%LOCALAPPDATA%\agy\bin\agy.exe` 或环境变量 `AGY_PATH` 自动探测
- （仅桌面客户端需要）Windows 10/11 + Edge WebView2 Runtime

### 1. 安装依赖

```powershell
# 仅使用纯网页版或 ask_agy.py 时无需安装第三方依赖
# 使用原生无黑框桌面客户端时安装：
pip install -r requirements.txt
```

### 2. 启动桌面监控台

- **方式 A（推荐，生成桌面图标双击直开）**：
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\install_shortcut.ps1
  ```
  完成后直接双击桌面上的 **`DSH协作监控台`** 即可无黑框启动。

- **方式 B（双击启动脚本）**：双击 `launch.bat`。

- **方式 C（纯浏览器模式）**：
  ```powershell
  python .\dashboard\server.py --port 18765 --open
  ```

### 3. 在 DSH 工作区集成 `ask_agy.py`

1. 将 `templates/AGENTS.example.md` 复制到你的工作区根目录并重命名为 `AGENTS.md`，将里面的 `<path-to-repo>` 替换为本仓库的实际路径。
2. 在 DSH 会话中即可通过以下命令派单：
   ```powershell
   python "<path-to-repo>\ask_agy.py" --cwd "<project-dir>" -p "<简洁任务单>"
   ```

常用参数：`--model`（默认 **`helium-high`** 快速主力，支持 `fast` / `hydrogen-high` / `helium` / `neon` / `neon-high` / `sonnet` / `opus` / `orchestrator`）、`--fallback-model`（默认 `sonnet`）、`--mode`（默认 `accept-edits`，只读分析用 `plan`）、`--new`（强制开新会话）、`--isolated`（不复用同项目其他活跃会话，单独开辟支线）、`-f <task.md>`（从文件读取长指令）。

> **防冷启动提示**：`ask_agy.py` 默认按 `--cwd` 绑定项目唯一主会话；即使调用方误传了新的 `--session` 名字，4 小时内未满 6 轮也会自动续接活跃会话以复用 Prompt Cache。

---

## 隐私与安全说明

- 所有数据**仅在你的本机 `127.0.0.1` 读取与展示**，无任何遥测、外传或云端服务。
- 界面所需的 `Fira Sans` 与 `Fira Code` 字体已随仓库本地自托管，零外部 CDN 依赖。
- 运行时产生的会话历史、轨迹与配置均位于当前用户主目录 `~/.agy-bridge/`，不会写入本仓库目录。

---

## 许可协议

- 本项目代码采用 [MIT License](LICENSE)。
- 附带字体 `Fira Sans` 与 `Fira Code` 遵循 SIL Open Font License 1.1。
