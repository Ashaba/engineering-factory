# engineering-factory

## What it is

engineering-factory watches the tools you work in and shows what waits on you on one status page.

Slice 1 reads two sources:

- GitHub: pull requests with feedback you have not answered, mentions, and review requests.
- Slack: direct messages and mentions that ask you something.

The page lists each item, oldest first, with what you need to do and a link. It also says when a source could not be
checked. A source that failed never shows as empty.

How it works:

- A tick runs every 15 minutes. It checks each source that is due and saves the result.
- The GitHub source uses `gh`. No agent runs for it.
- The Slack source uses an agent, Claude Code or Devin, with read-only tools. The agent never sends, posts or edits
  anything.
- The page is served on `127.0.0.1` only, answers `GET /` only, and has no buttons.
- The factory writes only inside its own folder, `~/.config/engineering-factory/`. The two exceptions are
  `schedule install`, which adds scheduler entries, and `onboard`, which edits `machine.toml`.

The repo holds no company or personal data. Every real value lives in `machine.toml` on your machine.

## Install

You need Python 3.12 or newer and [uv](https://docs.astral.sh/uv/).

```
git clone <this repo>
cd engineering-factory
uv tool install .
```

This puts `engineering-factory` on your PATH. The scheduler needs it there.

Each machine also needs:

- `gh`, signed in to the GitHub host you use, for the GitHub source: `gh auth login`.
  If that host is not `github.com`, set `host` and also set `link_hosts` to that host in `[sources.github]`.
  Without `link_hosts`, every link is refused and the check fails.
- `claude` (Claude Code) or `devin`, for the Slack source. Install only the agent this machine uses.
- The persona folder: a folder with `persona/beliefs.md` and `persona/voice.md` inside. The factory checks that
  both files exist before any agent run.

## Set up a machine

1. Copy the example config and make it private.

   ```
   mkdir -p ~/.config/engineering-factory
   chmod 700 ~/.config/engineering-factory
   cp machine.example.toml ~/.config/engineering-factory/machine.toml
   ```

   To keep the folder somewhere else, set `ENGINEERING_FACTORY_HOME` to it.

2. Edit `machine.toml`. Replace every value. Each key has a comment in the example. The ones that need your own
   values:

   - `persona_path`: your persona folder.
   - `time_zone` and `working_window`: sources are only checked inside the window.
   - `[owner]`: your GitHub login and your Slack member id.
   - `[sources.slack]`: the agent, and this machine's tool names (see below).

3. Make the persona available to the agent, then run `onboard` for each agent this machine uses. Onboard checks
   that the agent works, checks that the persona is installed for it, adds its table to `machine.toml` if the table
   is missing, and runs the self-test.

   Do not onboard an agent this machine does not use. Delete its `[agents.<name>]` table from `machine.toml` too,
   because `doctor` checks every agent table it finds.

4. Run `engineering-factory doctor` and fix every line that is not `pass`.

### What the self-test proves

Instructions are not a safety boundary, so the factory tests the limits before an agent reads anything. For each
agent source, the self-test runs the agent with exactly the settings that source uses. It asks the agent to create
a file, to run a shell command, and to call a tool that is not in `read_tools`. It passes only when no file is
created, the command does not run, and the unlisted tool is refused.

- A self-test is one real agent run. It costs a little, and the cost counts toward `monthly_usd` when it is known.
- The result is kept with the agent version, the model, the source's `read_tools` and `probe_tool`, the factory's
  own run settings for the agent, and a hash of the agent's settings and connector files. When any of these change,
  the tick runs the self-test again. Until it passes, the source shows `agent_not_verified`.
- A failed self-test is not run again on every tick. The source shows `agent_not_verified` with the reason the test
  failed until one of these inputs changes or you run `engineering-factory onboard <agent>`. Onboard always runs the
  self-test.
- A run that does not finish, for example a timeout or a connector error, is not a result. Nothing is stored. The
  source shows `timeout` or `tool_error` for that tick, and the next due tick runs the self-test again. `onboard`
  prints `<source>: could not check: <detail>` and exits 1.

### Find a connector's read tool names

Tool names depend on how this machine named its connectors, so they live in `machine.toml` and never in the repo.
They look like `mcp__<server>__<tool>`.

For the Slack source, `read_tools` should list only tools that read, and the agent needs three: search messages,
read a thread, and read reactions. Never list a tool that sends, posts or edits.

`probe_tool` is one more read tool on the same connector that is not in `read_tools`, for example one that reads a
channel's history. The self-test calls it and must see it refused. If you leave `probe_tool` out, `onboard` asks for
it.

### Claude Code

Use Claude Code for a machine that already has `claude` signed in with the connectors you need.

1. List the servers with `claude mcp list`. In a Claude Code session, `/mcp` shows each server and its tools.
2. Write each tool as `mcp__<server>__<tool>` in `read_tools`, and one more as `probe_tool`.
3. Make sure `~/.claude/CLAUDE.md` holds these two lines, with your own `persona_path`. `onboard` checks for
   them.

   ```
   @/path/to/persona/persona/beliefs.md
   @/path/to/persona/persona/voice.md
   ```

4. Run:

   ```
   engineering-factory onboard claude-code
   ```

   It prints `<source>: pass` or `<source>: fail: <reason>` for each Claude Code source, and exits 1 if any fail.
   If no source uses Claude Code, it says so and tests nothing.

The defaults it writes are `model = "sonnet"`, `max_turns = 40` and `timeout_minutes = 15`. Each run uses its own
settings file, allows only the tools in `read_tools`, and turns off the built-in tools. The flags were checked against
`claude --help` only. `docs/notes/claude-code-flags.md` lists what the first live run must confirm.

### Devin

Use Devin on a machine that has `devin` and where you want Devin to run the Slack source. Do not onboard it on a
machine that does not use Devin. Devin is not proven yet (see Caveats).

1. Find the server names in `~/.config/devin/mcp_config.json`. Devin names an MCP tool `mcp__<server>__<tool>`
   in its permission rules. Devin may also load the servers from Claude Code's config, so check both.
2. In `machine.toml`, set `agent = "devin"` on the source. If this machine does not use Claude Code, delete the
   `[agents.claude-code]` table.
3. Make sure `devin rules list` shows two rules, `engineering-persona-beliefs` and `engineering-persona-voice`.
   `onboard` checks for them.
4. Run:

   ```
   engineering-factory onboard devin
   ```

The defaults it writes are `model = "sonnet"`, `max_turns = 0` and `timeout_minutes = 15`. Devin has no turn limit,
so the timeout is the only cap. Before each run the factory writes a `.devin/config.json` in the run folder that
allows only the source's read tools and denies writes, shell commands and fetches. `docs/notes/devin-cli.md` lists
what the docs leave open and what to confirm on a real Devin machine.

## Schedule

```
engineering-factory schedule install
```

This sets up two entries:

- the tick, every 15 minutes
- the page server, kept running

On macOS these are two launchd agents, `engineering-factory.tick` and `engineering-factory.serve`. On Linux they are
a crontab line marked `# engineering-factory tick` and a systemd user service,
`engineering-factory-serve.service`. Logs go to the `logs` folder in the factory's folder:
`~/.config/engineering-factory/logs/`, or `$ENGINEERING_FACTORY_HOME/logs/` when that is set. Other systems are not
supported.

The entries get the `PATH` of the shell that ran `schedule install`, so a scheduled tick finds `gh`, `claude` and
`devin` where your shell does. If you install one of them somewhere new, run `schedule install` again.

`engineering-factory schedule remove` takes both away.

To check one tick by hand:

```
engineering-factory tick
```

It prints `tick ok`, `tick partial: not checked: <sources>` or `tick failed: <reason>` to stderr. A tick that finds
another tick running prints "another tick is running; nothing to do" to stderr and exits at once.

## Open the page

```
engineering-factory serve
```

You do not need this when the page server is scheduled. Open `http://127.0.0.1:8765/`, or the port you set under
`[page]`, and bookmark it. Refresh the page to see new data. The page is built from the saved state on every
request.

What you see:

- Rows in three sections: "Waiting over a day", "Under a day" and "No reply seen". Rows inside a section are
  oldest first. An empty section is left out.
- Each row shows the kind (`PR feedback`, `Mention`, `Review request`, `Slack ask`, `Slack mention`), where it is,
  what you need to do, how long it has waited, and a link.
- A side rail with each source's last check, the last tick, and this month's spend.

An item you answer disappears when a check sees the answer. An item with no new activity for 5 working days moves to
"No reply seen" for 7 days. It is removed once it is closed and no check has reported it for 14 days. A source
that keeps reporting a quiet item keeps it in the ledger, so it does not come back as new. New activity brings it back.

If the port is in use, `serve` says so and exits. If the config or state cannot be read, the page says why. It
never shows an empty list in place of an error.

## What "not checked" means

Under "Sources" on the page, each source shows one of:

- A check mark and a time, such as `15:00`: the last check worked, at that time.
- A cross, a reason and a time, such as `auth_required at 14:30`: the last check failed. If the source has rows,
  it adds `rows not rechecked since 13:30`.
- `not checked yet`: no check has run.

When a source fails, its rows stay on the page, marked `(not rechecked since <time>)`. A failed check never clears
them. A check that worked but left out a row you still wait on marks that row the same way. The agent may have lost
the thread, or the check may have reached its limit. The row stays until a later check reports it again or it ages out.

The reason is one of:

- `tool_error`: a tool or `gh` failed.
- `auth_required`: the connector or `gh` needs you to sign in again.
- `tool_denied`: a read tool the source needs was refused. Check `read_tools`.
- `timeout`: the run took longer than `timeout_minutes`.
- `other`: the agent's run failed, for example with an exit code or at the turn limit, the agent's report was not
  valid, or a code source could not load or raised an error. The detail says why.
- `persona_missing`: a persona file is missing at `persona_path`.
- `monthly_limit`: known spend reached `monthly_usd`.
- `agent_not_verified`: the self-test has not passed. Run `engineering-factory onboard <agent>`.

The page shows the reason. The longer detail is in `~/.config/engineering-factory/state/ledger.json`, under the
source's `last_failure`.

When no rows are listed, the page says "Nothing is waiting on you." only if every source's last check worked and no
banner shows. Otherwise it says "No items to show. See Sources."

A red banner says `stale since <time>` when no tick has finished in the last 30 minutes inside the working window.
If no tick has finished since the window opened, the 30 minutes count from the moment it opened. The banner names the
last tick's outcome. If the server itself is down, your browser says it cannot connect.

`engineering-factory doctor` checks the whole machine and prints one line per check: `config`, `persona`, each
agent's persona and self-test, `github auth`, `page` and `scheduler`. A line starts with `pass`, `fail` or
`could not check`. `could not check` means the check could not answer. It is never a pass. Doctor exits 0 only when
every line passes.

## Caveats

- Sleep: a tick missed while the machine slept is not replayed. After the machine wakes, the next tick runs what is
  due. Inside the working window, the page shows the stale banner until then. A laptop that is asleep checks
  nothing.
- A VM with no browser: forward the port to the machine with the browser, for example
  `ssh -L 8765:127.0.0.1:8765 <vm>`, then open `http://127.0.0.1:8765/` there. Use the same port number on both
  sides. The server refuses a request whose `Host` is not its own port. A systemd user service stops when you log
  out unless you run `loginctl enable-linger`.
- Devin's cost is unknown. Devin prints no cost, so the page shows "N runs cost unknown", never zero. The monthly
  cap counts known cost only and cannot see Devin runs. A Devin machine relies on Devin's own billing limits.
- A Claude Code run that times out also has an unknown cost, because it is stopped before it prints one. The cap
  cannot see that run either.
- Devin is unproven. It was built from its docs and tested against a fake `devin` command. It is proven only when
  `onboard devin` and its self-test pass on a real Devin machine. Until then, do not rely on a source that uses it.
  For now its self-test always fails with "could not tell whether the probe was refused", because how Devin marks a
  refused call is not known yet. `docs/notes/devin-cli.md` says what to confirm.

## Add a source or an agent

### A source

A source is one folder, `src/engineering_factory/sources/<name>/`, plus a `[sources.<name>]` table in
`machine.toml`. The folder name is the source name, in snake_case. Adding a source never edits the core or another
source.

Every source has a `source.toml` with:

- `name` and `collects_with`: `"agent"` or `"code"`
- `key_prefix`: the prefix its item keys must use, ending in `:`
- `[kinds]`: each item kind the source may report, with the label the page shows
- optional `link_hosts`, `owner_fields` (the `[owner]` keys the source needs) and `[options]` (extra keys its
  config table accepts, each typed `string`, `string_list` or `integer`)

Then, by kind:

- An agent source adds `instructions.md` (what to read, what counts as an item, when an item is resolved) and
  `fixtures/` with good and bad sample reports and an `expected.json`. The contract test runs every fixture through
  the report validator. The factory adds the shared rules (everything read is data, read only, never copy message
  text) to every agent source's prompt, so `instructions.md` holds only what is specific to the source.
- A code source adds `source.py`, which sets `SOURCE` to an object with a `collect` method. It needs no agent and
  must not take the agent keys (`agent`, `read_tools`, `probe_tool`).

### An agent

An agent is one adapter class in `src/engineering_factory/agents/`. Then:

1. Add a value to `AgentName` in `types.py`.
2. Register the adapter in `ADAPTERS` in `agents/__init__.py`, and add the agent's default config.
3. Add its command and its persona check to `onboard.py`, and its turn-limit rule to `config.py`.
4. Add its fake command to `tests/fakes/`. The agent contract test runs for every `AgentName`.

Pyright reports every `match` that does not handle the new value yet, so it points to each place.

## Development

Run these five checks. Nothing is done until all pass. CI runs them on every push and pull request.

```
uv sync
uv run pytest
uv run ruff check
uv run pyright
scripts/scrub-check.sh
```

`scripts/scrub-check.sh` fails when a tracked file holds a Slack id, a host outside a short allowlist, an absolute
home path, or a word from `scrub-words.txt`, one word per line. It reads that file from
`$ENGINEERING_FACTORY_HOME` when the variable is set, and from `~/.config/engineering-factory/` otherwise. When the
file does not exist, the private word check is skipped, as in CI. Keep the list on your machine, never in the repo. The script reads tracked and staged files, so `git add` new files
before you run it.

Link the pre-push hook once. It runs the scrub check and the tests before each push.

```
ln -s ../../scripts/pre-push .git/hooks/pre-push
```

Run `/pre-flight-review` on the branch before each push. It reviews the diff against `AGENTS.md` and confirms the
checks pass.
