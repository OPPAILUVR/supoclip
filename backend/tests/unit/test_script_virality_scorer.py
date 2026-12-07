from src.utils.script_virality_scorer import score_clip_script


def test_winner_topic_agnostic_scores_high():
    res = score_clip_script(
        transcript=(
            "Wait, did you actually see what they just announced? "
            "Everyone thought this was going to be fine, but it turns out "
            "the entire system is broken and nobody wants to admit it. "
            "You can't just lie to people every single time and expect nothing to happen, what the hell!"
        ),
        duration_seconds=20.0,
        title="This Actually Explains Everything..",
        description=(
            "Asmongold breaks down the latest controversy live on stream and explains why "
            "the response backfired.\n\nWatch: https://www.twitch.tv/zackrawrr\n#Asmongold #Shorts"
        ),
        sensory_passed=True,
    )
    assert res["score"] >= 80
    assert res["tier"] == "approve"
    assert res["contrast_hits"] >= 1
    assert not res["filler_start"]


def test_loser_filler_chat_derailment_scores_hold():
    res = score_clip_script(
        transcript="So people, I mean, again, like look at chat saying random things. Yeah.",
        duration_seconds=40.0,
        title="zackrawrr: chat moment #shorts",
        description="short",
        sensory_passed=False,
    )
    assert res["score"] < 65
    assert res["tier"] == "hold"
    assert res["filler_start"] is True
