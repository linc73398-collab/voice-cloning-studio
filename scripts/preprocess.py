import re

import regex
from markdown_it import MarkdownIt


PARAGRAPH = MarkdownIt("commonmark").enable("table")
SENTENCE = re.compile(r'([。！？!?…]+|(?<![\dA-Za-z])\.|\.(?=\s|$)|[；;])([”’」』）》"]*)')
CLAUSE = re.compile(r'([，、：]|,(?!\d)|:(?!\d))([”’」』）》"]*)')


def split_at(text, pattern):
    start = 0
    for match in pattern.finditer(text):
        yield text[start:match.end()]
        start = match.end()
    if start < len(text):
        yield text[start:]


def paragraphs(text, markdown):
    if markdown:
        parts = []
        for token in PARAGRAPH.parse(text):
            if token.type != "inline":
                continue
            parts.append("".join(
                child.content if child.type in {"text", "code_inline"} else
                "\n" if child.type == "hardbreak" else " " if child.type == "softbreak" else ""
                for child in token.children or []
            ))
        text = "\n".join(parts)
    text = regex.sub(r"\p{Emoji_Presentation}|\p{Emoji}\uFE0F|[\u200b\u200d\ufeff]", "", text)
    return [re.sub(r"[^\S\n]+", " ", line).strip() for line in text.splitlines()
            if any(char.isalnum() for char in line)]


def segment(text, markdown=True, target=130, limit=200):
    result = []
    pending = ""
    for line in paragraphs(text, markdown):
        for sentence in split_at(line, SENTENCE):
            units = split_at(sentence, CLAUSE) if len(sentence) > limit else (sentence,)
            for unit in units:
                if pending and (len(pending) + len(unit) > limit or len(pending) >= target):
                    result.append(pending.strip())
                    pending = ""
                pending += unit
        if pending and not pending.endswith((" ", "。", "！", "？", "!", "?", ".", "；", ";")):
            pending += " "
    if pending.strip():
        if result and len(pending) < 35 and len(result[-1]) + len(pending) + 1 <= limit:
            result[-1] += " " + pending.strip()
        else:
            result.append(pending.strip())
    if not result:
        raise ValueError("文案没有可朗读的文字")
    return result
