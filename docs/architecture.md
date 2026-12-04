# Bellis V2 架构概览

本文定义不可妥协的安全边界、单仓目录、四进程拓扑、快慢双主 Agent 事件流骨架与已拍板的关键边界。各最小闭环与内部契约均保持**可演进**：优先服务当前真机切片，后续按真实运行反馈随时调整，不为远期假设提前写死。

## 一、单仓目录与检查策略

单仓统一采用 **Python 3.12（`uv`）+ Rust（`cargo`）**（仅 OBS Stage 与操作台网页为纯原生 HTML/JS）：

```text
bellis/
├── AGENTS.md           # 唯一规则入口与防失控红线
├── docs/               # 精简架构与垂直切片路线图
├── core/               # Rust workspace：realtime-core、channel、watchdog
├── py/                 # 唯一 Python uv workspace：bellis_common、bellis_host、bellis_game
├── web/                # OBS Stage 与本机操作台纯原生 HTML/JS
├── games/              # 游戏适配声明与极简模板配置
├── tests/              # 全部测试、假替身与跨语言 JSON 往返夹具（生产目录零 sim*）
└── lab/                # 临时探针与实验脚本（不纳入主检查门禁，用完即归档/删除）
```

- **本机 Windows 单平台检查**：仅在 Windows 11 x64 本机运行检查，不维护 Linux 容器交叉检查。
- **分层快检查**：默认 `uv run check` 只跑快检查（ruff、pyright、依赖方向与单文件行数红线检查、pytest）；涉及 `core/` 改动或指定 `--all` 时运行 `cargo fmt`/`clippy`/`test`。
- **本地未跟踪资产隔离**：原 V1 真实配置、运行库、音色/Live2D 资源与历史报告统一隔离存放在被 `.gitignore` 忽略的 `.local/` 目录，与新代码完全解耦，需要时按需读取或复制。

## 二、四进程安全拓扑

合并仓库用于消除跨仓契约同步与重复造轮子，**物理安全边界仍由独立进程维持**：

```text
┌─────────────────── Host 进程（Python，非提权）────────────────────────┐
│ 【确定性安全与媒体底座】                                               │
│   安全核（闸门 · 单调 Lease 令牌 · 监督模式 · 急停） · SQLite WAL      │
│   操作台 / CLI（直连安全核） · OBS 应急连接 · 媒体管线(TTS→Stage→VTS)  │
│ 【慢主 Agent 事件流循环（~0.2–1Hz / 事件驱动，只读解说与观众互动）】     │
│   弹幕/投票 · 公开记忆（SQLite 轻量表） · 播放游标回执 · 游戏离散事件   │
│   ──► 口播文本流(→媒体管线) · 仅选项决策/节奏暂缓(→快循环，禁下发目标)   │
└────────────────────────┬─────────────────────────────▲────────────────┘
                         │ 极简本机通道(Py↔Py)          │ 许可续约/急停直连
                         ▼                             │（不经快循环转手）
┌── Game Agent（Python，非提权）─────────┐             │
│ 【快主 Agent 事件流循环（通用交互）】   │             │
│   io -> perception -> skills -> loop   │             │
│   读共享内存最新帧 + 目标事件           │             │
│   → VLM + 少量基础动作/模板（首版）     │             │
│   → 提交动作 & 新帧独立核验            │             │
│   → 向慢循环上报离散语义事件            │             │
└───────────────────┬────────────────────┘             │
                    │ 共享内存(帧/音频) + 单套统一 RPC  │
                    ▼                                  ▼
┌── Realtime Core（Rust，按需提权，最小可信核）─────────┐
│ WGC 采集 · WASAPI 进程回环 · 共享内存写端              │
│ 唯一键鼠写入者：三方权威 · 持键账目 · SendInput · 钩子  │
└───────────────────────────────────────────────────────┘

┌── Watchdog（Rust 极简独立二进制，非子进程）───────────┐
│ 监听 Host 心跳；超时直连 obs-websocket 静音并切安全场景 │
└───────────────────────────────────────────────────────┘
```

- **启动模式**：统一由极简启动入口支持 3 种模式：`game`（独立练游戏：`Game Agent` + `Realtime Core` + 独立许可控制台）、`live`（纯直播：`Host` + `Watchdog`）、`all`（边玩边播：四进程齐开）。
- **进程拉起与连接交付**：`Watchdog` 由启动器并列拉起（不做 Host 子进程）；`Realtime Core` 不提权时直接拉起，游戏需要提权时沿用已验证的按需计划任务；跨进程一次性会话密钥与管道名经 Windows 凭据管理器交付。
- **模型与本地 TTS 路由**：LLM/VLM 与 TTS 均通过薄客户端接口支持多供应商配置、健康冷却与主备回退路由；其中 TTS 同时支持云端 MiniMax WebSocket 与本机/局域网 OpenAI-PCM HTTP 流式服务，不向仓库引入 PyTorch/CUDA 依赖。
- **可选直播外设、四标签本机操作台与两层持久化记忆 + 游戏端会话笔记本**：B 站开放平台弹幕接入（启用时凭据缺失硬拦开播、WS 断线告警重连，文本经 `AudienceHub` 清洗过滤）与本机环回 VTube Studio 形象联动（可选伴生设备不阻塞开播；口型按 Stage 播放游标对齐，急停/暂停/静音走独立路径立即闭嘴并复位表情；白名单表情热键）均默认关闭按配置启用；本机 Web 操作台按功能收拢为 4 个标签页——`运行总控`（核心状态与点击直达的 LLM/TTS 状态胶囊、3 模式代打任务控制、实时自主议程与会话事实监视、直播控制）、`LLM 设置`（完整合并全部槽位路由/备用链/供应商/模型配置）、`TTS 设置`（完整合并语音路由/供应商/音色管理）与`记忆与调试`（游戏长期经验、直播公开记忆、历史清理与测试弹幕）；记忆按生命周期隔离——游戏端同进程维护纯会话级内存工作记忆（`SessionNotebook`，记录当前计划、已完成里程碑、失败尝试、已核实会话事实 `facts`、多活动议程 `agenda` 与实时操作员提示，退出即清空不落库），宿主 SQLite 仅保存两张业务表：直播公开记忆表（`public_memories`，仅基于真实观众发言或投票记录长期偏好/梗，单人游玩与闲聊零弹幕时禁写、屏蔽瞬态游戏流水账）与按 `game_id` 隔离的长期游戏经验表（`game_knowledge`，经隐私/注入/危险操作/瞬态四重确定性网关双侧筛选，写源收敛为操作员与游戏端云端会诊 `LessonLearned`，支持操作台删改并自动召回注入游戏端）；提供按需清空历史能力（启动参数 `--reset-memory`/`--reset-all` 与操作台非直播态 `/api/control/reset-history`），只清理业务记忆表并追加审计事件，绝不破坏 `events` 追加日志与 `lease_tokens` 单调租约表。

## 三、不可妥协的 5 条安全底线

1. **确定性把关不可绕过**：对外发声、切场景、键鼠输入必须经安全核/实时核授权与单调递增 Lease 令牌核验；AI Agent 永不自授权限。
2. **控制通道独立（Out-of-Band）**：急停、暂停、许可吊销、OBS 热键触发与真人键鼠接管直接作用于安全核/实时核，绝不进入 Agent 普通事件队列排队。
3. **三方输入权威与 Fail-Closed 释放**：Rust 实时核仅在“有效输入许可 + 有效控制源心跳 + 帧龄未过期”同时成立时注入输入；失焦、断连、超时、真人接管或急停时立刻释放全部持键并经 `GetAsyncKeyState` 核验物理抬起。
4. **不可信数据隔离（Rule of Two）**：弹幕、观众信息、游戏画面、OCR 与模型输出一律视为不可信数据，不接触凭据，不授予越权能力。
5. **副作用先落盘、重启不重做**：关键副作用经 SQLite WAL 先记意图再执行；重启只恢复状态，永不重放有时效的发声或键鼠操作。

## 四、单循环自主游玩、云端按需会诊与只读主播旁路

智能层摒弃 V1 的三级 LLM 串行接力与重型插件内核，将自主游玩收拢到游戏端单控制循环，宿主慢循环退居安全底座、观众互动与只读旁观解说，且**均可按真实运行需求持续微调，不提前定死**：

- **游戏端单循环自主 Agent（`bellis_game`，游玩主体）**：
  - 画面走共享内存**最新值覆盖（按需拉取）**，绝不将视频帧排入事件队列；仅离散控制/目标事件走有界队列。
  - 内部严格单向分层：`io`（帧/音频读端与实时核提交）→ `perception`（无状态算子、原生无网格截图与视觉指纹/标记叠加，以及游戏适配 `[[agenda]]` 声明）→ `skills`（基础动作原语、统一无网格 `0–1000` `bbox_2d`/`x,y` 与兼容 `[0,1]` 坐标解析、带上限的基线降噪分级新帧核验、`focus_lost`/`takeover` 主因保护与旧代号延迟释放过滤）→ `loop`（统一单层 `FastLoop` 同时承载单次目标、有限连续目标与自主议程不间断游玩，配合 `notebook.py` 与 `advisor.py` 提供 `SessionNotebook`/会话事实/议程状态机与按需云端会诊）。
  - **本地主打 + 云端按需会诊 + 通用自主议程（统一 `FastLoop` + `SessionNotebook`）**：支持三种运行模式——单次目标（`continuous=False`）、有限连续目标（`continuous=True, autonomous=False`，达成目标即停止）与自主议程不间断游玩（`continuous=True, autonomous=True`，从当前游戏配置 `games/<id>.toml` 的通用 `[[agenda]]` 初始化活动队列，有限日常活动全部完成后自动流转至 `repeatable = true` 的开放式主线/探索活动持续游玩，单活动反复卡死自动跳过隔离、连续两个活动失败即 Fail-Closed 停止）；Host 下发单条 `GoalSet`（非替换性 `GoalStuck` 即 Fail-Closed 停止），游戏端单层 `FastLoop` 全程复用单个 `Producer` 代号与跨里程碑持久化的 `StateLoopTracker` 及滚动历史，不重复拆建执行器与心跳，且支持实时注入操作员提示（`HintUpdate`）；默认由本地多模态模型（`fast_vlm` 槽位，缺省锁定 `temperature=0.0`、无网格原生 `0–1000` 定位、精简上下文不重复发送当前里程碑与 4K 像素尺寸）高频推进；仅在开局/计划耗尽、卡死或跨里程碑周期 2–4 状态/动作环路、连续零动作伪完成、或本地模型主动回报 `need_advisor` 时按需调用云端强模型（同步自 `slow_director` 槽位）更新会话事实 `facts`、推进或切换议程活动、规划破局、可选直接下发一步安全脱困动作 `next_action`（复走同一 `parse_agent_decision`、帧变化校验与 `ActionExecutor`/实时核策略门禁）并提炼可复用 `LessonLearned` 经验回写宿主 `game_knowledge`（本地模型连接/503 等 `vlm_error` 不触发云端会诊）；云端不可用时自动退回纯本地推进。
  - **面向未来实时战斗的清晰接缝**：游戏端单进程直接共享 `FrameRing`/`AudioRing` 与 `realtime-core` 的 `producer.generation` 交接机制，后续接入毫秒级实时战斗控制器可在 `bellis_game/loop/` 内同进程切换，无需跨进程请示宿主主播。
- **宿主慢主 Agent（`SlowDirector`，彻底单轨化的只读解说与观众互动旁路）**：
  - 消费合并后的弹幕事件、投票事件、播放游标结果与游戏离散事件；按需经 `game.frame_snapshot` RPC 拉取单张轻量 JPEG 快照辅助解说，绝不将视频流排入队列。
  - **彻底单轨、主动投票与限流非阻塞解说**：`GameController.dispatch_directive` 在代码层无条件拒绝来自 `SlowDirector` 的 `set_goal`/`replace_goal`/`cancel_goal`（返回 `director_read_only`），仅保留操作员控制台下发/取消目标的写权限；`SlowDirector` 仅可只读解说、随时结合直播氛围/观众弹幕/议程进展主动发起观众投票（`vote`，不限于 `pending_decision`）并执行 `resolve_decision`/`pause_pacing`/`resume_pacing`。自主游玩期间通过 `GameLinkSnapshot`（实时同步 `agenda`、`session_facts`、`current_plan`、`recent_milestones`、`recent_steps`、`screen_kind`、`recent_narrative`、`last_highlight`、`last_outcome`）配合里程碑/亮点解说冷却（`commentary_cooldown_s`，缺省 35s）触发非阻塞口播与自动配图，既不断播也不阻塞或干扰游戏控制。
  - 弹幕采用时间窗合并与有界丢旧；高优打断直接取消当前在途推理。
- **宿主 ↔ 游戏端最小事件与快照契约（纯 Python dataclass，按需演进）**：
  - 宿主 → 游戏端：`GoalSet`（含 `hints`/`avoid`/`replace_active`/`continuous`/`autonomous`，仅操作员/宿主编排下发）、`HintUpdate`、`GoalCancel`、`PacingPause`、`PacingResume`、`DecisionResolved`，以及 `host.llm_route`（同步 `fast_vlm` 与 `slow_director` 双槽位）和按需只读 RPC `game.frame_snapshot`
  - 游戏端 → 宿主：`GoalCompleted`、`GoalStuck`、`DecisionNeeded`、`HighlightObserved`、`LessonLearned`、`ControlReleased`、`GameVoiceChanged`、`SceneObserved`、`StepProgress`（含 `advising`/`plan` 计划同步、`advising`/`agenda` 议程与会话事实同步，以及 `milestone` 里程碑完成进度）
  - 同仓共享同一份 Python 定义，零代码生成，后续需要增删字段直接同提交修改。

## 五、统一单套实时核协议与轻量化边界

- **显式模块化装配**：直接构造、依赖注入与统一 `quiesce()`/`close()` 清理栈；零插件内核、零 Profile/Patch DSL。
- **单套通道与许可协议**：
  - 本机通道统一用双向 HMAC 认证的 `bellis-channel/1`，只做传输与认证，绝不反向耦合业务解析。
  - 独立许可控制台与 Host 对 Rust 实时核使用**同一套许可控制 RPC**（`lease.renew`、`lease.revoke`、`input.stop`、`input.released`、`health`），彻底移除多轨许可协议与重复的 `game-bridge-protocol`。
  - 取消 `schemars`/`datamodel-code-generator` 重型生成链，改为**手写极简类型 + `tests/fixtures/` 双向 JSON 往返测试 + 共享内存头布局偏移断言测试**防漂移。
- **轻量遥测**：统一写入精简 JSONL（trace/span/耗时/关键属性），配极小统计脚本计算 p50/p95/p99；不自研 OTLP 闭合 Schema 校验器。

## 六、白名单移植边界（来自本地 `dev-1`）

| 类别 | 处置 | 范围 |
| --- | --- | --- |
| **白名单移植（底层已验证叶子）** | 摘取并适配新接口 | Rust WGC 采集、WASAPI 回环、共享内存环、QPC 时钟、SendInput + 低层钩子 + 残留核验；Stage 网页与 AudioWorklet 游标对齐；OBS/B 站/VTS/GLM/MiniMax 协议要点与 SQLite WAL 思路 |
| **坚决废弃（不迁回）** | 留在 `dev-1` | TS/Py 两套插件内核、Profile/Patch DSL、双版本游戏桥、GR-38 假设备任务账本、`game-bridge-protocol` 重复 RPC、视觉小说 `step_control`/`narrative`/`planner`、生产内嵌 `sim*` 与 `TraceService`、历史 `spikes/` |
