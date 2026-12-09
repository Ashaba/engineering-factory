Reply with exactly this JSON object and nothing else.

```json
{
  "schema": 1,
  "status": "checked",
  "checked_at": "2026-12-08T15:04:00+00:00",
  "items": [
    {
      "key": "${key_prefix}example-id",
      "item_kind": "an allowed kind",
      "link": "https://example.test/item",
      "place": "a short place name",
      "waiting_since": "2026-12-08T14:00:00+00:00",
      "last_activity_at": "2026-12-08T14:00:00+00:00",
      "state": "waiting",
      "needed_action": "what the person has to do, in your own words"
    }
  ]
}
```

If you could not check, reply with this instead.

```json
{
  "schema": 1,
  "status": "failed",
  "checked_at": "2026-12-08T15:04:00+00:00",
  "reason": "tool_error",
  "failure_detail": "one short line"
}
```

Rules for the report:
- Allowed item_kind values: ${kinds}
- Every key starts with: ${key_prefix}
- A link is https on one of these hosts, or null: ${link_hosts}
- state is waiting or resolved.
- reason is tool_error, auth_required, tool_denied, timeout, or other.
- Times are ISO 8601 with an offset, and none is later than the time in the pack.
- Every text field is one printable line. Use no em-dash and no credentials.
- place is at most 80 characters and holds no link and no @.
- key is at most 300 characters. needed_action is at most 200. Report at most 200 items.
- Use no other keys. Any break rejects the whole report.
