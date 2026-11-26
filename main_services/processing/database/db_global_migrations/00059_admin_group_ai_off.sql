-- The group admin loses the AI flag once. Migration 00058 gave the flag to user and admin.
-- Only user keeps it. An administrator can set the flag again on the admin page of the group,
-- and no later process sets it.
--
-- The flag goes off also when admin owns chats or boards. Those items stay readable and
-- members continue them, but a new chat or board cannot use admin.
--
-- The new row keeps the full name and the creation time. Its version is one second newer
-- than the stored row, at least, so it replaces the stored row also when the stored row was
-- written in the same second as this migration, or has a version ahead of this clock.
--
-- NOTE: keep semicolons out of comment strings. The migration runner splits on that
-- character without parsing quotes or comments.
INSERT INTO user_groups (groupname, fullname, created_at, updated_at, is_deleted, ai_enabled)
SELECT groupname, fullname, created_at, greatest(now(), updated_at + 1), 0, 0
FROM user_groups FINAL
WHERE groupname = 'admin' AND is_deleted = 0 AND ai_enabled = 1
