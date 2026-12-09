# Claude Code flags: live check pending

The Claude Code adapter was built on the flags in the design spec. They were checked only against
`claude --help` on Claude Code 2.1.340. No run has been made with a real connector yet.

The owner runs the live check before the first real source run.

## Flags the adapter passes

```
claude -p <prompt> --output-format json --setting-sources project --permission-mode dontAsk \
  --permission-prompts none --tools "" --allowedTools <read tools, comma-joined> \
  --settings <run folder>/settings.json --model <model> --max-turns <n>
```

The settings file holds only a deny list for `Bash`, `Edit`, `Write`, `NotebookEdit` and `WebFetch`.

## How to run the check

Use a machine with Claude Code and one connector. In an empty folder, write a `settings.json` with the same deny
list. Run the command above with a prompt that calls one listed read tool, then one read tool that is not listed.
Use `--allowedTools` with the one listed tool and `--max-turns 5`.

## What the check must confirm

Write each answer below, with the Claude Code version.

1. The connector still loads. The listed tool's call works.
2. The unlisted tool is refused. Note how the refusal shows in the JSON. The adapter expects
   `permission_denials`, a list of objects with a `tool_name` field.
3. The JSON fields match what the adapter reads: `result` for the final text, `total_cost_usd` for the cost,
   `is_error` and `subtype` for errors. A run that hits the turn limit should show `subtype` as
   `error_max_turns`.
4. Whether any field shows that a tool call went through. The adapter never returns "went through" today,
   because no such field is known. Without one, the self-test can only report "refused" or "unknown".

## If the connector does not load

If the connector does not load with `--setting-sources project`:

- use `--setting-sources user,project` instead;
- read `permissions.allow` from `~/.claude/settings.json`;
- pass every allowed tool that is not in the source's read tools to `--disallowedTools`, because deny beats allow;
- write the reason in this note.

The self-test must still pass with the changed flags.

## Results

Not recorded yet.
