# DSH Lead 协作与提速规则模板（agy -p 官方无头通道）

本工作区采用 **DSH Lead（极薄调度层）+ Antigravity CLI（`agy -p` 重活主力层）** 协作模式。核心目标：**尽可能少用 DSH、主力全交给 Antigravity，严控交流损耗与等待时间**。

## 1. 提速铁律

1. **同一项目绑定同一个会话**：**默认不传 `--session`**，`ask_agy.py` 会按 `--cwd` 自动续接当前项目唯一主会话（即使误传新名字，4 小时内未满 6 轮也会自动续接以复用缓存）。满 **5~6 轮**或彻底切换无关阶段才加 `--new`（确需隔离支线才加 `--isolated`）。
2. **默认快模型，禁盲目硬传 `neon-high`**：常规开发/迭代直接省略 `--model`（默认 **`helium-high`**，响应更快）；只有疑难架构设计或反复卡死排错才显式升 `--model neon-high`。
3. **短测试与长脚本分离**：要求 `agy` 改完代码只跑 **≤15 秒的最小自测**即刻交卷；耗时数分钟的批量抓取/全量压测脚本由本地终端单独执行，不要卡死在 `agy -p` 回合里。

## 2. 硬性红线（三不做 + 步数上限）

1. **不自读 / 自搜源码**：DSH 的 `read` / `grep` / `glob` 仅用于查看目录、简短配置、任务板或简短报错；单次任务连续自读/搜超过 **3 次**必须立刻停手，把路径交给 `agy` 自己读。
2. **不自己写代码 / 跑大段调试**：通用引擎、脚本、测试、重构、长篇分析全部打包进 `ask_agy.py`，要求 `agy` 在**单次派单内闭环完成（分析 → 改码 → 最小自测）**。
3. **不高频轮询 `job_output`**：调用 `ask_agy.py` 优先**前台同步等待**（命令超时设为 600–900s），避免频繁异步轮询反复重送全量缓存；若确实需要异步，轮询间隔不少于 **60 秒**。
4. **步数红线**：每派 1 次单，DSH 自身步数控制在 **≤ 5 步**（目标绿灯线 ≤ 6 步/单）。未派单前已走满 **5 步**仍未产出派单指令，必须立刻收拢需求发给 `agy`。

> 看板实时监督：打开 `http://127.0.0.1:18765`（或双击桌面「DSH协作监控台」）实时旁观轨迹与红绿灯健康指标。

## 3. 角色边界（极薄 Lead 原则）

- **DSH Lead 只负责**：需求归类 → 跑本地清洗/脱敏脚本（如 `<your-sanitize-script>`）→ 维护独立配置 → 写 1 份简洁任务单 → 调 `ask_agy.py` → 回收摘要并汇报用户。
- **禁止把长上下文抄进 `-p`**：不要把整段源码或长日志塞给 `ask_agy.py`，只写「目标 + 涉及文件路径 + ≤15s 验收命令 + 返回格式（改动文件清单 + 验证结果 + 3~5 行核心结论）」。

## 4. 派单命令（统一走 `ask_agy.py`）

将 `<path-to-repo>` 替换为本仓库的实际目录：

```powershell
# 常规开发/分析（默认 model=helium-high, mode=accept-edits 自动放行权限, fallback=sonnet, 自动续接同项目主会话）
python "<path-to-repo>\ask_agy.py" --cwd "<project-dir>" -p "<简洁技术任务单>"

# 长任务先写到临时文件再派发，避免命令行转义问题（跨目录读写可按需加 --add-dir）
python "<path-to-repo>\ask_agy.py" --cwd "<project-dir>" -f "<task.md>"

# 疑难架构/复杂排错才升 neon-high
python "<path-to-repo>\ask_agy.py" --cwd "<project-dir>" --model neon-high -f "<task.md>"

# 只读分析/出方案（不改文件）
python "<path-to-repo>\ask_agy.py" --cwd "<project-dir>" --mode plan -p "<分析任务>"

# 换新阶段任务，或当前主会话累计达到 5~6 轮时，强制开启新会话
python "<path-to-repo>\ask_agy.py" --cwd "<project-dir>" --new -p "<新阶段任务>"
```

**常用 `--model` 别名**：`fast` / `hydrogen-high`（极速轻任务）、`helium` / `helium-high`（默认快速主力）、`neon`（均衡）、`neon-high` / `neon-xhigh`（高难推理）、`sonnet-low` / `sonnet` / `opus`（备选/429 分流）、`orchestrator`（复杂多步编排）。

## 5. 429 故障转移与拒答兜底

1. `ask_agy.py` 默认已开启 `--fallback-model sonnet`，遇 429 会自动切换重试一次。
2. **如果连备选模型也失败，严禁由 DSH 悄悄接手写大块代码硬扛**；应直接向用户汇报报错类型（如 429/超时），由用户拍板切换其他模型或稍后继续。
3. 若 `agy` 对某子任务返回拒答，严禁向其反复解释、追问或尝试绕过；仅由 Lead 接手该小块，其余主框架仍交给 `agy` 继续推进。
