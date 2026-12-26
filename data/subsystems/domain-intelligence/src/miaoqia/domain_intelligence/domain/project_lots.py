"""Pure domain policy for lot-key canonicalization, title-echo detection, and single-lot collapse.

Zero database or subsystem imports (R5 pure).
"""
from __future__ import annotations

import re

from miaoqia.sdk import canon as _canon
from miaoqia.sdk.fingerprint import (
    dice_3gram,
    extract_explicit_lot_key,
    is_footnote_or_junk_lot_key,
    normalize_core_title,
)

_LOT_ID_RE = re.compile(r"^lot_[0-9A-HJKMNP-TV-Z]{26}$")
PLACEHOLDER_LOT_NAME_RE = re.compile(
    r"^(?:默认(?:标[包段])?|标[包段]?\s*[1一]|第[1一]标[包段]?|包\s*[1一]|分包\s*[1一]|本项目|全部|无|/|—|-)$"
)
_JUNK_LOT_NAME_PREFIX_RE = re.compile(r"^[□■☑✓√¨£￡]")
_JUNK_LOT_NAME_CLAUSE_RE = re.compile(
    r"^(?:允许进口|不允许进口|不接受进口|接受进口|是否允许进口|专门面向|非专门面向|是否专门面向|中标(?:人|供应商)|成交供应商|投标人)"
    r"|(?:严格按合同约定|按招标文件要求|响应招标文件|详见(?:招标|采购|磋商|谈判)?文件|详见附件|未提供不分包声明)"
)

_LOT_TOKEN_MAP = {
    "一": "1", "Ⅰ": "1", "二": "2", "Ⅱ": "2", "三": "3", "Ⅲ": "3",
    "四": "4", "Ⅳ": "4", "五": "5", "Ⅴ": "5", "六": "6", "Ⅵ": "6",
    "七": "7", "Ⅶ": "7", "八": "8", "Ⅷ": "8", "九": "9", "Ⅸ": "9",
    "十": "10", "Ⅹ": "10",
}
_CANON_LOT_KEY_RE = re.compile(
    r"^(?:第\s*)?([0-9一二三四五六七八九十ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+)\s*(?:采购包|合同包|品目包|子包|标段|标包|分包|包件|标项|包)?$"
    r"|^(?:采购包|合同包|品目包|子包|标段|标包|分包|包件|标项|包)\s*([0-9A-Za-z一二三四五六七八九十ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]+)$"
    r"|^([A-Za-z0-9_-]+)(?:采购包|合同包|品目包|子包|标段|标包|分包|包件|标项|包)$"
)

UNPARTITIONED_LOT_KEYS = frozenset({
    "1",
    "0",
    "all",
    "default",
    "lot-default",
    "unpartitioned",
    "默认",
    "无",
    "不分包",
    "不分标段",
    "整包",
    "本项目",
})


class LotKeyCanonicalizer:
    """Normalizes notice lot keys and prevents single-lot title-echo keys from fragmenting stages."""

    UNPARTITIONED_LOT_KEYS = UNPARTITIONED_LOT_KEYS

    @staticmethod
    def normalize_lot_num(raw: str) -> str:
        s = raw.strip().upper()
        if s in _LOT_TOKEN_MAP:
            return _LOT_TOKEN_MAP[s]
        if s.isdigit():
            return str(int(s))
        if len(s) >= 2 and s[0] == "十":
            return "1" + (_LOT_TOKEN_MAP.get(s[1:], s[1:]) if len(s) == 2 else s[1:])
        if len(s) == 2 and s[1] == "十" and s[0] in _LOT_TOKEN_MAP:
            return _LOT_TOKEN_MAP[s[0]] + "0"
        return s

    @classmethod
    def canonical_lot_key(cls, raw_key: object) -> str:
        s = _canon.to_halfwidth_ascii(str(raw_key or "").strip()).strip()
        if not s or s.lower() in UNPARTITIONED_LOT_KEYS:
            return "1"
        s = re.sub(r"^(?:№|#|no\.?)\s*", "", s, flags=re.IGNORECASE).strip()
        if not s or s.lower() in UNPARTITIONED_LOT_KEYS:
            return "1"
        if s.startswith("phase:") and "|sub:" not in s:
            return f"phase:{cls.normalize_lot_num(s.split(':', 1)[1])}"
        if s.startswith("zone:") and "|sub:" not in s:
            return f"zone:{cls.normalize_lot_num(s.split(':', 1)[1])}"
        if s.startswith(("sub:", "phase:", "zone:")) or "|sub:" in s:
            return s
        if s.startswith(("seg:", "lot:", "code:")):
            s = s.split(":", 1)[1].strip()
        m = _CANON_LOT_KEY_RE.fullmatch(s)
        if m:
            tok = m.group(1) or m.group(2) or m.group(3)
            return cls.normalize_lot_num(tok)
        for sep in ("-", "_"):
            if sep in s:
                pref, tail = s.rsplit(sep, 1)
                pref_s, tail_s = pref.strip(), tail.strip()
                if (
                    len(pref_s) >= 10
                    and tail_s.isascii()
                    and tail_s.isdigit()
                    and 1 <= len(tail_s) <= 2
                    and 1 <= int(tail_s) <= 99
                    and any(ch.isascii() and ch.isalpha() for ch in pref_s)
                    and any(ch.isascii() and ch.isdigit() for ch in pref_s)
                ):
                    return str(int(tail_s))
        return s.upper() if re.fullmatch(r"[A-Za-z0-9_-]+", s) else s

    @staticmethod
    def is_valid_lot_name(val: str) -> bool:
        s = val.strip()
        return bool(
            s
            and not PLACEHOLDER_LOT_NAME_RE.fullmatch(s)
            and not _canon.is_junk_lot_name(s)
            and not _JUNK_LOT_NAME_PREFIX_RE.match(s)
            and not _JUNK_LOT_NAME_CLAUSE_RE.search(s)
        )

    @staticmethod
    def is_confirmed_notice_lot(lot: dict, total_lots: int) -> bool:
        lot_key = str(lot.get("lot_key") or "1").strip() or "1"
        if is_footnote_or_junk_lot_key(lot_key):
            return False
        if total_lots > 1:
            return True
        if lot_key.lower() not in UNPARTITIONED_LOT_KEYS:
            return True
        lot_id = lot.get("lot_id")
        if isinstance(lot_id, str) and _LOT_ID_RE.fullmatch(lot_id):
            return True
        name = lot.get("name")
        name_val = name.get("value") if isinstance(name, dict) else None
        if isinstance(name_val, str):
            trimmed = name_val.strip()
            if trimmed and not PLACEHOLDER_LOT_NAME_RE.fullmatch(trimmed):
                return True
        return False

    @staticmethod
    def is_unpartitioned_or_title_echo_lot_key(
        lot_key: object,
        *,
        notice_title: str | None = None,
        project_title: str | None = None,
        total_lots: int = 1,
    ) -> bool:
        """Return True when lot_key represents the whole unpartitioned project (e.g., default/title echo)."""
        s = _canon.to_halfwidth_ascii(str(lot_key or "").strip()).strip()
        if not s or s.lower() in UNPARTITIONED_LOT_KEYS:
            return True
        if total_lots != 1:
            return False
        if extract_explicit_lot_key(s) is not None:
            return False
        lk_core = normalize_core_title(s)
        if not lk_core:
            return False
        for ref_title in (notice_title, project_title):
            if not isinstance(ref_title, str) or not ref_title.strip():
                continue
            ref_core = normalize_core_title(ref_title)
            if not ref_core:
                continue
            if lk_core == ref_core:
                return True
            if len(lk_core) >= 8 and len(ref_core) >= 8 and (lk_core in ref_core or ref_core in lk_core or dice_3gram(lk_core, ref_core) >= 0.85):
                return True
        return False

    @classmethod
    def should_collapse_to_single_lot(
        cls,
        round_members: list[dict],
        *,
        any_multi_lot: bool,
        split_by_title: bool,
        project_title: str | None = None,
    ) -> bool:
        """Return True when a round only contains unpartitioned/title-echo single lots."""
        if any_multi_lot or split_by_title:
            return False
        saw_single_lot = False
        for m in round_members:
            if not isinstance(m, dict):
                continue
            m_lots = [l for l in (m.get("lots") or ()) if isinstance(l, dict)]
            if len(m_lots) > 1:
                return False
            if len(m_lots) == 1:
                saw_single_lot = True
                l0 = m_lots[0]
                m_title = (m.get("title") or {}).get("value") if isinstance(m.get("title"), dict) else None
                if not cls.is_unpartitioned_or_title_echo_lot_key(
                    l0.get("lot_key"),
                    notice_title=m_title,
                    project_title=project_title,
                    total_lots=1,
                ):
                    return False
        return saw_single_lot

    @classmethod
    def should_preserve_lot1_award(cls, lot_key: object, existing_lot_keys: list | tuple) -> bool:
        """Return True when an unnumbered/Lot-1 award should be preserved alongside distinct sibling lots."""
        if cls.canonical_lot_key(lot_key) != "1":
            return False
        return any(
            (other_k := cls.canonical_lot_key(k)) and other_k != "1"
            for k in existing_lot_keys
        )
