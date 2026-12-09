#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Import WhatsApp "Export chat" text files into the whatsapp-mcp SQLite store.

The MCP server reads ``<data dir>/store/whatsapp.db`` (``~/.local/share/
whatsapp-mcp/store/whatsapp.db`` by default, or under ``$XDG_DATA_HOME``).
A newly linked companion device only receives recent chats, so this script
fills the ``messages`` table from WhatsApp's own per-chat export instead.

Two export layouts are supported:

    Android:  12/31/24, 9:41 PM - Alice: happy new year
    iOS:      [12/31/24, 9:41:12 PM] Alice: happy new year

Anything else raises ``ExportFormatError`` instead of guessing. Lines that do
not start with a timestamp continue the previous message, which is how the
export represents multi-line messages. System lines (no ``Name:`` part) are
parsed and then skipped on import.

Standard library only. No network, no phone, no real chat data.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sqlite3
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterator, Optional
from urllib.parse import quote

__all__ = ["ExportFormatError", "Message", "parse_export", "import_export", "main"]

# WhatsApp sometimes prefixes lines with bidi marks or a byte-order mark.
_INVISIBLE = "\u200e\u200f\ufeff\u202a\u202b\u202c"

_ANDROID = re.compile(
    r"^(?P<date>\d{1,2}/\d{1,2}/\d{2,4}), "
    r"(?P<time>\d{1,2}:\d{2}(?::\d{2})?(?:[ \u202f\u00a0][AP]M)?) - (?P<rest>.*)$"
)
_IOS = re.compile(
    r"^\[(?P<date>\d{1,2}/\d{1,2}/\d{2,4}), "
    r"(?P<time>\d{1,2}:\d{2}(?::\d{2})?(?:[ \u202f\u00a0][AP]M)?)\] (?P<rest>.*)$"
)

# A longer "sender" is a system line that happens to contain ": " (a URL, a
# subject line), not a person. Real display names are far below this.
_MAX_SENDER_LEN = 128

# System lines that can contain ": " in their text but never name a sender.
# These are anchored phrases, not broad prefixes: a contact called "Lefty",
# "Tap Dance" or "The Admin" is a person, not a notice.
_SYSTEM_PATTERNS = (
    re.compile(r"messages and calls are end-to-end encrypted\b", re.I),
    re.compile(r"you (?:joined|changed|created|added|were added|left|pinned|unpinned)\b", re.I),
    re.compile(r"tap to learn more\b", re.I),
    re.compile(r"your security code with .+ changed\b", re.I),
    re.compile(r"missed (?:voice|video) call\b", re.I),
    re.compile(r"this message was deleted$", re.I),
    re.compile(r"the admin (?:added|removed|changed|pinned|unpinned)\b", re.I),
    re.compile(r"changed the subject\b", re.I),
    re.compile(r"changed this group's icon\b", re.I),
    re.compile(r"created group\b", re.I),
    re.compile(r"joined using this group\b", re.I),
)

# A group notice can name the participant who caused it: `Bob changed the
# subject from "old" to "News: today"` partitions into a plausible pseudo-
# sender, so the notice phrases above are also matched after an actor prefix.
# The actor part is short and cannot contain a colon, and a person saying
# `Bob: changed the subject...` still parses as Bob (the verb is in the body).
_ACTOR_NOTICE = re.compile(
    r"^[^:]{1,64}? (?:changed the subject|changed this group's icon|created group|"
    r"joined using this group|added|removed|pinned|unpinned)\b",
    re.I,
)

_SQL_INSERT = """
INSERT OR IGNORE INTO messages
    (id, chat_jid, from_me, sender_jid, sender_name, type, text, timestamp, has_media, message_blob)
VALUES (?, ?, ?, NULL, ?, 'text', ?, ?, 0, NULL)
"""

# Re-importing with a corrected --me rewrites the attribution of rows that are
# already there; new rows are counted separately, so idempotency still holds.
_SQL_UPDATE_FROM_ME = """
UPDATE messages SET from_me = ? WHERE chat_jid = ? AND id = ? AND from_me != ?
"""

# A live sync stores WhatsApp's own message id, so an export id never collides
# with it. The content both sources share is the identity to reconcile on; IS
# keeps NULL sender/text comparable as equal.
_SQL_COUNT_MATCHING = """
SELECT COUNT(*) FROM messages
WHERE chat_jid = ? AND timestamp = ? AND sender_name IS ? AND text IS ?
"""

# Android's 12-hour export has minute resolution, while a live-synced row
# keeps WhatsApp's seconds. Match the whole minute so the same message is not
# stored twice; the occurrence counter still lets identical messages through.
_SQL_COUNT_MATCHING_MINUTE = """
SELECT COUNT(*) FROM messages
WHERE chat_jid = ? AND timestamp BETWEEN ? AND ? AND sender_name IS ? AND text IS ?
"""

# NULL + x is NULL in SQLite, so both sides are coalesced before MAX.
_SQL_UPSERT_CHAT = """
INSERT INTO chats (jid, name, conversation_ts, unread_count)
VALUES (?, NULL, ?, 0)
ON CONFLICT(jid) DO UPDATE SET
    conversation_ts = MAX(COALESCE(excluded.conversation_ts, 0), COALESCE(chats.conversation_ts, 0))
"""


class ExportFormatError(ValueError):
    """The text is not an export this script knows how to read."""


@dataclass(frozen=True)
class Message:
    """One parsed export line.

    ``sender`` is ``None`` for system lines ("Messages and calls are
    end-to-end encrypted...", "Alice added Bob", ...). ``timestamp`` is a
    naive datetime in the exporting phone's local time zone.
    """

    timestamp: datetime
    sender: Optional[str]
    body: str
    has_seconds: bool = True


def _parse_timestamp(date: str, time: str, date_order: str) -> datetime:
    # Some Android builds put a narrow no-break space before AM/PM.
    time = time.replace("\u202f", " ").replace("\u00a0", " ")
    day, month, year = date.split("/")
    if date_order == "mdy":
        month, day = day, month
    year_fmt = "%Y" if len(year) == 4 else "%y"
    stamp = f"{month}/{day}/{year}, {time}"
    formats = (
        f"%m/%d/{year_fmt}, %I:%M %p",
        f"%m/%d/{year_fmt}, %I:%M:%S %p",
        f"%m/%d/{year_fmt}, %H:%M",
        f"%m/%d/{year_fmt}, %H:%M:%S",
    )
    for fmt in formats:
        try:
            return datetime.strptime(stamp, fmt)
        except ValueError:
            continue
    raise ExportFormatError(
        f"could not read the date/time {date!r} {time!r} "
        f"(date order {date_order!r}); pass --date-order dmy for day-first exports"
    )


def _split_sender(rest: str):
    """Split "Name: body" from a message line; return (None, rest) for system lines."""
    sender, sep, body = rest.partition(": ")
    if not sep:
        return None, rest
    name = sender.strip()
    if not name or len(name) > _MAX_SENDER_LEN:
        return None, rest
    if any(pattern.match(name) for pattern in _SYSTEM_PATTERNS):
        return None, rest
    if _ACTOR_NOTICE.match(name):
        return None, rest
    return name, body


def _parse_header(line: str, date_order: str) -> Optional[Message]:
    """Return the message a timestamp header starts, or None for other lines."""
    match = _ANDROID.match(line) or _IOS.match(line)
    if match is None:
        return None
    sender, body = _split_sender(match.group("rest"))
    time_text = match.group("time")
    return Message(
        timestamp=_parse_timestamp(match.group("date"), time_text, date_order),
        sender=sender,
        body=body,
        has_seconds=time_text.count(":") == 2,
    )


def _unsupported_line(number: int, line: str) -> ExportFormatError:
    return ExportFormatError(
        f"line {number} is not a supported export line: {line[:120]!r}. "
        'Expected Android "12/31/24, 9:41 PM - Name: text" '
        'or iOS "[12/31/24, 9:41:12 PM] Name: text".'
    )


def _export_lines(text: str) -> list:
    """Split an export into lines, dropping only the trailing newline noise."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    # Keep interior blank lines: they are legitimate inside a multi-line body.
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        raise ExportFormatError("the export file is empty")
    return lines


def _continued(message: Message, line: str) -> Message:
    """The same message with one more line appended (multi-line body)."""
    return Message(
        timestamp=message.timestamp,
        sender=message.sender,
        body=message.body + "\n" + line,
        has_seconds=message.has_seconds,
    )


def parse_export(text: str, *, date_order: str = "mdy") -> Iterator[Message]:
    """Yield ``Message(timestamp, sender, body)`` for every line in an export.

    Raises ExportFormatError when the file is empty or nothing in it matches a
    supported layout. Parsing never touches a database, so a caller can parse
    the whole file first and only then write.
    """
    if date_order not in ("mdy", "dmy"):
        raise ValueError("date_order must be 'mdy' or 'dmy'")

    current = None
    for number, raw in enumerate(_export_lines(text), start=1):
        line = raw.lstrip(_INVISIBLE)
        header = _parse_header(line, date_order)
        if header is not None:
            if current is not None:
                yield current
            current = header
        elif current is None:
            if line.strip():
                # A leading blank line is noise, not a format error.
                raise _unsupported_line(number, line)
        else:
            # Continuation of the previous message, yielded with its header.
            current = _continued(current, line)
    if current is not None:
        yield current


def _read_export(path: Path) -> str:
    """Read an export as UTF-8 and turn a bad encoding into a clear error."""
    try:
        return path.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ExportFormatError(f"{path} is not valid UTF-8 text: {error}") from None


def _message_id(chat_jid: str, stamp: str, sender: str, body: str, occurrence: int) -> str:
    """Deterministic id: re-importing the same file inserts nothing twice.

    The wall-clock ``stamp`` (not the epoch value) is hashed, so the id does not
    change when the importing machine's time zone changes. ``occurrence``
    distinguishes two byte-identical messages sent in the same minute (the
    Android 12-hour format has minute resolution); it comes from the file
    order, so it is stable across runs.
    """
    digest = hashlib.sha256(
        "\x1f".join((chat_jid, stamp, sender, body, str(occurrence))).encode("utf-8")
    ).hexdigest()
    return "export-" + digest[:40]


def _default_db_path() -> Path:
    data_home = os.environ.get("XDG_DATA_HOME")
    base = Path(data_home) if data_home else Path.home() / ".local" / "share"
    return base / "whatsapp-mcp" / "store" / "whatsapp.db"


def _store_messages(connection, chat_jid: str, messages, my_name: str) -> int:
    """Insert parsed messages; return how many rows were new."""
    seen = Counter()
    # Content identity as the database sees it: two wall-clock times can map
    # to one epoch value across a DST gap, and the stored rows cannot tell
    # those apart, so the occurrence counter for reconciliation uses the same
    # (epoch, sender, body) tuple the query matches on.
    seen_content = Counter()
    inserted = 0
    for message in messages:
        if message.sender is None:
            continue
        timestamp = int(message.timestamp.timestamp())
        from_me = 1 if message.sender == my_name else 0
        # Key the occurrence counter by the same wall-clock stamp the id hashes:
        # a DST gap can map two different local times to one epoch value.
        stamp = message.timestamp.isoformat()
        key = (stamp, message.sender, message.body)
        seen[key] += 1
        message_id = _message_id(chat_jid, stamp, message.sender, message.body, seen[key])
        content_key = (timestamp, message.sender, message.body)
        seen_content[content_key] += 1
        # A repeated import of the same file finds its own stable id first;
        # only the attribution can legitimately change.
        already = connection.execute(
            "SELECT 1 FROM messages WHERE chat_jid = ? AND id = ?",
            (chat_jid, message_id),
        ).fetchone()
        if already is not None:
            connection.execute(_SQL_UPDATE_FROM_ME, (from_me, chat_jid, message_id, from_me))
            continue
        # Backfilling a chat that already has live-synced history: the rows
        # carry WhatsApp ids, not export ids, so compare the content instead.
        # Counting identical occurrences keeps two byte-identical messages in
        # one minute landing twice while a live row is never inserted again.
        if message.has_seconds:
            matching = connection.execute(
                _SQL_COUNT_MATCHING, (chat_jid, timestamp, message.sender, message.body)
            ).fetchone()[0]
        else:
            matching = connection.execute(
                _SQL_COUNT_MATCHING_MINUTE,
                (chat_jid, timestamp, timestamp + 59, message.sender, message.body),
            ).fetchone()[0]
        if matching >= seen_content[content_key]:
            continue
        connection.execute(
            _SQL_INSERT,
            (message_id, chat_jid, from_me, message.sender, message.body, timestamp),
        )
        inserted += 1

    # Activity comes from the rows that are actually persisted, so a no-op
    # re-import under another time zone cannot advance conversation_ts past
    # the timestamps it stored the first time.
    newest = connection.execute(
        "SELECT MAX(timestamp) FROM messages WHERE chat_jid = ?", (chat_jid,)
    ).fetchone()[0]
    if newest:
        connection.execute(_SQL_UPSERT_CHAT, (chat_jid, newest))
    return inserted


def import_export(
    db_path,
    chat_jid: str,
    path,
    my_name: str,
    *,
    date_order: str = "mdy",
) -> int:
    """Insert one exported chat into the server database; return rows inserted.

    Parses the whole file before opening the database, so a bad export writes
    nothing. ``my_name`` is compared exactly against the exported sender names
    to set ``from_me``. Timestamps are interpreted in the local time zone of
    the machine running this script. Re-running is idempotent.
    """
    export_file = Path(path).resolve(strict=True)
    if not export_file.is_file():
        raise FileNotFoundError(f"export file is not a regular file: {export_file}")

    messages = list(parse_export(_read_export(export_file), date_order=date_order))

    try:
        database = Path(db_path).resolve(strict=True)
    except FileNotFoundError:
        raise RuntimeError(
            f"{db_path} does not exist; start the whatsapp-mcp server once so it "
            "creates the database, stop it, then run this import"
        ) from None
    if not database.is_file():
        raise RuntimeError(f"{database} is not a regular file")

    # mode=rw: open the existing store, never create one next to it.
    uri = "file:" + quote(str(database), safe="/:\\") + "?mode=rw"
    connection = sqlite3.connect(uri, uri=True, timeout=30)
    try:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'messages'"
        ).fetchone()
        if not exists:
            raise RuntimeError(
                f"{database} has no messages table; start the whatsapp-mcp server once "
                "so it creates the schema, stop it, then run this import"
            )
        inserted = _store_messages(connection, chat_jid, messages, my_name)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    return inserted


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description='Import a WhatsApp "Export chat" .txt file into whatsapp-mcp.',
        epilog=(
            "Stop the MCP server before importing. Back up whatsapp.db first. "
            "Text only: media appears as <Media omitted>."
        ),
    )
    parser.add_argument("export_file", type=Path, help="the exported .txt file")
    parser.add_argument(
        "--db",
        type=Path,
        default=_default_db_path(),
        help="path to whatsapp.db (default: %(default)s)",
    )
    parser.add_argument("--chat-jid", required=True, help="JID of the chat, e.g. 1234567890@s.whatsapp.net")
    parser.add_argument(
        "--me",
        required=True,
        help="your own display name exactly as it appears in the export (sets from_me)",
    )
    parser.add_argument(
        "--date-order",
        choices=("mdy", "dmy"),
        default="mdy",
        help="order of day and month in the export; default mdy (US-style 12/31/24)",
    )
    args = parser.parse_args(argv)

    try:
        imported = import_export(
            args.db, args.chat_jid, args.export_file, args.me, date_order=args.date_order
        )
    except ExportFormatError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    except (OSError, RuntimeError, sqlite3.Error) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    print(
        f"imported {imported} new message(s) into {args.chat_jid}; "
        "re-running the same file will insert 0"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
