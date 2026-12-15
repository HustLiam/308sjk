# RobotCell 工位装配与独立 IO 测试

## 导入设计资料

在“设备场景生成”打开“导入设计资料”，也可用工作台地址加 `?view=scenes&intake=1` 直达。资料齐全时按类别提交，手头只有模型和一句工艺目标时也可先登记。点击“检查并登记资料”，在“资料检查与去向”查看哪些文件可带入工位准备，哪些作为参考，哪些内容要补充或确认。

| 资料 | 齐全时提供 | 缺省处理和确认点 |
|---|---|---|
| 设备模型 | 自包含的 `.step`／`.stp` 装配体及其向上轴，或带运动学的 `.dae`，或已有 `.aml` 资源包。关联 DAE、CAEX XSD 和行为 XML 保留原来的相对目录。`.stl` 外观网格可作为几何资料 | STEP 可以提取零件实例、已有装配位姿和候选轴线。DAE 或 AML 中显式声明的运动学和位姿优先读取。只有外观时仍需补充单位、参考系、装配与运动关系。缺少模型时先登记其他资料并列出需要的几何依据 |
| 关节与随动关系 | 关节 JSON、CAD 配合图或设备手册。记录关节类型、父子连杆、固定随动件、轴心、轴向、零位、初始位置和限位，有实机速度与加速度时一并提供 | 读取 DAE 中已有的关节定义。STEP 从圆柱面提取轴线候选，结合配合图在 DAE 阶段核对零位、方向、限位和随动件归属 |
| 工位布局与安装 | 布局 JSON、平面图、装配说明或设备手册。含设备身份、工位坐标系、位姿单位、安装两端及偏置、末端框架和工具停放状态 | 沿用源 AML 的安装声明或单台 STEP 的装配基准。缺少工位位置时可按模型包围盒给出仿真布局草案。跨设备固定关系、移动法兰或换枪状态需对应的安装依据 |
| PLC IO | 机器可读的 `io_list` JSON 或 AML 内嵌位置 IO。每点注明设备和源关节身份、名称、地址、类型、PLC 方向、用途、单位与换算。已有工程点表可作为核对依据 | 地址、方向和映射冲突需确认，电子表格也需整理或核对后才能用于绑定。只有已确认关节时，可分配标记为隔离测试用的 IO |
| 工艺需求 | 直接填写说明或提交工艺文档，写明目标、参与设备、动作顺序、目标角度或位移、到位与停留条件、联锁和停止要求 | Agent 可整理已说明的目标和步序。动作缺项可以先准备模型，待明确设备、关节或工艺条件后再验证 |
| 验收要求 | 测试范围、通过条件、允许偏差、响应超时、停止或回位准则，以及碰撞体和允许接触规则。涉及动力学时提供质量、惯量和载荷。已有实测报告应可追溯到对应的 AML 与编译模型 | 可按已有目标提草案，验收范围、容差和超时由资料或用户确认。正式结果由执行后的证据判定，工位位置试验与整场景验收分别记录 |

带关联资源的 AML 或 DAE 可使用“选择资源目录”，保留入口文件和依赖的相对路径。已有 ZIP 源包时，可先解压再选择目录。如果文件已在后端主机上，可展开“填写服务端文件路径”。通过该方式提交 AML 或 DAE 时，后续从源目录读取引用资源。

可识别为下一步输入的资料包括 STEP、DAE 或 AML 入口、符合格式的 `joints` 关节 JSON、`io_list` IO JSON，以及表单里的工艺文字或 UTF-8 编码的 `.txt`／`.md` 工艺说明。PDF、Word 文档、图纸、CSV、Excel 表格和 STL 等资料可原样登记供核对。每批最多 512 份附件，总大小不超过 1 GiB，单份不超过 256 MiB。STEP 预览入口可带入不超过 64 MiB 的 STEP 文件。

在结果中选择对应的 STEP 预览、DAE 装配或 AML 装配，点击“带入所选入口”。单份 DAE 打开单设备 RobotCell 表单。多份 DAE 或已有 AML 打开工位表单，至少填写本次布局或工艺目标。STEP 带入后仍需选择原模型的向上轴，再点击“读取 STEP 并预览”。模型生成与 PLC 验证仍由后续流程发起。

整目录内同时有多份 DAE 时，只勾选代表整台设备的入口文件。子连杆和外观网格继续通过源文件中的相对引用加载。逐个指定的独立 DAE 默认勾选，可在带入前调整。含 AML 的源包优先显示 AML 入口。

同批只有一份 STEP 时，每类唯一且格式兼容的关节表和 IO 表可分别带入 DAE 草案和之后的 AML 审查。若有多份候选，按提示在对应阶段选择。表单里填写的工艺文字优先带入，留空时使用批次中第一份可读的 `.txt`／`.md` 工艺说明。

从 STEP 生成标准 AML 时依次确认两份产物。关键参数应能追溯到源文件声明、从结构读出的数据或人工确认。仿真草案也保留各项假设的依据。

1. **DAE 阶段核对模型。** 在三维预览上核对初始姿态、关节轴心和方向、父子连杆及零件随动，再确认当前 DAE。资料不足时可先核对候选，再补录缺少的运动关系。
2. **AML 阶段核对装配与信号。** 根据已核对的 DAE 或原 AML，检查设备和安装关系、覆盖关节，以及点表中的地址、方向、比例和给定／反馈配对。确认后由固定程序生成标准 AML 并回读与 MuJoCo 的关节绑定。工艺验证随后按当前装配和确认过的需求执行。

直接使用带运动学的 DAE 或已有 AML 时，工位装配读取其已有关系，在检查结果中核对来源、装配和 IO。具备源资料的内容可直接进入对应流程。

## 工位装配与工艺验证

在“设备场景生成”中点击“新建场景”，使用“工位装配与工艺验证”。可按下表输入已带运动学的 DAE 或已有 AML。STEP 装配体的准备方式见本节下方。

| 设备来源 | 输入 |
|---|---|
| 独立 COLLADA DAE 模型 | 至少两份不同的 `.dae` 完整路径，每行一份。保留各设备引用的相对资源目录。参与位置运动的设备须提供连杆和几何，以及可唯一绑定的转动或直线关节、轴向、限位和初始位置。位置测试 IO 根据源关节生成。 |
| 已有 AML 资源包 | 后端主机可读取的 `.aml` 完整路径，以及所引用的 DAE、CAEX 2.15 XSD 等资源。装配使用源 AML 的位姿与安装关系。可选传入仅含 `io_list` 的人工 IO JSON。如果 AML 已内嵌 IO，人工表必须与其一致。如果两者均省略，从可确认的源关节生成隔离测试 IO。 |

1. 在“工位布局与工艺要求”写明工艺目的、期望布局及动作顺序。关节运动可填写关节、绝对角度或相对转角。末端工艺可填写接触对象、确认后的动作，以及沿工位坐标系的位移与方向。
2. DAE 模式下可勾选“布局方案经我确认后再装配”。需要同时运行运动时，勾选“工位审查通过后，在专用 OpenPLC 测试环境运行明确的运动要求”。
3. 点击“审查工位布局”。DAE 模式下，Agent 根据源包围盒和需求提出位姿，界面将其标为“仿真假设”，默认直接用于隔离装配。若已勾选布局确认，在“查看工位布局审查”核对位姿和依据，再点击“确认当前布局并装配”。已有 AML 模式采用源文件中的安装声明。
4. 固定程序校验布局和标准 AML，装配 MuJoCo 并核对关节绑定。随后 Agent 复核装配事实、IO 和工艺范围。选择运行运动后，只有装配和审查通过、动作明确且专用 OPC UA 环境已配置，才继续生成 PLCopen、部署和验证。缺少明确动作或环境配置时，界面保留装配结果并说明后续条件。
5. 完成后可在三维画面查看运动回放、PLCopen XML 和“OPC UA 信号与实收反馈”。“下载产物”提供工位源模型清单、布局方案、装配证据、审查记录、标准 AML、IO 清单、AML 装配源包和 MuJoCo 模型包。将源包解压后，以 `source/standard.aml` 及同目录下的依赖重新导入。

公开 RobotCell 可以直接提交原始 `AmlDocument.aml` 和工艺文本。工位审查显示末端随动、停放件和缺少安装坐标的部件。自动补齐和核对范围详见《AML 资源导入与装配》§3。

通过普通资源导入打开带 IO 的 AML 时，任务先完成装配。进入“OPC UA 工艺运动验证”，填写本次动作并提交，即可验证已绑定的模型。带有已核实末端框架的工位可以直接填写法兰接触和末端直线移动。由 DAE 生成的工位经源包重导后，程序可由原组件 ID 和 DAE 文件摘要恢复输入编号。要在装配后自动接续运动，使用“工位装配与工艺验证”，在提交装配前勾选专用 OpenPLC 运动选项。

隔离测试覆盖已绑定转动轴和直线轴的位置给定与反馈，以及有源末端框架的法兰几何接触和直线平移。现场安装、接触力和生产节拍需要工程数据及专项验证。工位的位置闭环结果与整场景验收状态分别记录。

工位已装配且 IO 绑定通过后，工艺待澄清或被阻断时仍保留“OPC UA 运动验证”。可在面板补充工艺并点击“重新审查工艺”，继续使用相同装配。此前选择自动运动的工位会在工艺复核通过后接续验证。布局待人工确认的工位先走布局确认。指定接触的动臂、静臂以及平移方向和距离即可提交受支持的法兰工艺，固定程序用末端框架求位姿和轨迹，再核对到位反馈。

### 从 STEP 装配体准备工位

STEP 入口使用 OCCT，需在工作台的 Python 环境安装 `python -m pip install -r requirements-step.txt`。在“工位装配与工艺验证”选择“STEP 装配体”，填入后端可读取的 `.step` 或 `.stp` 路径并选择原模型的向上轴。首版支持一个自包含的装配体，以及从同一基座出发的转动关节树。

| 阶段 | 资料齐备时提交 | 缺项的处理 |
|---|---|---|
| STEP → DAE | 含零件和初始装配位姿的 STEP、原坐标系的向上轴、关节资料 JSON。关节资料可依据 CAD 配合、运动学图纸或设备手册填写 | 程序提取零件和圆柱轴线候选。Agent 可按用户确认的依据整理草案。轴的限位、零位或随动关系证据不足时，在 DAE 阶段补录并复核 |
| DAE → AML | 确认后的 DAE、设备对应关系、安装依据和 `io_list`。单个 STEP 工位沿用其装配基准 | 核对当前 DAE 与 IO 配对。没有人工地址表时可分配明确标记的仿真测试地址 |
| AML → 仿真工艺 | 带 IO 的 AML 资源包、工艺目的、设备与动作引用、动作顺序及判定条件 | Agent 审查字段和目标。工艺缺项在装配后反馈。实际焊接的焊点、工具标定、焊接参数、夹具和联锁信号需单独提供 |

1. **核对 STEP 预览。** 程序按零件实例保留 CAD 导出位姿，统一为 Z 向上的工作坐标。相同半径且同轴的圆柱面提供轴线候选。零件是否随轴运动、轴的正方向和限位由用户核对。
2. **准备并确认 DAE。** 选择父子连杆并指定固定随动零件。核对轴线、限位、STEP 姿态角和所需初始角。把 STEP 姿态角和初始角都设为零，就把导出姿态作为仿真相对零位。两者的差值用于预览初始姿态偏移。可导入含 `joints` 的关节资料 JSON，也可通过“给 Agent 反馈”提出修改。采用建议后点击“更新 DAE 预览”，检查关联零件和实际关节轴，再点击“确认当前 DAE”。
3. **确认 AML 和 IO。** 界面汇总设备、关节和 IO 数量，并可展开信号详情。默认分配隔离测试 IO。使用人工 `io_list` JSON 时，给定和反馈可用 `"joint": "J1"` 对应本次 DAE 中的关节。工作台解析当前设备与源关节 ID，核对给定和反馈配对、方向、单位、地址及冲突。点击“确认并生成标准 AML”后重新装配和回读。
4. **从标准 AML 运行。** 可选填运动要求并勾选在专用 OpenPLC 验收。运行后可查看 OPC UA 实收反馈、PLCopen XML 和实测轨迹。从“下载产物”取得 DAE 和带依赖的源包。重新导入以包内 `source/standard.aml` 为入口。

**只启用部分关节时怎样核对随动。** 以本项目的 `机械臂1.STEP`（Y 向上）为例，若本次只启用 J1、J2，J1 转动时，大臂、小臂和腕部应随转台一起转，底盖和基座保持原位。单独转 J2 时，大臂和它承载的下游零件应随动，转台壳体保持原位。工作台使用同一 STEP 已核对的安装关系补齐随动归属。新型号或装配关系有分歧时，在 DAE 审查中核对父子连杆、下游零件和留在基座上的零件。可先选择机械臂，在三维视图的“关节位置”中只勾选一个轴，输入限位内的小角度，点击“执行所选关节”，观察后点击“恢复初始姿态”。

关节资料 JSON 的单条记录包含 `name`、`parent`、`child`、`followers`、`origin_mm`、`axis`、`lower_deg`、`upper_deg`、`reference_deg`、`initial_deg`。父子和随动零件用预览中的零件 ID。轴心和轴向以转换后的 Z 向上 STEP 装配坐标填写。生成的 AML 记录 STEP 摘要、已确认的隔离仿真运动学和本次 IO 来源。

首版复现用 `机械臂1.STEP`，原模型选择 **Y 向上**，导入本地实测的 `机械臂1-J1-关节资料.json`。其中 J1 以 STEP 姿态为仿真零位，限位设为 ±15°。保留默认隔离测试 IO，填写以下工艺并开启专用 OpenPLC 验收。验收记录中的 71 个反馈序号来自 PLC 实收值，J1 峰值为 5°，最后回到 0°。

> 让机械臂1的 J1 从当前初始角度正向转动 5 度，到位后停留 0.4 秒，再回到初始角度 0 度。

### 复现 RobotCell 送料与工件交接

使用已批准的替代工件和演示布局。固定程序从原 AML 装配中读取实际导轨、连杆、安装关系和 COLLADA 工件参考系，按可达性校准料位、定位夹具和取件机械臂的演示位置。演示 AML 记录夹持位置、工件尺寸和参考系。直线轴使用 `MmPerCount`，转动轴使用 `DegPerCount`。

```powershell
python -m src.agent.scene_agent.robotcell_transfer_layout `
  --aml AML_RobotCell_en_public/AML_RobotCell_en/AMLDOCUMENT.aml `
  --out workspace/robotcell-transfer-demo `
  --rail-travel-mm 600 --take-away-mm 200
```

若已有从同一源 AML 编译并通过结构检查的场景目录，可加 `--source-scene` 复用其装配结果。新建工位时选择「已有 AML」，提交生成的 `package/RobotCellTransferDemo.aml`，填写工艺文本并开启「专用 OpenPLC 测试环境」选项。

> 验证同一件仿真替代工件从 ST010 料位送到 ST030 夹具，再由取件机械臂带走。010RB_100 到达料位，010GRF141 夹持到位后沿 010GES191 送料 600 mm。030GST100 夹紧后上料抓具松开并退出。030RB_300 到位，030GRF341 抓稳后夹具松开，取件臂带工件抬高约 200 mm。PLC 根据实际位姿和夹持轴反馈放行。

内置 Agent 审查工艺并提交交接步序，固定程序校验限位和量化后的换步条件，生成 PLCopen。MuJoCo 在交接时保留工件世界位姿，随后按持有方的实际位姿推进。OPC UA 传递位置和步骤就绪反馈。运动监视显示工件持有方、实测坐标、反馈序号，并保存回放和 PLCopen 程序。夹持判定使用演示轴位置和几何公差。

### 复现 ST030 三角形末端交接

输入下一节的三份 DAE，按文件提交顺序为机械臂 1、2、3 编号。在“工位布局与工艺要求”粘贴以下内容，然后勾选专用 OpenPLC 运动验证。

> 工艺目的。验证 PLC 通过 OPC UA 控制三台机械臂进行末端接触交接，收到当前动作的实际到位反馈后才执行下一步。
>
> 工位布局。按输入顺序编号为机械臂 1、2、3，三个底座在同一水平面上呈三角形布置。
>
> 动作顺序。先让机械臂 1 的末端触碰机械臂 2 的静止末端。然后机械臂 1 保持原位，机械臂 2 的末端运动到机械臂 3 的静止末端。第二次接触确认后，机械臂 1、2 保持原位，机械臂 3 的末端沿工位 Z 轴竖直向上 100 mm。

ST030 的同源 DAE 可采用已验证的 1.8 m 等边三角形布局。AML 引用各 DAE 的 `FrameOfInterest_ToolMountPoint`，MuJoCo 将它绑定为对应末端站点。固定程序依据原有关节限位求逆解，检查两台机械臂之间的 CAD 网格，并为机械臂 2 搜索绕行路径。接触使用法兰几何，位置控制链通过 OPC UA 传输关节目标与实收位置。两次法兰接触、最后一次直线到位分别通过几何反馈放行 PLC 步序。

打开“OPC UA 运动监视”可查看三条实测确认、回放轨迹与 PLCopen 下载。“产物与记录”保留 `cartesian_plan.json` 和完整运行报告。工艺 AML、模型、PLCopen 及验收汇总位于 `workspace/gc-robotcell-20261130/cartesian/`。

专用 OpenPLC v3 确认 325 个反馈采样，结束后全部使能清零。第三台末端 Z 向实测上升 99.99 mm，平移过程最大横向偏差 0.38 mm。工作台任务为 `829d6f594eae49c9ba93e3a46dfdc62a`。

当前 PLC 每个工艺动作使用一个计时器，按分段三次曲线连续下发关节目标。固定程序在关节计数分辨率下验算速度、限位、跨设备干涉与末端直线公差，再把曲线编译进 PLCopen。中间路点直接通过，两次接触和最终抬升依旧由几何反馈确认。回放记录每次模型交换的运动链位姿，浏览器按原装配关系恢复网格位姿。

同一输入的连续轨迹复验确认了 365 个 PLC 实收采样，三台设备结束时清使能。16 个路点中，13 个中间路点带速度通过，回放保留 402 帧。第三台末端 Z 向上升 99.99 mm，最大横向偏差 0.32 mm。工作台任务为 `31bbbb1868a34b92be4620a9d0f3f6a6`，轨迹、PLCopen 和验收报告位于 `workspace/gc-robotcell-20261130/cartesian/smooth/`。

### 复现 ST030 三台机械臂往返

选择“独立 COLLADA DAE 模型”，依次填入下列三份完整路径。仓库位于其他位置时，替换路径前缀。

```text
D:/001xmz/AML_RobotCell_en_public/AML_RobotCell_en/dae_lib/KR240R2700prime_2_Product.dae
D:/001xmz/AML_RobotCell_en_public/AML_RobotCell_en/dae_lib/KR240R2700prime_3_Product.dae
D:/001xmz/AML_RobotCell_en_public/AML_RobotCell_en/dae_lib/KR240R2700prime_4_Product.dae
```

将下面一段粘贴到“工位布局与工艺要求”。专用 OPC UA 环境就绪后勾选运行运动验证，保持布局确认选项未勾选，点击“审查工位布局”。运行时配置见下文 [OpenPLC v3 与 MuJoCo 的 OPC UA 位置闭环](#openplc-v3-与-mujoco-的-opc-ua-位置闭环)。

> 建立 ST030 机械臂验证工位。按提交顺序将三台设备沿 X 轴布置在同一水平基面，根据 DAE 包围盒确定合适的间距，三台设备固定在各自基座上，位置和朝向可由 Agent 提案。工艺验证要求执行一次双步联合运动。第一步让 KR240R2700prime_2 的 J1 正向转 6 度、KR240R2700prime_3 的 J1 正向转 5 度、KR240R2700prime_4 的 J1 正向转 4 度，三个轴同步在 1.2 秒内到位，停留 0.3 秒。第二步让三个关节在 1.2 秒内返回各自启动位置。其余关节保持原位。

2026-11-30 在 `http://127.0.0.1:8779` 的工作台实测。Agent 提案将三台设备沿 X 轴布置于 0、3.0、6.2 m。固定程序装配 18 个关节，标准 AML 含 42 个 IO 点和 36 条位置绑定。装配后审查通过，专用 OpenPLC v3 经 OPC UA 驱动三个 J1 分别正转 6°、5°、4°后回到初始位置，其余关节保持。PLC 实收值与对应反馈序号的 MuJoCo 发值一致，共确认 57 个反馈序号，结束时全部使能清零。报告保留 14 帧回放。

任务 ID 为 `3e7202186d5c4c6c9df5ed02a61b1dae`，运行 ID 为 `915a98c217b146e9b8d5f5d674a1989c`。实测输入、汇总、源包和模型包保存在 `workspace/gc-robotcell-20261130/`，文件分别为 `ST030-input.json`、`ST030-acceptance.json`、`ST030-source.zip`、`ST030-model.zip`。

### 工作台 API

- `POST /api/device-scene/prepare-station` 接收 `dae_paths` 或 `aml_path`（二选一）和 `request`。`run_motion` 与 `require_layout_approval` 默认均为 `false`。AML 模式可传 `mapping` 对象，或传 `io` 的 `name` 与 `text` 字段提交同一 JSON。
- `GET /api/device-scene/state?task=<任务ID>` 返回 `station_setup`，包括 `review`、`layout` 和 `layout_sha256`。等待人工确认的布局通过 `POST /api/device-scene/confirm-station-layout` 提交 `task`、当前 `revision`、`layout_sha256` 和 `confirmed: true`，服务使用同一任务中已保存的布局和资源快照。
- POST 请求使用 `application/json`，并将 `GET /api/config` 返回的 `token` 放入 `X-Agent-Token` 请求头。`ST030-input.json` 可直接作为准备请求体。

## 从带 IO 的 AML 装配和测试

RobotCell 专用入口接收 GC 资源包中的原始 AML、人工 `io_list` 和自然语言工艺需求。入口核对人工地址、目标与反馈配对，以及实际 AML 组件引用的 DAE 源关节。Agent 根据这些事实审查需求需要的信号。只有审查通过才在任务内生成带 IO 的 AML。IO 写为 CAEX `ExternalInterface`，归属于实际设备，文件通过 CAEX 2.15 XSD 和逐点回读校验。目标和反馈的方向均以 PLC 为准。原始 AML、原始 IO 表和审查结果留在任务目录。

```powershell
python -m src.agent.scene_agent prepare-robotcell --aml <原始包/AmlDocument.aml> --io <人工IO.json> --request-file <工艺需求.txt> --out <新任务目录>
python -m src.agent.scene_agent.robotcell_io test-offline --aml <新任务目录/package_input/standard.aml> --scene-dir <新任务目录/imported_scene> --out <新证据目录>
```

原始包需要提供 AML 引用的 DAE 和 XSD。可通过 `--aliases` 明确指定资源路径修正，公开 RobotCell 的行为文件名修正见《AML 资源导入与装配》。任务同时保存便于查看的 `standard.aml` 副本，带资源的版本位于 `imported_scene/source/`。

已有带 IO 的 AML 时，在设备导入中选择“从 AML 资源包导入组件”，填写后端可读的 AML 完整路径，并保留其资源相对目录。也可用 `python -m src.agent.scene_agent import-package --aml <带资源的AML完整路径> --out <新模型目录>`，需要修正资源名称时加 `--aliases`。导入器直接读取已嵌入的 IO，省去原始输入审查步骤。浏览器上传单个 `.aml` 时只会传入该文件，关联资源要通过完整路径读取。缺资源的任务会结束为待补资源，保留检查报告。

GC 装配器按 DAE 关节层次、局部变换和 AML 安装连接生成 MuJoCo 场景。编译模型保存由 AML 派生的 IO，`robotcell_io_bindings.json` 记录组件、DAE、源关节、编译关节和 `jnt_qposadr`。GC 适配器在运行时回读同一份 AML，核对场景和绑定摘要。从 PLC 读取位置指令后，适配器更新模型的实际 `qpos`，并把读到的关节位置编码后写回 PLC。通讯配置与运动速度可以用原有 `--adapter` 和 `--motion` 参数独立配置。

显式使用 `test` 并给出专用 `--web-url`、`--host`、`--port` 才会尝试真实 OpenPLC 编译、部署和双向 IO 验证。`test-offline` 用扫描替身检查相同的适配路径，其报告与真实 OpenPLC 验收独立。两者都只验证目标机械臂的位置 IO，整站行为、接触和碰撞仍由场景报告说明。

直接导入的恢复任务已在本机独立 OpenPLC v3 实例完成六轴测试，使用 Web `http://127.0.0.1:18081` 和 Modbus `127.0.0.1:11502`。真实编译、程序身份和 14 个 Modbus 周期通过，结束后读回 `%QW106=0`。定位具体任务和结果可查看 `workspace/gc-robotcell-20261124/reimport-live-verification.json`。

## 使用已有资源准备位置 IO

原始 AML 可以省略人工 IO。准备入口读取已绑定 DAE 的组件、连杆、轴向、限位和显式初态，并为选定的单个设备生成隔离测试地址。支持在命令中提供完整组件名，或用 `--component-id` 和可重复的 `--joint-id` 指定范围。短名称同时对应多个设备时返回候选列表。例如公开 RobotCell 中 `010RB_100` 可指向机械臂或控制柜，须确认实际组件。

没有 AML 时，可以提供一份带运动学的 COLLADA DAE 和它引用的文件。入口按源坐标构建最小 CAEX 2.15 设备描述，并随任务保存所用 DAE 和自带 XSD。提供人工 IO 时保留原变量、地址和相对绑定路径。省略时生成位置给定、实际位置、使能和反馈序号。外观网格、缺少关节轴向或初态的 DAE、未定义的跨设备安装位置需要补充资料。

```powershell
python -m src.agent.scene_agent prepare-robotcell --aml <原始包/AmlDocument.aml> --component-id <组件ID> --out <新任务目录>
python -m src.agent.scene_agent prepare-robotcell --model <运动学模型.dae> --io <人工IO.json> --out <新任务目录>
python -m src.agent.scene_agent prepare-robotcell --model <运动学模型.dae> --out <新任务目录>
```

省略工艺文本时使用已声明关节的隔离位置 IO 检验。审查通过后生成标准 AML，并由现有 GC 装配器编译。任务的 `robotcell_authoring.json` 保存输入来源、资源摘要和实际采用的需求，自动生成映射另存为 `robotcell.io.generated.json`。生成地址的用途限于隔离测试，沿用现场地址时需提供人工 IO。

以公开样本实测三种准备方式。带运动学的 `KR240R2700prime_Product.dae` 可沿用原 14 条人工 IO，也可单独生成标准 AML 和测试 IO。原始 RobotCell AML 指定机械臂组件 ID 后也可生成测试 IO。三种输入均通过真实 Agent 审查、CAEX 2.15 XSD 校验并绑定到 MuJoCo 的六个关节。DAE 加人工 IO 的输出通过扫描替身的 14 个双向位置周期。未声明的辅助运动关系继续列为待补项。证据位于 `workspace/gc-robotcell-20261124/` 下的 `authoring-model-io/`、`authoring-model-only/` 和 `authoring-raw-no-io/`。

只有 DAE 时，打开“新建场景”，展开“从原始 AML 或 DAE 装配 RobotCell”，选择“独立 COLLADA DAE 关节模型”。填写后端可读取的 DAE 完整路径，保留相对资源依赖。人工 IO 留空时使用测试地址。点击“审查输入并装配 RobotCell”。装配后从“下载产物”取得标准 AML、IO 清单、带已解析依赖的装配源包或带网格的 MuJoCo 模型包。

## OpenPLC v3 与 MuJoCo 的 OPC UA 位置闭环

工作台的“OPC UA 运动验证”从当前装配对应的标准 AML 读取变量名、地址、PLC 方向、类型和实际关节。Agent 把工艺文本转换为受限的关节计划，PLCGenerator 生成 PLCopen XML 并执行静态及 IO 一致性检查。通过当前模型绑定检查后，在专用 OpenPLC v3 上使用 matiec 编译和部署。支持指定关节绝对或相对位置、同一步多轴运动、到位停留、顺序动作和有限重复。

模型侧是 OPC UA Server。`urn:308sjk:robotcell:io:1` 下的 `io/<AML 信号名>` 节点用 OPC UA Int16 对应 AML `INT`。变量属性记录 AML 地址、数据类型、方向、角色和源关节。OpenPLC v3 由原生硬件层作为 OPC UA Client，在扫描前读取实际位置和反馈序号，扫描后写目标位置、使能及 PLC 核对数据。PLC 程序用位置反馈决定何时进入下一步，MuJoCo 仅按 PLC 目标更新已绑定 `qpos`，并核对 PLC 回显的位置。通信验收在回环地址使用单独编译的运行时，构建说明位于 `runtime/openplc_v3_opcua/`。

关节工艺的整站映射超过 256 点时，运行时使用工艺文本明确指定的设备点位。适配器仍在完整 MuJoCo 场景中核对各轴位置。未接入的关节坐标保持初值，其 AML 地址也为原设备保留。报告记录整站的 AML 绑定设备、本次接入的设备及原生映射点数。

在专用测试运行时就绪后，工作台从 `ROBOTCELL_OPCUA_WEB_URL` 与 `ROBOTCELL_OPCUA_RUNTIME_MANIFEST` 获取连接。模型服务默认监听 `opc.tcp://127.0.0.1:14840/robotcell`，可设 `ROBOTCELL_OPCUA_ENDPOINT` 覆盖。界面提供计划、PLCopen XML、节点映射、编译部署和验证报告。命令行也支持 `--generate-only` 单独产出静态校验后的 PLCopen XML。

```powershell
python -m src.agent.scene_agent.robotcell_opcua_run --aml <标准AML> --scene-dir <装配目录> --request '<明确设备、关节、动作>' --out <证据目录> --runtime-web http://127.0.0.1:18082 --manifest <专用运行时/robotcell_opcua.conf>
```

2026-11-25 从工作台实测，完整 RobotCell 的 010RB_100 在 PLC 程序控制下完成双轴往返。J1 从 17.58° 到 35.58°，J2 从 −134.38° 到 −124.38°，到位停留 0.5 秒后两轴返回起始位置。报告记录 134 个 MuJoCo 位置样本和 125 个经 PLC 核对的反馈序号，未绑定关节保持，结束后 PLC 回显使能归零。工作台报告索引为 `workspace/gc-robotcell-20261124/opcua-workbench-verification.json`，原生客户端 TCP 连接证据为 `opcua_native/runtime_socket_proof.txt`。

提交 OPC UA 运动验证后，工作台收起检查窗口并回到三维监视。监视区提供实测轨迹回放、生成的 PLCopen 源码和下载。OPC UA 反馈表按 PLC 回显的反馈序号比较 MuJoCo 发值和 PLC 实收值，当前角度另列。检查项可以通过“在场景中定位”查看绑定网格，无网格的结构节点则定位组件树。

在“检查结果 → 装配与核查明细”可以看到当前工位通过的 OPC UA 位置验收。点击“查看 OPC UA 实测”返回三维监视。黄色的“整场景验收缺项”可展开查看所需资料，其完成状态由整场景测试报告判定。组件用途和缺几何的处理入口在“组件资源补全”。

整站运动期间，监视器仅刷新当前批次的进度、已有产物和新姿态。运行报告记录有效 PLC 扫描批次之间的时间。如果连接超时，PLC 的通信保护清除使能，MuJoCo 保持最后位置。此时结果显示通信中断，需重新发起验证。

## 历史 Modbus 位置 IO 试验

对象是 `ST010/010RB_100/010RB_100_KR240R2700prime_`，组件 ID 为
`AF138E59-0000-17AC-556E-B124000031B5`。使用当前资源导入生成的 MuJoCo 场景。
原始 AML 尚未定义这些通道，本次地址是独立测试配置，不写回 AML，也不改变四份冻结契约。

2026-11-17 按参考场景移除 ST020 的多余机械臂、020GES191 导轨、随臂夹爪和独立控制柜，清理空置 ST020。
PLC 变量名、寄存器地址和编码保持，映射迁移到 010 机械臂；初始位置及限位以 MuJoCo 模型为准。历史验收条目中的
020 机械臂及旧 qpos 索引只记录迁移前结果。

唯一 IO 源文件是 `examples/robotcell/010RB_100.io.json` 中的 `io_list`。
适配器位于 `src/agent/scene_agent/robotcell_io.py`，PLCopen XML 由同一配置生成。
本阶段验证位置量通信；适配器采用有限速度位置跟随和 MuJoCo 正向运动学，未执行力矩控制、碰撞或动力学验收。

## 配置职责

| 文件 | 内容 |
|---|---|
| `examples/robotcell/010RB_100.io.json` | 仅 `io_list`：PLC 变量名称、类型、地址、方向、用途、角度换算、设备 ID 及源关节标识 |
| `examples/robotcell/010RB_100.adapter.json` | 更新频率、指令超时、仿真场景路径、PLC Runtime 连接 |
| `examples/robotcell/010RB_100.motion.json` | 该模型的位置运动速度上限；实际关节限位及初始姿态仍来自编译后的 MuJoCo 模型 |

IO 文件不再含 format、顶层设备对象、嵌套 binding、初值、限位及适配器/模型设置。
每条 PLC 变量直接携带 `component_id`；角度变量同时携带 `source_file`、`source_id` 和 `deg_per_count`。
当前适配器实例处理同一设备的六轴，所有变量的设备 ID 必须一致。

```json
{
  "io_list": [
    {
      "name": "rb100_j1_target",
      "role": "target",
      "dir": "output",
      "type": "INT",
      "address": "%QW100",
      "deg_per_count": 0.02,
      "component_id": "AF138E59-0000-17AC-556E-B124000031B5",
      "source_file": "dae_lib/KR240R2700prime_Product.dae",
      "source_id": "KR240R2700prime_010RB_100_KR240R2700prime__Joint_1"
    }
  ]
}
```

此片段展示一条变量；实际文件保留六对目标/实际位置、使能和反馈序号共 14 条映射。
使能/序号的协议范围由各自用途确定，角度的 INT16 编码范围由类型确定；机械限位不复制到 IO 文件。
适配器解析 `model.jnt_range` 后换算可用整数范围，超限命令整组拒绝；无法覆盖模型行程的编码也拒绝。
测试程序启动值为禁用状态的零值，控制前先由模型实际 qpos 下发当前姿态，再启用运动，不把零值当作机械初态。

## 通道与数值

方向以 PLC 为基准；所有地址都是 OpenPLC 的 holding register，Modbus 协议地址从 0 开始。
反馈使用可从外部注入的 `%QW` 区，`dir=input` 表示 PLC 消费该值，不代表 `%IW` 硬件区。

| 源关节 | PLC 目标变量 / 地址 | PLC 实际位置变量 / 地址 | 角度限位 |
|---|---|---|---|
| Joint_1 | rb100_j1_target / %QW100 | rb100_j1_actual / %QW110 | −185～185° |
| Joint_2 | rb100_j2_target / %QW101 | rb100_j2_actual / %QW111 | −140～−5° |
| Joint_3 | rb100_j3_target / %QW102 | rb100_j3_actual / %QW112 | −120～155° |
| Joint_4 | rb100_j4_target / %QW103 | rb100_j4_actual / %QW113 | −350～350° |
| Joint_5 | rb100_j5_target / %QW104 | rb100_j5_actual / %QW114 | −122.5～122.5° |
| Joint_6 | rb100_j6_target / %QW105 | rb100_j6_actual / %QW115 | −350～350° |

另有 `rb100_enable / %QW106`（PLC 输出，0 保持、1 跟随）和
`rb100_feedback_seq / %QW116`（仿真输入，反馈发布序号）。

角度通道为有符号 `INT16`，`角度[deg] = 寄存器有符号值 × 0.02`，
`qpos[rad] = 角度 × π / 180`。例如 90° 对应 4500，−90° 对应 −4500，
线上用 16 位补码传输。0.02° 分辨率可覆盖 ±350°；0.01° 的 INT16 无法覆盖。
反馈取实际 `data.qpos` 并量化，误差最多 0.01°，不直接回显目标值。
更新目标周期为 30 Hz，预览速度上限 30°/s；非实时 Modbus 通信可能使实际周期变长。

## 重建后的绑定

持久配置保存 `component_id + source_file + source_id`，不保存关节 ID、qpos 索引或内存地址。
启动时通过 `assembly_checks.json` 和 `body_mapping.json` 查找对应 body，
再从本次编译的 MuJoCo 模型读取 joint ID、`jnt_qposadr`、`jnt_dofadr` 和限位。
缺失、重复、组件不符、非受限旋转关节或编码范围无法覆盖模型行程均拒绝启动。
当前绑定已迁移到 `010RB_100` 的 `Joint_1`～`Joint_6`，来源为
`dae_lib/KR240R2700prime_Product.dae`。最新索引以实际重建解析结果
`workspace/2026-11-17-robotcell-010/resolved_bindings.json` 为准。
此次最终模型的六轴依次为 `jb2852/jb2855/jb2858/jb2861/jb2864/jb2867`，
`jnt_qposadr` 依次为 53～58；与旧机械臂曾使用的数值相同只是重排后的结果，绑定并未复用旧 body 或索引。

## PLC 测试协议

沿用 `plc_test.py` 的隔离测试程序。生成的 `plc_test_contract.json` 给出身份、
request/commit/ack、staging 和 observed 寄存器地址；不能手动猜测这些地址。
仅 PLC 变量映射、源关节标识和数值编码参与程序身份摘要。适配器逐周期核对 PLC 身份。
适配器连接/周期/超时和模型运动速度不参与 PLC 身份；改变这些设置无需重新生成 PLC 程序。

1. `TestDriver` 写 staging、最后提交 commit，等待 PLC 扫描确认 ack。
2. PLC 程序把 staging 复制到 `%QW100～106`，这些实际输出由 PLC 写入。
3. 适配器核对读取前后的 request/commit/ack 一致，再读取目标值，更新对应 qpos。
4. 适配器写 `%QW110～116`，PLC 扫描把输入复制到独立 observed 区。
5. 测试读取 observed，核对反馈值与发布序号，证明反馈经过 PLC 扫描。

适配器不写目标输出或 staging。控制端须在 2 秒内发布新的请求序号，即使目标不变也要续发。
身份不匹配、命令快照不一致、越限、Modbus 故障或超时会结束适配器循环，并保持当前 qpos。
该协议用于独立 IO 实验；正式 PLC 业务程序接入时应明确实现对应协议，不能直接用任意已有 PLC 程序替代。

## 运行

仓库根目录执行，依赖现有 Python、MuJoCo 和 pymodbus。默认 Runtime 为本机 VMware 中的独立测试实例：
Web `http://192.168.12.131:8081`，Modbus `192.168.12.131:1502`。
`scene_dir` 相对适配器设置文件所在目录解析；重建或换任务可传 `--scene-dir <imported_scene目录>`。
默认按 IO 文件同目录、同名前缀加载 `.adapter.json` 与 `.motion.json`；CLI `--adapter/--motion` 可指定其他设置文件。
CLI `--host/--port/--web-url` 可覆盖测试端点，不影响绑定身份。设置缺失或无效时 CLI 报错，前端禁用 PLC 控制，不回退到旧配置。

```powershell
# 解析实际完整模型并输出当前索引
python -m src.agent.scene_agent.robotcell_io inspect

# 同一 io_list 生成唯一 PLC 源码和测试协议地址表
python -m src.agent.scene_agent.robotcell_io export --out runs/robotcell_io_20261117/iter_003
python src/pipeline/xml2st.py runs/robotcell_io_20261117/iter_003/io_test.xml --check

# 上传至配置指定的测试 Runtime，真编译并启动；替换该实例当前程序
python -m src.agent.scene_agent.robotcell_io deploy --out runs/robotcell_io_20261117/iter_003

# 使用完整 MuJoCo 模型，发送目标、校验 PLC 输出与 PLC 读取的反馈
python -m src.agent.scene_agent.robotcell_io test
```

`deploy` 仅通过 XML 转换器获得 ST，不手写 ST；Runtime 须沿用项目已验证的编译配置
（旁路有语义缺陷的 st_optimizer，保留 matiec）。以前的独立测试容器已配置过该保护；
如果更换 Runtime，应先核对其编译环境。登录使用 OpenPLC 客户端现有默认账号，HTTP 禁用环境代理。

`test` 包含禁用保持、两组反向目标和返回量化初始位置，逐周期核对其他关节不变，最后清除使能。
`run --seconds 30` 只运行适配器，需要另一个控制端按协议持续提供命令。
运行结果在 `workspace/2026-11-17-robotcell-modbus/`，失败记录为 failed，不记为通过。

CLI 适配器独立加载模型文件，拥有自己的 `MjData`。前端通过
`src/agent/scene_agent/plc_preview.py` 将同一适配器接到当前页面的关节预览会话，
在 PLC 确认反馈后发布实际 qpos 和姿态，浏览器显示该状态。

## 前端手动测试

在组件树中选择 `010RB_100_KR240R2700prime_`，勾选要测试的关节、填写目标角度和运动时长，
点击“执行所选关节”右侧的“PLC控制”。目标经 TestDriver 提交给真实 OpenPLC，
适配器读取 PLC 输出、更新 MuJoCo，再把实际位置送回 PLC observed 区确认。
控制线程顺序执行驱动端与适配器，二者共用本次运动的一条 Modbus TCP 连接。
未勾选的关节保持原 qpos；六轴实际位置均反馈给 PLC。

按钮依据当前模型是否完整解析 IO 配置绑定启用；未绑定组件、结构父节点或混合选择显示灰色禁用，
后端同样拒绝这些 PLC 请求。地址读取适配器设置的 `runtime`，当前为 `192.168.12.131:1502`。
三个文件均参与前端预览缓存校验；修改后重新加载场景，模型重建时依据源标识重新解析实际索引。

PLC 运行期间禁用普通位置执行及复位，仍可点击“停止”。停止或结束清除 PLC 使能并保持最后确认的位置；
通信故障和未确认清零在现有错误区域显示。切换组件停止旧会话，页面超过 5 秒未轮询也会停止；
同一 Runtime 同时只允许一个浏览器预览会话控制。预览速度上限仍为 30°/s，运动时长不足时自动延长。
这些操作不写回源模型文件，仍属于位置 IO 测试。

## 验证状态（2026-11-17）

- 前端接入后的最终全量回归：1047 项通过（283.97 秒），日志 `workspace/2026-11-17-plc-control/pytest-final.log`。
- 前端接入真实 OpenPLC：40 项相关测试及 Chrome 16 项检查通过。关节53由约72.471°到75.480°，34个不同位置帧，qpos/画面/PLC observed反馈一致；未勾选关节保持，停止清使能、PLC恢复初态、未绑定组件禁用及HTTP拒绝均通过。10份源任务/模型记录摘要保持，独立Runtime最终RUNNING、enable=0。证据 `workspace/2026-11-17-plc-control/acceptance.json` 和 `browser-report.json`。
- 全量回归 1036 项通过；随后新增 TCP 用例，最终专项 16 项通过。覆盖索引重建重绑、重复/错误绑定、越限、补码、反馈读取、超时保持、错误 PLC 身份，以及真实 localhost Modbus TCP 收发；TCP 服务端使用明确标记的扫描替身。
- 完整 RobotCell：84 关节、4330 body、1828 geom；实际模型绑定和双向数据路径离线检查通过，非绑定 qpos 保持。同一完整模型的真实 localhost TCP 收发也通过。证据为 `actual_model_offline_report.json` 和 `actual_model_tcp_report.json`，后者明确标注 `MODBUS_TCP_SCAN_SUBSTITUTE_NOT_OPENPLC`。
- 真实 OpenPLC：网络恢复后联调通过。使用独立容器 `openplc-io-test-20261103`（8081/1502），核对编译保护后上传本配置生成的 XML 转换产物，真实 matiec 编译成功，Runtime 为 RUNNING。六轴两组反向目标和返回量化初始位置全部通过，14 个通信周期的实际输出、MuJoCo qpos、PLC observed 反馈一致；禁用保持及其他关节不变检查通过。最终使能 `%QW106=0`。
- 证据：`workspace/2026-11-17-robotcell-modbus/live/acceptance.json`、`live/test_report.json`；编译/部署记录在 `runs/robotcell_io_20261117/iter_002/compilation.log` 和 `deployment.json`。16 项专项复测通过。本轮无实现代码修改，沿用此前全量回归结果。
- 原 8080/502 实例仍为 STOPPED，活动程序及源码摘要保持；原始 AML/导入模型未修改，场景未冻结。此前网络阻断记录保留在 runtime_status.json 的 previous_probe 中。

### 010 机械臂迁移验收（2026-11-17）

- 最终源 AML 为整组删除 ST020，299 组件、4 台机械臂，重建模型含 3602 bodies、1543 geoms、69 joints。
- `runs/robotcell_io_20261117/iter_002/io_test.xml` 静态检查和专用 Runtime matiec 真编译通过，程序 `629766.st`，身份 `a7d6e9a78a7d48632c0e4f54296c14e2bd9bcc73c2feff62a0db9a5e9a0982e5`。
- 真实 Modbus 六轴双向验收通过：14 周期覆盖禁用保持、两组反向目标和初态恢复；其他 qpos 不变，PLC observed 与实际反馈一致，结束使能为 0。证据 `workspace/2026-11-17-robotcell-010/acceptance.json`。
- 全量 1050 项通过（280.84 秒），最终配置专项 40 项通过。
- 实际Chrome20项检查通过：020机械臂/导轨/控制柜消失、原始网格保持、010 PLC按钮启用、实际运动与PLC observed反馈一致、停止保持/清使能、恢复初态、未绑定组件按钮及HTTP均拒绝；无JS异常。截图与报告见同目录full-scene.png、plc-controlled.png、browser-report.json。

### 配置职责拆分验收（2026-11-17）

IO仅映射列表，adapter与motion设置分开，模型初态/限位动态读取。全量1060项（268.79秒）、专项50项、真实Chrome20项通过；iter_003 XML静态及matiec通过，程序929194.st，六轴真实双向14周期通过，最终Runtime RUNNING、enable=0。源AML/模型摘要保持。证据workspace/2026-11-17-io-separation。

2026-11-17 后续更新：用户明确要求更新服务后，8765已重启为PID27636，读取拆分后的三份配置。旧进程仍检查顶层component_id，导致新IO列表被判定未绑定；Python服务不自动重载模块，必须重启。8765实际Chrome20项通过，PLC目标→MuJoCo→PLC反馈、停止清使能及恢复均通过，最终enable=0；证据workspace/2026-11-17-service-update。8766为先前验证服务，日常入口使用8765。


### Agent 控制台（2026-11-18）

原局部修改入口改为“agent控制”，按钮为“下发命令”；移除原位置修改按钮及示例描述。用户必须在命令中明确设备，后端锁定唯一的可动组件，前端自动选中；结构父节点、名称歧义和未检验设备不执行。错误/澄清复用现有错误区域，未新增常驻说明。

- IO 检验：`robotcell_io test` 的实际双向验收成功后写相邻 `.verified.json`，绑定配置、模型 XML、body_mapping、joint_records 与验收报告摘要。Agent 发现 `examples/**/*.io.json` 及当前场景任务 `io/*.io.json`，要求适配器 scene_dir 匹配当前场景；配置、模型、证明文件变更或重复设备配置使资格失效。IO 文件本身继续只含 io_list。
- 理解和生成：复用 RequirementUnderstander 的模型调用与 PLCGenerator 的静态/一致性闸门，新增已绑定运动计划分支；模型输出受约束计划，固定生成器将它转换为 PLCopen XML。计划落为独立 motion_plan.json，不修改冻结 requirement_spec 契约。
- 当前能力：任意数量已验证 limited hinge 的位置映射；绝对/相对运动、多个关节同步、顺序动作、到位后停留、有限重复和返回指定姿态。名称、源关节、IO 地址、比例、实际限位均来自配置与当前模型，未固化010或六轴索引。笛卡尔路径、缺失夹爪/传感器IO等超出当前能力的请求返回澄清，不省略动作后执行。
- 执行：XML 静态→IO一致性→模型绑定→OpenPLC matiec 编译→程序身份核对→Modbus执行。PLC自身通过TON计时、目标插补和实测反馈推进步骤；主机仅发送使能/心跳、读取PLC目标和回写真实qpos反馈，未指定关节保持。任务、XML、编译/部署/执行证据保存到 runs/scene_command_<id>/iter_001。
- 会话：同一服务内与手动PLC控制共用端点互斥；运行期间拒绝直接位置命令。已有停止按钮取消任务并清使能；浏览器断联停止，结束后生成程序mode=0兼容原手动PLC按钮。当前为运动学位置预览，未增加夹爪行为、逆运动学或碰撞避障能力。
- 当前场景已切换到 imported_scene_2aeefc93ede14732a519e819a3b44a28；适配器已同步，并针对当前目录重新通过六轴14周期双向IO检验。
- 验收：全量1093项通过（257.37秒）；专项75项。真实模型调用与浏览器/PLC验证：单轴相对+停留+返回，双轴同步往返重复两次，执行中停止/清使能，未指定关节保持，未绑定/歧义名称拒绝，执行后手动PLC恢复可用。证据 workspace/2026-11-18-agent-control/{browser-report.json,extended-report.json,current-io-qualification/test_report.json}。
