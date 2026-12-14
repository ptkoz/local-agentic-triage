# local-agentic-triage

Local, standard-library-only email triage for Python 3.14. Himalaya v2.1.0 is
the sole mail boundary. One fixed loopback Ministral model performs five separate passes with closed strict
JSON Schemas: summary generation, destination classification, independent sparse event extraction,
duplicate checking against nearby Calendar rows, and event completion only
after `create`. Guessed values never influence duplicate checking. A deterministic
single-calendar adapter only reads the configured Calendar; triage never creates
Calendar events. Each validated, eligible, non-duplicate event is instead attached
to that mail's Discord notification as an iCalendar (`.ics`) file for optional manual
import. Duplicate and skipped events produce no attachment. Every mail receives a mandatory
summary and an immediate Discord notification via Hermes before the IMAP
disposition is applied. Its heading names the destination
(`**Archiwum**` for `archive`, `**Inbox**` for `leave`), followed by the sent
date and the parsed sender display name and address. Destination failures are fatal/retryable; extraction,
later event, and attachment failures never block the notification or leave/archive.

`classifier/resources.py` is the single owner and loader of every frozen model
prompt and output schema; each resource is named after the model operation it
serves. `classifier/transport.py` owns model requests and their
context limits. `events` handles read-only Calendar lookup, deterministic event
validation, and RFC 5545 iCalendar export.
`mail/event_pipeline.py` orchestrates fresh lookup, boolean duplicate checking,
completion, horizon enforcement, and attachment preparation for each candidate,
yielding one immutable result per candidate.
`reporting` sends prepared attachments with the notification through Hermes.

## Offline development

```sh
make test
make compile
make smoke
```

Tests use synthetic data and never connect to mail, DMR, Calendar, Discord, or
other live services. Delivery requires an explicitly injected runner; direct `poll()` calls fail
closed before disposition. The production `mail poll` CLI injects the runner
and sends each notification immediately before applying the IMAP disposition.
A failed Discord send blocks the disposition; there is no durable state to retry
from, so a crash after send but before disposition can cause a duplicate notification
on the next poll.

## Build and install

```sh
python3.14 scripts/build.py
python3.14 scripts/install.py --python /absolute/path/to/python3.14
```

The installer atomically writes the zipapp, new config, and LaunchAgent files.
It preserves an existing config and creates private directories, including
the log directory. It never loads or starts services. Use `--home /temporary/home`
for isolated review. Templates use `@HOME@` and `@PYTHON@` and support arbitrary
home paths.

The generated config intentionally fails closed until every operational
placeholder is replaced. Set all of these explicitly:

- Himalaya account, inbox, and archive mailbox;
- Discord channel;
- the one allowed Calendar name;
- absolute Himalaya, Hermes, and poll-lock paths.

Unknown keys, unresolved placeholders, relative paths, and control characters are
rejected. Himalaya account and mailbox values are used consistently in CLI arguments
and IMAP SELECT commands. The application never reads Himalaya credentials or config.
Hermes delivers the rendered Discord notification for each mail.

`max_mail_bytes = 0` is deliberate: raw messages can consume unbounded local
memory so that no valid message is skipped by a default byte cap. Model-facing
fields remain bounded. Operators who prefer a hard local-memory ceiling may set
a positive byte count.

## Runtime commands

These commands have live effects and belong only in authorized deployment:

```sh
/absolute/path/to/python3.14 /absolute/home/.local/libexec/local-agentic-triage/local-agentic-triage.pyz mail poll
```

Put `--config /absolute/path/config.toml` before the command to override the
platform default. Poll uses a nonblocking run lock. Exit 0 is success, 1 is an
operational failure, 2 is CLI misuse, and 75 means the lock is busy. Triage logs only
technical stages, fixed error codes, and numeric IMAP UIDs, never private mail or
model content.

For read-only investigation of a single classification failure, use `mail
diagnose --uid <UID>` rather than `mail poll`. See the [safe debugging
runbook](docs/debugging.md) for UID/UIDVALIDITY scope, error-code meanings,
privacy rules, and the exact no-mutation procedure.

The poll LaunchAgent runs every 300 seconds. See
[architecture](docs/architecture.md) for the per-mail pipeline details,
[security](docs/security.md) for privacy boundaries, and the
[debugging runbook](docs/debugging.md) for production diagnosis.

## Deploy on a new macOS account

1. Install Python 3.14, Himalaya v2.1.0, Hermes, Docker Model Runner, and the
   local classification model. Configure Himalaya separately; never place mail
   credentials in this repository or in `config.toml`.
2. Clone the repository as the target macOS user and run:

   ```sh
   python3.14 scripts/install.py --python /absolute/path/to/python3.14
   ```

   This installs the zipapp, an unconfigured private config, and one unloaded
   LaunchAgent. It does not start mail processing or Discord delivery.
3. Edit
   `~/Library/Application Support/local-agentic-triage/config.toml`. Use
   [`config.example.toml`](config.example.toml) as the complete field reference.
   `@HOME@` is replaced automatically by the installer; replace every remaining
   `@...@` placeholder. Keep the file mode at `0600`. Discord
   channel, calendar/account names, executable paths, and lock paths
   belong only in this local file, never in Git.
4. Validate the complete configuration and installation without live effects:

   ```sh
   plutil -lint ~/Library/LaunchAgents/local.local-agentic-triage.poll.plist
   /absolute/path/to/python3.14 ~/.local/libexec/local-agentic-triage/local-agentic-triage.pyz config validate
   ```

   `config validate` parses every field, rejects unresolved placeholders and
   invalid targets, and confirms that the configured Himalaya and Hermes paths
   are executable. It does not contact any service. The LaunchAgent uses a minimal
   system `PATH`, so both executable paths must be
   absolute.
5. Before allowing live effects, verify the external dependencies separately:
   Himalaya v2.1.0 can access the configured account and both mailboxes; Docker
   Model Runner is running the model documented in `classifier/transport.py` on its
   loopback endpoint; Hermes has valid Discord delivery credentials; and the target
   Calendar exists with Calendar Automation/TCC permission granted to the
   production process. A GUI login
   alone does not establish these permissions or start Docker Model Runner.
6. On a new account, perform one explicitly authorized controlled run before
   scheduling. Use an isolated test account/mailbox; `mail poll` processes every
   eligible message in the configured Inbox, so a single synthetic message is
   safe only after explicitly confirming that no other eligible messages exist.
   Invoke `mail poll` manually and inspect the resulting Discord notification and
   any attached iCalendar files, mailbox state, and triage log entries. Calendar
   must remain unchanged.
   Do not use a real mailbox as an unreviewed first-run probe.
7. After those checks and explicit production authorization, load the poller from that
   account's active GUI session:

   ```sh
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.local-agentic-triage.poll.plist
   launchctl print gui/$(id -u)/local.local-agentic-triage.poll
   ```

   A logged-in GUI session is required because the pipeline depends on Docker
   Desktop and macOS Calendar/TCC access. To stop production, use `launchctl
   bootout gui/$(id -u) ~/Library/LaunchAgents/local.local-agentic-triage.poll.plist`.
   Launchd opens `~/Library/Logs/local-agentic-triage/poll.log` for the poller.

## eduVULCAN forwarding

If the parsed `From` address matches `noreply@vulcan.net.pl` case-insensitively,
triage forwards the original message to a detached local orchestrator
after the mandatory notification has been rendered and validated.
The launcher is `~/.local/bin/agentic-vulcan-orchestrator` and its config is
`~/Library/Application Support/agentic-vulcan/config.json`. Both paths are fixed.

Under launchd, the orchestrator's stdout and stderr appear alongside triage
messages in `~/Library/Logs/local-agentic-triage/poll.log`. Treat this log as sensitive.

- `agentic_vulcan_started` means only that triage spawned the orchestrator.
- `agentic_vulcan_failed` includes the exception traceback when triage could not
  prepare the handoff or start the orchestrator.

Either way, notification and mail disposition continue. Triage never waits for,
supervises, or retries the orchestrator. The orchestrator owns identify/read
repair and its installed rerun. `mail diagnose` never invokes it.
