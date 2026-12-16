# PLC 代码生成与执行引擎详细设计（lx 负责部分）

2026-11-05：标准 RobotCell 包的 PLCopen 行为引用目前仅解析、留存，不作为可部署 PLC 程序；缺少 io_list 地址和物理绑定时不进入 OpenPLC IO 校验。资源导入与后续接入边界见 [AML 资源导入与装配](AML资源导入与装配.md)，原生产 PLC 链路保持。

2026-11-03 独立场景增量：新增测试专用 `io_test.xml`、程序身份/请求/提交/扫描确认和 PLC 实际输入观测通路，用于冻结前的候选模型双向 IO 校验；先部署至独立 Runtime，再从新前端入口连接。它不部署或替换现有 PLC 程序，不改变生产 PLC 静态→编译→在线验收链；真实 Runtime 联调未完成。权威定义见 [固定模型与 IO 校验规范](模型生成与固定IO校验规范.md)。

2026-10-28 后续：独立六轴模型可执行 PLC 原始角计数到关节目标的换算、实测角反馈与使能/复位固定检查；只完成空载模型测试，仍为 PLC 验收 not_run。历史批量清理仅触及用户所选设备任务，不删共享库和 PLC 会话，见 [AML 仿真验证配置](AML-仿真验证配置.md)。

2026-10-28：网页设备场景生成页可独立运行 AML 机械/IO 测试模块并查看实际回放；这类模型测试保持 `plc_acceptance=not_run`，不部署/运行 PLC，不替代原静态→一致性→编译→在线验收链。独立草案见 [AML 仿真验证配置](AML-仿真验证配置.md)。

2026-10-27 前端增量：网页新增独立的设备场景生成/审批/冻结入口；“PLC 代码生成”和“PLC 仿真与验证”保留原流程。新页不生成、部署或启动 PLC，不将设备测试回放标记为 PLC 验收。接入边界及操作见 [场景 Agent 草案 §6](RFC-场景生成Agent-DeviceIR.md)。

2026-10-27 待评审增量：[场景 Agent 的 DeviceIR 草案](RFC-场景生成Agent-DeviceIR.md) 新增独立物理设备构建和冻结模型 Modbus 适配，保持 AML 原始 BOOL/INT/%Q 地址，每周期校验 `%QW20`，复用 `SafeCoilIO`。本次未修改 PLC 生成器、源码格式、部署或验收判据；正式离散设备 PLC 验收适配待 lx/csk 评审，原闸门顺序继续适用。组件模型检查通过不得标记 PLC 验收通过。

> 本文档是《总体实施方案》中 **②a PLC 代码生成模块（生成契约与闸门）**、**③a PLC 执行引擎（链路 B）**与 **④ 验证模块的 PLC 侧行为验收**的详细设计与实施记录，负责人 **lx**。
>
> 与仿真验证侧（csk，《csk-仿真环境与IO闭环详细设计》，负责 ③b（MJCF 构建/组件库/MuJoCo 运行时/trace）、④（判定引擎）及链路 A 构建，兼 ②b 场景描述评审）的衔接方式：**同一份 PLCopen XML + io_map.json**。链路 A（matiec 编译为 C 库、MuJoCo 进程内 lockstep）与链路 B（OpenPLC 软 PLC + Modbus TCP）跑同一份代码，本文档负责其中的代码契约与链路 B 的全部实现。

---

## 0. 职责范围（TL;DR）

| 总体方案模块 | 本侧职责 | 仓库实现 | 状态 |
|---|---|---|---|
| ②a PLC 代码生成契约 | PLCopen XML（IEC 61131-10）结构契约、静态校验、XML→ST 机械转换 | `src/pipeline/xml2st.py` + `tests/test_xml2st.py` | ✅ 完成 |
| ③a 执行引擎（链路 B） | 校验→转换→上传→编译→启动的全脚本化部署编排 + HTTP 服务化 | `run_deploy.py` / `openplc_client.py` / `serve.py` | ✅ 已打通 |
| ④ PLC 侧行为验收 | Modbus 安全 IO 层、场景验收脚本 | `modbus_io.py` / `scenario_motion3axis.py` | ✅ 场景全过 |
| 运行时工程资产 | 已验收的 PLCopen XML 场景库 | `src/plc/*.xml` | ✅ |

## 1. 在总体架构中的位置

```
需求规格 requirement_spec.json
        │  io_list（IO 清单：变量名/方向/类型/量程 —— 三方一致性源头）
        ▼
②a 代码生成（agent 产出 plc_project.xml —— 唯一源码，强制 61131-10）
        │
        ├──► 【链路 A · 仿真侧负责】matiec iec2c → plc_logic.dll → MuJoCo 进程内 lockstep
        │
        ▼    【链路 B · 本侧负责】
xml2st 静态校验 + XML→ST ──► OpenPLC v3（Docker）：上传 / matiec 编译 / 启动
        │                         │ 编译失败 → 错误日志回喂 agent 重生成 ↩
        ▼                         ▼
workspace/program.st       Modbus TCP :502
                                 │
                    SafeCoilIO / scenario_motion3axis（行为验收）
```

两链路分工（总体方案 §3.4）：**A 做开发/CI 迭代循环**（lockstep、无通信抖动、归因可排除通信因素），**B 做工业代表性验收**（真实软 PLC 运行时）。本侧的 xml2st 契约即"matiec 可编译子集"，保证同一份 XML 两条链路都能编译。

## 2. 设计原则（agent 生成契约的四条红线）

1. **XML 是唯一源码**：agent 只产出 PLCopen XML；可执行 `.st` 由 xml2st 机械推导，人不手改、不直接编辑；
2. **ST 本体子集**：POU 一律 ST 语言本体，类型限 PROGRAM / FUNCTION_BLOCK / FUNCTION；LD/FBD/SFC 图形本体不支持；
3. **防信息丢失**：未支持的构造（自定义 DUT、action/method、persistentVars、configuration 内容等）一律**显式拒绝并逐条报错**，绝不静默丢弃——错误信息直接回喂 agent；
4. **全链路纯 API**：校验、上传、编译、启动、验证全部脚本化 / HTTP 化，零 GUI、零许可证限制。

对外接口约定：**带 `AT` 地址的定位变量即对外接口**——`%QX`/`%QW` 映射 Modbus 线圈/保持寄存器；不带 AT 的变量是 POU 内部状态，不对外发布。

## 3. PLCopen XML 校验与转换（xml2st.py）

纯标准库实现（`re` + `xml.etree`），无需运行时即可跑，是部署流水线的第一道静态检查（闸门 1）。

### 3.1 生成契约（agent 必须遵守，超出即拒）

**工程骨架**：PLCopen 命名空间下的 `<project>` 根元素，必含 `fileHeader / contentHeader / types / instances`；至少一个 `pouType="program"` 的 POU。

**POU 与变量块**：

| 项目 | 允许 | 拒绝（显式报错） |
|---|---|---|
| POU 类型 | program / functionBlock / function | 其他 |
| 本体语言 | ST（`body/ST`），且非空 | LD / FBD / SFC、空本体 |
| 变量块 | inputVars / inOutVars / outputVars / localVars，支持 CONSTANT / RETAIN 限定 | externalVars / temporaryVars / tempVars、PERSISTENT 限定 |
| 变量类型 | 全部基本类型（BOOL/INT/REAL/TIME/STRING…）、数组 `ARRAY[1..5] OF T`、derived（FB 实例）、FUNCTION 的 returnType | `<dataTypes>` 中的自定义类型 |
| POU 内构造 | — | action / method / property / transition / step |
| 工程级构造 | — | persistentVars；带内容的 configuration（任务/资源由流水线模板统一装配） |

**定位变量与位宽契约**（地址格式 `%[IQ][WDX]?数字[.位]`，名称须为合法标识符）：

| 地址宽度 | 允许类型 | 链路 B 的 Modbus 映射 |
|---|---|---|
| `%QX0.3`（位） | 仅 BOOL | 线圈（fc01 读 / fc15 写） |
| `%QW0`（字） | INT / UINT / WORD | 保持寄存器（fc03 读 / fc06、fc16 写） |
| `%QD`（双字） | **禁用** | 不映射 Modbus 缓冲区——编译能过但外部读不到（静默故障），校验器直接拒；32 位值用两个连续 `%QW` 由客户端拼接 |

说明：校验器对 `%I` 区同样按上表校验位宽（matiec 可编译）；但**对外 IO 统一约定只用 `%Q` 区**（双链路一致，传感器注入也走 `%QX/%QW`，见 §5.1），`%I` 区变量不进 io_map。

### 3.2 matiec 语法适配（转换器自动处理）

- **定位变量独立分块**：同一个 VAR 块内，FB 实例等普通声明与带 AT 的定位声明混放，matiec 报 `invalid variable(s) declaration`——转换器自动拆为两个 VAR 块；
- **结束符统一 `END_VAR`**：matiec 无 `END_VAR_INPUT` 等变体；
- 声明渲染为 `名称 AT 地址 : 类型 := 初值;`，初值取自 `<initialValue><simpleValue value="...">`。
- `variable initialValue="..."` 属性及无值/未支持的初值结构直接拒绝，避免静默丢失初值后坐标、速度或高度变成0。初值必须由模型按标准子元素生成，转换器不自动重写模型XML。

### 3.3 ST 装配（to_st）

各 POU（声明 + ST 本体）之后，流水线统一追加任务配置模板：

```iecst
CONFIGURATION Config0
  RESOURCE Res0 ON PLC
    TASK task0(INTERVAL := T#20ms, PRIORITY := 0);
    PROGRAM instance0 WITH task0 : PLC_PRG;
  END_RESOURCE
END_CONFIGURATION
```

产物 `workspace/program.st`，OpenPLC v3 直接可编译。用法：

```bash
python src/pipeline/xml2st.py <file.xml> --check    # 只校验，打印各 POU 的 ST 本体
python src/pipeline/xml2st.py <file.xml> --out workspace/program.st
```

## 4. 部署编排（run_deploy.py + openplc_client.py + serve.py）

### 4.1 部署流水线（5 步，结果 JSON 化供 agent 回喂）

```
① validate & convert XML     xml2st：结构契约 + 位宽校验 + 转 .st
② write program.st           workspace/program.st
③ login runtime              POST /login（会话约 5 分钟，过期自动重登录一次）
④ upload & trigger compile   两段式上传表单 → 触发 matiec → 轮询编译日志
⑤ start PLC                  GET /start_plc → dashboard 确认 RUNNING
```

任一步失败立即终止，结果写 `workspace/deploy_result.json`（`{status, steps[], errors[]}`）；**errors 原样回喂 agent**（编译失败时附 matiec 日志尾部 40 行）。

### 4.2 openplc_client 封装的运行时路由（字段名以容器内 webserver.py 源码实测为准）

| 操作 | HTTP | 说明 |
|---|---|---|
| 登录 | POST /login | 302 → dashboard 即成功；默认账号 openplc/openplc |
| 上传 | POST /upload-program → /upload-program-action | 字段 `prog_name / prog_descr / prog_file / epoch_time`；随机 .st 文件名从响应隐藏域动态解析 |
| 编译 | GET /compile-program?file=\<st\> | 触发 matiec |
| 编译状态 | GET /compilation-logs | `Compilation finished successfully!` / `... with errors!` / 500 = 编译从未启动 |
| 启停 | GET /start_plc、/stop_plc | **换程序必须 stop→start**，仅 start 不会加载新二进制 |
| 状态 | GET /dashboard | RUNNING / STOPPED / COMPILING |
| 日志 | GET /runtime-logs | 归因素材 |

### 4.3 serve.py：部署服务化（agent 循环对接点）

```
POST /deploy    body 为 PLCopen XML 内容（应以 <?xml 开头，否则 400 REJECTED）
GET  /health    存活检查
GET  /status    运行时状态 + 当前程序身份（gc 编排半环一站式确认）
```

```bash
python src/pipeline/serve.py --port 8600
curl -X POST http://127.0.0.1:8600/deploy --data-binary @src/plc/motion3axis.xml
curl http://127.0.0.1:8600/status
```

成功返回 200 + deploy_result 同构 JSON；校验/编译失败返回 500 + errors——上层编排器据此走"回喂重生成"分支，不进仿真。

`/status` 返回 `{runtime: {url, status}, prog_id, program}`：Web 状态来源走 OpenPLC dashboard（RUNNING/STOPPED/COMPILING，自动重登录），程序身份来源经 Modbus 读 %QW20（契约② v1.1 prog_id 约定；STOPPED 下 %Q 缓冲保持仍可读）；任一来源失败不 500，如实报字段（UNREACHABLE / null + error）。prog_id→场景名映射表在 serve.py 顶部 `PROG_NAMES`（新场景在此顺延登记）。

### 4.4 运行时形态

```bash
docker run -d --name openplc -p 8080:8080 -p 502:502 fdamador/openplc
```

Web API :8080、Modbus TCP :502；URL 与账号可经环境变量 `OPENPLC_URL / OPENPLC_USER / OPENPLC_PASS` 覆盖。

### 4.5 一键回归（run_regression.py，主方案 §8.4 CI 校验实体）

> 2026-10-19 增补：`src/agent/closed_loop.py` 为完整 XML 生成的严格闭环入口，已以 DeepSeek V4 Pro high 推理完成“编译失败→反馈修复→MuJoCo 验收通过”，并复跑通过；新增地址子元素拒绝报文，OpenPLC 客户端默认直连。运行与证据见《lx-完整XML生成闭环运行指南》。

> 同日自动化更新：严格入口在生成 XML 前调用 `TestPlanGenerator`，输出并校验声明式 `test_plan.json`，将启动、复位、使能、脉冲、采样及物理路径传给 PLC 生成器。PLC 修复只改完整 XML，各轮使用同一计划；规划元数据失败在生成 PLC 前处理。新 CLI/GUI 不调用固定画方规划器。计划结构见 `schemas/test_plan.schema.json`，设备引用及写入限制由 `src/agent/test_plan.py` 校验。

三层按序执行，前置层失败即止（便宜层拦截原则，见协作指南 §3.2）：

```
L1 静态校验   src/plc/*.xml 逐个过 xml2st 契约校验（无需运行时，<1s）
L2 单元测试   python -m pytest tests/（无需运行时，<3s）
L3 在线验收   逐场景 run_deploy 部署 + scenario_<场景>.py 验收（需运行时，分钟级）
```

- 场景自动发现：`src/plc/<name>.xml` × `src/pipeline/scenario_<name>.py` 配对，缺验收脚本记 SKIP 并提示；
- 运行时不可达时 L3 整层 SKIP（exit 0）；`--require-online` 把 SKIP 视为失败（exit 1，供合入检查用）；`--skip-online` 只跑本地两层；
- 结果写 `workspace/regression_result.json`（`{status, layers{static,pytest,online}, errors, duration_sec}`）供 CI 消费；
- 基准：motion3axis 三层全绿约 25~30s。

## 5. Modbus IO 与行为验收

### 5.1 地址映射与传感器注入

| ST 侧 | Modbus 通道 | 用途 |
|---|---|---|
| `%QX0.3` | 线圈 3 | PLC 输出读 / 按钮类输入注入（脉冲） |
| `%QW0` | 保持寄存器 0 | PLC 输出读 / 模拟量注入（如液位 0~100 定点值） |

链路 B 的传感器注入不走 `%I` 区，而是**外部直接写 `%QX/%QW`、PLC 程序读回**（motion3axis 的位置反馈即写 %QW0~2、启停按钮即 SafeCoilIO 脉冲打线圈位；连续量场景的脚本侧伺服积分同理）。这是 OpenPLC Modbus 映射下的实测可行通道，场景均按此约定。

### 5.2 SafeCoilIO：线圈安全访问层（modbus_io.py）

实测怪癖：OpenPLC 的 Modbus 服务端在**窄范围线圈写入**（fc05 单线圈 / 少量 fc15）时会破坏同缓冲区的相邻位——例如写 %QX0.3 会把 %QX1.0 的电机自锁打掉。读-改-写整组线圈（fc15 覆盖完整 16 位跨度）则完全正常。

封装约定：所有线圈写入一律"读整组 → 改一位 → 整组写回"；提供 `pulse()` 模拟按钮/光电信号。**未来 仿真桥接若走链路 B，线圈访问必须经由此层，禁止裸 write_coil / 窄范围 write_coils。**

### 5.3 冒烟验证与场景验收

- 场景脚本模式：`run_deploy --xml 场景.xml` 部署 → 脚本先过**程序身份校验**（`require_program`，读 %QW20 的 prog_id，不匹配立即终止并提示部署哪个场景）→ 注入激励 → `check()` 逐条断言，PASS/FAIL 打印、退出码汇总；
- **身份约定（生成契约 v1.1 增补，向后兼容）**：每个场景程序声明 `prog_id AT %QW20 : INT` 常量并在 ST 本体每周期写入自己的编号（motion3axis=1，新场景从 2 顺延）——验收脚本与未来 gc 编排器据此确认运行时当前加载的程序；
- **幂等性**：motion3axis 失能即安全态（伺服环零输出、状态机回 SOD/RTSO），脚本伺服从编码器寄存器重建，**同一程序可重复运行验收**；主站时序注意：目标寄存器先于指令上升沿建立（≥1 扫描周期），否则驱动锁存旧值；
- 停止扫描：`python src/pipeline/stop_plc.py`（逻辑停跑、定时器停在当前值；Modbus/Web 服务与 %Q 缓冲保持，仍可读）。

**已验收场景清单**（经链路 B 实测通过；2026-09-03 按负责人指令精简为 motion3axis 单场景，被删场景与历史验收记录见 git）：

| 场景 | XML | 轴配置 | 考察点 | 结果 |
|---|---|---|---|---|
| 三轴运动控制（CSP 完整版 + PLCopen MC 对齐 v4.0） | motion3axis.xml | 3× 直线 | 四层：INTERP（可变动力学+中止）→DRIVE402(CiA 402 状态机+位置环)→**MC API（PLCopen MC Part 1 单轴对齐：Power/Reset/Stop/Halt/MoveAbsolute/MoveRelative/MoveJog/Home/ReadStatus/ReadActualPosition，含 ErrorID/CommandAborted 全状态组）**→应用层 | 47/47（连续 6 轮复验绿） |

验收脚本 `scenario_motion3axis.py` 一身两角——PLCopen MC / CiA 402 主站（应用指令+目标/距离寄存器+读状态字与 ErrorID）+ 三轴电机仿真（按速度指令积分编码器），覆盖 11 组 47 项（CSP 语义：越程由 MC 层拒绝报 ErrorID=1）：上电 RTSO → MC_Power 使能序列 → 三轴并发定位 → 仅 Z 轴运动 → 快停 QSA 受控减速+释放重使能+重发指令 → 点动按住前进/松开停止（起跳锚定实际位置）→ **越程 MC 层拒绝（err_id=1，轴不动不失能）** → **MC_Halt 受控暂停（减速停不失能+重发恢复）** → **MC_MoveRelative 相对定位（实际位置+距离）与越程拒绝** → 回零+失能 → 全程不变量。

**场景覆盖度**：当前场景库为 motion3axis 单场景（三轴运动控制 CSP 完整栈，作为双链路联调基准）。其余运动场景（axis_osc / xy_pick / z_lift / mixed_lin_rot）与非运动场景（分拣/液位/交通/PID）均按决策移除，历史见 git；《运动控制代码生成方案》与 `tools/gen_scenarios.py` 生成器保留，场景可按需再生。prog_id 分配：motion3axis=1，新场景从 2 顺延。

### 5.4 区分中途到位与任务终态

2026-12-16 · [契约①与④结构 v1.1](RFC-终态反馈显式绑定.md)。当工艺要求“导轨前进、停留、再回原位”时，前进到位只需在过程中发生。回原位才是结束时必须满足的条件。PLCopen XML 的生成契约、变量位宽和地址映射沿用原规则。

生成程序前，[完成条件检查](../src/agent/completion_contract.py) 核对任务完成条件、显式反馈终态区域和标为 `terminal` 的路径末点。若同一信号必须同时处于不相交的区间，先修订需求或计划。验收时仍从实际采样核对末点。

[测试计划](../schemas/test_plan.schema.json) 可另行声明路点间耗时 `timing`、区间保持条件 `holds`、进入次数与持续时间 `visits`、两次指定事件首次发生的时间差 `event_timing`。这些检查由[计划执行器](../src/pipeline/test_plan_runtime.py)按采样记录执行。终态反馈的判定规则见 [仿真侧详细设计](csk-仿真环境与IO闭环详细设计.md) §7.1。

## 6. 与仿真侧的接口契约

1. **同一份 PLCopen XML 喂两条链路**：链路 A 直接 `iec2c`；链路 B 过 xml2st → OpenPLC。xml2st 的"matiec 可编译子集"契约是两链路的共同底座；
2. **io_map.json**：三方映射契约，字段结构的权威定义见主方案 §3.3（`plc_var` ≡ 定位变量 ↔ `io_channel` ↔ `bind`，含方向、类型、量程换算）；
3. **模拟量统一约定**：双链路统一用 **INT @ %QW + 定点换算**（不用 `REAL` 与 `%I` 区——仅链路 A 技术上可行，为保证两链路跑同一份代码而统一弃用），换算系数在 io_map 中声明；
4. **线圈访问红线**：仿真侧桥接若走链路 B，线圈写必须经 `modbus_io.SafeCoilIO`（§5.2）。

### 6.1 链路 A L3 工具链 Docker recipe（2026-09-09 lx 实测，Windows 无 WSL/Linux 机可用）

L3（真 iec2c+gcc 编译回环）不需要专用 Linux 机器——用 OpenPLC 镜像里的 matiec + python 官方镜像即可：

```bash
# ① 从 openplc 容器提取 matiec（iec2c 二进制 + lib/ 标准库，~8MB，落 workspace/ 不入库）：
mkdir -p workspace/matiec_toolchain
docker cp openplc:/workdir/utils/matiec_src/iec2c workspace/matiec_toolchain/iec2c
docker cp openplc:/workdir/utils/matiec_src/lib   workspace/matiec_toolchain/lib

# ② python 容器内跑 L3（注意：-v 源路径用正斜杠；gcc 须连带 libc6-dev，slim 镜像不带）：
docker run --rm \
  -v "D:/<repo>:/repo" \
  -v "D:/<repo>/workspace/matiec_toolchain:/workdir/utils/matiec_src" \
  --entrypoint bash python:3.12-slim -c "
    apt-get update -qq && apt-get install -y -qq --no-install-recommends gcc libc6-dev &&
    pip install -q jsonschema;
    export MATEC=/workdir/utils/matiec_src/iec2c CC=gcc MATEC_ROOT=/workdir/utils/matiec_src &&
    cd /repo && python3 toolchain/tests/test_link_a.py"
```

坑三条（均已踩过）：`fdamador/openplc` 的 entrypoint 直接起 webserver（**必须 `--entrypoint bash`** 否则命令被吞、容器悬挂）；镜像是 Debian 9（EOL，apt 源失效，别指望在里面装包）；Windows 挂载源路径**正斜杠**才可靠（反斜杠第二块挂载会静默变空目录）。该 matiec 的关键版本特性（shim_gen 已适配）：定位变量外部引用为 `type*` 指针语义（shim 充当 glue）；`POUS.c` 被资源 `.c` 文本包含（unity build，勿单独编译）；头文件在 `lib/C/`；`iec2c -I <root>/lib` 指定标准库目录；入口符号恒为 `config_init__/config_run__`（配置头文件名随 CONFIGURATION 名变）。

### 6.2 OpenPLC↔仿真桥接线 recipe（2026-09-15 定稿版，负责人授权 lx 拍板）

**裁决**（对应看板共同议题"float32/INT16 换算归属"与"%IW 地址区冲突"）：

1. **换算归桥**：桥按 io_map 的 scale 做 float32 工程量 ↔ INT16 定点换算（主方案 §3.3 原文语义），PLC 侧保持 16 位整数域、不引入 REAL 位重组；
2. **传感注入统一 %QW**：桥不使用 %IW（契约②"%I 区禁用"）；契约③ `modbus.plc_addr` pattern 收紧为 `^%Q[XW]`（2026-09-09 lx 评审意见落地）；csk build-mjcf 的地址分配同步修改。

**接线拓扑（定稿）**：仿真侧为 **Modbus 客户端**轮询 OpenPLC（:502）——复用 §5.1 已实测的"外部直接写 %Q"通道，与验收脚本同一机制；**不动 OpenPLC 的 modbus_client 轮询配置**（其 FC03 读固定落 %IW，与契约②冲突，不采用）：

```
OpenPLC 容器（:502，Modbus 服务端，%Q 区即 io_map 地址表）
   ▲ FC03 读 %QW 指令变量（桥按 scale 换算→工程量→sim 关节驱动目标）
   │ FC16 写 %QW 反馈变量（sim 关节位置按 scale 量化←桥）
   │ %QX 命令位：fc15 整组读-改-写（SafeCoilIO 纪律，§5.2 红线）
桥（runtime，Modbus 客户端，轮询周期建议 10~20ms，与 PLC 扫描 8.3ms 错峰）
   ▼
仿真运行时（mujoco_jog_runtime / MuJoCo，物理步 1/120s）
```

**配置一页**（桥定型即抄）：

| 项 | 值 | 依据 |
|---|---|---|
| 对端 | `tcp://127.0.0.1:502`（OpenPLC Modbus 服务端） | 运行时形态 §4.4 |
| 读指令 | FC03 保持寄存器，地址 = io_map `modbus.plc_addr` 换算（%QW0→40001 起），长度 = 指令通道数 | io_map 地址表 |
| 写反馈 | FC16 保持寄存器，同上（反馈变量地址），值 = sim 工程量 ÷ scale 量化 INT16 | 裁决 1 |
| 命令位 | %QX 一律 fc15 整组写（覆盖完整 16 位跨度），禁止 fc05 单线圈 | §5.2 实测红线 |
| 轮询周期 | 10~20ms（≥2× PLC 扫描周期），时间阈值类验收 ≥100ms 不受影响 | 主方案 §3.4.2 |
| 验证 | 桥起后 `curl :8600/status` 看 prog_id；示教器/JogGUI 断连不影响桥 | §4.3 |

csk 落地路径（已表态）：随 RFC 同步改 `iomap.py`（地址区全 %Q）+ `gantry_bridge.py`（换算归桥），桥布局合入后本表寄存器清单按最终 io_map 对表即可。

> **实施状态（2026-09-15，lx 代 csk 落地——负责人授权 lx 全权负责桥接部分）**：① `scenegen/scenegen/iomap.py`——PLC 面全通道统一 %Q 区（float → %QW 1 寄存器 int16 定点、bool → %QX），仿真面 float32 布局原样保留，`modbus_summary` 换 `plc_loop` 段，ST 声明改 INT；components 依赖延迟导入（无 pxr 环境可用）；② 新增 `runtime/plc_link.py`——桥作客户端轮询 OpenPLC %Q 区（FC03 读指令 / FC16 写反馈 / FC15 整组线圈 / 15ms 周期 / 工程量↔米换算，兼容 gantry 与 linear_axis 两种绑定风格）；③ `mujoco_jog_runtime.py` 增 `--plc` 模式；④ `out/` 三处产物重生成；⑤ 测试：runtime 27 项（新增 plc_link 4 项：换算 round-trip/钳位/%Q 面地址/回环集成）+ 根 215 全绿。**语义边界**：plc_link 按位置指令通道接线（plotter_cell 形态）；CSP 速度指令型程序（motion3axis x_v）需驱动器积分模型（stage_link 语义），待后续接线。

## 7. 待办（按优先级）

1. **双链路联调**：同一场景 A/B 双跑、trace 比对行为一致性（总体方案风险表"双链路行为不一致"的应对）。**链路 A L3 回环已于 2026-09-09 lx 实测通过**（Docker recipe 见 §6.1；含 csk 侧 toolchain 四处版本适配修正，待 csk 复核）——下一步 motion3axis A/B trace 比对，等 csk 判定引擎/trace 口径；
2. **场景库扩充**：2026-09-03 按指令精简为 motion3axis 单场景（三轴运动控制基线）；后续场景（运动扩展与其余应用域）按 gc 模式库需求重建，prog_id 从 2 顺延——gc 分支已新增 plotter3axis(=2)/plotter_circle(=3)，编号合规（2026-09-09 lx 复核）；
3. **配合事项**（非本侧实现）：三方一致性检查器归 gc（复用本侧 `xml2st.parse()`，见其文档 §5）；模拟量 INT 定点换算的量程字段随 io_map 契约定稿（主方案 §3.3，csk 落地）——**契约③ draft.1 lx 评审已回**（2026-09-09，结论见看板：结构 ✅ + %IW pattern 收紧意见）。

## 8. 仓库实现索引与快速开始

```
src/pipeline/xml2st.py          ② 校验+转换（纯标准库）
src/pipeline/openplc_client.py  ③a OpenPLC v3 HTTP 客户端
src/pipeline/run_deploy.py      ③a 部署编排器（结果 JSON 供回喂）
src/pipeline/serve.py           ③a 部署 HTTP 服务（agent 端点，:8600：/deploy /health /status）
src/pipeline/modbus_io.py       ④ SafeCoilIO + 寄存器读 + require_program 身份校验 + zero_regs
src/pipeline/stop_plc.py        ③a 停止运行时逻辑扫描
src/pipeline/run_regression.py  ④ 一键回归（L1 静态+L2 单测+L3 在线验收，§4.5/主方案 §8.4）
src/pipeline/scenario_motion3axis.py  ④ 三轴运动控制场景验收（含身份校验）
src/plc/motion3axis.xml         交付物：61131-10 场景（当前场景库唯一场景）
tests/test_xml2st.py            转换器单测（pytest，无需运行时）
workspace/                      本地生成物（不入库）
```

```bash
pip install -r requirements.txt
python -m pytest tests/ -v                                            # ① 转换器单测
python src/pipeline/run_deploy.py                                     # ② 部署（需运行时，默认 motion3axis）
python src/pipeline/scenario_motion3axis.py                           # ③ 场景验收
python src/pipeline/run_regression.py                                 # ④ 一键回归（①~③ 全含，CI 检查）
```

2026-11-05 资源补全流程：已确认用户逐件选择导入/临时生成、临时组件仅当前任务、明确版本与适用范围后单独入库，以及内联/外部机械定义归一化。实现范围、扩展格式和验收边界见 [AML 资源导入与装配](AML资源导入与装配.md) §5–6；四份冻结契约不变。
