import re
from unicodedata import normalize


HAN = r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af"
WORDS = re.compile(rf"([{HAN}]+)|((?:(?![{HAN}])[^\W_])+)")


def terms(text: str, *, query: bool = False) -> list[str]:
    tokens = []
    for match in WORDS.finditer(normalize("NFKC", text).casefold()):
        han, word = match.groups()
        if word is not None:
            if len(word) <= 96:
                tokens.append("w" + word.encode().hex())
        elif query and len(han) > 1:
            tokens.extend(f"b{ord(left):x}z{ord(right):x}" for left, right in zip(han, han[1:]))
        else:
            for index, character in enumerate(han):
                tokens.append(f"c{ord(character):x}")
                if index + 1 < len(han):
                    tokens.append(f"b{ord(character):x}z{ord(han[index + 1]):x}")
    return tokens
