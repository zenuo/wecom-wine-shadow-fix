#!/usr/bin/env python3
"""企业微信 Wine 阴影窗清理。

根因：Alt+Tab 失焦时 Wine 会把无标题阴影 Dialog 重新 map，并叠在新焦点窗口之上；
同时 xfwm 的 cycle_raise=false 不会抬升新窗口。本脚本监听 X 事件，立刻 unmap 阴影，
并在焦点离开企业微信时 lower 其主窗口。

当前针对 XFCE（xfwm4）+ X11 环境验证。
"""

from __future__ import annotations

import os
import subprocess
import time

from Xlib import X, display
from Xlib.error import BadWindow, DisplayConnectionError

KNOWN_WIDTHS = {640, 476, 560, 320, 232}
SHADOW_PAD_MAX = 80
POLL_WHEN_IDLE = 0.15


def ensure_xauth() -> None:
    os.environ.setdefault("DISPLAY", ":0")
    xauth = os.environ.get("XAUTHORITY")
    if xauth and os.path.exists(xauth):
        return
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or "wx"
    for candidate in (
        f"/run/lightdm/{user}/xauthority",
        os.path.expanduser("~/.Xauthority"),
    ):
        if os.path.exists(candidate):
            os.environ["XAUTHORITY"] = candidate
            return


def get_wm_class(win) -> tuple[str, str] | None:
    try:
        cls = win.get_wm_class()
        if not cls:
            return None
        return cls[0] or "", cls[1] or ""
    except BadWindow:
        return None


def get_window_name(dpy, win, net_wm_name, utf8) -> str:
    try:
        prop = win.get_full_property(net_wm_name, utf8)
        if prop and prop.value:
            val = prop.value
            if isinstance(val, (bytes, bytearray)):
                return val.decode("utf-8", "replace")
            return str(val)
    except BadWindow:
        return ""
    try:
        name = win.get_wm_name()
        if isinstance(name, (bytes, bytearray)):
            return name.decode("utf-8", "replace")
        return name or ""
    except BadWindow:
        return ""


def get_geom(win) -> tuple[int, int] | None:
    try:
        g = win.get_geometry()
        return int(g.width), int(g.height)
    except BadWindow:
        return None


def is_viewable(win) -> bool:
    try:
        return win.get_attributes().map_state == X.IsViewable
    except BadWindow:
        return False


def is_wxwork(win) -> bool:
    cls = get_wm_class(win)
    return bool(cls) and (cls[0] == "wxwork.exe" or cls[1] == "wxwork.exe")


def is_shadow(width: int, height: int, main: tuple[int, int] | None) -> bool:
    if width in KNOWN_WIDTHS:
        return False
    if 20 < height < 100 and width / max(height, 1) > 30:
        return True
    if main is None:
        return False
    dw, dh = width - main[0], height - main[1]
    if dw < 0 or dh < 0 or (dw == 0 and dh == 0):
        return False
    return dw <= SHADOW_PAD_MAX and dh <= SHADOW_PAD_MAX


def client_windows(dpy, net_client_atom):
    """用 _NET_CLIENT_LIST，避免 WM reparent 后扫不到真实客户窗。"""
    root = dpy.screen().root
    try:
        prop = root.get_full_property(net_client_atom, X.AnyPropertyType)
    except BadWindow:
        return []
    if not prop or not prop.value:
        return []
    wins = []
    for wid in prop.value:
        try:
            wins.append(dpy.create_resource_object("window", int(wid)))
        except BadWindow:
            continue
    return wins


def collect_wx_windows(dpy, net_client_atom, net_wm_name, utf8):
    mains = []
    nameless = []
    for win in client_windows(dpy, net_client_atom):
        if not is_wxwork(win):
            continue
        geom = get_geom(win)
        if not geom:
            continue
        name = get_window_name(dpy, win, net_wm_name, utf8)
        if name == "企业微信":
            mains.append((win, geom))
        elif not name:
            nameless.append((win, geom))

    # 标题解码失败时：取面积最大的可见大窗当主窗
    if not mains:
        sized = []
        for win in client_windows(dpy, net_client_atom):
            if not is_wxwork(win) or not is_viewable(win):
                continue
            geom = get_geom(win)
            if not geom:
                continue
            w, h = geom
            if w >= 400 and h >= 400:
                sized.append((win, geom, w * h))
        if sized:
            sized.sort(key=lambda x: x[2], reverse=True)
            mains = [(sized[0][0], sized[0][1])]
            for win, geom, _ in sized[1:]:
                nameless.append((win, geom))

    main_size = mains[0][1] if mains else None
    main_wins = [w for w, _ in mains if is_viewable(w)]
    shadows = [
        w
        for w, geom in nameless
        if is_viewable(w) and is_shadow(geom[0], geom[1], main_size)
    ]
    return main_wins, shadows, main_size


def active_window(dpy, net_active_atom):
    root = dpy.screen().root
    try:
        prop = root.get_full_property(net_active_atom, X.AnyPropertyType)
    except BadWindow:
        return None
    if not prop or not prop.value:
        return None
    wid = int(prop.value[0])
    if not wid:
        return None
    return dpy.create_resource_object("window", wid)


def stacking_ids(dpy, net_stacking_atom) -> list[int]:
    root = dpy.screen().root
    try:
        prop = root.get_full_property(net_stacking_atom, X.AnyPropertyType)
    except BadWindow:
        return []
    if not prop or not prop.value:
        return []
    return [int(x) for x in prop.value]


def unmap_win(win) -> None:
    try:
        win.unmap()
        win.display.flush()
    except BadWindow:
        pass


def lower_win(win) -> None:
    try:
        win.configure(stack_mode=X.Below)
        win.display.flush()
    except BadWindow:
        pass


def wxwork_running() -> bool:
    try:
        subprocess.check_output(["pgrep", "-f", r"WXWork\.exe"], text=True)
        return True
    except subprocess.CalledProcessError:
        return False
    except FileNotFoundError:
        return bool(os.popen("ps -ef | grep '[W]XWork.exe'").read().strip())


def fix_once(dpy, atoms) -> None:
    if not wxwork_running():
        return

    net_client, net_active, net_stacking, net_wm_name, utf8 = atoms
    main_wins, shadows, _main_size = collect_wx_windows(
        dpy, net_client, net_wm_name, utf8
    )
    for win in shadows:
        unmap_win(win)

    active = active_window(dpy, net_active)
    if active is None or is_wxwork(active):
        return

    order = stacking_ids(dpy, net_stacking)
    try:
        active_id = int(active.id)
    except BadWindow:
        return
    if active_id not in order:
        return
    active_idx = order.index(active_id)

    # 主窗 + 仍可见的无标题 wxwork 窗，只要叠在当前焦点之上就按下
    to_lower = list(main_wins)
    for win in client_windows(dpy, net_client):
        if not is_wxwork(win) or not is_viewable(win):
            continue
        if win in to_lower:
            continue
        name = get_window_name(dpy, win, net_wm_name, utf8)
        if not name:
            to_lower.append(win)

    for win in to_lower:
        try:
            wid = int(win.id)
        except BadWindow:
            continue
        if wid in order and order.index(wid) > active_idx:
            lower_win(win)


def watch_window(win) -> None:
    try:
        win.change_attributes(event_mask=X.StructureNotifyMask)
    except BadWindow:
        pass


def main() -> None:
    ensure_xauth()
    while True:
        try:
            dpy = display.Display()
            break
        except DisplayConnectionError:
            time.sleep(1)

    # 窗口快速销毁时的 BadWindow 属预期，不要刷 journal
    dpy.set_error_handler(lambda *args, **kwargs: None)

    root = dpy.screen().root
    net_active = dpy.intern_atom("_NET_ACTIVE_WINDOW")
    net_stacking = dpy.intern_atom("_NET_CLIENT_LIST_STACKING")
    net_client = dpy.intern_atom("_NET_CLIENT_LIST")
    net_wm_name = dpy.intern_atom("_NET_WM_NAME")
    utf8 = dpy.intern_atom("UTF8_STRING")
    atoms = (net_client, net_active, net_stacking, net_wm_name, utf8)

    root.change_attributes(
        event_mask=X.PropertyChangeMask | X.SubstructureNotifyMask
    )
    for win in client_windows(dpy, net_client):
        watch_window(win)
    dpy.flush()

    last_poll = 0.0
    while True:
        got_event = False
        while dpy.pending_events():
            ev = dpy.next_event()
            got_event = True
            if ev.type in (X.MapNotify, X.CreateNotify):
                watch_window(ev.window)
            if ev.type == X.PropertyNotify and ev.atom in (
                net_active,
                net_stacking,
                net_client,
            ):
                fix_once(dpy, atoms)

        now = time.monotonic()
        if got_event or now - last_poll >= POLL_WHEN_IDLE:
            fix_once(dpy, atoms)
            last_poll = now

        time.sleep(0.02 if got_event else 0.05)


if __name__ == "__main__":
    main()
