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
import time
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


def make_db():
    handle, path = tempfile.mkstemp(prefix="wa_import_", suffix=".db")
    os.close(handle)
    connection = sqlite3.connect(path)
    try:
        connection.executescript(SCHEMA)
        connection.commit()
    finally:
        connection.close()
    return path


def write_export(text):
    path = os.path.join(tempfile.mkdtemp(prefix="wa_export_"), "chat.txt")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return path


def rows(path):
    connection = sqlite3.connect(path)
    try:
        connection.row_factory = sqlite3.Row
        return connection.execute("SELECT * FROM messages ORDER BY timestamp, id").fetchall()
    finally:
        connection.close()


def chat_ts(path):
    connection = sqlite3.connect(path)
    try:
        row = connection.execute(
            "SELECT conversation_ts FROM chats WHERE jid = ?", (CHAT_JID,)
        ).fetchone()
        return row[0] if row else None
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

    def test_unicode_space_before_ampm(self):
        text = "12/31/24, 9:41\u202fPM - Alice Example: hi\n"
        messages = list(importer.parse_export(text))
        self.assertEqual(messages[0].timestamp, datetime(2024, 12, 31, 21, 41))

    def test_long_sender_name_is_kept(self):
        name = "A" * 80
        messages = list(importer.parse_export(f"12/31/24, 9:41 PM - {name}: hi\n"))
        self.assertEqual(messages[0].sender, name)

    def test_sender_names_that_start_like_system_notices_are_people(self):
        for name in ("Lefty", "Tap Dance", "The Admin", "You", "Left"):
            messages = list(importer.parse_export(f"12/31/24, 9:41 PM - {name}: hello\n"))
            self.assertEqual(messages[0].sender, name)

    def test_system_lines_with_a_colon_are_not_senders(self):
        for rest in (
            "Tap to learn more: https://example.com/help",
            "You changed the subject to: holiday plans",
            "Messages and calls are end-to-end encrypted. No one outside of this chat can read them.",
        ):
            messages = list(importer.parse_export(f"12/31/24, 9:41 PM - {rest}\n"))
            self.assertIsNone(messages[0].sender, rest)


class ImportTests(unittest.TestCase):
    def test_import_sets_text_sender_from_me_and_timestamp(self):
        db = make_db()
        path = write_export(ANDROID)

        imported = importer.import_export(
            db, CHAT_JID, path, "Alice Example", date_order="mdy"
        )
        self.assertEqual(imported, 3, "the system line must not be imported")

        found = rows(db)
        self.assertEqual([row["sender_name"] for row in found], ["Alice Example", "Bob", "Bob"])
        self.assertEqual([row["from_me"] for row in found], [1, 0, 0])
        self.assertEqual(found[0]["type"], "text")
        self.assertEqual(found[0]["has_media"], 0)
        self.assertIsNone(found[0]["sender_jid"])
        self.assertEqual(found[0]["timestamp"], int(datetime(2024, 12, 31, 21, 41).timestamp()))
        self.assertTrue(all(row["id"].startswith("export-") for row in found))

        connection = sqlite3.connect(db)
        try:
            chat = connection.execute(
                "SELECT jid, name, conversation_ts FROM chats WHERE jid = ?", (CHAT_JID,)
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(chat[0], CHAT_JID)
        self.assertIsNone(chat[1], "the importer cannot know the display name")
        self.assertEqual(chat[2], int(datetime(2024, 12, 31, 21, 43).timestamp()))

    def test_second_run_inserts_nothing(self):
        db = make_db()
        path = write_export(IOS)

        self.assertEqual(importer.import_export(db, CHAT_JID, path, "Alice Example"), 3)
        self.assertEqual(importer.import_export(db, CHAT_JID, path, "Alice Example"), 0)
        self.assertEqual(len(rows(db)), 3)

    def test_backfill_after_live_sync_does_not_duplicate(self):
        # A live sync stores WhatsApp's own id, so the export's id never
        # matches it; the content is the only identity the sources share.
        db = make_db()
        live_ts = int(datetime(2024, 12, 31, 21, 41, 12).timestamp())
        connection = sqlite3.connect(db)
        try:
            connection.execute(
                "INSERT INTO messages"
                " (id, chat_jid, from_me, sender_name, type, text, timestamp)"
                " VALUES ('LIVE-1', ?, 1, 'Alice Example', 'text', 'Hello from iOS', ?)",
                (CHAT_JID, live_ts),
            )
            connection.commit()
        finally:
            connection.close()

        # Alice's line is already in the store; only Bob's two are new.
        self.assertEqual(
            importer.import_export(db, CHAT_JID, write_export(IOS), "Alice Example"), 2
        )

        found = rows(db)
        self.assertEqual(len(found), 3, "the live row must not be duplicated")
        alice = [row for row in found if row["sender_name"] == "Alice Example"]
        self.assertEqual([row["id"] for row in alice], ["LIVE-1"], "live id preserved")

    def test_backfill_after_live_sync_matches_android_minute(self):
        # Android's 12-hour export drops seconds; the live row keeps them.
        db = make_db()
        live_ts = int(datetime(2024, 12, 31, 21, 41, 12).timestamp())
        connection = sqlite3.connect(db)
        try:
            connection.execute(
                "INSERT INTO messages"
                " (id, chat_jid, from_me, sender_name, type, text, timestamp)"
                " VALUES ('LIVE-1', ?, 1, 'Alice Example', 'text', 'hi', ?)",
                (CHAT_JID, live_ts),
            )
            connection.commit()
        finally:
            connection.close()

        path = write_export("12/31/24, 9:41 PM - Alice Example: hi\n")
        self.assertEqual(importer.import_export(db, CHAT_JID, path, "Alice Example"), 0)

        found = rows(db)
        self.assertEqual(len(found), 1, "the live row must not be duplicated")
        self.assertEqual(found[0]["id"], "LIVE-1")

    def test_android_minute_match_still_keeps_a_second_identical_message(self):
        db = make_db()
        live_ts = int(datetime(2024, 12, 31, 21, 41, 12).timestamp())
        connection = sqlite3.connect(db)
        try:
            connection.execute(
                "INSERT INTO messages"
                " (id, chat_jid, from_me, sender_name, type, text, timestamp)"
                " VALUES ('LIVE-1', ?, 1, 'Alice Example', 'text', 'hi', ?)",
                (CHAT_JID, live_ts),
            )
            connection.commit()
        finally:
            connection.close()

        path = write_export(
            "12/31/24, 9:41 PM - Alice Example: hi\n"
            "12/31/24, 9:41 PM - Alice Example: hi\n"
        )
        self.assertEqual(importer.import_export(db, CHAT_JID, path, "Alice Example"), 1)
        self.assertEqual(len(rows(db)), 2)

    def test_actor_prefixed_subject_notice_is_not_a_message(self):
        rest = 'Bob changed the subject from "old" to "News: today"'
        messages = list(importer.parse_export(f"12/31/24, 9:41 PM - {rest}\n"))
        self.assertIsNone(messages[0].sender, "a notice must not become a sender")
        self.assertEqual(messages[0].body, rest)

    @unittest.skipUnless(hasattr(time, "tzset"), "needs POSIX time.tzset")
    def test_reimport_under_a_different_timezone_keeps_activity(self):
        db = make_db()
        path = write_export(IOS)
        original = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "UTC"
            time.tzset()
            self.assertEqual(importer.import_export(db, CHAT_JID, path, "Alice Example"), 3)
            before = chat_ts(db)
            stored = [row["timestamp"] for row in rows(db)]

            os.environ["TZ"] = "America/New_York"
            time.tzset()
            self.assertEqual(importer.import_export(db, CHAT_JID, path, "Alice Example"), 0)
            after = chat_ts(db)
            stored_after = [row["timestamp"] for row in rows(db)]
        finally:
            if original is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = original
            time.tzset()

        self.assertEqual(after, before, "a no-op re-import must not move activity")
        self.assertEqual(stored_after, stored, "stored timestamps must not change")

    def test_two_identical_messages_in_one_minute_both_land(self):
        db = make_db()
        path = write_export(
            "12/31/24, 9:41 PM - Bob: ok\n"
            "12/31/24, 9:41 PM - Bob: ok\n"
        )

        self.assertEqual(importer.import_export(db, CHAT_JID, path, "Alice Example"), 2)
        self.assertEqual(importer.import_export(db, CHAT_JID, path, "Alice Example"), 0)
        self.assertEqual(len(rows(db)), 2)

    def test_corrected_me_rewrites_attribution_without_new_rows(self):
        db = make_db()
        path = write_export(ANDROID)

        self.assertEqual(importer.import_export(db, CHAT_JID, path, "Alice Example"), 3)
        self.assertEqual(importer.import_export(db, CHAT_JID, path, "Bob"), 0, "no new rows")

        found = rows(db)
        self.assertEqual([row["from_me"] for row in found], [0, 1, 1])
        self.assertEqual(len(found), 3)

    def test_existing_chat_row_keeps_its_name_and_gains_a_timestamp(self):
        db = make_db()
        connection = sqlite3.connect(db)
        try:
            connection.execute(
                "INSERT INTO chats (jid, name, conversation_ts) VALUES (?, 'Alice', NULL)",
                (CHAT_JID,),
            )
            connection.commit()
        finally:
            connection.close()

        importer.import_export(db, CHAT_JID, write_export(ANDROID), "Alice Example")

        connection = sqlite3.connect(db)
        try:
            name, ts = connection.execute(
                "SELECT name, conversation_ts FROM chats WHERE jid = ?", (CHAT_JID,)
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(name, "Alice")
        self.assertEqual(ts, int(datetime(2024, 12, 31, 21, 43).timestamp()))

    @unittest.skipUnless(hasattr(time, "tzset"), "needs POSIX time.tzset")
    def test_ids_survive_a_timezone_change(self):
        db = make_db()
        path = write_export(IOS)
        original = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "UTC"
            time.tzset()
            self.assertEqual(importer.import_export(db, CHAT_JID, path, "Alice Example"), 3)
            os.environ["TZ"] = "America/New_York"
            time.tzset()
            self.assertEqual(importer.import_export(db, CHAT_JID, path, "Alice Example"), 0)
        finally:
            if original is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = original
            time.tzset()
        self.assertEqual(len(rows(db)), 3)

    @unittest.skipUnless(hasattr(time, "tzset"), "needs POSIX time.tzset")
    def test_ids_survive_a_dst_gap_between_runs(self):
        # 2024-03-10 02:30 and 03:30 America/New_York are the same instant
        # (07:30Z) but different wall-clock times. Keying the occurrence
        # counter by the epoch value made the ids change with the time zone.
        db = make_db()
        path = write_export(
            "3/10/24, 2:30 AM - Bob: ok\n"
            "3/10/24, 3:30 AM - Bob: ok\n"
        )
        original = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "America/New_York"
            time.tzset()
            self.assertEqual(importer.import_export(db, CHAT_JID, path, "Alice Example"), 2)
            os.environ["TZ"] = "UTC"
            time.tzset()
            self.assertEqual(importer.import_export(db, CHAT_JID, path, "Alice Example"), 0)
        finally:
            if original is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = original
            time.tzset()
        self.assertEqual(len(rows(db)), 2)

    def test_missing_database_fails_without_creating_a_file(self):
        missing = os.path.join(tempfile.mkdtemp(prefix="wa_missing_"), "absent.db")
        export = write_export(ANDROID)
        with self.assertRaises(RuntimeError):
            importer.import_export(missing, CHAT_JID, export, "Alice Example")
        self.assertFalse(os.path.exists(missing))

    def test_missing_export_is_a_clear_error(self):
        missing = os.path.join(tempfile.mkdtemp(prefix="wa_missing_"), "absent.txt")
        db = make_db()
        with self.assertRaises(FileNotFoundError):
            importer.import_export(db, CHAT_JID, missing, "Alice Example")


class CliTests(unittest.TestCase):
    def run_cli(self, *arguments, db=None, env=None):
        command = [sys.executable, SCRIPT]
        if db is not None:
            command += ["--db", db]
        command += ["--chat-jid", CHAT_JID, "--me", "Alice Example"]
        command += list(arguments)
        return subprocess.run(command, capture_output=True, text=True, env=env)

    def test_cli_imports_and_reports(self):
        db = make_db()
        result = self.run_cli(write_export(ANDROID), db=db)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("imported 3 new message(s)", result.stdout)
        self.assertEqual(len(rows(db)), 3, "the CLI must really write the rows")

    def test_unknown_format_exits_nonzero_and_writes_nothing(self):
        db = make_db()
        bad = write_export("this is not a WhatsApp export\n")
        result = self.run_cli(bad, db=db)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not a supported", result.stderr)
        self.assertEqual(len(rows(db)), 0)

    def test_invalid_encoding_exits_nonzero(self):
        db = make_db()
        bad = os.path.join(tempfile.mkdtemp(prefix="wa_bad_"), "chat.txt")
        with open(bad, "wb") as handle:
            handle.write(b"12/31/24, 9:41 PM - Bob: \xff\xfe\n")
        result = self.run_cli(bad, db=db)
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("not valid UTF-8", result.stderr)
        self.assertEqual(len(rows(db)), 0)

    def test_db_defaults_to_the_xdg_store(self):
        root = tempfile.mkdtemp(prefix="wa_xdg_")
        store = os.path.join(root, "whatsapp-mcp", "store")
        os.makedirs(store)
        db = os.path.join(store, "whatsapp.db")
        connection = sqlite3.connect(db)
        try:
            connection.executescript(SCHEMA)
            connection.commit()
        finally:
            connection.close()

        env = dict(os.environ, XDG_DATA_HOME=root)
        result = self.run_cli(write_export(ANDROID), env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(rows(db)), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
