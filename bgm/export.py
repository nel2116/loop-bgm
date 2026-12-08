"""write 段階: 仕上がった音を songs/<id>/out/ へ書き出す。

置き場所は docs/design/phase2-pipeline.md の 2 節、作る形式は同じ記録の「Outputs (#80)」。
WAV はいつも作り、OGG・MP3・長尺版は用途（profile.outputs）で決める。どれも soundfile で書き、ffmpeg は使わない。
history/ と last_song.json は曲フォルダーに置いたまま。
"""

import shutil
import time

import numpy as np
import soundfile as sf
from mutagen.oggvorbis import OggVorbis

from .paths import SR

HISTORY_KEEP = 10
LONG_MINUTES = 10       # 長尺版の長さ（分）。利用者が選ぶオプションは後の issue
LONG_FADE_SECONDS = 8   # 長尺版の最後のフェードアウト（秒）
STEM_PEAK = 0.999       # 書き出すステムのピークの上限（PCM_16 で切れないように）
MP3_LEVEL = 0.45        # libsndfile の MP3 圧縮レベル（固定ビットレートで約 190 kbps）
CHUNK = 8192            # 圧縮形式を書くときの 1 回のフレーム数。一度に書くと libsndfile の Vorbis がスタックを溢れさせる
MP3_GAP_NOTE = "  MP3 は先頭に無音が入るため、プレイヤーによってはつなぎ目が少し途切れます（ループには OGG か WAV を使ってください）"


def _rotate_history(folder, previous):
    """前回の書き出しを history/<更新時刻>.wav（と設計図 .json）に残し、新しい10件だけ保つ。"""
    hist = folder / "history"
    hist.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(previous.stat().st_mtime))
    shutil.copy2(previous, hist / f"{stamp}.wav")
    prev_song = folder / "last_song.json"
    if prev_song.exists():
        shutil.copy2(prev_song, hist / f"{stamp}.json")
    olds = sorted(hist.glob("*.wav"))
    for o in olds[:-HISTORY_KEEP]:
        o.unlink()
        o.with_suffix(".json").unlink(missing_ok=True)


def _clean_old_layout(folder, song, log):
    """#75 より前の置き場所（曲フォルダー直下）に残った書き出しを消す。"""
    old = [folder / f"{song['id']}.wav", folder / f"{song['id']}.mp3", folder / "mix.json"]
    removed = [p.name for p in old if p.is_file()]
    for name in removed:
        (folder / name).unlink()
    if removed:
        log(f"  古い場所の書き出しを片付けました: {', '.join(removed)}")


def long_version(master, seconds=LONG_MINUTES * 60, fade_seconds=LONG_FADE_SECONDS):
    """ループを繰り返して seconds 秒（元が長ければ元の長さ）にし、最後の fade_seconds 秒をフェードアウトする。"""
    n = max(int(seconds * SR), len(master))
    reps = -(-n // len(master))
    out = np.tile(master, (reps, 1))[:n].astype(np.float32)
    k = min(int(fade_seconds * SR), n)
    curve = np.cos(np.linspace(0.0, np.pi / 2, k, dtype=np.float64)) ** 2
    out[n - k:] *= curve.astype(np.float32)[:, None]
    return out


def _write_chunked(path, audio, **kwargs):
    """OGG・MP3 を CHUNK フレームずつ書く（大きな配列を一度に渡すと Windows でスタックオーバーフローで落ちる）。"""
    with sf.SoundFile(path, "w", SR, audio.shape[1], **kwargs) as f:
        for start in range(0, len(audio), CHUNK):
            f.write(audio[start:start + CHUNK])


def _write_mp3(path, audio, log):
    """MP3 を soundfile で書く。この環境の libsndfile が MP3 に対応していなければ False。"""
    try:
        _write_chunked(path, audio, format="MP3", subtype="MPEG_LAYER_III", compression_level=MP3_LEVEL, bitrate_mode="CONSTANT")
    except (sf.LibsndfileError, ValueError, TypeError) as e:
        path.unlink(missing_ok=True)
        log(f"  {path.name} の書き出しに失敗しました（soundfile の MP3 対応を確かめてください）: {e}")
        return False
    return True


def _write_ogg(path, master, loop):
    """OGG Vorbis を書き、ループする曲には LOOPSTART=0 と LOOPLENGTH=<サンプル数> のタグを付ける。"""
    _write_chunked(path, master, format="OGG", subtype="VORBIS")
    if loop:
        tags = OggVorbis(path)
        tags["LOOPSTART"] = "0"
        tags["LOOPLENGTH"] = str(len(master))
        tags.save()


def _managed(out, song_id):
    """用途で作るかどうかが変わる書き出し（種類 → パス）。"""
    return {
        "ogg": out / f"{song_id}.ogg",
        "mp3": out / f"{song_id}.mp3",
        "long_wav": out / f"{song_id}_{LONG_MINUTES}min.wav",
        "long_mp3": out / f"{song_id}_{LONG_MINUTES}min.mp3",
    }


def write_outputs(folder, song, master, profile, *, mp3=True, log=print):
    """書き出したファイルを {"wav": Path, ほかに作れた "ogg" / "mp3" / "long_wav" / "long_mp3"} で返す。

    作る形式は profile.outputs（"ogg"、"mp3"、"long"）で決め、mp3=False なら MP3 は作らない。
    今回作らない形式の古いファイルは out/ から消す。
    """
    out = folder / "out"
    out.mkdir(exist_ok=True)
    song_id = song["id"]
    out_wav = out / f"{song_id}.wav"
    old_wav = folder / f"{song_id}.wav"
    previous = out_wav if out_wav.exists() else old_wav if old_wav.is_file() else None
    if previous is not None:
        _rotate_history(folder, previous)
    _clean_old_layout(folder, song, log)
    sf.write(out_wav, master, SR, subtype="PCM_16")
    shutil.copy2(folder / "song.json", folder / "last_song.json")
    written = {"wav": out_wav}

    paths = _managed(out, song_id)
    wants = set(profile.outputs)
    loop = bool(song.get("loop"))
    make_mp3 = mp3 and "mp3" in wants
    make_long = loop and "long" in wants
    if "ogg" in wants:
        _write_ogg(paths["ogg"], master, loop)
        written["ogg"] = paths["ogg"]
    if make_mp3 and _write_mp3(paths["mp3"], master, log):
        written["mp3"] = paths["mp3"]
        if loop:
            log(MP3_GAP_NOTE)
    if make_long:
        audio = long_version(master)
        sf.write(paths["long_wav"], audio, SR, subtype="PCM_16")
        written["long_wav"] = paths["long_wav"]
        if make_mp3 and _write_mp3(paths["long_mp3"], audio, log):
            written["long_mp3"] = paths["long_mp3"]

    stale = [p for kind, p in paths.items() if kind not in written and p.is_file()]
    for p in stale:
        p.unlink()
    if stale:
        log(f"  今回は作らない形式の古い書き出しを片付けました: {', '.join(p.name for p in stale)}")
    return written


def write_stems(folder, song, stems, *, log=print):
    """パートごとの音（音量と定位を掛ける前）を out/stems/<part>.wav（PCM_16）に書き、{part: Path} を返す。

    いまの曲に無いパートの古いステムは消す。どれかのステムのピークが 1 を超えるときは、PCM_16 で切れないよう
    全パートに同じ減衰を掛ける（パート間の音量の比は変えない）。
    """
    folder_out = folder / "out" / "stems"
    folder_out.mkdir(parents=True, exist_ok=True)
    names = [p["name"] for p in song["parts"] if p["name"] in stems]
    peak = max((float(np.abs(stems[n]).max()) for n in names if len(stems[n])), default=0.0)
    gain = np.float32(STEM_PEAK / peak) if peak > STEM_PEAK else np.float32(1.0)
    if gain < 1:
        log(f"  ステムのピークが {peak:.2f} なので、全パートを同じだけ {20 * np.log10(gain):.1f} dB 下げて書き出します")
    written = {}
    for name in names:
        path = folder_out / f"{name}.wav"
        sf.write(path, stems[name] * gain, SR, subtype="PCM_16")
        written[name] = path
    stale = sorted(p for p in folder_out.glob("*.wav") if p not in written.values())
    for p in stale:
        p.unlink()
    if stale:
        log(f"  いまの曲に無いパートのステムを片付けました: {', '.join(p.name for p in stale)}")
    return written
