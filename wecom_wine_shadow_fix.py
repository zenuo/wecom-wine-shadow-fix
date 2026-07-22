#!/usr/bin/env python3
"""企业微信 Wine 窗口层级修复（针对 XFCE + X11）。

优化版：事件驱动为主，企微未运行时长睡；避免高频全树扫描与重复 BELOW 请求。
"""

from __future__ import annotations

import os
import select
import subprocess
import time

from Xlib import X, display
from Xlib.error import BadWindow, DisplayConnectionError
from Xlib.protocol import event

KNOWN_WIDTHS = {640, 476, 560, 320, 232}
SHADOW_PAD_MAX = 80

# 企微未运行时的检查间隔
IDLE_NO_WX_SEC = 3.0
# 企微运行中、无事件时的兜底检查间隔（仅防漏，不再 0.15s 狂扫）
IDLE_WITH_WX_SEC = 1.0
# pgrep 结果缓存
WX_RUNNING_CACHE_SEC = 1.5
# 全树扫描最少间隔（仅当 client list 找不到主窗时才用）
TREE_WALK_MIN_SEC = 5.0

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


class Fixer:
    def __init__(self, dpy: display.Display):
        self.dpy = dpy
        self.root = dpy.screen().root
        self.net_active = dpy.intern_atom("_NET_ACTIVE_WINDOW")
        self.net_stacking = dpy.intern_atom("_NET_CLIENT_LIST_STACKING")
        self.net_client = dpy.intern_atom("_NET_CLIENT_LIST")
        self.net_wm_name = dpy.intern_atom("_NET_WM_NAME")
        self.utf8 = dpy.intern_atom("UTF8_STRING")
        self.net_wm_state = dpy.intern_atom("_NET_WM_STATE")
        self.net_wm_state_below = dpy.intern_atom("_NET_WM_STATE_BELOW")

        self._wx_running_cached = False
        self._wx_running_checked_at = 0.0
        self._tree_walk_at = 0.0
        # window_id -> want_below
        self._below_desired: dict[int, bool] = {}

        self.xfd = dpy.fileno()

    def wxwork_running(self, force: bool = False) -> bool:
        now = time.monotonic()
        if (
            not force
            and now - self._wx_running_checked_at < WX_RUNNING_CACHE_SEC
        ):
            return self._wx_running_cached
        try:
            subprocess.check_output(
                ["pgrep", "-f", r"WXWork\.exe"], text=True
            )
            running = True
        except subprocess.CalledProcessError:
            running = False
        except FileNotFoundError:
            running = bool(
                os.popen("ps -ef | grep '[W]XWork.exe'").read().strip()
            )
        self._wx_running_cached = running
        self._wx_running_checked_at = now
        if not running:
            self._below_desired.clear()
        return running

    def get_wm_class(self, win) -> tuple[str, str] | None:
        try:
            cls = win.get_wm_class()
            if not cls:
                return None
            return cls[0] or "", cls[1] or ""
        except BadWindow:
            return None

    def is_wxwork(self, win) -> bool:
        cls = self.get_wm_class(win)
        return bool(cls) and (
            cls[0] == "wxwork.exe" or cls[1] == "wxwork.exe"
        )

    def get_window_name(self, win) -> str:
        try:
            prop = win.get_full_property(self.net_wm_name, self.utf8)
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

    def get_geom(self, win) -> tuple[int, int] | None:
        try:
            g = win.get_geometry()
            return int(g.width), int(g.height)
        except BadWindow:
            return None

    def is_viewable(self, win) -> bool:
        try:
            return win.get_attributes().map_state == X.IsViewable
        except BadWindow:
            return False

    def has_below_state(self, win) -> bool:
        try:
            prop = win.get_full_property(self.net_wm_state, X.AnyPropertyType)
            if not prop or not prop.value:
                return False
            return self.net_wm_state_below in prop.value
        except BadWindow:
            return False

    @staticmethod
    def is_shadow(
        width: int, height: int, main: tuple[int, int] | None
    ) -> bool:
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

    def client_windows(self):
        try:
            prop = self.root.get_full_property(
                self.net_client, X.AnyPropertyType
            )
        except BadWindow:
            return []
        if not prop or not prop.value:
            return []
        wins = []
        for wid in prop.value:
            try:
                wins.append(
                    self.dpy.create_resource_object("window", int(wid))
                )
            except BadWindow:
                continue
        return wins

    def walk_wxwork(self):
        found = []

        def walk(win):
            try:
                if self.is_wxwork(win):
                    found.append(win)
            except BadWindow:
                return
            try:
                children = win.query_tree().children
            except BadWindow:
                return
            for ch in children:
                walk(ch)

        walk(self.root)
        return found

    def collect_wx_windows(self):
        # 优先只用 _NET_CLIENT_LIST（轻量）；找不到主窗时才偶发全树扫描
        wins = []
        seen: set[int] = set()
        for win in self.client_windows():
            if not self.is_wxwork(win):
                continue
            try:
                wid = int(win.id)
            except BadWindow:
                continue
            seen.add(wid)
            wins.append(win)

        mains = []
        nameless = []
        for win in wins:
            geom = self.get_geom(win)
            if not geom:
                continue
            name = self.get_window_name(win)
            if name == "企业微信":
                mains.append((win, geom))
            elif not name:
                nameless.append((win, geom))

        now = time.monotonic()
        if not mains and now - self._tree_walk_at >= TREE_WALK_MIN_SEC:
            self._tree_walk_at = now
            for win in self.walk_wxwork():
                try:
                    wid = int(win.id)
                except BadWindow:
                    continue
                if wid in seen:
                    continue
                seen.add(wid)
                geom = self.get_geom(win)
                if not geom:
                    continue
                name = self.get_window_name(win)
                if name == "企业微信":
                    mains.append((win, geom))
                elif not name:
                    nameless.append((win, geom))

        if not mains:
            sized = []
            for win, geom in [(w, self.get_geom(w)) for w in wins]:
                if not geom or not self.is_viewable(win):
                    continue
                w, h = geom
                if w >= 400 and h >= 400:
                    name = self.get_window_name(win)
                    if name and name != "企业微信":
                        continue
                    sized.append((win, geom, w * h))
            if sized:
                sized.sort(key=lambda x: x[2], reverse=True)
                mains = [(sized[0][0], sized[0][1])]
                for win, geom, _ in sized[1:]:
                    if self.get_window_name(win) == "":
                        nameless.append((win, geom))

        main_size = mains[0][1] if mains else None
        main_wins = [w for w, _ in mains if self.is_viewable(w)]
        shadows = [
            w
            for w, geom in nameless
            if self.is_viewable(w)
            and self.is_shadow(geom[0], geom[1], main_size)
        ]
        return main_wins, shadows

    def active_window(self):
        try:
            prop = self.root.get_full_property(
                self.net_active, X.AnyPropertyType
            )
        except BadWindow:
            return None
        if not prop or not prop.value:
            return None
        wid = int(prop.value[0])
        if not wid:
            return None
        return self.dpy.create_resource_object("window", wid)

    def stacking_ids(self) -> list[int]:
        try:
            prop = self.root.get_full_property(
                self.net_stacking, X.AnyPropertyType
            )
        except BadWindow:
            return []
        if not prop or not prop.value:
            return []
        return [int(x) for x in prop.value]

    def unmap_win(self, win) -> None:
        try:
            win.unmap()
            self.dpy.flush()
        except BadWindow:
            pass

    def lower_win(self, win) -> None:
        try:
            win.configure(stack_mode=X.Below)
            self.dpy.flush()
        except BadWindow:
            pass

    def set_below_state(self, win, enable: bool) -> None:
        try:
            wid = int(win.id)
        except BadWindow:
            return

        # 已是目标状态则跳过，避免刷 X 事件推高 CPU
        desired = self._below_desired.get(wid)
        if desired is enable:
            # 再确认实际状态，避免缓存漂移
            if self.has_below_state(win) == enable:
                return

        try:
            ev = event.ClientMessage(
                window=win,
                client_type=self.net_wm_state,
                data=(
                    32,
                    [
                        _NET_WM_STATE_ADD if enable else _NET_WM_STATE_REMOVE,
                        self.net_wm_state_below,
                        0,
                        1,
                        0,
                    ],
                ),
            )
            mask = X.SubstructureRedirectMask | X.SubstructureNotifyMask
            self.root.send_event(ev, event_mask=mask)
            self.dpy.flush()
            self._below_desired[wid] = enable
        except BadWindow:
            self._below_desired.pop(wid, None)

    @staticmethod
    def above_active(order: list[int], active_id: int, wid: int) -> bool:
        if active_id not in order:
            return True
        if wid not in order:
            return True
        return order.index(wid) > order.index(active_id)

    def fix_once(self) -> None:
        if not self.wxwork_running():
            return

        main_wins, shadows = self.collect_wx_windows()
        active = self.active_window()
        if active is None:
            return

        if self.is_wxwork(active):
            for win in main_wins + shadows:
                self.set_below_state(win, False)
            return

        for win in main_wins:
            self.set_below_state(win, True)
            self.lower_win(win)

        order = self.stacking_ids()
        try:
            active_id = int(active.id)
        except BadWindow:
            return

        for win in shadows:
            self.set_below_state(win, True)
            self.lower_win(win)

        order = self.stacking_ids()
        for win in shadows:
            if not self.is_viewable(win):
                continue
            try:
                wid = int(win.id)
            except BadWindow:
                continue
            if self.above_active(order, active_id, wid):
                self.unmap_win(win)

    def drain_events(self) -> bool:
        """处理已排队事件。返回是否出现需要 fix 的事件。"""
        need_fix = False
        while self.dpy.pending_events():
            ev = self.dpy.next_event()
            if ev.type == X.PropertyNotify and ev.atom in (
                self.net_active,
                self.net_stacking,
                self.net_client,
            ):
                need_fix = True
            # Map/Create 只标记需要检查，不再给每个新窗挂 StructureNotify
            # （挂太多监听会放大事件风暴）
            elif ev.type in (X.MapNotify, X.CreateNotify):
                need_fix = True
        return need_fix

    def run(self) -> None:
        self.root.change_attributes(event_mask=X.PropertyChangeMask)
        # 只需盯 root 上的 EWMH 属性变化，不必 SubstructureNotify 全量风暴
        self.dpy.flush()

        last_idle_fix = 0.0
        while True:
            running = self.wxwork_running()
            timeout = IDLE_WITH_WX_SEC if running else IDLE_NO_WX_SEC

            # 事件驱动：阻塞等到 X 有数据或超时
            try:
                select.select([self.xfd], [], [], timeout)
            except (InterruptedError, ValueError):
                time.sleep(0.05)
                continue

            need_fix = self.drain_events()
            now = time.monotonic()
            if need_fix or now - last_idle_fix >= timeout:
                self.fix_once()
                last_idle_fix = now


def main() -> None:
    ensure_xauth()
    while True:
        try:
            dpy = display.Display()
            break
        except DisplayConnectionError:
            time.sleep(1)

    dpy.set_error_handler(lambda *args, **kwargs: None)
    Fixer(dpy).run()


if __name__ == "__main__":
    main()
