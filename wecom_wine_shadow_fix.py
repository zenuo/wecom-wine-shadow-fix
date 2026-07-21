#!/usr/bin/env python3
"""企业微信 Wine 窗口层级修复（针对 XFCE + X11）。

问题：
1) Alt+Tab 后 Wine 阴影 Dialog 会重新 map 并压住新焦点窗口；
2) 若直接 unmap 阴影，主窗口常残留在最上层，看起来像透明遮罩；
3) 仅 lower 到当前焦点之下时，企业微信仍会盖住其它更早的窗口。

策略：
- 企业微信拥有焦点：取消 BELOW，不拆阴影。
- 焦点离开：给主窗/阴影加上 _NET_WM_STATE_BELOW（沉底）；
  若阴影仍异常置顶，再 unmap 阴影。
"""

from __future__ import annotations

import os
import subprocess
import time

from Xlib import X, display
from Xlib.error import BadWindow, DisplayConnectionError
from Xlib.protocol import event

KNOWN_WIDTHS = {640, 476, 560, 320, 232}
SHADOW_PAD_MAX = 80
POLL_WHEN_IDLE = 0.15

# _NET_WM_STATE action
_NET_WM_STATE_REMOVE = 0
_NET_WM_STATE_ADD = 1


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


def walk_wxwork(dpy, root):
    found = []

    def walk(win):
        try:
            if is_wxwork(win):
                found.append(win)
        except BadWindow:
            return
        try:
            children = win.query_tree().children
        except BadWindow:
            return
        for ch in children:
            walk(ch)

    walk(root)
    return found


def collect_wx_windows(dpy, net_client_atom, net_wm_name, utf8):
    seen = set()
    wins = []
    for win in client_windows(dpy, net_client_atom) + walk_wxwork(
        dpy, dpy.screen().root
    ):
        try:
            wid = int(win.id)
        except BadWindow:
            continue
        if wid in seen:
            continue
        seen.add(wid)
        wins.append(win)

    mains = []
    nameless = []
    for win in wins:
        geom = get_geom(win)
        if not geom:
            continue
        name = get_window_name(dpy, win, net_wm_name, utf8)
        if name == "企业微信":
            mains.append((win, geom))
        elif not name:
            nameless.append((win, geom))

    if not mains:
        sized = []
        for win in wins:
            if not is_viewable(win):
                continue
            geom = get_geom(win)
            if not geom:
                continue
            w, h = geom
            if w >= 400 and h >= 400:
                name = get_window_name(dpy, win, net_wm_name, utf8)
                if name and name != "企业微信":
                    continue
                sized.append((win, geom, w * h))
        if sized:
            sized.sort(key=lambda x: x[2], reverse=True)
            mains = [(sized[0][0], sized[0][1])]
            for win, geom, _ in sized[1:]:
                if get_window_name(dpy, win, net_wm_name, utf8) == "":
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


def set_below_state(dpy, win, enable: bool, atoms) -> None:
    """通过 EWMH 请求加减 _NET_WM_STATE_BELOW。"""
    root = dpy.screen().root
    net_wm_state, net_wm_state_below = atoms
    try:
        ev = event.ClientMessage(
            window=win,
            client_type=net_wm_state,
            data=(
                32,
                [
                    _NET_WM_STATE_ADD if enable else _NET_WM_STATE_REMOVE,
                    net_wm_state_below,
                    0,
                    1,  # source indication: application
                    0,
                ],
            ),
        )
        mask = X.SubstructureRedirectMask | X.SubstructureNotifyMask
        root.send_event(ev, event_mask=mask)
        dpy.flush()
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


def above_active(order: list[int], active_id: int, wid: int) -> bool:
    if active_id not in order:
        return True
    if wid not in order:
        return True
    return order.index(wid) > order.index(active_id)


def fix_once(dpy, atoms) -> None:
    if not wxwork_running():
        return

    (
        net_client,
        net_active,
        net_stacking,
        net_wm_name,
        utf8,
        net_wm_state,
        net_wm_state_below,
    ) = atoms
    main_wins, shadows, _main_size = collect_wx_windows(
        dpy, net_client, net_wm_name, utf8
    )

    active = active_window(dpy, net_active)
    if active is None:
        return

    state_atoms = (net_wm_state, net_wm_state_below)

    # 焦点在企业微信：取消沉底，保留阴影
    if is_wxwork(active):
        for win in main_wins + shadows:
            set_below_state(dpy, win, False, state_atoms)
        return

    # 焦点离开：主窗沉底，避免“透明残影”盖住其它应用
    for win in main_wins:
        set_below_state(dpy, win, True, state_atoms)
        lower_win(win)

    # 阴影：先沉底/lower；若仍压在当前焦点上再 unmap
    order = stacking_ids(dpy, net_stacking)
    try:
        active_id = int(active.id)
    except BadWindow:
        return

    for win in shadows:
        set_below_state(dpy, win, True, state_atoms)
        lower_win(win)

    order = stacking_ids(dpy, net_stacking)
    for win in shadows:
        if not is_viewable(win):
            continue
        try:
            wid = int(win.id)
        except BadWindow:
            continue
        if above_active(order, active_id, wid):
            unmap_win(win)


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

    dpy.set_error_handler(lambda *args, **kwargs: None)

    root = dpy.screen().root
    net_active = dpy.intern_atom("_NET_ACTIVE_WINDOW")
    net_stacking = dpy.intern_atom("_NET_CLIENT_LIST_STACKING")
    net_client = dpy.intern_atom("_NET_CLIENT_LIST")
    net_wm_name = dpy.intern_atom("_NET_WM_NAME")
    utf8 = dpy.intern_atom("UTF8_STRING")
    net_wm_state = dpy.intern_atom("_NET_WM_STATE")
    net_wm_state_below = dpy.intern_atom("_NET_WM_STATE_BELOW")
    atoms = (
        net_client,
        net_active,
        net_stacking,
        net_wm_name,
        utf8,
        net_wm_state,
        net_wm_state_below,
    )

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
