import unittest
from unittest import mock

from omarchy_last_session import hypr, proc, session
from omarchy_last_session.restore import scrolling
from tests.helpers import client, saved_window


def seat(win, column, row, width=0.5, last=False):
    win.update(scrolling_column=column, scrolling_row=row, scrolling_width=width, scrolling_last=last)
    return win


def native_seat(column, row=0, width=0.5, last=False, at=(0, 0), size=(800, 600), monitor=0, workspace="2"):
    return hypr.ScrollingSeat(column, row, width, last, at, size, monitor, workspace)


class ScrollingTests(unittest.TestCase):
    def test_repl_rows_are_parsed_and_bad_rows_ignored(self):
        reply = (
            "0xa 1 2 0.75 1 -300 20 800 600 1 name:Work space\n"
            "0xb 0 0 nan 0 0 0 800 600 0 2\n"
            "0xc -1 0 0.5 0 0 0 800 600 0 2\n"
            "0xd 0 0 0.5 0 0 0 800 0 0 2\nolder release"
        )
        with mock.patch.object(hypr, "_request", return_value=reply):
            self.assertEqual(
                hypr.get_scrolling_seats(),
                {"0xa": native_seat(1, 2, 0.75, True, at=(-300, 20), monitor=1, workspace="name:Work space")},
            )

    def test_snapshot_takes_geometry_with_the_seat_but_does_not_mix_workspaces(self):
        tiled = client("a", address="0xa")
        floating = client("b", address="0xb", floating=True)
        moved = client("c", address="0xc")
        clients = {"0xa": tiled, "0xb": floating, "0xc": moved}
        native = {
            "0xa": native_seat(1, 2, 0.7, True, at=(135, 455), size=(900, 430)),
            "0xc": native_seat(0, at=(960, 24), workspace="3"),
        }
        with (
            mock.patch.object(hypr, "get_managed_clients", return_value=clients),
            mock.patch.object(hypr, "get_scrolling_seats", return_value=native) as read,
            mock.patch.object(hypr, "get_monitor_layout", return_value={}),
            mock.patch.object(session, "read_kitty_sessions", return_value={}),
            mock.patch.object(session, "write_kitty_sessions"),
            mock.patch.object(proc, "require_compositor"),
            mock.patch.object(session.relaunch, "build_relaunch_command", return_value="/bin/app"),
        ):
            result = session.snapshot_windows()
        read.assert_called_once()
        self.assertEqual(
            [
                result[0][key]
                for key in ("scrolling_column", "scrolling_row", "scrolling_width", "scrolling_last")
            ],
            [1, 2, 0.7, True],
        )
        self.assertEqual((result[0]["at"], result[0]["size"]), ([135, 455], [900, 430]))
        self.assertNotIn("scrolling_column", result[1])
        self.assertNotIn("scrolling_column", result[2])
        self.assertEqual((result[2]["at"], result[2]["size"]), (moved["at"], moved["size"]))

    def test_reconstruction_only_runs_when_the_complete_live_layout_is_rightward(self):
        a = seat(saved_window("a"), 0, 0, last=True)
        b = seat(saved_window("b"), 1, 0)
        pairs = [(a, "0xa"), (b, "0xb")]
        for case in (
            "right",
            "unmarked",
            "left",
            "down",
            "up",
            "unknown",
            "dwindle",
            "missing",
            "extra",
            "fullscreen",
        ):
            with self.subTest(case=case):
                a["scrolling_last"] = case != "unmarked"
                second_at = {"left": (-810, 0), "down": (0, 610), "up": (0, -610)}.get(case, (810, 0))
                live = [client("a", address="0xa"), client("b", address="0xb", at=list(second_at))]
                seats = {"0xa": native_seat(0), "0xb": native_seat(1, at=second_at)}
                if case == "extra":
                    live.append(client("extra", address="0xff"))
                    seats["0xff"] = native_seat(2, at=(1620, 0))
                elif case == "fullscreen":
                    live.append(client("overlay", address="0xff", floating=True, fullscreen=2))
                elif case == "unknown":
                    seats["0xb"] = native_seat(0, row=1, at=(0, 300))
                replies = {
                    "workspaces": [
                        {
                            "id": 2,
                            "tiledLayout": "dwindle" if case == "dwindle" else "scrolling",
                            "monitor": "m",
                        }
                    ],
                    "clients": live,
                    "monitors": [{"name": "m", "focused": True, "activeWorkspace": {"id": 2}}],
                }
                with (
                    mock.patch.object(hypr, "query", side_effect=replies.__getitem__),
                    mock.patch.object(hypr, "get_scrolling_seats", return_value=seats),
                    mock.patch.object(hypr, "dispatch"),
                    mock.patch.object(scrolling, "_rebuild", return_value=True) as rebuild,
                ):
                    scrolling.restore([a, b], pairs[:1] if case == "missing" else pairs)
                if case in ("right", "unmarked"):
                    rebuild.assert_called_once_with(pairs, 0)
                else:
                    rebuild.assert_not_called()

    def test_old_snapshot_does_not_query_compositor(self):
        with mock.patch.object(hypr, "query") as query:
            scrolling.restore([saved_window("a")], [])
            query.assert_not_called()

    def test_focus_failure_does_not_dispatch_layout_action(self):
        with (
            mock.patch.object(hypr, "dispatch", return_value=True),
            mock.patch.object(hypr, "eval_lua", return_value=True) as evaluate,
            mock.patch.object(hypr, "query", return_value={"address": "0xb"}),
        ):
            self.assertFalse(scrolling._action("0xa", "consume"))
        evaluate.assert_not_called()

    def assert_sent_only_with_focus_check(self, request, message):
        """`request` ends before `message` unless the tile still has focus on the shown workspace."""
        at = request.index(f"hl.dsp.layout('{message}')")
        for check in (
            "active.id == target.id",
            "not hl.get_active_special_workspace()",
            "focused.address == window.address",
        ):
            self.assertLess(request.index(check), at, check)

    def test_a_layout_message_goes_out_in_one_request_with_the_check_that_the_tile_has_focus(self):
        """Layout messages act on the focused monitor's shown workspace. Sent in a request of their
        own, a workspace switch landing first would resize or scroll the newly shown workspace."""
        with (
            mock.patch.object(hypr, "dispatch", return_value=True) as dispatch,
            mock.patch.object(hypr, "eval_lua", return_value=True) as evaluate,
            mock.patch.object(hypr, "query", return_value={"address": "0xa"}),
        ):
            self.assertTrue(scrolling._action("0xa", "colresize 0.35"))
        self.assertNotIn("hl.dsp.layout", dispatch.call_args.args[0])
        request = evaluate.call_args.args[0]
        self.assertIn("hl.get_window('address:0xa')", request)
        self.assert_sent_only_with_focus_check(request, "colresize 0.35")

    def test_swap_uses_window_targets(self):
        with mock.patch.object(hypr, "dispatch", return_value=True) as dispatch:
            self.assertTrue(scrolling._swap("0xa", "0xb"))
        self.assertEqual(
            dispatch.call_args.args[0],
            "hl.dsp.window.swap({ window = 'address:0xa', target = 'address:0xb' })",
        )

    def test_stack_boundaries_scale_to_live_extent_and_reject_wrong_axis(self):
        a = seat(saved_window("a", at=(0, 100), size=(800, 290)), 0, 0)
        b = seat(saved_window("b", at=(0, 400), size=(800, 700)), 0, 1, last=True)
        pairs = [(a, "0xa"), (b, "0xb")]
        live = [
            client("a", address="0xa", at=[0, 50], size=[800, 740]),
            client("b", address="0xb", at=[0, 800], size=[800, 750]),
        ]
        with mock.patch.object(hypr, "query", return_value=live):
            self.assertEqual(scrolling._row_targets(pairs), {"0xb": 500})
            live[1]["at"][0] = 100
            self.assertIsNone(scrolling._row_targets(pairs))

    def test_upward_boundaries_move_top_down_to_redistribute_space(self):
        a = seat(saved_window("a", at=(0, 0), size=(800, 100)), 0, 0)
        b = seat(saved_window("b", at=(0, 100), size=(800, 100)), 0, 1)
        c = seat(saved_window("c", at=(0, 200), size=(800, 800)), 0, 2, last=True)
        pairs = [(a, "0xa"), (b, "0xb"), (c, "0xc")]
        live = [
            client("a", address="0xa", at=[0, 0], size=[800, 333]),
            client("b", address="0xb", at=[0, 333], size=[800, 333]),
            client("c", address="0xc", at=[0, 666], size=[800, 334]),
        ]
        moves = []

        def resize(command):
            address = "0xb" if "address:0xb" in command else "0xc"
            moves.append(address)
            window = next(window for window in live if window["address"] == address)
            window["at"][1] = {"0xb": 100, "0xc": 200}[address]
            return True

        with (
            mock.patch.object(hypr, "query", return_value=live),
            mock.patch.object(hypr, "dispatch", side_effect=resize),
            mock.patch.object(scrolling, "_focus", return_value=True),
        ):
            self.assertTrue(scrolling._resize_rows(pairs))
        self.assertEqual(moves, ["0xb", "0xc"])

    def test_clamped_rows_do_not_prevent_later_restore_passes(self):
        a = seat(saved_window("a"), 0, 0)
        b = seat(saved_window("b"), 0, 1, last=True)
        pairs = [(a, "0xa"), (b, "0xb")]
        live = [client("b", address="0xb", at=[0, 200])]
        with (
            mock.patch.object(scrolling, "_row_targets", return_value={"0xb": 100}),
            mock.patch.object(hypr, "query", return_value=live),
            mock.patch.object(hypr, "dispatch", return_value=True),
            mock.patch.object(scrolling, "_focus", return_value=True),
            mock.patch.object(scrolling, "log"),
        ):
            self.assertTrue(scrolling._resize_rows(pairs))

    def test_resize_dispatch_failure_stops_the_pass(self):
        b = seat(saved_window("b"), 0, 1, last=True)
        with (
            mock.patch.object(scrolling, "_row_targets", return_value={"0xb": 100}),
            mock.patch.object(hypr, "query", return_value=[client("b", address="0xb", at=[0, 200])]),
            mock.patch.object(hypr, "dispatch", return_value=False),
            mock.patch.object(scrolling, "_focus", return_value=True),
        ):
            self.assertFalse(scrolling._resize_rows([(b, "0xb")]))

    def test_rebuild_orders_stacks_resizes_and_focuses_saved_window(self):
        a = seat(saved_window("a", at=(0, 0), size=(800, 290)), 0, 0, 0.35)
        b = seat(saved_window("b", at=(0, 300), size=(800, 700)), 0, 1, 0.35)
        c = seat(saved_window("c", at=(900, 0)), 1, 0, 0.74, True)
        pairs = [(c, "0xc"), (b, "0xb"), (a, "0xa")]
        columns = [["0xc", "0xb"], ["0xa"]]
        widths = {}
        actions = []

        def read():
            return {
                addr: native_seat(i, j, widths.get(column[0], 0.5))
                for i, column in enumerate(columns)
                for j, addr in enumerate(column)
            }

        def action(addr, command):
            actions.append((addr, command))
            i = next(i for i, col in enumerate(columns) if addr in col)
            if command == "promote":
                columns[i].remove(addr)
                columns.insert(i + 1, [addr])
            elif command == "swapcol l":
                columns[i - 1], columns[i] = columns[i], columns[i - 1]
            elif command == "consume":
                columns[i].append(columns[i + 1].pop(0))
                if not columns[i + 1]:
                    columns.pop(i + 1)
            elif command.startswith("colresize "):
                widths[columns[i][0]] = float(command.split()[1])
            return True

        live = [
            client("b", address="0xb", at=[0, 340], size=[800, 660]),
            client("a", address="0xa", at=[0, 0], size=[800, 330]),
            client("c", address="0xc", at=[507, 0]),
        ]

        def dispatch_resize(command):
            if "resize" in command:
                live[0]["at"][1] = 300
            return True

        def evaluate(code):
            if "move 393" in code:
                live[2]["at"][0] = 900
            return True

        def swap(first, second):
            i = next(i for i, col in enumerate(columns) if first in col)
            j = next(i for i, col in enumerate(columns) if second in col)
            columns[i], columns[j] = columns[j], columns[i]
            return True

        with (
            mock.patch.object(hypr, "get_scrolling_seats", side_effect=read),
            mock.patch.object(
                hypr,
                "query",
                side_effect=lambda command: {"address": "0xc"} if command == "activewindow" else live,
            ),
            mock.patch.object(hypr, "dispatch", side_effect=dispatch_resize) as dispatch,
            mock.patch.object(hypr, "eval_lua", side_effect=evaluate) as evaluated,
            mock.patch.object(scrolling, "_action", side_effect=action),
            mock.patch.object(scrolling, "_swap", side_effect=swap) as swapped,
            mock.patch.object(scrolling, "_focus", return_value=True) as focus,
        ):
            self.assertTrue(scrolling._rebuild(pairs, 0))
        self.assertLessEqual(swapped.call_count, len(pairs))
        self.assertEqual(columns, [["0xa", "0xb"], ["0xc"]])
        self.assertIn(("0xa", "colresize 0.35"), actions)
        self.assertIn(("0xc", "colresize 0.74"), actions)
        self.assertTrue(any("y = 40" in call.args[0] for call in dispatch.call_args_list))
        self.assert_sent_only_with_focus_check(evaluated.call_args.args[0], "move 393")
        self.assertEqual(focus.call_args.args, ("0xc",))

    def test_viewport_move_puts_the_saved_lower_row_back_in_focus_without_rescrolling(self):
        a = seat(saved_window("a"), 0, 0)
        b = seat(saved_window("b", at=(200, 300)), 0, 1, last=True)
        c = seat(saved_window("c"), 1, 0)
        live = [
            client("a", address="0xa", at=[30, 0]),
            client("b", address="0xb", at=[30, 300]),
            client("c", address="0xc", at=[840, 0]),
        ]
        active = "0xa"

        def dispatch(command):
            nonlocal active
            if "focus" in command:
                active = "0xb"
                live[1]["at"][0] = 30
            return True

        def eval_lua(code):
            nonlocal active
            if "move 170" in code:
                live[1]["at"][0] = 200
                active = "0xa"
            elif "inhibit_scroll" in code:
                active = "0xb"
            return True

        with (
            mock.patch.object(
                hypr, "query", side_effect=lambda cmd: live if cmd == "clients" else {"address": active}
            ),
            mock.patch.object(hypr, "dispatch", side_effect=dispatch) as send,
            mock.patch.object(hypr, "eval_lua", side_effect=eval_lua) as evaluate,
        ):
            self.assertTrue(scrolling._viewport([(a, "0xa"), (b, "0xb"), (c, "0xc")], 0))
        self.assertEqual((active, live[1]["at"][0]), ("0xb", 200))
        self.assertNotIn("hl.dsp.layout", send.call_args.args[0])
        move, request = (call.args[0] for call in evaluate.call_args_list)
        self.assert_sent_only_with_focus_check(move, "move 170")
        self.assertIn("hl.get_window('address:0xb')", request)
        self.assertLess(request.index("active.id == target.id"), request.index("hl.dispatch(inhibit)"))
        self.assertLess(request.index("hl.dispatch(inhibit)"), request.index("pcall(hl.dispatch, focus)"))
        self.assertLess(request.index("pcall(hl.dispatch, focus)"), request.index("hl.dispatch(release)"))

    def test_a_view_that_cut_the_center_column_comes_back_by_fitting_the_saved_column(self):
        """Hyprland ends `move` by fitting the column at the screen's center into view, so a saved
        view that cut it comes back short. The saved tile sat against the far edge, where fitting
        its column from there puts it."""
        a = seat(saved_window("a"), 0, 0)
        b = seat(saved_window("b", at=(1062, 0)), 1, 0, last=True)
        live = [client("a", address="0xa", at=[-200, 0]), client("b", address="0xb", at=[900, 0])]
        active = "0xb"

        def dispatch(command):
            nonlocal active
            if "address:0xb" in command:
                active = "0xb"
            return True

        def eval_lua(code, fitted_x):
            nonlocal active
            if "move 162" in code:
                live[0]["at"][0], live[1]["at"][0], active = -105, 1157, "0xa"
            elif "fit_into_view" in code:
                live[1]["at"][0] = fitted_x
            elif "inhibit_scroll" in code:
                active = "0xb"
            return True

        for fitted_x, lands in ((1062, True), (1157, False)):
            with self.subTest(fitted_x=fitted_x):
                live[1]["at"][0] = 900
                with (
                    mock.patch.object(
                        hypr,
                        "query",
                        side_effect=lambda cmd: live if cmd == "clients" else {"address": active},
                    ),
                    mock.patch.object(hypr, "dispatch", side_effect=dispatch),
                    mock.patch.object(
                        hypr, "eval_lua", side_effect=lambda code, x=fitted_x: eval_lua(code, x)
                    ) as sent,
                ):
                    self.assertEqual(scrolling._viewport([(a, "0xa"), (b, "0xb")], 0), lands)
                self.assertEqual(active, "0xb")
                requests = [call.args[0] for call in sent.call_args_list]
                self.assert_sent_only_with_focus_check(requests[0], "move 162")
                self.assert_sent_only_with_focus_check(requests[-1], "fit_into_view")

    def test_viewport_is_not_guessed_without_a_saved_focused_tile(self):
        a = seat(saved_window("a"), 0, 0)
        b = seat(saved_window("b"), 1, 0)
        with mock.patch.object(hypr, "dispatch") as dispatch:
            self.assertTrue(scrolling._viewport([(a, "0xa"), (b, "0xb")], 0))
        dispatch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
