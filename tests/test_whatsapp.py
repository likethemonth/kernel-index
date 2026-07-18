from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from kernel_index.index import load_app
from kernel_index.kernel_cli import FakeKernelCli
from kernel_index.whatsapp import (
    ChatPreview,
    WindowCalibration,
    WhatsAppController,
    WhatsAppError,
    archive_matches_chat,
    history,
    normalized_name,
    parse_chat_label,
    parse_export_text,
    safe_component,
    strip_bidi,
)


ROOT = Path(__file__).resolve().parents[1]


def calibration() -> WindowCalibration:
    return WindowCalibration(99, 123, 2110, 418, 1280, 800, 2, False, True)


class WhatsAppParsingTests(unittest.TestCase):
    def test_bidi_and_chat_label_normalization(self) -> None:
        self.assertEqual(strip_bidi("\u200eJobs"), "Jobs")
        self.assertEqual(parse_chat_label("Jobs, \u200e46 unread messages"), ("Jobs", 46, None))
        self.assertEqual(parse_chat_label("The Founding, \u200eAnnouncement group"), ("The Founding", 0, "Announcement group"))

    def test_safe_names_and_matching(self) -> None:
        self.assertEqual(safe_component("A/B\\C"), "A_B_C")
        self.assertEqual(normalized_name("The Castle: Organisers"), "the castle organisers")
        self.assertEqual(normalized_name("그룹 Café"), "그룹 cafe")
        self.assertTrue(archive_matches_chat(Path("WhatsApp Chat - Target.zip"), "Target"))
        self.assertTrue(archive_matches_chat(Path("WhatsApp Chat - Target (2).zip"), "Target"))
        self.assertFalse(archive_matches_chat(Path("WhatsApp Chat - Other Target.zip"), "Target"))

    def test_export_parser_preserves_multiline_messages_and_system_rows(self) -> None:
        text = (
            "[23/06/2026, 12:30:01] Alice: first line\n"
            "continued\n"
            "23/06/2026, 12:31 - Bob: second\n"
            "[23/06/2026, 12:32:00] Messages are end-to-end encrypted\n"
        )
        messages = parse_export_text(text)
        self.assertEqual(len(messages), 3)
        self.assertEqual(messages[0].text, "first line\ncontinued")
        self.assertEqual(messages[1].sender, "Bob")
        self.assertTrue(messages[2].system)

    def test_history_reads_verified_export(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            chat_file = Path(directory) / "raw" / "exports" / "Jobs" / "_chat.txt"
            chat_file.parent.mkdir(parents=True)
            chat_file.write_text("[23/06/2026, 12:30:01] Alice: hello\n", encoding="utf-8")
            result = history(directory, "Jobs", limit=1)
            self.assertEqual(result["total"], 1)
            self.assertEqual(result["messages"][0]["text"], "hello")


class WhatsAppControllerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app = load_app(ROOT / "apps" / "whatsapp.json")

    def test_inbox_uses_ax_rows_and_ignores_filter_buttons(self) -> None:
        elements = [
            {
                "role": "AXButton",
                "label": "\u200ePhotos",
                "value": None,
                "bbox": [2178, 588, 375, 36.5],
            },
            {
                "role": "AXButton",
                "label": "Jobs, \u200e46 unread messages",
                "value": "\u200eMessage from Alice, hello, 12:00, Received in Jobs",
                "bbox": [2178, 588, 375, 68.5],
                "actions": ["AXPress", "AXScrollDownByPage"],
            },
            {
                "role": "AXButton",
                "identifier": "NavigationBar_HeaderViewButton",
                "label": "Jobs",
                "value": None,
                "bbox": [2554, 418, 300, 44],
            },
        ]
        fake = FakeKernelCli([(("--json", "elements", "--app", "WhatsApp"), elements)])
        controller = WhatsAppController(fake, self.app)
        controller._calibration = calibration()
        previews = controller.inbox(reset=False)
        self.assertEqual(len(previews), 1)
        self.assertEqual(previews[0].name, "Jobs")
        self.assertEqual(previews[0].unread, 46)
        self.assertIn("Message from Alice", previews[0].preview or "")

    def test_calibration_moves_to_display_two_without_focus_command(self) -> None:
        before = [
            {
                "window_id": 99,
                "owner_pid": 123,
                "app": "\u200eWhatsApp",
                "title": "\u200eWhatsApp",
                "bounds": {"x": 95, "y": 78, "w": 1280, "h": 800},
                "display": 1,
                "is_on_screen": True,
                "is_focused": False,
                "topmost_on_display": False,
            }
        ]
        after = [
            {
                **before[0],
                "bounds": {"x": 2110, "y": 418, "w": 1280, "h": 800},
                "display": 2,
                "topmost_on_display": True,
            }
        ]
        fake = FakeKernelCli(
            [
                (("--json", "windows"), before),
                (("window", "center", "--title", "WhatsApp", "--display", "2"), "OK"),
                (("window", "resize", "--title", "WhatsApp", "--pos", "1280,800"), "OK"),
                (("--json", "windows"), after),
            ]
        )
        controller = WhatsAppController(fake, self.app)
        result = controller.calibrate()
        self.assertEqual(result.display, 2)
        self.assertFalse(result.focused)
        self.assertFalse(any("focus" in call for call in fake.calls))

    def test_calibration_restores_exact_size_after_centering(self) -> None:
        before = [
            {
                "window_id": 99,
                "owner_pid": 123,
                "app": "WhatsApp",
                "title": "WhatsApp",
                "bounds": {"x": 1700, "y": 100, "w": 900, "h": 600},
                "display": 2,
                "is_on_screen": True,
                "is_focused": False,
                "topmost_on_display": True,
            }
        ]
        after = [
            {
                **before[0],
                "bounds": {"x": 2110, "y": 418, "w": 1280, "h": 800},
            }
        ]
        fake = FakeKernelCli(
            [
                (("--json", "windows"), before),
                (("window", "center", "--title", "WhatsApp", "--display", "2"), "OK"),
                (("window", "resize", "--title", "WhatsApp", "--pos", "1280,800"), "OK"),
                (("--json", "windows"), after),
            ]
        )
        result = WhatsAppController(fake, self.app).calibrate()
        self.assertEqual((result.width, result.height, result.display), (1280, 800, 2))

    def test_calibration_refuses_to_launch_when_focus_is_disallowed(self) -> None:
        controller = WhatsAppController(FakeKernelCli([(("--json", "windows"), [])]), self.app)
        with self.assertRaises(WhatsAppError):
            controller.calibrate()

    def test_window_matcher_prefers_exact_main_window_over_topmost_child(self) -> None:
        controller = WhatsAppController(FakeKernelCli([]), self.app)
        child = {
            "window_id": 2,
            "app": "WhatsApp",
            "title": "Untitled",
            "bounds": {"x": 2400, "y": 568, "w": 700, "h": 500},
            "is_on_screen": True,
            "topmost_on_display": True,
        }
        main = {
            "window_id": 1,
            "app": "WhatsApp",
            "title": "\u200eWhatsApp",
            "bounds": {"x": 2110, "y": 418, "w": 1280, "h": 800},
            "is_on_screen": True,
            "topmost_on_display": False,
        }
        self.assertEqual(controller._matching_window([child, main])["window_id"], 1)

    def test_select_chat_finds_top_then_scans_down_in_background(self) -> None:
        def preview(name: str) -> ChatPreview:
            return ChatPreview(name, 0, None, None, name, None, (0, 0, 100, 60))

        controller = WhatsAppController(FakeKernelCli([]), self.app)
        controller._calibration = calibration()
        pages = [
            [preview("Middle")],
            [preview("Top")],
            [preview("Top")],
            [preview("Middle")],
            [preview("Target")],
        ]
        with (
            patch.object(controller, "reset_view"),
            patch.object(controller, "target", return_value=None),
            patch.object(controller, "inbox", side_effect=pages),
            patch.object(controller, "_scroll_chat_page") as scroll,
            patch.object(controller, "_press_label") as press,
            patch.object(controller, "_verify_header", return_value={"label": "Target"}),
            patch("kernel_index.whatsapp.time.sleep"),
        ):
            result = controller.select_chat("Target", max_scroll_pages=5)

        self.assertEqual(result["label"], "Target")
        self.assertEqual(
            [call.args[0] for call in scroll.call_args_list],
            ["up", "up", "down", "down"],
        )
        press.assert_called_once_with("Target")

    def test_select_chat_returns_already_active_header_without_list_scan(self) -> None:
        controller = WhatsAppController(FakeKernelCli([]), self.app)
        controller._calibration = calibration()
        with (
            patch.object(controller, "reset_view"),
            patch.object(controller, "target", return_value={"label": "\u200eTarget"}),
            patch.object(controller, "inbox") as inbox,
        ):
            result = controller.select_chat("Target")
        self.assertEqual(strip_bidi(result["label"]), "Target")
        inbox.assert_not_called()

    def test_chat_list_page_scroll_uses_native_ax_action(self) -> None:
        element = {
            "role": "AXButton",
            "label": "Target, \u200e2 unread messages",
            "bbox": [2178, 510, 375, 69],
            "actions": ["AXPress", "AXScrollDownByPage"],
        }
        fake = FakeKernelCli(
            [
                (("--json", "elements", "--app", "WhatsApp"), [element]),
                (
                    (
                        "act",
                        "--app",
                        "WhatsApp",
                        "--verb",
                        "action",
                        "--value",
                        "AXScrollDownByPage",
                        "ax:AXButton::Target, \u200e2 unread messages",
                    ),
                    "OK",
                ),
            ]
        )
        controller = WhatsAppController(fake, self.app)
        controller._calibration = calibration()
        controller._scroll_chat_page("down")

    def test_profile_page_scroll_uses_native_ax_action(self) -> None:
        element = {
            "role": "AXButton",
            "identifier": "contact-info-header-profile-image",
            "label": "Profile picture",
            "bbox": [2817, 652, 68, 68],
            "actions": ["AXPress", "AXScrollDownByPage"],
        }
        fake = FakeKernelCli(
            [
                (("--json", "elements", "--app", "WhatsApp"), [element]),
                (
                    (
                        "act",
                        "--app",
                        "WhatsApp",
                        "--verb",
                        "action",
                        "--value",
                        "AXScrollDownByPage",
                        "contact-info-header-profile-image",
                    ),
                    "OK",
                ),
            ]
        )
        controller = WhatsAppController(fake, self.app)
        controller._calibration = calibration()
        controller._scroll_profile_page("down")

    def test_background_click_targets_smallest_owned_window_at_point(self) -> None:
        windows = [
            {
                "window_id": 99,
                "owner_pid": 123,
                "bounds": {"x": 2110, "y": 418, "w": 1280, "h": 800},
            },
            {
                "window_id": 100,
                "owner_pid": 123,
                "bounds": {"x": 2400, "y": 568, "w": 700, "h": 500},
            },
        ]
        fake = FakeKernelCli(
            [
                (("--json", "windows"), windows),
                (("click", "3054", "1043", "--skylight", "--app", "WhatsApp", "--window", "100"), "OK"),
            ]
        )
        controller = WhatsAppController(fake, self.app)
        controller._calibration = calibration()
        controller._click_background((3054, 1043))

    def test_message_scroll_is_position_scoped_without_focus_or_pid_switch(self) -> None:
        fake = FakeKernelCli(
            [
                (("scroll", "up", "--amount", "25", "--at", "2972,818"), "OK"),
            ]
        )
        controller = WhatsAppController(fake, self.app)
        controller._calibration = calibration()
        controller._scroll_background("up", 25, "message_scroll")
        self.assertFalse(any("focus" in call or "--pid" in call for call in fake.calls))

    def test_reply_is_non_mutating_without_send_flag(self) -> None:
        controller = WhatsAppController(FakeKernelCli([]), self.app)
        with patch.object(controller, "select_chat", return_value={"label": "\u200eJobs"}) as select:
            result = controller.reply("Jobs", "hello", send=False)
        select.assert_called_once_with("Jobs")
        self.assertEqual(result["status"], "dry_run")
        self.assertFalse(result["sent"])

    def test_reply_refuses_send_when_composer_verification_fails(self) -> None:
        fake = FakeKernelCli([(("ax-set", "Compose message", "hello", "--app", "WhatsApp"), "OK")])
        controller = WhatsAppController(fake, self.app)
        with (
            patch.object(controller, "select_chat", return_value={"label": "Target"}),
            patch.object(controller, "target", return_value={"value": "different"}),
        ):
            with self.assertRaises(WhatsAppError):
                controller.reply("Target", "hello", send=True)
        self.assertFalse(any("enter" in call for call in fake.calls))

    def test_reply_send_requires_verified_composer_clear(self) -> None:
        fake = FakeKernelCli(
            [
                (("ax-set", "Compose message", "hello", "--app", "WhatsApp"), "OK"),
                (("key", "--pid", "123", "enter"), "OK"),
            ]
        )
        controller = WhatsAppController(fake, self.app)
        controller._calibration = calibration()
        with (
            patch.object(controller, "select_chat", return_value={"label": "Target"}),
            patch.object(controller, "target", side_effect=[{"value": "hello"}, {"value": ""}]),
            patch("kernel_index.whatsapp.time.sleep"),
        ):
            result = controller.reply("Target", "hello", send=True)
        self.assertTrue(result["sent"])

    def test_read_chat_stops_on_repeat_and_restores_scroll(self) -> None:
        region_arg = "2554,466,836,700"
        rows = [{"text": "hello", "x": 2600, "y": 500}]
        fake = FakeKernelCli(
            [
                (("--json", "read-text", "--region", region_arg), rows),
                (("--json", "read-text", "--region", region_arg), rows),
            ]
        )
        controller = WhatsAppController(fake, self.app)
        controller._calibration = calibration()
        with (
            patch.object(controller, "select_chat"),
            patch.object(controller, "_scroll_background") as scroll,
            patch("kernel_index.whatsapp.time.sleep"),
        ):
            result = controller.read_chat("Target", pages=3)
        self.assertEqual(len(result["pages"]), 1)
        self.assertEqual([call.args[0] for call in scroll.call_args_list], ["up", "down"])

    def test_export_accepts_complete_archive_and_writes_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            downloads = root / "downloads"
            wiki = root / "wiki"
            downloads.mkdir()
            archive = downloads / "WhatsApp Chat - Target.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("_chat.txt", "[01/01/2026, 10:00:00] Alice: hello\n")

            controller = WhatsAppController(FakeKernelCli([]), self.app)
            with (
                patch.object(controller, "_zip_snapshot", return_value={}),
                patch.object(controller, "_new_zip", return_value=archive),
                patch.object(controller, "_open_export_target", return_value=({"label": "Export chat"}, {})),
                patch.object(controller, "target", return_value={"label": "Without media"}),
                patch.object(controller, "_press_label"),
                patch.object(controller, "_best_effort_reset") as cleanup,
            ):
                result = controller.export_chat("Target", wiki, downloads=downloads)

            self.assertEqual(result["status"], "exported")
            self.assertTrue((wiki / "raw" / "exports" / "Target" / "_chat.txt").exists())
            self.assertIn("Target", (wiki / "raw" / "exports" / "manifest.tsv").read_text())
            self.assertTrue(Path(result["zip"]).exists())
            cleanup.assert_called_once()

    def test_export_quarantines_duplicate_chat_content(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            downloads = root / "downloads"
            wiki = root / "wiki"
            downloads.mkdir()
            existing = wiki / "raw" / "exports" / "Existing" / "_chat.txt"
            existing.parent.mkdir(parents=True)
            existing.write_text("same content\n", encoding="utf-8")
            archive = downloads / "WhatsApp Chat - Target.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("_chat.txt", "same content\n")

            controller = WhatsAppController(FakeKernelCli([]), self.app)
            with (
                patch.object(controller, "_zip_snapshot", return_value={}),
                patch.object(controller, "_new_zip", return_value=archive),
                patch.object(controller, "_open_export_target", return_value=({"label": "Export chat"}, {})),
                patch.object(controller, "target", return_value=None),
                patch.object(controller, "_press_label"),
                patch.object(controller, "_best_effort_reset"),
            ):
                with self.assertRaises(WhatsAppError):
                    controller.export_chat("Target", wiki, downloads=downloads)

            quarantined = list((wiki / "raw" / "quarantine").glob("duplicate-*.zip"))
            self.assertEqual(len(quarantined), 1)

    def test_export_quarantines_wrong_archive_name(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            downloads = root / "downloads"
            wiki = root / "wiki"
            downloads.mkdir()
            archive = downloads / "WhatsApp Chat - Wrong Target.zip"
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("_chat.txt", "new content\n")

            controller = WhatsAppController(FakeKernelCli([]), self.app)
            with (
                patch.object(controller, "_zip_snapshot", return_value={}),
                patch.object(controller, "_new_zip", return_value=archive),
                patch.object(controller, "_open_export_target", return_value=({"label": "Export chat"}, {})),
                patch.object(controller, "target", return_value=None),
                patch.object(controller, "_press_label"),
                patch.object(controller, "_best_effort_reset"),
            ):
                with self.assertRaises(WhatsAppError):
                    controller.export_chat("Target", wiki, downloads=downloads)

            self.assertEqual(len(list((wiki / "raw" / "quarantine").glob("suspect-*.zip"))), 1)

    def test_export_skips_existing_chat_before_touching_ui(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            wiki = Path(directory)
            chat_file = wiki / "raw" / "exports" / "Target" / "_chat.txt"
            chat_file.parent.mkdir(parents=True)
            chat_file.write_text("already here\n", encoding="utf-8")
            controller = WhatsAppController(FakeKernelCli([]), self.app)
            with patch.object(controller, "_open_export_target") as open_target:
                result = controller.export_chat("Target", wiki)
            self.assertEqual(result["status"], "already_exported")
            open_target.assert_not_called()


if __name__ == "__main__":
    unittest.main()
