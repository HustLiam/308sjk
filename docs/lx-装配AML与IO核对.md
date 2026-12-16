# ST010 的 I/O 由 C 端整理

A、B 交付带设备编号、安装关系和运动信息的 DAE 包。C 端根据设备类型列出可能用到的信号，再用现场资料确认。工具支持本项目 RobotCell 0.1 和 1 版 Main.dae，装配 AML 采用 CAEX 2.15。只有几何的 DAE 不够。

## ST010 整站联调

输入采用 gc 分支 `1ea243b` 的 ST010 整站 AB 包。将解压后的目录填到 `$ab`，目录下应有 `Main.dae`、`dae_lib` 和 `validation`。输出必须是新目录。不要把模型、现场表格和运行记录提交到代码分支。

```powershell
$ab = "workspace/gc_review_1ea243b/AB"
$out = "scenes/st010_lx_full"
python tools/build_robotcell_aml.py "$ab/Main.dae" --gripper-profile examples/robotcell/ST010_gripper_test.json -o $out
python tools/check_robotcell_axes.py "$out/AmlDocument.aml" "$ab/Main.dae" --position-only --gripper -o "$out/接口检查.json"
```

| 要核对的内容 | 对照资料和方法 | 本次结果 |
| --- | --- | --- |
| 设备和安装 | 按实例编号读取交付包，从导出的 AML 回读关联模型和安装端口，按 CAEX 2.15 校验 | 6 台设备及组件，199 个外部 DAE，2 个跨设备安装关系 |
| 运动方向和轴心 | 用 gc 随包工具 `tools/compare_bc.py` 对比 B 端参考运动和 C 端模型的实际运动 | 17 项通过，最大位置差约 0.0000094 mm，属于两个数字模型间的差异 |
| 位置控制 | 核对代码生成输入里的变量和地址，向 MuJoCo 模型发送位置计数并读回关节位置 | 机器人 6 轴和滑台 1 轴通过，共 14 个信号 |
| 夹爪开合 | 以开合指令驱动一个夹指，从实际关节位置算出两个到位信号 | 4 个仿真开关量，试验中读到 20°、70°、20° |

以前少数关节绕错了中心。DAE 的 `rotate.ANGLE` 指向旋转变换的角度。转换时先查完整标识，找不到再解析末尾的成员名，用该变换之前的坐标系确定轴心。滑动关节的 `.X`、`.Y`、`.Z` 也按对应坐标方向处理。明确指向的变换找不到时停止转换。

`--position-only` 检查所有配有位置接口的轴。剩下 10 个关节单列在 `without_position_io`，包括用开关量试验的那个夹指。未知关节、缺少应测轴、位置反馈超差都会报错。整站的 17 项机械运动对比需要另跑 B 端的对比工具。不能凭 7 项位置控制结果判定整站运动通过。

### 同一份 AML 上的整站空载运动

这次把导轨、机器人六轴和腕部单夹指交给同一份 PLC 程序。使用 7 对位置指令与反馈、2 个夹指指令和 2 个到位信号，共 18 个设备信号。另有 5 个框架信号。测试端只允许写使能、启动和复位。

项目 Deep Agent 通过工具读取设备和行程，确定了[运动计划](../examples/robotcell/ST010_motion_plc/plan.json)，生成了[整站 PLCopen XML](../examples/robotcell/ST010_motion_plc/plcopen.xml)。两个姿态是本次仿真选取的关节位置，未对应现场示教点。

| 阶段 | 动作 | 核对内容 |
| --- | --- | --- |
| 1、2 | 夹指打开，导轨前进 600 mm | 机械臂基座随滑座移动，六轴保持初始位置 |
| 3、4 | 六轴到达姿态 A，夹指空合 | 七轴实际位置达到计划值，夹指从开位变为合位 |
| 5、6 | 六轴转到姿态 B，夹指打开 | 转动时保持合位，停稳后再开指 |
| 7、8 | 六轴先回到初始姿态，导轨再退回 | 七轴均回到初始计数，夹指保持打开，忙信号撤销，完成信号置位 |

每阶段同时核对七轴和夹指反馈，按计划在目标窗口连续保持至少 600 毫秒。各轴的位置容差为 3 个计数，换算角度或毫米时分别使用各轴的比例。第一次完整运行从启动到完成约 27.35 秒，另外 9 个机械关节的读数未变。

**启动前先同步位置。** 导轨初始位置为 −1725.352 mm，PLC 每个计数为 0.1 mm，初始读数为 −17254。若刚连上就使能，PLC 可能还没有收到初始读数，进而把零当成运动目标。复测工具先在未使能时核对全部位置目标和反馈。联合仿真在每次使能上升沿再次检查，尚未同步就拒绝执行。另测了运动中复位和撤销使能，两个试验均停在当时的位置。正常完成时，七轴返回初始计数。

```powershell
# 检查冻结的程序和计划，不启动 PLC
python tools/check_robotcell_motion.py

# 使用上方生成的整站 AML，在本机临时容器中重新编译、运行和采集
python tools/check_robotcell_motion.py --run scenes/st010_lx_full/AmlDocument.aml -o workspace/st010_motion_check
```

复测与下文夹爪试验共用本机 OpenPLC 镜像，不调用在线模型。每次指定新的输出目录。`verdict.json` 给出各阶段到位时间和检查结果，`trace.json` 是 PLC 采样记录，`frames.json` 包含 17 个关节的原始位置和机械臂基座坐标。只验证空载运动，不验证抓取、工件接触、碰撞、夹紧力或焊接。

### 夹爪配置和限制

默认不驱动夹爪。加上 `--gripper-profile` 后，程序将试验配置写入所属设备的 AML 补充信息，回读时按设备实例和关节来源找到唯一的关节。核对结果见 `gripper_binding.json`。选择任务时在 `bind_dialogue_selection` 的 `gripper` 字段传设备实例 ID，`joints` 只列同一任务需要的位置轴。也可直接调用 `select_gripper(component_id, axes)`。仅选择位置轴时不会启用夹爪。

| 仿真地址 | PLC 方向 | 用途 |
| --- | --- | --- |
| %QX0.0、%QX0.1 | 写 | 依次为闭合、打开。两个指令同时有效时报错，未使能或无指令时保持原位 |
| %QX0.2、%QX0.3 | 读 | 依次为闭合到位、打开到位。按关节位置计算，测试计划不得写入 |

试验沿用项目中 `articulated_clamp_periodic_20261117` 的单夹指开合角度和容差。开位 20°，合位 70°，允许偏差 0.5°，仿真速度为每秒 360°。测试计划用 `states` 检查实际到位信号。只用夹爪时，路点的 `values` 和 `tolerance` 填空对象。使能、启动等五个框架信号另行分配，不占这 18 个设备信号。

这些位置只说明模型里的夹指到达指定角度。其余六个夹爪关节缺少联动依据，不能据此判断夹紧力或工件是否夹牢。现场应用还需核对阀岛或控制器信号、开合方向、传感器位置和联动关系。

### PLC 联调的证据范围

上述检查命令离线运行，不调用模型，也不启动 PLC。另一次本机联调用 OpenPLC 重新编译项目已存档的 `articulated_clamp_numeric_feedback_20261117` 程序，沿用原测试计划。旧程序用位置字，试验时将目标 222 和 778 分别转换为打开和闭合指令，将模型实测角度按原程序 0 至 90° 的范围换回千分位。三次开合完成，相邻闭合间隔为 1.015 秒和 1.016 秒，其他 16 个关节未动。

旧程序的使能和启动地址与新开合指令地址有重叠，不能直接共用两张表。下面的程序直接读取夹指到位信号，已在本机完成独立联调。

### 用新 AML 的四个开关量复测

2026 年 12 月 15 日，项目的 Deep Agent 调用 DeepSeek，按整站 AML 生成了[夹爪 PLCopen XML](../examples/robotcell/ST010_gripper_plc/plcopen.xml)。同目录的 `plan.json` 记录设备、信号、验收要求和文件摘要，`test_plan.json` 记录启动动作、采样和检查顺序。重新运行这份程序不需要访问模型服务。

试验使用独立的 OpenPLC 和 MuJoCo 实例。测试端只写使能、复位和启动，PLC 发开合指令，仿真端根据当时的关节角度写两个到位信号。每轮只发一次启动脉冲，先打开，再重复三次闭合和打开。最后两个动作指令均撤销，完成信号保持，夹指停在开位。

按首次打开、闭合、再打开的顺序，共有七次到位。第 2、4、6 次是闭合到位，相邻两次应相隔 0.900 至 1.100 秒。最初定时 900 毫秒时，PLC 有一次读到 1.107 秒。改为 700 毫秒时又过短。智能体根据这两次试验选用 820 毫秒，其余时间用于再次闭合、PLC 扫描和通信。

最后一版连续五轮全部通过。十个闭合间隔在 PLC 端为 0.991 至 1.026 秒，在关节仿真端为 0.998 至 1.021 秒。其余 16 个关节均保持原位。另测了启动信号持续为真、完成后再次启动、运动中复位和撤销使能。这些数据仅适用于本次单夹指仿真。

```powershell
# 只检查 XML、I/O 和验收条件，不启动 Docker
python tools/check_robotcell_plc.py

# 复用上文生成的整站场景，输出目录须是新目录
python tools/check_robotcell_plc.py --run scenes/st010_lx_full/AmlDocument.aml -o workspace/st010_plc_check
```

第二条命令需要本机 Docker 已运行，并已缓存本次验证所用的 `fdamador/openplc` 镜像（ID 前缀 `d2a75b51d8e5`）。工具只创建绑定本机回环地址的临时容器，核对程序标识后启动试验，结束后停止并移除该容器。先看 `verdict.json` 中的两组间隔和通过结果。若有异常，可从 `trace.json` 查看 PLC 信号，从 `frames.json` 查看逐次采样的关节位置和开关状态。

## 旧版设备组的逐轴仿真

以下命令用于 ST010 的 010RB_100 设备组。该输入由 gc 分支 a5c7420 的交付程序生成，使用 AutomationML e.V. RobotCell 公开样例，来源说明与许可见原样例及交付包。交付状态为 reference。C 端转换不读取原来的整线 AML，使用项目附带的 CAEX 2.15 格式定义文件。可通过 `--schema` 指定其他位置的同版 XSD。

在项目根目录安装 `requirements.txt` 中的依赖。下列路径以本地联调目录为例，交付包、已生成的场景和现场表格不随代码上传。将 `$main` 指向 B 交付的 Main.dae，保留 dae_lib 和随包校验资料。没有旧版逐轴仿真表时，省略 `--io-list $io`。同一份 AML 只注册一个场景。重复试验可以在其他根目录下建立 scenes 子目录，用验证工具单独检查。

```powershell
$base = 'workspace/AB交付样件_ST010'
$main = "$base/lx_v1/ST010_AB_v1/Main.dae"
$io = "$base/C端IO/逐轴仿真测试/io_list.json"
$out = "scenes/st010_lx"
python tools/build_robotcell_aml.py $main --io-list $io -o $out
python tools/check_robotcell_axes.py "$out/AmlDocument.aml" $main -o "$out/逐轴检查.json"
```

1. 转换时核对交付清单、每台设备的位置和安装端口。按设备实例 ID 和关节来源配对，防止同型号设备共用一套控制点。已有仿真表须与信号名、设备说明、方向、类型、单位和量程一致。省略 `--io-list` 时按关节和设备类型生成仿真点位。
2. 输出目录内的 AmlDocument.aml 与 dae_lib 构成装配包。device_model.json 是直接回读结果。device.binding.json 将这份 AML 关联到 robot_cell.xml、网格和关节清单。请保留整个目录。查找匹配场景时 lx 核对文件内容，不能把其他工位的绑定文件复制过来使用。
3. 机器人 6 轴和滑台共 7 对目标与反馈信号。PLC 读写带正负号的整数，物理位置等于计数乘以 per_count。角度以度计，位移以毫米计。直接位置控制只将选中轴的通道交给代码生成器。仿真需要的使能、启动、复位、完成、忙信号单独分配，避开已有设备点。虚拟速度默认每秒 4000 个行程千分位，仅作模型试验。
4. 滑台 DAE 的关节下限是 −2555 mm，指令下限是 −7055 mm。本次按交付行程和指令范围的交集使用 −2555 至 445 mm。若映射超出模型行程、目标和反馈比例不同，或安装关系未恢复，程序停止发布。
5. 检查工具使用交付包中的运动检查作为独立输入。先核对需求规格、位置通道和代码生成器收到的地址，再向 MuJoCo 关节模型写入目标计数，读取实际位置、随动设备、静止设备和复位结果。允许半个计数的量化误差。未调用在线模型，也未部署 PLC。

本次共保留 18 个点。其中 14 个位置点已接通。4 个夹爪开关量列在 build_report.json 的 unbound_discrete 中。要让它们参与仿真，还须明确哪几个关节受同一指令控制、各自的开合位置、到位信号由何种条件触发。不能从随腕部运动推断夹爪已夹紧。下面的作业号方案和 Excel 核对表保留给现场核对使用。

另可使用 gc 分支 d717a91 的合成 STEP 样件。传入运动和安装审查完成后的交付包，省略 `--io-list`。工具识别 LinearAxis、Robot、Gripper 等角色。该样件只定义滑台和腕部两个关节，不能复用七轴工位的 18 点表。

## 先确定由谁控制

| 设备 | 本次先列出的信号 | 现场核对依据 |
| --- | --- | --- |
| 机器人 | 作业号、启动、就绪、完成、故障 | 看机器人与 PLC 的接口配置，核对作业号的编码方式、启动信号的有效条件和完成反馈。 |
| 滑台 | 目标位置、实际位置 | 查滑台归哪个控制器管理。如果它是机器人的外部轴，PLC 没有直接读写这两项，就把两项都选为“不使用”。 |
| 夹爪 | 夹紧、松开、夹紧确认、松开确认 | 对照阀岛输出和传感器输入。如果现场只有一只阀或一个到位开关，按实际接口保留信号。 |

机器人按作业号调用是本次测试假设。ST010 的控制柜 010RB_100 在资料中同时被标为夹具，程序跳过了这台设备。样件也没有独立焊机模型。要增加焊接信号，先查明 PLC、机器人、焊机三者中谁直接通信，以及具体接口属于哪台设备。

## 如何填表

1. 优先取本工位的 PLC 变量表，结合设备接口配置或电气图核对含义。表中“输入”表示 PLC 读取反馈，“输出”表示 PLC 发送命令。
2. 在 Excel 浅黄色区域填写。使用导出的变量表时，填现场变量名，工具按名称取地址并检查类型、方向。没有变量表时，须能从电气图或设备配置查到实际地址。两种方式都要填有效值和资料来源，来源写明文件版本及页码或行号。
3. BOOL 填清哪种状态有效，必要时写明脉冲或保持条件。INT 填原始计数上下限。位置还需填单位和每个计数对应的物理量。滑台用 mm，转轴用 deg。目标与反馈须成对，量程、单位和比例须一致。当前工具只处理不带偏移量的线性换算。
4. 查实后选“已确认”，查明没有该接口才选“不使用”。还没查到的保留“待确认”。不要删行。表头显示各状态的条数，程序导入时再核对编号、地址、量程和资料版本。

本版现场地址支持 BOOL 的 %I字节.位、%Q字节.位及 INT 的 %IW字节、%QW字节。DB、浮点数或其他总线编码需要按实际定义另行处理。Excel 核对表对应当前样件的作业号方案。其他装配包、逐轴模式或自定义信号使用 JSON 草稿。

## 在 lx 项目根目录运行

先安装 requirements.txt 中的依赖。保留原始装配包及 A、B 的交付包。每次指定新的输出路径，工具不会覆盖已有结果。

```powershell
$base = 'workspace/AB交付样件_ST010'
$aml = "$base/C端生成验证/ST010_C/AmlDocument.aml"
$dae = "$base/ST010_AB/Main.dae"
$out = "$base/C端IO"
$review = "$out/outputs/ST010_lx_20261214/ST010_IO核对表.xlsx"
```

用填好的 Excel 核对表和现场导出表写入一个新装配包。把下面的变量表路径替换成实际文件路径。若没有导出表且已逐项按图纸核实地址，去掉 `--tags` 及其文件名。

```powershell
python tools/aml_io.py write $aml $dae --review $review --tags '现场变量表.xlsx' -o "$out/已核对"
python tools/aml_parser.py "$out/已核对/AmlDocument.aml" --io-list
```

导出表可以是 UTF-8 CSV 或 XLSX，首行需要 Name、Data Type、Logical Address 三列，Comment 可选。先读 PLCTags 工作表，没有该表时读活动工作表。只核对本工位的相关变量。

若要重新生成候选，按下列方式操作。使用变量表生成的 JSON 草稿，在写入时需传入同一份变量表。机器人逐轴控制时给 draft 或 simulate 加 `--robot-mode axis`。

```powershell
python tools/aml_io.py draft $aml $dae --tags '现场变量表.xlsx' -o "$out/新草稿.json"
python tools/aml_io.py write $aml $dae --review "$out/新草稿.json" --tags '现场变量表.xlsx' -o "$out/新核对结果"
python tools/aml_io.py simulate $aml $dae -o "$out/另一次仿真"
```

JSON 的 status 取 pending、confirmed 或 omit。现场变量、地址、有效值、来源对应 field_tag、field_address、valid_value、source。整数的 range 填两个原始整数，位置的 unit 和 per_count 分别填单位和每个计数对应的物理量。新增点须指定已有设备的 component_id，使用 custom 角色，去掉 candidate_id 和 source_id，填写唯一的 name、signal、dir、type 及上述核对信息。

## 如何看结果

- AmlDocument.aml 写入设备接口。io_list.json 供 lx 的仿真流程读取。两者的 address 都是分配给本地仿真的地址，不能直接下发给现场 PLC。
- io_mapping.json 保留现场地址 field_address、变量、资料来源、排除项和验证结果。simulation_only 表示只用了仿真模板。reviewed_mapping 表示按核对表写入，仍需按现场项目进行联调。
- 随包的装配与随动核对记录来自 RobotCell 框架快照 f5d5d5d 和 MuJoCo 3.12.0。先加载新 AML 和 DAE，再按 A、B 的验证数据复核。检查范围为 7 个初始位姿、2 处连接、滑台移动 10 mm 和腕部转动 5°。源模型仍有部分关节缺少限位或耦合信息，连接定义也有缺项。测试通过只说明上述装配关系保留，未验证真实 PLC、焊接时序或完整生产循环。
