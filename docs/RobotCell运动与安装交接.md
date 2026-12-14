# RobotCell 运动与安装交接

B 负责把设备的运动副、刚性随动件、安装端口和连接关系落实到 DAE，并给出可复验的随动预期。A 管理几何、实例及文件布局。C 根据主 DAE 和设备库独立生成、回读装配 AML。本文的 RobotCell 扩展是三方联调草案，沿用已有 IO 与 PLC 契约。

## A 从 STEP 建立装配基线

输入为 STEP AP242 Part 21 总装和它引用的外部 STEP 文件。将文件按 CAD 导出目录放好。命令中的 ST010 是本次装配根 ID。以下样件由脚本生成，尺寸和安装位姿专供回归测试。使用实际总装时，直接将 `--step` 指向入口文件，并按 CAD 的坐标约定选择 `--up-axis X`、`Y` 或 `Z`。默认 Z 向上。

```powershell
python -m pip install -r requirements-step.txt
python examples/robotcell/step_fixture.py workspace/cad/ST010.step --external
python -m src.agent.scene_agent.step_baseline --step workspace/cad/ST010.step --station-id ST010 --out workspace/a-draft
```

每次生成请使用新目录。示例的 AP242 总装引用 6 份 AP214 零件，取掉 `--external` 可生成单文件样件。两种模式都有 13 个实例，包含根装配、4 个设备实例和 8 个零件实例。两台机器人共用一份设备 DAE。其手臂原点按工位坐标分别位于 (430, 70, 260) mm 和 (970, 130, 230) mm。

| 交接文件 | B 和 C 如何使用 |
|---|---|
| `index.json` | `instances` 按原始装配顺序列出每次安装的 ID、父 ID、名称、产品、原始路径、局部矩阵和世界矩阵。`devices` 是 B 的设备输入。`source.files` 记录各源文件协议、单位、外部引用和 SHA-256。 |
| `layout.json` | 设备边界和角色的待核对清单。保留源摘要，按实例 ID 调整设备根，填写 `role` 和 `role_path`。 |
| `Main.dae`、`dae_lib/` | 主场景引用设备根，设备文件在本地节点下引用 `parts/*.dae#part_root`。移动文件包时保留目录结构。设备里的 `link` 才是 B 应绑定的节点。 |
| `baseline_check.json` | 逐实例比较 STEP 和 DAE 初态，另查零件引用、网格和摘要。位置容差 0.01 mm，角度容差 0.001°。三角化的弦偏差单独用 `--deflection-mm` 指定，默认 0.1 mm。 |

**身份与位姿。** 实例 ID 由工位 ID 和装配树序号路径生成。相同输入重跑时 ID 稳定。CAD 重排或替换后须按新摘要复核归属。出现同名产品时，使用 `occurrence` 和实例 ID 定位。`definition` 是本次 XDE 文档中的产品标签，`source_geometry` 定位标签，`external_file_candidates` 只提供外部文件线索。矩阵按行存储、左乘列向量，平移为米。沿父链用 `world = parent_world @ local` 复算，向上轴在根部换算一次。RobotCell v1 的设备相对统一装配根定位，原始多级分组保留在 `instances`。选择设备根时，每个零件必须且只能被一台设备覆盖。

**交给 B。** 首次扫描暂取总装直属子项作为设备候选，多个自由根则分别列出。B 可从原始路径定位有歧义的归属。将核对后的清单另存为 `workspace/layout.json`，再按下列命令出包。此时 B 可以按下文的字段约定向生成索引的副本补入关节、端口、配对和检查候选，或调用已有审查流程生成候选。静态位置无法证明两件之间存在固定安装。

```powershell
python -m src.agent.scene_agent.step_baseline --step workspace/cad/ST010.step --station-id ST010 --layout workspace/layout.json --out workspace/a-ready
python -m src.agent.scene_agent.assembly_handoff review --index workspace/a-ready/index.json --resources workspace/a-ready --out workspace/review.json --page workspace/review.html
```

**交给 C。** B 审查完成后使用下文的 `build` 命令，提供同一份索引和资源根目录。写入器按已确认的设备副本写入绑定并生成主 DAE。A 再按 `q_init` 对照 STEP 各零件初态，写出 `validation/step_instances.json` 和 `validation/step_pose.json`。只有通过绑定、安装及运动检查的交接包才能作为正式输入。可用 `python -m pytest tests/test_step_baseline.py tests/test_step_motion_handoff.py -q` 复验合成总装，须安装 STEP 依赖且将仓库的 `src` 加入 PYTHONPATH。

## 在工作台里调整运动学 DAE

在仓库根目录使用已安装 `requirements-scene.txt` 的 Python，读取 STEP 时还需 `requirements-step.txt` 中的 CAD 依赖。启动工作台后，进入“设备场景生成 → 运动学 DAE”，也可从“导入设计资料”带入路径。

```powershell
python -X utf8 -m src.agent.web --runs-root workspace/dae-studio-1214/workbench --port 8765
```

[打开运动学 DAE 工作台](http://127.0.0.1:8765/?view=scenes&motion_dae=1)

1. **先看静态输入。** 可以选择静态转盘、工作区机械臂 STEP、ST010 机械臂，或填写自己的 DAE、STEP、A 侧 `index.json` 路径。源文件会复制到任务目录。单个 DAE 如有外部引用，请保留相对目录。自带运动学的 DAE 复用原绑定，可调整演示增量。改动绑定时请用静态原件。新写入使用 COLLADA 1.5、Z 向上、独立刚体节点。
2. **先看整机连播。** 打开或调整后从第一轴开始循环，每轴 4 秒。橙色为主动件，青色是随动件，灰色保持不动。点某根轴单独循环，点“全部连播”回到整机演示。机械臂1 的同源 STEP 没有独立末端时，默认提供六轴仿真提案。J6 用指针表示转向，可暂用五轴，或补充资料。J2 的两种归属可分别播放对比。
3. **发现问题再调整。** 点“改零件归属”进入装配初态，选中件会以紫色透视显示。也可以点“交给 Agent 调整”，描述例如“工件也跟着转盘转动”。提交会把反馈和相关节点、关节信息交给已配置的模型处理归属。单纯的数值修改由本地规则处理。只想在本机处理时用“按文字调整”，关闭“允许 Agent 辅助”。系统校验修改、重写运动学 DAE 并回读新版。
4. **资料只有这些也可试转。** 静态 DAE 无关节表时可选“用现有资料试转”。优先使用同轴面或已有节点语义。也可点“交给 Agent 调整 → 按现有资料提案”，在本地无法判断时授权模型从已有节点中选择。仍缺依据时可用已有独立几何给出一组小角度试转，暂定基座与近邻件，标注为待确认的仿真假设。单一不可分网格无法拆出可动件，需要 A 保留独立节点。有新资料可点“补充资料”带入关节表，新建独立任务。
5. **对比并交付。** 回看旧版时只读，切回最新版后可继续修改。选择“确认整体运动”会从当前提案重新构建并验证，再开放 ZIP 与运动学 DAE 下载。包内 `Main.dae` 依赖 `dae_lib/`，交给 C 时请保留整包。确认后再次修改产生新的待确认版本。离线 HTML 不直接写入本机工作区，在线重新生成需使用上述工作台。

### 试用 ST010 导轨练习

在“设备场景生成 → 运动学 DAE”里点 **ST010 导轨练习**。打开后默认循环演示滑台平移 100 mm 再回位。观察橙色滑台、青色机械臂和电缆是否一起移动，灰色导轨底座应留在原处。

1. 在动画下方切换 **电缆随滑台移动** 和 **电缆留在底座**。后者是故意挂错的对照，系统应提示电缆未随动，并阻止确认。
2. 切回正确方案，点“机械臂 · 6 轴”或“全工位连播”可检查其他动作。这个练习包含 4 台设备、7 段动作。要看 A 交付的 6 台设备和 17 段动作，请用下方的完整工位入口。
3. 想修改行程，可在“按文字调整”中输入“导轨移动 80 mm”。系统会回读文件并生成新版。等待时可关闭窗口，重新打开“运动学 DAE”，从最近任务中选择对应版本继续。
4. 点 **确认整体运动** 才会重新装配、验证并生成交接包。内置练习的首版预览仅供审查。公开 AML、相关 DAE 或生成程序变化时自动重新生成，耗时会比打开默认练习长。

### 试用 A 交付的 ST010 完整工位

1. 在“运动学 DAE”点 **ST010 · A 的完整工位**。也可以输入 [1A 的 index.json](../examples/robotcell/ST010/ST010_1A/index.json) 的本机完整路径，保留同目录的 `dae_lib`，无需另填运动要求。旁边的“ST010 导轨练习”仍用于演示错误电缆归属。
2. 先看机械臂 6 轴依次试动。选 **全工位连播** 可看 17 段动作，68 秒一轮。选 **整站全景** 可同时查看全部 6 台设备。选 **聚焦设备** 可恢复近景。控制柜门、夹爪和夹具的试动均可单独查看。T510198_7 保持静止。
3. 建议观察三处。滑台移动 100 mm 时，机械臂底座和整个末端夹具应一起移动。J6 转动时，夹爪跟随法兰。单独试动某根夹指时，只应带动该支路。选择“改零件归属”可在整机内高亮网格或放大局部，取消后恢复播放。
4. 点击“离线运动演示”可下载自带三维数据的 HTML。检查装配初态和逐轴结果可分别下载“初态复核”和“运动复核”。如需修改，可直接改归属或交给 Agent。**确认整体运动** 后系统重建并复验当前版本，只有这时才生成正式交接 ZIP。传给 C 时请保留主 DAE、设备和零件库及 validation 目录。

**证据来源**　[该样例的重建说明](../examples/robotcell/ST010/input/ST_010说明.md)明确指向项目公开 RobotCell 工位。B 读取 A 的装配实例和网格，核对 STEP 来源、同源 AML 和 86 份参考 DAE 的摘要、设备名和角色，再对照 191 个装配节点的编号和位姿。只在资料匹配且原索引尚无运动或安装记录时自动提出方案。关节轴线、轴心、行程和初始读数来自同源运动学，坐标换到 A 的父级连杆下，初始读数不重复叠加。两处固定安装依据 AML 的 InternalLink。零点沿用仿真坐标定义，不能推出实机标定。本例没有从 STEP 三角面单独推断 17 副的能力，也不把同名工位套入此配置。

**独立复验**　使用未改动的 1A 运动方案，将 ZIP 解压到空目录，例如 `workspace/ST010-AB`。以下命令分别从原始公开 DAE 和新装配建立两个 MuJoCo 模型，逐一比较 352 个几何实例的静止或随动状态和位姿。输出路径应为包外的新文件。

```powershell
python -m src.agent.scene_agent.st010_crosscheck --package workspace/ST010-AB --out workspace/ST010-crosscheck.json
```

| 复核范围 | 本次结果 |
|---|---|
| 初态 | 550 个装配节点，352 个几何实例，193 种网格，绑定后与 STEP 初态相符 |
| 单轴 | 机器人 6 轴、导轨 1 轴、夹爪 5 个转动副和 2 个移动副、夹具 2 个转动副、柜门 1 个转动副 |
| 随动 | 导轨带动 313 个实例。J1 至 J6 各带动 301、292、288、108、107、105 个实例，含主动件和跨设备随动件 |
| 组合 | 17 个单项与一次同时偏移合计对照 6336 次，运动增量的最大位置差小于 0.000324 mm。该组合仅为运动学回归 |

**对接 C**　B 的 17 项机械试动完整保留。当前 C 侧位置接口只覆盖机器人和导轨的 7 轴，共 14 个命令与反馈点。核对位置时按设备实例和关节 ID 选取全部已映射轴，另外 10 项仅作机械检查。测试中发现 lx 的 `aa0e638` 在查找 COLLADA 变换时未解析末尾的 `.ANGLE` 和 `.X` 等成员选择器，8 个偏心转轴发生偏移。在独立试验副本修正后，17 项运动均与 B 对齐。该修正未合入 lx。夹紧、松开及两种到位反馈仍无控制定义。未验证碰撞、抓取效果、PLC 或现场运动。

### 先找准零件，再改归属

在“机械臂1 · STEP”中点“改零件归属”，选择“轴承 · p002”。“整机定位”显示轴承在底座和上部转台之间的位置。“放大局部”保留周围结构。“只看零件”可检查轴承自身的形状。拖动模型可旋转视角，滚轮可缩放。用“上一件”和“下一件”可依次定位，不需要逐件确认。没有独立几何的节点会说明无法定位。

定位时模型回到装配初态。紫色只表示选中，不代表运动关系，也不用于判断干涉。点“取消”回到刚才的运动预览。仅查看、切换视图和选择目标轴都不会改动模型。主动连杆和基座不能按普通随动件改挂。

### 夹爪由 A 提供，B 设置运动和安装

- A 将夹爪几何和相对法兰的初始安装位姿放进静态 DAE。夹爪应有可识别的独立节点和稳定编号。若左右夹指需要开合，也要分出对应节点并提供运动依据。
- B 读取已提供的节点和初始装配，核对 J6 的输出连杆，设置随动归属或设备间固定连接，复验腕部静止、夹爪跟随及复位。对可编辑的独立零件，可提交“让夹爪跟随第六轴”。缺少夹爪时提示返回 A 补模型，保持原版，不合成新几何。
- 旧任务里的仿真夹爪仍可回看。末端指针只用于核对 J6 候选轴线和旋转方向，不作为夹爪或实物法兰交接。

### 机械臂1 的证据和假设

“机械臂1 · STEP”使用仓库根目录的本地 `机械臂1.STEP`，以 Y 轴向上导入。此样例需本机提供该文件。其他 STEP 文件不会仅因名称相近就套用样例装配。

| 看什么 | 观察依据 | 可以怎样处理 |
|---|---|---|
| 15 个原始零件、6 组候选轴线 | STEP 的 10 对同轴圆柱面按空间轴线归组。同源几何摘要和零件签名匹配后，装配记录支持前 5 个转动副 | 每轴演示 10° 后回位，初态 0°、范围 ±15° 均为隔离仿真的试验参数 |
| J1 带动 11 个原始零件 | J1 基座和 J2 基座的同轴圆柱面，结合当前运动树统计，含主动件 | 观察上方手臂是否完整跟随，统计不包括仿真指针 |
| J2 归属对比 | 同源方案下驱动件 p005 随 J1，J2 带动 8 件。让 p005 随 J2 时，J2 带动 9 件 | 点击“J2 对比”生成另一版，比较后可恢复同源归属。第二种是供对比的仿真假设 |
| J6 缺独立末端输出件 | 腕部和驱动件呈同轴关系，只能支持候选轴线 | 可保留五轴、提供新模型或预览仿真指针。指针作为附加模型单独标明，不计入原始零件数 |

本阶段验证运动学、随动、安装和复位。运动学复验通过不能证明碰撞、动力学、真实机械限位、IO 或 PLC 正确。

## 先试跑公开样例

在仓库根目录使用已安装场景依赖的 Python。构建和重放需要 NumPy、MuJoCo。只检查收到的交接包时用 Python 标准库即可。以下命令使用 PowerShell，每次构建请给一个新目录。

```powershell
$mod = "src.agent.scene_agent.assembly_handoff"
$src = "AML_RobotCell_en_public/AML_RobotCell_en"
$demo = "workspace/ab-demo"
python -X utf8 -m $mod reference --aml "$src/AmlDocument.aml" --save-index "$demo/index.json" --out "$demo/ST010_AB"
python -X utf8 "$demo/ST010_AB/inspect_handoff.py"
python -X utf8 -m $mod replay "$demo/ST010_AB"
```

`reference` 从公开 AML 的设备层级、InternalLink、隐式安装点和原始设备 DAE 建立参考输入。它不会修改源文件，也不表示有人已经确认了设备。两个版本都在工位坐标下保留各自初态。

| 范围 | 设备 | 引用的 DAE | 可动关节 | 运动检查 |
|---|---:|---:|---:|---:|
| 默认 ST010 下 010RB_100 设备组 | 4 | 76 | 15 | 7 |
| 加 `--whole-station` 选择整个 ST010 | 6 | 86 | 17 | 7 |

默认范围包含导轨、机器人、控制柜、夹爪。另两台外围设备只在整站包出现。原 AML 中 KRC4 控制柜的角色路径以 Clamp 结尾，保留 `role_path` 原文，`role` 依据产品名标作 controller。安装基准通过源端口换算，参考样例的对接偏置从两端初态反算，不能用它单独证明现场安装无误。

## 扩展测试到全线可动关节

在上面的 PowerShell 环境中运行下列命令。测试使用仓库公开样例的安装记录，读取原始设备文件，输出到新目录，保留 reference 状态。原先的 `reference` 命令仍只做 7 项指定检查。

```powershell
python -X utf8 -m $mod sweep --aml "$src/AmlDocument.aml" --scope Station --out "$demo/RobotCell_AB"
python -X utf8 -m $mod replay "$demo/RobotCell_AB"
```

| --scope | 显式实例 | 引用 DAE | 可动关节实例 | 运动与复位检查 |
|---|---:|---:|---:|---:|
| ST010 | 6 | 86 | 17 | 33 |
| ST030 | 29 | 233 | 47 | 89 |
| Station | 106 | 338 | 69 | 132 |

Station 包含以上两个工位、ST040 静态料架和两个公共设施区。分工位测试不再加到全线次数中。每个关节从原始姿态向两个可用方向分别运动，默认每次 10° 或 10 mm，上料导轨为 100 mm。余量不足时缩短到限位，六个关节处在边界，只测试有余量的方向。三个共用同一 DAE 的门实例逐个驱动，另两扇须保持不动。相同源关节按设备实例分别测试。

ST030 采用以下仿真初态。读取前通过仓库现有的 `prepare_tool_installations` 核对公开样例签名、依赖和转接盘相对位姿。装配连接由接口解析，预期工具来自 `examples/robotcell/public-tool-installations.json`。如需测试其他项目，请走 A 输入和审查路径。

- 030RB_100 的同一换枪盘同时存在基座与腕部引用。选用腕部连接，在来源清单保留竞争引用。依据配套资料图 26 补入初始挂接，随腕部移动的是换枪盘、工作焊钳和工具侧转接盘，备用焊钳仍停放。
- 030RB_200 的涂胶工具组有两份显式 DAE，在保持原位姿的前提下分别跟随腕部。其中一份作为坐标参考，没有可见网格。两端口坐标原点相距约 1.777 m。此结果仅说明预期相对运动保持，安装基准需另行核对。
- 030RB_300 的夹爪跟随腕部，固定焊钳保持静止。

`validation/source_manifest.json` 中的 `source.diagnostics` 列出显式实例的空几何和各对端口的原点距离。公开文件库的 406 份 DAE 中有 338 份进入全线活动场景。另 68 份属于未被原 AML 引用的三个独立入口，本次分开测试，未添加到工位布局。

## 由 A 的输入产生可审查记录

A 要提供一个实例索引 JSON 和包含 `dae_lib/` 的资源根目录。上一步的 `index.json` 可用来核对接口。切换到 A 的实际文件后，把 `$src` 换成该资源根目录，将 `--index` 指向相应索引。以下命令可直接使用上一步的样例。

```powershell
python -X utf8 -m $mod review --index "$demo/index.json" --resources $src --out "$demo/review.json" --page "$demo/review.html"
```

### 看整机运动，确认一次

用支持 WebGL 的浏览器打开 `review.html`。页面包含简化的 DAE 网格和经 MuJoCo 回读的运动数据，离线运行。打开页面不会批准方案，也不会连接 PLC。

1. 看完一轮约 24 秒的 ST010 演示。每根轴从装配初态转动 10°，短暂停留后回位。橙色为本次主动关节及连杆，青色为被带动的部件，灰色保持静止。重点看 J1 动时上臂是否跟随、J6 动时夹具是否一起旋转。
2. 看不清时点 J1–J6 中的一个单独循环，或暂停后拖进度条。拖动模型旋转视角，滚轮缩放。“全部连播”回到六轴演示。宽屏右侧小窗沿轴线同步展示运动部件。默认聚焦机械臂和夹具，右上角“切换整站全景”可查看其他设备。
3. 导轨是单独的 100 mm 平移动作。若索引提供两种电缆归属，可切换对比。随动检查失败的方案只能看，不能确认。若发现其他问题，在对应动作点“反馈问题”并下载 `motion-feedback.json`。将反馈交给建模人员修订索引或源 DAE 后重新生成页面。反馈文件不能用于批准。
4. 整体运动符合预期时点一次“确认整体运动”。保留下载的 `decisions.json` 和同一批 `review.json`，放到 `$demo` 目录。只有 Agent 提出了具体问题时才需补答。无需逐项签认端口或安装记录。
5. 执行下方命令生成新包并核验。原始候选变更、资源被替换、端口缺失、装配成环、运动超限或随动不符时停止。失败时保留输入，不发布半成品。

页面只播放已定义运动检查的关节，每根轴展示一个有效方向。若机械臂关节缺少检查或缺少可见随动几何，页面会提示补充并暂停整体确认。其他设备未经指定的自由度不在本次演示范围。多方案时最多生成 8 组，导入整体确认时校验同一组选项范围。原始数值由 Python 从审查表读取，仍支持旧版逐项决策文件。预览只用于观察随动，尺寸核对请使用原始几何。

```powershell
python -X utf8 -m $mod build --index "$demo/index.json" --resources $src --review "$demo/review.json" --decisions "$demo/decisions.json" --out "$demo/confirmed"
python -X utf8 "$demo/confirmed/inspect_handoff.py"
```

默认模式只使用本地文件和已有候选。需要模型辅助时，在 `review` 后加 `--agent --feedback "请比较电缆固定于底座和随滑台运动两种归属"`，使用仓库现有模型配置。该模式将索引、可定位节点及姿态、关节信息、反馈发给配置的模型服务。仅在资料允许发送时启用。模型可提出有依据的候选与问题，不能选定方案或写入设备。没有模型时，A、B 也可以直接把依据和备选项放进索引。单份静态几何通常不足以推断完整运动学。

## A 与 B 的字段约定

设备实例 ID 在工位内唯一。重复安装同一设备时，实例各自保留 ID 和安装位姿。设备内关节用 `(device, id)` 联合定位。禁止用同名文件或显示名称代替实例 ID。矩阵是 4×4 齐次刚体变换，按行排列，对列向量左乘。长度按米，Z 向上。设备文件自身的单位由 COLLADA asset 指定。

| 索引字段 | 约定 |
|---|---|
| `station`、`source` | 工位的 id、name，以及资料来源、版本或校验摘要。 |
| `devices[]` | id、parent_id、name、role、可选 role_path、uri、local。当前 parent_id 为工位 ID，local 相对工位。uri 例为 `dae_lib/device.dae#root`，必须指向可视 node。 |
| `joints[]` | 仅用于未绑定的静态设备。包含 device、id、kind、parent、child、followers、axis、origin_m、unit、limits、zero、q_init。轴和轴心均在父连杆坐标下，正向按轴向平移或右手旋转。 |
| `ports[]` | id、name、device、link、local。link 是设备 DAE 中可唯一定位的节点 ID。local 把端口坐标换到该连杆。 |
| `pairs[]` | id、host、guest、offset。两端为端口 ID，offset 把客端坐标换到主端。当前跨设备连接仅支持固定安装，客端须刚接在基座上。 |
| `checks[]` | id、device、joint、delta、unit、follows、stationary。后两项为设备 ID 数组。可另加 follows_links 和 stationary_links，逐个指定 device 与 link。至少给一个观测对象。 |
| `evidence`、`alternatives` | 说明推断依据和不确定处。备选项使用完整记录，分别给出差异的依据。 |

下例是导轨候选。机械零位 0 mm 用于写入练习，原公开文件没有提供这一现场标定值。

```json
{
  "device": "AF138E59-0000-17AC-556E-B156000031DA",
  "id": "KL1500_3.1_KL1500_Prismatic.1",
  "kind": "prismatic",
  "parent": "KL1500_3.1_Base",
  "child": "KL1500_3.1_Schlitten",
  "followers": ["KL1500_3.1_Kabel"],
  "axis": [1, 0, 0],
  "origin_m": [0, 0, 0],
  "unit": "mm",
  "limits": [-2555, 445],
  "q_init": -1725.352,
  "zero": 0,
  "evidence": "公开样例的滑台和电缆固定关系，零位为练习假设"
}
```

A 可直接调用 `src.agent.scene_agent.dae_motion_writer.write_device_motion(source, target, joints)`。传入同一设备已确认的关节列表，输出到新 DAE 文件，保留依赖的相对路径。写入器支持静态 COLLADA 1.5.0、Z_UP、单根可分支运动树。父子及随动节点需在设备文件活动场景中唯一可定位。外部几何由本文件节点包裹。多个实例共享静态文件时，集成命令分别输出运动副版本。

转动副为 `revolute` 和 `deg`，移动副为 `prismatic` 和 `mm`。文件里的视觉姿态已包含 `q_init`，运动施加量为 `q − q_init`。`zero` 保留标定含义，不用当前读数代替。连续旋转需 `continuous=true`、`turn_convention` 和 `evidence`，多圈读数不折返，有限 limits 只作测试窗口。

## C 的读取入口和验证边界

- `Main.dae` 是主入口，活动视觉场景保留工位归属，设备节点通过 `instance_node` 引用设备库。`extra/technique[@profile='RobotCell']` 下的 `assembly` 使用命名空间 `urn:308sjk:robotcell:assembly:1` 和版本 1。读取 device、port、pair、joint。设备的层级和安装时随动的父子关系分别记录。
- 初始安装满足 `T工位主连杆 × T主端口 × offset = T工位客连杆 × T客端口`。例如滑台带动机器人基座，机器人腕部带动夹爪。机器人内部的 SafeRobotParts 连接作为来源保留，不计入跨设备固定安装。
- `validation/initial_pose.json` 给出初态及关节值。`motion_checks.json` 给出动作和期望对象。`verified_motion.json` 记录实测位姿变化、固定端口误差及复位结果。`review.json` 记录来源、待处理项及选择，其中 `resolved` 是本批采用的新增运动副、端口、配对与检查。`source_manifest.json` 给出源记录及除清单本身以外的文件摘要。
- `inspect_handoff.py` 离线核对文件、引用及记录。`replay` 从包内文件重建 MuJoCo 运动学刚体树并重测。两者都不需要原 AML。完整性摘要用于检测意外变更，不能证明身份。
- 默认 7 项检查包含滑台 +100 mm 和 J1 至 J6 各 +10°。每次从装配初态起步，核对主动杆、预期随动件、静止件、安装端口及复位。使用位置误差 0.01 mm 和姿态角误差 0.001°。另核对刚体树祖先关系，避免整圈转动回到原姿态时漏掉挂接错误。

`reference` 表示参考资料重建，`confirmed` 表示本批选择已给出且运动检查通过。没有测试的可动关节不自动计为通过。重放只检查运动学，未加载碰撞或质量模型，也未执行 C 的 CAEX 独立回读、IO 生成、PLC 控制和现场验收。
