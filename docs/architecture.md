# Bellis V2 整体架构说明

本文档是 Bellis V2 精简收敛后的**唯一规范架构说明**，涵盖单仓布局、四进程安全拓扑、不可妥协的安全底线、游戏端单循环自主游玩与云端按需会诊、两层记忆隔离、最小跨进程契约及工程防失控护栏。

核心设计哲学：**智能决策高度收拢，物理安全严格隔离，工程底座拒绝膨胀。**

- **单仓双语言**：Python 3.12（`uv` 管理）+ Rust（`cargo` 管理），仅 OBS Stage 与本机操作台前端页采用纯原生 HTML/JS，无 Node 后端、无前端框架、无 PyTorch/CUDA 依赖。
- **显式模块化装配**：全仓采用直接构造、依赖注入与显式 `quiesce()`/`close()` 清理栈；零插件内核、零 Profile/Patch DSL、零跨语言代码生成。
- **单平台真机优先**：Windows 11 x64 为唯一生产与检查平台；默认 `uv run check` 运行快检查（`ruff`、`pyright`、`arch_guard`、`pytest`），改动 `core/` 或带 `--all` 时追加 `cargo fmt`/`clippy`/`test`。

---

## 一、单仓目录与模块分层

```text
bellis/
├── AGENTS.md           # 唯一开发规则入口与防失控铁律
├── docs/               # 架构规范（本文）与垂直切片路线图（plan.md）
├── core/               # Rust workspace（realtime-core / channel / watchdog）
├── py/                 # Python uv workspace（bellis_common / bellis_host / bellis_game）
├── web/                # 纯原生 HTML/JS（OBS Stage 渲染页 + 四标签本机操作台）
├── games/              # 极简游戏适配声明（窗口匹配、按键提示、安全策略、通用议程）
├── tests/              # 全部单测、假替身与跨语言 JSON/共享内存布局往返夹具
├── tools/              # check.py、arch_guard.py 架构门禁与轻量 JSONL 统计脚本
└── lab/                # 一次性真机探针与实验脚本（不纳入主检查门禁）
```

> 本地真实配置、凭据、运行库、音色/Live2D 资产与实验日志统一隔离在 `.gitignore` 忽略的 `.local/` 与 `reports/` 目录中，生产代码禁止引用 `.local/`。

### 核心包与 Crate 职责

| 语言 / 包 | 位置 | 职责 |
| --- | --- | --- |
| **Rust `realtime-core`** | `core/crates/realtime-core/` | 最小可信执行核：WGC 窗口采集、WASAPI 进程音频回环、共享内存环写端、唯一键鼠写入者（三方权威、策略门禁、~100Hz 平滑指针/拖拽调度、持键账目、低层钩子接管/急停检测与残留抬起核验） |
| **Rust `bellis-channel`** | `core/crates/channel/` | Windows Named Pipe 本机传输与双向 HMAC 认证协议（`bellis-channel/1`），纯传输不耦合业务 |
| **Rust `bellis-watchdog`** | `core/crates/watchdog/` | 独立极简看门狗进程（非 Host 子进程）：监听 Host 心跳，超时或异常断连直接调用 `obs-websocket` 静音并切换安全场景 |
| **Python `bellis_common`** | `py/bellis_common/` | 跨进程共享底座：`bellis-channel/1` Python 端、纯 dataclass 事件与许可协议、Windows 凭据管理器/计划任务封装、LLM 多供应商路由配置、轻量 JSONL 遥测与统一启动器 |
| **Python `bellis_host`** | `py/bellis_host/` | 宿主控制面与直播旁路：确定性安全核、SQLite WAL 状态与业务表、四标签本机操作台 HTTP 服务、只读 `SlowDirector` 解说与观众互动、弹幕/投票、`TTS → Stage → VTS` 媒体管线与 OBS 控制 |
| **Python `bellis_game`** | `py/bellis_game/` | 游戏端单循环自主游玩进程：严格按 `io → perception → skills → loop` 四层单向依赖组织 |

### `bellis_game` 内部四层单向依赖

`arch_guard` 在静态检查阶段强制保证以下严格单向依赖，禁止跨层反向导入：

| 层级 | 模块文件 | 核心职责 |
| --- | --- | --- |
| `0: io` | `frame_ring.py`、`audio_ring.py`、`shm.py`、`protocol.py`、`core_client.py`、`_process.py` | 共享内存最新帧/音频读端、实时核进程拉起与统一 RPC 提交 |
| `1: perception` | `frame.py`、`profile.py`、`vlm.py`、`voice.py`、`search.py` | 无网格截图编码与点击/拖拽红标叠加、游戏配置加载、本地/云端 VLM 客户端（含 `</think>`/`reasoning_content` 兼容）、游戏配音忙闲检测、火山方舟豆包搜索客户端（`DoubaoSearchClient`） |
| `2: skills` | `actions.py`、`executor.py` | 动作提案强校验与 `0–1000` 坐标归一化（`click`/`drag`/`key`/`hold_key`/`scroll`/`wait`/`done`/`stop`/`ask_decision`）、安全门禁与分级新帧核验（3D 动态背景噪声补偿 + 拖拽起终点局部 ROI 提升） |
| `3: loop` | `agent.py`、`step_runner.py`、`guards.py`、`advisor.py`、`notebook.py`、`events.py`、`session.py`、`cli.py` | `FastLoop` 主循环编排、单步采集/执行/错误与进度收敛（`step_runner`）、死点/死拖/状态环路守卫（`guards`）、云端按需会诊与搜索调度（`advisor`）、会话工作记忆与议程状态机（`notebook`）、Prompt 构造与事件桥接（`events`/`session`） |

---

## 二、四进程物理安全拓扑

单仓合并只消除跨仓契约同步和重复实现，**运行时物理隔离与最小权限边界仍由四个独立进程维持**：

```mermaid
flowchart TD
    subgraph Host["Host 进程（Python，非提权）"]
        Safety["确定性安全核（闸门 / 单调 Lease / 急停） + SQLite WAL"]
        Console["四标签本机 Web 操作台 / CLI"]
        Director["SlowDirector（只读解说 / 观众互动 / 投票）"]
        Media["媒体管线（TTS → OBS Stage → VTS）"]
        Console --> Safety
        Director --> Media
    end

    subgraph Game["Game Agent 进程（Python，非提权）"]
        FastLoop["FastLoop 单循环自主游玩（io → perception → skills → loop）"]
        Notebook["SessionNotebook（会话内存工作记忆）"]
        Advisor["云端按需会诊（slow_director + 豆包搜索）"]
        FastLoop <--> Notebook
        FastLoop -.->|"开局 / 阶段切换 / 卡死"| Advisor
    end

    subgraph Core["Realtime Core（Rust，按需提权最小可信核）"]
        Capture["WGC 窗口采集 + WASAPI 音频回环 → 共享内存写端"]
        Input["唯一键鼠写入者（三方权威 / 平滑轨迹 / 持键账目 / 钩子）"]
    end

    subgraph WD["Watchdog（Rust 独立二进制，非子进程）"]
        ObsGuard["心跳超时直连 obs-websocket 静音并切安全场景"]
    end

    Host -->|"bellis-channel/1（离散指令/事件 + 单张快照）"| Game
    Safety -->|"Out-of-Band 许可续约/吊销/急停（不经快循环）"| Input
    Capture -->|"共享内存最新帧 / 音频（只读，不入队）"| FastLoop
    FastLoop -->|"单套核心 RPC（动作提交 / 控制源心跳）"| Input
    Host -.->|"心跳"| WD
```

- **三种启动模式**：由统一入口 `uv run bellis` 支持：
  - `game`：独立练游戏（`Game Agent` + `Realtime Core` + 独立许可控制台）
  - `live`：纯直播（`Host` + `Watchdog`）
  - `all`：边玩边播（四进程齐开）
- **最小提权与凭据交付**：`Watchdog` 由启动器并列拉起而非 Host 子进程；`Realtime Core` 不需提权时直接作为受控子进程拉起，目标游戏需要提权时通过 Windows 按需计划任务（如 `BellisRealtimeCore`）以 `HighestAvailable` 启动；跨进程一次性会话密钥与命名管道名经 Windows 凭据管理器交付，绝不通过命令行明文传递。

---

## 三、五条不可妥协的安全底线

1. **确定性把关不可绕过**
   对外发声、切场景、键鼠输入均须经安全核/实时核授权与单调递增 Lease 令牌核验；AI Agent 永不自授权限。
2. **控制通道独立（Out-of-Band）**
   急停（默认 `Ctrl+Shift+F12`）、暂停、许可吊销、OBS 应急热键与真人键鼠接管直接作用于安全核/实时核，绝不排在 Agent 普通事件队列之后。
3. **三方输入权威与 Fail-Closed 物理释放**
   Rust 实时核是系统内**唯一**键鼠写入者，仅在**有效输入许可 + 有效控制源心跳 + 帧龄未过期**同时成立时执行输入：
   - 所有 `Click` / `Scroll` / `Drag` 均由实时核非阻塞调度器按约 100Hz 驱动二次贝塞尔 + Minimum-Jerk 平滑轨迹，每个路点重验三方权威与前台焦点，绝不阻塞控制锁。
   - `Drag` 起终点均过 `click_regions` / `forbidden_zones` 策略白名单，包含 **70ms 按下抓稳驻留**与 **95ms 松手落位驻留**，并计入持键账目。
   - 失焦、断连、超时、真人键鼠介入或急停触发时，立刻终止轨迹、逆序抬起全部持键，并通过 `GetAsyncKeyState` 物理核验无残留按键。
4. **不可信数据隔离（Rule of Two）与账号级消费红线**
   - 弹幕、观众信息、游戏画面、OCR、联网搜索摘要与模型输出一律视为不可信数据，不接触凭据，不能修改配置或越权授权。
   - **安全禁区精准收窄为账号级付费/不可逆资产操作**：永久禁止真实充值/支付、抽卡/跃迁、星琼/付费货币商城、删除/解绑账号、修改系统设置及外部链接；同时明确放行局内独立子玩法中使用临时局内金币的商店、购买经验、刷新与装备操作。
5. **副作用先落盘、重启不重做**
   关键副作用经 SQLite WAL 先写意图再执行；进程崩溃重启仅恢复状态，永不重播过期口播或重放游戏输入。

---

## 四、核心运行链路：单循环游玩、云端会诊与只读旁路

智能层彻底摒弃重型插件内核与多级串行 LLM 接力，将自主游玩完全收敛至游戏端单层 `FastLoop`，云端强模型仅在需要深度思考或外部机制知识时按需介入，宿主 `SlowDirector` 专注只读解说与观众互动。

```mermaid
flowchart LR
    SHM["共享内存最新帧"] --> Loop["FastLoop + step_runner"]
    Loop --> VLM["本地 fast_vlm（0-1000 无网格）"]
    VLM --> Parse["actions 校验 + guards 死点/死拖过滤"]
    Parse --> Exec["ActionExecutor + Realtime Core 执行"]
    Exec --> Verify["新帧分级核验（3D噪声补偿 + 拖拽局部ROI）"]
    Verify -->|"正常推进"| Loop

    Verify -.->|"卡死 / 环路 / 阶段切换 / 计划耗尽 / need_advisor"| Adv["云端 Advisor（slow_director, 4096 tok, >=60s）"]
    Adv -.->|"陌生子玩法/机制（单轮限额+缓存）"| Search["豆包搜索（复用 volc Key, Industry=game）"]
    Search -.->|"不可信摘要参考"| Adv
    Adv -->|"更新 strategy / plan / facts + 可选 1 步 next_action"| Loop

    Loop -->|"离散事件 + GameLinkSnapshot"| HostDir["Host SlowDirector（只读禁控）"]
    HostDir --> Stream["暖场解说 / 冷场闲聊 / 主动投票 → TTS/Stage/VTS"]
```

### 1. 游戏端单循环（`bellis_game/loop/`）

- **最新帧覆盖，不排队**：从 `FrameRing` 按需读取最新帧，避免积压旧帧导致操作滞后；单层 `FastLoop` 全程复用同一 `Producer` 代号、`StateLoopTracker` 与 `SessionGuards`。
- **三种游玩模式统一承载**：

| 模式 | 参数 | 行为特征 |
| --- | --- | --- |
| **单次目标** | `continuous=False` | 执行单一操作员指令，达到步数或完成即止 |
| **有限连续目标** | `continuous=True, autonomous=False` | 围绕单一大目标自动拆解并连续推进里程碑（`SessionObjective` 上限内），达成后停止 |
| **自主议程不间断游玩** | `continuous=True, autonomous=True` | 从 `games/<id>.toml` 的 `[[agenda]]` 初始化活动队列并跳过首步阻塞会诊；有限日常完成后自动流转至 `repeatable = true` 的开放式活动持续游玩；单活动反复卡死自动隔离跳过，连续 2 个活动失败则 Fail-Closed 停止 |

- **本地高频执行与守卫（`step_runner` + `guards`）**：
  - 本地 `fast_vlm`（`temperature=0.2`）基于精简后的系统提示词直接输出无网格 `0–1000` 坐标或逻辑按键；`drag` 使用 `from_bbox_2d` / `to_bbox_2d` 并按距离自适应平滑拖拽时长。
  - `ActionExecutor` 执行后基于帧差与 3D 动态背景噪声基线（rebase 后仍保留噪声补偿）做分级核验；对 `drag` 额外合并起点与终点局部 ROI 变化率，避免大背景下的小卡片拖动被误判为无变化。
  - `SessionGuards` 统一维护 180s TTL 的 `DeadPoint` 与 `DeadDrag`（点击/拖拽失败点在视觉上叠加红叉/红色箭头反馈给模型），拦截重复无效操作、2–4 步状态/动作死循环与连续零动作伪完成，并对连续无变化 `wait` 历史做合并压缩。
- **云端按需会诊与豆包搜索（`advisor.py` + `search.py`）**：
  - 触发条件：无预置议程开局、计划耗尽、长等待/战斗结束后的 `phase_change`、卡死或跨里程碑环路、连续零动作伪完成、或本地模型主动回报 `need_advisor`（纯连接/503 等 `vlm_error` 不触发云端会诊）。
  - 复用 `slow_director` 云端强模型槽位，输入 `1280px` 截图（带死点/失败拖拽红标）与 `SessionNotebook` 摘要，输出上限 `max_tokens=4096`、最小调用超时 `60s`。
  - **纯云端机制检索**：不在游戏配置中硬编码子玩法攻略；云端判断面临陌生模式或反复机制性卡死时，可在单轮会诊内发起一次火山方舟「豆包搜索」（`open.feedcoopapi.com/search_api/web_search`，`Industry="game"`，**直接复用 `LlmConfigStore` 中已配置的火山方舟 Key**，具备会话级去重缓存与次数上限），将提炼后的机制规则写入会话 `facts` 与战术 `strategy`，更新 1–5 步计划，并可选附带一步安全脱困 `next_action`（同样经过死点/死拖过滤、动作解析、帧变化核验与实时核门禁）。云端不可用时自动降级为纯本地推进。
- **实时战斗扩展接缝**：`FrameRing` / `AudioRing` 与 `producer.generation` 交接均位于 `bellis_game` 同进程内，未来接入毫秒级实时战斗控制器可在 `loop/` 内直接切换，无需经过 Host。

### 2. 宿主只读主播旁路（`bellis_host`）

- **彻底单轨化**：`GameController.dispatch_directive` 在代码层无条件拒绝来自 `SlowDirector` 的 `set_goal` / `replace_goal` / `cancel_goal`（返回 `director_read_only`），目标下发与取消写权限严格收口至操作员控制台。
- **非阻塞伴随解说与互动**：`SlowDirector` 消费时间窗合并后的弹幕、观众投票、播放游标与游戏离散事件（及 `GameLinkSnapshot` 实时议程/事实/进度），按需通过 `game.frame_snapshot` 拉取单张轻量 JPEG 配图解说；支持自主发起观众投票（`vote`）、冷场闲聊（避让游戏配音 `voice_busy`）以及游戏端进入云端会诊时的并行暖场口播（`trigger="advising"`），绝不阻塞游戏控制。

---

## 五、两层记忆隔离与单向写入边界

为彻底杜绝“单局误判写进长期库、跨局反复毒化”的问题，系统将记忆严格按生命周期与写权限拆分为三类：

| 记忆类型 | 存储位置与生命周期 | 唯一允许的写源 | 写入过滤与约束 | 读取与消费方 |
| --- | --- | --- | --- | --- |
| **会话工作记忆（`SessionNotebook`）** | `bellis_game` 进程内存；退出即清空，短暂 `takeover`/`focus_lost`/`frame_stale` 恢复同一目标时续接 | 本地循环状态机、云端会诊（`strategy`/`plan`/`facts`）、实时操作员 `HintUpdate` | `hints` / `avoid` 各自严格上限 `<= 8`（与 `GoalSet` 线协议对齐）；不落盘 | 本地 `fast_vlm`、云端 `Advisor`、经 `StepProgress` 同步供宿主只读展示 |
| **长期游戏经验（`game_knowledge`）** | Host SQLite（按 `game_id` 隔离，跨会话持久化） | **仅操作员**（Web 操作台手工录入与删改；已移除云端自动写库） | 隐私 / 注入 / 危险操作 / 瞬态四重确定性网关校验 | 会话开局按目标召回注入 `GoalSet.hints` / `avoid` |
| **直播公开记忆（`public_memories`）** | Host SQLite（跨直播持久化） | 宿主 `SlowDirector`（仅限真实弹幕或投票上下文） | 单人零弹幕禁写、屏蔽瞬态游戏流水账与隐私内容 | `SlowDirector` 观众互动上下文 |

- **历史清理**：支持启动参数 `--reset-memory` / `--reset-all` 及操作台非直播态重置接口，只清理业务记忆表并追加审计事件，绝不破坏 `events` 追加审计日志与 `lease_tokens` 单调租约表。

---

## 六、进程间最小契约、外设与本机操作台

### 1. Host ↔ Game Agent 极简契约（`bellis_common/agent_events.py`）

全仓共享同一份纯 Python dataclass 定义，零代码生成，字段演进直接同提交同步：

- **Host → Game（`host.command` & RPC）**
  - 指令：`GoalSet`（含 `hints`/`avoid`/`replace_active`/`continuous`/`autonomous`）、`HintUpdate`、`GoalCancel`、`PacingPause`、`PacingResume`、`DecisionResolved`
  - RPC：`host.llm_route`（下发 `fast_vlm` 与 `slow_director` 路由配置）、`host.llm_reset`、`game.frame_snapshot`（只读单张轻量 JPEG）、`game.llm_status`
- **Game → Host（`game.event`）**
  - 离散事件：`GoalCompleted`、`GoalStuck`、`ControlReleased`、`DecisionNeeded`、`HighlightObserved`、`GameVoiceChanged`、`SceneObserved`、`StepProgress`（承载步进、`advising`/`plan`、`advising`/`agenda` 与 `milestone` 进度同步）

### 2. 统一实时核协议与防漂移测试

- 独立许可控制台与 Host 对 `realtime-core` 共用**同一套许可控制 RPC**（`lease.renew`、`lease.revoke`、`input.stop`、`input.released`、`health`），彻底消除历史双轨桥接协议。
- 跨语言一致性通过手写最小类型 + `tests/fixtures/` 双向 JSON 往返测试 + 共享内存头布局字节偏移断言测试保障。

### 3. 模型路由、直播外设与四标签操作台

- **LLM / VLM / TTS 路由**：统一采用薄客户端接口，支持多供应商健康冷却与主备回退；TTS 同时支持云端 MiniMax WebSocket 与本机/局域网 OpenAI-PCM HTTP 流式服务。
- **可选外设（默认关闭，按配置开启）**：
  - B 站开放平台弹幕接入（启用时凭据缺失硬拦开播，WS 断线重连，文本经 `AudienceHub` 清洗）。
  - 本机环回 VTube Studio 形象联动（不阻塞开播；口型按 Stage AudioWorklet 播放游标对齐，急停/暂停/静音直连闭嘴复位，仅允许白名单表情热键）。
- **四标签原生 Web 操作台（`web/console/`）**：
  1. `运行总控`：安全状态、LLM/TTS 状态胶囊、3 模式游玩控制、实时议程/会话事实监视、直播控制
  2. `LLM 设置`：全部槽位路由、主备回退链、供应商与模型配置（含超时设置）
  3. `TTS 设置`：语音路由、供应商与音色管理
  4. `记忆与调试`：操作员长期游戏经验（`game_knowledge`）、直播公开记忆（`public_memories`）、历史重置与测试弹幕

---

## 七、工程防失控护栏与遥测

- **静态架构门禁（`tools/arch_guard.py`）**：纳入每次 `uv run check`，强制执行：
  1. 严禁模块间循环依赖，严格校验 `bellis_game` 的 `io → perception → skills → loop` 单向层级。
  2. 生产目录（`py/`、`core/`）严禁出现 `sim*` / `fake*` 测试替身文件，严禁引用 `.local/`。
  3. 生产单文件行数超过 **500 行告警**、超过 **800 行报错**（当前全仓生产文件全部收敛在 500 行以内，实现零报错、零告警）。
- **轻量 JSONL 遥测**：统一写入精简结构化 JSONL（`loop.goal`、`loop.step`、`loop.advisor`、`search.doubao`、`game.first_action` 等核心 span，未预期异常必记录 `outcome="Error"`），由 `tools/telemetry_stats.py` 计算分位延迟；敏感自由文本与画面内容保持脱敏隔离。
- **历史 `dev-1` 移植边界**：

| 类别 | 处置 | 范围 |
| --- | --- | --- |
| **已白名单移植的底层叶子** | 保留并适配统一接口 | Rust WGC 采集、WASAPI 进程回环、共享内存环、QPC 时钟、SendInput + 低层钩子 + 残留核验；Stage AudioWorklet 游标对齐；OBS / B 站 / VTS / MiniMax 协议要点与 SQLite WAL 意图落盘 |
| **坚决废弃（不迁回）** | 归档留在 `dev-1` | TS/Py 两套插件内核、Profile/Patch DSL、双版本游戏桥与 `game-bridge-protocol`、GR-38 假设备任务账本、视觉小说专用状态机、生产内嵌 `sim*` 与 `TraceService`、云端自动写长期 SQLite `LessonLearned` 通道 |
