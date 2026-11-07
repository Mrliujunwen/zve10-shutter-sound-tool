# 来源与许可说明

本目录区分第三方代码、项目新增代码和声音素材。某一部分的许可证不会自动覆盖其他部分。

## Sony-PMCA-RE

协议研究与离线对照参考了 [ma1co/Sony-PMCA-RE](https://github.com/ma1co/Sony-PMCA-RE)。该项目以 MIT 许可证提供，版权声明为 **Copyright (c) 2015 ma1co**。完整原文保留在 [Sony-PMCA-RE.txt](Sony-PMCA-RE.txt)。当前项目将通信与设置解析重构为独立模块，不将 `pmca/` 源码目录作为发布内容或运行依赖；这并不是对协议进行隔离式独立发现的声明。

`service_auth_data.py` 中的固定鉴权数据用于协议互操作，其公开来源为上述项目。协议常量不是本项目独立发现的成果。SHA-1 压缩过程按标准算法重新实现，并通过标准摘要和历史协议输出进行离线核对。

## ZV-E10 服务接口修正参考

PID `0x0336` 不应额外读取补齐包的协议行为参考了 [qn06142/zv-e10-re](https://github.com/qn06142/zv-e10-re) 的公开研究。原型中的 `fixed_packet` 适配已由新的独立报文实现替代。这里致谢 qn06142 的分析与修正工作；参考许可原文保留于 [Sony-PMCA-RE.txt](Sony-PMCA-RE.txt)。

本工具在该参考基础上加入响应顺序、传输边界、固件限制、受控路径及操作报告；这不表示上游项目验证或背书了本工具的音效写入功能。

## 本项目新增模块

`app.py`、`audio_codec.py`、`camera_backend.py`、启动/构建和测试模块，以及 `camera_transport.py` 中新增的设备约束和事务配套逻辑，为本项目新增。新增原创代码按项目根 [LICENSE](../LICENSE) 的 MIT 条款提供，Copyright (c) 2026 Mrliujunwen。具体用途与边界见 README/BUILD。项目许可证不会替代或删除第三方组件自己的版权声明和许可。

## 原创示例与未分发的声音素材

公开版只附带原创合成示例 `assets/synthetic-demo.wav`，用于演示短音效导入与编码，采用项目 MIT 许可。它不是 Sony 资源或 C2 机械快门录音。

以下是个人研究所用的可选资源来源说明；**公开源码和公开 EXE 不附带这两个 BIN 文件或对应录音**：

- `assets/native-shutter.bin`：来自 Sony A7C II 原厂固件音效资源，1,216 字节，SHA-256 `957ae8939f66bff6fdc1810cf854dbed51306d34cf6c8838e944bb5ed78be3fd`。与已备份 ZV-E10 原厂对应资源逐字节相同。
- `assets/c2-recorded-shutter.bin`：本次个人任务使用的公开机械快门录音片段，经转换得到 7,232 字节资源，SHA-256 `e63f7eb54d2810f584db0d1ae224e8898e3ff3b97dc2abfc30c59a79018f5021`。它不是 Sony 原厂音效文件。
- 用户自行选择的 WAV/BIN：权利由原权利人或用户持有。

**这些可选第三方素材不因存在来源说明、校验哈希或被个人版载入而获得 MIT 许可。** 本文不授予 Sony 固件资源或第三方录音的再分发权，也不声称公开来源等于可自由商用。恢复原厂声音时，从用户相机上已有且哈希匹配的原始备份读取；公开包不提供替代 Sony 素材。

## 构建依赖

构建产物可能包含 Python/Tk、PyUSB、libusb/libusb-package 和 PyInstaller 的运行支持文件。它们适用各自许可证；应保留构建依赖提供的原许可证、版权和例外条款。Sony-PMCA-RE 的 MIT 许可证不覆盖这些独立组件。
