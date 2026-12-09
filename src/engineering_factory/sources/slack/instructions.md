# Slack

You collect the Slack threads that wait on the owner. Their Slack user id is `owner.slack_user_id` in the pack.
Use only the Slack tools you have. You need to search messages, read a thread, and read reactions.

## What to read

- Search the owner's direct messages and group direct messages for conversations with activity since `watermark`.
- Search for messages that mention `<@slack_user_id>` since `watermark`, using the id from `owner.slack_user_id`.
- Slack's `after:` filter takes a date and skips that whole day. Search with `after:` set to the day before the
  date of `watermark`. Then ignore any message older than `watermark`.
- Skip messages the owner wrote themselves.
- Read each thread you find in full before you decide what it is. For a conversation that is not threaded, read the
  recent messages around it.

## What counts as an item

- `slack_ask`: a thread whose last message is from a person, is newer than the owner's last reply, and asks the
  owner something.
- `slack_mention`: a thread that mentions the owner, where the owner has not replied or reacted since the mention.
- If a thread is found both ways, report one item. Use `slack_ask` when it qualifies as both.
- Report one item per thread, or per conversation for direct messages, which are usually not threaded.

## Fields

- `key` is `slack:<channel id>:<thread ts>`. Use the channel id and the timestamp exactly as the tools return them.
- For a threaded item, the timestamp is the thread's own timestamp.
- A message from the other person is answered when the owner wrote later in the same conversation or reacted to it.
- For a message outside a thread, the timestamp is that of the earliest message from the other person that is not
  answered. The key then stays the same as the conversation grows.
- `link` is the permalink the tool returned for the thread or message. Never build a link by hand. If no tool
  returned one, use `null`.
- `place` is `DM` for a direct message or group direct message. For a channel it is `#` followed by the channel
  name.
- `waiting_since` is when the message that created the wait was sent.
- `last_activity_at` is the time of the newest message in the thread. For a message outside a thread, it is the
  newest message from the other person.
- `needed_action` says in your own words what the owner has to do.

## Recheck

Report each rechecked entry with the same `key` and `item_kind` as in `recheck`. Reuse the entry's `link` when no
tool returns a fresh permalink.
- For a threaded entry, read its thread, using the channel id and thread timestamp in its `key`. It is `resolved`
  when the owner wrote after the last message from the other person, or reacted to it. Read the reactions on the
  other person's last message in the thread.
- For an entry outside a thread, search the same conversation for messages from the message in its `key` onward,
  including that message. Find the newest message from the other person. The entry is `resolved` when the owner's newest message in that
  conversation is after it, or when the owner reacted to it. Read the reactions on the other person's newest
  message, whether or not the search found any message from the owner.
- If it still waits on the owner, report it as `waiting`.
- If the thread or message cannot be found, leave it out.
