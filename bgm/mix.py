"""mix / master 段階: パートを混ぜ、用途（profile）に合わせて仕上げの音量をそろえる。

契約は docs/design/phase2-pipeline.md の 1 節、決めた値と対象は同じ記録の「Mix (#79)」。
フィルターは loudness.k_weight と同じく、バイクアッドの厳密な周波数応答を FFT で掛ける（scipy は使わない）。
ループする曲のステムは fold_loop 済みなので、輪として（巡回で）掛け、つなぎ目で途切れないようにする。
"""

import math

import numpy as np

from .loudness import integrated_lufs
from .paths import SR
from .render import _is_drums, pan_gains

# ---- 仮の値（フェーズ 2 の試聴で調整する） ----
PEAK_CEILING_DB = -1.0          # サンプルピークの上限。目標 LUFS に届かなくてもここを超えない（リミッターは使わない）
LOW_CUT_HZ = 120.0              # 低音の整理: 2 次のハイパス（バターワース）
LOW_CUT_Q = 1 / math.sqrt(2)
LOW_CUT_ROLES = ("melody", "chords", "arrange")   # role がこれで、ドラムでないパートだけに掛ける
VOICE_BAND_HZ = 2000.0          # 声の帯域: 1〜4 kHz の中心（幾何平均）に置くピーキング
VOICE_BAND_Q = 2 / 3            # 帯域幅 2 オクターブ（1〜4 kHz）
VOICE_BAND_DB = -3.0
VOICE_BAND_ROLES = ("chords", "arrange", "rhythm")
DEFAULT_PAN = {"bass": 0.0, "melody": 0.0, "rhythm": 0.0, "chords": -0.3, "arrange": 0.3}
PAN_SPREAD = 0.2                # 同じ役割の 2 つめ以降を既定値から 0.2 ずつ外へ・内へ交互にずらす
CENTERED_ROLES = ("bass", "melody")   # 仕様 5.4: いくつあっても中央（ずらさない）
DEFAULT_VOLUME = 0.8
END_FADE_SECONDS = 0.05
LUFS_TOLERANCE = 0.05           # 掛けたあとで測り直し、目標とのずれがこれ以下になるまで補正する
LUFS_MAX_PASSES = 4             # 測り直しの上限回数（ゲートを通る区間が変わる入力でも有限で止める）


def _role(part):
    """パートの役割。role がないドラムは rhythm とみなす。文字列でない role は役割なしとして扱う。"""
    role = part.get("role")
    if not isinstance(role, str):
        role = None
    if role is None and _is_drums(part):
        return "rhythm"
    return role


def default_pans(song):
    """pan を書いていないパートの既定値 {パート名: pan}。書いたパートは含めない。

    同じ役割の k 番目（曲の parts の順、pan を書いたパートも数える）は、既定値から
    PAN_SPREAD × ceil(k/2) だけ、k が奇数なら外側へ、偶数なら内側へずらす（中央の役割は右を外側とする）。
    bass と melody は何パートあっても中央（仕様 5.4）。役割がない、または表にない役割のパートも中央。
    """
    pans, seen = {}, {}
    for part in song["parts"]:
        role = _role(part)
        k = seen.get(role, 0)
        seen[role] = k + 1
        if "pan" in part:
            continue
        base = DEFAULT_PAN.get(role)
        if base is None or role in CENTERED_ROLES:
            pans[part["name"]] = base or 0.0
            continue
        outward = -1.0 if base < 0 else 1.0
        step = PAN_SPREAD * math.ceil(k / 2) * (1 if k % 2 else -1)
        pans[part["name"]] = round(max(-1.0, min(1.0, base + outward * step)), 6)
    return pans


def _highpass(f0, q, sr):
    k = math.tan(math.pi * f0 / sr)
    a0 = 1 + k / q + k * k
    return ([1 / a0, -2 / a0, 1 / a0], [1.0, 2 * (k * k - 1) / a0, (1 - k / q + k * k) / a0])


def _peaking(f0, q, gain_db, sr):
    """RBJ のピーキング EQ。"""
    a = 10 ** (gain_db / 40)
    w0 = 2 * math.pi * f0 / sr
    alpha = math.sin(w0) / (2 * q)
    cos = math.cos(w0)
    a0 = 1 + alpha / a
    return ([(1 + alpha * a) / a0, -2 * cos / a0, (1 - alpha * a) / a0], [1.0, -2 * cos / a0, (1 - alpha / a) / a0])


def _filter(x, biquads, ring, sr=SR):
    """バイクアッドを直列に掛けた信号 (n, ch) を返す。ring が真なら長さ n の輪として巡回で掛ける。"""
    n = len(x)
    if n == 0 or not biquads:
        return x
    size = n if ring else 1 << (n + sr - 1).bit_length()
    z = np.exp(-2j * np.pi * np.fft.rfftfreq(size))
    h = np.ones_like(z)
    for b, a in biquads:
        h *= (b[0] + b[1] * z + b[2] * z * z) / (a[0] + a[1] * z + a[2] * z * z)
    spec = np.fft.rfft(np.asarray(x, np.float64), size, axis=0) * h[:, None]
    return np.fft.irfft(spec, size, axis=0)[:n].astype(np.float32)


def part_filters(part, profile, sr=SR):
    """パートに掛けるバイクアッドの一覧（低音の整理、声の帯域の順）。"""
    role = _role(part)
    biquads = []
    if role in LOW_CUT_ROLES and not _is_drums(part):
        biquads.append(_highpass(LOW_CUT_HZ, LOW_CUT_Q, sr))
    if profile.voice_band and role in VOICE_BAND_ROLES:
        biquads.append(_peaking(VOICE_BAND_HZ, VOICE_BAND_Q, VOICE_BAND_DB, sr))
    return biquads


def mix_stems(song, stems, profile):
    """低音の整理・声の帯域・volume・pan（書いていなければ役割の既定値）・mute・solo を反映して混ぜた float32 (n, 2) を返す。"""
    n = max(len(a) for a in stems.values())
    mix = np.zeros((n, 2), np.float32)
    solo = [p for p in song["parts"] if p.get("solo")]
    pans = default_pans(song)
    for part in song["parts"]:
        if part.get("mute") or (solo and not part.get("solo")):
            continue
        a = _filter(stems[part["name"]], part_filters(part, profile), ring=song["loop"])
        gl, gr = pan_gains(part.get("pan", pans.get(part["name"], 0.0)))
        mix[:len(a)] += a * (np.array([gl, gr], np.float32) * np.float32(part.get("volume", DEFAULT_VOLUME)))
    return mix


def finish(song, mixed, profile):
    """ループしない曲は先に終わりをフェードし、その音の積分ラウドネスを profile.lufs に合わせる。

    サンプルピークが PEAK_CEILING_DB を超えるなら超えない所まで下げる（リミッターは使わない）。
    絶対ゲート（-70 LUFS）を通る区間は音量で変わるので、掛けたあとで測り直して補正する（測定は最大 LUFS_MAX_PASSES 回）。
    元の音量では測れない（全区間がゲート未満の）入力は、まずピークを PEAK_CEILING_DB にそろえてから測る。
    無音や短くてそれでも測れない入力はピークをそろえたまま。最後に master.gain_db の減衰だけを掛ける。
    """
    mix = mixed
    if not song["loop"]:
        fade = min(len(mix), int(END_FADE_SECONDS * SR))
        mix[-fade:] *= np.linspace(1, 0, fade, dtype=np.float32)[:, None]
    peak = float(np.abs(mix).max()) if mix.size else 0.0
    gain = 1.0
    if peak > 0:
        limit = 10 ** (PEAK_CEILING_DB / 20) / peak
        gain = min(gain, limit)   # 元から目標に合っていてもピークの上限は守る
        lufs = integrated_lufs(mix * np.float32(gain))
        if not math.isfinite(lufs):
            gain = limit
            lufs = integrated_lufs(mix * np.float32(gain))
        for _ in range(LUFS_MAX_PASSES):
            if not math.isfinite(lufs) or abs(lufs - profile.lufs) <= LUFS_TOLERANCE:
                break
            corrected = min(gain * 10 ** ((profile.lufs - lufs) / 20), limit)
            if corrected == gain:
                break
            gain = corrected
            lufs = integrated_lufs(mix * np.float32(gain))
    gain *= 10 ** (min(0, song["master"]["gain_db"]) / 20)
    mix *= np.float32(gain)
    return mix, {"gain": float(gain)}
