# FreeDuet

Use a tablet or phone as an extra display. It has no accounts, no plans and no licence checks.

1. Make the host a second desktop region. On Linux, use `xrandr --setmonitor`, or a dummy HDMI plug. On Windows, install a virtual display driver. On macOS, use BetterDisplay.
2. Run `python3 server.py --region 1920x1080+1920+0 --fps 60 --quality 4 --token secret`.
3. Open `http://<host-ip>:8080/?t=secret` on the tablet and tap Fullscreen.

Requires `ffmpeg`. Touch forwarding on Linux also requires `xdotool`.

`--codec h264` streams H.264 instead of MJPEG, which uses much less Wi-Fi bandwidth. Use `--encoder h264_nvenc` or `h264_vaapi` for hardware encoding, and `--bitrate` to tune it. The browser plays it through Media Source Extensions. It needs a browser with H.264 support, and Safari on iPad is the likeliest to work. MJPEG remains the default because it works everywhere.

Mouse and touch events are forwarded. Scrolling works. Frame rate and quality are set by the flags.

Not built yet: pressure-sensitive Apple Pencil input, a USB (wired) transport, audio, and touch injection on Windows and macOS.
The stream is plain MJPEG over your LAN, so use `--token` and a trusted network.
