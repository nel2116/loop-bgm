"""書き出しの形式（#80）: 用途ごとの OGG・MP3・長尺版、ループのタグ、ステム、片付け。

形式の契約は docs/design/phase2-pipeline.md の「Outputs (#80)」。
"""

import json
import os
import stat
import sys

import numpy as np
import pytest
import soundfile as sf
from mutagen.oggvorbis import OggVorbis

from bgm import export, render
from bgm.paths import SR
from bgm.profiles import PROFILES

LONG_SECONDS = export.LONG_MINUTES * 60


@pytest.fixture(autouse=True)
def short_long_version(request, monkeypatch):
    """高速テストでは長尺版を 6 秒（conftest.py）、フェードを 1 秒にする。slow のテストでは実尺に戻す。"""
    if request.node.get_closest_marker("slow") is None:
        monkeypatch.setattr(export, "LONG_SECONDS", 6)
        monkeypatch.setattr(export, "LONG_FADE_SECONDS", 1)
    else:
        monkeypatch.setattr(export, "LONG_SECONDS", LONG_SECONDS)


def make_folder(tmp_path, usage, loop=True):
    folder = tmp_path / "song"
    folder.mkdir(parents=True)
    song = {"id": "ex", "usage": usage, "loop": loop, "parts": []}
    (folder / "song.json").write_text(json.dumps(song), encoding="utf-8")
    return folder, song


def master(seconds=2.0):
    t = np.arange(int(seconds * SR)) / SR
    x = (0.3 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
    return np.stack([x, x], axis=1)


def write(folder, song, audio, usage=None, **kwargs):
    log = []
    written = export.write_outputs(folder, song, audio, PROFILES[usage or song["usage"]], log=log.append, **kwargs)
    return written, log


def no_ffmpeg(monkeypatch, tmp_path):
    """PATH を ffmpeg の無いフォルダーだけにする。"""
    empty = tmp_path / "empty_path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))


def test_game_writes_ogg_with_loop_tags(tmp_path):
    folder, song = make_folder(tmp_path, "game")
    audio = master()
    written, _ = write(folder, song, audio)
    assert set(written) == {"wav", "ogg"}
    ogg = folder / "out" / "ex.ogg"
    assert written["ogg"] == ogg
    tags = OggVorbis(ogg)
    assert tags["LOOPSTART"] == ["0"]
    assert tags["LOOPLENGTH"] == [str(len(audio))]
    decoded, sr = sf.read(ogg, dtype="float32", always_2d=True)
    assert sr == SR and decoded.shape == audio.shape


def test_ogg_sample_content_is_deterministic(tmp_path):
    a, song_a = make_folder(tmp_path / "a", "game")
    b, song_b = make_folder(tmp_path / "b", "game")
    write(a, song_a, master())
    write(b, song_b, master())
    xa = sf.read(a / "out" / "ex.ogg", dtype="float32")[0]
    xb = sf.read(b / "out" / "ex.ogg", dtype="float32")[0]
    assert np.array_equal(xa, xb)


def test_one_shot_ogg_has_no_loop_tags_and_no_long_version(tmp_path):
    folder, song = make_folder(tmp_path, "trpg", loop=False)
    written, log = write(folder, song, master())
    assert set(written) == {"wav", "ogg", "mp3"}
    tags = OggVorbis(folder / "out" / "ex.ogg")
    assert "LOOPSTART" not in tags and "LOOPLENGTH" not in tags
    assert export.MP3_GAP_NOTE not in log


def test_video_writes_mp3_and_long_version_without_ffmpeg(tmp_path, monkeypatch):
    no_ffmpeg(monkeypatch, tmp_path)
    folder, song = make_folder(tmp_path, "video")
    written, log = write(folder, song, master())
    out = folder / "out"
    assert written == {"wav": out / "ex.wav", "mp3": out / "ex.mp3",
                       "long_wav": out / "ex_10min.wav", "long_mp3": out / "ex_10min.mp3"}
    assert all(p.stat().st_size > 0 for p in written.values())
    assert sf.info(out / "ex.mp3").samplerate == SR
    assert sf.info(out / "ex_10min.wav").frames == 6 * SR
    assert export.MP3_GAP_NOTE in log


@pytest.mark.slow
def test_long_version_is_ten_minutes_with_a_fade(tmp_path, monkeypatch):
    no_ffmpeg(monkeypatch, tmp_path)
    folder, song = make_folder(tmp_path, "video")
    audio = master()
    write(folder, song, audio)
    out = folder / "out"

    long, sr = sf.read(out / "ex_10min.wav", dtype="float32", always_2d=True)
    assert sr == SR and len(long) >= LONG_SECONDS * SR
    assert sf.info(out / "ex_10min.mp3").duration >= LONG_SECONDS
    # 途中はループの繰り返しのまま、最後の数秒だけが小さくなって無音で終わる
    reps = 100
    mid = long[reps * len(audio):(reps + 1) * len(audio)]
    assert np.abs(mid - audio).max() < 1e-4
    tail = long[-int(export.LONG_FADE_SECONDS * SR):]
    rms = lambda x: float(np.sqrt(np.mean(x ** 2)))  # noqa: E731
    quarters = np.array_split(tail, 4)
    assert rms(quarters[0]) > rms(quarters[1]) > rms(quarters[2]) > rms(quarters[3])
    assert np.abs(long[-1]).max() < 1e-3
    assert rms(long[-int(export.LONG_FADE_SECONDS * SR) - SR:-int(export.LONG_FADE_SECONDS * SR)]) == pytest.approx(rms(audio), rel=0.05)


def test_long_version_math():
    audio = master(3.0)
    long = export.long_version(audio, seconds=10, fade_seconds=1)
    assert len(long) == 10 * SR
    assert np.array_equal(long[:len(audio)], audio)
    assert np.array_equal(long[len(audio):2 * len(audio)], audio)
    assert np.abs(long[-1]).max() < 1e-20
    longer = export.long_version(master(12.0), seconds=10, fade_seconds=1)
    assert len(longer) == 12 * SR


def test_no_mp3_flag_skips_mp3_and_removes_old_ones(tmp_path):
    folder, song = make_folder(tmp_path, "video")
    write(folder, song, master())
    written, log = write(folder, song, master(), mp3=False)
    assert set(written) == {"wav", "long_wav"}
    out = folder / "out"
    assert not (out / "ex.mp3").exists() and not (out / "ex_10min.mp3").exists()
    assert any("ex.mp3" in line and "片付け" in line for line in log)


def test_trpg_writes_all_and_game_leftovers_are_removed(tmp_path):
    folder, song = make_folder(tmp_path, "video")
    write(folder, song, master())
    song["usage"] = "game"
    written, log = write(folder, song, master())
    out = folder / "out"
    assert set(written) == {"wav", "ogg"}
    assert sorted(p.name for p in out.iterdir()) == ["ex.ogg", "ex.wav"]
    assert any("ex_10min.wav" in line for line in log)

    song["usage"] = "trpg"
    written, _ = write(folder, song, master())
    assert set(written) == {"wav", "ogg", "mp3", "long_wav", "long_mp3"}

    song["usage"] = "video"
    write(folder, song, master())
    assert not (out / "ex.ogg").exists()


def test_history_and_last_song_unchanged(tmp_path):
    folder, song = make_folder(tmp_path, "game")
    write(folder, song, master())
    write(folder, song, master())
    assert len(list((folder / "history").glob("*.wav"))) == 1
    assert (folder / "last_song.json").read_text(encoding="utf-8") == (folder / "song.json").read_text(encoding="utf-8")
    assert not list((folder / "history").glob("*.ogg"))


def test_mp3_failure_is_logged_not_raised(tmp_path, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("MP3 なし")
    monkeypatch.setattr(export, "_write_chunked", broken)
    folder, song = make_folder(tmp_path, "video", loop=False)
    written, log = write(folder, song, master())
    assert set(written) == {"wav"}
    assert any("ex.mp3 の書き出しに失敗" in line for line in log)


def test_write_stems_lengths_and_stale_parts(tmp_path):
    folder, _ = make_folder(tmp_path, "game")
    stems = {"lead": master(1.0) * 0.5, "low": master(1.0) * 0.25}
    song = {"id": "ex", "parts": [{"name": "lead"}, {"name": "low"}]}
    written = export.write_stems(folder, song, stems, log=lambda *_: None)
    assert set(written) == {"lead", "low"}
    for name, path in written.items():
        assert path == folder / "out" / "stems" / f"{name}.wav"
        info = sf.info(path)
        assert info.frames == len(stems[name]) and info.subtype == "PCM_16" and info.channels == 2
    log = []
    export.write_stems(folder, {"id": "ex", "parts": [{"name": "lead"}]}, stems, log=log.append)
    assert not (folder / "out" / "stems" / "low.wav").exists()
    assert any("low.wav" in line for line in log)


def test_write_stems_scales_all_parts_together_when_a_stem_is_too_loud(tmp_path):
    folder, _ = make_folder(tmp_path, "game")
    stems = {"loud": master(1.0) * 4.0, "soft": master(1.0)}  # ピーク 1.2 と 0.3
    log = []
    written = export.write_stems(folder, {"id": "ex", "parts": [{"name": "loud"}, {"name": "soft"}]}, stems, log=log.append)
    loud = sf.read(written["loud"], dtype="float32")[0]
    soft = sf.read(written["soft"], dtype="float32")[0]
    assert np.abs(loud).max() < 1.0 and np.abs(loud).max() > 0.99
    assert np.abs(loud).max() / np.abs(soft).max() == pytest.approx(4.0, rel=1e-3)
    assert any("下げて" in line for line in log)


def test_read_only_mp3_is_logged_and_the_rest_is_written(tmp_path):
    folder, song = make_folder(tmp_path, "video")
    write(folder, song, master())
    mp3 = folder / "out" / "ex.mp3"
    os.chmod(mp3, stat.S_IREAD)
    try:
        written, log = write(folder, song, master())
    finally:
        os.chmod(mp3, stat.S_IREAD | stat.S_IWRITE)
    assert "mp3" not in written
    assert {"wav", "long_wav", "long_mp3"} <= set(written)
    assert any("ex.mp3 の書き出しに失敗" in line for line in log)


def test_ogg_failure_is_a_japanese_oserror(tmp_path):
    folder, song = make_folder(tmp_path, "game")
    (folder / "out" / "ex.ogg").mkdir(parents=True)
    with pytest.raises(OSError, match="ex.ogg を書き出せませんでした"):
        write(folder, song, master())


def test_missing_mutagen_names_setup(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "mutagen", None)
    folder, song = make_folder(tmp_path, "game")
    with pytest.raises(OSError, match="setup.ps1"):
        write(folder, song, master())
    folder2, song2 = make_folder(tmp_path / "video", "video")
    assert "wav" in write(folder2, song2, master(), mp3=False)[0]


def test_stems_do_not_overwrite_a_users_file(tmp_path):
    folder, _ = make_folder(tmp_path, "game")
    stem_dir = folder / "out" / "stems"
    stem_dir.mkdir(parents=True)
    user = stem_dir / "Reference.wav"
    sf.write(user, master(0.25), SR)
    before = user.read_bytes()
    song = {"id": "ex", "parts": [{"name": "reference"}]}
    written = export.write_stems(folder, song, {"reference": master(0.5)}, log=lambda *_: None)
    assert written["reference"] == stem_dir / "reference_2.wav"
    assert user.read_bytes() == before
    export.write_stems(folder, {"id": "ex", "parts": []}, {}, log=lambda *_: None)
    assert user.exists() and not written["reference"].exists()


def test_renaming_a_part_by_case_keeps_its_stem(tmp_path):
    folder, _ = make_folder(tmp_path, "game")
    export.write_stems(folder, {"id": "ex", "parts": [{"name": "lead"}]}, {"lead": master(0.5)}, log=lambda *_: None)
    written = export.write_stems(folder, {"id": "ex", "parts": [{"name": "Lead"}]}, {"Lead": master(0.5)}, log=lambda *_: None)
    assert written["Lead"].name == "Lead.wav"
    assert [p.name.lower() for p in (folder / "out" / "stems").iterdir()] == ["lead.wav"]


def test_stem_names_avoid_windows_reserved_names():
    names = [".NUL", "con", "Com1.x", "console", ".COM¹", "lpt³"]
    assert [export._stem_base(n) for n in names] == ["_NUL", "_con", "_Com1.x", "console", "_COM¹", "_lpt³"]


def test_stem_names_avoid_names_that_open_a_users_file(tmp_path, monkeypatch):
    """Windows の 8.3 形式の短縮名（REFEREN~1.WAV）のように、一覧に無い名前で利用者のファイルが開ける場合。"""
    real_exists = type(tmp_path).exists
    monkeypatch.setattr(type(tmp_path), "exists",
                        lambda self, *a, **k: self.name.lower() == "referen~1.wav" or real_exists(self, *a, **k))
    assert export._pick_stem_path(tmp_path, "REFEREN~1", set(), [], []).name == "REFEREN~1_2.wav"


def test_stem_names_do_not_reuse_a_stem_written_in_the_same_render(tmp_path):
    """前回の記録にあるファイルでも、このレンダーで書いたばかりなら（短縮名などで同じファイルに届くなら）使わない。"""
    first = tmp_path / "a.wav"
    sf.write(first, master(0.1), SR)
    assert export._pick_stem_path(tmp_path, "a", set(), [first], []) == first
    assert export._pick_stem_path(tmp_path, "a", set(), [first], [first]).name == "a_2.wav"


def test_stems_written_before_a_failure_are_still_ours(tmp_path, monkeypatch):
    folder, _ = make_folder(tmp_path, "game")
    song = {"id": "ex", "parts": [{"name": "lead"}, {"name": "low"}]}
    stems = {"lead": master(0.5), "low": master(0.5)}
    real_write = export._write_chunked
    def full_disk(path, *args, **kwargs):
        if path.name == "low.wav":
            raise OSError("ディスクがいっぱい")
        return real_write(path, *args, **kwargs)
    monkeypatch.setattr(export, "_write_chunked", full_disk)
    with pytest.raises(OSError):
        export.write_stems(folder, song, stems, log=lambda *_: None)
    monkeypatch.undo()
    record = json.loads((folder / "build" / "stems_export.json").read_text(encoding="utf-8"))
    assert record == {"files": ["lead.wav"]}  # 作れなかった low.wav は記録しない
    written = export.write_stems(folder, song, stems, log=lambda *_: None)
    assert written["lead"].name == "lead.wav"
    assert sorted(p.name for p in (folder / "out" / "stems").iterdir()) == ["lead.wav", "low.wav"]


def test_users_file_placed_where_a_stem_failed_is_kept(tmp_path, monkeypatch):
    folder, _ = make_folder(tmp_path, "game")
    song = {"id": "ex", "parts": [{"name": "lead"}, {"name": "low"}]}
    stems = {"lead": master(0.5), "low": master(0.5)}
    real_write = export._write_chunked
    def fail_low(path, *args, **kwargs):
        if path.name == "low.wav":
            raise OSError("失敗")
        return real_write(path, *args, **kwargs)
    monkeypatch.setattr(export, "_write_chunked", fail_low)
    with pytest.raises(OSError):
        export.write_stems(folder, song, stems, log=lambda *_: None)
    monkeypatch.undo()
    user = folder / "out" / "stems" / "low.wav"
    sf.write(user, master(0.25), SR)
    export.write_stems(folder, {"id": "ex", "parts": [{"name": "lead"}]}, stems, log=lambda *_: None)
    assert user.exists()


def test_stem_record_is_replaced_not_truncated(tmp_path):
    folder, _ = make_folder(tmp_path, "game")
    export.write_stems(folder, {"id": "ex", "parts": [{"name": "lead"}]}, {"lead": master(0.5)}, log=lambda *_: None)
    assert not list((folder / "build").glob("*.tmp"))


def test_stem_that_could_not_be_removed_is_retried(tmp_path, monkeypatch):
    folder, _ = make_folder(tmp_path, "game")
    both = {"id": "ex", "parts": [{"name": "lead"}, {"name": "low"}]}
    stems = {"lead": master(0.5), "low": master(0.5)}
    export.write_stems(folder, both, stems, log=lambda *_: None)
    only_lead = {"id": "ex", "parts": [{"name": "lead"}]}
    real_unlink = type(tmp_path).unlink
    def locked(self, *args, **kwargs):
        if self.name == "low.wav":
            raise PermissionError("使用中")
        return real_unlink(self, *args, **kwargs)
    monkeypatch.setattr(type(tmp_path), "unlink", locked)
    log = []
    export.write_stems(folder, only_lead, stems, log=log.append)
    assert any("low.wav を消せませんでした" in line for line in log)
    monkeypatch.undo()
    export.write_stems(folder, only_lead, stems, log=lambda *_: None)
    assert not (folder / "out" / "stems" / "low.wav").exists()


def test_stem_names_stay_inside_out_stems(tmp_path):
    folder, _ = make_folder(tmp_path, "game")
    song = {"id": "ex", "parts": [{"name": "../ex"}, {"name": ".._ex"}, {"name": "a:b"}, {"name": "group\\lead"}]}
    stems = {p["name"]: master(0.5) for p in song["parts"]}
    written = export.write_stems(folder, song, stems, log=lambda *_: None)
    stem_dir = folder / "out" / "stems"
    assert all(p.parent == stem_dir for p in written.values())
    assert len(set(written.values())) == 4
    assert not (folder / "out" / "ex.wav").exists()


def test_write_stems_keeps_files_the_user_put_there(tmp_path):
    folder, _ = make_folder(tmp_path, "game")
    song = {"id": "ex", "parts": [{"name": "lead"}]}
    export.write_stems(folder, song, {"lead": master(0.5)}, log=lambda *_: None)
    user = folder / "out" / "stems" / "reference.wav"
    sf.write(user, master(0.5), SR)
    export.write_stems(folder, song, {"lead": master(0.5)}, log=lambda *_: None)
    assert user.exists()


@pytest.mark.slow
def test_render_game_song_writes_ogg_and_stems(tmp_path):
    song = {
        "id": "g", "usage": "game", "tempo": 120, "bars": 2, "loop": True,
        "parts": [
            {"name": "lead", "instrument": "square", "humanize": 0, "bars": ["C4:1 E4:1 G4:1 C5:1", "G4:2 E4:2"]},
            {"name": "low", "instrument": "bass", "humanize": 0, "volume": 0.5, "bars": ["C3:4", "G2:4"]},
        ],
    }
    (tmp_path / "song.json").write_text(json.dumps(song), encoding="utf-8")
    wav = render.render_song(str(tmp_path), log=lambda *_: None)
    out = tmp_path / "out"
    n = sf.info(wav).frames
    assert OggVorbis(out / "g.ogg")["LOOPLENGTH"] == [str(n)]
    assert not (out / "g.mp3").exists()
    for name in ("lead", "low"):
        assert sf.info(out / "stems" / f"{name}.wav").frames == sf.info(tmp_path / "stems" / f"{name}.wav").frames
