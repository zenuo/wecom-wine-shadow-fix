# wecom-wine-shadow-fix

修复在 Linux 上通过 Wine 运行**企业微信（WeCom / WXWork）**时，窗口阴影层抢占置顶、导致 **Alt+Tab 需要切换两次**才能真正切到其他应用的问题。

## 适用环境

- **桌面环境：XFCE（xfwm4）**
- 显示服务器：**X11**（含 LightDM 登录的常见 Fedora / Ubuntu XFCE 配置）
- 应用：Wine 运行的 Windows 版企业微信（`WXWork.exe` / `wxwork.exe`）
- 已在该企业微信版本上测试：[WeCom_4.1.28.6005.exe](https://dldir1.qq.com/wework/work_weixin/WeCom_4.1.28.6005.exe)

> 本仓库脚本在 **XFCE + X11** 下验证。其他桌面（GNOME / KDE）或 Wayland 未保证可用；原理类似，但窗口管理与焦点行为可能不同。

## 问题现象

企业微信在最上层时，按一次 Alt+Tab：

1. 焦点可能已经切到其他应用，但
2. 企业微信（或其 Wine 阴影 Dialog 窗）仍压在最上面

往往需要再切一次，其他窗口才会真正露出来。

## 原因简述

1. Wine / 企业微信会创建**无标题阴影窗**（尺寸通常比主窗口略大一圈，或细长标题条），`_NET_WM_WINDOW_TYPE_DIALOG`。
2. Alt+Tab 失焦时，Wine 常会把该阴影窗**重新 map**，并叠到新焦点窗口之上。
3. XFCE 默认可能关闭 `cycle_raise`：Alt+Tab **只换焦点、不抬升**目标窗口，主窗口仍压在上面。

## 脚本做什么

`wecom_wine_shadow_fix.py`（本机服务也可指向同逻辑的 `wecom_shadow_window_close.py`）会：

- 以 X 事件驱动为主（`select` 等待），企微未运行时约每 3 秒检查一次
- **企业微信拥有焦点时**：不拆阴影，避免主窗变成透明残影
- **焦点离开后**：给主窗加上 `_NET_WM_STATE_BELOW` 沉到底层；**阴影窗一律 unmap**（避免透明残影）
- 优先用 `_NET_CLIENT_LIST` + root 直系子窗（覆盖 override-redirect）；状态未变时不重复发 BELOW 请求


## 依赖

Fedora 示例：

```bash
sudo dnf install python3-xlib
```

Debian / Ubuntu 示例：

```bash
sudo apt install python3-xlib
```

脚本需要能访问当前 X 会话（`DISPLAY` / `XAUTHORITY`）。若用 systemd 用户服务启动，请显式设置这两个环境变量。

## 快速使用

```bash
chmod +x wecom_wine_shadow_fix.py
./wecom_wine_shadow_fix.py
```

建议用 systemd 用户服务常驻（按本机路径与显示环境修改）：

```ini
[Unit]
Description=Wecom Shadow Window Close
After=graphical-session.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 /path/to/wecom_wine_shadow_fix.py
Restart=on-failure
RestartSec=5
Environment=DISPLAY=:0
Environment=XAUTHORITY=/run/lightdm/%u/xauthority

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now wecom-shadow.service
```

LightDM 下 `XAUTHORITY` 常见为 `/run/lightdm/$USER/xauthority`；若登录管理器不同，请改成实际路径（也可用会话里的 `echo $XAUTHORITY` 查看）。

## 建议一并调整的 XFCE 设置

让 Alt+Tab 抬升选中的窗口：

```bash
xfconf-query -c xfwm4 -p /general/cycle_raise -s true
```

## 可选：Wine 注册表

部分环境可再设置（需重启企业微信 / wineserver）：

```bash
WINEPREFIX=~/.wine wine reg add 'HKEY_CURRENT_USER\Software\Wine\X11 Driver' /v UseTakeFocus /t REG_SZ /d N /f
```

## License

MIT（若你之后补充 `LICENSE` 文件即可）
