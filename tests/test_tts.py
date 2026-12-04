from englishbot.tts import TTSVoice, voice_display_name


def test_kokoro_voice_ids_get_person_names_and_accent():
    assert voice_display_name("bm_george") == "George"
    assert voice_display_name("af_heart") == "Hannah"
    assert TTSVoice("af_bella", "American English Bella (female)").button_label == "Bella - Female, US"
    assert TTSVoice("am_fenrir", "x").button_label == "Finn - Male, US"
    assert TTSVoice("bf_emma", "x").button_label == "Emma - Female, UK"


def test_unknown_voice_ids_fall_back_to_label_or_id():
    assert voice_display_name("en_US_ryan") == "en_US_ryan"
    assert TTSVoice("custom", "Custom voice").button_label == "Custom voice"
