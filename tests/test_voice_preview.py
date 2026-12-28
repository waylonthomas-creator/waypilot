"""Preview interprets complete commands only. No transcript history, model, or desktop."""
import pytest

from waypilot.voice_asr import Transcript
from waypilot.voice_preview import Preview, accepted_words


@pytest.mark.parametrize("phrase", [
    'He told me to open Chrome', 'The TV said "open Chrome"', "open Chrome?",
    '“Open Chrome”', 'Could you tell me how to open Chrome?', "I meant to open Chrome yesterday.",
    "Don't open Chrome", "not volume 30", "Open Chrome and delete it", "I said no, open Chrome",
    "we need to wait, open Chrome", "volume 95 on the news", "what if I say volume 60",
    "Volume 30, actually don't", "Volume 30, actually 500", "no, I meant Firefox",
    "Never mind the volume", "yes", "the other one", "Open an unknown application",
])
def test_chatter_and_unsupported_commands_are_ignored(phrase):
    preview = Preview()
    assert not preview.describe(phrase, 0)
    assert preview.last is None


@pytest.mark.parametrize("first,second,want", [
    ("Volume thirty", "No, I meant forty.", "Volume 40%"),
    ("Brightness 50%", "Actually make that 20 percent.", "Brightness 20%"),
    ("Set volume to 40", "set it to 70", "Volume 70%"),
    ("Turn the volume up", "down by ten", "Volume -10 points"),
    ("Brightness up", "A bit dimmer", "Brightness -5 points"),
    ("Volume 40", "Same for brightness", "Brightness 40%"),
    ("Volume 40", "A little louder", "Volume +5 points"),
    ("Open Chrome", "Firefox instead", "Open Firefox"),
    ("Switch to Chrome", "No, I meant console.", "Switch to Konsole"),
    ("Open Dolphin", "Same again", "Open Dolphin"),
])
def test_followup_pairs(first, second, want):
    preview = Preview()
    assert preview.describe(first, 0)
    assert preview.describe(second, 1) == want


@pytest.mark.parametrize("text,want", [
    ("Set volume to sixty, actually thirty.", "Volume 30%"),
    ("Volume 60. No, I meant 30.", "Volume 30%"),
    ("Open Chrome, no, Firefox.", "Open Firefox"),
    ("Switch to Firefox — actually, Konsole.", "Switch to Konsole"),
    ("Volume 30, wait, cancel that.", "Cancelled"),
])
def test_only_the_final_intent_is_previewed(text, want):
    assert Preview().describe(text, 0) == want


def test_chatter_neither_steals_nor_renews_context():
    preview = Preview()
    assert preview.describe("Volume 40", 0)
    for text in ("we said brightness 60", "yes", "a bit brighter"):
        assert not preview.describe(text, 7)
    assert preview.until == 8
    assert not preview.describe("higher", 8)
    assert preview.last is None


@pytest.mark.parametrize("word", ["stop", "never mind", "cancel that", "scratch that"])
def test_cancel_forgets_subject_and_accepts_fresh_commands(word):
    preview = Preview()
    preview.describe("volume 60", 0)
    assert preview.describe(word, 1) == "Cancelled"
    assert not preview.describe("make that 30", 2)
    assert preview.describe("open Dolphin", 3) == "Open Dolphin"


@pytest.mark.parametrize("bad", [{"problem":"bad audio"}, {"confidence": -0.6}, {"clipped":0.03}])
def test_reject_uncertain_audio_before_preview(bad):
    assert not accepted_words(Transcript(text="open chrome", **bad))
