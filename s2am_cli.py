#!/usr/bin/env python3
"""Interactive end-to-end CLI for Spotify -> Apple Music playlist conversion.

Wraps convertsongs.py with:
  - fuzzy playlist name matching against a folder of Exportify CSVs
  - guided, validated capture of Apple Music credentials
  - a live per-track progress bar, or a detachable background run with a
    `status` command that reports real progress instantly (no waiting on
    buffered stdout)

Usage:
    python3 s2am_cli.py run              interactive end-to-end flow
    python3 s2am_cli.py status           check a detached background run
    python3 s2am_cli.py auth --force     redo credential capture
"""
import argparse
import difflib
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent
STAGE_DIR = REPO_DIR / "staged_playlists"
PROGRESS_FILE = REPO_DIR / ".s2am_progress.jsonl"
STATE_FILE = REPO_DIR / ".s2am_state.json"
PIDFILE = REPO_DIR / ".s2am.pid"
RUNLOG = REPO_DIR / ".s2am_run.log"

DAT_FILES = {
    "token": REPO_DIR / "token.dat",
    "media_user_token": REPO_DIR / "media_user_token.dat",
    "cookies": REPO_DIR / "cookies.dat",
    "country_code": REPO_DIR / "country_code.dat",
}


# ---------- fuzzy playlist matching ----------

def normalize(name):
    name = os.path.splitext(name)[0]
    return re.sub(r"[^a-z0-9]", "", name.lower())


def find_csvs(playlists_dir):
    return sorted(f for f in os.listdir(playlists_dir) if f.lower().endswith(".csv"))


def fuzzy_match(wanted_names, available_files):
    """Match each requested playlist name against the available CSV filenames."""
    norm_map = {}
    for f in available_files:
        norm_map.setdefault(normalize(f), f)

    matches = {}
    unmatched = []
    for raw_name in wanted_names:
        name = raw_name.strip()
        if not name:
            continue
        key = normalize(name)
        if key in norm_map:
            matches[name] = norm_map[key]
            continue
        close = difflib.get_close_matches(key, norm_map.keys(), n=1, cutoff=0.45)
        if close:
            matches[name] = norm_map[close[0]]
        else:
            unmatched.append(name)
    return matches, unmatched


# ---------- credential capture & validation ----------

def validate_token(raw):
    raw = raw.strip()
    if not raw.lower().startswith("bearer "):
        raw = "Bearer " + raw
    jwt_part = raw.split(" ", 1)[1]
    segments = jwt_part.split(".")
    ok = len(segments) == 3 and jwt_part.startswith("eyJ")
    return raw, ok


def validate_media_user_token(raw):
    raw = raw.strip()
    ok = raw.startswith("0.") and len(raw) > 50
    return raw, ok


def validate_country_code(raw):
    raw = raw.strip().upper()
    ok = bool(re.fullmatch(r"[A-Z]{2}", raw))
    return raw, ok


def prompt_until_valid(prompt, validator, allow_override=True):
    while True:
        raw = input(prompt).strip()
        value, ok = validator(raw)
        if ok:
            return value
        print("  ✗ That doesn't look right.")
        if allow_override:
            choice = input("    Save it anyway? [y/N] ").strip().lower()
            if choice == "y":
                return value
        print("    Let's try again.\n")


def guided_auth_setup(force=False):
    missing = force or any(not p.exists() for p in DAT_FILES.values())
    if not missing:
        print("Credentials already saved (token.dat, media_user_token.dat, cookies.dat, "
              "country_code.dat). Use `auth --force` to redo them.\n")
        return

    print("\n=== Apple Music credential setup ===")
    print("1. Open https://music.apple.com in your browser, open DevTools")
    print("   (Cmd+Opt+I on Mac) -> Network tab.")
    print("2. Log out and log back in, with DevTools recording, so the auth")
    print("   request actually fires.")
    print("3. Find the GET request to buy.music.apple.com/account/web/info")
    print("   (there are usually two -- use the second).")
    print("4. Open its Request Headers.\n")

    if force or not DAT_FILES["token"].exists():
        value = prompt_until_valid(
            "Paste the 'authorization' request header value "
            "(with or without 'Bearer '):\n> ",
            validate_token,
        )
        DAT_FILES["token"].write_text(value)
        print("  ✓ Saved to token.dat\n")

    if force or not DAT_FILES["media_user_token"].exists():
        value = prompt_until_valid(
            "Paste the 'media-user-token' request header value:\n> ",
            validate_media_user_token,
        )
        DAT_FILES["media_user_token"].write_text(value)
        print("  ✓ Saved to media_user_token.dat\n")

    if force or not DAT_FILES["cookies"].exists():
        raw = input("Paste the full 'cookie' request header value:\n> ").strip()
        DAT_FILES["cookies"].write_text(raw)
        print("  ✓ Saved to cookies.dat\n")

    if force or not DAT_FILES["country_code"].exists():
        value = prompt_until_valid(
            "Apple Music storefront country code (e.g. US, UK, IN):\n> ",
            validate_country_code,
        )
        DAT_FILES["country_code"].write_text(value)
        print(f"  ✓ Saved '{value}' to country_code.dat\n")


def load_credentials():
    return tuple(
        DAT_FILES[k].read_text().strip() if DAT_FILES[k].exists() else None
        for k in ("token", "media_user_token", "cookies", "country_code")
    )


# ---------- staging ----------

def stage_playlists(matches, playlists_dir):
    import shutil

    if STAGE_DIR.exists():
        shutil.rmtree(STAGE_DIR)
    STAGE_DIR.mkdir(parents=True)
    staged = []
    for wanted_name, csv_name in matches.items():
        src = Path(playlists_dir) / csv_name
        dst = STAGE_DIR / csv_name
        shutil.copy(src, dst)
        staged.append(dst)
    return staged


# ---------- running the conversion ----------

def run_conversion(staged_files, live=True):
    """Run every staged CSV through convertsongs. Returns a list of stats dicts."""
    sys.path.insert(0, str(REPO_DIR))
    import convertsongs as core

    token, media_user_token, cookies, country_code = load_credentials()
    core.configure(token, media_user_token, cookies, country_code)

    results = []
    bar = None
    if live:
        try:
            from tqdm import tqdm
        except ImportError:
            tqdm = None
    else:
        tqdm = None

    for path in staged_files:
        playlist_label = path.stem.replace("_", " ")
        print(f"\n=== {playlist_label} ===")
        if live and tqdm:
            bar = tqdm(total=None, desc=playlist_label, unit="song")

            def on_progress(info, _bar=bar):
                _bar.total = info["total"]
                _bar.n = info["index"]
                _bar.set_postfix(ok=info["converted"], miss=info["failed"])
                _bar.refresh()
        else:
            def on_progress(info):
                write_state(info)

        try:
            stats = core.create_playlist_and_add_song(str(path), on_progress=on_progress)
        except SystemExit:
            stats = {
                "playlist_name": playlist_label,
                "songs": 0,
                "converted": 0,
                "failed": 0,
                "percentage": 0,
                "error": "aborted (auth error -- check credentials with `auth --force`)",
            }
        except Exception as e:
            stats = {
                "playlist_name": playlist_label,
                "songs": 0,
                "converted": 0,
                "failed": 0,
                "percentage": 0,
                "error": str(e),
            }
        if bar:
            bar.close()
            bar = None
        if stats:
            results.append(stats)
            append_progress(stats)
    return results


def write_state(info):
    STATE_FILE.write_text(json.dumps(info))


def append_progress(stats):
    with open(PROGRESS_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(stats) + "\n")


def print_summary(results):
    print("\n" + "=" * 60)
    print(f"{'Playlist':<28}{'Songs':>7}{'OK':>7}{'Fail':>7}{'%':>6}")
    print("-" * 60)
    total_songs = total_converted = total_failed = 0
    for r in results:
        if r.get("error"):
            print(f"{r['playlist_name']:<28}  ERROR: {r['error']}")
            continue
        print(
            f"{r['playlist_name']:<28}{r['songs']:>7}{r['converted']:>7}"
            f"{r['failed']:>7}{r['percentage']:>5}%"
        )
        total_songs += r["songs"]
        total_converted += r["converted"]
        total_failed += r["failed"]
    print("-" * 60)
    overall = round(total_converted / total_songs * 100) if total_songs else 0
    print(f"{'TOTAL':<28}{total_songs:>7}{total_converted:>7}{total_failed:>7}{overall:>5}%")
    print("=" * 60)


# ---------- background worker ----------

def run_background(staged_files):
    PROGRESS_FILE.unlink(missing_ok=True)
    STATE_FILE.unlink(missing_ok=True)
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    log = open(RUNLOG, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(REPO_DIR / "s2am_cli.py"), "_worker"]
        + [str(p) for p in staged_files],
        cwd=str(REPO_DIR),
        stdout=log,
        stderr=subprocess.STDOUT,
        env=env,
        start_new_session=True,
    )
    PIDFILE.write_text(str(proc.pid))
    print(f"\nStarted in background (PID {proc.pid}).")
    print(f"Log: {RUNLOG}")
    print("Check progress any time with:  python3 s2am_cli.py status\n")


def cmd_worker(args):
    staged_files = [Path(p) for p in args.files]
    results = run_conversion(staged_files, live=False)
    print_summary(results)
    PIDFILE.unlink(missing_ok=True)


def cmd_status(args):
    pid = int(PIDFILE.read_text()) if PIDFILE.exists() else None
    alive = False
    if pid:
        try:
            os.kill(pid, 0)
            alive = True
        except OSError:
            alive = False

    print(f"Background job: {'RUNNING (PID ' + str(pid) + ')' if alive else 'not running'}")

    if STATE_FILE.exists():
        try:
            info = json.loads(STATE_FILE.read_text())
            print(
                f"Currently on: {info['playlist_name']} "
                f"[{info['index']}/{info['total']}] "
                f"'{info['title']}' -> {info['status']} "
                f"(ok={info['converted']} miss={info['failed']})"
            )
        except (json.JSONDecodeError, KeyError):
            pass

    if PROGRESS_FILE.exists():
        results = []
        for line in PROGRESS_FILE.read_text().splitlines():
            line = line.strip()
            if line:
                results.append(json.loads(line))
        if results:
            print_summary(results)
    else:
        print("No completed playlists yet.")


# ---------- main interactive flow ----------

def cmd_run(args):
    playlists_dir = args.playlists_dir or input(
        "Path to the folder of exported Spotify CSVs:\n> "
    ).strip()
    playlists_dir = os.path.expanduser(playlists_dir)
    available = find_csvs(playlists_dir)
    if not available:
        print(f"No .csv files found in {playlists_dir}")
        return

    names_raw = args.playlists or input(
        "\nWhich playlists to import? (comma-separated, approximate names OK)\n> "
    )
    wanted = [n.strip() for n in names_raw.split(",") if n.strip()]

    matches, unmatched = fuzzy_match(wanted, available)

    print("\nMatched:")
    for wanted_name, csv_name in matches.items():
        marker = "" if normalize(wanted_name) == normalize(csv_name) else "  (fuzzy)"
        print(f"  {wanted_name:<24} -> {csv_name}{marker}")
    if unmatched:
        print("\nNo match found for:")
        for n in unmatched:
            print(f"  {n}")

    if not matches:
        print("\nNothing matched -- aborting.")
        return

    confirm = input(f"\nProceed with these {len(matches)} playlists? [Y/n] ").strip().lower()
    if confirm == "n":
        print("Aborted.")
        return

    guided_auth_setup(force=False)

    staged = stage_playlists(matches, playlists_dir)

    mode = input(
        "\nRun now in foreground with a live progress bar, or detach to the "
        "background? [f/b] "
    ).strip().lower()

    if mode == "b":
        run_background(staged)
    else:
        results = run_conversion(staged, live=True)
        print_summary(results)


def cmd_auth(args):
    guided_auth_setup(force=args.force)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command")

    p_run = sub.add_parser("run", help="interactive end-to-end conversion")
    p_run.add_argument("--playlists-dir", help="folder of exported Spotify CSVs")
    p_run.add_argument("--playlists", help="comma-separated playlist names")
    p_run.set_defaults(func=cmd_run)

    p_status = sub.add_parser("status", help="check a detached background run")
    p_status.set_defaults(func=cmd_status)

    p_auth = sub.add_parser("auth", help="(re)capture Apple Music credentials")
    p_auth.add_argument("--force", action="store_true", help="overwrite existing .dat files")
    p_auth.set_defaults(func=cmd_auth)

    p_worker = sub.add_parser("_worker", help=argparse.SUPPRESS)
    p_worker.add_argument("files", nargs="+")
    p_worker.set_defaults(func=cmd_worker)

    args = parser.parse_args()
    if not args.command:
        args = parser.parse_args(["run"])
    args.func(args)


if __name__ == "__main__":
    main()
