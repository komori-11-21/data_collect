# CPU 高负载 Trace 6 大典型死法判据与结论自检规范

> **定位**：把 `scripts/trace_summary.py` 提炼出的 7 维客观数值，准确翻译成“工程师 10 秒能拍板转单”的大白话结论。

---

## 一、第一步：先用“大小核 + 算力占比”定真假危害

看到某个线程排在 CPU 榜第 1 名，**不要立刻判死刑**，先看下面 3 个数字：

| 指标组合 | 定级结论 | 说明 |
| :--- | :--- | :--- |
| **大核占比 ≥ 40%** 且大核高频驻留高，或单线程占单核 **≥ 50%** 持续多秒 | **`真高耗电 / 高发热元凶`** | 明确吃满大核高频，对续航与机身温升冲击大，必须定位转单 |
| **多条线程并发跑满**（同进程下 2~6 条工作线程合计占全机总算力 ≥ 25%） | **`多线程并行吃满`** | 单条线程可能只占 30%~40%，但线程池并发把整机大中核全拉满 |
| 几乎全落在**小核低频**（大核占比 < 10% 且占全机 < 8%）或**整体低载**（单线程 < 15% 且占全机 < 5%） | **`低耗电 / 疑似小核假警报`** | 负载统计看着排第一，但实际耗电微弱，降低排查优先级 |
| 线程 `Running` 不高，但 **`Runnable`（等核排队）极长** | **`被别人抢核卡住（受害者）`** | 该线程只是受害者，真正元凶是同期把核占满的其他线程！ |

---

## 二、第二步：对照 6 大典型死法模式定性

根据「线程名 + 单次切片均长 + 调度次数 + Slice 打点 + HiPerf 热点 + Waker 唤醒者」六个信号组合，对号入座：

### 模式 ①：界面 / 渲染死刷新
- **典型特征**：
  - 热点线程为 `RenderThread`、`render_service` / `Render-Service`、`RSMainThread`、UI 主线程或动画相关线程；
  - 鸿蒙典型单帧流水线打点高频重复（每秒 60~144 次，哪怕界面肉眼静止）：
    - **应用 UI 线程侧**：`Vsync` → `Input` → `FlushBuild` → `FlushLayout` → `FlushRender` → `sync`
    - **系统合成侧（`Render-Service` / HWC）**：通过 IPC/Binder 接收后执行 `sync` → `PrepareDisplay` → `Process` → `FlushFrame` → `Repaint`（多图层合成/脏区裁剪）
    - （也兼容常见通用打点：`DrawFrame`、`DoComposition`、`Choreographer`、`Measure/Layout`）
  - 或 Waker 指向 `vsync` / `display` / `render_service`。
- **大白话结论方向**：界面存在不可见动效/无效重绘或刷新率投票未释放，持续触发每帧渲染。
- **责任方向**：若单应用 `RenderThread`/UI 主线程（`FlushBuild`/`FlushLayout`/`FlushRender`）霸榜 → **对应应用 UI 团队**；若系统 `render_service`（`PrepareDisplay`/`FlushFrame`/`Repaint`）自身异常且无单应用触发 → **图形渲染团队**。

### 模式 ②：纯逻辑死循环 / 忙等（Spin / Busy-Wait）
- **典型特征**：
  - 单个业务线程 `Running` 占满 1 整颗核（占单核 `80% ~ 100%`），**单次运行切片均长极长**（如 `> 8ms ~ 50ms`，极少主动让出 CPU，基本只被系统时间片抢占）；
  - `callstack` 里要么完全没有阻塞等待打点、要么某个极短的业务方法每秒循环上千次；
  - 若有 HiPerf：平顶叶函数集中在业务计算、正则/解析、锁自旋（`pthread_mutex` / `spin_lock` / `atomic`）或状态轮询。
- **大白话结论方向**：该线程陷入纯 CPU 死循环或忙等重试，把单颗大核 100% 吃死。
- **责任方向**：直接转交 **该进程所属业务团队**（附热点线程名 + HiPerf 平顶函数或高频打点）。

### 模式 ③：跨进程 Binder / IPC 风暴
- **典型特征**：
  - 热点线程名含 `Binder` / `IPC_` / `OS_IPC`，或 `callstack` 中 `binder transaction` / `IPC` 次数极高（每秒几十到上百次）；
  - 唤醒链路（Waker → Wakee）显示：**A 进程疯狂唤醒 B 进程（系统服务如 `foundation`、`medialibrary`、`audio_server`、`wifi_manager`）**，或双方乒乓互唤。
- **大白话结论方向**：表面是系统服务（B）CPU 高，实则是上游调用方（A）通过 IPC 疯狂轰炸接口（或死循环重试失败请求）。
- **责任方向**：**不要只把单子甩给被调用的系统服务 B！** 必须顺着 Waker / Binder 指向，优先转交 **上游高频发起调用的进程 A**（或双拉排查）。

### 模式 ④：高频锯齿唤醒空转
- **典型特征**：
  - 单次运行切片很短（均长 `< 1ms ~ 2ms`），但**调度次数极其恐怖**（每秒几十到几百次，SmartPerf 里呈密密麻麻的锯齿状）；
  - 虽然总 Running 占比可能只有 15%~40%，但高频唤醒导致 CPU 进不去低功耗 Idle 态、频繁拉高核频。
- **大白话结论方向**：该线程被极高频率反复叫醒（每次只跑不到 1 毫秒就睡），导致 CPU 反复拉频无法休眠。
- **排查与责任方向**：直接看 **Waker Top 榜**——谁在高频叫醒它（`kworker`/硬件中断 IRQ、定时器 `timer`/`Alarm`、还是某个外部进程），责任指向唤醒源头。

### 模式 ⑤：重计算 / 编解码 / 同步 IO 与数据库阻塞
- **典型特征**：
  - `callstack` 出现单次耗时极长（几十毫秒到数秒）的单个方法：如媒体编解码（`Decode`/`Encode`/`Codec`）、图库缩略图/AI 聚类、SQLite 全表查询、文件扫描/加解密、DEX/AOT 编译；
  - 伴随多个同名前缀线程池（`AsyncTask` / `Worker` / `ThreadPool`）并发跑，且可能伴有较高的 `D` 状态（不可中断睡眠，等磁盘 IO）。
- **大白话结论方向**：进程正在执行重型计算/批量扫描或大文件处理（若是灭屏或后台静默期触发，属于不合理的后台调度时机或重复触发）。
- **责任方向**：转交对应业务模块，核查触发时机（是否应在充电闲时执行）及是否存在重复扫描/无索引慢查询。

### 模式 ⑥：无打点、无 HiPerf 采样的“黑盒高负载”
- **典型特征**：
  - `sched_slice` 明确坐实某进程某线程吃满大核，但 `callstack` 里该线程几乎没有应用层打点，且 `.db` 中没有 `perf_sample`（未抓 HiPerf）。
- **硬性处理规则（绝不瞎编！）**：
  - **禁止猜测函数名！**
  - 直接给出阶段性实锤结论：**「已实锤进程 `<proc>` 的线程 `<thread>(TID)` 长期占满大核（占比 X%、大核高频 Y%），唤醒源为 `<waker>`；因本次 Trace 未开启 HiPerf 且该线程无应用打点，无法看到代码函数栈，请研发针对 `<proc>` 补抓 15 秒 `hiperf record -p <pid> --call-stack dwarf` 即可直出热点函数。」**

---

## 三、标准化共性指纹规范（用于多份 Trace 批量聚类）

```text
TRACE_CPU | <进程名>/<归一化线程名> | <6类死法短名> | <大核高频/小核低频> | <头号打点或HiPerf函数或无符号>
```

**示例**：
- `TRACE_CPU | com.ohos.gallery/ThumbDecode | 重计算/IO | 大核高频 | H:DecodeImage`
- `TRACE_CPU | render_service/RSMainThread | 渲染死刷新 | 大核高频 | H:DoComposition`
- `TRACE_CPU | com.xxx.app/Binder | IPC风暴 | 中大核 | binder_transaction(Waker:com.yyy)`
- `TRACE_CPU | com.xxx.svc/WorkerThread | 黑盒满载(缺HiPerf) | 大核高频 | 无打点无HiPerf`

---

## 四、结案防幻觉三问自检（输出前必过）

1. **算力对得上吗？** 点名的头号进程/线程，在峰值窗或全段里的 CPU 占用是不是确实排在最前、足以解释高负载？
2. **形态对得上吗？** 说的死法与 `单次切片均长`、`调度频次`、`大小核占比` 是否自洽？（例如单次切片 0.3ms、调度 5000 次绝不是“单次死循环”，而是“高频锯齿唤醒”！）
3. **有没有瞎编？** 报告里写的每一个线程名、打点名、函数名、唤醒源，是否全部原封不动出自脚本输出的真实数据？

---

## 五、SmartPerf-Host 五大线程状态与人工复核速查

当需要回 SmartPerf 图形界面复核脚本指出的时间窗和线程时，记住这 5 种状态颜色和常用快捷键：

| 线程状态 | SmartPerf 颜色 | 含义与排查指向 |
| :--- | :---: | :--- |
| **Running** | 深绿色 | 正在 CPU 上执行；若单段偏慢，查：① 核频是否偏低；② 是否落在小核；③ 是否频繁 `Running ↔ Runnable` / `Running ↔ Sleep` 切换；④ 大核是否被不重要线程占满 |
| **Runnable (`R`/`R+`)** | 浅绿色 | 已就绪但在排队等核；`Runnable` 很长说明 **CPU 竞争激烈/整机很忙**，需查同期霸占 CPU 的线程 |
| **Sleep (`S`)** | 白色 | 休眠/等待锁（mutex）或等待事件/跨进程返回（如 `binder transaction` 等 `binder reply`） |
| **Uninterruptible Sleep - IO (`D`)** | 橙色 | 磁盘 IO 阻塞（界面会显示 `Blocked Function`）；大量出现往往是 **低内存触发 `pageFault`** 等读磁盘 `page cache` |
| **Uninterruptible Sleep - non IO** | 棕色 | 内核态非 IO 阻塞，常见于内核内存管理等操作（如 `synchronize_rcu_expedited`） |

- **SmartPerf 常用快捷键**：`W` 放大、`S` 缩小、`A/D` 左右平移、`M` 框选高亮当前选中块边界并显示耗时。
- **底部面板核验关键字段**：
  - `Thread State` 面板：看 `State`、`Duration`、`wakeup tid`（谁唤醒了它）；
  - `CPU 调度块` 面板：看 `Process`、`Thread`、`Prio`、`End State`（切出时的状态）；
  - `Slice Details` 面板：看 `Name`、`Duration`、`depth`（调用嵌套层级）。

---

## 六、内网机型核簇与特例补充区

<!-- 回内网按实际平板芯片补记核簇分工（例如：0~3小核、4~6中核、7超大核）及常见系统服务归属：
- 芯片核簇示例：
- 常见高频白名单服务：
-->
