"""Unit tests for the pure logic of magic_mouse_gestures. Never touches real devices.

Run from the repo root: python3 -m unittest
"""

import errno
import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import libevdev  # noqa: E402

import magic_mouse_gestures as mmg  # noqa: E402

EV = libevdev.InputEvent
ABS = libevdev.EV_ABS
REL = libevdev.EV_REL
KEY = libevdev.EV_KEY
SYN = mmg.SYN


class FakeClone:
    def __init__(self):
        self.sent = []

    def send_events(self, events):
        self.sent.extend(e for e in events if e.code != libevdev.EV_SYN.SYN_REPORT)


class FakeCtrl:
    def __init__(self, held=False):
        self.is_held = held

    def held(self, now):
        return self.is_held


class FakeGnome:
    def __init__(self):
        self.calls = []

    def toggle_overview(self):
        self.calls.append("overview")

    def switch_workspace(self, direction):
        self.calls.append(("workspace", direction))


def motion_frame():
    return [EV(REL.REL_X, 3), EV(REL.REL_Y, 1)]


class TouchWatchdogTest(unittest.TestCase):
    def setUp(self):
        mmg.TouchWatchdog.last_reconnect = -mmg.STALL_RETRY
        patcher = mock.patch.object(mmg.subprocess, "run",
                                    return_value=subprocess.CompletedProcess([], 0))
        self.run = patcher.start()
        self.addCleanup(patcher.stop)

    def stall(self, wd, start=1000.0, frames=mmg.STALL_MOTION_FRAMES, tracker=None):
        """Feeds motion-only frames spread over STALL_MIN_SECONDS; returns the first True index."""
        step = mmg.STALL_MIN_SECONDS / (frames - 1)
        for i in range(frames):
            now = start + i * step
            if tracker:
                for e in motion_frame():
                    tracker.handle(e, now)
                tracker.frame_done(now)
            if wd.frame(motion_frame(), now):
                return i
        return None

    def test_reconnects_after_stall(self):
        wd = mmg.TouchWatchdog("AA:BB")
        self.assertEqual(self.stall(wd), mmg.STALL_MOTION_FRAMES - 1)
        verbs = [c.args[0][1] for c in self.run.call_args_list]
        self.assertEqual(verbs, ["disconnect", "connect"])

    def test_touch_event_resets(self):
        wd = mmg.TouchWatchdog("AA:BB")
        self.assertIsNone(self.stall(wd, frames=mmg.STALL_MOTION_FRAMES - 1))
        wd.frame([EV(ABS.ABS_MT_POSITION_X, 10)], 2000.0)
        self.assertEqual(wd.frames, 0)

    def test_needs_min_seconds_too(self):
        wd = mmg.TouchWatchdog("AA:BB")
        for i in range(mmg.STALL_MOTION_FRAMES * 2):
            self.assertFalse(wd.frame(motion_frame(), 1000.0 + i * 0.001))
        self.run.assert_not_called()

    def test_frames_without_motion_do_not_count(self):
        wd = mmg.TouchWatchdog("AA:BB")
        wd.frame([EV(KEY.BTN_LEFT, 1)], 1.0)
        self.assertEqual(wd.frames, 0)

    def test_no_address_never_reconnects(self):
        wd = mmg.TouchWatchdog("")
        self.assertIsNone(self.stall(wd))
        self.run.assert_not_called()

    def test_retry_interval(self):
        wd = mmg.TouchWatchdog("AA:BB")
        self.assertIsNotNone(self.stall(wd, start=1000.0))
        self.assertIsNone(self.stall(wd, start=1100.0))
        self.assertIsNotNone(self.stall(wd, start=1000.0 + mmg.STALL_RETRY + 100))

    def test_bluetoothctl_failure_is_survived(self):
        self.run.side_effect = OSError("no bluetoothctl")
        wd = mmg.TouchWatchdog("AA:BB")
        with self.assertLogs(mmg.log, "WARNING"):
            self.assertIsNotNone(self.stall(wd))

    def test_bluetoothctl_nonzero_exit_is_logged(self):
        self.run.return_value = subprocess.CompletedProcess([], 1)
        wd = mmg.TouchWatchdog("AA:BB")
        with self.assertLogs(mmg.log, "WARNING") as logs:
            self.stall(wd)
        self.assertTrue(any("exited with 1" in line for line in logs.output))

    def test_stall_with_a_finger_stuck_down(self):
        # The stall can begin while a finger rests on the surface: its lift is then never
        # reported, so the tracker keeps a contact forever. The watchdog must still fire.
        tracker = mmg.GestureTracker(FakeGnome(), mmg.Scroller(FakeClone()))
        for e in (EV(ABS.ABS_MT_TRACKING_ID, 1), EV(ABS.ABS_MT_POSITION_X, 900),
                  EV(ABS.ABS_MT_POSITION_Y, 900)):
            tracker.handle(e, 999.0)
        wd = mmg.TouchWatchdog("AA:BB")
        self.assertIsNotNone(self.stall(wd, tracker=tracker))
        self.assertTrue(tracker.contacts)


class ScrollerTest(unittest.TestCase):
    def test_emit_hires_and_notches(self):
        clone = FakeClone()
        s = mmg.Scroller(clone)
        s.emit(0, 130.5)
        codes = [(e.code, e.value) for e in clone.sent]
        self.assertIn((REL.REL_WHEEL_HI_RES, 130), codes)
        self.assertIn((REL.REL_WHEEL, 1), codes)
        self.assertAlmostEqual(s.acc[1], 0.5)
        self.assertEqual(s.notch[1], 10)

    def test_emit_negative_notches(self):
        clone = FakeClone()
        s = mmg.Scroller(clone)
        s.emit(0, -250)
        self.assertIn((REL.REL_WHEEL, -2), [(e.code, e.value) for e in clone.sent])
        self.assertEqual(s.notch[1], -10)

    def test_ctrl_drops_scroll(self):
        clone = FakeClone()
        s = mmg.Scroller(clone, FakeCtrl(held=True))
        s.emit(0, 500)
        self.assertEqual(clone.sent, [])

    def test_ctrl_ends_glide(self):
        clone = FakeClone()
        ctrl = FakeCtrl(held=True)
        s = mmg.Scroller(clone, ctrl)
        s.velocity, s.last_tick = (0.0, 5000.0), 0.0
        s.tick(0.008)
        self.assertIsNone(s.velocity, "Ctrl must end the glide, not just mute it")
        ctrl.is_held = False
        s.tick(0.016)
        self.assertEqual(clone.sent, [])

    def test_momentum_after_fling_then_decays_to_stop(self):
        clone = FakeClone()
        s = mmg.Scroller(clone)
        c = mmg.Contact(0.0)
        c.update("x", 1000)
        c.update("y", 1000)
        s.touch(c, 0.0)
        c.update("y", 1000 - mmg.SCROLL_DEADZONE)  # leaves the dead zone: starts scrolling
        s.touch(c, 0.01)
        self.assertTrue(s.scrolling)
        self.assertEqual(s.axis, "y")
        for i in range(2, 6):
            c.update("y", 1000 - mmg.SCROLL_DEADZONE - i * 40)
            s.touch(c, i * 0.01)
        s.release(0.06)
        self.assertIsNotNone(s.velocity)
        self.assertGreater(s.velocity[1], 0)  # finger moved up -> SCROLL_SIGN_Y flips it
        t = 0.06
        while s.velocity and t < 10:
            t += mmg.TICK
            s.tick(t)
        self.assertIsNone(s.velocity)

    def test_horizontal_start_locks_to_x(self):
        clone = FakeClone()
        s = mmg.Scroller(clone)
        c = mmg.Contact(0.0)
        c.update("x", 1000)
        c.update("y", 1000)
        c.update("x", 1000 + mmg.SCROLL_DEADZONE)
        s.touch(c, 0.0)
        self.assertEqual(s.axis, "x")
        c.update("x", 1000 + mmg.SCROLL_DEADZONE + 130)
        c.update("y", 1000 + 60)  # vertical drift is ignored once locked to x
        s.touch(c, 0.01)
        self.assertEqual([e.code for e in clone.sent], [REL.REL_HWHEEL_HI_RES, REL.REL_HWHEEL])

    def test_slow_lift_has_no_momentum(self):
        s = mmg.Scroller(FakeClone())
        c = mmg.Contact(0.0)
        c.update("x", 0)
        c.update("y", 0)
        c.update("y", 100)
        s.touch(c, 0.0)
        c.update("y", 101)
        s.touch(c, 0.01)
        c.update("y", 102)
        s.touch(c, 0.02)
        s.release(0.03)
        self.assertIsNone(s.velocity)


class GestureTrackerTest(unittest.TestCase):
    def setUp(self):
        self.gnome = FakeGnome()
        self.clone = FakeClone()
        self.tracker = mmg.GestureTracker(self.gnome, mmg.Scroller(self.clone))

    def down(self, slot, x, y, now, tid=1):
        for e in (EV(ABS.ABS_MT_SLOT, slot), EV(ABS.ABS_MT_TRACKING_ID, tid),
                  EV(ABS.ABS_MT_POSITION_X, x), EV(ABS.ABS_MT_POSITION_Y, y)):
            self.tracker.handle(e, now)
        self.tracker.frame_done(now)

    def move(self, slot, x, y, now):
        for e in (EV(ABS.ABS_MT_SLOT, slot), EV(ABS.ABS_MT_POSITION_X, x),
                  EV(ABS.ABS_MT_POSITION_Y, y)):
            self.tracker.handle(e, now)
        self.tracker.frame_done(now)

    def up(self, slot, now):
        self.tracker.handle(EV(ABS.ABS_MT_SLOT, slot), now)
        self.tracker.handle(EV(ABS.ABS_MT_TRACKING_ID, -1), now)
        self.tracker.frame_done(now)

    def tap(self, fingers, t0, lift=0.1):
        for i in range(fingers):
            self.down(i, 1000 + 300 * i, 1500, t0 + 0.01 * i)
        for i in range(fingers):
            self.up(i, t0 + lift + 0.01 * i)

    def test_two_finger_double_tap_toggles_overview(self):
        self.tap(2, 0.0)
        self.assertEqual(self.gnome.calls, [])
        self.tap(2, 0.4)
        self.assertEqual(self.gnome.calls, ["overview"])

    def test_double_tap_too_slow(self):
        self.tap(2, 0.0)
        self.tap(2, 0.2 + mmg.DOUBLE_TAP_WINDOW)
        self.assertEqual(self.gnome.calls, [])

    def test_two_finger_double_click_does_not_toggle_overview(self):
        # Fingers lifting between the clicks of a double-click make two short sessions; a
        # session that pressed the button is a click, not a tap.
        for t0 in (0.0, 0.3):
            self.down(0, 1000, 1500, t0)
            self.down(1, 1300, 1500, t0 + 0.01)
            self.tracker.handle(EV(KEY.BTN_LEFT, 1), t0 + 0.03)
            self.tracker.handle(EV(KEY.BTN_LEFT, 0), t0 + 0.08)
            self.up(0, t0 + 0.1)
            self.up(1, t0 + 0.11)
        self.assertEqual(self.gnome.calls, [])

    def test_double_tap_dbus_error_is_logged(self):
        def boom():
            raise mmg.GLib.Error("timeout")
        self.gnome.toggle_overview = boom
        self.tap(2, 0.0)
        with self.assertLogs(mmg.log, "WARNING"):
            self.tap(2, 0.4)

    def test_three_finger_tap_middle_clicks(self):
        self.tap(3, 0.0)
        self.assertEqual([(e.code, e.value) for e in self.clone.sent],
                         [(KEY.BTN_MIDDLE, 1), (KEY.BTN_MIDDLE, 0)])

    def test_three_finger_tap_rejected_when_held(self):
        with self.assertLogs(mmg.log, "INFO") as logs:
            self.tap(3, 0.0, lift=mmg.TAP3_MAX_DURATION + 0.1)
        self.assertEqual(self.clone.sent, [])
        self.assertTrue(any("too long" in line for line in logs.output))

    def test_three_finger_tap_rejected_after_click(self):
        self.down(0, 1000, 1500, 0.0)
        self.tracker.handle(EV(KEY.BTN_LEFT, 1), 0.01)
        self.tracker.handle(EV(KEY.BTN_LEFT, 0), 0.02)
        self.down(1, 1300, 1500, 0.03)
        self.down(2, 1600, 1500, 0.04)
        for i in range(3):
            self.up(i, 0.15)
        self.assertNotIn((KEY.BTN_MIDDLE, 1), [(e.code, e.value) for e in self.clone.sent])

    def test_two_finger_swipe_left_goes_right(self):
        self.down(0, 2000, 1500, 0.0)
        self.down(1, 2300, 1500, 0.0)
        self.move(0, 2000 - mmg.SWIPE_MIN_DX, 1500, 0.1)
        self.move(1, 2300 - mmg.SWIPE_MIN_DX, 1500, 0.1)
        self.assertEqual(self.gnome.calls, [("workspace", "right")])
        self.up(0, 0.2)
        self.up(1, 0.2)
        self.assertEqual(self.gnome.calls, [("workspace", "right")])

    def test_swipe_rejected(self):
        for name, d0, d1 in (("fingers apart", -1, 1), ("too short", -0.5, -0.5)):
            with self.subTest(name):
                self.setUp()
                self.down(0, 2000, 1500, 0.0)
                self.down(1, 2300, 1500, 0.0)
                self.move(0, 2000 + d0 * mmg.SWIPE_MIN_DX, 1500, 0.1)
                self.move(1, 2300 + d1 * mmg.SWIPE_MIN_DX, 1500, 0.1)
                self.assertEqual(self.gnome.calls, [])

    def test_swipe_rejected_when_mostly_vertical(self):
        self.down(0, 2000, 500, 0.0)
        self.down(1, 2300, 500, 0.0)
        dy = mmg.SWIPE_MIN_DX * mmg.SWIPE_MIN_RATIO
        self.move(0, 2000 - mmg.SWIPE_MIN_DX, 500 + dy, 0.1)
        self.move(1, 2300 - mmg.SWIPE_MIN_DX, 500 + dy, 0.1)
        self.assertEqual(self.gnome.calls, [])

    def test_three_finger_tap_rejections(self):
        late = mmg.TAP3_ARRIVAL_SPREAD + 0.05
        cases = {
            "landing spread": lambda: (self.down(0, 1000, 1500, 0.0), self.down(1, 1300, 1500, 0.0),
                                       self.down(2, 1600, 1500, late),
                                       [self.up(i, late + 0.05) for i in range(3)]),
            "lift spread": lambda: ([self.down(i, 1000 + 300 * i, 1500, 0.0) for i in range(3)],
                                    self.up(0, 0.05), self.up(1, 0.05), self.up(2, 0.05 + late)),
            "moved": lambda: ([self.down(i, 1000 + 300 * i, 1500, 0.0) for i in range(3)],
                              self.move(0, 1000, 1500 + mmg.TAP_MAX_MOVE + 1, 0.05),
                              [self.up(i, 0.1) for i in range(3)]),
            "4 touches": lambda: ([self.down(i, 1000 + 300 * i, 1500, 0.0) for i in range(3)],
                                  self.up(0, 0.05), self.down(0, 1000, 1500, 0.06, tid=2),
                                  [self.up(i, 0.1) for i in range(3)]),
        }
        for reason, script in cases.items():
            with self.subTest(reason):
                self.setUp()
                with self.assertLogs(mmg.log, "INFO") as logs:
                    script()
                self.assertEqual(self.clone.sent, [])
                self.assertTrue(any(reason in line for line in logs.output), logs.output)

    def test_click_stops_glide_and_wobble_does_not_scroll(self):
        self.tracker.scroller.velocity = (0.0, 5000.0)
        self.down(0, 1000, 1500, 0.0)
        self.move(0, 1000, 1500 + mmg.SCROLL_DEADZONE - 1, 0.01)
        self.tracker.handle(EV(KEY.BTN_LEFT, 1), 0.02)
        self.assertIsNone(self.tracker.scroller.velocity)
        self.tracker.handle(EV(KEY.BTN_LEFT, 0), 0.05)
        # Measured from where the finger was at the click, this is still inside the dead zone.
        self.move(0, 1000, 1500 + 2 * mmg.SCROLL_DEADZONE - 2, 0.06)
        self.assertFalse(self.tracker.scroller.scrolling)
        self.assertEqual(self.clone.sent, [])

    def test_long_two_finger_touch_does_not_arm_double_tap(self):
        self.tap(2, 0.0, lift=mmg.TAP_MAX_DURATION + 0.1)
        self.tap(2, 0.45)
        self.assertEqual(self.gnome.calls, [])

    def test_second_finger_ends_scroll_for_the_session(self):
        self.down(0, 1000, 1500, 0.0)
        self.move(0, 1000, 1300, 0.05)
        self.move(0, 1000, 1100, 0.1)
        self.assertTrue(self.tracker.scroller.scrolling)
        sent = len(self.clone.sent)
        self.down(1, 1500, 1500, 0.11)
        self.assertFalse(self.tracker.scroller.scrolling)
        self.up(1, 0.12)
        self.move(0, 1000, 700, 0.15)  # one finger again, but the session had two: no scroll
        self.up(0, 0.2)
        self.assertEqual(len(self.clone.sent), sent)
        self.assertIsNone(self.tracker.scroller.velocity)

    def test_finger_landing_stops_glide(self):
        self.tracker.scroller.velocity = (0.0, 5000.0)
        self.down(0, 1000, 1500, 0.0)
        self.assertIsNone(self.tracker.scroller.velocity)

    def test_one_finger_scrolls(self):
        self.down(0, 1000, 1500, 0.0)
        self.move(0, 1000, 1500 - 200, 0.05)
        self.move(0, 1000, 1500 - 400, 0.1)
        self.assertTrue(any(e.code == REL.REL_WHEEL_HI_RES for e in self.clone.sent))


class GnomeTest(unittest.TestCase):
    def gnome(self, keyboard=None):
        g = mmg.Gnome.__new__(mmg.Gnome)  # skips the real session bus
        g.bus, g.keyboard = mock.MagicMock(), keyboard
        return g

    def test_toggle_overview_sets_the_opposite(self):
        g = self.gnome()
        g.bus.call_sync.return_value = mmg.GLib.Variant("(v)", (mmg.GLib.Variant("b", True),))
        g.toggle_overview()
        get, set_ = g.bus.call_sync.call_args_list
        self.assertEqual(get.args[3], "Get")
        self.assertEqual(set_.args[3], "Set")
        self.assertEqual(set_.args[4].unpack(), ("org.gnome.Shell", "OverviewActive", False))

    def test_switch_workspace_presses_super_page(self):
        kb = FakeClone()
        self.gnome(kb).switch_workspace("right")
        self.assertEqual([(e.code, e.value) for e in kb.sent],
                         [(KEY.KEY_LEFTMETA, 1), (KEY.KEY_PAGEDOWN, 1),
                          (KEY.KEY_PAGEDOWN, 0), (KEY.KEY_LEFTMETA, 0)])


class CtrlWatchTest(unittest.TestCase):
    def watch(self, *files):
        w = mmg.CtrlWatch()
        w.fds = {f"/dev/input/event{i}": f for i, f in enumerate(files)}
        w.scanned = 100.0  # no rescan
        return w

    def test_ctrl_bit_is_read(self):
        def ioctl(f, request, state):
            if f == "ctrl":
                k = KEY.KEY_RIGHTCTRL.value
                state[k // 8] |= 1 << (k % 8)
        w = self.watch("plain", "ctrl")
        with mock.patch.object(mmg.fcntl, "ioctl", side_effect=ioctl):
            self.assertTrue(w.held(100.0))
        w = self.watch("plain")
        with mock.patch.object(mmg.fcntl, "ioctl", side_effect=ioctl):
            self.assertFalse(w.held(100.0))

    def test_unplugged_keyboard_is_dropped(self):
        f = mock.MagicMock()
        w = self.watch(f)
        with mock.patch.object(mmg.fcntl, "ioctl", side_effect=OSError(errno.ENODEV, "gone")):
            self.assertFalse(w.held(100.0))
        self.assertEqual(w.fds, {})
        f.close.assert_called_once()

    def test_rescan_keeps_keyboards_only(self):
        files = {p: mock.MagicMock(name=p) for p in ("/dev/input/event1", "/dev/input/event2")}

        def open_(path, mode):
            if path == "/dev/input/event3":
                raise PermissionError(errno.EACCES, "no access")
            return files[path]

        def device(f):
            d = mock.MagicMock()
            d.has.return_value = f is files["/dev/input/event1"]
            return d
        w = mmg.CtrlWatch()
        with mock.patch.object(mmg.glob, "glob", return_value=["/dev/input/event1", "/dev/input/event2",
                                                               "/dev/input/event3"]), \
                mock.patch.object(mmg, "open", open_, create=True), \
                mock.patch.object(mmg.libevdev, "Device", side_effect=device), \
                mock.patch.object(mmg.fcntl, "ioctl") as ioctl:
            self.assertFalse(w.held(100.0))  # first call scans
            self.assertEqual(list(w.fds), ["/dev/input/event1"])
            files["/dev/input/event2"].close.assert_called_once()
            files["/dev/input/event1"].close.assert_not_called()
            self.assertEqual(ioctl.call_count, 1)
            with mock.patch.object(w, "rescan") as rescan:
                w.held(100.0 + mmg.KEYBOARD_RESCAN)       # not yet due
                rescan.assert_not_called()
                w.held(100.0 + mmg.KEYBOARD_RESCAN + 0.1)
                rescan.assert_called_once()


class FindMagicMouseTest(unittest.TestCase):
    def test_skips_clone_and_other_devices(self):
        def device(name, vendor=0x004C, product=0x0269, mt=True):
            d = mock.MagicMock()
            d.name, d.id = name, {"vendor": vendor, "product": product}
            d.has.return_value = mt
            return d
        devices = {
            "/dev/input/event1": device("Magic Mouse" + mmg.CLONE_SUFFIX),
            "/dev/input/event2": device("Keyboard", vendor=0x1234),
            "/dev/input/event3": device("Magic Mouse", mt=False),
            "/dev/input/event4": device("Magic Mouse"),
        }
        opened = []

        def open_(path, mode):
            opened.append(path)
            return mock.mock_open()()
        with mock.patch.object(mmg.glob, "glob", return_value=list(devices)), \
                mock.patch.object(mmg, "open", open_, create=True), \
                mock.patch.object(mmg.libevdev, "Device", side_effect=lambda f: devices[opened[-1]]):
            self.assertEqual(mmg.find_magic_mouse(), "/dev/input/event4")


class MainTest(unittest.TestCase):
    def test_disconnect_is_survived_other_errors_raise(self):
        run = mock.Mock(side_effect=[OSError(errno.ENODEV, "gone"), OSError(errno.EACCES, "no")])
        with mock.patch.object(sys, "argv", ["mmg"]), \
                mock.patch.object(mmg.logging, "basicConfig"), \
                mock.patch.object(mmg, "Gnome"), mock.patch.object(mmg, "make_keyboard"), \
                mock.patch.object(mmg, "find_magic_mouse", return_value="/dev/input/event4"), \
                mock.patch.object(mmg, "run", run), \
                mock.patch.object(mmg.gc, "collect") as collect:
            with self.assertLogs(mmg.log, "INFO") as logs, self.assertRaises(OSError) as err:
                mmg.main()
        self.assertEqual(err.exception.errno, errno.EACCES)
        self.assertIn("Magic Mouse disconnected", logs.output[-1])
        collect.assert_called_once()

    def test_waiting_for_mouse_is_logged_once(self):
        sleep = mock.Mock(side_effect=[None, None, KeyboardInterrupt])
        with mock.patch.object(sys, "argv", ["mmg"]), \
                mock.patch.object(mmg.logging, "basicConfig"), \
                mock.patch.object(mmg, "Gnome"), mock.patch.object(mmg, "make_keyboard"), \
                mock.patch.object(mmg, "find_magic_mouse", return_value=None), \
                mock.patch.object(mmg.time, "sleep", sleep):
            with self.assertLogs(mmg.log, "INFO") as logs, self.assertRaises(KeyboardInterrupt):
                mmg.main()
        self.assertEqual(logs.output, ["INFO:magic-mouse-gestures:waiting for a Magic Mouse..."])
        self.assertEqual(sleep.call_count, 3)


class FakeDevice:
    """Stands in for libevdev.Device in run(): scripted events() batches, then ENODEV.

    After the batch that is `dropping`, events() raises EventsDroppedException and sync()
    yields `sync_events`.
    """

    def __init__(self, batches, sync_events=(), dropping=None):
        self.batches = list(batches)
        self.sync_events = sync_events
        self.dropping = dropping
        self.name = "Magic Mouse"
        self.uniq = "AA:BB"
        self.clone = FakeClone()
        self.ungrabbed = False

    def grab(self):
        pass

    def ungrab(self):
        self.ungrabbed = True

    def create_uinput_device(self):
        return self.clone

    def events(self):
        if not self.batches:
            raise OSError(errno.ENODEV, "gone")
        batch = self.batches.pop(0)
        yield from batch
        if batch is self.dropping:
            raise libevdev.EventsDroppedException()

    def sync(self):
        yield from self.sync_events


class RunTest(unittest.TestCase):
    def run_device(self, dev):
        """Runs run() over a FakeDevice, keeping the GestureTracker it builds in self.tracker."""
        real_tracker = mmg.GestureTracker

        def tracker(*a):
            self.tracker = real_tracker(*a)
            return self.tracker

        fd = mock.MagicMock()
        open_ = mock.mock_open()
        open_.return_value = fd
        fd.__enter__.return_value = fd
        with mock.patch.object(mmg, "open", open_, create=True), \
                mock.patch.object(mmg.os, "set_blocking"), \
                mock.patch.object(mmg.libevdev, "Device", return_value=dev), \
                mock.patch.object(mmg.select, "select", return_value=([fd], [], [])), \
                mock.patch.object(mmg, "CtrlWatch", FakeCtrl), \
                mock.patch.object(mmg, "GestureTracker", tracker):
            mmg.run("/dev/input/event99", FakeGnome())

    def sent(self, dev):
        return [(e.code, e.value) for e in dev.clone.sent]

    def test_events_dropped_resync_reaches_clone_and_tracker(self):
        # A button release lost to SYN_DROPPED must still reach the clone (or the button sticks)
        # and the tracker (or buttons_down stays 1 and scrolling never works again).
        press = [EV(KEY.BTN_LEFT, 1), SYN]
        dev = FakeDevice([press], [EV(KEY.BTN_LEFT, 0), SYN], dropping=press)
        with self.assertRaises(OSError):
            self.run_device(dev)
        self.assertEqual(self.sent(dev), [(KEY.BTN_LEFT, 1), (KEY.BTN_LEFT, 0)])
        self.assertEqual(self.tracker.buttons_down, 0)
        self.assertTrue(dev.ungrabbed)

    def test_wheel_dropped_and_pointer_scaled_with_remainder(self):
        frames = [[EV(REL.REL_X, 1), EV(REL.REL_WHEEL, 1), EV(REL.REL_WHEEL_HI_RES, 120), SYN]
                  for _ in range(4)]
        dev = FakeDevice(frames)
        with mock.patch.object(mmg, "POINTER_SCALE", 0.5), self.assertRaises(OSError):
            self.run_device(dev)
        # 4 x 0.5 = 2 pixels, sent on every second frame; no wheel event ever reaches the clone.
        self.assertEqual(self.sent(dev), [(REL.REL_X, 1), (REL.REL_X, 1)])

    def test_watchdog_reconnect_returns_and_ungrabs(self):
        dev = FakeDevice([[EV(REL.REL_X, 5), SYN], [EV(REL.REL_X, 5), SYN]])
        with mock.patch.object(mmg.TouchWatchdog, "frame", return_value=True):
            self.run_device(dev)  # returns: no ENODEV from the second batch
        self.assertEqual(self.sent(dev), [])
        self.assertEqual(len(dev.batches), 1)
        self.assertTrue(dev.ungrabbed)


if __name__ == "__main__":
    unittest.main()
