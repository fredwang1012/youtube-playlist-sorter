# youtube-playlist-sorter

Draw a flow chart of channels, filters and playlists, and a scheduled job runs it: new videos from the channels I care
about are filtered by title, description, tags, length, age and type, and land in the right YouTube playlist
automatically.

![The Rules tab after a Preview: each node shows how many recent videos pass and drop there, and the open Keywords node lists them with the reason](docs/rules-preview.png)

*The Rules tab after a Preview, with made-up channels and videos.*

## How it works

| Node | What it does | Examples |
| --- | --- | --- |
| Source | Emits new videos | One channel, all subscriptions, a channel group |
| Filter | Passes or drops videos | Keyword include/exclude, regex, duration, skip Shorts, age, skip live streams |
| Destination | Adds the video to a playlist | Topic playlists |

The graph is the config, a YAML file. Edit it by hand or draw it in the web UI. A scheduled run reads each channel's
RSS feed, sends the uploads it has not seen before through the graph, and adds the ones that reach a playlist to it.
Nothing is written to YouTube by a preview or a dry run.

The web UI is a small page for phone and desktop with three tabs:

- **Queue** shows one playlist you pick as your watch queue. Ticking a video removes it from that playlist.
- **Rules** is the graph editor (React Flow). **Preview** tries the edited rules on each channel's latest videos and
  shows, per node, which pass and drop and why. **Save** puts the rules into use.
- **Activity** shows today's quota use, the recent runs with how long each took and what it filed, and any errors.

**Check now**, in the Queue tab, starts a run right away.

## Setup

Prerequisites: Python 3.12 with [uv](https://docs.astral.sh/uv/), and the Google account that owns the playlists.

```bash
py -3.12 -m uv sync
```

There are two ways to run it. On a Windows PC, follow this section and then
[Daily schedule](#daily-schedule-windows-task-scheduler). On a Linux server with the web UI, do the same sign-in on
your PC first, then follow [docs/REMOTE.md](docs/REMOTE.md). The commands here are for Windows; on Linux or macOS
type `uv` in place of `py -3.12 -m uv`. The tests run on Windows and Linux. macOS is untested.

### Google Cloud project

YouTube access needs your own OAuth client. These steps follow the current Google Auth Platform console
(console.cloud.google.com, "Google Auth Platform" in the left menu).

1. **Create a new, dedicated project.** Do not reuse another app's project. The OAuth consent screen (name, scopes,
   publishing status) is shared by every client in a project, so changing it here would change that app too.
2. **Enable the API.** APIs & Services, Library, search "YouTube Data API v3", Enable.
3. **Get started.** Google Auth Platform, Get started. Fill in the app name and a support email. Choose **External**
   as the audience, add a contact email, and accept the policy.
4. **Branding.** Set the app homepage link, a privacy policy link, and add the domain of those links under
   authorized domains. The privacy policy can be any public page you control, such as a GitHub gist saying the app
   only reads your channel and playlists and stores nothing outside your machine. Do not upload a logo: a logo
   triggers a verification review.
5. **Data Access.** Add or remove scopes, add `https://www.googleapis.com/auth/youtube.force-ssl`, and save.
6. **Audience.** Under Publishing status choose **Publish app** and confirm. The "requires verification" banner can be
   ignored for a tool only you use. An unverified app is capped at 100 users and shows an "unverified app" warning
   at sign-in, which is expected.
7. **Clients.** Create client, application type **Desktop app**, Create, then **Download JSON**. Save the file as
   `~/.config/youtube-playlist-sorter/client_secret.json` (on Windows,
   `C:\Users\<you>\.config\youtube-playlist-sorter\client_secret.json`). It stays outside the repo. Set
   `CLIENT_SECRET_PATH` in `.env` to keep it somewhere else.
8. **Sign in.**

   ```bash
   py -3.12 -m uv run python -m app.cli auth
   ```

   A browser tab opens. On the warning page choose **Advanced**, then **Go to (app name) (unsafe)**, and allow
   access. `whoami` then prints your channel name.

Do publish the app (step 6). An app left in **Testing** has refresh tokens that expire after 7 days, so the daily
job would stop every week until you ran `auth` again.

Other settings come from the environment or a `.env` file at the repo root: `DAILY_QUOTA_BUDGET` (default 8000),
`MAX_FILED_PER_RUN` (default 25, see below), `ALLOW_ANY_PLAYLIST` (default false), `DATA_DIR` and
`CLIENT_SECRET_PATH`. The topic filter adds `LLM_MODEL`, `LLM_DAILY_CALL_CAP` and `LLM_PREVIEW_CALL_CAP`
([Topic filter](#topic-filter-ai)).

Two rules keep a run from flooding a playlist. A channel that is already known only files uploads from after its
first run (with one day of slack for a slow feed): an older upload that turns up unseen, for example when the feed
fails and the longer uploads list is read instead, is marked seen and counted as "Ignored" in the run's output.
And one run files at most `MAX_FILED_PER_RUN` newly found videos: when more turn up at once it files the newest,
skips the rest for good, lists their ids in the run's errors and exits 6, so the failure alert goes out. Add
skipped videos by hand if they were wanted; `MAX_FILED_PER_RUN=0` turns the limit off.

## Commands

```bash
py -3.12 -m uv run python -m app.cli whoami
py -3.12 -m uv run python -m app.cli playlists        # your playlist ids and titles
py -3.12 -m uv run python -m app.cli channels         # channel ids of your subscriptions
py -3.12 -m uv run python -m app.cli run --graph graphs\mine.yaml [--dry-run] [--backfill N]
py -3.12 -m uv run python -m app.cli preview --graph graphs\mine.yaml --node <node id>
py -3.12 -m uv run python -m app.cli snapshots [--snapshot ID]        # saved playlist states, or the items of one
py -3.12 -m uv run python -m app.cli restore --snapshot ID [--apply]  # put a playlist back to a saved state
py -3.12 -m uv run python -m app.cli llm-key                          # save an Anthropic API key (topic filter)
py -3.12 -m uv run python -m app.cli serve                            # the web UI, on 127.0.0.1:8765
```

`serve` needs the page built once (`npm ci` and `npm run build` in `web/`, Node 22) and a sign-in method set up as in
[docs/REMOTE.md](docs/REMOTE.md).

## Writing a graph

Draw it in the Rules tab, or write it by hand: a graph is a YAML or JSON file with `nodes` and `edges`. Copy [graphs/example.yaml](graphs/example.yaml) to
`graphs/mine.yaml` (git ignores that name) and edit it. Every node type:

```yaml
version: 1
settings:
  multi_match: all          # "all": file into every destination reached; "first": stop at the first one
nodes:
  - id: cooking_channels
    type: source.channel_group      # also: source.channel (channel_id), source.subscriptions (no params)
    params:
      channel_ids: [UCxxxxxxxxxxxxxxxxxxxxxx, UCyyyyyyyyyyyyyyyyyyyyyy]
  - id: no_shorts
    type: filter.shorts             # mode: exclude | only
    params: {mode: exclude}
  - id: no_live
    type: filter.live               # drops live streams and premieres that have not aired
  - id: long_enough
    type: filter.duration           # min_seconds and/or max_seconds
    params: {min_seconds: 300}
  - id: recent
    type: filter.age                # drops videos published more than max_days ago
    params: {max_days: 7}
  - id: recipes
    type: filter.keyword            # whole word, case-insensitive; passes if any include term matches
    params:
      include: [recipe, baking]
      exclude: [sponsored]
      fields: [title, tags]         # title, description, tags
  - id: not_a_vlog
    type: filter.regex              # negate: true drops on a match
    params: {pattern: "vlog|q&a", fields: [title], negate: true}
  - id: cooking_playlist
    type: destination.playlist
    params: {playlist_id: PLxxxxxxxxxxxxxxxxxxxxxx, title: Cooking}
edges:
  - {from: cooking_channels, to: no_shorts}
  - {from: no_shorts, to: no_live}
  - {from: no_live, to: long_enough}
  - {from: long_enough, to: recent}
  - {from: recent, to: recipes}
  - {from: recipes, to: not_a_vlog}
  - {from: not_a_vlog, to: cooking_playlist}
```

A source emits videos, each filter passes or drops them, and a destination files whatever reaches it. A node can
have several outgoing edges, so one source can feed several branches. The loader rejects unknown node types, bad
parameters, cycles and unreachable destinations, naming the node. `filter.llm` filters by topic with a model
([Topic filter](#topic-filter-ai)). `router.llm` is reserved for a later version and fails at run time today.

Find the ids with the tool: `channels` prints the `UC...` channel id of each subscription, and `playlists` prints the
`PL...` id of each playlist you own. A destination must be a playlist you own.

The first time a channel is seen, its current feed is marked as seen so the back catalogue is not filed. Pass
`--backfill 5` to take the newest five videos of each new channel instead.

## Topic filter (AI)

A `filter.llm` node keeps the videos that are about a topic you describe, for a channel that mixes subjects:

```yaml
  - id: research
    type: filter.llm
    params:
      prompt: machine learning research papers   # what to keep, in plain words
      # min_confidence: 0.5                      # a yes the model is less sure of than this drops the video
      # model: claude-haiku-5-5                  # default: LLM_MODEL
```

In the Rules tab it is the **Topic filter (AI)** node. A small Claude model reads the video's title, the first 1,500
characters of its description and its tags, and answers yes or no with how sure it is and a one-line reason. Preview
and the dry run show that reason for every video. It does not see the transcript or the picture.

**It costs money.** Every other part of this tool is free; this node calls the Anthropic API, which bills per call.
With the default model a video is a few hundredths of a US cent (an estimate from the list price, not a measured
bill). It needs an API key from the [Claude Console](https://platform.claude.com/), kept in the secret store like
the other secrets and never in a file or the rules:

```bash
py -3.12 -m uv run python -m app.cli llm-key          # local: hidden prompt, saved in the OS keychain
sudo bash /opt/ytps/deploy/setup.sh llm-key           # on the server, see docs/REMOTE.md
```

What keeps it cheap and safe:

- **Each video is asked about once.** The answer is saved in `state.db` by video and by question (the prompt and the
  model), and a run, a dry run and a preview all reuse it. Change the prompt and the videos are asked about again.
  A preview's answers are saved too, so the next run does not pay for them a second time.
- **A daily limit.** At most `LLM_DAILY_CALL_CAP` calls (default 200) per Pacific day, next to the quota budget, and a
  preview asks about at most `LLM_PREVIEW_CALL_CAP` videos it has no answer for (default 25). The Activity tab shows
  the day's count.
- **No answer means wait, never a guess.** When the model cannot be asked (no key, the limit, the API is down, an
  answer that is not a clear yes or no), the video is neither filed nor dropped. It is not filed by another branch
  either. It stays unseen, the run's report says why, and the next run asks again; a video that failed is retried
  after two hours. A run that leaves videos waiting still exits 0, so it sends no failure alert. After three days
  without an answer the video is given up: marked seen, not filed, and listed in the run's errors.
- **The run stops asking** after three failed calls in a row, or at once when the key is refused or rate limited.

Runs are otherwise unchanged: a graph without this node never loads the Anthropic library or reads the key.

## Preview and dry run

```bash
py -3.12 -m uv run python -m app.cli run --graph graphs\mine.yaml --dry-run
py -3.12 -m uv run python -m app.cli preview --graph graphs\mine.yaml --node recipes
```

They answer different questions, and neither writes to YouTube or marks a video as seen.

- **`run --dry-run`: what would the next run do?** Only videos no run has handled yet count, so right after a run it
  shows little or nothing. It prints, per node, how many videos passed and dropped with up to three example titles,
  the projected filings per playlist, and the quota a real run would spend.
- **`preview`, and Preview in the Rules tab: what do these rules let through?** It takes the newest 10 videos of each
  channel, already handled or not, and lists the ones that pass and drop at a node with the reason, so a filter can be
  tuned at any time. Videos no run has handled yet are marked "new". Saving new rules does not file the
  others, even if they match. `--backfill N` changes the 10 on the command line; a feed holds at most 15.

Both make read calls, which cost quota and are added to the day's count. A preview of 50 channels costs about 60
units, and up to 100 more when their feeds are down.

## Quota

YouTube gives each project 10,000 units a day, reset at midnight Pacific time. The tool counts its own usage in SQLite
per Pacific day and stops inserting before the budget (default 8000), so a bad day cannot lock the project out. Runs,
previews, dry runs, `restore` and the web UI are counted (`whoami`, `playlists` and `channels`, a unit or a few each,
are not). The count is in the `state.db` of the machine that made the calls, so a dry run on the laptop does not show
on a server's meter.

| Call | Cost |
| --- | --- |
| RSS feed, per channel | free (not an API call) |
| `videos.list` | 1 unit per 50 videos |
| `playlists.list` (my playlists) | 1 unit |
| `subscriptions.list` | 1 unit per page of 50, cached for 24 hours |
| `playlistItems.list` (uploads fallback, per channel) | 1 unit, plus 1 for `channels.list` the first time for a channel |
| `playlistItems.list` (check after a crash) | 1 unit |
| `playlistItems.list` (a channel's Shorts list, only when the graph has a Shorts filter) | 1 unit per channel with a new video of 3 minutes or less |
| `playlistItems.list` (a playlist's snapshot before a run adds to it, or the Queue tab) | 1 unit per 50 items |
| `playlistItems.insert` | 50 units |
| `playlistItems.delete` (a tick in the Queue tab, or `restore`) | 50 units |

A worked day: 150 subscriptions, about 60 new uploads, 25 of them match a rule.

- my playlists: 1
- subscriptions, 3 pages: 3
- `videos.list`, 60 videos in 2 batches: 2
- Shorts lists, if a Shorts filter is in the graph and 10 channels posted something short: 10
- 25 inserts at 50 each: 1250
- Total: about 1266 units, well under 8000.

At the default budget the cap is 160 inserts a day. Filings over the cap wait in a queue and go in the next day. The
run summary shows the units used this run and today.

## Safety

- **Runs only add.** The only write a run makes is `playlistItems.insert`. It never edits videos, playlists or
  subscriptions, and never calls `search.list`.
- **Two things delete, and you start both.** `playlistItems.delete` removes an item from a playlist, never a video.
  It is called by a tick in the Queue tab, only for an item YouTube lists in the saved queue playlist, and
  by `restore --apply` on the command line, only for items added since the snapshot to a playlist you own. No
  scheduled run deletes anything.
- **A snapshot before every change.** Just before a run adds to a playlist, a tick removes from the queue or a
  restore starts, the playlist's item list is saved in the state database (the newest 100 per playlist; an unchanged
  playlist is not saved twice). It costs 1 quota unit per 50 items for a run and nothing for a tick. If a run cannot
  save one, it adds nothing to that playlist and tries again next run. `snapshots` lists them. `restore --snapshot
  ID` shows what was added and removed since, and with `--apply` removes the added items and adds the removed
  videos back (50 units each, stopping at `TICK_QUOTA_CEILING`; run it again to continue). Added-back videos go to
  the end of the playlist: YouTube does not let the old position or added date be restored.
- **Only playlists you named.** It writes only to playlists that are destinations in your graph and owned by the
  signed-in account. A foreign playlist id stops the run before any work. `allow_any_playlist` (default false)
  overrides that.
- **No duplicates, even after a crash.** Each insert is recorded in SQLite before it is sent. If the process dies
  mid-insert, the next run sees the open record, asks YouTube whether the video is already in the playlist (1 unit),
  and inserts only if it is not. A recorded filing is never inserted twice.
- **Residual risk.** The HTTP library may resend a request once if the connection drops mid-call. In that rare case
  YouTube could add the same video twice. It is the one gap the duplicate check cannot close.
- **Full playlists.** A playlist that hits YouTube's 5000-item limit is skipped for 24 hours and its filings stay
  queued.
- **Token storage.** On a PC the refresh token lives in the system keychain through `keyring` (the Windows Credential
  Manager on Windows). On the server it is a `systemd-creds` file, encrypted with that machine's key and decrypted
  only for the services that need it. It is never in the repo or the logs.
- **Revoking access.** Remove the app at https://myaccount.google.com/permissions. The next run then tells you to run
  `auth` again.

## Daily schedule (Windows Task Scheduler)

`scripts/run_daily.cmd` changes to the repo, runs the tool and appends its output to `data\run.log`. The log holds run
summaries and error messages, no tokens. It runs `graphs\mine.yaml`, or the graph you pass as its first argument.

Create the task (this one runs at 06:30 every day; change the path and time):

```bat
schtasks /Create /TN "YouTube Playlist Sorter" /SC DAILY /ST 06:30 /F /TR "\"C:\dev\UofT\Projects\youtube-playlist-sorter\scripts\run_daily.cmd\""
```

The wrapper sets the working directory, so the task needs no "start in" folder. The task runs as you, only while you
are signed in, which the keychain needs. If the computer is asleep at 06:30, open Task Scheduler, the task's Settings
tab, and tick "Run task as soon as possible after a scheduled start is missed".

```bat
schtasks /Run /TN "YouTube Playlist Sorter"
schtasks /Query /TN "YouTube Playlist Sorter" /V /FO LIST
schtasks /Delete /TN "YouTube Playlist Sorter" /F
```

Exit codes: 0 success, 1 error or invalid graph, 2 Google sign-in expired or revoked (run `auth`), 3 another run is
already in progress (real runs take a lock on `data/run.lock`; dry runs and `preview` do not), 4 network unavailable
(try again later; anything already filed stays recorded and queued filings are kept), 5 real runs are turned off on
this machine (`REAL_RUNS_DISABLED=true`, see below), 6 the run filed the newest `MAX_FILED_PER_RUN` videos and
skipped the rest because too many turned up at once.

Read the log with `Get-Content data\run.log -Tail 40` in PowerShell. If it says Google sign-in expired or was
revoked, run `auth` again.

## Running on a server

The web UI and the scheduled runs can live on a small Linux VM, so they work with the laptop off. A systemd service
serves the page on `127.0.0.1`, a systemd timer runs the sort (every 6 hours unless you change it), `tailscale serve`
publishes it as HTTPS on the tailnet (never Funnel), and the secrets are encrypted with `systemd-creds`. The kit is in `deploy/`
(`setup.sh` on the VM, `push.sh` from Git Bash on the laptop, and the unit files). Setup, the security model, checks
and how to revoke everything: [docs/REMOTE.md](docs/REMOTE.md).

Once the VM runs real sorts, the laptop must not: the two keep separate `state.db` files, so a laptop run would file
the same videos again. Delete the scheduled task and add `REAL_RUNS_DISABLED=true` to the laptop's `.env`, which makes
`run` without `--dry-run` (and Check now in a local UI) refuse with exit code 5.

## Tests

```bash
py -3.12 -m uv run pytest -q
```

No test uses the network, the real keychain or the real API. A fake YouTube client and synthetic RSS feeds stand in,
and `tests/test_e2e.py` runs the example graph through a dry run, a run, a repeat run and a simulated crash. The
topic filter is tested with scripted model answers; a test that tried to build a real Anthropic client would fail.

## Limitations

- An RSS feed lists only a channel's latest 15 videos. When a full feed has no video the tool has seen before, or the
  feed fails to load, it reads the channel's uploads playlist instead (1 unit), which covers a larger gap. A burst
  of uploads bigger than that gap between two runs can still be missed, so run the job at least daily.
- YouTube's feed server has outages the tool cannot prevent: in December 2026 it answered "503" for most feeds for
  about five hours on most evenings, Pacific time. A run then reads each affected channel through the API, so
  nothing is missed, at 1 unit per channel and run. A feed that fails is tried three times; once three channels of
  a run have failed, the rest get one try each, which keeps the run short. The run's output and the Activity page
  say how many feeds failed and why.
- Watch Later is not accessible through the API.
- Filters see only what YouTube returns for a video: title, description, tags, duration, category. Nothing reads the
  transcript or the picture, the topic filter included.
- One account, one machine. The state lives in `data/state.db`.

## Roadmap

- An LLM router node that sorts videos into several playlists by what they are about, with a Review playlist for
  low-confidence videos. The graph format already reserves `router.llm`. (The topic filter, `filter.llm`, exists.)

## License

Copyright (c) 2026 Frederick Wang. All rights reserved. See [LICENSE](LICENSE).
