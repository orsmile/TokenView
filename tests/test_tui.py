"""Tests for TokenView Textual TUI and unified CLI dispatcher."""

import asyncio
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tokenview import cli, db
from tokenview.demo import populate_demo_db

HAS_TEXTUAL = importlib.util.find_spec("textual") is not None


class TestCLIDispatch(unittest.TestCase):
    def test_explicit_serve_routes_to_http_server(self):
        with mock.patch("tokenview.http_server.main") as web_main:
            cli.main(["serve", "--port", "9999"])
            web_main.assert_called_once_with(["--port", "9999"])

    def test_port_flag_without_subcommand_routes_to_http_server(self):
        with mock.patch("tokenview.http_server.main") as web_main:
            cli.main(["--port", "8787"])
            web_main.assert_called_once_with(["--port", "8787"])

    def test_explicit_tui_routes_to_tui(self):
        with mock.patch("tokenview.tui.main") as tui_main:
            cli.main(["tui", "--demo", "--range", "30d"])
            tui_main.assert_called_once_with(["--demo", "--range", "30d"])

    def test_default_routes_to_tui_when_textual_available(self):
        with mock.patch("tokenview.cli._has_textual", return_value=True):
            with mock.patch("tokenview.tui.main") as tui_main:
                cli.main(["--demo"])
                tui_main.assert_called_once_with(["--demo"])

    def test_default_falls_back_to_web_when_textual_missing(self):
        with mock.patch("tokenview.cli._has_textual", return_value=False):
            with mock.patch("tokenview.http_server.main") as web_main:
                cli.main(["--demo"])
                web_main.assert_called_once_with(["--demo"])


@unittest.skipUnless(HAS_TEXTUAL, "textual optional dependency not installed")
class TestTokenViewTUI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "tui_test.db")
        populate_demo_db(self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_tui_loads_demo_data_and_navigates_tabs(self):
        from textual.widgets import DataTable, TabbedContent

        from tokenview.tui import _build_app_classes

        app_cls, modal_cls = _build_app_classes()
        app = app_cls(db_path=self.db_path, allow_ingest=False, initial_range="30d", demo=True)

        async def _run():
            async with app.run_test(size=(140, 42)) as pilot:
                await app.workers.wait_for_complete()
                await pilot.pause()

                self.assertIsNotNone(app._overview)
                self.assertGreater(app._overview["totals"]["calls"], 0)
                self.assertGreater(app.query_one("#models-table", DataTable).row_count, 0)
                self.assertGreater(app.query_one("#sessions-table", DataTable).row_count, 0)
                self.assertGreater(app.query_one("#calls-table", DataTable).row_count, 0)

                # Switch across tabs with numeric hotkeys
                await pilot.press("2")
                self.assertEqual(app.query_one("#tabs", TabbedContent).active, "models")
                await pilot.press("3")
                self.assertEqual(app.query_one("#tabs", TabbedContent).active, "cache")
                await pilot.press("4")
                self.assertEqual(app.query_one("#tabs", TabbedContent).active, "sessions")
                await pilot.press("5")
                self.assertEqual(app.query_one("#tabs", TabbedContent).active, "calls")
                await pilot.press("6")
                self.assertEqual(app.query_one("#tabs", TabbedContent).active, "sources")
                self.assertGreater(app.query_one("#sources-table", DataTable).row_count, 0)

                # Cycle Calls sort order
                await pilot.press("s")
                await app.workers.wait_for_complete()
                await pilot.pause()
                self.assertEqual(app.calls_sort, "cost")

                # Cycle time range
                await pilot.press("t")
                await app.workers.wait_for_complete()
                await pilot.pause()
                self.assertEqual(app.time_range, "all")

                # Open Session Detail Modal directly
                source, sess_id = app._session_keys[0]
                app._open_session_modal(source, sess_id)
                await app.workers.wait_for_complete()
                await pilot.pause()
                self.assertIsInstance(app.screen, modal_cls)

                # Dismiss modal
                await pilot.press("escape")
                await pilot.pause()
                self.assertNotIsInstance(app.screen, modal_cls)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
