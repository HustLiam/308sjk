# RobotCell 的 OpenPLC v3 原生 OPC UA 客户端

专用 OpenPLC v3 进程将 `hardware_layer.cpp` 与 open62541 静态链接。PLC 扫描前，硬件层把 OPC UA 批量读取的反馈和控制请求写入本次程序的 `%QW` 槽。PLC 扫描后，硬件层复制输出快照，由同进程的独立线程批量写到 MuJoCo 侧的 OPC UA Server。网络调用在扫描线程之外执行。

位置点取自装配所用的 AML，节点名为 `io/<AML 变量名>`。验收程序另有 `control/` 节点，用于运行请求、步序、PLC 已读反馈和程序身份。反馈序号位于输入批次末尾，PLC 扫描序号 `control/output_sequence` 位于输出批次末尾。每批通过同一个 OPC UA 服务请求发送。连通状态在同一会话连续完成两批读写后生效，交换超时或会话丢失后清零。模型按最近一次有效的 PLC 扫描推进，并用自己的 `qpos` 生成反馈。

部署检查和原生硬件层均允许最多 256 个映射点，计入 AML IO 和 `control/` 节点。已有专用实例需使用新版 `hardware_layer.cpp` 重新编译。PLC 内部的 `link_valid` 另占一个槽位。

## 构建和启动

本机可复用的实例在 `%TEMP%/gcplcua`。新建时使用空的专用目录。以下 PowerShell 命令从仓库根目录运行，需要 `%TEMP%/gcplc3v` 中已经完成 Windows 适配和 MatIEC 构建的便携 OpenPLC v3 模板，包含 `openplc`、`msys64` 和供 Web 使用的 Python 环境 `py`。新实例使用自己的源码、数据库、可执行文件和 MSYS2 工具链。

```powershell
$base = Join-Path $env:TEMP 'gcplc3v'
$scratch = Join-Path $env:TEMP 'gcplcua'
if (Test-Path -LiteralPath (Join-Path $scratch 'openplc')) { throw '请选择尚未准备的专用目录' }
$sourceMsys = Join-Path $base 'msys64'
$msys = Join-Path $scratch 'msys64'
& robocopy $sourceMsys $msys /E /SL /XD (Join-Path $sourceMsys 'tmp')
if ($LASTEXITCODE -ge 8) { throw '复制便携 MSYS2 失败' }
New-Item -ItemType Directory -Path (Join-Path $msys 'tmp') -Force | Out-Null
$bash = Join-Path $msys 'usr/bin/bash.exe'
& $bash --noprofile --norc -lc 'export PATH=/usr/local/bin:/usr/bin:/bin; pacman -S --noconfirm --needed cmake python'
if ($LASTEXITCODE -ne 0) { throw '安装便携工具失败' }
git clone --depth 1 --branch v1.4.11 https://github.com/open62541/open62541.git (Join-Path $scratch 'open62541')
if ($LASTEXITCODE -ne 0) { throw '获取 open62541 失败' }
python runtime/openplc_v3_opcua/prepare_windows.py --template (Join-Path $base 'openplc') --work $scratch
if ($LASTEXITCODE -ne 0) { throw '准备专用 OpenPLC 失败' }
$build = (Resolve-Path -LiteralPath 'runtime/openplc_v3_opcua/build_windows.sh').Path
& $bash --noprofile --norc -lc 'export PATH=/usr/local/bin:/usr/bin:/bin; bash "$(cygpath -u "$1")" "$2" "$3"' _ $build $scratch (Get-Command git).Source
if ($LASTEXITCODE -ne 0) { throw '构建专用运行时失败' }
```

启动用于上传和编译的 Web 进程。Web 部署时使用的 Bash 与上面的手工构建来自同一个专用 MSYS2，编译成功后由工作台启动 PLC 程序。

```powershell
$env:Path = "$(Join-Path $msys 'usr/bin');$(Join-Path $msys 'usr/local/bin');$env:Path"
$env:PYTHONDONTWRITEBYTECODE = '1'
Start-Process -FilePath (Join-Path $base 'py/Scripts/python.exe') `
  -ArgumentList @('-u','webserver.py') -WindowStyle Hidden `
  -WorkingDirectory (Join-Path $scratch 'openplc/webserver') `
  -RedirectStandardOutput (Join-Path $scratch 'web.stdout.log') `
  -RedirectStandardError (Join-Path $scratch 'web.stderr.log')
```

## 复验 RobotCell

工作台的 Python 环境通过 `python -m pip install -r requirements-scene.txt` 安装 MuJoCo、asyncua 等场景依赖。在已完成 AML 装配和位置 IO 绑定的 RobotCell 任务中打开「OPC UA 运动验证」，填写 AML 中的完整设备名、关节和运动要求。专用 OpenPLC Web 使用 `http://127.0.0.1:18082`，内部管理端口为 `127.0.0.1:43682`，模型侧服务使用 `opc.tcp://127.0.0.1:14840/robotcell`。在 CLI 中可将同一个任务目录交给验证模块。

```powershell
$task = 'D:/001xmz/workspace/gc-robotcell-20261124/workbench-opcua/device-scenes/tasks/7fed746eaa634446a7184e0de273c28f'
$scratch = Join-Path $env:TEMP 'gcplcua'
python -m src.agent.scene_agent.robotcell_opcua_run `
  --aml (Join-Path $task 'standard.aml') `
  --scene-dir (Join-Path $task 'imported_scene') `
  --request '让 010RB_100_KR240R2700prime 的 J1 增加 18 度、J2 增加 10 度，用 2 秒走到目标，停 0.5 秒，再用 2 秒回到初始位置。' `
  --out (Join-Path $task 'opcua-rerun') `
  --runtime-web 'http://127.0.0.1:18082' `
  --endpoint 'opc.tcp://127.0.0.1:14840/robotcell' `
  --manifest (Join-Path $scratch 'openplc/webserver/robotcell_opcua.conf')
```

工具根据已绑定的 AML 和生成的 PLCopen XML 自动安装 `robotcell_opcua.conf`。先看 `compilation.log` 是否以 `Compilation finished successfully!` 结束，再看 `test_report.json` 的 `openplc_verified`、`confirmed_feedback_scans` 和 `enable_cleared`。原生客户端连通记录在 Web 标准错误日志里，内容包括端点和映射点数。

## 版本和已验证范围

- OpenPLC v3 固定为 `b5d41356dab4aeadca0dd7ca64ba542f870b595d`，open62541 固定为 `v1.4.11`（`978b806c06192c853e02c6114c7e2985ba548a1c`）。便携 MSYS2 适配保留 `SO_REUSEADDR`，按头文件能力选择 `SO_REUSEPORT`，TCP 构建省去 UDP 多播。 [OpenPLC v3 源码](https://github.com/thiagoralves/OpenPLC_v3/tree/b5d41356dab4aeadca0dd7ca64ba542f870b595d) · [open62541 v1.4.11](https://github.com/open62541/open62541/releases/tag/v1.4.11)
- 2026-11-25 的工作台实测经 MatIEC 真编译，MuJoCo 有 134 个位置采样，PLC 确认 125 个反馈序号。J1 从 `17.58°` 到 `35.58°` 后返回，J2 从 `−134.38°` 到 `−124.38°` 后返回。未绑定关节保持原位，试验结束使能已清零。
- 取证目录为 `workspace/gc-robotcell-20261124/opcua_native/`。`build_ready.json` 记录工具链来源和哈希，`runtime_socket_proof.txt` 记录原生 `openplc.exe` 进程主动向模型侧 14840 建立连接。专用实例的 Modbus 客户端与监听线程均禁用，原有 11502 监听属于另一进程。
- 当前验证覆盖 Windows 回环上的 RobotCell 数字孪生位置闭环，使用 OPC UA `NoSecurity` 和 MuJoCo 限速关节运动。Web 仅用于部署，工艺请求、目标和反馈均走 OPC UA。当前配置将通信范围限定在本机回环。
