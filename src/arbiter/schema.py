"""SQLite schema (SPEC §6/§7) as an append-only list of migrations.

List index + 1 == schema version."""

from __future__ import annotations

MIGRATIONS: list[str] = [
    # v1
    """
    CREATE TABLE guild_settings (
        guild_id   INTEGER PRIMARY KEY,
        paused     INTEGER NOT NULL DEFAULT 0,
        daily_cap  INTEGER
    );
    CREATE TABLE watched_channels (
        channel_id       INTEGER PRIMARY KEY,
        guild_id         INTEGER NOT NULL,
        parent_id        INTEGER,
        kind             TEXT NOT NULL DEFAULT 'channel',
        name             TEXT NOT NULL DEFAULT '',
        active           INTEGER NOT NULL DEFAULT 1,
        verdicts_enabled INTEGER NOT NULL DEFAULT 1,
        archived         INTEGER NOT NULL DEFAULT 0,
        watched_at       REAL NOT NULL,
        watched_by       INTEGER
    );
    CREATE INDEX ix_watched_guild ON watched_channels(guild_id);
    CREATE INDEX ix_watched_parent ON watched_channels(parent_id);

    CREATE TABLE messages (
        id          INTEGER PRIMARY KEY,
        channel_id  INTEGER NOT NULL,
        guild_id    INTEGER NOT NULL,
        author_id   INTEGER NOT NULL,
        author_name TEXT NOT NULL,
        content     TEXT NOT NULL,
        created_at  REAL NOT NULL,
        edited_at   REAL,
        reply_to_id INTEGER,
        is_summon   INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX ix_messages_channel_created ON messages(channel_id, created_at);
    CREATE INDEX ix_messages_guild_author ON messages(guild_id, author_id);

    CREATE VIRTUAL TABLE messages_fts USING fts5(
        content, content='messages', content_rowid='id', tokenize='unicode61 remove_diacritics 2'
    );
    CREATE TRIGGER messages_ai AFTER INSERT ON messages BEGIN
        INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
    END;
    CREATE TRIGGER messages_ad AFTER DELETE ON messages BEGIN
        INSERT INTO messages_fts(messages_fts, rowid, content)
            VALUES ('delete', old.id, old.content);
    END;
    CREATE TRIGGER messages_au AFTER UPDATE OF content ON messages BEGIN
        INSERT INTO messages_fts(messages_fts, rowid, content)
            VALUES ('delete', old.id, old.content);
        INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
    END;

    CREATE TABLE members (
        guild_id     INTEGER NOT NULL,
        user_id      INTEGER NOT NULL,
        username     TEXT NOT NULL DEFAULT '',
        display_name TEXT NOT NULL DEFAULT '',
        updated_at   REAL NOT NULL,
        PRIMARY KEY (guild_id, user_id)
    );

    CREATE TABLE aliases (
        guild_id   INTEGER NOT NULL,
        alias_norm TEXT NOT NULL,
        alias      TEXT NOT NULL,
        user_id    INTEGER NOT NULL,
        status     TEXT NOT NULL,  -- candidate | confirmed | rejected | abuse | manual
        source     TEXT NOT NULL,  -- heuristic | ai | manual
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (guild_id, alias_norm, user_id)
    );
    CREATE TABLE alias_observations (
        guild_id    INTEGER NOT NULL,
        alias_norm  TEXT NOT NULL,
        user_id     INTEGER NOT NULL,
        message_id  INTEGER NOT NULL,
        observer_id INTEGER NOT NULL,
        source      TEXT NOT NULL,
        created_at  REAL NOT NULL,
        PRIMARY KEY (guild_id, alias_norm, user_id, message_id, observer_id)
    );
    CREATE TABLE alias_ignore (
        guild_id  INTEGER NOT NULL,
        word_norm TEXT NOT NULL,
        PRIMARY KEY (guild_id, word_norm)
    );

    CREATE TABLE verdicts (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id       INTEGER NOT NULL,
        channel_id     INTEGER NOT NULL,
        kind           TEXT NOT NULL,
        message_ids    TEXT NOT NULL,
        question       TEXT NOT NULL,
        answer         TEXT NOT NULL,
        winner         TEXT,
        parties        TEXT NOT NULL,
        snapshot       TEXT NOT NULL,
        created_at     REAL NOT NULL,
        appeal_of      INTEGER,
        bot_message_id INTEGER,
        final          INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX ix_verdicts_channel ON verdicts(channel_id, created_at);
    CREATE INDEX ix_verdicts_bot_message ON verdicts(bot_message_id);
    CREATE TABLE appeals (
        verdict_id        INTEGER NOT NULL,
        user_id           INTEGER NOT NULL,
        created_at        REAL NOT NULL,
        result_verdict_id INTEGER,
        PRIMARY KEY (verdict_id, user_id)
    );

    CREATE TABLE usage (
        guild_id INTEGER NOT NULL,
        day      TEXT NOT NULL,
        requests INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, day)
    );

    CREATE TABLE import_jobs (
        channel_id        INTEGER PRIMARY KEY,
        guild_id          INTEGER NOT NULL,
        root_id           INTEGER NOT NULL,
        status            TEXT NOT NULL,
        before_id         INTEGER,
        imported          INTEGER NOT NULL DEFAULT 0,
        oldest_at         REAL,
        stop_before       REAL,
        notice_channel_id INTEGER,
        started_at        REAL NOT NULL,
        finished_at       REAL
    );
    """,
    # v2: gap-fill watermarks, import retry/backoff state, exact verdict cache key, indexes
    """
    CREATE TABLE channel_state (
        channel_id        INTEGER PRIMARY KEY,
        high_water        INTEGER,   -- newest id known to be synced (gap-fill/import only)
        threads_synced_at REAL       -- last enumeration of threads under this parent
    );
    INSERT INTO channel_state(channel_id, high_water)
        SELECT channel_id, MAX(id) FROM messages GROUP BY channel_id;
    ALTER TABLE import_jobs ADD COLUMN failures INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE import_jobs ADD COLUMN next_attempt_at REAL;
    ALTER TABLE verdicts ADD COLUMN cache_key TEXT;
    CREATE INDEX ix_verdicts_cache ON verdicts(channel_id, cache_key, created_at);
    CREATE INDEX ix_messages_channel_id ON messages(channel_id, id);
    CREATE INDEX ix_messages_channel_author ON messages(channel_id, author_id);
    """,
    # v3: channels/threads that vanished on Discord ('deleted') or that we can't read
    # ('inaccessible'); stored messages are kept either way.
    """
    ALTER TABLE watched_channels ADD COLUMN gone TEXT;
    """,
    # v4: small key/value store for operational state (last backup result, ...)
    """
    CREATE TABLE meta (
        key        TEXT PRIMARY KEY,
        value      TEXT NOT NULL,
        updated_at REAL NOT NULL
    );
    """,
    # v5: drop ix_messages_channel_id (channel_id, id): no query needs it — lookups by id use
    # the primary key and per-channel scans use ix_messages_channel_created/_author. Saves
    # ~25 bytes per message plus its write cost. (ix_messages_guild_author stays: it serves
    # the per-guild COUNT in /arbiter status.)
    """
    DROP INDEX IF EXISTS ix_messages_channel_id;
    """,
    # v6: why a thread is inactive. 1 = it was deactivated together with its parent by
    # /unwatch (a re-watch of the parent revives it); 0 = unwatched on its own (a mod opted
    # this thread out) or never active. Existing inactive threads stay 0: their reason is
    # unknown, so a re-watch never revives a thread that may have been opted out.
    """
    ALTER TABLE watched_channels ADD COLUMN unwatched_with_parent INTEGER NOT NULL DEFAULT 0;
    """,
    # v7: daily usage rollups for /arbiter status (round 15): per UTC day and guild, counters
    # such as summons, kind.<k>, outcome.<ok|error|refused>, prompt/completion/cached tokens,
    # cost_usd, fallback, cache_hits. Counts only — no content. Pruned after a year.
    """
    CREATE TABLE metrics_daily (
        day      TEXT NOT NULL,
        guild_id INTEGER NOT NULL,
        key      TEXT NOT NULL,
        value    REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (day, guild_id, key)
    ) WITHOUT ROWID;
    """,
    # v8 (owner decisions 2026-11-30): who a verdict went against (JSON list of user ids;
    # NULL for older verdicts: derived from parties minus the winner) and who summoned it
    # (free follow-up scope); whether a channel's /arbiter verdicts value was set explicitly
    # (threads without their own setting inherit the parent's). An existing "off" can only
    # have come from /arbiter verdicts, so it is marked explicit.
    """
    ALTER TABLE verdicts ADD COLUMN losers TEXT;
    ALTER TABLE verdicts ADD COLUMN summoner_id INTEGER;
    ALTER TABLE watched_channels ADD COLUMN verdicts_explicit INTEGER NOT NULL DEFAULT 0;
    UPDATE watched_channels SET verdicts_explicit=1 WHERE verdicts_enabled=0;
    """,
]
