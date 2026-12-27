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

                # Keyboard navigation: right switches tab and auto-focuses table; down/up moves row cursor
                await pilot.press("1")
                await pilot.pause()
                self.assertEqual(app.query_one("#tabs", TabbedContent).active, "overview")
                await pilot.press("right")
                await pilot.pause()
                self.assertEqual(app.query_one("#tabs", TabbedContent).active, "models")
                models_table = app.query_one("#models-table", DataTable)
                self.assertIs(app.focused, models_table)
                if models_table.row_count >= 2:
                    self.assertEqual(models_table.cursor_row, 0)
                    await pilot.press("down")
                    await pilot.pause()
                    self.assertEqual(models_table.cursor_row, 1)
                    await pilot.press("up")
                    await pilot.pause()
                    self.assertEqual(models_table.cursor_row, 0)
                await pilot.press("left")
                await pilot.pause()
                self.assertEqual(app.query_one("#tabs", TabbedContent).active, "overview")

                # Filter by agent with 'a' on Sessions tab and reset with 'c'
                await pilot.press("4")
                await pilot.pause()
                self.assertEqual(app.query_one("#tabs", TabbedContent).active, "sessions")
                total_sessions = app._overview["sessions_total"]
                available_agents = [a["value"] for a in app._overview["filters"]["agents"]]
                self.assertGreaterEqual(len(available_agents), 2)
                await pilot.press("a")
                await app.workers.wait_for_complete()
                await pilot.pause()
                self.assertEqual(app.filter_agent, available_agents[0])
                filtered_sessions = app._overview["sessions_total"]
                self.assertGreater(filtered_sessions, 0)
                self.assertLess(filtered_sessions, total_sessions)
                self.assertTrue(
                    all(s["agent"] == available_agents[0] for s in app._overview["by_session"])
                )
                await pilot.press("c")
                await app.workers.wait_for_complete()
                await pilot.pause()
                self.assertEqual(app.filter_agent, "all")
                self.assertEqual(app._overview["sessions_total"], total_sessions)

        asyncio.run(_run())


class TestModelNormalizationFix(unittest.TestCase):
    def test_claude_opus_5_6_not_collapsed_into_opus_5_and_db_auto_repairs(self):
        from tokenview.config import canonical_model, model_label, price_for

        self.assertEqual(canonical_model("claude-opus-5-6"), "claude-opus-5-6")
        self.assertEqual(canonical_model("claude-opus-5-6-20260501"), "claude-opus-5-6")
        self.assertEqual(canonical_model("claude-opus-5"), "claude-opus-5")
        self.assertEqual(canonical_model("claude-sonnet-5-6"), "claude-sonnet-5-6")
        self.assertEqual(model_label("claude-opus-5-6"), "Claude Opus 5.6")
        self.assertEqual(model_label("claude-sonnet-5-6"), "Claude Sonnet 5.6")
        self.assertEqual(price_for("claude-opus-5-6")["input"], 4.0)
        self.assertEqual(price_for("claude-opus-5-6")["output"], 20.0)
        self.assertEqual(price_for("claude-sonnet-5-6")["input"], 2.0)
        self.assertEqual(price_for("claude-sonnet-5-6")["output"], 10.0)

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "repair.db"
            db.init_db(db_path)
            conn = db.open_db(db_path)
            # Simulate an older DB row mis-bucketed as claude-opus-5
            db.insert_events(
                conn,
                [
                    db.make_event(
                        "e-opus56", "claude", "s1", "Claude Code", "anthropic",
                        "claude-opus-5", "turn", 1795500000000, 100, 900, 0, 50,
                        raw_model="claude-opus-5-6",
                    )
                ],
            )
            conn.commit()
            conn.close()

            # init_db should automatically repair model from raw_model
            db.init_db(db_path)
            conn = db.open_db(db_path)
            row = conn.execute("SELECT model FROM events WHERE id='e-opus56'").fetchone()
            conn.close()
            self.assertEqual(row["model"], "claude-opus-5-6")


if __name__ == "__main__":
    unittest.main()
