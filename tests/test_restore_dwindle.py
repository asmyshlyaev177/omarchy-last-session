"""Splitting a Dwindle workspace again from the saved rectangles."""

import io
import unittest
from unittest import mock

from omarchy_last_session import hypr
from omarchy_last_session.restore import dwindle
from tests.helpers import client, saved_window

WORKSPACE = {"id": 5, "name": "5"}
# Eight unrelated apps as they were on the desktop this went wrong on (2026-12-22).
DESKTOP = {
    "claude": (12, 38, 781, 950),
    "codex": (807, 38, 381, 230),
    "agy": (807, 282, 381, 224),
    "shell": (807, 520, 381, 225),
    "hey": (807, 759, 381, 229),
    "copilot": (1202, 38, 386, 230),
    "grok": (1202, 282, 386, 224),
    "basecamp": (1202, 520, 386, 468),
}
# The same desktop at the next reboot, with a small grid in one corner.
GRID_DESKTOP = {
    "t3code": (12, 38, 781, 950),
    "codex": (807, 38, 781, 468),
    "claude": (807, 520, 184, 225),
    "spotify": (807, 759, 184, 229),
    "aether": (1005, 520, 183, 225),
    "shell": (1005, 759, 183, 229),
    "work": (1202, 520, 386, 225),
    "agy": (1202, 759, 386, 229),
}


def boxes(places):
    return {name: (x, y, x + w, y + h) for name, (x, y, w, h) in places.items()}


class BuildTree(unittest.TestCase):
    def test_every_tile_of_a_real_desktop_has_its_split(self):
        tree = dwindle.build_tree(boxes(DESKTOP), dwindle.Options(2))
        self.assertEqual(sorted(dwindle.list_tiles(tree)), sorted(DESKTOP))
        self.assertEqual((tree.axis, tree.first), (0, "claude"))
        self.assertAlmostEqual(tree.ratio, 1, places=1)
        # Rows or columns would both do; the area is taller than wide, so Dwindle keeps rows.
        self.assertEqual(tree.second.axis, 1)
        self.assertEqual(set(dwindle.list_tiles(tree.second.second)), {"shell", "hey", "basecamp"})

    def test_a_grid_in_a_corner_has_its_splits(self):
        tree = dwindle.build_tree(boxes(GRID_DESKTOP), dwindle.Options(2))
        self.assertEqual((tree.axis, tree.first), (0, "t3code"))
        self.assertEqual((tree.second.axis, tree.second.first), (1, "codex"))
        grid = tree.second.second
        self.assertEqual((grid.axis, dwindle.list_tiles(grid.second)), (0, ["work", "agy"]))
        self.assertEqual(set(dwindle.list_tiles(grid.first)), {"claude", "spotify", "aether", "shell"})
        # A window that did not come back leaves its room to the grid, whose splits stay.
        kept = dwindle.keep_tiles(tree, set(GRID_DESKTOP) - {"codex"})
        self.assertEqual(kept, tree._replace(second=grid))

    def test_a_split_keeps_its_ratio(self):
        tree = dwindle.build_tree({"a": (2, 2, 298, 98), "b": (302, 2, 398, 98)}, dwindle.Options(2))
        self.assertEqual(tree, dwindle.Split(0, 1.5, "a", "b"))

    def test_ends_that_only_nearly_line_up_are_not_the_split(self):
        """Read as one, the columns lost their own heights."""
        tree = dwindle.build_tree(
            {
                "a": (0, 0, 100, 50),
                "b": (0, 60, 100, 200),
                "c": (110, 0, 200, 56),
                "d": (110, 66, 200, 200),
            }
        )
        self.assertEqual((tree.axis, dwindle.list_tiles(tree)), (0, ["a", "b", "c", "d"]))

    def test_a_grid_is_split_the_way_dwindle_would(self):
        """Without preserve_split Dwindle turned the other way round, which swapped two corners."""
        for width, height, axis in ((150, 100, 0), (100, 150, 1)):
            with self.subTest(width=width):
                grid = {
                    f"{x}{y}": (x * width, y * height, (x + 1) * width, (y + 1) * height)
                    for x in (0, 1)
                    for y in (0, 1)
                }
                self.assertEqual(dwindle.build_tree(grid).axis, axis)

    def test_a_grid_is_split_the_way_dwindle_would_at_the_users_width_multiplier(self):
        grid = {"a": (0, 0, 150, 100), "b": (150, 0, 300, 100), "c": (0, 100, 150, 200)}
        grid["d"] = (150, 100, 300, 200)
        for multiplier, axis in ((1, 0), (2, 1)):
            with self.subTest(multiplier=multiplier):
                options = dwindle.Options(width_multiplier=multiplier)
                self.assertEqual(dwindle.build_tree(grid, options).axis, axis)

    def test_columns_are_split_so_that_dwindle_keeps_every_split(self):
        """The even split comes first, but leaves two columns in an area Dwindle would stack."""
        columns = {"a": (0, 0, 60, 90), "b": (60, 0, 110, 90), "c": (110, 0, 200, 90)}
        tree = dwindle.build_tree(columns)
        self.assertEqual((tree.axis, dwindle.list_tiles(tree.first), tree.second), (0, ["a", "b"], "c"))

    def test_many_equal_columns_are_split_at_once(self):
        columns = {str(x): (x * 10, 0, x * 10 + 10, 100) for x in range(40)}
        self.assertEqual(dwindle.list_tiles(dwindle.build_tree(columns)), list(columns))

    def test_tabs_of_a_group_are_one_tile(self):
        self.assertEqual(dwindle.build_tree({"tab": (0, 0, 9, 9), "other tab": (0, 0, 9, 9)}), "tab")

    def test_tiles_around_a_middle_one_have_no_split(self):
        """No Dwindle layout looks like this pinwheel."""
        pinwheel = {
            "a": (0, 0, 200, 100),
            "b": (200, 0, 300, 200),
            "c": (100, 200, 300, 300),
            "d": (0, 100, 100, 300),
            "e": (100, 100, 200, 200),
        }
        self.assertIsNone(dwindle.build_tree(pinwheel))

    def test_a_missing_tile_leaves_the_others_their_splits(self):
        tree = dwindle.build_tree(boxes(DESKTOP), dwindle.Options(2))
        kept = dwindle.keep_tiles(tree, set(DESKTOP) - {"claude", "grok"})
        self.assertEqual(
            kept, tree.second._replace(first=dwindle.keep_tiles(tree.second.first, set(DESKTOP) - {"grok"}))
        )
        self.assertIsNone(dwindle.keep_tiles(tree, set()))


class Restore(unittest.TestCase):
    def restore(self, saved, placed, live, layout="dwindle", protected=None):
        """What it asked of Hyprland, for `live` windows mapped in place of the `placed` ones."""
        answers = {"workspaces": [{**WORKSPACE, "tiledLayout": layout}], "clients": live}
        with (
            mock.patch.object(hypr, "query", side_effect=answers.get),
            mock.patch.object(hypr, "read_option", return_value={"int": 2}),
            mock.patch.object(hypr, "eval_lua", return_value=True) as eval_lua,
            mock.patch.object(hypr, "dispatch", return_value=True) as dispatch,
            mock.patch("sys.stdout", io.StringIO()) as out,
            mock.patch("sys.stderr", io.StringIO()),
        ):
            dwindle.restore(saved, placed, protected)
        self.logged = out.getvalue()
        return [call.args[0] for call in (*eval_lua.call_args_list, *dispatch.call_args_list)]

    def desktop(self, places, **fields):
        return [
            saved_window(name, ws=5, at=[x, y], size=[w, h], **fields)
            for name, (x, y, w, h) in places.items()
        ]

    def windows(self, places, **fields):
        return [
            client(name, address=name, workspace=WORKSPACE, at=[x, y], size=[w, h], **fields)
            for name, (x, y, w, h) in places.items()
        ]

    def pair(self, saved):
        return [(win, win["class"]) for win in saved]

    def test_a_protected_tile_keeps_its_workspace_untouched(self):
        saved = self.desktop(DESKTOP)
        live = self.windows(DESKTOP) + self.windows({"other": (200, 200, 100, 100)})
        self.assertEqual(self.restore(saved, self.pair(saved), live, protected={"other"}), [])
        with mock.patch.object(dwindle.config, "EXCLUDE_CLASSES", {"other"}):
            self.assertEqual(self.restore(saved, self.pair(saved), live), [])

    def test_a_timed_out_eval_still_checks_for_lifted_tiles(self):
        live = {"a": {}, "b": {}}
        with (
            mock.patch.object(hypr, "eval_lua", side_effect=TimeoutError),
            mock.patch.object(dwindle, "retile_lifted") as cleanup,
            self.assertRaises(TimeoutError),
        ):
            dwindle.rebuild(dwindle.Split(0, 1, "a", "b"), live)
        cleanup.assert_called_once_with(live)

    def test_tiles_already_in_place_are_left_alone(self):
        saved = self.desktop(DESKTOP)
        self.assertEqual(self.restore(saved, self.pair(saved), self.windows(DESKTOP)), [])

    def test_the_settings_are_hyprlands_or_else_its_defaults(self):
        answers = {"general:border_size": {"int": 3}, "dwindle:split_width_multiplier": {"float": 1.5}}
        with mock.patch.object(hypr, "read_option", side_effect=answers.get):
            self.assertEqual(dwindle.read_options(), (3, 1.5))
        with mock.patch.object(hypr, "read_option", return_value={}):
            self.assertEqual(dwindle.read_options(), (0, 1))

    def test_two_swapped_windows_are_split_again_in_one_request(self):
        places = {"left": (0, 0, 100, 100), "right": (110, 0, 100, 100)}
        saved = self.desktop(places)
        live = self.windows({"right": places["left"], "left": places["right"]})
        (request,) = self.restore(saved, self.pair(saved), live)
        self.assertIn("focus({ window = 'address:left' })", request)
        self.assertIn("preselect r", request)
        self.assertLess(
            request.index("action = 'on', window = 'address:right'"), request.index("preselect r")
        )
        self.assertLess(
            request.index("preselect r"), request.index("action = 'off', window = 'address:right'")
        )

    def test_a_window_nobody_saved_is_tiled_last(self):
        places = {"left": (0, 0, 100, 100), "right": (110, 0, 100, 100)}
        saved = self.desktop(places)
        live = self.windows({**places, "stranger": (110, 50, 100, 50)})
        (request,) = self.restore(saved, self.pair(saved), live)
        self.assertTrue(
            request.index("action = 'off', window = 'address:stranger'") > request.index("splitratio")
        )

    def test_a_window_left_floating_is_tiled(self):
        places = {"left": (0, 0, 100, 100), "right": (110, 0, 100, 100)}
        saved = self.desktop(places)
        live = self.windows({"right": places["left"], "left": places["right"]})
        lifted = [dict(window, floating=window["class"] == "right") for window in live]
        answers = iter([live, lifted])
        with (
            mock.patch.object(
                hypr,
                "query",
                side_effect=lambda cmd: (
                    [{**WORKSPACE, "tiledLayout": "dwindle"}] if cmd == "workspaces" else next(answers)
                ),
            ),
            mock.patch.object(hypr, "read_option", return_value={}),
            mock.patch.object(hypr, "eval_lua", return_value=False),
            mock.patch.object(hypr, "dispatch", return_value=True) as dispatch,
            mock.patch("sys.stdout", io.StringIO()),
            mock.patch("sys.stderr", io.StringIO()),
        ):
            dwindle.restore(saved, self.pair(saved))
        dispatch.assert_called_once_with("hl.dsp.window.float({ action = 'off', window = 'address:right' })")

    def test_another_layout_is_left_alone(self):
        saved = self.desktop(DESKTOP)
        live = self.windows({"only": (0, 0, 9, 9)})
        self.assertEqual(self.restore(saved, self.pair(saved), live, layout="scrolling"), [])

    def test_a_fullscreen_window_keeps_the_others_in_their_places(self):
        places = {"left": (0, 0, 100, 100), "right": (110, 0, 100, 100)}
        saved = self.desktop(places) + self.desktop({"film": (0, 0, 300, 300)}, fullscreen=2)
        live = self.windows({"right": places["left"], "left": places["right"]})
        live += self.windows({"film": (0, 0, 300, 300)}, fullscreen=2)
        request, after = self.restore(saved, self.pair(saved), live)
        self.assertIn("fullscreen_state({ internal = 0", request)
        self.assertIn("mode = 'fullscreen', action = 'set', window = 'address:film'", after)

    def test_a_fullscreen_window_nobody_saved_stays_fullscreen(self):
        places = {"left": (0, 0, 100, 100), "right": (110, 0, 100, 100)}
        saved = self.desktop(places)
        live = self.windows({"right": places["left"], "left": places["right"]})
        live += self.windows({"film": (0, 0, 300, 300)}, fullscreen=1)
        request, after = self.restore(saved, self.pair(saved), live)
        self.assertIn("fullscreen_state({ internal = 0", request)
        self.assertIn("mode = 'maximized', action = 'set', window = 'address:film'", after)

    def test_a_group_keeps_its_place_when_its_shown_tab_did_not_come_back(self):
        places = {"left": (0, 0, 100, 100), "tab": (110, 0, 100, 100), "right": (220, 0, 100, 100)}
        saved = self.desktop(places)
        saved[1]["group"] = 0
        shown = {**self.desktop({"shown": places["tab"]})[0], "group": 0, "shown_in_group": True}
        live = self.windows({"left": places["right"], "tab": places["left"], "right": places["tab"]})
        (request,) = self.restore([*saved, shown], self.pair(saved), live)
        # Split from its neighbours, not set down last like a window nobody saved.
        self.assertEqual(request.count("preselect r"), 2)

    def test_a_group_has_the_box_of_its_shown_tab(self):
        """A maximized shown tab reports another one than the tabs behind it."""
        tabs = self.desktop({"hidden": (0, 0, 50, 50), "shown": (0, 0, 100, 100), "last": (0, 0, 60, 60)})
        for tab in tabs:
            tab["group"] = 0
        tabs[1]["shown_in_group"] = True
        self.assertEqual(dwindle.find_saved_boxes(self.pair(tabs)), {"shown": (0, 0, 100, 100)})

    def test_a_workspace_without_two_tiles_to_part_is_left_alone(self):
        pair = {"left": (0, 0, 100, 100), "right": (110, 0, 100, 100)}
        one, both = self.desktop(pair)[:1], self.desktop(pair)
        films = self.desktop(pair, fullscreen=2)
        for name, (saved, placed) in {
            "none saved": ([], []),
            "one saved": (one, one),
            "one came back": (both, one),
            "both fullscreen": (films, films),
            "one fullscreen": ([both[0], films[1]], [both[0], films[1]]),
        }.items():
            with self.subTest(name):
                live = self.windows({"right": pair["left"], "left": pair["right"]})
                self.assertEqual(self.restore(saved, self.pair(placed), live), [])
                self.assertEqual(self.logged, "")

    def test_tiles_no_dwindle_layout_has_are_left_alone_and_logged(self):
        saved = self.desktop(
            {
                "a": (0, 0, 200, 100),
                "b": (200, 0, 100, 200),
                "c": (100, 200, 200, 100),
                "d": (0, 100, 100, 200),
                "e": (100, 100, 100, 100),
            }
        )
        live = self.windows({win["class"]: (0, 0, 9, 9) for win in saved})
        self.assertEqual(self.restore(saved, self.pair(saved), live), [])
        self.assertIn("workspace 5 were not split in two", self.logged)

    def test_a_special_workspace_is_left_alone(self):
        """Focusing one of its windows would open it over the desktop."""
        pair = {"left": (0, 0, 100, 100), "right": (110, 0, 100, 100)}
        special = {"id": -98, "name": "special:scratch"}
        saved = [{**win, "workspace": special} for win in self.desktop(pair)]
        live = [
            {**window, "workspace": special}
            for window in self.windows({"right": pair["left"], "left": pair["right"]})
        ]
        with mock.patch.dict(WORKSPACE, special):
            self.assertEqual(self.restore(saved, self.pair(saved), live), [])
