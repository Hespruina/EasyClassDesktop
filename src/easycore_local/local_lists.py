"""本地名单存储（本地 EasyCore SQLite）与 TXT / Excel 导出。"""
import io
import json
import re
import zipfile
from datetime import datetime, timezone
from xml.sax.saxutils import escape as xml_escape

MAX_NAMES_COUNT = 1000
MAX_NAME_LENGTH = 20
MAX_LIST_NAME_LENGTH = 60


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def init_tables(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS local_lists (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            names_json TEXT NOT NULL DEFAULT '[]',
            genders_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )


def normalize_names(names):
    out = []
    seen = set()
    for raw in names or []:
        if not isinstance(raw, str):
            continue
        name = raw.strip()
        if not name or name in seen:
            continue
        if len(name) > MAX_NAME_LENGTH:
            name = name[:MAX_NAME_LENGTH]
        seen.add(name)
        out.append(name)
        if len(out) >= MAX_NAMES_COUNT:
            break
    return out


def normalize_genders(genders, count: int):
    source = genders if isinstance(genders, list) else []
    out = []
    for i in range(count):
        value = source[i] if i < len(source) else None
        out.append(value if value in ("male", "female") else None)
    return out


def _clean_list_name(name) -> str:
    text = str(name or "").strip()
    if not text:
        raise ValueError("名单名称不能为空")
    if len(text) > MAX_LIST_NAME_LENGTH:
        raise ValueError(f"名单名称不能超过 {MAX_LIST_NAME_LENGTH} 个字")
    return text


def _check_duplicate_name(conn, name: str, exclude_id=None):
    if exclude_id is None:
        row = conn.execute(
            "SELECT id FROM local_lists WHERE lower(name)=lower(?)", (name,)
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT id FROM local_lists WHERE lower(name)=lower(?) AND id<>?",
            (name, int(exclude_id)),
        ).fetchone()
    if row is not None:
        raise ValueError("已存在同名名单")


def _decode_list(row):
    try:
        names = json.loads(row["names_json"] or "[]")
    except Exception:
        names = []
    try:
        genders = json.loads(row["genders_json"] or "[]")
    except Exception:
        genders = []
    names = normalize_names(names)
    genders = normalize_genders(genders, len(names))
    return names, genders


def _row_to_detail(row, active_id):
    names, genders = _decode_list(row)
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "names": names,
        "genders": genders,
        "count": len(names),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "active": active_id is not None and int(row["id"]) == int(active_id),
    }


def list_lists(conn, active_id=None):
    rows = conn.execute(
        "SELECT * FROM local_lists ORDER BY updated_at DESC, id DESC"
    ).fetchall()
    out = []
    for row in rows:
        names, _genders = _decode_list(row)
        out.append(
            {
                "id": int(row["id"]),
                "name": row["name"],
                "count": len(names),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "active": active_id is not None and int(row["id"]) == int(active_id),
            }
        )
    return out


def get_list(conn, list_id, active_id=None):
    row = conn.execute("SELECT * FROM local_lists WHERE id=?", (int(list_id),)).fetchone()
    if row is None:
        return None
    return _row_to_detail(row, active_id)


def create_list(conn, name, names=None, genders=None, active_id=None):
    clean_name = _clean_list_name(name)
    _check_duplicate_name(conn, clean_name)
    norm_names = normalize_names(names)
    norm_genders = normalize_genders(genders, len(norm_names))
    now = now_iso()
    cur = conn.execute(
        "INSERT INTO local_lists(name, names_json, genders_json, created_at, updated_at) "
        "VALUES (?,?,?,?,?)",
        (
            clean_name,
            json.dumps(norm_names, ensure_ascii=False),
            json.dumps(norm_genders, ensure_ascii=False),
            now,
            now,
        ),
    )
    conn.commit()
    return get_list(conn, cur.lastrowid, active_id)


def update_list(conn, list_id, name=None, names=None, genders=None, active_id=None):
    row = conn.execute("SELECT * FROM local_lists WHERE id=?", (int(list_id),)).fetchone()
    if row is None:
        return None
    clean_name = row["name"]
    if name is not None:
        clean_name = _clean_list_name(name)
        _check_duplicate_name(conn, clean_name, exclude_id=list_id)
    old_names, old_genders = _decode_list(row)
    if names is not None:
        norm_names = normalize_names(names)
        if genders is not None:
            norm_genders = normalize_genders(genders, len(norm_names))
        else:
            gender_map = {}
            for idx, old_name in enumerate(old_names):
                if idx < len(old_genders) and old_genders[idx]:
                    gender_map[old_name] = old_genders[idx]
            norm_genders = [gender_map.get(n, None) for n in norm_names]
    else:
        norm_names = old_names
        norm_genders = normalize_genders(genders, len(norm_names)) if genders is not None else old_genders
    conn.execute(
        "UPDATE local_lists SET name=?, names_json=?, genders_json=?, updated_at=? WHERE id=?",
        (
            clean_name,
            json.dumps(norm_names, ensure_ascii=False),
            json.dumps(norm_genders, ensure_ascii=False),
            now_iso(),
            int(list_id),
        ),
    )
    conn.commit()
    return get_list(conn, list_id, active_id)


def delete_list(conn, list_id):
    cur = conn.execute("DELETE FROM local_lists WHERE id=?", (int(list_id),))
    conn.commit()
    return cur.rowcount > 0


def delete_lists(conn, ids):
    clean_ids = []
    for raw in ids or []:
        try:
            clean_ids.append(int(raw))
        except Exception:
            continue
    if not clean_ids:
        return 0
    placeholders = ",".join("?" for _ in clean_ids)
    cur = conn.execute(f"DELETE FROM local_lists WHERE id IN ({placeholders})", clean_ids)
    conn.commit()
    return cur.rowcount


# ==================== 导出 ====================


def export_txt(lists):
    if len(lists) == 1:
        return "\n".join(lists[0]["names"]) + ("\n" if lists[0]["names"] else "")
    parts = []
    for item in lists:
        parts.append(f"# {item['name']}")
        parts.extend(item["names"])
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def _col_letter(index: int) -> str:
    return "AB"[index] if index < 2 else "C"


def _sheet_name(name: str, used: set) -> str:
    base = re.sub(r"[\[\]:*?/\\]", "_", str(name or "名单")).strip() or "名单"
    base = base[:31]
    candidate = base
    i = 2
    while candidate.lower() in used:
        suffix = f"_{i}"
        candidate = base[: 31 - len(suffix)] + suffix
        i += 1
    used.add(candidate.lower())
    return candidate


def _cell_xml(ref: str, text: str, style: int = 0) -> str:
    text = str(text or "")
    style_attr = f' s="{style}"' if style else ""
    return (
        f'<c r="{ref}" t="inlineStr"{style_attr}><is>'
        f'<t xml:space="preserve">{xml_escape(text)}</t></is></c>'
    )


def _worksheet_xml(names, genders) -> str:
    rows = []
    header = (
        '<row r="1">'
        + _cell_xml("A1", "姓名", 1)
        + _cell_xml("B1", "性别", 1)
        + "</row>"
    )
    rows.append(header)
    for i, name in enumerate(names):
        gender = genders[i] if i < len(genders) else None
        gender_text = "男" if gender == "male" else ("女" if gender == "female" else "")
        row_num = i + 2
        rows.append(
            f'<row r="{row_num}">'
            + _cell_xml(f"A{row_num}", name)
            + _cell_xml(f"B{row_num}", gender_text)
            + "</row>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData>' + "".join(rows) + "</sheetData></worksheet>"
    )


def export_xlsx(lists) -> bytes:
    """生成最小可用 xlsx（每个名单一个工作表，含姓名 / 性别列）。"""
    used_names = set()
    sheet_names = []
    for item in lists:
        sheet_names.append(_sheet_name(item.get("name") or "名单", used_names))

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        overrides = [
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
        ]
        for idx in range(len(lists)):
            overrides.append(
                f'<Override PartName="/xl/worksheets/sheet{idx + 1}.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            )
        content_types = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            + "".join(overrides)
            + "</Types>"
        )
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/>'
            "</Relationships>",
        )
        sheets_xml = []
        rels_xml = []
        for idx, sheet_name in enumerate(sheet_names):
            rid = f"rId{idx + 1}"
            sheets_xml.append(
                f'<sheet name="{xml_escape(sheet_name)}" sheetId="{idx + 1}" r:id="{rid}"/>'
            )
            rels_xml.append(
                f'<Relationship Id="{rid}" '
                'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                f'Target="worksheets/sheet{idx + 1}.xml"/>'
            )
        styles_rid = f"rId{len(sheet_names) + 1}"
        rels_xml.append(
            f'<Relationship Id="{styles_rid}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
            'Target="styles.xml"/>'
        )
        workbook = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            "<sheets>" + "".join(sheets_xml) + "</sheets></workbook>"
        )
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(rels_xml)
            + "</Relationships>",
        )
        zf.writestr(
            "xl/styles.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
            '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
            '<fills count="2"><fill><patternFill patternType="none"/></fill>'
            '<fill><patternFill patternType="gray125"/></fill></fills>'
            '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>'
            '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
            "</styleSheet>",
        )
        for idx, item in enumerate(lists):
            names = item.get("names") or []
            genders = item.get("genders") or []
            zf.writestr(
                f"xl/worksheets/sheet{idx + 1}.xml",
                _worksheet_xml(names, genders),
            )
    return buf.getvalue()
