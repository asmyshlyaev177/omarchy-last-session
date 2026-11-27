import unittest
from unittest import mock

from omarchy_last_session import hypr, session
from omarchy_last_session.restore import scrolling
from tests.helpers import client, saved_window


def seat(win, column, row, width=0.5, last=False):
    win.update(scrolling_column=column, scrolling_row=row, scrolling_width=width, scrolling_last=last)
    return win


class ScrollingTests(unittest.TestCase):
    def test_repl_rows_are_parsed_and_bad_rows_ignored(self):
        reply = "0xa 1 2 0.75 1\n0xb 0 0 nan 0\n0xc -1 0 0.5 0\nolder release"
        with mock.patch.object(hypr, "_request", return_value=reply):
            self.assertEqual(hypr.get_scrolling_seats(), {"0xa": hypr.ScrollingSeat(1, 2, 0.75, True)})

    def test_snapshot_records_native_seats_once(self):
        tiled = client("a", address="0xa")
        floating = client("b", address="0xb", floating=True)
        with (
            mock.patch.object(hypr, "get_managed_clients", return_value={"0xa": tiled, "0xb": floating}),
            mock.patch.object(
                hypr, "get_scrolling_seats", return_value={"0xa": hypr.ScrollingSeat(1, 2, 0.7, True)}
            ) as read,
            mock.patch.object(hypr, "get_monitor_layout", return_value={}),
            mock.patch.object(session, "write_kitty_sessions", return_value={}),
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
        self.assertNotIn("scrolling_column", result[1])

    def test_incomplete_or_non_scrolling_workspace_is_untouched(self):
        a = seat(saved_window("a"), 0, 0, last=True)
        b = seat(saved_window("b"), 1, 0)
        live = [client("a", address="0xa"), client("b", address="0xb")]
        monitors = [{"name": "m", "focused": True, "activeWorkspace": {"id": 1}}]
        for layout, pairs in [("scrolling", [(a, "0xa")]), ("dwindle", [(a, "0xa"), (b, "0xb")])]:

            def query(cmd, layout=layout):
                return {
                    "workspaces": [{"id": 2, "tiledLayout": layout}],
                    "clients": live,
                    "monitors": monitors,
                }[cmd]

            with (
                mock.patch.object(hypr, "query", side_effect=query),
                mock.patch.object(hypr, "get_scrolling_direction", return_value="right"),
                mock.patch.object(hypr, "dispatch") as dispatch,
            ):
                scrolling.restore([a, b], pairs)
                dispatch.assert_not_called()

    def test_unknown_or_non_rightward_direction_is_untouched(self):
        a = seat(saved_window("a"), 0, 0, last=True)
        for direction in ("left", "down", ""):
            with (
                mock.patch.object(hypr, "query", return_value=[{"id": 2, "tiledLayout": "scrolling"}]),
                mock.patch.object(hypr, "get_scrolling_direction", return_value=direction),
                mock.patch.object(hypr, "dispatch") as dispatch,
            ):
                scrolling.restore([a], [(a, "0xa")])
                dispatch.assert_not_called()

    def test_old_snapshot_does_not_query_compositor(self):
        with mock.patch.object(hypr, "query") as query:
            scrolling.restore([saved_window("a")], [])
            query.assert_not_called()

    def test_focus_failure_does_not_dispatch_layout_action(self):
        with (
            mock.patch.object(hypr, "dispatch", return_value=True) as dispatch,
            mock.patch.object(hypr, "query", return_value={"address": "0xb"}),
        ):
            self.assertFalse(scrolling._action("0xa", "consume"))
        self.assertEqual(dispatch.call_count, 1)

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
                addr: hypr.ScrollingSeat(i, j, widths.get(column[0], 0.5), False)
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
            if "move 393" in command:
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
        self.assertEqual(dispatch.call_args.args[0], "hl.dsp.layout('move 393')")
        self.assertEqual(focus.call_args.args, ("0xc",))

    def test_extra_live_tile_and_fullscreen_float_make_workspace_ineligible(self):
        a = seat(saved_window("a"), 0, 0, last=True)
        for extra in [
            client("excluded", address="0xff"),
            client("overlay", address="0xff", floating=True, fullscreen=2),
        ]:
            replies = {
                "workspaces": [{"id": 2, "tiledLayout": "scrolling"}],
                "clients": [client("a", address="0xa"), extra],
                "monitors": [],
            }
            with (
                mock.patch.object(
                    hypr, "query", side_effect=lambda command, replies=replies: replies[command]
                ),
                mock.patch.object(hypr, "get_scrolling_direction", return_value="right"),
                mock.patch.object(hypr, "dispatch") as dispatch,
            ):
                scrolling.restore([a], [(a, "0xa")])
                dispatch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
