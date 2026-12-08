# Bellis V2 整体架构说明

本文档是 Bellis V2 的**唯一规范架构说明**，涵盖单仓布局、四进程物理安全拓扑、不可妥协的安全底线、游戏端神经符号分层自主游玩、重机制先验知识动态挂载、分层叙事理解与三道防剧透隔离墙、四级自主排障与经验全自动晋升闭环、最小跨进程契约及工程防失控护栏。

核心设计哲学：**物理安全严格隔离，高频交互本地确定，重机制按需挂载，排障经验核验自晋升，工程底座拒绝膨胀。**

- **单仓双语言与轻量本地推理**：Python 3.12（`uv` 管理）+ Rust（`cargo` 管理），OBS Stage 与本机操作台前端页采用纯原生 HTML/JS（无 Node 后端、无前端框架）。本地语音与视觉文字感知统一基于 **`onnxruntime` + `numpy` + `Pillow`**（Silero VAD + 轻量中英 OCR ONNX 模型），无 PyTorch / CUDA 重型依赖。
- **代码显式装配，知识声明式解耦**：代码层采用直接构造、依赖注入与显式 `quiesce()`/`close()` 清理栈，零代码插件内核、零跨语言代码生成；领域层支持按子玩法声明式定义与动态挂载 `ModeCard` 模式知识卡。
- **单平台真机优先**：Windows 11 x64 为唯一生产与检查平台；默认 `uv run check` 运行快检查（`ruff`、`pyright`、`arch_guard`、`pytest`），改动 `core/` 或带 `--all` 时追加 `cargo fmt`/`clippy`/`test`。

---

## 一、单仓目录与模块分层

```text
bellis/
├── AGENTS.md           # 唯一开发规则入口与防失控/防毒化/防剧透红线
├── docs/               # 架构规范（本文）与垂直切片路线图（plan.md）
├── core/               # Rust workspace（realtime-core / channel / watchdog）
├── py/                 # Python uv workspace（bellis_common / bellis_host / bellis_game）
├── web/                # 纯原生 HTML/JS（OBS Stage 渲染页 + 四标签本机操作台）
├── games/              # 游戏基础声明（<id>.toml）与子玩法声明式知识包（<id>/modes/*.toml）
├── tests/              # 全部单测、假替身与跨语言 JSON/共享内存布局往返夹具
├── tools/              # check.py、arch_guard.py 架构门禁与轻量 JSONL 统计脚本
└── lab/                # 一次性真机探针与模型评测脚本（不纳入主检查门禁）
```

> 本地真实配置、凭据、ONNX 模型权重缓存（`%LOCALAPPDATA%/Bellis/models/`）、音色/Live2D 资产、运行数据库与实验日志统一隔离在仓库外或 `.gitignore` 忽略的 `.local/`、`reports/` 目录中，生产代码严禁引用 `.local/`。

### 核心包与 Crate 职责

| 语言 / 包 | 位置 | 职责 |
| --- | --- | --- |
| **Rust `realtime-core`** | `core/crates/realtime-core/` | 最小可信执行核：WGC 窗口采集、WASAPI 进程音频回环、共享内存环写端、唯一键鼠写入者（三方权威、策略门禁、~100Hz 平滑指针/拖拽/受限相对视角转动 `CameraTurn`、修饰键组合 `Alt+Click`、持键账目、低层钩子接管/急停检测与残留抬起核验） |
| **Rust `bellis-channel`** | `core/crates/channel/` | Windows Named Pipe 本机传输与双向 HMAC 认证协议（`bellis-channel/1`），纯传输不耦合业务 |
| **Rust `bellis-watchdog`** | `core/crates/watchdog/` | 独立极简看门狗进程（非 Host 子进程）：监听 Host 心跳，超时或异常断连直连 `obs-websocket` 静音并切换安全场景 |
| **Python `bellis_common`** | `py/bellis_common/` | 跨进程共享底座：`bellis-channel/1` Python 端、纯 dataclass 事件与许可协议、Windows 凭据管理器/计划任务封装、LLM 多供应商路由配置、轻量 JSONL 遥测与统一启动器 |
| **Python `bellis_host`** | `py/bellis_host/` | 宿主控制面与直播旁路：确定性安全核、SQLite WAL 意图与四类持久化记忆（四态作用域游戏经验、已观测剧情幕次、公开观众记忆、审计租约）、四标签本机操作台、只读防剧透 `SlowDirector` 解说与弹幕投票、`TTS → Stage → VTS` 媒体管线与 OBS 控制 |
| **Python `bellis_game`** | `py/bellis_game/` | 游戏端神经符号分层自主游玩进程：严格按 `io → perception → skills → loop` 四层单向依赖组织 |

### `bellis_game` 内部四层单向依赖

`arch_guard` 在静态检查阶段强制保证以下严格单向依赖，禁止跨层反向导入（各层内按单一职责拆分子模块）：

| 层级 | 核心模块组成 | 核心职责 |
| --- | --- | --- |
| `0: io` | `frame_ring`、`audio_ring`、`shm`、`protocol`、`core_client`、`_process` | 共享内存最新帧/音频读端、实时核进程拉起与统一 RPC（含点击、平滑拖拽、滚轮、持键、受限视角转动与 `Alt+Click`） |
| `1: perception` | `frame`、`ocr`、`voice`、`profile`、`mode_card`、`vlm`、`search` | 全帧与局部高清裁剪（`Crop-and-Zoom`）编码及红标叠加、**`onnxruntime` 轻量中英 OCR 检测与识别**（对话区/模式锚点/瞬态 Toast/资源数字）、Silero VAD 配音活跃检测、小地图方位锥与追踪标几何提取、游戏配置与声明式 `ModeCard` 加载、VLM 客户端及受防剧透约束的豆包搜索客户端 |
| `2: skills` | `actions`、`executor`、`micro_skills` | 动作提案强校验与 `0–1000` 坐标映射、**语义感知分级核验器**（3D 动态噪声补偿 + 拖拽起终点 ROI + 点击目标局部 ROI / OCR 数值文本变化核验）、**确定性微技能**（无选项配音后对话推进、多页教学弹窗翻页读取、通用浮层关闭、局部放大二次精定位、3D 小地图朝向对齐） |
| `3: loop` | `agent`、`step_runner`、`mode_router`、`guards`、`troubleshooter`、`advisor`、`notebook`、`takeover`、`events`、`session`、`cli` | `FastLoop` 神经符号编排、`ModeDetector` 子玩法识别与 `ModeCard` 动态挂载、快路径优先分流、窄半径智能死点/死拖与状态环路守卫、四级排障阶梯与 `Candidate` 经验验证上报、云端按需会诊、带模式固定状态槽（Pinned Schema）的 `SessionNotebook`、真人 `TAKEOVER` 示范关键帧观察器与事件桥接 |

---

## 二、四进程物理安全拓扑

单仓合并只消除跨仓契约同步和重复实现，**运行时物理隔离与最小权限边界仍由四个独立进程维持**：

```mermaid
flowchart TD
    subgraph Host["Host 进程 (Python, 非提权)"]
        Safety["确定性安全核 (闸门 / 单调 Lease / 急停)"]
        Store["SQLite WAL (意图 / 四态作用域经验 / 剧情幕次 / 公开记忆)"]
        Console["四标签本机 Web 操作台 / CLI"]
        Director["SlowDirector (只读防剧透解说 / 弹幕过滤 / 投票)"]
        Media["媒体管线 (TTS -> OBS Stage -> VTS)"]
        Console --> Safety
        Safety --> Store
        Director --> Store
        Director --> Media
    end

    subgraph Game["Game Agent 进程 (Python, 非提权)"]
        Perception["本地轻量感知 (帧特征 + ONNX 中英 OCR + VAD + 小地图)"]
        FastLoop["神经符号 FastLoop (快路径微技能 + ModeCard 挂载 + VLM)"]
        Notebook["SessionNotebook (议程 + 模式固定状态槽 + 动态事实)"]
        Trouble["四级排障阶梯 + Advisor 会诊 + 局内教学/接管学习"]
        Perception --> FastLoop
        FastLoop <--> Notebook
        FastLoop -.->|"分叉 / 陌生模式 / 排障"| Trouble
    end

    subgraph Core["Realtime Core (Rust, 按需提权最小可信核)"]
        Capture["WGC 窗口采集 + WASAPI 音频回环 -> 共享内存写端"]
        Input["唯一键鼠写入者 (三方权威 / 平滑轨迹 / 视角限速 / 持键账目 / 钩子)"]
    end

    subgraph WD["Watchdog (Rust 独立二进制, 非子进程)"]
        ObsGuard["心跳超时直连 obs-websocket 静音并切安全场景"]
    end

    Host -->|"bellis-channel/1 (目标/策略/已晋升模式经验/单张快照)"| Game
    Game -->|"离散事件 / 精确台词 / 经验核验结果"| Host
    Safety -->|"Out-of-Band 许可续约/吊销/急停 (不经快循环)"| Input
    Capture -->|"共享内存最新帧 / 音频 (只读, 不入队)"| Perception
    FastLoop -->|"单套核心 RPC (动作提交 / 控制源心跳)"| Input
    Host -.->|"心跳"| WD
```

- **三种启动模式**：统一入口 `uv run bellis` 支持 `game`（独立练游戏）、`live`（纯直播）、`all`（四进程边玩边播）。
- **最小提权与凭据交付**：`Watchdog` 并列拉起；`Realtime Core` 按需经预注册 Windows 计划任务（`HighestAvailable`）拉起；会话密钥与管道地址经 Windows 凭据管理器交付，绝不走命令行明文。

---

## 三、五条不可妥协的安全底线

1. **确定性把关不可绕过**
   对外发声、切场景、键鼠输入均须经安全核/实时核授权与单调递增 Lease 令牌核验；AI Agent 永不自授权限。
2. **控制通道独立（Out-of-Band）**
   急停（默认 `Ctrl+Shift+F12`）、暂停、许可吊销、OBS 应急热键与真人键鼠接管直接作用于安全核/实时核，绝不排在 Agent 队列之后。
3. **三方输入权威与 Fail-Closed 物理释放**
   Rust 实时核是系统内**唯一**键鼠写入者，仅在**有效输入许可 + 有效控制源心跳 + 帧龄未过期**同时成立时执行输入：
   - 所有 `Click` / `Scroll` / `Drag` / `Alt+Click` / `CameraTurn`（3D 相对视角旋转，受单次最大像素位移与角速度硬限约束）均由实时核非阻塞调度器按约 100Hz 平滑驱动，每个路点重验三方权威与前台焦点，绝不阻塞控制锁。
   - `Drag` 起终点均过 `click_regions` / `forbidden_zones` 白名单，含按下抓稳与松手落位驻留并计入持键账目；`Alt+Click` 的修饰键同样纳入持键账目。
   - 失焦、断连、超时、真人介入或急停触发时，立刻终止轨迹、逆序抬起全部持键与修饰键，并通过 `GetAsyncKeyState` 物理核验无残留。
4. **不可信数据隔离与账号级消费红线**
   - 弹幕、观众信息、游戏画面、OCR 文本、联网搜索摘要与模型输出一律视为不可信数据，不接触凭据，不能越权修改安全策略。
   - **安全禁区精准锚定账号级付费与不可逆资产操作**：永久禁止真实充值/支付、抽卡/跃迁、星琼/付费货币商城、删除/解绑账号、修改系统设置及外部浏览器跳转；明确放行局内独立子玩法（如模拟/差分宇宙、自走棋/策略活动）中使用局内临时货币的商店购买、买经验、刷新与装备合成操作。
5. **副作用先落盘、重启不重做**
   关键副作用经 SQLite WAL 先写意图再执行；进程崩溃重启仅恢复状态并要求未决意图人工结案，永不重播口播或重放游戏输入。

---

## 四、核心运行链路：神经符号分层游玩循环

游戏端摒弃“每步不分轻重全走全屏 VLM 盲猜 + 粗糙全屏像素差封死点”的单一慢路径，升级为**本地轻量语义感知驱动的三层协同单循环**，同时保持单进程单 `Producer` 控制源不变：

```mermaid
flowchart TD
    SHM["共享内存最新帧 + 音频环"] --> Sense["1. 本地轻量语义感知 (ONNX OCR + Silero VAD + 界面锚点 + 小地图)"]
    Sense --> Router["2. ModeDetector 模式路由 (动态挂载/切换 ModeCard 与模式专属状态槽)"]
    Router --> FastPath{"3. 是否命中确定性快路径?"}

    FastPath -->|"无选项剧情对话 & 配音已结束"| Micro1["微技能: 记录精确台词并推进下一句"]
    FastPath -->|"多页玩法教学弹窗 / ? 说明页"| Micro2["微技能: 自动翻页 OCR 精读采集规则入会话先验"]
    FastPath -->|"3D 追踪黄标偏离正前方"| Micro3["微技能: CameraTurn 闭环对齐小地图朝向 + 受限前进"]

    FastPath -->|"常规 UI / 策略交互"| VLM["4. 本地 fast_vlm (0-1000 定位 + ModeCard 上下文)"]
    VLM --> Verify["5. ActionExecutor 语义分级核验 (局部 ROI / OCR 数值变化 / 拖拽双 ROI)"]

    Micro1 --> Next["进入下一步"]
    Micro2 --> Next
    Micro3 --> Next
    Verify -->|"核验通过"| Next

    Verify -.->|"异常 / 落空 / 环路"| Ladder["6. 四级自主排障阶梯 (L1 局部放大 -> L2 模态探针 -> L3 Toast 诊断 -> L4 Advisor 会诊)"]
    Ladder -->|"生成带作用域 Candidate 假设并脱困"| Next
    Next -->|"打破卡死且完成里程碑"| Promote["上报 Host 自动计分验证 (Candidate -> Verified -> Promoted)"]
```

### 1. 本地轻量语义感知（`bellis_game/perception/`）

- **`onnxruntime` 轻量中英 OCR（`ocr.py`）**：
  - 采用纯 `onnxruntime` CPU 执行提供程序运行轻量中英文本检测与识别模型（零 PyTorch/CUDA，模型文件按预期字节大小与 SHA-256 校验自动拉取缓存至 `%LOCALAPPDATA%/Bellis/models/`）。
  - **按需 ROI 分区扫描**：避免全图高频无差别重计算，支持针对关键语义 ROI 秒级提取：① 底部字幕与说话人区 + 右侧对话选项列表；② 左上/右上界面标题与子玩法模式锚点区；③ 屏幕中部瞬态红字/白字 Toast 提示区（点击后 `0.2s–0.8s` 抓取一闪而过的“开拓力不足/人数已满”等报错）；④ 点击目标周边局部 ROI 数值/文本核验。
- **语音与三维方位协同**：`SileroVad` 实时输出配音 `busy/idle` 状态；针对 3D 箱庭探索界面，轻量几何算子从左上角圆形小地图提取玩家朝向视锥与任务追踪黄标方位角偏差，支撑平滑转向对齐。

### 2. 三种游玩模式与开局里程碑拆解

- 统一承载 **单次目标（`continuous=False`）**、**有限连续目标（`continuous=True, autonomous=False`）** 与 **自主议程不间断游玩（`continuous=True, autonomous=True`）**。
- **复合议程先拆解再执行**：当 `autonomous=True` 激活 `games/<id>.toml` 中的复合日常议程（如“打开星际和平指南完成每日实训并领全部礼盒”）或切换至新活动时，不再将整个复合活动直接塞入单个 10 步预算的里程碑盲跑，而是根据当前画面与 `ModeCard` 先生成 1–5 个具体原子子里程碑（每个子里程碑独立享有步数预算与明确的可见完成判据），防止开局步数挤爆或菜单刚打开即误判完成。

### 3. 语义分级核验与精细化守卫（`executor.py` + `guards.py`）

- **告别全屏像素差一刀切误杀**：
  - 将 `DeadPoint` 封禁半径从粗糙的 `0.035`（1080p 下直径 134px）收窄至精细按钮级（如 `0.012`，约 23px），防止相邻页签、编队槽位与手牌区连坐封死。
  - **同界面合法微变化豁免**：点击执行后同时对比全屏签名、**目标周边局部 ROI 像素差**与**局部 OCR 文本/高亮状态变化**。对于拟造花萼连续点 `+` 增加次数、肉鸽局内商店连续点「购买经验 / 刷新」、单击卡牌展开详情高亮等“全屏 `16x16` 签名不变但局部 ROI 或文本发生明确变化”的合法操作，判定为有效推进，**绝不误标为 `minor_no_transition` 死点**。

---

## 五、重机制先验知识架构：`ModeCard` 动态挂载与三源采集

针对《崩坏：星穹铁道》中**差分宇宙、模拟宇宙、内置自走棋/卡牌策略活动**等机制极度密集的子玩法，系统采用**「声明式 `ModeCard` 按需挂载 + 模式固定状态槽 + 内源优先三源采集」**架构：

### 1. `ModeCard` 声明式知识卡（`games/<game_id>/modes/*.toml` + 运行时习得增补）

非当前子玩法运行时占 **0 Prompt Token**；当 `ModeDetector` 通过 OCR 标题锚点与界面特征识别进入对应 `mode_id` 时自动挂载，退出该模式时自动卸载。每张 `ModeCard` 包含五个标准字段：

| 字段 | 作用与示例（以 HSR 差分宇宙 / 策略子玩法为例） |
| --- | --- |
| `mode_id` & `anchors` | 唯一模式标识（如 `divergent_universe`）及激活/退出 OCR 锚点词（`["差分宇宙", "方程", "宇宙碎片", "祝福选择"]`） |
| `ui_affordances` | 视觉模型无法靠单帧猜出的界面交互契约（如“三选一祝福页单击卡牌仅为高亮预览，必须再点右下确认才生效；右上角图标可展开核对当前方程命途缺口”） |
| `strategy_heuristics` | 核心策略优先级（如“优先凑齐未激活方程所需命途数 → 其次匹配主 C 体系命途 → 首领区域前商店保留保底碎片；严禁购买破坏主体系的负面奇物”） |
| `state_schema` | **模式专属固定状态槽（Pinned State Slots）**：如 `["archetype", "active_equations", "cosmic_fragments", "domain_type"]`，在 `SessionNotebook` 中独立持久化，**永不被普通临时观察的 FIFO 队列挤丢** |
| `repeatable_actions` | 明确声明允许在同一界面重复点击的操作语义（如商店刷新、购买经验、次数加减按钮） |

### 2. 先验知识的三大获取与学习源（按优先级排序）

1. **游戏内原生教学与 Tooltip 自动采集（最高优先级，100% 准确且零剧透）**：
   - 当检测到首次进入新玩法弹出的多页图文教学框（含页码点/“下一页”箭头）、画面右上角 `?` 玩法说明按钮或陌生机制词条下划线浮层时，微技能 `harvest_in_game_rules` 自动暂停盲点，逐页翻阅并通过本地 OCR + VLM 精读提取官方规则与槽位说明，结构化写入当前 `mode_id` 的会话先验与候选知识库。
2. **静态 `ModeCard` 与离线/赛前白名单机制库蒸馏**：
   - 随仓维护核心常驻玩法（日常实训、开拓力副本、模拟/差分宇宙、深渊/虚构叙事基础交互）的轻量 `ModeCard`；面对版本大型新活动，支持从白名单百科的非剧情机制图鉴页蒸馏结构化 `ModeCard`。
3. **真人 `TAKEOVER` 示范观察学习**：
   - 当操作员在复杂界面动键鼠接管排障时，`TakeoverObserver` 只读采样「接管前卡死帧 → 接管期发生显著界面跳转的 2–3 张关键帧及对应 OCR 锚点变化 → 交还控制权后的目标帧」（**全程不记录任何真人键盘按键字符，严防密码或隐私泄露**）。恢复自主游玩时，`Advisor` 对比前后状态链归纳出界面解锁步骤，生成带作用域的 `Candidate` 排障假设。
4. **受控联网机制检索（兜底补充）**：
   - 仅在**非剧情态**且游戏内无可用说明时，允许 `Advisor` 调用火山方舟豆包搜索（游戏行业检索，开启必要摘要/正文提取，严格限制查询配额与会话缓存），提取纯机制规则填入状态槽。

---

## 六、分层叙事理解与三道防剧透隔离墙

针对长篇剧情向游戏体验，架构在实现**低延迟沉浸式看剧情**的同时，从代码与认知层硬性阻断一切剧透路径：

### 1. 剧情快路径与三级已观测叙事时间线

- **OCR + VAD 协同对话快路径**：
  - 检测到 `dialogue` / `cutscene` 界面时，本地 OCR 实时提取完整 `[说话人]: 台词正文` 与右侧 `[对话选项气泡]`。
  - 若当前无分支选项：`SileroVad` 监测角色配音播放期间静默聆听，配音结束（或无配音台词驻留满阅读时长）后由确定性微技能直接按 `space` 推进下一句，消除每句台词等待 3–5 秒 VLM 推理的卡顿感，并同步向 Host 发送完整 `SceneObserved` 台词流。
  - 若检测到**对话分支选项（`choice`）**或重要剧情演出节点：立即唤醒认知模型（或由 `SlowDirector` 发起直播间观众限时投票），结合贝莉人设与前文完整剧情脉络做出有逻辑、有情感的选择。
- **三级已观测叙事记忆（Strictly Observed Story Journal，彻底取代 8 句滑窗）**：
  - **L0 逐句原文缓冲（进程内存，最近 30 句）**：保留完整角色名与台词原文，保障当前对话上下文与潜台词理解不断裂。
  - **L1 幕次亲历摘要（Host SQLite `story_episodes` 表）**：每完成一幕对话或过场切回探索/战斗时，自动将刚亲眼经历的台词序列压缩为 `150–200` 字的时间序幕次记录（含登场角色、当前发生事件与未解悬念）持久化落盘。
  - **L2 已观测人物与设定集（SQLite `observed_lore`）**：仅记录截至当前账号进度已亲眼解锁的角色表面身份与世界观词汇，随新剧情推进增量更新。

### 2. 三道防剧透隔离墙（Three-Wall Anti-Spoiler Boundary）

1. **第一道墙：外部搜索的剧情硬熔断与机关脱敏清洗**
   - 当画面或目标处于主线/同行/支线剧情对话与过场态时，**代码级硬禁用外部联网搜索**。
   - 若在剧情迷宫机关/解谜（如推箱子、光线/齿轮机关）反复卡死确需检索机制解法，查询词自动剥离剧情章节与角色名，且返回结果必须先经独立脱敏清洗步骤（仅提取纯几何/交互动作指令），**原始搜索摘要严禁流入 `SlowDirector` 主播解说上下文与长期剧情记忆**。
2. **第二道墙：大模型预训练知识的「初见认知时间锁」（Epistemic Horizon Lock）**
   - 在 `SlowDirector` 解说与游戏对话选支的系统契约中注入硬性初见约束：模型唯一合法的剧情背景来源是 `story_episodes`（已观测历史）与当前画面；允许以初见玩家视角对伏笔发表悬念猜测或情绪共鸣，**严禁调用模型预训练权重中的未来剧情知识剧透角色真实身份、背叛反转、生死结局或后续版本设定**。
3. **第三道墙：弹幕剧透与谜语人前置拦截**
   - `AudienceHub` 对流入弹幕执行剧透高危句式与剧透关键词打标（如“其实他是…”、“后面会死/刀”、“幕后黑手是…”、“结局反转”）。剧情进行期间命中高危剧透的弹幕自动隔离掩码，提示 `SlowDirector` 绝不复读或证实其内容，仅可温和引导直播间保持无剧透氛围。

---

## 七、四级自主排障阶梯与四态经验全自动晋升

为同时解决“遇到 UI 异常只会原地死点”与“LLM 幻觉写入长期库跨局自我毒化”两大难题，排障与长期学习采用**确定性阶梯诊断 + 核验驱动的全自动状态机**。

### 1. 四级自主排障阶梯（`troubleshooter.py`）

| 阶梯 | 触发条件 | 排障动作 |
| --- | --- | --- |
| **L1：局部高清放大重定位（Crop-and-Zoom）** | 点击 `NO_VISUAL_CHANGE` 或落入密集控件边缘 | 以原目标为中心从原始高清帧裁剪 `400x400` 局部放大图送 VLM 二次精定位，修正小图标/卡牌槽位坐标偏差 |
| **L2：模态/游标诊断探针与基准页回退** | 连续无响应、3D 锁游标误点 UI 或深层未知浮层遮挡 | 自动检测 3D 态切换快捷键/`Alt+Click`；尝试安全空白处关闭浮层；迷失在深层菜单时按 `Esc` 回退至已知基准锚点页（主 HUD / 星际和平指南）重入 |
| **L3：瞬态 Toast 与前置条件诊断** | 点击确认/挑战/拖拽后未能跳转 | 读取点击后 `0.2s–0.8s` 抓取的瞬态 OCR Toast（如“开拓力不足”、“编队人数已满”、“需先选中目标”）与界面灰置状态，直接修正 `SessionNotebook` 状态槽与前置计划 |
| **L4：内源说明采集与云端 `Advisor` 会诊** | L1–L3 未能解困或触发状态/动作环路 | 若画面存在 `?` 说明入口先触发说明读取；否则唤醒云端 `Advisor`（输入带失败红标高清图 + 当前 `ModeCard` + 排障历史），输出脱困 `next_action`、修订计划及一条**带作用域的 `Candidate` 排障假设** |

### 2. 四类记忆隔离与游戏经验全自动晋升状态机

系统持久化与内存状态严格划分为四类，权责清晰且互不污染：

| 记忆类别 | 存储位置 | 写源与准入机制 | 消费方 |
| --- | --- | --- | --- |
| **会话工作记忆（`SessionNotebook`）** | `bellis_game` 内存（短暂接管/失焦恢复续接） | 本地状态机、`ModeCard` 固定状态槽、`Advisor`、操作员实时 `HintUpdate` | `fast_vlm`、`Advisor`、宿主操作台只读监视 |
| **四态作用域游戏经验（`game_knowledge`）** | Host SQLite（按 `(game_id, mode_id, screen_anchor)` 索引） | **确定性核验器驱动全自动晋升与隔离** + 操作员手工录入/管理（经隐私/注入/账号禁区四重确定性网关过滤） | 开局及 **`ModeDetector` 切换子模式时** 动态召回注入 |
| **已观测剧情时间线（`story_episodes`）** | Host SQLite（按 `game_id` 时间序追加） | 游戏端 OCR 实测完整对话流触发的幕次摘要器（严禁混入搜索结果） | 剧情分支选项决策、`SlowDirector` 初见解说 |
| **直播公开记忆（`public_memories`）** | Host SQLite（跨直播持久化） | `SlowDirector`（仅限真实弹幕或投票上下文，零弹幕禁写、屏蔽游戏流水账与隐私） | `SlowDirector` 观众互动上下文 |

#### `game_knowledge` 四态全自动晋升与防毒化闭环

```mermaid
stateDiagram-v2
    [*] --> Candidate: 排障/教学/接管归纳提出假设 (强制绑定 game_id + mode_id + screen_anchor)
    Candidate --> Discarded: 执行后未打破卡死或未能推进里程碑 (会话内立即淘汰)
    Candidate --> Verified: 确定性核验器确认脱离卡死且达成当前里程碑 (上报 Host 落盘, pass=1, fail=0)
    Verified --> Promoted: 跨独立会话在同一作用域复现成功 >= 2 次且 fail == 0 (全自动晋升正式高优先验)
    Verified --> Discarded: 候选复现失败 (fail >= 1 自动清除)
    Promoted --> Quarantined: 游戏版本变化或后续运行连续 >= 2 次按此经验执行仍卡死 (全自动隔离降级)
```

- **为什么全自动晋升不会毒化长期库**：
  1. **强制三元作用域**：拒绝任何无 `mode_id` 与 `screen_anchor` 的全局泛化语句（如“不要点右上角”直接不予立项），经验仅在再次进入相同子模式的相同界面锚点时精准召回。
  2. **代码核验一票否决**：LLM 只负责提 `Candidate` 假设，无权直接改写数据库状态；只有 `bellis_game` 的确定性执行与里程碑跟踪器实测确认“卡死解除 + 当前子目标完成”，才向 Host 发送 `LessonOutcome(verified=True)` 记分。
  3. **跨会话复现转正与失效自愈**：单次巧合只停留在低权重 `Verified` 候选层；跨独立场次复现成功自动晋升 `Promoted`；版本更新导致 UI 改版时，连续 2 次失效自动打入 `Quarantined` 隔离，实现零人工介入的自我进化与自愈。

---

## 八、跨进程最小契约、外设与四标签操作台

### 1. Host ↔ Game Agent 契约（`bellis_common/agent_events.py`）

全仓共享纯 Python dataclass 契约，零代码生成：

- **Host → Game（`host.command` & RPC）**
  - 指令：`GoalSet`（含初始 `hints`/`avoid`/`continuous`/`autonomous`）、`HintUpdate`（支持操作员实时提示与**子模式切换时 Host 动态推送该模式召回的 `Promoted`/`Verified` 经验**）、`GoalCancel`、`PacingPause`、`PacingResume`、`DecisionResolved`。
  - RPC：`host.llm_route`、`host.llm_reset`、`game.frame_snapshot`（只读单张轻量 JPEG）、`game.llm_status`。
- **Game → Host（`game.event`）**
  - 离散事件：`GoalCompleted`、`GoalStuck`、`ControlReleased`、`DecisionNeeded`、`HighlightObserved`、`GameVoiceChanged`、`SceneObserved`（携带 `screen_kind`、当前激活 `mode_id` 与 OCR 提取的精确说话人/台词）、`ModeChanged`（触发 Host 按新 `mode_id` 动态召回作用域经验并推送）、`LessonOutcome`（上报作用域候选经验的确定性核验成败以驱动全自动晋升/隔离）、`StepProgress`。

### 2. 统一实时核协议、直播外设与四标签 Web 操作台

- **统一实时核协议**：独立许可控制台与 Host 对 `realtime-core` 共用同一套许可与停止 RPC（`lease.renew`、`lease.revoke`、`input.stop`、`input.released`、`health`），经 `tests/fixtures/` 跨语言 JSON 往返测试与共享内存字节偏移测试严格防漂移。
- **宿主只读主播与直播外设**：`SlowDirector` 非阻塞消费防剧透清洗后的弹幕、投票、音频播放游标与游戏叙事快照；支持 B 站开放平台弹幕、MiniMax / 本地 OpenAI-PCM 流式 TTS，以及按 AudioWorklet 游标对齐口型的 VTube Studio 联动。
- **四标签原生 Web 操作台（`web/console/`）**：
  1. `运行总控`：安全状态、模型胶囊、3 模式游玩控制、当前挂载 `ModeCard` 与模式固定状态槽实时监视、直播开关
  2. `LLM 设置`：快慢模型槽位路由、主备回退链、供应商与超时配置
  3. `TTS 设置`：语音路由、供应商与音色管理
  4. `记忆与调试`：四态作用域游戏经验（`Verified` / `Promoted` / `Quarantined` 状态监控与人工干预）、已观测剧情幕次时间线（`story_episodes`）、观众公开记忆、历史重置与测试弹幕

---

## 九、工程防失控护栏与遥测

- **静态架构门禁（`tools/arch_guard.py`）**：纳入每次 `uv run check`，强制校验：
  1. 零循环依赖，`bellis_common`、`bellis_game`、`bellis_host` 跨包边界清晰，`bellis_game` 严格遵守 `io → perception → skills → loop` 单向依赖。
  2. 生产目录（`py/`、`core/`）零 `sim*` / `fake*` 测试替身文件、零 `.local/` 引用。
  3. 单文件行数 **500 行告警、800 行硬拦截**，通过按职责拆分子模块保持精简可读，禁止用 `# fmt: skip` 压缩代码可读性。
- **轻量 JSONL 遥测**：统一记录 `loop.goal`、`loop.step`、`loop.fast_path`、`perception.ocr`、`loop.troubleshoot`、`loop.advisor`、`advisor.search`、`knowledge.promote`、`director.turn` 等核心 span 与分位耗时（`tools/telemetry_stats.py`），未预期异常必打标 `outcome="Error"`。
