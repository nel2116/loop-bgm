"""ミックスが用途（profile）を使うこと（#79）: 目標ラウドネス、低音の整理、声の帯域、役割ごとの定位。

決めた値と対象は docs/design/phase2-pipeline.md の「Mix (#79)」。
"""

import json
import shutil
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from bgm import mix, render
from bgm.checks.audio import measure_seam
from bgm.loudness import integrated_lufs, sample_peak_db
from bgm.paths import SR
from bgm.profiles import PROFILES

ROOT = Path(__file__).resolve().parent.parent
N = 4 * SR


def tone(freq, n=N, amp=0.3):
    """長さ n の輪でちょうど周期がそろう正弦波（freq を 1/(n/SR) Hz の倍数に丸める）。"""
    cycles = round(freq * n / SR)
    x = amp * np.sin(2 * np.pi * cycles * np.arange(n) / n)
    return np.repeat(x[:, None], 2, axis=1).astype(np.float32)


def band_db(x, lo, hi):
    """左チャンネルの lo〜hi Hz の成分のエネルギー (dB)。"""
    spec = np.abs(np.fft.rfft(x[:, 0].astype(np.float64))) ** 2
    freqs = np.fft.rfftfreq(len(x), 1 / SR)
    return 10 * np.log10(spec[(freqs >= lo) & (freqs <= hi)].sum() + 1e-30)


def one_part_mix(part, stem, usage="game", loop=True):
    song = {"loop": loop, "parts": [dict(part, name="p", pan=0, volume=1.0)]}
    return mix.mix_stems(song, {"p": stem.copy()}, PROFILES[usage])


# ---------------------------------------------------------------- low cut

@pytest.mark.parametrize("role", ["melody", "chords", "arrange"])
def test_low_cut_reduces_below_60hz_of_non_bass_parts(role):
    stem = tone(50) + tone(1000)
    out = one_part_mix({"role": role}, stem)
    assert band_db(out, 0, 60) < band_db(stem, 0, 60) - 12
    assert band_db(out, 900, 1100) == pytest.approx(band_db(stem, 900, 1100), abs=0.1)


@pytest.mark.parametrize("part", [{"role": "bass"}, {"role": "rhythm", "type": "drums"}, {"type": "drums"}, {}],
                         ids=["bass", "rhythm", "drums", "no_role"])
def test_low_cut_leaves_bass_drums_and_role_less_parts(part):
    stem = tone(50) + tone(1000)
    out = one_part_mix(part, stem)
    assert np.allclose(out, stem, atol=1e-6)


# ---------------------------------------------------------------- voice band

@pytest.mark.parametrize("usage", ["video", "trpg"])
@pytest.mark.parametrize("role", ["chords", "arrange"])
def test_voice_band_cuts_accompaniment_in_voice_usages(usage, role):
    stem = tone(2000) + tone(500) + tone(8000)
    out = one_part_mix({"role": role}, stem, usage)
    game = one_part_mix({"role": role}, stem, "game")
    assert band_db(out, 1000, 4000) == pytest.approx(band_db(game, 1000, 4000) + mix.VOICE_BAND_DB, abs=0.2)
    assert band_db(out, 7000, 9000) > band_db(game, 7000, 9000) - 0.5


def test_voice_band_cuts_drums_in_voice_usages():
    stem = tone(2000)
    out = one_part_mix({"role": "rhythm", "type": "drums"}, stem, "video")
    assert band_db(out, 1000, 4000) < band_db(stem, 1000, 4000) - 2.5


@pytest.mark.parametrize("role", ["chords", "arrange", "rhythm"])
def test_voice_band_is_off_for_game(role):
    stem = tone(2000)
    out = one_part_mix({"role": role}, stem, "game")
    assert band_db(out, 1000, 4000) == pytest.approx(band_db(stem, 1000, 4000), abs=0.05)


@pytest.mark.parametrize("part", [{"role": "melody"}, {"role": "bass"}, {}], ids=["melody", "bass", "no_role"])
def test_voice_band_leaves_melody_and_bass(part):
    stem = tone(2000)
    out = one_part_mix(part, stem, "video")
    assert band_db(out, 1000, 4000) == pytest.approx(band_db(stem, 1000, 4000), abs=0.05)


# ---------------------------------------------------------------- pan


def test_non_string_role_is_treated_as_role_less():
    """読み込みを通る role=[] でも止まらず、書いた pan は保ち、書いていなければ中央（Codex 指摘）。"""
    song = {"loop": True, "parts": [{"name": "a", "role": [], "pan": -0.5, "volume": 1.0},
                                    {"name": "b", "role": [], "volume": 1.0}]}
    assert mix.default_pans(song) == {"b": 0.0}
    stem = tone(200)
    out = mix.mix_stems(song, {"a": stem.copy(), "b": stem.copy()}, PROFILES["game"])
    assert out.shape == stem.shape and np.isfinite(out).all()


def test_one_shot_keeps_filter_tail_of_short_stems():
    """ループしない曲の短いステムは、ミックスの長さまでゼロを足してからハイパスを掛ける（Codex 指摘）。"""
    short = np.zeros((SR // 10, 2), np.float32)
    short[-2] = 1.0
    long = np.zeros((SR // 2, 2), np.float32)
    song = {"loop": False, "parts": [{"name": "m", "role": "melody", "pan": 0, "volume": 1.0},
                                     {"name": "b", "role": "bass", "pan": 0, "volume": 1.0}]}
    out = mix.mix_stems(song, {"m": short.copy(), "b": long}, PROFILES["game"])
    padded = mix._filter(np.concatenate([short, np.zeros((len(long) - len(short), 2), np.float32)]),
                         mix.part_filters(song["parts"][0], PROFILES["game"]), ring=False)
    gl, _ = render.pan_gains(0)
    assert np.allclose(out[:, 0], padded[:, 0] * gl, atol=1e-6)
    assert np.abs(out[len(short):, 0]).max() > 1e-3   # 余韻が短いステムの終わりを越えて続く


def test_default_pan_by_role_and_written_pan_kept():
    song = {"loop": True, "parts": [
        {"name": "m", "role": "melody"},
        {"name": "b", "role": "bass"},
        {"name": "c1", "role": "chords"},
        {"name": "c2", "role": "chords"},
        {"name": "c3", "role": "chords"},
        {"name": "a1", "role": "arrange"},
        {"name": "a2", "role": "arrange", "pan": -0.7},
        {"name": "a3", "role": "arrange"},
        {"name": "d", "type": "drums"},
        {"name": "x"},
        {"name": "m2", "role": "melody"},
        {"name": "b2", "role": "bass"},
        {"name": "b3", "role": "bass"},
    ]}
    pans = mix.default_pans(song)
    assert pans == {"m": 0.0, "b": 0.0, "m2": 0.0, "b2": 0.0, "b3": 0.0,
                    "c1": -0.3, "c2": -0.5, "c3": -0.1, "a1": 0.3, "a3": 0.1, "d": 0.0, "x": 0.0}
    assert "a2" not in pans


def test_mix_uses_default_pan_and_written_pan():
    stem = tone(1000)
    song = {"loop": True, "parts": [{"name": "c", "role": "chords", "volume": 1.0}]}
    for pan in (-0.3, 0.5):
        out = mix.mix_stems(song, {"c": stem}, PROFILES["game"])
        gl, gr = render.pan_gains(pan)
        assert np.allclose(out[:, 1] * gl, out[:, 0] * gr, atol=1e-5)
        song["parts"][0]["pan"] = 0.5


# ---------------------------------------------------------------- seam

def test_ring_filter_keeps_the_seam_continuous():
    """輪として掛けるので、つなぎ目の段差は普段の段差と同じ程度に収まる。"""
    rng = np.random.default_rng(0)
    noise = rng.standard_normal((N, 1)).astype(np.float32) * 0.2
    stem = np.repeat(noise, 2, axis=1)
    stem[:] -= np.linspace(0, 1, N, dtype=np.float32)[:, None] * (stem[-1] - stem[0])  # 端どうしをつなげる
    out = one_part_mix({"role": "chords"}, stem, "video")
    jump, typical, _ = measure_seam(out, SR)
    assert jump <= 1.5 * typical


# ---------------------------------------------------------------- master

def song_for(usage, loop=True, gain_db=0):
    return {"usage": usage, "loop": loop, "master": {"gain_db": gain_db}}


@pytest.mark.parametrize("usage", list(PROFILES))
def test_finish_hits_target_lufs_when_peak_allows(usage):
    x = tone(1000, amp=0.01)
    master, info = mix.finish(song_for(usage), x.copy(), PROFILES[usage])
    assert integrated_lufs(master) == pytest.approx(PROFILES[usage].lufs, abs=0.1)
    assert sample_peak_db(master) <= -1.0
    assert info["gain"] == pytest.approx(float(np.abs(master).max() / np.abs(x).max()), rel=1e-4)



def test_finish_remeasures_when_gating_changes():
    """増幅で絶対ゲート（-70 LUFS）を通る区間が増えても、掛けたあとで測り直して目標に合わせる（Codex 指摘）。"""
    unit = tone(1000, n=2 * SR, amp=1.0)
    unit_lufs = integrated_lufs(unit)
    loud = unit * np.float32(10 ** ((-69 - unit_lufs) / 20))
    quiet = np.tile(unit, (9, 1)) * np.float32(10 ** ((-75 - unit_lufs) / 20))
    x = np.concatenate([loud, quiet])
    master, _ = mix.finish(song_for("game"), x, PROFILES["game"])
    assert integrated_lufs(master) == pytest.approx(PROFILES["game"].lufs, abs=0.1)
    assert sample_peak_db(master) <= -1.0


def test_finish_measures_input_below_the_absolute_gate_after_amplifying():
    """元の音量では全区間が -70 LUFS 未満でも、増幅したあとで測って目標に合わせる（Codex 指摘）。"""
    x = tone(1000, amp=0.0001)
    assert not np.isfinite(integrated_lufs(x))
    master, _ = mix.finish(song_for("game"), x, PROFILES["game"])
    assert integrated_lufs(master) == pytest.approx(PROFILES["game"].lufs, abs=0.1)
    assert sample_peak_db(master) <= -1.0


def test_finish_measures_one_shots_after_the_end_fade():
    """ワンショットは終わりのフェードを掛けた音で目標に合わせる（Codex 指摘）。"""
    n = int(0.4 * SR)
    x = np.zeros((n, 2), np.float32)
    tail = int(0.05 * SR)
    x[-tail:] = 0.1 * np.sin(2 * np.pi * 1000 * np.arange(tail) / SR)[:, None]
    master, _ = mix.finish(song_for("game", loop=False), x, PROFILES["game"])
    assert integrated_lufs(master) == pytest.approx(PROFILES["game"].lufs, abs=0.1)
    assert sample_peak_db(master) <= -1.0 and master[-1].max() == 0


def test_finish_keeps_peak_ceiling_when_already_on_target():
    """目標 LUFS ちょうどでもピークが -1 dBFS を超えるなら下げる（Codex 指摘）。"""
    x = tone(1000, amp=0.1)
    x *= np.float32(10 ** ((PROFILES["game"].lufs - integrated_lufs(x)) / 20))
    x[100] = 1.5
    x *= np.float32(10 ** ((PROFILES["game"].lufs - integrated_lufs(x)) / 20))
    assert integrated_lufs(x) == pytest.approx(PROFILES["game"].lufs, abs=0.01) and sample_peak_db(x) > 0
    master, _ = mix.finish(song_for("game"), x, PROFILES["game"])
    assert sample_peak_db(master) == pytest.approx(-1.0, abs=1e-3)


def segment(seconds, lufs):
    n = int(seconds * SR)
    x = np.repeat(np.sin(2 * np.pi * 1000 * np.arange(n) / SR)[:, None], 2, axis=1)
    return x * 10 ** ((lufs - integrated_lufs(x)) / 20)


def test_finish_searches_attenuation_when_gating_changes():
    """上限で測ると目標に届かなくても、下げてゲートの構成が変わると届く入力は、下げて合わせる（Codex 指摘）。"""
    x = np.concatenate([segment(0.4, -4), segment(12, -32), segment(47.6, -69)]).astype(np.float32)
    x *= np.float32(10 ** (-1 / 20) / np.abs(x).max())
    assert integrated_lufs(x) < PROFILES["game"].lufs - 1
    master, _ = mix.finish(song_for("game"), x, PROFILES["game"])
    assert integrated_lufs(master) == pytest.approx(PROFILES["game"].lufs, abs=0.1)
    assert sample_peak_db(master) <= -1.0


def test_gain_search_weights_the_song_once_and_matches_integrated_lufs(monkeypatch):
    """K 特性の FFT は 1 回だけ。ゲインごとの評価は integrated_lufs と一致する（Codex 指摘）。"""
    x = np.concatenate([segment(2, -30), segment(6, -72)]).astype(np.float32)
    calls = []
    original = mix.k_weight
    monkeypatch.setattr(mix, "k_weight", lambda *a, **k: calls.append(1) or original(*a, **k))
    mix.finish(song_for("game"), x.copy(), PROFILES["game"])
    assert len(calls) == 1
    z = mix._block_powers(x)
    gains = [1.0, 10.0, 100.0]
    expected = [integrated_lufs(x * np.float32(g)) for g in gains]
    assert mix._gated_lufs(z, gains) == pytest.approx(expected, abs=1e-3)


def test_finish_stops_at_peak_ceiling():
    """ピークの大きい信号は目標に届かなくても -1 dBFS で頭打ち。"""
    x = tone(1000, amp=0.01)
    x[100] = 0.5
    master, _ = mix.finish(song_for("video"), x, PROFILES["video"])
    assert sample_peak_db(master) == pytest.approx(-1.0, abs=1e-3)
    assert integrated_lufs(master) < PROFILES["video"].lufs - 0.5


def test_finish_applies_gain_db_as_attenuation_only():
    x = tone(1000, amp=0.01)
    base, _ = mix.finish(song_for("game"), x.copy(), PROFILES["game"])
    quiet, _ = mix.finish(song_for("game", gain_db=-6), x.copy(), PROFILES["game"])
    loud, _ = mix.finish(song_for("game", gain_db=6), x.copy(), PROFILES["game"])
    assert integrated_lufs(quiet) == pytest.approx(integrated_lufs(base) - 6, abs=0.05)
    assert np.array_equal(loud, base)


def test_finish_falls_back_to_peak_for_short_or_silent_input():
    short = tone(1000, n=int(0.2 * SR), amp=0.1)
    master, _ = mix.finish(song_for("game"), short, PROFILES["game"])
    assert sample_peak_db(master) == pytest.approx(-1.0, abs=1e-3)
    silent = np.zeros((N, 2), np.float32)
    master, info = mix.finish(song_for("game"), silent, PROFILES["game"])
    assert info["gain"] == 1.0 and not master.any()


# ---------------------------------------------------------------- render (synth-only example song)

def render_degrees(folder, usage):
    design = json.loads((ROOT / "songs" / "phase1_degrees" / "song.json").read_text(encoding="utf-8"))
    design["usage"] = usage
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "song.json").write_text(json.dumps(design, ensure_ascii=False), encoding="utf-8")
    path = render.render_song(str(folder), mp3=False, log=lambda *_: None)
    report = json.loads((folder / "out" / "report.json").read_text(encoding="utf-8"))
    return sf.read(path, dtype="int16")[0], report


@pytest.mark.slow
@pytest.mark.parametrize("usage", list(PROFILES))
def test_example_song_master_meets_profile(tmp_path, usage):
    """phase1_degrees を各用途で書き出すと、目標 ±0.5 LU か、ピーク -1 dBFS で頭打ち。つなぎ目は error にならない。"""
    folder = tmp_path / "degrees"
    master, report = render_degrees(folder, usage)
    lufs, peak = report["metrics"]["lufs"], report["metrics"]["peak_db"]
    assert peak <= -1.0
    assert lufs == pytest.approx(PROFILES[usage].lufs, abs=0.5) or peak == pytest.approx(-1.0, abs=0.1)
    assert not [i for i in report["issues"] if i["check"] == "seam_click"]
    again, _ = render_degrees(folder, usage)
    assert np.array_equal(master, again)
    shutil.rmtree(folder / "stems")
    fresh, _ = render_degrees(folder, usage)
    assert np.array_equal(master, fresh)
