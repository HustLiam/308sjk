# ST010 工位 · 1A 装配样例

从 RobotCell 公开样例的 `Station/ST010` 重建 Blender 工程，导出单文件 STEP AP242，再通过 1A 生成三级 DAE。此样例用于核对几何、实例归属和静态初始位姿。STEP 使用三角曲面，原厂实体 CAD 及运动绑定不在本次验证范围内。

![ST010 工位的三级 DAE 查看页](ST010_1A.png)

## 文件入口

| 目标 | 文件 |
|---|---|
| 查看完整装配 | 将 [装配检查.html](ST010_1A/装配检查.html) 保存到本地，用支持 WebGL 2 的浏览器打开 |
| 获取输入 | [STEP 总装](input/ST_010.step) 和 [设备布局](input/ST_010.layout.json) |
| 编辑原始重建模型 | [Blender 工程](input/ST_010.blend) 和 [建模说明](input/ST_010说明.md) |
| 交给 B | 整个 [ST010_1A](ST010_1A) 目录，入口为 [index.json](ST010_1A/index.json) 和 [Main.dae](ST010_1A/Main.dae) |
| 复核几何与初态 | [STEP 回读记录](input/ST_010_verification.json)、[1A 核对结果](ST010_1A/1A核对结果.json) 和 [逐节点误差](ST010_1A/baseline_check.json) |
| 查找设备节点 | [实例清单](ST010_1A/实例定位.csv)、[运动节点线索](ST010_1A/运动节点线索.csv) 和 [交接说明](ST010_1A/交接说明.md) |

## 导轨随动练习

“运动学 DAE → ST010 导轨练习”使用原始公开 AML 中的 010RB_100 设备组。它保留导轨、机械臂、夹爪和控制柜，用两种电缆挂接方式做对照。完整工位请用下方的交付包。

仓库内的 `rail-preview.json.gz` 和 `rail-preview.json.sha256` 是首版审查数据和压缩文件摘要。打开时会核对生成程序、公开 AML 和 76 个 DAE，建立独立任务。资料不匹配时回到在线生成流程。修改、确认和正式交付均从任务内的模型副本重新验证。

维护者修改生成逻辑后，可从仓库根目录运行 `python -X utf8 -m src.agent.scene_agent.rail_exercise` 更新这两个文件。生成器要求正确方案通过 7 项验证、错误方案检出电缆未随动。文件不包含用户确认或工作台会话。

## 运动与安装交付

| 下载 | 内容 |
|---|---|
| [ST010_AB.zip](handoff/ST010_AB.zip) | 已确认整体运动的第 1 版。解压后运行 `python inspect_handoff.py`，从 `Main.dae` 读取 6 台设备、17 个关节和 2 处安装。保留 `dae_lib/` 和 `validation/`。 |
| [ST010_ABC.zip](handoff/ST010_ABC.zip) | 包含同一份 B 交付物。解压后打开“联调结果.html”或“运动演示.html”。`scenes/st010/` 含 C 试验副本生成的 AML、IO 表和 MuJoCo 模型。 |

在仓库根目录运行 `git lfs pull origin --include="examples/robotcell/ST010/handoff/*.zip"` 可取得两个完整压缩包。Windows 直接加载 MuJoCo XML 时建议使用英文路径。

本次 B 使用 A 的静态装配及同源公开 AML 和 DAE 的运动依据。352 个几何实例的逐项和组合运动共核对 6336 次，详见[工作台试用和独立复验](../../../docs/RobotCell运动与安装交接.md#试用-a-交付的-st010-完整工位)。

C 侧结果来自 lx 的 `aa0e638` 加[试验补丁](handoff/tools/lx-st010-1a.patch)。[对照脚本](handoff/tools/compare_bc.py)复验 17 项机械运动，位置接口覆盖机械臂 6 轴和导轨 1 轴。另有 10 项只验证机械运动，4 个夹爪开关量尚未绑定。未连接 PLC。补丁的应用和复跑命令见 ABC 包内“先读我.txt”。

## 获取和复现

STEP、Blender 工程和上面的两个交付包通过 Git LFS 管理。在已检出本版本的仓库根目录中运行以下命令获取原始模型。静态三级 DAE 可直接使用 Git 检出。

```powershell
git lfs pull origin --include="examples/robotcell/ST010/input/*"
```

以下命令从原始 STEP 和布局文件重新生成静态装配。输出目录须为新路径。

```powershell
python -m pip install -r requirements-step.txt
$model = 'examples/robotcell/ST010/input'
python -m src.agent.scene_agent.step_baseline --step "$model/ST_010.step" --layout "$model/ST_010.layout.json" --station-id ST010 --up-axis Z --out workspace/ST010-1A-check
```

生成器写出 `Main.dae`、`dae_lib/`、`index.json`、`layout.json` 和 `baseline_check.json`。查看页、CSV 和汇总报告为随样例附送的核对资料。主场景使用相对路径引用 6 份设备 DAE 和 193 份零件 DAE，移动时需保留目录结构。

静态核对覆盖 549 个非根节点、352 个几何实例及 2,202,685 个三角面。17 个运动节点线索来自重建时保留的名称。静态目录保留 A 的输入，B 核对后的关节、端口、安装配对和随动记录见上方交付包。
