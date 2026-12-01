-- =============================================================
-- VW California AI Trip Planner — Migration 010
-- chat_messages.conversation_id: the chat (page load) a message was written in, so the
-- messages before a trip existed can be linked to the trip planned in that chat, and a
-- trip loaded later comes back with its conversation.
-- TEXT, not UUID: older clients / the fallback id are not UUIDs (the server cuts it to 64).
-- The app works without this column (messages are stored without it); once it has seen
-- the column missing it stops trying until restarted — restart the server after applying.
-- =============================================================

ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS conversation_id TEXT;

CREATE INDEX IF NOT EXISTS idx_chat_messages_conversation_id ON chat_messages(conversation_id);
