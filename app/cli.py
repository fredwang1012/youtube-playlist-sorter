"""Command line entry: python -m app.cli <auth|whoami|playlists|channels|run|preview|serve|snapshots|restore|llm-key>."""
import argparse
import getpass
import sys
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

import httplib2
from google.auth.exceptions import TransportError

from app import auth, jobs, llm, preview, secretstore, snapshots
from app import run as runner
from app.config import settings
from app.graph import GraphError, NotImplementedInThisVersion, load_graph
from app.lock import AlreadyRunning, run_lock
from app.state import State
from app.youtube import QuotaMeter, RealYouTube, YouTubeError


TIMER_LOCK_WAIT = 120.0  # seconds a real run waits for the run lock before exiting 3


def _client() -> tuple[RealYouTube, QuotaMeter]:
    return jobs.real_client()


def _classifier() -> llm.Classifier | None:
    return llm.real_classifier()


@contextmanager
def _charged_client(now: datetime) -> Iterator[tuple[RealYouTube, QuotaMeter]]:
    """A client for a dry run or preview, which work on a throwaway state: its units, also those of a failed call,
    are added to today's quota log. Nothing else reaches the real state."""
    yt, meter = _client()
    try:
        yield yt, meter
    finally:
        if meter.total:
            with closing(State()) as state:
                state.add_quota(runner.quota_day(now), meter.total)


def cmd_auth(_: argparse.Namespace) -> int:
    auth.run_auth()
    print("Signed in. Refresh token stored in the system keychain.")
    return 0


def cmd_whoami(_: argparse.Namespace) -> int:
    yt, meter = _client()
    ch = yt.my_channel()
    print(f"{ch['snippet']['title']} ({ch['id']})")
    print(f"Quota used: {meter.total} units")
    return 0


def cmd_playlists(_: argparse.Namespace) -> int:
    yt, _meter = _client()
    for p in yt.my_playlists():
        print(f"{p['id']}  {p['snippet']['title']}")
    return 0


def cmd_channels(_: argparse.Namespace) -> int:
    yt, _meter = _client()
    for s in yt.subscriptions():
        print(f"{s['snippet']['resourceId']['channelId']}  {s['snippet']['title']}")
    return 0


def _graph(path: str):
    try:
        return load_graph(path)
    except GraphError as err:
        print("Graph is invalid:", *(f"  {e}" for e in err.errors), sep="\n", file=sys.stderr)
        return None
    except OSError as err:
        print(f"Error: cannot read graph file {path}: {err.strerror or type(err).__name__}", file=sys.stderr)
        return None


def cmd_run(args: argparse.Namespace) -> int:
    if not args.dry_run:
        if settings.real_runs_disabled:
            print(f"Error: {jobs.REAL_RUNS_DISABLED}", file=sys.stderr)
            return 5
        if not Path(args.graph).exists():
            print(jobs.NO_RULES)  # the timer on a fresh server, before any rules are saved
            return 0
    graph = _graph(args.graph)
    if graph is None:
        return 1
    if args.dry_run:
        return _dry_run(graph, args)
    # the timer runs this command; "Check now" in the UI goes through the same jobs.run_now.
    # A scheduled run waits out a brief overlap instead of being dropped until the next tick.
    outcome = jobs.run_now(
        "timer", graph=graph, make_client=_client, backfill=args.backfill, wait=TIMER_LOCK_WAIT,
        make_classifier=_classifier,
    )
    if outcome.status == "already_running":
        print("Another run is in progress; exiting.", file=sys.stderr)
        return 3
    if outcome.status == "error":
        raise outcome.error  # main() maps it to the usual message and exit code
    if outcome.report is None:  # the graph file went away after it was read above
        print(outcome.message)
        return 0
    print(runner.render(outcome.report))
    if outcome.report.config_errors:
        return 1
    return 6 if outcome.report.flood_skipped else 0  # the limit skipped videos: a failed run, so the alert goes out


def _dry_run(graph, args: argparse.Namespace) -> int:
    now = datetime.now(timezone.utc)
    # the topic filter's answers and call count go to the real state, so the real run does not pay for them again
    with _charged_client(now) as (yt, meter), closing(State.throwaway_copy()) as state, closing(State()) as real:
        report = runner.run(
            graph, yt, state, meter, now, settings.daily_quota_budget,
            allow_any_playlist=settings.allow_any_playlist, dry_run=True, backfill=args.backfill, fetch=runner.fetch_url,
            max_filed=settings.max_filed_per_run, judge=llm.make_judge(settings, real, runner.quota_day(now), now, _classifier),
        )
    print(runner.render(report))
    return 1 if report.config_errors else 0


def cmd_preview(args: argparse.Namespace) -> int:
    graph = _graph(args.graph)
    if graph is None:
        return 1
    if args.node not in graph.nodes:
        print(f"Error: node {args.node!r} is not in the graph", file=sys.stderr)
        return 1
    now = datetime.now(timezone.utc)
    with _charged_client(now) as (yt, meter), closing(State.throwaway_copy()) as state, closing(State()) as real:
        judge = llm.make_judge(
            settings, real, runner.quota_day(now), now, _classifier, settings.llm_preview_call_cap
        )
        result = preview.preview(
            graph, yt, state, now, runner.fetch_url, args.backfill, max_filed=settings.max_filed_per_run, judge=judge
        )
    print(preview.render_node(result, args.node))
    print(f"Read-only. This preview used {meter.total} quota units (RSS is free), counted in today's total.")
    if judge.calls:
        print(f"It asked the model about {judge.calls} video(s); the answers are saved for the next run.")
    return 0


def cmd_llm_key(_: argparse.Namespace) -> int:
    """Save the Anthropic API key the topic filter uses, in the system keychain. Read hidden, or from a pipe."""
    value = getpass.getpass("Paste the Anthropic API key (input hidden), then press Enter: ") if sys.stdin.isatty() \
        else sys.stdin.readline()
    value = value.strip()
    if not value:
        print("Error: empty input; nothing saved.", file=sys.stderr)
        return 1
    try:
        secretstore.set(llm.SECRET_NAME, value)
    except secretstore.SecretStoreError as err:  # on the server the key is added with deploy/setup.sh llm-key
        print(f"Error: {err}", file=sys.stderr)
        return 1
    print("Saved the Anthropic API key in the system keychain. The topic filter can use it now.")
    return 0


def cmd_serve(_: argparse.Namespace) -> int:
    # imported here so the other commands do not load the web stack
    import uvicorn

    from app.web.server import create_app

    # loopback only: tailscale serve publishes it to the tailnet. No access log: callback URLs carry sign-in codes.
    uvicorn.run(create_app(settings), host="127.0.0.1", port=settings.bind_port, access_log=False)
    return 0


def _item_line(item: snapshots.Item) -> str:
    return f"  {item.video_id}  added {item.added_at[:10]}  {item.channel}: {item.title}"


def cmd_snapshots(args: argparse.Namespace) -> int:
    """List the saved snapshots, or print one with --snapshot ID. Reads the state database only."""
    state = State()
    try:
        if args.snapshot is not None:
            snap = snapshots.load(state, args.snapshot)
            print(f"Snapshot {snap.id} of {snap.playlist_id}, taken {snap.taken_at} ({snap.reason}), "
                  f"{len(snap.items)} items:")
            print(*map(_item_line, snap.items), sep="\n")
            return 0
        rows = state.snapshots()
    finally:
        state.close()
    if not rows:
        print("No snapshots yet. One is saved each time the sorter is about to change a playlist.")
    for r in rows:
        print(f"{r['id']:>4}  {r['taken_at']}  {r['playlist_id']}  {r['count']} items  before a {r['reason']}")
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    """Make a playlist match a snapshot again; a dry run unless --apply."""
    now = datetime.now(timezone.utc)
    state = State()
    try:
        with run_lock(settings.data_dir / "run.lock"):  # never while a run is filing
            yt, _meter = _client()
            result = snapshots.restore(yt, state, now, args.snapshot, args.apply, settings.tick_quota_ceiling)
    except AlreadyRunning:
        print("A run is in progress; try again in a minute.", file=sys.stderr)
        return 3
    finally:
        state.close()
    snap = result.snapshot
    print(f"Snapshot {snap.id} of {snap.playlist_id}, taken {snap.taken_at}: {len(snap.items)} items.")
    print(f"Added since then, to remove ({len(result.remove)}):")
    print(*map(_item_line, result.remove), sep="\n")
    print(f"Removed since then, to add back ({len(result.add)}):")
    print(*map(_item_line, result.add), sep="\n")
    if not args.apply:
        print("Nothing was changed. Run again with --apply to do it (50 quota units per video).")
        return 0
    print(f"Removed {result.removed}, added {result.added}.")
    for err in result.errors:
        print(f"  {err}")
    if result.stopped:
        print(f"Stopped early: {result.stopped}")
        return 1
    return 0


COMMANDS = {
    "auth": cmd_auth, "whoami": cmd_whoami, "playlists": cmd_playlists, "channels": cmd_channels,
    "run": cmd_run, "preview": cmd_preview, "serve": cmd_serve, "snapshots": cmd_snapshots, "restore": cmd_restore,
    "llm-key": cmd_llm_key,
}
AUTH_EXPIRED = (
    "Google sign-in expired or was revoked - run: py -3.12 -m uv run python -m app.cli auth "
    "(an app left in Testing mode expires every 7 days)"
)


def _safe_console() -> None:
    # titles carry emoji; pipes and redirected logs (data\run.log) get UTF-8, an interactive console is unaffected
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    _safe_console()
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("--graph", help="graph file (run, preview)")
    parser.add_argument("--dry-run", action="store_true", help="run: read-only preview, writes nothing")
    parser.add_argument("--node", help="preview: node id to test")
    parser.add_argument("--backfill", type=int, default=None, 
                        help="run: newest videos to file from a channel on its first run (default 0); "
                        "preview: newest videos to test per channel (default 10, at most 15)")
    parser.add_argument("--snapshot", type=int, help="snapshots: print this one; restore: the snapshot to go back to")
    parser.add_argument("--apply", action="store_true", help="restore: really change the playlist")
    args = parser.parse_args(argv)
    if args.command == "restore" and args.snapshot is None:
        parser.error("--snapshot is required")
    if args.command in ("run", "preview") and not args.graph:
        parser.error("--graph is required")
    if args.command == "preview" and not args.node:
        parser.error("--node is required")
    if args.backfill is None:
        args.backfill = preview.PER_CHANNEL if args.command == "preview" else 0
    try:
        return COMMANDS[args.command](args)
    except auth.AuthExpiredError:
        print(AUTH_EXPIRED, file=sys.stderr)
        return 2
    except NotImplementedInThisVersion as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1
    except (auth.AuthError, YouTubeError, snapshots.SnapshotError) as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1
    except (TransportError, httplib2.ServerNotFoundError, OSError):  # OSError covers timeouts and resets
        print("Error: network unavailable, try again later.", file=sys.stderr)
        return 4


if __name__ == "__main__":
    sys.exit(main())
