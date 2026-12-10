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


def test_mp3_short_write_is_logged_and_the_render_goes_on(tmp_path, monkeypatch):
    """MP3 だけ要求より 1 フレーム少なく書けたことにすると soundfile は AssertionError を出す。ログに出して続け、書きかけを残さない。"""
    real = sf.SoundFile._array_io

    def short(self, action, array, frames):
        written = real(self, action, array, frames)
        return written - 1 if self.format == "MP3" else written
    monkeypatch.setattr(sf.SoundFile, "_array_io", short)
    folder, song = make_folder(tmp_path, "video")
    written, log = write(folder, song, master())
    out = folder / "out"
    assert set(written) == {"wav", "long_wav"}
    assert any("ex.mp3 の書き出しに失敗" in line for line in log)
    assert any("ex_10min.mp3 の書き出しに失敗" in line for line in log)
    assert not (out / "ex.mp3").exists() and not (out / "ex_10min.mp3").exists()


def test_failed_ogg_tagging_keeps_the_previous_ogg(tmp_path, monkeypatch):
    """mutagen が無くて新しい OGG にタグを付けられないとき、前回のタグ付き OGG を置き換えず、一時ファイルも残さない。"""
    folder, song = make_folder(tmp_path, "game")
    write(folder, song, master())
    ogg = folder / "out" / "ex.ogg"
    before = ogg.read_bytes()
    monkeypatch.setitem(sys.modules, "mutagen", None)
    with pytest.raises(OSError, match="setup.ps1"):
        write(folder, song, master(1.0))
    assert ogg.read_bytes() == before
    assert OggVorbis(ogg)["LOOPLENGTH"] == [str(len(master()))]
    assert sorted(p.name for p in (folder / "out").iterdir()) == ["ex.ogg", "ex.wav"]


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
    export.write_stems(folder, {"id": "ex", "parts": [{"name": "lead"}]}, stems, log=lambda *_: None)
    assert [p.name for p in (folder / "out" / "stems").iterdir()] == ["lead.wav"]


def test_stems_folder_is_rebuilt_every_time(tmp_path):
    """out/stems/ はレンダーが持つフォルダー。置かれたファイルも古い記録も消し、今の曲のステムだけにする。"""
    folder, _ = make_folder(tmp_path, "game")
    stem_dir = folder / "out" / "stems"
    (stem_dir / "sub").mkdir(parents=True)
    sf.write(stem_dir / "reference.wav", master(0.25), SR)
    (folder / "build").mkdir()
    (folder / "build" / "stems_export.json").write_text("{}", encoding="utf-8")
    export.write_stems(folder, {"id": "ex", "parts": [{"name": "lead"}]}, {"lead": master(0.5)}, log=lambda *_: None)
    assert [p.name for p in stem_dir.iterdir()] == ["lead.wav"]
    assert not (folder / "build" / "stems_export.json").exists()


def test_stem_names_follow_part_order_and_case_collisions():
    files = export._stem_file_names(["lead", ".lead", "Lead", "a/b", "メロ", "ベース"])
    assert files == {"lead": "lead.wav", ".lead": "lead_2.wav", "Lead": "lead_3.wav", "a/b": "a_b.wav",
                     "メロ": "__.wav", "ベース": "___.wav"}


def test_stem_names_cannot_look_like_windows_short_names(tmp_path):
    """8.3 短縮名（LONGPA~1）に見える名前を作らない。~ と . は残らず、別のパートのステムを上書きしない。"""
    assert export._stem_file_names(["longpartname", ".LONGPA~1"]) == {"longpartname": "longpartname.wav", ".LONGPA~1": "longpa_1.wav"}
    assert all(set(export._stem_base(n)) <= set("abcdefghijklmnopqrstuvwxyz0123456789_-") for n in ["A~1.b", "..x y", "~", "é"])
    folder, _ = make_folder(tmp_path, "game")
    song = {"id": "ex", "parts": [{"name": "longpartname"}, {"name": ".LONGPA~1"}]}
    stems = {"longpartname": master(0.5) * 0.5, ".LONGPA~1": master(0.25) * 0.25}
    written = export.write_stems(folder, song, stems, log=lambda *_: None)
    assert sorted(p.name for p in (folder / "out" / "stems").iterdir()) == ["longpa_1.wav", "longpartname.wav"]
    for name, path in written.items():
        assert sf.info(path).frames == len(stems[name])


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


def test_stem_names_avoid_windows_reserved_names():
    names = [".NUL", "con", "Com1.x", "console", ".COM¹", "lpt³", "AUX"]
    assert [export._stem_base(n) for n in names] == ["_nul", "_con", "com1_x", "console", "com_", "lpt_", "_aux"]


def test_stem_names_stay_inside_out_stems(tmp_path):
    folder, _ = make_folder(tmp_path, "game")
    song = {"id": "ex", "parts": [{"name": "../ex"}, {"name": ".._ex"}, {"name": "a:b"}, {"name": "group\\lead"}]}
    stems = {p["name"]: master(0.5) for p in song["parts"]}
    written = export.write_stems(folder, song, stems, log=lambda *_: None)
    stem_dir = folder / "out" / "stems"
    assert all(p.parent == stem_dir for p in written.values())
    assert len(set(written.values())) == 4
    assert not (folder / "out" / "ex.wav").exists()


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


@pytest.mark.parametrize("song_id", ["../demo", "a/b", "a\b", "..", "x.", "con", "NUL.txt", "a:b"])
def test_song_id_must_be_one_file_name(tmp_path, song_id):
    """曲 ID は書き出すファイルの名前になる。out/ の外を指す ID は読み込みで止め、曲フォルダーのファイルを消さない。"""
    folder = tmp_path / "song"
    folder.mkdir()
    (folder / "song.json").write_text(json.dumps({"id": song_id, "tempo": 120, "bars": 1, "parts": []}), encoding="utf-8")
    with pytest.raises(render.SongError, match="1 つのファイル名"):
        render.load_song(str(folder))


def test_write_outputs_never_touches_files_outside_out(tmp_path):
    """load_song が先に止める（上のテスト）。write_outputs が直接呼ばれたときも曲フォルダーのファイルを消さない。"""
    folder, song = make_folder(tmp_path, "video", loop=False)
    reference = folder / "demo.ogg"
    reference.write_bytes(b"reference")
    song["id"] = "../demo"
    with pytest.raises(OSError, match="ファイル名として使えない"):
        write(folder, song, master(), mp3=False)
    assert reference.read_bytes() == b"reference"


def test_ogg_temporary_file_does_not_replace_a_users_file(tmp_path, monkeypatch):
    """OGG の一時ファイルは毎回別の名前。out/ に同じような名前のファイルがあっても上書きも削除もしない。"""
    folder, song = make_folder(tmp_path, "game")
    kept = folder / "out" / "ex.tmp.ogg"
    kept.parent.mkdir()
    kept.write_bytes(b"kept")
    write(folder, song, master())
    monkeypatch.setitem(sys.modules, "mutagen", None)
    with pytest.raises(OSError, match="setup.ps1"):
        write(folder, song, master())
    assert kept.read_bytes() == b"kept"
    assert sorted(p.name for p in (folder / "out").iterdir()) == ["ex.ogg", "ex.tmp.ogg", "ex.wav"]


def test_short_write_of_long_wav_is_a_japanese_oserror(tmp_path, monkeypatch):
    real = sf.SoundFile._array_io

    def short(self, action, array, frames):
        written = real(self, action, array, frames)
        return written - 1 if str(self.name).endswith("_10min.wav") else written
    monkeypatch.setattr(sf.SoundFile, "_array_io", short)
    folder, song = make_folder(tmp_path, "video")
    with pytest.raises(OSError, match="ex_10min.wav を書き出せませんでした"):
        write(folder, song, master(), mp3=False)


def test_long_stem_names_fit_with_number_and_extension(tmp_path):
    names = ["a" * 249 + "+", "a" * 249 + "_", "b" * 300, "b" * 300 + "c"]
    files = export._stem_file_names(names)
    assert len(set(files.values())) == 4
    assert all(len(f) <= 255 for f in files.values())
    assert files[names[1]] == "a" * 249 + "_2.wav"
    assert files[names[3]] == "b" * 249 + "_2.wav"


def test_old_report_is_removed_before_the_master_is_replaced(tmp_path):
    """マスター WAV を書き換えた後で追加出力に失敗しても、前の曲の report.json を新しい音の結果と取り違えない。"""
    folder, song = make_folder(tmp_path, "game")
    write(folder, song, master())
    report = folder / "out" / "report.json"
    report.write_text('{"song": "ex"}', encoding="utf-8")
    ogg = folder / "out" / "ex.ogg"
    ogg.unlink()
    ogg.mkdir()  # OGG の置き換えで止まるようにする
    with pytest.raises(OSError):
        write(folder, song, master(1.0))
    assert sf.info(folder / "out" / "ex.wav").frames == len(master(1.0))
    assert not report.exists()
