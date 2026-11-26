-- The user who sent a turn. The website writes it on the row of role user.
-- chat_messages.username stays the creator of the chat, which is the storage key of every row
-- of the chat. A row from before this migration, and a turn that a board explore writes, have
-- an empty sender, and the page then shows the time of the turn only.
--
-- NOTE: keep semicolons out of comment strings. The migration runner splits on that
-- character without parsing quotes or comments.
ALTER TABLE chat_messages
    ADD COLUMN IF NOT EXISTS sender LowCardinality(String) DEFAULT ''
    COMMENT 'The user who sent the turn, for role user. Empty when not recorded'
