"""Tests for pycradlewise.models."""

import pytest

from pycradlewise.models import (
    CradlewiseCradle,
    SleepAnalytics,
    shadow_desired,
    shadow_get,
)


class TestShadowHelpers:
    """Tests for the dotted-path shadow read/build helpers."""

    def test_shadow_get_nested(self):
        state = {"actuator": {"amplitude": 5}, "babyPresent": True}
        assert shadow_get(state, "actuator.amplitude") == 5
        assert shadow_get(state, "babyPresent") is True

    def test_shadow_get_missing_returns_none(self):
        assert shadow_get({"actuator": {}}, "actuator.on") is None
        assert shadow_get({}, "a.b.c") is None
        # a non-dict mid-path doesn't raise
        assert shadow_get({"a": 1}, "a.b") is None

    def test_shadow_desired_builds_nested(self):
        assert shadow_desired("actuator.amplitude", 5) == {"actuator": {"amplitude": 5}}
        assert shadow_desired("autoModeLockOn", True) == {"autoModeLockOn": True}
        assert shadow_desired("a.b.c", "x") == {"a": {"b": {"c": "x"}}}

    def test_get_value_method(self, sample_shadow_state):
        cradle = CradlewiseCradle(cradle_id="c1", state=sample_shadow_state)
        assert cradle.get_value("actuator.amplitude") == 3
        assert cradle.get_value("soundSynth.color") == "white"
        assert cradle.get_value("nope.missing") is None


class TestCradlewiseCradle:
    """Tests for the CradlewiseCradle dataclass."""

    def test_defaults(self):
        cradle = CradlewiseCradle(cradle_id="c1")
        assert cradle.cradle_id == "c1"
        assert cradle.baby_id is None
        assert cradle.baby_name is None
        assert cradle.state == {}
        assert cradle.online is False

    def test_baby_state_properties(self, sample_shadow_state):
        cradle = CradlewiseCradle(cradle_id="c1", state=sample_shadow_state)
        assert cradle.baby_present is True
        assert cradle.baby_sleep_state == 3

    def test_mode_properties(self, sample_shadow_state):
        cradle = CradlewiseCradle(cradle_id="c1", state=sample_shadow_state)
        assert cradle.cradle_mode == "Normal"
        assert cradle.bounce_mode == 0
        assert cradle.bounce_setting == 3
        assert cradle.responsivity_setting == 9
        assert cradle.music_mode == 1

    def test_cradle_mode_falls_back_to_user_set(self):
        cradle = CradlewiseCradle(cradle_id="c1", state={"userSetCradleMode": "Crib"})
        assert cradle.cradle_mode == "Crib"

    def test_actuator_properties(self, sample_shadow_state):
        cradle = CradlewiseCradle(cradle_id="c1", state=sample_shadow_state)
        assert cradle.bouncing is True
        assert cradle.bounce_amplitude == 3

    def test_actuator_missing(self):
        cradle = CradlewiseCradle(cradle_id="c1", state={})
        assert cradle.actuator == {}
        assert cradle.bouncing is None
        assert cradle.bounce_amplitude is None

    def test_music_properties(self, sample_shadow_state):
        cradle = CradlewiseCradle(cradle_id="c1", state=sample_shadow_state)
        # Audio comes from the shadow's "soundSynth" object.
        assert cradle.music_playing is True
        assert cradle.music_volume == 5

    def test_music_missing(self):
        cradle = CradlewiseCradle(cradle_id="c1", state={})
        assert cradle.music == {}
        assert cradle.music_playing is None
        assert cradle.music_volume is None

    def test_light_properties(self, sample_shadow_state):
        cradle = CradlewiseCradle(cradle_id="c1", state=sample_shadow_state)
        # light_intensity reads the indicator-LED brightness.
        assert cradle.light_intensity == 40

    def test_light_missing(self):
        cradle = CradlewiseCradle(cradle_id="c1", state={})
        assert cradle.light == {}
        assert cradle.light_intensity is None

    def test_sleep_phase_raw_from_v2(self, sample_shadow_state):
        cradle = CradlewiseCradle(cradle_id="c1", state=sample_shadow_state)
        assert cradle.sleep_phase_raw == 4

    def test_sleep_phase_raw_from_string(self):
        cradle = CradlewiseCradle(cradle_id="c1", state={"babySleepPhase": "2"})
        assert cradle.sleep_phase_raw == 2

    def test_sleep_phase_raw_missing(self):
        cradle = CradlewiseCradle(cradle_id="c1", state={})
        assert cradle.sleep_phase_raw is None

    def test_sleep_phase_raw_non_numeric(self):
        cradle = CradlewiseCradle(cradle_id="c1", state={"babySleepPhase": "unknown"})
        assert cradle.sleep_phase_raw is None
        assert cradle.sleep_phase_name == "unknown"

    def test_sleep_phase_name_mapped(self):
        for val, expected in [(0, "away"), (1, "awake"), (2, "stirring"), (4, "sleep")]:
            cradle = CradlewiseCradle(cradle_id="c1", state={"babySleepPhaseV2": {"eventValue": val}})
            assert cradle.sleep_phase_name == expected

    def test_sleep_phase_name_unknown_int(self):
        cradle = CradlewiseCradle(cradle_id="c1", state={"babySleepPhaseV2": {"eventValue": 99}})
        assert cradle.sleep_phase_name == "unknown (99)"

    def test_update_state_merges_dicts(self, sample_shadow_state):
        cradle = CradlewiseCradle(cradle_id="c1", state=sample_shadow_state)
        assert cradle.music_volume == 5
        cradle.update_state({"soundSynth": {"volume": 10}})
        assert cradle.music_volume == 10
        # Other soundSynth keys preserved
        assert cradle.music_playing is True

    def test_update_state_replaces_scalars(self, sample_shadow_state):
        cradle = CradlewiseCradle(cradle_id="c1", state=sample_shadow_state)
        cradle.update_state({"babyPresent": False})
        assert cradle.baby_present is False

    def test_update_state_adds_new_keys(self):
        cradle = CradlewiseCradle(cradle_id="c1", state={})
        cradle.update_state({"babyPresent": True, "detectedCradleMode": "Crib"})
        assert cradle.baby_present is True
        assert cradle.cradle_mode == "Crib"

    def test_amplitude_int_conversion(self):
        cradle = CradlewiseCradle(cradle_id="c1", state={"actuator": {"amplitude": 3.7}})
        assert cradle.bounce_amplitude == 3

    def test_volume_int_conversion(self):
        cradle = CradlewiseCradle(cradle_id="c1", state={"soundSynth": {"volume": 8.0}})
        assert cradle.music_volume == 8


class TestSleepAnalytics:
    """Tests for the SleepAnalytics dataclass."""

    def test_defaults(self):
        a = SleepAnalytics()
        assert a.total_sleep_minutes == 0
        assert a.total_awake_minutes == 0
        assert a.total_soothe_count == 0
        assert a.nap_count == 0
        assert a.longest_nap_minutes == 0
        assert a.last_nap_start is None
        assert a.last_nap_end is None
        assert a.last_event_time is None
        assert a.last_event_value is None
        assert a.events == []

    def test_mutable_events(self):
        a = SleepAnalytics()
        b = SleepAnalytics()
        a.events.append({"test": 1})
        assert b.events == []
