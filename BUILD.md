# 从源码运行和构建

源码使用 Python 3.10 及以上语法，图形界面依赖 Windows Python 的 Tkinter。实际发行包采用的解释器及依赖版本应以该次构建记录为准。项目本身没有驱动安装步骤。

## 模块

| 文件 | 用途 |
|---|---|
| `launcher.py` | GUI/命令行入口与离线自检 |
| `app.py` | 中文 Tkinter 界面、串行工作线程、电脑试听 |
| `audio_codec.py` | 离线 WAV/BIN 校验、24 kHz 转换、predictor 0 编码与软件预览 |
| `camera_backend.py` | 固件守卫、资源事务、全属性差异检查、快照处理、备份恢复接口 |
| `shutter_trigger.py` | 独立的机身安装和卸载命令，默认连接预检并备份到电脑 |
| `trigger_patch.py` | 离线双向转换和完整文件校验 |
| `trigger_backup.py`、`native_backups.py` | 机身原始拍照程序、原厂音效备份及校验 |
| `trigger_transaction.py` | 两字节音效选择指令的预演、切换和部分写入处理 |
| `camera_transport.py` | 有界 USB 通信、终端读文件、原生音量 API |
| `usb_pipes.py` | 相机 USB 端点与有界数据传输 |
| `msc_transport.py` | 存储模式的身份查询 |
| `service_protocol.py` | 服务报文、鉴权及受限声音操作 |
| `service_auth_data.py` | 协议互操作所需的固定鉴权数据 |
| `backup_format.py` | 设置文件解析、校验和与边界检查 |
| `assets/` | 原创合成示例与来源说明；公开版不含第三方音效 BIN |
| `tests/` | 离线测试，不需要连接相机 |

## 开发运行

在项目目录的 PowerShell 中创建独立环境。以下是通用源码运行步骤；若发行源码包含固定版本的依赖清单或构建脚本，优先使用该清单和脚本。

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe launcher.py
```

Tkinter、WAV 解析和音频转换使用 Python 标准库。首次连接不应自动运行写入；先用界面“读取相机”检查支持状态。

## 离线测试

若已有本人相机备份的原厂拍照程序，可用 `python trigger_patch.py install .\av-cam.bin --check-only` 离线校验。用 `restore` 可反向验证补丁版本。指定 `--output 新文件路径` 才会另存到电脑，拒绝覆盖已有文件。与此不同，`shutter_trigger.py` 会实际连接相机，使用方法见 [README](README.md)。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py" -v
```

测试应通过注入假设备、假传输和简化设置结构运行，禁止测试自动探测 USB、启动真实 GUI 或包含真实的完整相机设置备份。固件不匹配、部分写入、只读恢复失败、音量回滚和缺少快照失效确认均属于必要故障场景。

以下入口不连接相机：

```powershell
.\.venv\Scripts\python.exe launcher.py --self-test --output self-test.json
.\.venv\Scripts\python.exe launcher.py --ui-self-test --output ui-test.json
```

`--self-test` 检查 Tcl、导入、音频和 libusb 加载，不枚举设备；`--ui-self-test` 使用隐藏窗口和假服务。`--inspect --output inspect.json` 则会实际连接相机读取状态，不能放进离线测试；读取流程可能恢复先前遗留的可写挂载。

## 可选 Windows 打包

当前交付为源码，未发布 EXE。可选打包只包含声音管理界面及其诊断入口，触发补丁安装和卸载仍使用独立的 Python 命令。需要自行打包时，安装可选构建依赖，再使用 `build.ps1` 和 `ZVE10SoundTool.spec`。

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\build.ps1 -PythonPath .\.venv\Scripts\python.exe
```

产物为 `dist\ZVE10SoundTool.exe`，发布副本位于 `release\ZVE10SoundTool.exe`。发行维护者需检查离线自检和测试结果，并保存该次构建记录。把源码、README、BUILD、LICENSE 和完整许可目录一同公开；个人素材、相机设置备份及设备研究日志不进入公开发行包。

应用数据和备份保存在 `%LOCALAPPDATA%\ZVE10SoundTool`，不应写入 PyInstaller 解包目录。不要把个人备份、相机序列信息、工作区路径、源码开发用设备转储或凭据打入发行包。

## 恢复接口示例

下面的维护接口会访问相机，应只在检查过目标备份和设备状态后手动运行。它不会恢复整份设置，也不会移除主固件补丁。

```python
from pathlib import Path
import os
from camera_backend import CameraService

data_dir = Path(os.environ["LOCALAPPDATA"]) / "ZVE10SoundTool"
service = CameraService(data_dir, print)
result = service.restore_backup(data_dir / "backups" / "待恢复的真实备份目录")
print(result)
```

成功返回仍要求实际冷启动和拍照试听。通信失败后先保留报告、重新连接并读取状态，再决定恢复；不要把此示例放进自动测试。
