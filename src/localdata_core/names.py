"""姓名清洗、拼音排序与音节索引（桌面本地数据核自研实现）。"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List

import pypinyin

_CJK_START, _CJK_END = "\u4e00", "\u9fff"

MAX_NAMES_PER_TASK = 1000
MAX_NAME_LENGTH = 30
MAX_TASK_NAME_LENGTH = 60
MAX_LIST_ITEMS = 1000
MIN_LIST_NAME_LENGTH = 1
MAX_LIST_NAME_LENGTH = 20


def _is_cjk(ch: str) -> bool:
    return _CJK_START <= ch <= _CJK_END


def initials_of(text: str) -> str:
    """姓名每个字取拼音首字母（汉字取拼音首字母，拉丁字母转大写，其它忽略）。"""
    out: List[str] = []
    for ch in text or "":
        if _is_cjk(ch):
            py = pypinyin.pinyin(ch, style=pypinyin.FIRST_LETTER)
            if py and py[0]:
                out.append(py[0][0].upper())
        elif ch.isalpha():
            out.append(ch.upper())
    return "".join(out) if out else (text or "")


def first_letter_of(text: str) -> str:
    if not text:
        return "#"
    ch = text[0]
    if _is_cjk(ch):
        py = pypinyin.pinyin(ch, style=pypinyin.FIRST_LETTER)
        if py and py[0]:
            return py[0][0].upper()
        return "#"
    if ch.isalpha():
        return ch.upper()
    return "#"


def name_sort_key(name: str):
    text = (name or "").strip()
    return ("".join(pypinyin.lazy_pinyin(text)).lower(), text.lower())


def name_length(text: str) -> float:
    """按“字”加权：汉字/全角等按 1 计，半角 ASCII 按 0.5 计。"""
    total = 0.0
    for ch in text or "":
        total += 0.5 if ord(ch) < 128 else 1.0
    return total


def list_name_ok(name: str) -> bool:
    length = name_length(name)
    return MIN_LIST_NAME_LENGTH <= length <= MAX_LIST_NAME_LENGTH


def build_roster(raw_names: Iterable[Any], *,
                 max_names: int = MAX_NAMES_PER_TASK,
                 max_len: int = MAX_NAME_LENGTH) -> Dict[str, Any]:
    """清洗姓名列表并按拼音生成 namesData / groupedByLetter / availableLetters。"""
    cleaned: List[str] = []
    seen = set()
    for raw in raw_names or []:
        if not isinstance(raw, str):
            continue
        name = raw.strip()[:max_len]
        if not name or name in seen:
            continue
        seen.add(name)
        cleaned.append(name)
        if len(cleaned) >= max_names:
            break
    if not cleaned:
        raise ValueError("名单为空，请至少添加一个姓名")

    items = [
        {"name": name, "firstLetter": first_letter_of(name), "initials": initials_of(name)}
        for name in cleaned
    ]
    items.sort(key=lambda it: (it["firstLetter"], it["initials"]))
    grouped: Dict[str, List[Dict[str, str]]] = {}
    for it in items:
        grouped.setdefault(it["firstLetter"], []).append(it)
    return {
        "namesData": items,
        "groupedByLetter": grouped,
        "availableLetters": sorted(grouped.keys()),
    }


def roster_names(roster: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    for item in (roster or {}).get("namesData") or []:
        if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"]:
            out.append(item["name"])
    return out
