"""Use synthetic values in a throwaway Git repository."""
import runpy
import subprocess
from pathlib import Path

import pytest

guard = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/check_privacy.py"))


@pytest.mark.parametrize("path", [
    "local/memory.json", "trace.log.old", ".env.production", "config.toml", "voice.WAV",
    "captures/frame.raw", "campplus-v1.bin", "cookies.json", "profile.sqlite-wal", "notes.db-shm",
    "repro_bundles/case.zip", "screen.webp", "trace.jsonl", "portal_restore_token",
])
def test_block_private_files(path):
    assert guard["private_file"](path.encode())


def test_public_examples():
    for name in (b"assets/icon.png", b".env.example", b"src/waypilot/config.py"):
        assert not guard["private_file"](name)
    assert not guard["classify"](b"you@example.com codex@localhost 123+user@users.noreply.github.com")


def test_private_intermediate_commit(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "user@example.org")

    def git(*args):
        subprocess.run(["git", *args], check=True, capture_output=True)

    git("init", "-q")
    git("commit", "--allow-empty", "-m", "base")
    private = Path("private.txt")
    private.write_text("/home/" + "sensitive-name")
    git("add", "private.txt")
    with monkeypatch.context() as m:
        m.setenv("GIT_AUTHOR_EMAIL", "sensitive-name@" + "invalid.test")
        git("commit", "-m", "https://claude.ai/" + "code/session_sensitive-name")
    git("rm", "private.txt")
    git("commit", "-m", "remove")
    assert guard["check"]("HEAD~2", "HEAD") == 1
    report = capsys.readouterr().out
    assert "sensitive-name" not in report
    for category in ("session link", "home directory", "email address"):
        assert category in report
    assert guard["check"]("HEAD~1", "HEAD") == 0
