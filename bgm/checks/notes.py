"""音符のチェック（build/notes.json・song・profile と楽器カタログだけを読む）。

チェックは @note_check("<id>") を付けた関数で書き、Tests/test_checks_notes.py で確かめる。
下の補助関数（音名、鳴っているパートの列挙、和音の最高音）は後続の音符チェックでも使う。
"""

import math
from itertools import pairwise

from ..instruments import SAMPLED
from ..structure import expand_form
from . import Issue, note_check

NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")

# しきい値（初版の仮の値。試聴と見本曲の結果を見て見直す）
MELODY_SPAN_MAX = 18            # メロディの最高音と最低音の差の上限（半音、1.5 オクターブ）
MELODY_LEAP = 12                # これ以上の上下を大きな跳躍とみなす（半音、1 オクターブ）
MELODY_LEAP_RATIO_MAX = 0.10    # 大きな跳躍が音の移動全体に占める割合の上限
MELODY_LEAP_MIN_COUNT = 2       # 短いメロディで 1 回の跳躍だけで警告しないための下限

# 度数で書くメロディ（phrases）の octave は基準オクターブ 4 に足して -1〜9 に収まる値だけが通る（theory.degree_to_midi）
DEGREE_OCTAVE_RANGE = (-5, 5)


# ---- 補助関数 ----

def note_name(midi):
    """MIDI 番号を音名にする（C4 = 60、シャープ表記）。

    小数（transpose: 0.5 など）は近い半音の名前に半音差を添える（108.5 -> "C8+0.5"）。範囲の端と同じ名前に見えないようにするため。
    """
    nearest = round(midi)
    name = f"{NAMES[nearest % 12]}{nearest // 12 - 1}"
    diff = round(midi - nearest, 6)  # notes.json の精度（小数第 6 位）まで出し、境界との差を消さない
    return f"{name}{diff:+.6g}" if diff else name


def is_melody(part):
    """メロディのパートか。role が melody のもののほか、role を書かない既存形式の melody という名前のパートも含む。"""
    role = part.get("role")
    return role == "melody" or (role is None and part.get("name") == "melody")


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def instrument_name(name):
    """楽器の日本語名（カタログに無ければ id のまま）。"""
    spec = SAMPLED.get(name)
    return spec["ja"] if spec else name


def instrument_range(name):
    """サンプル楽器の鳴らせる MIDI の範囲 (low, high)。合成音源など範囲の無い楽器は None。"""
    return SAMPLED.get(name, {}).get("range")


def sounding_parts(ctx):
    """実際に聞こえるパート（notes.json の part と song の part の組）を song の順に返す。

    mute のパート、volume が 0 のパート、どこかに solo があるときの solo でないパートは除く（mix と同じ判定。
    負の volume は位相が反転して混ざるので鳴っているとみなす）。
    """
    song_parts = {p.get("name"): p for p in ctx.song.get("parts", [])}
    solo = any(p.get("solo") for p in song_parts.values())
    for part in ctx.notes.get("parts", []):
        spec = song_parts.get(part["name"], {})
        volume = spec.get("volume", 0.8)
        if spec.get("mute") or (solo and not spec.get("solo")) or (_number(volume) and volume == 0):
            continue
        yield part, spec


def pitched_events(part):
    """音程のあるイベント（midi が数のもの。小数の移調も含む）だけを返す。"""
    return [e for e in part.get("events", []) if _number(e.get("midi"))]


def top_line(events):
    """同じ位置の音（和音）は最高音にして、時間順の (time, bar, midi) の列を返す。"""
    tops = {}
    for e in events:
        key = round(e["time"], 6)
        if key not in tops or e["midi"] > tops[key][2]:
            tops[key] = (e["time"], e["bar"], e["midi"])
    return [tops[k] for k in sorted(tops)]


def song_spans(song, bars):
    """form の出現ごとの (名前, 最初の小節, 最後の小節)。form の無い曲は曲全体を 1 つ（名前 None）で返す。"""
    if "form" in song and "sections" in song:
        try:
            return [(o["name"], o["start_bar"], o["start_bar"] + o["bars"] - 1) for o in expand_form(song)]
        except ValueError:
            pass  # 曲の検証は load_song の役目。ここでは曲全体で見る
    return [(None, 1, max(bars, 1))]


def _bars(values):
    return tuple(sorted(set(values)))


def _octave_hint(midis, low, high, octave, allowed=None, transpose=0):
    """その楽器で鳴らす音すべて（範囲内の音も）を範囲に入れる octave の値。今の octave に足して書く。

    1 オクターブ単位で動かしても収まらないとき、または allowed (min, max) が与えられ（度数のメロディ）、
    結果の octave がその外になるか移調前の音（実音 - transpose）が MIDI 0〜127 を外れるときは文で返す。
    """
    lowest, highest = min(midis), max(midis)

    def accepted(shift):
        if allowed is None:
            return True
        return (allowed[0] <= octave + shift <= allowed[1]
                and 0 <= lowest - transpose + 12 * shift and highest - transpose + 12 * shift <= 127)

    shifts = [s for s in range(math.ceil((low - lowest) / 12), math.floor((high - highest) / 12) + 1) if accepted(s)]
    if shifts:
        shift = min(shifts, key=abs)
        return f'"octave": {octave + shift}'
    return f"音の幅が {note_name(low)}〜{note_name(high)} に収まるように、高すぎる音と低すぎる音を書き直してください"


# ---- チェック ----

@note_check("range")
def check_range(ctx):
    """楽器の鳴らせる高さの外にある音（サンプルが無い音）。パートごとに 1 件の error。"""
    for part, spec in sounding_parts(ctx):
        if part.get("type") == "drums":
            continue
        octave = spec.get("octave", 0) if _number(spec.get("octave", 0)) else 0  # 絶対音パートは小数も受け付ける
        outside = {}  # 楽器 -> [(bar, midi)]
        for e in pitched_events(part):
            bounds = instrument_range(e.get("instrument"))
            if bounds and not bounds[0] <= e["midi"] <= bounds[1]:
                outside.setdefault(e["instrument"], []).append((e["bar"], e["midi"]))
        if not outside:
            continue
        phrases, hints, bars = [], [], []
        for inst, found in outside.items():
            low, high = instrument_range(inst)
            midis = sorted({m for _, m in found})
            high_out = [m for m in midis if m > high]
            low_out = [m for m in midis if m < low]
            kind = "高さ" if not low_out else "低さ" if not high_out else "高さ・低さ"
            phrases.append(f"{instrument_name(inst)}で鳴らせない{kind}の音があります"
                           f"（{', '.join(note_name(m) for m in midis)}。鳴らせるのは {note_name(low)}〜{note_name(high)}）")
            played = [e["midi"] for e in pitched_events(part) if e.get("instrument") == inst]
            allowed = DEGREE_OCTAVE_RANGE if "phrases" in spec else None
            transpose = spec.get("transpose", 0) if _number(spec.get("transpose", 0)) else 0
            hints.append(_octave_hint(played, low, high, octave, allowed, transpose))
            bars.extend(b for b, _ in found)
        yield Issue(level="error", check="range", part=part["name"], bars=_bars(bars),
                    message="、".join(phrases), hint=" / ".join(dict.fromkeys(hints)))


@note_check("melody_range")
def check_melody_range(ctx):
    """メロディの音域が広すぎる（form の出現ごと）、または大きな跳躍が多い（曲全体）。条件ごとに 1 件の warning。"""
    for part, _ in sounding_parts(ctx):
        if not is_melody(part) or part.get("type") == "drums":
            continue
        line = top_line(pitched_events(part))
        if len(line) < 2:
            continue
        # 幅は form の出現（セクション）ごとに見る。variation の octave_up などで A を 1 オクターブ上げた A' を
        # 並べるのは意図した変化なので、曲全体の最高音と最低音の差では警告しない（#81）。
        wide = []  # (幅, 名前, 最低音, 最高音, 最初の小節, 最後の小節)
        for name, first, last in song_spans(ctx.song, ctx.notes.get("bars", 0)):
            midis = [m for _, b, m in line if first <= b <= last]
            span = round(max(midis) - min(midis), 6) if midis else 0  # 小数の移調の浮動小数点誤差を吸収する
            if span > MELODY_SPAN_MAX:
                wide.append((span, name, min(midis), max(midis), first, last))
        if wide:
            span, name, lowest, highest, _, _ = max(wide, key=lambda w: w[0])
            where = f"{name} の中で" if name is not None else ""
            more = f"（ほかに {len(wide) - 1} か所）" if len(wide) > 1 else ""
            yield Issue(level="warning", check="melody_range", part=part["name"],
                        bars=_bars(b for *_, first, last in wide for b in range(first, last + 1)),
                        message=f"メロディの音域が{where} {span} 半音（{note_name(lowest)}〜{note_name(highest)}）あり、"
                                f"{MELODY_SPAN_MAX} 半音（1.5 オクターブ）を超えています{more}",
                        hint="いちばん高い音か低い音のあたりを 1 オクターブ動かして、音域を狭めてください")
        path = line + line[:1] if ctx.notes.get("loop") else line  # ループでは末尾から先頭への移動も数える
        leaps = [(b, round(abs(m - prev), 6)) for (_, _, prev), (_, b, m) in pairwise(path)
                 if round(abs(m - prev), 6) >= MELODY_LEAP]
        moves = len(path) - 1
        if len(leaps) >= MELODY_LEAP_MIN_COUNT and len(leaps) / moves > MELODY_LEAP_RATIO_MAX:
            yield Issue(level="warning", check="melody_range", part=part["name"], bars=_bars(b for b, _ in leaps),
                        message=f"1 オクターブ以上の跳躍が {len(leaps)} 回あり、音の移動 {moves} 回の "
                                f"{round(100 * len(leaps) / moves)}% を占めています",
                        hint="跳躍の先の音を 1 オクターブ動かして、となりの音に近づけてください")
