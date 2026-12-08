# -*- coding: utf-8 -*-
"""Synthetic tests for import_chat_export.py. No phone, no network, no real chats.

Run: python archive/test_import_chat_export.py   (exit 0 = all green)

Every case builds its own throwaway SQLite file with the schema the
whatsapp-mcp server creates (copied from its dist/db.js, v2.4.0), so the test
proves the importer works against the real shape rather than a convenient one.
"""

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import import_chat_export as importer  # noqa: E402

SCRIPT = os.path.join(HERE, "import_chat_export.py")
CHAT_JID = "120363000000000000@g.us"

SCHEMA = """
CREATE TABLE chats (
  jid              TEXT PRIMARY KEY,
  name             TEXT,
  conversation_ts  INTEGER DEFAULT 0,
  unread_count     INTEGER DEFAULT 0
);
CREATE TABLE messages (
  id           TEXT NOT NULL,
  chat_jid     TEXT NOT NULL,
  from_me      INTEGER NOT NULL DEFAULT 0,
  sender_jid   TEXT,
  sender_name  TEXT,
  type         TEXT NOT NULL DEFAULT 'text',
  text         TEXT,
  timestamp    INTEGER NOT NULL DEFAULT 0,
  has_media    INTEGER NOT NULL DEFAULT 0,
  message_blob TEXT,
  PRIMARY KEY (chat_jid, id)
);
CREATE INDEX idx_messages_chat_ts ON messages(chat_jid, timestamp);
"""

ANDROID = (
    "12/31/24, 9:41 PM - Messages and calls are end-to-end encrypted. "
    "No one outside of this chat, not even WhatsApp, can read or listen to them.\n"
    "12/31/24, 9:41 PM - Alice Example: Happy new year!\n"
    "12/31/24, 9:42 PM - Bob: Thanks, you too.\n"
    "This line continues Bob's message.\n"
    "And this one too.\n"
    "12/31/24, 9:43 PM - Bob: <Media omitted>\n"
)

IOS = (
    "[12/31/24, 9:41:12 PM] Alice Example: Hello from iOS\n"
    "[12/31/24, 9:41:15 PM] Bob: Multi\n"
    "line\n"
    "[12/31/24, 9:42:00 PM] Bob: <Media omitted>\n"
)


class TempDBMixin:
    def make_db(self):
        handle, path = tempfile.mkstemp(prefix="wa_import_", suffix=".db")
        os.close(handle)
        connection = sqlite3.connect(path)
        try:
            connection.executescript(SCHEMA)
            connection.commit()
        finally:
            connection.close()
        self.addCleanup(os.unlink, path)
        return path

    @staticmethod
    def rows(path):
        connection = sqlite3.connect(path)
        try:
            connection.row_factory = sqlite3.Row
            return connection.execute(
                "SELECT * FROM messages ORDER BY timestamp, id"
            ).fetchall()
        finally:
            connection.close()


class ParseTests(unittest.TestCase):
    def test_android_parses_sender_and_multiline_body(self):
        messages = list(importer.parse_export(ANDROID))
        self.assertEqual(len(messages), 4)

        self.assertIsNone(messages[0].sender, "system line must have no sender")
        self.assertEqual(
            messages[0].body,
            "Messages and calls are end-to-end encrypted. "
            "No one outside of this chat, not even WhatsApp, can read or listen to them.",
        )

        self.assertEqual(messages[1].sender, "Alice Example")
        self.assertEqual(messages[1].body, "Happy new year!")
        self.assertEqual(messages[1].timestamp, datetime(2024, 12, 31, 21, 41))

        self.assertEqual(messages[2].sender, "Bob")
        self.assertEqual(
            messages[2].body,
            "Thanks, you too.\nThis line continues Bob's message.\nAnd this one too.",
        )
        self.assertEqual(messages[3].body, "<Media omitted>")

    def test_ios_parses_seconds(self):
        messages = list(importer.parse_export(IOS))
        self.assertEqual(len(messages), 3)
        self.assertEqual(messages[0].timestamp, datetime(2024, 12, 31, 21, 41, 12))
        self.assertEqual(messages[1].body, "Multi\nline")
        self.assertEqual(messages[2].sender, "Bob")

    def test_day_first_order_is_opt_in(self):
        text = "31/12/24, 21:41 - Alice Example: hello\n"
        with self.assertRaises(importer.ExportFormatError):
            list(importer.parse_export(text))
        messages = list(importer.parse_export(text, date_order="dmy"))
        self.assertEqual(messages[0].timestamp, datetime(2024, 12, 31, 21, 41))

    def test_unknown_format_fails_loudly(self):
        with self.assertRaises(importer.ExportFormatError):
            list(importer.parse_export("hello\nworld\n"))

    def test_empty_file_fails_loudly(self):
        with self.assertRaises(importer.ExportFormatError):
            list(importer.parse_export("\n\n"))

    def test_leading_blank_line_is_ignored(self):
        messages = list(importer.parse_export("\n\n" + ANDROID))
        self.assertEqual(len(messages), 4)

    def test_invisible_prefix_is_stripped(self):
        messages = list(importer.parse_export("\u200e" + ANDROID.split("\n")[1] + "\n"))
        self.assertEqual(messages[0].sender, "Alice Example")


class ImportTests(TempDBMixin, unittest.TestCase):
    def test_import_sets_text_sender_from_me_and_timestamp(self):
        db = self.make_db()
        path = os.path.join(tempfile.mkdtemp(prefix="wa_export_"), "chat.txt")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(ANDROID)

        imported = importer.import_export(
            db, CHAT_JID, path, "Alice Example", date_order="mdy"
        )
        self.assertEqual(imported, 3, "the system line must not be imported")

        rows = self.rows(db)
        self.assertEqual([row["sender_name"] for row in rows], ["Alice Example", "Bob", "Bob"])
        self.assertEqual([row["from_me"] for row in rows], [1, 0, 0])
        self.assertEqual(rows[0]["type"], "text")
        self.assertEqual(rows[0]["has_media"], 0)
        self.assertIsNone(rows[0]["sender_jid"])
        self.assertEqual(
            rows[0]["timestamp"], int(datetime(2024, 12, 31, 21, 41).timestamp())
        )
        self.assertTrue(all(row["id"].startswith("export-") for row in rows))

        connection = sqlite3.connect(db)
        try:
            chat = connection.execute(
                "SELECT jid, conversation_ts FROM chats WHERE jid = ?", (CHAT_JID,)
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(chat[0], CHAT_JID)
        self.assertEqual(chat[1], int(datetime(2024, 12, 31, 21, 43).timestamp()))

    def test_second_run_inserts_nothing(self):
        db = self.make_db()
        path = os.path.join(tempfile.mkdtemp(prefix="wa_export_"), "chat.txt")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(IOS)

        self.assertEqual(importer.import_export(db, CHAT_JID, path, "Alice Example"), 3)
        self.assertEqual(importer.import_export(db, CHAT_JID, path, "Alice Example"), 0)
        self.assertEqual(len(self.rows(db)), 3)

    def test_two_identical_messages_in_one_minute_both_land(self):
        db = self.make_db()
        path = os.path.join(tempfile.mkdtemp(prefix="wa_export_"), "chat.txt")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(
                "12/31/24, 9:41 PM - Bob: ok\n"
                "12/31/24, 9:41 PM - Bob: ok\n"
            )

        self.assertEqual(importer.import_export(db, CHAT_JID, path, "Alice Example"), 2)
        self.assertEqual(importer.import_export(db, CHAT_JID, path, "Alice Example"), 0)
        self.assertEqual(len(self.rows(db)), 2)

    def test_missing_database_fails_without_creating_a_file(self):
        missing = os.path.join(tempfile.mkdtemp(prefix="wa_missing_"), "absent.db")
        path = os.path.join(tempfile.mkdtemp(prefix="wa_export_"), "chat.txt")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(ANDROID)

        with self.assertRaises(RuntimeError):
            importer.import_export(missing, CHAT_JID, path, "Alice Example")
        self.assertFalse(os.path.exists(missing))

    def test_unknown_format_cli_exits_nonzero_and_writes_nothing(self):
        db = self.make_db()
        bad = os.path.join(tempfile.mkdtemp(prefix="wa_bad_"), "chat.txt")
        with open(bad, "w", encoding="utf-8") as handle:
            handle.write("this is not a WhatsApp export\n")

        result = subprocess.run(
            [
                sys.executable,
                SCRIPT,
                "--db",
                db,
                "--chat-jid",
                CHAT_JID,
                "--me",
                "Alice Example",
                bad,
            ],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not a supported", result.stderr)
        self.assertEqual(len(self.rows(db)), 0)

    def test_cli_reports_the_import(self):
        db = self.make_db()
        path = os.path.join(tempfile.mkdtemp(prefix="wa_export_"), "chat.txt")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(ANDROID)

        result = subprocess.run(
            [
                sys.executable,
                SCRIPT,
                "--db",
                db,
                "--chat-jid",
                CHAT_JID,
                "--me",
                "Alice Example",
                path,
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("imported 3 new message(s)", result.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
