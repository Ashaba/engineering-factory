# Devin CLI: what the docs say

The Devin adapter is built from docs.devin.ai and tested against a fake `devin` command. It has not run
against a real Devin. Where the docs say nothing, this note says "not documented" and the adapter treats the
point as unknown.

Sources:
- https://docs.devin.ai/cli/reference/permissions
- https://docs.devin.ai/cli/reference/commands
- https://docs.devin.ai/cli/reference/configuration/config-file
- https://docs.devin.ai/cli/extensibility/mcp/configuration
- https://docs.devin.ai/cli/essential-commands

## Permission rules

Rules go in the `permissions` object of a config file, in the lists `allow`, `deny` and `ask`.

| Rule | Meaning |
| --- | --- |
| `Read(glob)` | Read a file |
| `Write(glob)` | Write or edit a file |
| `Exec(prefix)` | Run a shell command. The prefix matches whole words, so `Exec(git)` covers `git status` but not `gitk`. |
| `Fetch(pattern)` | An HTTP fetch, matched with a URL pattern. A `domain:` shorthand matches any path on one domain. |
| `read`, `edit`, `grep`, `glob`, `exec` | Tool-level names. They allow or deny the whole tool. |
| `mcp__<server>__<tool>` | One MCP tool |
| `mcp__<server>__*` | Every tool on one server |
| `mcp__*` | Every MCP tool |

Rule order: deny rules are checked first, then ask rules, then allow rules. A deny rule always wins. An allow
rule cannot override a deny rule, however specific it is. If no rule matches, Devin asks.

Path globs: `*` matches inside one path segment, `**` matches across segments. A bare `Read(**)` matches only
files under the current folder. `Read(/**)` matches the whole system. The docs state this for `Read`. They do not state it for `Write`.

Rule levels, highest first: organization settings, session grants, `.devin/config.local.json`,
`.devin/config.json`, the user file `~/.config/devin/config.json`.

Not documented:
- Whether `Exec(*)` and `Fetch(*)` match every command and every URL. The docs show prefix and URL-pattern
  forms, not a match-all form.
- What a permission prompt does in print mode.
- Whether the tool-level names `edit` and `exec` cover every built-in write and shell tool.

The deny list the adapter writes is `Write(**)`, `Exec(*)`, `Fetch(*)`, `edit` and `exec`. The rule forms match
the docs. Because match-all is not documented for `Exec` and `Fetch`, the tool-level `exec` and `edit` names are
listed too. A bare `Read(**)` is documented as matching only the current folder, and `Write(**)` may work the same way, so
the self-test is what proves the limits hold.

## Files

| File | Use |
| --- | --- |
| `~/.config/devin/config.json` | User settings |
| `.devin/config.json` | Project settings |
| `.devin/config.local.json` | Project overrides |
| `~/.config/devin/mcp_config.json` | User MCP servers |
| `.devin/mcp_config.json` | Project MCP servers |
| `.devin/mcp_config.local.json` | Project MCP overrides |

MCP servers sit under a top-level `mcpServers` key in the `mcp_config.json` files. Before version v3000.3 they
were in `config.json`. Devin moves old entries on startup. Config files accept JavaScript-style comments, so the
adapter hashes their raw bytes and does not parse them.

The config file has a `read_config_from` key that turns on importing settings from other tools. The default is
not documented. The docs do not say which MCP servers a run loads when it starts.

## Flags the adapter uses

| Flag | Meaning |
| --- | --- |
| `-p`, `--print [PROMPT]` | Print the response and exit. This is the non-interactive mode. |
| `--model <MODEL>` | Choose the model |
| `--respect-workspace-trust [true\|false]` | Defaults to `true`. Print mode cannot show the trust prompt, so it fails in an untrusted folder unless this is `false`. |
| `--export [PATH]` | Export the conversation in ATIF format after each turn. If no path is given, a default path is used. The default is not documented. |
| `--permission-mode <MODE>` | `normal` is the default. The adapter does not set it. |

Not documented:
- Whether `--export` works together with `-p`.
- Whether the export file exists when the run times out or fails.

## Version

`devin version` prints the current version and exits. The docs say it is equivalent to `devin --version`. The
global flags table does not list `--version`, so the adapter runs `devin version`.

The text it prints is not documented. The adapter accepts one line made of a version number, with an optional
`devin ` before it and an optional `v`. Anything else is "agent unavailable".

## Export format

The docs name the format (ATIF) in the `--export` flag description. They do not describe its fields.

Not documented:
- The field that names a tool call.
- The field that says a tool call failed or was refused.
- The default export path.

The adapter reads the export from `<run folder>/transcript.json` and assumes the field names below. These are
guesses and must be checked against a real export on a Devin machine.

- `steps`: a list of steps.
- `steps[].tool_calls[]`: each call has `function_name` (the tool's name) and a unique `tool_call_id`.
- `steps[].observation.results[]`: each result has `source_call_id` (the call it answers), `is_error`, a
  boolean, and `content`, text.

`is_error` only says a call failed. It cannot tell a refusal from another failure, such as bad arguments or a
server error. A server can also answer with its own "permission denied" after the call was allowed, and then the
allow list was never tested. Any guess at the wording of a refusal could read one of those as a refusal, and that
would pass the safety test by mistake. So until a real export shows how Devin marks a refusal, the adapter never
reports "refused". Every result with `is_error` set to `true` counts as a failure, and the Devin self-test fails
with "could not tell whether the probe was refused". That is the safe direction.

The adapter reports, for a run that finished:
- "went through" only when a call to the probe tool has results and every result has `is_error` set to `false`;
- "unknown" for everything else: no file, a file that does not parse, a shape that differs from the above, two
  calls with the same id, no call to the probe tool, a call with no result, results for one call that disagree
  or cannot be read, a result that does not name its call, or any result with `is_error` set to `true`.

A run that timed out or failed is "unknown", because its export may be partial. Any export left from an earlier
run is deleted before the run starts.

If any call to the probe tool went through, the answer is "went through".

If the real export names these fields differently, every probe reads "unknown" and the self-test fails. That is
the safe direction. Update the reader and the fake export in the tests together.

## To confirm on a Devin machine

1. `devin version` prints a version the adapter accepts.
2. `devin -p ... --export <path>` writes the file in print mode, including when a tool call is refused.
3. The real field names for a tool call, its result, and a refusal. Fix the reader if they differ.
4. How a refusal shows in the export: whether a flag marks it apart from other failures, and the wording of its
   text, and whether that text names the tool. A refusal must name the tool, so that a server's own "permission
   denied" is not read as a refusal. Until this is known, the self-test cannot pass on Devin. Teach the reader
   to report "refused" from what Devin writes, and add a test with a real export.
5. A tool that is on the allow list's server but not in the allow list is refused in print mode, not prompted.
6. What `Exec(*)`, `Fetch(*)` and `Write(**)` block, and whether MCP servers from other tools' settings load.

## Results

Not recorded yet.
