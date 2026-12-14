# ST010 的 I/O 由 C 端整理

A、B 交付带设备编号、安装关系和运动信息的 DAE 包。C 端根据设备类型列出可能用到的信号，再用现场资料确认。工具支持本项目 RobotCell 0.1 和 1 版 Main.dae，装配 AML 采用 CAEX 2.15。只有几何的 DAE 不够。

## 从交付包直接生成逐轴仿真场景

当前验证范围是 ST010 的 010RB_100 设备组。新版输入由 gc 分支 a5c7420 的交付程序生成，使用 AutomationML e.V. RobotCell 公开样例，来源说明与许可见原样例及交付包。交付状态为 reference。C 端转换不读取原来的整线 AML，使用项目附带的 CAEX 2.15 格式定义文件。可通过 `--schema` 指定其他位置的同版 XSD。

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
