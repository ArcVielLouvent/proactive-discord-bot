from bot.cogs.proactive import ProactiveDiscussionTracker, ProactiveGuard


def test_scam_detection() -> None:
    guard = ProactiveGuard()
    assert guard.check_scam("Claim FREE Discord Nitro now at http://disc0rd-gift.ru") is not None
    assert guard.check_scam("Free Steam gift card $50") is not None
    assert guard.check_scam("Halo guys, ada yang main malam ini?") is None


def test_flood_detection_window() -> None:
    guard = ProactiveGuard(flood_limit=3, flood_window_seconds=5.0)
    assert not guard.record_and_check_flood(1, 100, now=1.0)
    assert not guard.record_and_check_flood(1, 100, now=2.0)
    assert not guard.record_and_check_flood(1, 100, now=3.0)
    assert guard.record_and_check_flood(1, 100, now=4.0)
    # After window passes, user is no longer flagged
    assert not guard.record_and_check_flood(1, 100, now=12.0)


def test_looks_like_question() -> None:
    guard = ProactiveGuard()
    assert guard.looks_like_question("Gimana cara deploy Docker di GCP e2-micro?")
    assert guard.looks_like_question("Bagaimana cara mengatasi error 403 di Nginx")
    assert not guard.looks_like_question("wkwk")


def test_proactive_tracker_stays_silent_on_quiet_and_filler() -> None:
    tracker = ProactiveDiscussionTracker(cooldown_seconds=45, min_messages=3)

    # Empty/quiet channel never triggers
    ok, reason = tracker.should_evaluate(10, latest_content="halo", now=100.0)
    assert not ok
    assert reason == "channel_quiet"

    # Single filler message does not trigger
    tracker.record_message(10, author_name="Armand", author_id=1, content="wkwk", now=100.0)
    ok, reason = tracker.should_evaluate(10, latest_content="wkwk", now=100.0)
    assert not ok

    # Commands do not trigger proactive chat
    tracker.record_message(10, author_name="Armand", author_id=1, content="!play lagu", now=101.0)
    ok, reason = tracker.should_evaluate(10, latest_content="!play lagu", now=101.0)
    assert not ok
    assert reason == "command_or_empty"


def test_proactive_tracker_joins_active_group_discussion_and_respects_cooldown() -> None:
    tracker = ProactiveDiscussionTracker(cooldown_seconds=45, min_messages=3, followup_cooldown_seconds=10)

    # Two different humans chatting actively
    tracker.record_message(20, author_name="Armand", author_id=1, content="Lagi nyobain Astro buat web baru", now=100.0)
    tracker.record_message(20, author_name="Budi", author_id=2, content="Enak banget sih dibanding CRA lama", now=110.0)
    ok, reason = tracker.should_evaluate(20, latest_content="Enak banget sih dibanding CRA lama", now=110.0)
    assert ok
    assert reason == "multi_user_discussion"

    # Bot chimes in -> immediately quiet if no new human replies
    tracker.record_bot_message(20, bot_name="Yume", content="Astro emang kenceng banget buat konten statis!", now=115.0)
    ok, reason = tracker.should_evaluate(20, latest_content="Astro emang kenceng banget buat konten statis!", now=120.0)
    assert not ok
    assert reason == "channel_quiet"

    # Human replies 12 seconds later -> active follow-up works without tag
    tracker.record_message(20, author_name="Armand", author_id=1, content="Iya, tapi SSR-nya ribet gak?", now=127.0)
    ok, reason = tracker.should_evaluate(20, latest_content="Iya, tapi SSR-nya ribet gak?", now=127.0)
    assert ok
    assert reason == "active_followup"


def test_proactive_tracker_discussion_opener_and_channel_mute() -> None:
    tracker = ProactiveDiscussionTracker(cooldown_seconds=45, min_messages=3)

    msg = "Eh menurut kalian mending pakai PostgreSQL atau Supabase buat proyek micro-SaaS?"
    tracker.record_message(30, author_name="Armand", author_id=1, content=msg, now=200.0)
    ok, reason = tracker.should_evaluate(30, latest_content=msg, now=200.0)
    assert ok
    assert reason == "discussion_opener"

    # Muting channel silences Yume completely
    assert tracker.set_channel_mode(30, "mute") == "muted"
    ok, reason = tracker.should_evaluate(30, latest_content=msg, now=250.0)
    assert not ok
    assert reason == "channel_muted"
