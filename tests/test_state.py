"""Unit tests for AssistantState SQLite persistence and SessionFile security."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cronometer_assistant.auth as auth_module
from cronometer_assistant.auth import (
    AuthError,
    SessionExpiredError,
    SessionFile,
    login_command,
    notify_session_expired,
)
from cronometer_assistant.nutrition import ValidationError
from cronometer_assistant.server import _err
from cronometer_assistant.state import AssistantState


class StateTests(unittest.TestCase):
    def test_aliases_idempotency_drafts_and_account_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "assistant.sqlite"
            state = AssistantState(db_path, user_id=1001)
            self.assertEqual(stat.S_IMODE(db_path.stat().st_mode), 0o600)

            # Different account rejected
            with self.assertRaises(ValidationError):
                AssistantState(db_path, user_id=2002)

            # Aliases (Hebrew & English)
            saved = state.set_alias(
                "היוגורט שלי",
                food_id=555,
                food_name="Greek Yogurt 3%",
                default_grams=200,
                default_measure_id=10,
            )
            self.assertEqual(saved["food_id"], 555)
            self.assertEqual(len(state.list_aliases("יוגורט")), 1)
            self.assertTrue(state.delete_alias("היוגורט שלי"))
            self.assertEqual(state.list_aliases(), [])

            # Idempotency
            self.assertIsNone(state.get_idempotent("req-1", "log_food_entries"))
            state.save_idempotent("req-1", "log_food_entries", {"logged_count": 2})
            self.assertEqual(state.get_idempotent("req-1", "log_food_entries"), {"logged_count": 2})
            with self.assertRaises(ValidationError):
                state.get_idempotent("req-1", "create_custom_food")

            # Optional cooking drafts
            draft = state.save_draft(
                "Dinner stir-fry",
                [{"description": "tofu", "food_id": 7, "grams": 150}],
                day="2026-11-21",
                meal_group="dinner",
            )
            self.assertEqual(len(state.list_drafts()), 1)
            updated = state.save_draft(
                "Dinner stir-fry",
                [
                    {"description": "tofu", "food_id": 7, "grams": 150},
                    {"description": "olive oil", "food_id": 8, "grams": 10},
                ],
                draft_id=draft["draft_id"],
            )
            self.assertEqual(len(updated["items"]), 2)
            self.assertTrue(state.delete_draft(draft["draft_id"]))
            self.assertEqual(state.list_drafts(), [])

    def test_session_file_permissions_and_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp) / "sess"
            sdir.mkdir(mode=0o700)
            sf = SessionFile(sdir / "session.json")
            self.assertIsNone(sf.read())
            sf.write(99, "tok-secret", "Asia/Jerusalem")
            self.assertEqual(stat.S_IMODE((sdir / "session.json").stat().st_mode), 0o600)
            data = sf.read()
            self.assertEqual(data["user_id"], 99)
            self.assertEqual(data["timezone"], "Asia/Jerusalem")

            # World-readable session file must be rejected
            os.chmod(sdir / "session.json", 0o644)
            with self.assertRaises(AuthError):
                sf.read()

    def test_login_command_and_session_expiry_notification(self):
        session_path = Path("/tmp/cronometer-test/session.json")
        with mock.patch.object(auth_module, "_systemd_user_unit", return_value=None):
            cmd = login_command(session_path)
            self.assertIn(sys.executable, cmd)
            self.assertIn("-m cronometer_assistant login --session", cmd)
            self.assertIn(str(session_path), cmd)
            self.assertNotIn("systemctl", cmd)

        with mock.patch.object(
            auth_module, "_systemd_user_unit", return_value="cronometer-assistant.service"
        ):
            svc_cmd = login_command(session_path)
            self.assertTrue(
                svc_cmd.endswith("&& systemctl --user restart cronometer-assistant.service")
            )

            with (
                mock.patch.object(auth_module, "_last_notified_at", None),
                mock.patch(
                    "cronometer_assistant.auth.shutil.which", return_value="/usr/bin/notify-send"
                ),
                mock.patch("cronometer_assistant.auth.subprocess.Popen") as popen,
            ):
                self.assertTrue(notify_session_expired(session_path))
                self.assertFalse(notify_session_expired(session_path))  # rate-limited
                popen.assert_called_once()
                self.assertEqual(
                    popen.call_args.args[0],
                    [
                        sys.executable,
                        "-m",
                        "cronometer_assistant._notify",
                        "/usr/bin/notify-send",
                        svc_cmd,
                    ],
                )
                for stream in ("stdin", "stdout", "stderr"):
                    self.assertEqual(popen.call_args.kwargs[stream], subprocess.DEVNULL)
                self.assertTrue(popen.call_args.kwargs["start_new_session"])

        with mock.patch("cronometer_assistant.auth.shutil.which", return_value=None):
            self.assertFalse(notify_session_expired(session_path, force=True))

        with mock.patch("cronometer_assistant.server.notify_session_expired") as notify_mock:
            _err(SessionExpiredError("expired"), session_path=session_path, notify=False)
            notify_mock.assert_not_called()
            _err(SessionExpiredError("expired"), session_path=session_path, notify=True)
            notify_mock.assert_called_once_with(session_path)

    def test_helper_spawn_failure_does_not_consume_cooldown(self):
        with (
            mock.patch.object(auth_module, "_last_notified_at", None),
            mock.patch.object(auth_module.shutil, "which", return_value="/bin/notify-send"),
            mock.patch.object(auth_module.subprocess, "Popen", side_effect=OSError()),
        ):
            self.assertFalse(notify_session_expired())
            self.assertIsNone(auth_module._last_notified_at)


if __name__ == "__main__":
    unittest.main()
