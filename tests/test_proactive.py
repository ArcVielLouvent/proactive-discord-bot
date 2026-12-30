from bot.cogs.proactive import ConversationActivityTracker, ProactiveGuard


def test_scam_detection() -> None:
    guard = ProactiveGuard()
    assert guard.check_scam("Claim FREE Discord Nitro right now!") == "scam-nitro"
    assert guard.check_scam("Get free steam gift card here") == "scam-steam"
    assert guard.check_scam("Visit https://dlscord.gift/free") == "phish-domain"
    assert guard.check_scam("Hari ini kita belajar Docker bareng ya") is None


def test_flood_detection_sliding_window() -> None:
    guard = ProactiveGuard(flood_limit=3, flood_window_seconds=5.0)
    assert not guard.record_and_check_flood(1, 100, now=1.0)
    assert not guard.record_and_check_flood(1, 100, now=2.0)
    assert not guard.record_and_check_flood(1, 100, now=3.0)
    assert guard.record_and_check_flood(1, 100, now=4.0)
    # After window expires, user is no longer flagged
    assert not guard.record_and_check_flood(1, 100, now=12.0)


def test_question_and_filler_detection() -> None:
    guard = ProactiveGuard()
    assert guard.looks_like_question("Bagaimana cara menjalankan Lavalink di Docker?")
    assert guard.looks_like_question("Kenapa container ini sering restart ya")
    assert not guard.looks_like_question("ok")

    assert guard.is_filler_message("wkwkwkwk")
    assert guard.is_filler_message("p")
    assert guard.is_filler_message("ok")
    assert guard.is_filler_message("https://example.com")
    assert guard.is_filler_message("!play lagu")
    assert not guard.is_filler_message("eh kalian udah coba game barunya belum?")


def test_proactive_tracker_stays_silent_when_quiet_and_chimes_when_active() -> None:
    guard = ProactiveGuard()
    tracker = ConversationActivityTracker(
        default_cooldown_seconds=60,
        default_min_messages=3,
        default_active_window_seconds=300,
    )
    ch = 999

    # Quiet channel -> silent
    ok, reason = tracker.should_consider_chime_in(ch, "halo semua", guard=guard, now=100.0)
    assert not ok
    assert reason == "channel-quiet"

    # Single casual non-question message -> still waits (channel isn't lively yet)
    tracker.record_human_message(ch, 1, "Budi", "lagi gabut banget malam ini", now=101.0)
    ok, _ = tracker.should_consider_chime_in(ch, "lagi gabut banget malam ini", guard=guard, now=101.0)
    assert not ok

    # Second message -> still waiting in santuy mode (min 3)
    tracker.record_human_message(ch, 2, "Ani", "sama nih, bingung mau nonton anime apa", now=110.0)
    ok, _ = tracker.should_consider_chime_in(ch, "sama nih, bingung mau nonton anime apa", guard=guard, now=110.0)
    assert not ok

    # Third message -> active group discussion! Ready to chime in
    tracker.record_human_message(ch, 1, "Budi", "kayaknya Frieren atau Apothecary Diaries seru deh", now=120.0)
    ok, reason = tracker.should_consider_chime_in(
        ch, "kayaknya Frieren atau Apothecary Diaries seru deh", guard=guard, now=120.0
    )
    assert ok
    assert reason == "active-group-discussion"

    # Yume chimes in -> immediate message within cooldown is skipped
    tracker.mark_bot_spoke(ch, content="Dua-duanya bagus banget!", proactive=True, now=124.0)
    tracker.record_human_message(ch, 2, "Ani", "iya kan, Frieren bikin tenang", now=130.0)
    ok, reason = tracker.should_consider_chime_in(ch, "iya kan, Frieren bikin tenang", guard=guard, now=130.0)
    assert not ok
    assert reason == "followup-cooldown"

    # After 15s (inside follow-up window), Yume can naturally follow up once more
    tracker.record_human_message(ch, 1, "Budi", "ending lagunya juga enak banget didengerin", now=142.0)
    ok, reason = tracker.should_consider_chime_in(
        ch, "ending lagunya juga enak banget didengerin", guard=guard, now=142.0
    )
    assert ok
    assert reason == "conversation-followup"

    # After 2 consecutive proactive chimes, Yume steps back during normal cooldown
    tracker.mark_bot_spoke(ch, content="Setuju, Milet sama Yoasobi juara!", proactive=True, now=145.0)
    tracker.record_human_message(ch, 2, "Ani", "lanjut maraton malam ini gas", now=170.0)
    ok, reason = tracker.should_consider_chime_in(ch, "lanjut maraton malam ini gas", guard=guard, now=170.0)
    assert not ok
    assert reason == "cooldown-active"


def test_proactive_modes_aktif_and_senyap() -> None:
    guard = ProactiveGuard()
    tracker = ConversationActivityTracker()
    ch = 555

    tracker.record_human_message(ch, 1, "Budi", "eh menurut kalian mending pakai Docker atau Podman ya?", now=10.0)

    # Mode 'aktif' responds to open substantive questions immediately (without needing 3 msgs)
    ok, reason = tracker.should_consider_chime_in(
        ch, "eh menurut kalian mending pakai Docker atau Podman ya?", guard=guard, mode="aktif", now=10.0
    )
    assert ok
    assert reason == "open-question"

    # Mode 'senyap' always stays silent
    ok_silent, reason_silent = tracker.should_consider_chime_in(
        ch, "eh menurut kalian mending pakai Docker atau Podman ya?", guard=guard, mode="senyap", now=10.0
    )
    assert not ok_silent
    assert reason_silent == "mode-senyap"
