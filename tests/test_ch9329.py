import unittest
from unittest.mock import Mock

from webkvm.ch9329 import CH9329, CH9329Error, CMD_GET_INFO, CMD_KB_GENERAL, CMD_MS_ABS, CMD_MS_REL, MAX_REL


def response(command, data, address=0):
    packet = bytes([0x57, 0xAB, address, command, len(data)]) + data
    return packet[:5], packet[5:] + bytes([sum(packet) & 0xFF])


class ResponseTests(unittest.TestCase):
    def setUp(self):
        self.chip = CH9329()
        self.chip._ser = Mock()

    def test_short_info_does_not_crash_and_next_poll_recovers(self):
        for data in (b"", b"\x30", b"\x30\x01"):
            with self.subTest(data=data):
                self.chip._set(chip=True, usb=True)
                self.chip._ser.read.side_effect = response(0x81, data)
                self.chip._poll_info()
                self.assertFalse(self.chip.status()["chip"])
                self.assertFalse(self.chip.status()["usb"])
        self.chip._ser.read.side_effect = response(0x81, b"\x30\x01\x07")
        self.chip._poll_info()
        status = self.chip.status()
        for key in ("chip", "usb", "num", "caps", "scroll"):
            self.assertTrue(status[key])
        self.assertEqual(status["version"], "V1.0")

    def test_rejects_wrong_command_or_address(self):
        for command, address in ((0x82, 0), (0x81, 1)):
            with self.subTest(command=command, address=address):
                self.chip._ser.read.side_effect = response(command, b"\x00", address)
                with self.assertRaises(CH9329Error):
                    self.chip._xfer(CMD_GET_INFO, b"")

    def test_empty_error_response_is_protocol_error(self):
        self.chip._ser.read.side_effect = response(0xC1, b"")
        with self.assertRaises(CH9329Error):
            self.chip._xfer(CMD_GET_INFO, b"")


class JiggleTests(unittest.TestCase):
    def setUp(self):
        self.chip = CH9329(jiggle=True, jiggle_interval=60)
        self.chip._set(serial=True, chip=True, usb=True)
        self.chip._last_input = 0.0

    def test_moves_and_returns_when_idle(self):
        self.assertTrue(self.chip.jiggle_tick(now=60.0))
        items = list(self.chip._items)
        self.assertEqual([c for c, *_ in items], [CMD_MS_REL, CMD_MS_REL])
        dx = [d[2] - 256 if d[2] > 127 else d[2] for _, d, *_ in items]
        self.assertEqual(sum(dx), 0)
        self.assertTrue(all(d[1] == 0 for _, d, *_ in items))
        self.assertFalse(self.chip.jiggle_tick(now=61.0))  # 剛移動過，重新計時

    def test_skips_when_not_idle_disabled_or_unplugged(self):
        self.assertFalse(self.chip.jiggle_tick(now=59.0))
        self.chip._set(usb=False)
        self.assertFalse(self.chip.jiggle_tick(now=120.0))
        self.chip._set(usb=True)
        self.chip.set_jiggle(False)
        self.assertFalse(self.chip.jiggle_tick(now=1e9))
        self.assertFalse(self.chip._items)

    def test_skips_while_key_or_button_held(self):
        self.chip._held = [(0x04, None)]
        self.assertFalse(self.chip.jiggle_tick(now=120.0))
        self.chip._held, self.chip._buttons = [], 1
        self.assertFalse(self.chip.jiggle_tick(now=120.0))

    def test_user_input_resets_idle_timer(self):
        self.chip.key(0x04, True)
        self.chip.key(0x04, False)
        self.chip._items.clear()
        self.assertFalse(self.chip.jiggle_tick())

    def test_interval_is_clamped(self):
        self.assertEqual(CH9329(jiggle_interval=1).status()["jiggle_interval"], 5)


class RelativeMouseTests(unittest.TestCase):
    def setUp(self):
        self.chip = CH9329()
        self.chip._set(serial=True)

    def _total(self):
        moves = [d for c, d, *_ in self.chip._items if c == CMD_MS_REL]
        return tuple(sum(d[i] - 256 if d[i] > 127 else d[i] for d in moves) for i in (2, 3))

    def test_huge_move_is_clamped(self):
        self.chip.mouse_rel(10**18, -10**18, 0)
        self.assertEqual(self._total(), (MAX_REL, -MAX_REL))
        self.assertLessEqual(len(self.chip._items), 33)

    def test_normal_move_is_unchanged(self):
        self.chip.mouse_rel(300, -5, 1)
        self.assertEqual(self._total(), (300, -5))


class DiscardMouseTests(unittest.TestCase):
    """session 結束後，它尚未送出的滑鼠按下不得以任何形式送到被控端。"""

    def setUp(self):
        self.chip = CH9329()
        self.chip._set(serial=True)

    def _as(self, owner, method, *args):
        with self.chip.owned_by(owner):
            getattr(self.chip, method)(*args)

    def _send(self):
        """取出所有待送項目，回傳滑鼠報告的 (按鍵, x, y, 滾輪)；相對模式沒有座標。"""
        sent = []
        while item := self.chip._take(0):
            cmd, d = item[:2]
            if cmd == CMD_MS_ABS:
                sent.append((d[1], *CH9329._report_pos(d), d[6]))
            elif cmd == CMD_MS_REL:
                sent.append((d[1], None, None, d[4]))
        return sent

    def test_unsent_press_is_not_resent(self):
        self._as("a", "mouse_abs", 10, 20, 0)
        self._send()
        self._as("a", "mouse_abs", 500, 600, 1)
        self.chip.discard("a")
        self.chip.release_all()
        self.assertEqual(set(self._send()), {(0, 10, 20, 0)})

    def test_unsent_press_does_not_travel_with_others_wheel(self):
        self._as("a", "mouse_abs", 10, 20, 0)
        self._send()
        self._as("a", "mouse_abs", 500, 600, 1)
        self._as("b", "mouse_wheel", 1)
        self.chip.discard("a")
        self.assertEqual(self._send(), [(0, 10, 20, 1), (0, 10, 20, 0)])

    def test_unsent_relative_press_does_not_travel_with_others_wheel(self):
        self._as("a", "mouse_rel", 0, 0, 1)
        self._as("b", "mouse_wheel", 1)
        self.chip.discard("a")
        self.assertEqual(self._send(), [(0, None, None, 1), (0, None, None, 0)])

    def test_dropped_release_is_replaced_at_last_sent_position(self):
        self._as("a", "mouse_abs", 10, 20, 1)
        self._send()
        self._as("a", "mouse_abs", 500, 600, 1)
        self._as("a", "mouse_abs", 500, 600, 0)
        self.chip.discard("a")
        self.assertEqual(self._send(), [(0, 10, 20, 0)])

    def test_others_own_press_is_kept(self):
        self._as("a", "mouse_abs", 10, 20, 1)
        self._as("b", "mouse_abs", 30, 40, 1)
        self._as("b", "mouse_abs", 50, 60, 1)
        self._as("b", "mouse_wheel", 1)
        self.chip.discard("a")
        self.assertEqual(self._send(), [(1, 50, 60, 0), (1, 50, 60, 1), (1, 50, 60, 0)])
        self.assertEqual(self.chip._buttons, 1)

    def test_coalesced_move_of_others_is_kept(self):
        self._as("a", "mouse_abs", 10, 20, 1)
        self._as("b", "mouse_abs", 30, 40, 0)
        self._as("b", "mouse_abs", 50, 60, 0)
        self.chip.discard("a")
        self.assertEqual(self._send(), [(0, 30, 40, 0), (0, 50, 60, 0), (0, 50, 60, 0)])

    def test_held_button_survives_serial_reconnect(self):
        self._as("a", "mouse_abs", 10, 20, 1)
        self.chip._close_serial()
        self.chip._set(serial=True)
        self._as("a", "mouse_wheel", 1)
        self.assertEqual(self._send(), [(1, 10, 20, 1)])

    def test_malformed_message_does_not_take_over_mouse_state(self):
        self._as("a", "mouse_abs", 500, 600, 1)
        with self.assertRaises(ValueError):
            self._as("b", "mouse_abs", "zz", 0, 0)
        self.chip.discard("a")
        self.assertEqual({r[0] for r in self._send()}, {0})

    def test_press_lost_with_serial_port_does_not_come_back(self):
        self._as("a", "mouse_abs", 500, 600, 1)
        self.chip._close_serial()
        self.chip._set(serial=True)
        self.chip.discard("a")
        self._as("b", "mouse_wheel", 1)
        self.assertEqual({r[0] for r in self._send()}, {0})

    def test_ended_sessions_coalesced_move_is_dropped(self):
        self._as("a", "mouse_abs", 10, 20, 0)
        self._send()
        self._as("a", "mouse_abs", 500, 600, 0)
        self.chip.discard("a")
        self.assertEqual(self._send(), [(0, 10, 20, 0)])

    def test_release_stays_attributed_to_ended_session(self):
        self._as("a", "mouse_abs", 10, 20, 1)
        self._send()
        self._as("a", "mouse_abs", 500, 600, 1)
        self.chip.release_all()  # 另一條連線中斷
        self.chip.discard("a")
        self.assertEqual({r[:3] for r in self._send()}, {(0, 10, 20)})


class HeldKeyTests(unittest.TestCase):
    def setUp(self):
        self.chip = CH9329()
        self.chip._set(serial=True)

    def _as(self, owner, method, *args):
        with self.chip.owned_by(owner):
            getattr(self.chip, method)(*args)

    def _reports(self):
        sent = []
        while item := self.chip._take(0):
            sent.append(item[1])
        return sent

    @staticmethod
    def _kb(mods=0, *keys):
        return bytes([mods, 0, *keys] + [0] * (6 - len(keys)))

    def test_unsent_key_does_not_travel_with_others_input(self):
        self._as("a", "key", 0x28, True)
        self._as("a", "key", 0xE3, True)
        self._as("b", "key", 0x04, True)
        self._as("b", "combo", [0xE0, 0x05])
        self.chip.discard("a")
        self._as("b", "key", 0x04, False)
        self.assertEqual(self._reports(), [
            self._kb(0, 4), self._kb(1, 5), self._kb(), self._kb(0, 4), self._kb()])

    def test_keys_of_two_sessions_combine(self):
        self._as("a", "key", 0xE1, True)
        self._as("b", "key", 0x04, True)
        self._as("a", "key", 0x04, False)
        self.assertEqual(self._reports(), [self._kb(2), self._kb(2, 4), self._kb(2)])

    def test_disconnect_releases_only_own_keys_and_buttons(self):
        self._as("a", "key", 0x28, True)
        self._as("b", "key", 0x04, True)
        self._as("b", "mouse_abs", 10, 20, 1)
        self._reports()
        self.chip.release_owned("a")
        self.assertEqual(self._reports(), [self._kb(0, 4)])
        self.assertEqual(self.chip._buttons, 1)
        self.chip.release_owned("b")
        self.assertEqual(self._reports(), [self._kb(), bytes([2, 0, 10, 0, 20, 0, 0])])

    def test_half_typed_character_is_released_before_others_text(self):
        self._as("a", "type_text", "a")
        self._as("b", "type_text", "a")
        self.assertEqual(self.chip._take(0)[1], self._kb(0, 4))
        self.chip.discard("a")
        self.assertEqual(self._reports(), [self._kb(), self._kb(0, 4), self._kb(), self._kb()])

    def test_unsent_position_is_forgotten_after_others_relative_move(self):
        self._as("a", "mouse_abs", 10, 20, 0)
        self._reports()
        self._as("a", "mouse_abs", 500, 600, 0)
        self._as("b", "mouse_rel", 5, 0, 0)
        self.chip.discard("a")
        self.assertEqual(self._reports(), [bytes([1, 0, 5, 0, 0]), bytes([2, 0, 10, 0, 20, 0, 0])])

    def test_only_the_session_that_filled_the_queue_is_blamed(self):
        for _ in range(10):
            self._as("a", "type_text", "x" * 5000)
        self._as("b", "key", 0x04, True)
        self.assertFalse(self.chip.overfilled_by("a", 2000))
        self.assertTrue(self.chip.overfilled_by("a", 1000))
        self.assertFalse(self.chip.overfilled_by("b", 1000))
        self.assertTrue(self.chip.overfilled_by("b", 500))

    def test_switching_mouse_mode_releases_held_button(self):
        self.chip.mouse_rel(0, 0, 1)
        self.chip.mouse_abs(10, 20, 0)
        self.chip.mouse_abs(10, 20, 1)
        self.chip.mouse_rel(5, 0, 1)
        self.chip.mouse_rel(0, 0, 0)
        self.assertEqual(self._reports(), [
            bytes([1, 1, 0, 0, 0]), bytes([1, 0, 0, 0, 0]),
            bytes([2, 0, 10, 0, 20, 0, 0]), bytes([2, 1, 10, 0, 20, 0, 0]),
            bytes([2, 0, 10, 0, 20, 0, 0]), bytes([1, 1, 5, 0, 0]), bytes([1, 0, 0, 0, 0])])


class TextTests(unittest.TestCase):
    def setUp(self):
        self.chip = CH9329()
        self.chip._set(serial=True)

    def _reports(self):
        reports = []
        while item := self.chip._take(0):
            reports.append(item[:2])
        return reports

    @staticmethod
    def _kb(mods=0, usage=0):
        return CMD_KB_GENERAL, bytes([mods, 0, usage, 0, 0, 0, 0, 0])

    def test_text_is_expanded_in_order(self):
        self.chip.key(0xE0, True)
        self.assertEqual(self.chip.type_text("aB\r中"), 1)
        self.chip.key(0xE0, False)
        self.assertEqual(self._reports(), [
            self._kb(1), self._kb(0, 4), self._kb(), self._kb(2, 5), self._kb(), self._kb(1), self._kb()])
        self.assertEqual(self.chip.pending(), 0)

    def test_text_without_typable_characters(self):
        self.assertEqual(self.chip.type_text("中"), 1)
        self.assertEqual(self._reports(), [self._kb()])

    def test_long_text_stays_small_in_queue(self):
        for _ in range(100):
            self.chip.type_text("a" * 5000)
        self.assertEqual(len(self.chip._items), 200)
        self.assertEqual(self.chip.pending(), 200 + 100 * 100)
        self.assertEqual(len(self._reports()), 100 * 10001)
        self.assertEqual(self.chip.pending(), 0)

    def test_discard_in_the_middle_of_text(self):
        for owner, text in (("a", "aaaa"), ("b", "bb")):
            with self.chip.owned_by(owner):
                self.chip.type_text(text)
        for _ in range(3):
            self.chip._take(0)
        self.chip.discard("a")
        self.assertEqual(self._reports(), [
            self._kb(), self._kb(0, 5), self._kb(), self._kb(0, 5), self._kb(), self._kb()])
        self.assertEqual(self.chip.pending(), 0)

    def test_discard_of_other_owner_keeps_typing_position(self):
        for owner, text in (("a", "ab"), ("b", "zz")):
            with self.chip.owned_by(owner):
                self.chip.type_text(text)
        self.chip._take(0)
        self.chip.discard("b")
        self.assertEqual(self._reports(), [self._kb(), self._kb(0, 5), self._kb(), self._kb()])

    def test_serial_error_in_the_middle_of_text(self):
        self.chip.type_text("abc")
        self.chip._take(0)
        self.chip._close_serial()
        self.chip._set(serial=True)
        self.chip.type_text("z")
        self.assertEqual(self._reports(), [self._kb(0, 0x1D), self._kb(), self._kb()])


if __name__ == "__main__":
    unittest.main()
