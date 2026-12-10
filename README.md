# cam-hls

在树莓派上用浏览器观看 USB 摄像头直播。FFmpeg 按需采集视频并生成 HLS，Python 服务提供播放器、在线人数和聊天室。默认画面为 720p、15 fps，音频默认关闭。

## 快速开始

准备一台支持 `h264_v4l2m2m` 硬件编码的树莓派和一个 USB 摄像头。在 Raspberry Pi OS 上安装依赖并克隆项目到代码使用的目录。

```bash
sudo apt install git python3 ffmpeg v4l-utils
sudo mkdir -p /root/work
sudo git clone https://github.com/Kaxtrel/cam-hls.git /root/work/cam-hls
sudo ls -l /dev/v4l/by-id/
```

把 `ffmpeg-control` 中的 `VIDEO_DEVICE` 改为本机摄像头的设备路径，然后启动服务。

```bash
sudo /root/work/cam-hls/server.py
```

在同一局域网的浏览器中打开 `http://<树莓派 IP>:8080/`。首次播放时 FFmpeg 启动，约 90 秒没有播放请求后自动停止。如果播放列表返回 HTTP 503 并提示找不到设备，检查 USB 连接和 `VIDEO_DEVICE`。

## 文件

- `server.py` 提供 HTTP、HLS 和聊天接口。
- `ffmpeg-control` 启停 FFmpeg，切片保存在 `/run/cam-hls/`。
- `www/` 存放播放页面和图标。
