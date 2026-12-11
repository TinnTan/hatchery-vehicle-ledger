# 孵化场车辆登记 · 学习项目

用树莓派 5、USB 摄像头、ROS 2 和 Windows 做车辆进出登记。iPhone 用 Safari 查看抓拍和过车记录。

## 阶段成果 v0.1.0

- Safari 可以预览、抓拍 10 秒并逐帧查看，也能分析货车样片。
- Windows 复用同一套车辆跟踪和入口线判断，为样片生成了「进场 · 货车 · 录像第 4.11 秒」及抓拍图。
- 直接分析样片输入 335 帧、分析 168 帧、耗时 6.84 秒。样片通过 ROS 2 回放并走抓拍入口后，输入 295 帧、分析 148 帧、耗时 5.70 秒，产生了同一条记录。
- 真车车牌清晰度、自动识别车牌、夜间和连续运行仍待测试。ROS 2 发布和订阅在 Windows 的 WSL 中，树莓派通过 SSH 提供原始画面。

[老师版实验报告 · 硬件、接线与调试](docs/阶段汇报.md) · [开发学习记录](docs/开发学习记录.md)

## 先在 Windows 上分析样片

1. 用 Python 3.12 建虚拟环境，按 PyTorch 官网为 Windows 安装 CPU 版 PyTorch，再安装本项目依赖。 [PyTorch 安装页](https://pytorch.org/get-started/locally/)
2. 从 Ultralytics 获取 YOLO26n 权重 `yolo26n.pt`，存到 `assets/yolo26n.pt`。 [YOLO26 文档](https://docs.ultralytics.com/models/yolo26/) · [Ultralytics 许可说明](https://www.ultralytics.com/license)
3. 在项目目录启动服务，然后在电脑打开 http://127.0.0.1:8765，选内置货车样片并分析。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python app.py --port 8765
```

两段测试录像归各自作者所有。货车样片基于 Fiver, der Hellseher 的视频，经过裁剪、转码和截图。车流样片由 Juan de Vojníkov 拍摄。 [货车原片与 CC BY-SA 4.0](https://commons.wikimedia.org/wiki/File:Verkehr_auf_Autobahn_A4_bei_Bautzen_(1).webm) · [车流原片与 CC BY-SA 3.0](https://commons.wikimedia.org/wiki/File:Praha,_provoz_v_ulici_Legerova_nedaleko_Nuselského_mostu.ogv)

## 接入树莓派和 iPhone

连到同一局域网，先确认 Windows 的 OpenSSH 能使用密钥登录树莓派，并核验树莓派的主机指纹。树莓派需要能访问 USB 摄像头和运行 `v4l2-ctl`。WSL 使用 Ubuntu 24.04 和 ROS 2 Jazzy，两个 ROS 2 终端使用相同的 `ROS_DOMAIN_ID`。 [ROS 2 Jazzy 安装说明](https://github.com/ros2/ros2_documentation/blob/jazzy/source/Installation/Ubuntu-Install-Debs.rst)

把 `safari_capture/camera.example.json` 复制为同目录 `camera.local.json`，填写自己的 SSH 用户、主机指纹文件和私钥文件路径。文件路径使用 Windows 格式，本地配置会被 Git 忽略。以下示例中的访问令牌和 IP 要换成自己的值。请为页面生成单独的长随机令牌。

在 WSL 的两个终端分别运行，每个终端先载入 ROS 2 环境并切到项目目录：

```bash
source /opt/ros/jazzy/setup.bash
export ROS_DOMAIN_ID=86 ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST
python3 safari_capture/capture.py preview YOUR_ACCESS_TOKEN
```

```bash
source /opt/ros/jazzy/setup.bash
export ROS_DOMAIN_ID=86 ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST
python3 safari_capture/capture.py camera WINDOWS_LAN_IP PI_LAN_IP
```

Windows 上在两个 PowerShell 终端启动分析服务与网页转发：

```powershell
$env:SAFARI_CAPTURE_EXPORT='http://127.0.0.1:18765/YOUR_ACCESS_TOKEN/export'
python app.py --port 8765
```

```powershell
python safari_capture/relay.py WINDOWS_LAN_IP YOUR_ACCESS_TOKEN
```

iPhone Safari 打开 `http://WINDOWS_LAN_IP:8780/YOUR_ACCESS_TOKEN/`。点「分析货车测试录像」可先验收页面。用真实摄像头时，完成抓拍后在画面上点入口线两端，再点一下场内，最后提交分析。所有服务只用于场内联调。