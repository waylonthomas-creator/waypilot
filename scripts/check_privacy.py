"""Check each new commit before publication. Never print matched material."""
import argparse
import re
import subprocess
from pathlib import PurePosixPath

EMAIL = re.compile(rb"[\w.+-]+@([a-z0-9-]+(?:\.[a-z0-9-]+)+)\b", re.I)
PUBLIC_DOMAINS = {b"users.noreply.github.com", b"example.com", b"example.org", b"example.net"}
PUBLIC_BOTS = {b"noreply@github.com", b"noreply@anthropic.com"}
HOME = re.compile(rb"(?:/(?:home|Users)/|[a-z]:[\\/]Users[\\/])[\w.-]+", re.I)
SESSION = re.compile(rb"claude\.ai/(?:code/session|chat/|project/)|^Claude-Session:", re.I | re.M)
PRIVATE_FILES = {
    ".env", "config.toml", "memory.json", "workflows.json", "cookies.json",
    "storage_state.json", "portal_restore_token", "bar_position.json",
}
PRIVATE_DIRS = {"repro_bundles", "recordings", "replays", "captures", "browser-profile"}
PRIVATE_EXT = {
    ".db", ".jsonl", ".log", ".wav", ".flac", ".ogg", ".m4a", ".mp3", ".pcm",
    ".webm", ".mp4", ".mkv", ".key", ".pem", ".p12", ".pfx",
}


def classify(data: bytes) -> set[str]:
    issues = set()
    for match in EMAIL.finditer(data.lower()):
        if match[1] not in PUBLIC_DOMAINS and match[0] not in PUBLIC_BOTS:
            issues.add("email address")
    if HOME.search(data):
        issues.add("home directory")
    if SESSION.search(data):
        issues.add("session link")
    return issues


def private_file(raw: bytes) -> bool:
    path = PurePosixPath(raw.decode(errors="replace").lower())
    name = path.name
    return (
        name in PRIVATE_FILES or bool(PRIVATE_DIRS.intersection(path.parts))
        or path.suffix in PRIVATE_EXT or ".log." in name or ".sqlite" in name or ".db-" in name
        or (name.startswith(".env.") and name != ".env.example")
        or (name.startswith("campplus-") and name.endswith(".bin"))
        or (path.suffix in {".png", ".jpg", ".jpeg", ".gif", ".webp"} and path.parts[0] != "assets")
    )


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], stderr=subprocess.DEVNULL)


def check(base: str, head: str) -> int:
    # Include intermediate commits even when a later commit removes a private file.
    commits = git("rev-list", "--end-of-options", f"{base}..{head}").splitlines()
    seen = set()
    errors = 0
    for raw in commits:
        commit = raw.decode()
        issues = classify(git("show", "-s", "--format=%ae%n%ce%n%B", commit))
        for entry in git("ls-tree", "-rz", commit).split(b"\0"):
            if not entry:
                continue
            info, path = entry.split(b"\t", 1)
            issues.update(classify(path))
            if private_file(path):
                issues.add("private file")
            _, kind, oid = info.split()
            if kind != b"blob" or oid in seen:
                continue
            seen.add(oid)
            blob = git("cat-file", "blob", oid.decode())
            if b"\0" not in blob:
                issues.update(classify(blob))
        if issues:
            print(f"Privacy check failed in {commit[:12]} ({', '.join(sorted(issues))})")
            errors += 1
    print(f"Checked {len(commits)} commits, {errors} failed.")
    return int(bool(errors))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base")
    parser.add_argument("head", nargs="?", default="HEAD")
    args = parser.parse_args()
    try:
        raise SystemExit(check(args.base, args.head))
    except subprocess.CalledProcessError:
        raise SystemExit("Privacy check could not read the complete Git range.")
