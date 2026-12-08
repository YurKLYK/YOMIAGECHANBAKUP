"""Conservative Hepburn-style romaji conversion for Japanese TTS."""

import re


_LATIN_WORD = re.compile(r"[A-Za-z]+(?:['’-][A-Za-z]+)*")
_SYLLABLES = {
    "kya": "きゃ", "kyu": "きゅ", "kyo": "きょ",
    "sha": "しゃ", "shu": "しゅ", "sho": "しょ",
    "sya": "しゃ", "syu": "しゅ", "syo": "しょ",
    "cha": "ちゃ", "chu": "ちゅ", "cho": "ちょ",
    "tya": "ちゃ", "tyu": "ちゅ", "tyo": "ちょ",
    "nya": "にゃ", "nyu": "にゅ", "nyo": "にょ",
    "hya": "ひゃ", "hyu": "ひゅ", "hyo": "ひょ",
    "mya": "みゃ", "myu": "みゅ", "myo": "みょ",
    "rya": "りゃ", "ryu": "りゅ", "ryo": "りょ",
    "gya": "ぎゃ", "gyu": "ぎゅ", "gyo": "ぎょ",
    "ja": "じゃ", "ju": "じゅ", "jo": "じょ",
    "jya": "じゃ", "jyu": "じゅ", "jyo": "じょ",
    "bya": "びゃ", "byu": "びゅ", "byo": "びょ",
    "pya": "ぴゃ", "pyu": "ぴゅ", "pyo": "ぴょ",
    "fa": "ふぁ", "fi": "ふぃ", "fe": "ふぇ", "fo": "ふぉ",
    "tsa": "つぁ", "tsi": "つぃ", "tse": "つぇ", "tso": "つぉ",
    "shi": "し", "chi": "ち", "tsu": "つ", "fu": "ふ",
    "ka": "か", "ki": "き", "ku": "く", "ke": "け", "ko": "こ",
    "sa": "さ", "si": "し", "su": "す", "se": "せ", "so": "そ",
    "ta": "た", "ti": "ち", "tu": "つ", "te": "て", "to": "と",
    "na": "な", "ni": "に", "nu": "ぬ", "ne": "ね", "no": "の",
    "ha": "は", "hi": "ひ", "hu": "ふ", "he": "へ", "ho": "ほ",
    "ma": "ま", "mi": "み", "mu": "む", "me": "め", "mo": "も",
    "ya": "や", "yu": "ゆ", "yo": "よ",
    "ra": "ら", "ri": "り", "ru": "る", "re": "れ", "ro": "ろ",
    "wa": "わ", "wo": "を",
    "ga": "が", "gi": "ぎ", "gu": "ぐ", "ge": "げ", "go": "ご",
    "za": "ざ", "zi": "じ", "zu": "ず", "ze": "ぜ", "zo": "ぞ",
    "da": "だ", "di": "ぢ", "du": "づ", "de": "で", "do": "ど",
    "ba": "ば", "bi": "び", "bu": "ぶ", "be": "べ", "bo": "ぼ",
    "pa": "ぱ", "pi": "ぴ", "pu": "ぷ", "pe": "ぺ", "po": "ぽ",
    "a": "あ", "i": "い", "u": "う", "e": "え", "o": "お",
}


def romaji_word_to_hiragana(word: str) -> str | None:
    """Return hiragana only when the entire word is valid romaji."""

    source = word.lower().replace("’", "'").replace("-", "")
    output = []
    index = 0
    while index < len(source):
        current = source[index]
        if current == "'":
            index += 1
            continue
        if (
            index + 1 < len(source)
            and current == source[index + 1]
            and current not in "aeioun"
        ):
            output.append("っ")
            index += 1
            continue
        if current == "n" and (
            index + 1 == len(source)
            or source[index + 1] == "'"
            or source[index + 1] not in "aeiouy"
        ):
            output.append("ん")
            index += 1
            continue
        for width in (3, 2, 1):
            kana = _SYLLABLES.get(source[index:index + width])
            if kana is not None:
                output.append(kana)
                index += width
                break
        else:
            return None
    return "".join(output) or None


def convert_romaji_words(text: str) -> str:
    """Convert pronounceable Latin words while preserving unknown English."""

    def replace(match: re.Match) -> str:
        original = match.group(0)
        return romaji_word_to_hiragana(original) or original

    return _LATIN_WORD.sub(replace, text)
