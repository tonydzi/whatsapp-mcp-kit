# Import a WhatsApp chat export

A newly linked companion device only receives recent chats. WhatsApp's own
**Export chat** files let you bring the rest of a conversation into the same
SQLite store the MCP server reads — text only, one file per chat.

## Procedure

1. **Export the chat on the phone.** Open the chat → menu (⋮ on Android, the
   contact/group name on iOS) → **More** → **Export chat** → **Without media**.
   Send the `.txt` file to the computer that runs the MCP server.
2. **Stop the MCP server**, and unlink/stop any supervisor that would restart it.
   The database uses WAL; importing while the server is writing can lock or
   interleave, and the server caches nothing it can refresh on its own.
3. **Back up the database** first:
   ```bash
   cp ~/.local/share/whatsapp-mcp/store/whatsapp.db ~/whatsapp.db.bak
   ```
   (`$XDG_DATA_HOME/whatsapp-mcp/store/whatsapp.db` if you set `XDG_DATA_HOME`.)
4. **Run the importer.** `--chat-jid` and `--me` are required; the script never
   guesses the chat or your own name. `--db` defaults to the standard store
   path below, and the importer refuses to create a database that is not there:
   ```bash
   python archive/import_chat_export.py \
     --db ~/.local/share/whatsapp-mcp/store/whatsapp.db \
     --chat-jid 1234567890@s.whatsapp.net \
     --me "Your Name" \
     ~/Downloads/"WhatsApp Chat with Alice.txt"
   ```
   Group chats use the group JID (`...@g.us`), direct chats the phone JID
   (`...@s.whatsapp.net`). `--me` must match your display name **exactly** as it
   appears in the export; that is how rows are marked as sent by you.
5. **Restart the server** and open the chat in your MCP client. Re-running the
   same import is safe: ids are deterministic, so a second run inserts `0` rows.

Day-first exports (`31/12/24`) need `--date-order dmy`; the default is US-style
`12/31/24`. An unrecognised format exits non-zero and writes nothing.

## What this does and does not do

- **Text only.** Media rows appear as `<Media omitted>` and the file itself is
  not imported. Attachments stay on the phone.
- **One chat per file.** WhatsApp exports one conversation at a time.
- **Timestamps are the exporting phone's local time**, interpreted in the time
  zone of the machine running the importer. A phone that was in another time
  zone will be off by that offset; the export carries no zone information.
- **System lines are skipped** ("Messages and calls are end-to-end encrypted…",
  "Alice added Bob", "Tap to learn more: …"). Sender names are the ones written
  in the export; the `sender_jid` column is left `NULL` because the export does
  not contain JIDs.
- **The export has no escaping.** A display name that itself contains `": "` is
  read as the part before the first `": "`. A participant whose display name is
  exactly `--me` is marked as you, because the export carries no other identity.
- **Ambiguous dates** (`05/06/24`) are read with `--date-order` (default
  month-first). A day-first export with only unambiguous dates (`31/12/24`)
  fails loudly until you pass `--date-order dmy`; no guessing.
- **Not covered: decrypting a phone backup.** `msgstore.db.crypt*` needs the
  account's own key and is a separate, larger job — a possible follow-up, not
  part of this script.
- No network, no dependency outside the Python standard library, and no real
  chat data in the tests.

## Tests

```bash
python archive/test_import_chat_export.py
```

22 tests: synthetic Android and iOS exports, a throwaway database with the
server's real schema, multi-line messages, idempotency, duplicate texts in the
same minute, corrected attribution on a re-run, a NULL `conversation_ts`, a
time-zone change between runs, long sender names, system lines containing a
colon, an invalid encoding, the default `--db` path, unknown formats and the
CLI exit codes. Exit `0` means all green.
