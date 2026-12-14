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

## 获取和复现

STEP 和 Blender 工程通过 Git LFS 管理。在已检出本版本的仓库根目录中运行以下命令获取模型。其余文件可直接使用 Git 检出。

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

静态核对覆盖 549 个非根节点、352 个几何实例及 2,202,685 个三角面。17 个运动节点线索来自重建时保留的名称。关节、端口、安装配对和随动检查仍待 B 确认。
