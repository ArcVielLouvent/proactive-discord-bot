from bot.cogs.proactive import ProactiveGuard


def test_scam_detection() -> None:
    guard = ProactiveGuard()
    assert guard.check_scam("Claim FREE Discord Nitro right now!") == "scam-nitro"
    assert guard.check_scam("Visit https://dlscord-gift.com/free") == "phish-domain"
    assert guard.check_scam("Free Steam gift card for everyone") == "scam-steam"
    assert guard.check_scam("Halo semua, ada yang main malam ini?") is None


def test_flood_detection_window() -> None:
    guard = ProactiveGuard(flood_limit=3, flood_window_seconds=5.0)
    assert not guard.record_and_check_flood(1, 10, now=100.0)
    assert not guard.record_and_check_flood(1, 10, now=101.0)
    assert not guard.record_and_check_flood(1, 10, now=102.0)
    assert guard.record_and_check_flood(1, 10, now=103.0)
    # After window expires, normal rate is allowed again
    assert not guard.record_and_check_flood(1, 10, now=110.0)


def test_looks_like_question() -> None:
    guard = ProactiveGuard()
    assert guard.looks_like_question("Gimana cara deploy Lavalink v4 di Docker?")
    assert guard.looks_like_question("Bagaimana cara mengatasi error 403 di GitHub API")
    assert not guard.looks_like_question("apa?")
    assert not guard.looks_like_question("Oke mantap terima kasih ya!")
