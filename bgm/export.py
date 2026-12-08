"""write 段階: 仕上がった音を songs/<id>/out/ へ書き出す。

置き場所は docs/design/phase2-pipeline.md の 2 節、作る形式は同じ記録の「Outputs (#80)」。
WAV はいつも作り、OGG・MP3・長尺版は用途（profile.outputs）で決める。どれも soundfile で書き、ffmpeg は使わない。
history/ と last_song.json は曲フォルダーに置いたまま。
"""

import json
import os
import re
import shutil
import time
from pathlib import Path

import numpy as np
import soundfile as sf

from .paths import SR

HISTORY_KEEP = 10
LONG_MINUTES = 10       # 長尺版の長さ（分）。利用者が選ぶオプションは後の issue
# 長尺版の実際の長さ（秒）。ファイル名は LONG_MINUTES から作る。LOOPBGM_LONG_SECONDS はテストが短くするためのもの
LONG_SECONDS = float(os.environ.get("LOOPBGM_LONG_SECONDS") or LONG_MINUTES * 60)
LONG_FADE_SECONDS = 8   # 長尺版の最後のフェードアウト（秒）
STEM_PEAK = 0.999       # 書き出すステムのピークの上限（PCM_16 で切れないように）
MP3_LEVEL = 0.45        # libsndfile の MP3 圧縮レベル（固定ビットレートで約 190 kbps）
CHUNK = 8192            # 圧縮形式を書くときの 1 回のフレーム数。一度に書くと libsndfile の Vorbis がスタックを溢れさせる
WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"{p}{d}" for p in ("COM", "LPT") for d in "123456789¹²³")}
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


def _long_chunks(master, seconds, fade_seconds):
    """長尺版を CHUNK フレームずつ返す。全体をメモリに置かない（10 分のステレオは float32 で約 200 MB）。"""
    m = len(master)
    n = max(int(seconds * SR), m)
    k = min(int(fade_seconds * SR), n)
    for start in range(0, n, CHUNK):
        idx = np.arange(start, min(start + CHUNK, n))
        block = master[idx % m].astype(np.float32)
        faded = idx >= n - k
        if faded.any():
            pos = (idx[faded] - (n - k)) / max(k - 1, 1)
            block[faded] *= (np.cos(pos * np.pi / 2) ** 2).astype(np.float32)[:, None]
        yield block


def long_version(master, seconds=LONG_SECONDS, fade_seconds=LONG_FADE_SECONDS):
    """ループを繰り返して seconds 秒（元が長ければ元の長さ）にし、最後の fade_seconds 秒をフェードアウトした配列。"""
    return np.concatenate(list(_long_chunks(master, seconds, fade_seconds)))


def _chunks(audio):
    for start in range(0, len(audio), CHUNK):
        yield audio[start:start + CHUNK]


def _write_chunked(path, chunks, **kwargs):
    """CHUNK フレームずつ書く（OGG・MP3 は大きな配列を一度に渡すと Windows でスタックオーバーフローで落ちる）。

    soundfile の失敗は、書けなかったファイルを示す日本語の OSError にする（CLI がエラーとして表示する）。
    """
    try:
        with sf.SoundFile(path, "w", SR, 2, **kwargs) as f:
            for block in chunks:
                f.write(block)
    except sf.LibsndfileError as e:
        raise OSError(f"{path} を書き出せませんでした: {e}") from e


def _remove(paths, message, log):
    """paths を消して、消せた名前を message に続けて 1 行ログに出す。消せなかったものもログに出して続け、そのパスを返す。"""
    removed, failed = [], []
    for p in paths:
        try:
            p.unlink(missing_ok=True)
            removed.append(p.name)
        except OSError as e:
            log(f"  {p.name} を消せませんでした: {e}")
            failed.append(p)
    if removed:
        log(f"  {message}: {', '.join(removed)}")
    return failed


def _write_mp3(path, chunks, log):
    """MP3 を soundfile で書く。書けなければ（MP3 に対応しない libsndfile、開けないファイル）ログに出して False。"""
    try:
        _write_chunked(path, chunks, format="MP3", subtype="MPEG_LAYER_III", compression_level=MP3_LEVEL, bitrate_mode="CONSTANT")
    except (OSError, ValueError, TypeError) as e:
        log(f"  {path.name} の書き出しに失敗しました（soundfile の MP3 対応とファイルの状態を確かめてください）: {e}")
        try:
            path.unlink(missing_ok=True)
        except OSError as e2:
            log(f"  {path.name} を消せませんでした: {e2}")
        return False
    return True


def _write_ogg(path, master, loop):
    """OGG Vorbis を書き、ループする曲には LOOPSTART=0 と LOOPLENGTH=<サンプル数> のタグを付ける。"""
    _write_chunked(path, _chunks(master), format="OGG", subtype="VORBIS")
    if not loop:
        return
    try:
        from mutagen import MutagenError
        from mutagen.oggvorbis import OggVorbis
    except ImportError as e:
        raise OSError("OGG のループ情報を書く mutagen が入っていません。./setup.ps1 をもう一度実行してください") from e
    try:
        tags = OggVorbis(path)
        tags["LOOPSTART"] = "0"
        tags["LOOPLENGTH"] = str(len(master))
        tags.save()
    except MutagenError as e:
        raise OSError(f"{path} にループ情報を書けませんでした: {e}") from e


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
    今回作らない形式（と書き出しに失敗した MP3）の古いファイルは out/ から消す。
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
    tried = set()
    if "ogg" in wants:
        _write_ogg(paths["ogg"], master, loop)
        written["ogg"] = paths["ogg"]
    if make_mp3:
        tried.add("mp3")
        if _write_mp3(paths["mp3"], _chunks(master), log):
            written["mp3"] = paths["mp3"]
            if loop:
                log(MP3_GAP_NOTE)
    if loop and "long" in wants:
        long = (master, LONG_SECONDS, LONG_FADE_SECONDS)
        _write_chunked(paths["long_wav"], _long_chunks(*long), format="WAV", subtype="PCM_16")
        written["long_wav"] = paths["long_wav"]
        if make_mp3:
            tried.add("long_mp3")
            if _write_mp3(paths["long_mp3"], _long_chunks(*long), log):
                written["long_mp3"] = paths["long_mp3"]

    stale = [p for kind, p in paths.items() if kind not in written and kind not in tried and p.is_file()]
    _remove(stale, "今回は作らない形式の古い書き出しを片付けました", log)
    return written


def _stem_base(name):
    """パート名 → out/stems/ のファイル名の元（拡張子なし）。

    フォルダーの区切りなどファイル名に使えない文字は _ にし、Windows の予約名（NUL、COM¹ など）には先頭に _ を付ける。
    """
    base = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" .") or "_"
    if base.split(".")[0].strip(" ").upper() in WINDOWS_RESERVED:
        base = f"_{base}"
    return base


def _same_as_any(path, others):
    """path が others のどれかと同じファイルか。大文字・小文字や 8.3 形式の短縮名の違いはファイルシステムに判断させる。"""
    for other in others:
        try:
            if os.path.samefile(path, other):
                return True
        except OSError:
            pass
    return False


def _pick_stem_path(folder, base, used, recorded, written):
    """base.wav（重なれば base_2.wav ...）のうち、使えるパスを返す。

    使えないのは、小文字にした名前が used（このレンダーのほかのステムと、記録に無い利用者のファイル）にあるもの、
    または既にあるファイルを開いてしまうもので、そのファイルが前回の記録（recorded）に無いか、このレンダーで
    書いたステム（written）であるもの（8.3 形式の短縮名などで別の名前から同じファイルに届く場合）。
    """
    stem, i = base, 2
    while True:
        path = folder / f"{stem}.wav"
        if path.name.lower() not in used and (
                not path.exists() or (_same_as_any(path, recorded) and not _same_as_any(path, written))):
            return path
        stem, i = f"{base}_{i}", i + 1


def _save_stem_record(record, files):
    """記録を一時ファイルに書いてから置き換える（途中で止まっても前の記録が残る）。"""
    tmp = record.with_name(record.name + ".tmp")
    tmp.write_text(json.dumps({"files": sorted(files)}, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, record)


def write_stems(folder, song, stems, *, log=print):
    """パートごとの音（音量と定位を掛ける前）を out/stems/<part>.wav（PCM_16）に書き、{part: Path} を返す。

    どれかのステムのピークが 1 を超えるときは、PCM_16 で切れないよう全パートに同じ減衰を掛ける（パート間の比は変えない）。
    このレンダーが書いたステムは build/stems_export.json に記録し、記録にあるもののうち、いまの曲に無いものだけを消す。
    利用者が置いたファイルには触らず、名前が重なればステムのほうを別名にする。消せなかったステムは記録に残し、次回また消す。
    """
    folder_out = folder / "out" / "stems"
    folder_out.mkdir(parents=True, exist_ok=True)
    record = folder / "build" / "stems_export.json"
    record.parent.mkdir(exist_ok=True)
    try:
        previous = json.loads(record.read_text(encoding="utf-8"))["files"]
    except (OSError, ValueError, KeyError, TypeError):
        previous = []
    recorded_names = {f for f in previous if isinstance(f, str) and Path(f).name == f}
    recorded = [folder_out / f for f in sorted(recorded_names) if (folder_out / f).is_file()]
    used = {p.name.lower() for p in folder_out.iterdir() if not _same_as_any(p, recorded)}
    names = [p["name"] for p in song["parts"] if p["name"] in stems]
    peak = max((float(np.abs(stems[n]).max()) for n in names if len(stems[n])), default=0.0)
    gain = np.float32(STEM_PEAK / peak) if peak > STEM_PEAK else np.float32(1.0)
    if gain < 1:
        log(f"  ステムのピークが {peak:.2f} なので、全パートを同じだけ {20 * np.log10(gain):.1f} dB 下げて書き出します")
    written = {}
    for name in names:
        path = _pick_stem_path(folder_out, _stem_base(name), used, recorded, written.values())
        used.add(path.name.lower())
        # 書く直前に記録する（途中で失敗しても、書きかけのファイルを次回自分のものとして扱える）
        recorded_names.add(path.name)
        _save_stem_record(record, recorded_names)
        try:
            _write_chunked(path, _chunks(stems[name] * gain), format="WAV", subtype="PCM_16")
        except OSError:
            if not path.exists():
                recorded_names.discard(path.name)
                _save_stem_record(record, recorded_names)
            raise
        written[name] = path
    stale = [p for p in recorded if not _same_as_any(p, written.values())]
    failed = _remove(stale, "いまの曲に無いパートのステムを片付けました", log)
    _save_stem_record(record, {p.name for p in written.values()} | {p.name for p in failed})
    return written
