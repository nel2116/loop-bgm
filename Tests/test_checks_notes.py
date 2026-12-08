"""音符のチェック（bgm/checks/notes.py）: range と melody_range。"""

import pytest

from bgm.checks import CheckContext, registered
from bgm.checks.notes import check_melody_range, check_range, note_name, sounding_parts, top_line
from bgm.notes import build_notes
from bgm.paths import SR
from bgm.profiles import PROFILES, resolve
from bgm.render import load_song


def event(bar, beat, midi, instrument="xylophone"):
    time = (bar - 1) * 4 + beat
    return {"bar": bar, "beat": beat, "time": time, "seconds": time * 0.6, "midi": midi, "drum": None,
            "duration": 1.0, "velocity": 90, "instrument": instrument}


def part(name, events, *, role="melody", instrument="xylophone", type_="notes"):
    return {"name": name, "role": role, "type": type_, "instrument": instrument, "events": events}


def context(*parts, song_parts=None, **song_extra):
    song_parts = song_parts if song_parts is not None else [{"name": p["name"]} for p in parts]
    song = {"id": "t", "usage": "video", "loop": True, "bars": 8, "parts": song_parts, **song_extra}
    notes = {"song": "t", "version": 1, "tempo": 100, "beats_per_bar": 4, "bars": 8, "seconds": 19.2,
             "loop": True, "parts": list(parts)}
    return CheckContext(song=song, profile=PROFILES["video"], notes=notes, stems={}, master=None, sr=SR)


def scale(bar_count=4, base=60, instrument="xylophone"):
    """音域の狭い、なめらかなメロディ（C4 から上下する）。"""
    steps = [0, 2, 4, 5, 7, 5, 4, 2]
    return [event(b, beat, base + steps[((b - 1) * 4 + int(beat)) % 8], instrument)
            for b in range(1, bar_count + 1) for beat in (0.0, 1.0, 2.0, 3.0)]


def test_note_checks_come_first_in_registration_order():
    assert registered()[:2] == ["range", "melody_range"]


@pytest.mark.parametrize("midi, name", [(60, "C4"), (61, "C#4"), (108, "C8"), (21, "A0"), (0, "C-1"),
                                        (108.5, "C8+0.5"), (59.75, "C4-0.25"), (108.0004, "C8+0.0004")])
def test_note_name(midi, name):
    assert note_name(midi) == name


# ---- range ----

def test_notes_inside_the_range_give_no_error():
    # シロフォンは F3(53)〜C8(108)。両端ちょうども鳴らせる。
    events = [event(1, 0.0, 53), event(2, 0.0, 108), event(3, 0.0, 72)]
    assert list(check_range(context(part("lead", events, role="counter")))) == []


def test_too_high_note_is_an_error_with_part_bars_and_octave_hint():
    events = [event(1, 0.0, 72), event(3, 0.0, 109), event(5, 0.0, 120), event(3, 2.0, 109)]
    (issue,) = check_range(context(part("lead", events, role="counter")))
    assert (issue.level, issue.check, issue.part, issue.bars) == ("error", "range", "lead", (3, 5))
    assert issue.message.startswith("シロフォンで鳴らせない高さの音があります")
    assert "C#8, C9" in issue.message and "F3〜C8" in issue.message
    assert issue.hint == '"octave": -1'


def test_too_low_note_suggests_octave_up():
    (issue,) = check_range(context(part("lead", [event(2, 0.0, 40)], role="counter")))
    assert "低さ" in issue.message and "E2" in issue.message
    assert issue.bars == (2,) and issue.hint == '"octave": 2'


def test_notes_outside_on_both_sides_give_one_issue_with_text_hint():
    (issue,) = check_range(context(part("lead", [event(4, 0.0, 40), event(2, 0.0, 110)], role="counter")))
    assert issue.bars == (2, 4) and "高さ・低さ" in issue.message and "octave" not in issue.hint


def test_per_event_instrument_is_used_and_named():
    # パートの楽器はシロフォンでも、イベントごとの楽器（変奏）がフルート（C4〜C7）ならそちらで見る。
    events = [event(1, 0.0, 55, "flute"), event(2, 0.0, 55, "xylophone")]
    (issue,) = check_range(context(part("lead", events, role="counter")))
    assert issue.bars == (1,) and issue.message.startswith("フルート（ロング）で") and "G3" in issue.message


def test_fractional_pitch_is_checked():
    # transpose: 0.5 などで midi が小数になっても範囲と比べる。
    (issue,) = check_range(context(part("lead", [event(1, 0.0, 108.5)], role="counter")))
    assert issue.bars == (1,) and issue.hint == '"octave": -1'
    # 丸めた名前が上限と同じ C8 に見えないよう、半音差を添える。
    assert "C8+0.5" in issue.message and "C8+0.5。" in issue.message


def test_hint_adds_to_current_octave_and_keeps_inside_notes_inside():
    # フルート（C4〜C7）で octave: 1 のとき実音 C5 と C8。-1 オクターブなら両方収まるので "octave": 0。
    events = [event(1, 0.0, 72, "flute"), event(2, 0.0, 108, "flute")]
    ctx = context(part("lead", events, role="counter", instrument="flute"), song_parts=[{"name": "lead", "octave": 1}])
    assert next(iter(check_range(ctx))).hint == '"octave": 0'
    # 下げると C4 が範囲外になるなら octave では直せないので文にする。
    events = [event(1, 0.0, 60, "flute"), event(2, 0.0, 108, "flute")]
    assert "octave" not in next(iter(check_range(context(part("lead", events, role="counter"))))).hint


def test_degree_melodies_get_a_rewrite_hint_instead_of_octave():
    # 度数のメロディ（phrases）は生成器ごとの制約を確かめきれないので、octave で直せる場合でも書き直しを案内する。
    events = [event(1, 0.0, 60, "glockenspiel")]
    ctx = context(part("melody", events, instrument="glockenspiel"), song_parts=[{"name": "melody", "phrases": {}}])
    (issue,) = check_range(ctx)
    assert "octave" not in issue.hint and "書き直して" in issue.hint
    # 同じ音を直接書いたパートなら octave を勧める。
    ctx = context(part("melody", events, instrument="glockenspiel"), song_parts=[{"name": "melody"}])
    assert next(iter(check_range(ctx))).hint == '"octave": 1'


@pytest.mark.parametrize("extra", [
    {"variation": [{"section": "B", "part": "melody", "do": "rest"}]},
    {"parts": [{"name": "melody"}, {"name": "pad", "copy": "melody", "instrument": "square"}]},
])
def test_parts_with_rest_variation_or_copied_parts_get_a_rewrite_hint(extra):
    # 休む音やコピー先で検証される音は notes.json に残らず octave の正しさを確かめきれないので、書き直しを案内する。
    events = [event(1, 0.0, 60, "glockenspiel")]
    song_parts = extra.pop("parts", [{"name": "melody"}])
    ctx = context(part("melody", events, instrument="glockenspiel"), song_parts=song_parts, **extra)
    (issue,) = check_range(ctx)
    assert "octave" not in issue.hint and "書き直して" in issue.hint


def test_other_variations_keep_the_octave_hint():
    events = [event(1, 0.0, 60, "glockenspiel")]
    ctx = context(part("melody", events, instrument="glockenspiel"), song_parts=[{"name": "melody"}],
                  variation=[{"section": "B", "part": "melody", "do": "octave_up"},
                             {"section": "B", "part": "bass", "do": "rest"}])
    assert next(iter(check_range(ctx))).hint == '"octave": 1'


def test_hint_keeps_a_fractional_octave():
    # 絶対音のフルートで octave: 1.5 のとき実音は 78 と 108。両方収めるには 0.5（-1 ではない）。
    events = [event(1, 0.0, 78, "flute"), event(2, 0.0, 108, "flute")]
    ctx = context(part("lead", events, role="counter", instrument="flute"), song_parts=[{"name": "lead", "octave": 1.5}])
    assert next(iter(check_range(ctx))).hint == '"octave": 0.5'


def test_synth_instruments_and_drums_are_not_checked():
    synth = part("synth", [event(1, 0.0, 127, "square")], instrument="square", role="counter")
    drums = part("drums", [dict(event(1, 0.0, 0), midi=None, drum="kick", instrument="kick")], type_="drums",
                 instrument=None, role=None)
    assert list(check_range(context(synth, drums))) == []


def test_muted_and_non_solo_parts_are_skipped():
    high = [event(1, 0.0, 120)]
    a, b = part("a", high, role="counter"), part("b", high, role="counter")
    assert [i.part for i in check_range(context(a, b, song_parts=[{"name": "a", "volume": 0}, {"name": "b"}]))] == ["b"]
    assert list(check_range(context(a, b, song_parts=[{"name": "a", "mute": True}, {"name": "b"}])))[0].part == "b"
    assert [i.part for i in check_range(context(a, b, song_parts=[{"name": "a", "solo": True}, {"name": "b"}]))] == ["a"]
    assert [p["name"] for p, _ in sounding_parts(context(a, b))] == ["a", "b"]
    # 負の volume は位相が反転して混ざるので鳴っている。
    assert [i.part for i in check_range(context(a, b, song_parts=[{"name": "a", "volume": -0.5}, {"name": "b"}]))] == ["a", "b"]


# ---- melody_range ----

def test_smooth_narrow_melody_gives_no_warning():
    assert list(check_melody_range(context(part("melody", scale())))) == []


def test_wide_melody_without_form_is_a_warning_over_the_whole_song():
    events = scale() + [event(5, 0.0, 60 + 19), event(6, 0.0, 72), event(7, 0.0, 62)]  # 跳躍は 1 回だけ（ループの折り返しも小さい）
    (issue,) = check_melody_range(context(part("melody", events)))
    assert (issue.level, issue.check, issue.part) == ("warning", "melody_range", "melody")
    assert issue.bars == tuple(range(1, 9)) and "19 半音" in issue.message and "C4〜G5" in issue.message


FORM = {"meter": "4/4", "form": ["A", "A'"], "sections": {"A": {"bars": 4}, "A'": {"bars": 4}}}


def test_octave_up_repeat_in_a_form_is_not_a_warning():
    # A（C4〜G4）と、それを 1 オクターブ上げた A'（C5〜G5）: 曲全体では 19 半音でも、セクションごとには 7 半音。
    events = scale() + [dict(e, bar=e["bar"] + 4, time=e["time"] + 16, midi=e["midi"] + 12) for e in scale()]
    assert list(check_melody_range(context(part("melody", events), **FORM))) == []
    assert len(list(check_melody_range(context(part("melody", events))))) == 1  # form が無ければ曲全体で見る


def test_wide_section_is_a_warning_with_that_sections_bars():
    events = scale() + [dict(e, bar=e["bar"] + 4, time=e["time"] + 16) for e in scale()] + [event(6, 0.5, 80)]
    (issue,) = check_melody_range(context(part("melody", events), **FORM))
    assert issue.bars == (5, 6, 7, 8) and "A' の中で 20 半音（C4〜G#5）" in issue.message


def test_span_of_exactly_18_is_allowed():
    events = scale() + [event(5, 0.0, 78), event(6, 0.0, 68), event(7, 0.0, 62)]
    assert list(check_melody_range(context(part("melody", events)))) == []


def test_span_of_exactly_18_with_fractional_transpose_is_allowed():
    # 60.4 と 78.4 の差は浮動小数点では 18.000000000000007 になるが、18 半音として扱う。
    events = [event(1, 0.0, 60.4), event(1, 2.0, 78.4)]
    ctx = context(part("melody", events, instrument="square"), loop=False)
    ctx.notes["loop"] = False
    assert list(check_melody_range(ctx)) == []


def test_many_octave_leaps_are_a_warning():
    # C4 と C5 を交互に 8 音: 7 回の移動がすべて 1 オクターブの跳躍。音域は 12 半音なので幅の警告は出ない。
    events = [event(1 + i // 4, float(i % 4), 60 + 12 * (i % 2)) for i in range(8)]
    (issue,) = check_melody_range(context(part("melody", events)))
    assert issue.bars == (1, 2) and "7 回" in issue.message and "100%" in issue.message


def test_leaps_across_section_boundaries_and_the_loop_wrap_are_not_counted():
    # 1 小節の A（C4 D4 E4 C4）と 1 オクターブ上の A'。境目（C4 → C5）と折り返し（C5 → C4）は数えない。
    a = [event(1, float(i), m) for i, m in enumerate([60, 62, 64, 60])]
    events = a + [dict(e, bar=2, time=e["time"] + 4, midi=e["midi"] + 12) for e in a]
    form = {"meter": "4/4", "form": ["A", "A'"], "sections": {"A": {"bars": 1}, "A'": {"bars": 1}}}
    assert list(check_melody_range(context(part("melody", events), **form))) == []


def test_single_leap_in_short_melody_is_not_a_warning():
    events = [event(1, 0.0, 60), event(1, 1.0, 72), event(1, 2.0, 71), event(1, 3.0, 64)]
    assert list(check_melody_range(context(part("melody", events)))) == []


def test_chords_are_judged_by_their_top_note():
    # 同じ位置に C3 と C4 があっても、最高音 C4 だけを見るので幅は狭い。
    events = scale() + [event(1, 0.0, 48)]
    assert [m for _, _, m in top_line(events)][:1] == [60]
    assert list(check_melody_range(context(part("melody", events)))) == []


def test_only_melody_role_is_checked():
    wide = [event(1, 0.0, 60), event(2, 0.0, 90)]
    assert list(check_melody_range(context(part("counter", wide, role="counter")))) == []
    # role を書かない既存形式の melody パート（phase1_degrees など）は検査する。ほかの名前の role 無しは検査しない。
    assert list(check_melody_range(context(part("melody", wide, role=None)))) != []
    assert list(check_melody_range(context(part("lead", wide, role=None)))) == []


# ---- 見本曲 ----

SONG_IDS = ["phase1_accompaniment", "phase1_acoustic", "phase1_arrangements", "phase1_comical", "phase1_degrees",
            "phase1_drama_strings", "phase1_patterns", "phase1_variations", "proto_test"]  # 同梱の見本曲だけ


@pytest.mark.parametrize("song_id", SONG_IDS)
def test_example_songs_have_no_note_issues(song_id):
    _, song = load_song(song_id)
    ctx = CheckContext(song=song, profile=resolve(song), notes=build_notes(song),
                       stems={}, master=None, sr=SR)
    assert [(i.check, i.part, i.bars, i.message) for i in [*check_range(ctx), *check_melody_range(ctx)]] == []
