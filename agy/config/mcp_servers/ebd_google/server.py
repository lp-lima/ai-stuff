#!/usr/bin/env python3
"""
Local MCP stdio server (`ebd-google`) for EBD Google Docs & Google Drive workflows.

Reuses the existing Service Account credentials for Google Docs/Drive read/edit
and delegates personal-Drive file duplication (`files.copy` for Teleprompter)
to a lightweight Google Apps Script Web App configured in `apps_script_secret.json`.
"""

import hashlib
import json
import os
import re
import sys
import tempfile
import unicodedata
import zipfile
import zlib
from typing import Any, Dict, List, Optional, Tuple

import requests
from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
CREDENTIALS_PATH = "/home/lp-lima/.gemini/skills/import-nubank-expenses/assets/credentials.json"
COURSES_REGISTRY_PATH = "/mnt/c/Users/lplim/repos/revisao_ebd/cursos_registrados.json"
APPS_SCRIPT_SECRET_PATH = os.path.join(SERVER_DIR, "apps_script_secret.json")
DOWNLOADS_DIR = "/mnt/c/Users/lplim/Downloads"

SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/documents",
]

_SESSION: Optional[AuthorizedSession] = None


def get_session() -> AuthorizedSession:
    global _SESSION
    if _SESSION is None:
        creds = service_account.Credentials.from_service_account_file(
            CREDENTIALS_PATH, scopes=SCOPES
        )
        _SESSION = AuthorizedSession(creds)
    return _SESSION


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(c for c in nfkd if not unicodedata.combining(c))


def norm_key(text: str) -> str:
    return re.sub(r"\s+", " ", strip_accents(text).lower().strip())


def extract_doc_id(url_or_id: str) -> str:
    if not url_or_id:
        return ""
    m = re.search(r"/document/d/([a-zA-Z0-9_-]+)", url_or_id)
    return m.group(1) if m else url_or_id.strip()


def load_courses_registry() -> Dict[str, Any]:
    if not os.path.exists(COURSES_REGISTRY_PATH):
        raise FileNotFoundError(f"Registro de cursos não encontrado: {COURSES_REGISTRY_PATH}")
    with open(COURSES_REGISTRY_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def resolve_course(course_query: str) -> Tuple[str, Dict[str, Any]]:
    registry = load_courses_registry()
    q = norm_key(course_query)
    if not q:
        raise ValueError("Nome do curso vazio.")

    # Exact normalized key match
    for k, v in registry.items():
        if norm_key(k) == q:
            return k, v

    # Substring match against key or canva_folder_path or path basename
    candidates = []
    for k, v in registry.items():
        nk = norm_key(k)
        npath = norm_key(os.path.basename(v.get("path", "")))
        ncanva = norm_key(v.get("canva_folder_path") or "")
        if q in nk or nk in q or q in npath or (ncanva and q in ncanva):
            candidates.append((k, v))

    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        # Prefer shortest key containing query or exact token match
        candidates.sort(key=lambda item: len(item[0]))
        return candidates[0]

    raise ValueError(
        f"Curso '{course_query}' não encontrado em {COURSES_REGISTRY_PATH}. "
        f"Cursos disponíveis: {list(registry.keys())}"
    )


def fetch_doc(doc_id: str) -> Dict[str, Any]:
    s = get_session()
    resp = s.get(f"https://docs.googleapis.com/v1/documents/{doc_id}?includeTabsContent=true")
    if resp.status_code != 200:
        raise RuntimeError(f"Erro ao acessar Google Doc {doc_id} ({resp.status_code}): {resp.text}")
    return resp.json()


def get_tab_by_title(doc: Dict[str, Any], tab_title: str) -> Optional[Dict[str, Any]]:
    target = norm_key(tab_title)
    for t in doc.get("tabs", []):
        title = t.get("tabProperties", {}).get("title", "")
        if norm_key(title) == target:
            return t
    return None


def paragraph_plain_text(p: Dict[str, Any]) -> str:
    parts = []
    for el in p.get("elements", []):
        tr = el.get("textRun")
        if tr:
            parts.append(tr.get("content", ""))
    return "".join(parts)


def paragraph_clean_text(p: Dict[str, Any]) -> str:
    # Replace vertical tabs (soft line breaks inside a paragraph) with space, strip trailing newline
    raw = paragraph_plain_text(p)
    raw = raw.replace("\v", " ").replace("\r", "")
    return re.sub(r"[ \t]+", " ", raw).strip()


def parse_lesson_num_from_heading(text: str) -> Optional[int]:
    m = re.match(r"^\s*Aula\s+0*(\d+)\b", text, re.IGNORECASE)
    return int(m.group(1)) if m else None


def find_lessons_in_tab(tab: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return ordered list of lesson slices found via HEADING_1 in a tab."""
    body = tab.get("documentTab", {}).get("body", {}).get("content", [])
    lessons = []
    for idx, el in enumerate(body):
        if "paragraph" not in el:
            continue
        p = el["paragraph"]
        st = p.get("paragraphStyle", {}).get("namedStyleType", "NORMAL_TEXT")
        if st != "HEADING_1":
            continue
        txt = paragraph_clean_text(p)
        if not txt:
            continue
        num = parse_lesson_num_from_heading(txt)
        if num is not None:
            lessons.append({"lesson_num": num, "title": txt, "body_idx": idx})
        elif norm_key(txt).startswith("introducao ao curso"):
            lessons.append({"lesson_num": 0, "title": txt, "body_idx": idx})

    # Compute end body_idx for each lesson
    for i, item in enumerate(lessons):
        item["end_body_idx"] = lessons[i + 1]["body_idx"] if i + 1 < len(lessons) else len(body)
    return lessons


def resolve_active_tab(
    doc: Dict[str, Any], lesson_num: int, requested_tab: str = "auto"
) -> Tuple[Dict[str, Any], str, Optional[int], str]:
    """
    Resolve which tab (`Revisada` or `Tmp`) should be used for `lesson_num`.
    Rule:
      - Inspect `Revisada`: find highest lesson_num and set of lesson numbers present.
      - If requested_tab != "auto", use that explicit tab.
      - Otherwise, if `lesson_num` is already in `Revisada` (including matching the last lesson),
        use `Revisada` so existing comments are preserved.
      - Otherwise use `Tmp`.
    """
    rev_tab = get_tab_by_title(doc, "Revisada")
    tmp_tab = get_tab_by_title(doc, "Tmp")

    rev_lessons = find_lessons_in_tab(rev_tab) if rev_tab else []
    rev_nums = [x["lesson_num"] for x in rev_lessons]
    rev_last = max(rev_nums) if rev_nums else None

    req = norm_key(requested_tab or "auto")
    if req != "auto":
        explicit = get_tab_by_title(doc, requested_tab)
        if not explicit:
            avail = [t.get("tabProperties", {}).get("title") for t in doc.get("tabs", [])]
            raise ValueError(f"Aba '{requested_tab}' não encontrada. Abas disponíveis: {avail}")
        tname = explicit["tabProperties"]["title"]
        return explicit, tname, rev_last, f"Aba '{tname}' selecionada explicitamente."

    if rev_tab and lesson_num in rev_nums:
        return (
            rev_tab,
            "Revisada",
            rev_last,
            f"Aula {lesson_num:02d} já está na aba 'Revisada' (última aula lá: {rev_last:02d}); usando 'Revisada' para preservar comentários e formatação.",
        )

    if not tmp_tab:
        raise ValueError(
            f"Aula {lesson_num:02d} não encontrada na aba 'Revisada' (última aula: {rev_last}) "
            f"e a aba 'Tmp' não existe no documento."
        )

    # Check if Tmp has content
    tmp_body = tmp_tab.get("documentTab", {}).get("body", {}).get("content", [])
    has_text = any(
        "paragraph" in el and paragraph_clean_text(el["paragraph"])
        for el in tmp_body
    )
    if not has_text:
        raise ValueError(
            f"Aula {lesson_num:02d} não está na aba 'Revisada' (última aula: {rev_last}) e a aba 'Tmp' está vazia."
        )

    return (
        tmp_tab,
        "Tmp",
        rev_last,
        f"Última aula na 'Revisada' é {rev_last if rev_last is not None else 'nenhuma'} (≠ {lesson_num:02d}); usando aba 'Tmp'.",
    )


def get_lesson_elements(
    tab: Dict[str, Any], tab_name: str, lesson_num: int
) -> List[Dict[str, Any]]:
    body = tab.get("documentTab", {}).get("body", {}).get("content", [])
    lessons = find_lessons_in_tab(tab)

    for item in lessons:
        if item["lesson_num"] == lesson_num:
            return body[item["body_idx"] : item["end_body_idx"]]

    # If in Tmp and there's only one lesson or no explicit matching number check
    if norm_key(tab_name) == "tmp":
        if lessons:
            found_nums = [x["lesson_num"] for x in lessons]
            raise ValueError(
                f"A aba 'Tmp' contém a(s) aula(s) {found_nums}, não a Aula {lesson_num:02d}."
            )
        # Fallback: return all body elements if Tmp has content without HEADING_1
        return body

    found_nums = [x["lesson_num"] for x in lessons]
    raise ValueError(
        f"Aula {lesson_num:02d} não encontrada na aba '{tab_name}'. Aulas encontradas: {found_nums}"
    )


def render_paragraph_markdown(p: Dict[str, Any], lists_map: Dict[str, Any], list_counters: Dict[str, int]) -> Optional[str]:
    clean = paragraph_clean_text(p)
    if not clean:
        return None

    style = p.get("paragraphStyle", {}).get("namedStyleType", "NORMAL_TEXT")

    # Build inline formatted text
    parts = []
    for el in p.get("elements", []):
        tr = el.get("textRun")
        if not tr:
            continue
        content = tr.get("content", "").replace("\v", " ").replace("\r", "")
        if content == "\n":
            continue
        content = content.rstrip("\n")
        if not content:
            continue
        ts = tr.get("textStyle", {})
        bold = bool(ts.get("bold"))
        italic = bool(ts.get("italic"))
        # Do not wrap pure whitespace in markdown emphasis
        if content.strip() and style == "NORMAL_TEXT":
            lead = content[: len(content) - len(content.lstrip())]
            trail = content[len(content.rstrip()) :]
            core = content.strip()
            if bold and italic:
                content = f"{lead}***{core}***{trail}"
            elif bold:
                content = f"{lead}**{core}**{trail}"
            elif italic:
                content = f"{lead}*{core}*{trail}"
        parts.append(content)

    line = re.sub(r"[ \t]+", " ", "".join(parts)).strip()
    if not line:
        return None

    if style == "HEADING_1":
        return f"# {line}"
    if style == "HEADING_2":
        return f"## {line}"
    if style == "HEADING_3":
        return f"### {line}"

    bullet = p.get("bullet")
    if bullet:
        lid = bullet.get("listId", "")
        glyph_type = (
            lists_map.get(lid, {})
            .get("listProperties", {})
            .get("nestingLevels", [{}])[0]
            .get("glyphType", "")
        )
        if glyph_type == "DECIMAL":
            list_counters[lid] = list_counters.get(lid, 0) + 1
            return f"{list_counters[lid]}. {line}"
        return f"- {line}"

    return line


def extract_theme_and_ref(title_full: str) -> Tuple[str, str]:
    """Extract clean theme and trailing scripture reference from 'Aula 06: Tema (Fp 3.12-21)'."""
    s = re.sub(r"^\s*Aula\s+0*\d+\s*[:–-]\s*", "", title_full, flags=re.IGNORECASE).strip()
    ref = ""
    m = re.search(r"\(([^()]+)\)\s*$", s)
    if m:
        ref = m.group(1).strip()
        s = s[: m.start()].strip()
    return s, ref


def parse_key_verse(text: str) -> Optional[Dict[str, str]]:
    """Detect and parse key verse paragraph like '“Texto...” (1 Pedro 2.11)'."""
    m = re.search(r"\(([^()]{2,50})\)\s*$", text.strip())
    if not m:
        return None
    ref = m.group(1).strip()
    # Must look like a Bible reference (contains a digit)
    if not re.search(r"\d", ref):
        return None
    verse_raw = text[: m.start()].strip()
    # Usually wrapped in quotes or relatively short opening verse
    if not (verse_raw.startswith(("“", '"', "'", "«")) or len(verse_raw) < 600):
        return None
    verse_clean = verse_raw.strip('“”"\'«» ')
    return {
        "full_text": text.strip(),
        "verse_text": verse_clean,
        "reference": ref,
    }


def classify_special_section(heading_text: str) -> Optional[str]:
    nk = norm_key(heading_text)
    if nk.startswith("ideia central"):
        return "ideia_central"
    if "reflexao" in nk and "pergunta" in nk:
        return "perguntas_reflexao"
    if "discussao" in nk and "pergunta" in nk:
        return "perguntas_discussao"
    if "tarefa" in nk and "casa" in nk:
        return "tarefas_de_casa"
    return None


def parse_lesson_structure(
    elements: List[Dict[str, Any]], lists_map: Dict[str, Any]
) -> Dict[str, Any]:
    title_full = ""
    key_verse: Optional[Dict[str, str]] = None
    introduction: List[str] = []
    topics: List[Dict[str, Any]] = []
    ideia_central_paras: List[str] = []
    perguntas_reflexao: List[str] = []
    perguntas_discussao: List[str] = []
    tarefas_de_casa: List[str] = []

    current_section: str = "intro"  # "intro", "topic", or special key
    current_topic: Optional[Dict[str, Any]] = None
    md_lines: List[str] = []
    list_counters: Dict[str, int] = {}

    for el in elements:
        if "paragraph" not in el:
            continue
        p = el["paragraph"]
        st = p.get("paragraphStyle", {}).get("namedStyleType", "NORMAL_TEXT")
        clean = paragraph_clean_text(p)
        md_line = render_paragraph_markdown(p, lists_map, list_counters)
        if md_line:
            md_lines.append(md_line)

        if not clean:
            continue

        if st == "HEADING_1":
            if not title_full:
                title_full = clean
            continue

        if st == "HEADING_2":
            special = classify_special_section(clean)
            if special:
                current_section = special
                current_topic = None
            else:
                current_section = "topic"
                current_topic = {
                    "index": len(topics) + 1,
                    "title": clean,
                    "paragraphs": [],
                }
                topics.append(current_topic)
            continue

        # Normal text / bullet / H3
        if current_section == "intro":
            if key_verse is None and not introduction:
                kv = parse_key_verse(clean)
                if kv:
                    key_verse = kv
                    continue
            introduction.append(clean)
        elif current_section == "topic" and current_topic is not None:
            current_topic["paragraphs"].append(clean)
        elif current_section == "ideia_central":
            ideia_central_paras.append(clean)
        elif current_section == "perguntas_reflexao":
            perguntas_reflexao.append(re.sub(r"^\d+\.\s*", "", clean))
        elif current_section == "perguntas_discussao":
            perguntas_discussao.append(re.sub(r"^\d+\.\s*", "", clean))
        elif current_section == "tarefas_de_casa":
            tarefas_de_casa.append(re.sub(r"^\d+\.\s*", "", clean))

    for t in topics:
        t["paragraph_count"] = len(t["paragraphs"])

    theme, scripture_ref = extract_theme_and_ref(title_full)
    return {
        "title_full": title_full,
        "theme": theme,
        "scripture_ref": scripture_ref,
        "key_verse": key_verse,
        "introduction": introduction,
        "topics": topics,
        "ideia_central": "\n\n".join(ideia_central_paras),
        "perguntas_reflexao": perguntas_reflexao,
        "perguntas_discussao": perguntas_discussao,
        "tarefas_de_casa": tarefas_de_casa,
        "markdown": "\n\n".join(md_lines) + "\n",
    }


def resolve_local_lesson_md_path(
    course_dir: str, course_display_name: str, lesson_num: int
) -> str:
    """Find existing Aula XX *.md in course_dir or build canonical filename."""
    os.makedirs(course_dir, exist_ok=True)
    pattern = re.compile(rf"^Aula\s+0*{lesson_num}\b.*\.md$", re.IGNORECASE)
    for fname in sorted(os.listdir(course_dir)):
        if pattern.match(fname):
            return os.path.join(course_dir, fname)
    clean_course = re.sub(r"^Apostila\s*[-–:]\s*", "", course_display_name, flags=re.IGNORECASE).strip()
    return os.path.join(course_dir, f"Aula {lesson_num:02d} - {clean_course}.md")


def get_parent_folder_id(file_id: str) -> str:
    s = get_session()
    r = s.get(
        f"https://www.googleapis.com/drive/v3/files/{file_id}",
        params={"fields": "id,name,parents", "supportsAllDrives": "true"},
    )
    if r.status_code != 200:
        raise RuntimeError(f"Erro ao obter pasta pai no Drive ({r.status_code}): {r.text}")
    parents = r.json().get("parents", [])
    if not parents:
        raise RuntimeError(f"Arquivo {file_id} não possui pasta pai visível no Google Drive.")
    return parents[0]


def list_drive_children(folder_id: str, mime_type: Optional[str] = None) -> List[Dict[str, Any]]:
    s = get_session()
    q = f"'{folder_id}' in parents and trashed=false"
    if mime_type:
        q += f" and mimeType='{mime_type}'"
    r = s.get(
        "https://www.googleapis.com/drive/v3/files",
        params={
            "q": q,
            "fields": "files(id,name,mimeType)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "pageSize": 100,
        },
    )
    if r.status_code != 200:
        raise RuntimeError(f"Erro ao listar pasta {folder_id} no Drive ({r.status_code}): {r.text}")
    return r.json().get("files", [])


def find_sibling_folder(apostila_doc_id: str, keyword: str) -> Dict[str, Any]:
    parent_id = get_parent_folder_id(apostila_doc_id)
    folders = list_drive_children(parent_id, mime_type="application/vnd.google-apps.folder")
    kw = norm_key(keyword)
    for f in folders:
        if kw in norm_key(f["name"]):
            return f
    names = [f["name"] for f in folders]
    raise FileNotFoundError(
        f"Nenhuma subpasta contendo '{keyword}' encontrada ao lado da apostila. Pastas disponíveis: {names}"
    )


# ---------------------------------------------------------------------------
# Tool Implementations
# ---------------------------------------------------------------------------


def tool_list_courses(_args: Dict[str, Any]) -> Dict[str, Any]:
    return {"registry_path": COURSES_REGISTRY_PATH, "courses": load_courses_registry()}


def tool_read_lesson(args: Dict[str, Any]) -> Dict[str, Any]:
    course_key, course_info = resolve_course(args["course"])
    lesson_num = int(args["lesson_num"])
    requested_tab = args.get("tab", "auto")
    save_local_md = bool(args.get("save_local_md", False))

    doc_url = course_info.get("google_doc")
    if not doc_url:
        raise ValueError(
            f"O curso '{course_key}' não possui 'google_doc' configurado em {COURSES_REGISTRY_PATH}."
        )
    doc_id = extract_doc_id(doc_url)
    doc = fetch_doc(doc_id)

    tab, active_tab, rev_last, reason = resolve_active_tab(doc, lesson_num, requested_tab)
    elements = get_lesson_elements(tab, active_tab, lesson_num)
    lists_map = tab.get("documentTab", {}).get("lists", {})
    parsed = parse_lesson_structure(elements, lists_map)

    local_md_path = None
    if save_local_md and course_info.get("path"):
        local_md_path = resolve_local_lesson_md_path(
            course_info["path"], doc.get("title", course_key), lesson_num
        )
        with open(local_md_path, "w", encoding="utf-8") as f:
            f.write(parsed["markdown"])

    tab_id = tab["tabProperties"]["tabId"]
    return {
        "course": course_key,
        "doc_title": doc.get("title", ""),
        "doc_id": doc_id,
        "doc_url": f"https://docs.google.com/document/d/{doc_id}/edit?tab={tab_id}",
        "lesson_num": lesson_num,
        "is_course_intro": (lesson_num == 0 or len(parsed["topics"]) == 0),
        "active_tab": active_tab,
        "revisada_last_lesson": rev_last,
        "resolution_reason": reason,
        "local_course_dir": course_info.get("path"),
        "canva_folder_id": course_info.get("canva_folder_id"),
        "canva_folder_path": course_info.get("canva_folder_path"),
        "local_md_path": local_md_path,
        **parsed,
    }


def tool_read_guidelines(args: Dict[str, Any]) -> Dict[str, Any]:
    course_key, course_info = resolve_course(args["course"])
    lesson_num = int(args["lesson_num"])

    doc_url = course_info.get("google_doc")
    if not doc_url:
        raise ValueError(f"O curso '{course_key}' não possui 'google_doc' configurado.")
    apostila_id = extract_doc_id(doc_url)

    dir_folder = find_sibling_folder(apostila_id, "diretriz")
    docs = list_drive_children(dir_folder["id"], mime_type="application/vnd.google-apps.document")
    if not docs:
        raise FileNotFoundError(
            f"Nenhum Google Doc encontrado na pasta '{dir_folder['name']}'."
        )
    # Prefer doc whose name includes diretriz/ementa
    dir_file = next(
        (d for d in docs if "diretriz" in norm_key(d["name"]) or "ementa" in norm_key(d["name"])),
        docs[0],
    )
    dir_doc = fetch_doc(dir_file["id"])

    # If lesson_num == 0, read Ementa tab (or first tab)
    if lesson_num == 0:
        ementa_tab = get_tab_by_title(dir_doc, "Ementa") or dir_doc["tabs"][0]
        body = ementa_tab["documentTab"]["body"]["content"]
        paras = [paragraph_clean_text(el["paragraph"]) for el in body if "paragraph" in el]
        paras = [p for p in paras if p]
        return {
            "course": course_key,
            "lesson_num": 0,
            "doc_id": dir_file["id"],
            "doc_title": dir_doc.get("title", dir_file["name"]),
            "doc_url": f"https://docs.google.com/document/d/{dir_file['id']}/edit",
            "tab": ementa_tab["tabProperties"]["title"],
            "raw_text": "\n\n".join(paras),
        }

    dir_tab = get_tab_by_title(dir_doc, "Diretrizes") or dir_doc["tabs"][0]
    body = dir_tab["documentTab"]["body"]["content"]
    lessons = find_lessons_in_tab(dir_tab)
    target = next((x for x in lessons if x["lesson_num"] == lesson_num), None)
    if not target:
        avail = [x["lesson_num"] for x in lessons]
        raise ValueError(
            f"Diretrizes da Aula {lesson_num:02d} não encontradas em '{dir_doc.get('title')}'. Aulas encontradas: {avail}"
        )

    slice_els = body[target["body_idx"] : target["end_body_idx"]]
    direcao = ""
    versiculo_chave = ""
    introducao = ""
    topicos: List[Dict[str, str]] = []
    cur_topic_title: Optional[str] = None
    raw_lines: List[str] = []

    for el in slice_els:
        if "paragraph" not in el:
            continue
        p = el["paragraph"]
        st = p.get("paragraphStyle", {}).get("namedStyleType", "NORMAL_TEXT")
        txt = paragraph_clean_text(p)
        if not txt:
            continue
        if st == "HEADING_1":
            raw_lines.append(f"# {txt}")
            continue
        if st == "HEADING_2":
            raw_lines.append(f"## {txt}")
            if norm_key(txt).startswith("versiculo-chave:") or norm_key(txt).startswith("versiculo chave:"):
                versiculo_chave = txt.split(":", 1)[1].strip().replace(":", ".")
                cur_topic_title = None
            else:
                cur_topic_title = txt
            continue

        raw_lines.append(txt)
        if cur_topic_title:
            # Append to existing topic if multiple paragraphs under same H2
            if topicos and topicos[-1]["title"] == cur_topic_title:
                topicos[-1]["guidelines"] += "\n\n" + txt
            else:
                topicos.append({"title": cur_topic_title, "guidelines": txt})
        elif not versiculo_chave and not direcao:
            direcao = txt
        elif versiculo_chave and not introducao:
            introducao = re.sub(r"^Introdu[çc][ãa]o:\s*", "", txt, flags=re.IGNORECASE)
        elif introducao:
            introducao += "\n\n" + txt

    return {
        "course": course_key,
        "lesson_num": lesson_num,
        "doc_id": dir_file["id"],
        "doc_title": dir_doc.get("title", dir_file["name"]),
        "doc_url": f"https://docs.google.com/document/d/{dir_file['id']}/edit?tab={dir_tab['tabProperties']['tabId']}",
        "tab": dir_tab["tabProperties"]["title"],
        "lesson_title": target["title"],
        "direcao": direcao,
        "versiculo_chave": versiculo_chave,
        "introducao": introducao,
        "topicos": topicos,
        "raw_text": "\n\n".join(raw_lines),
    }


def _collect_paragraph_run_map(p: Dict[str, Any]) -> Tuple[str, List[int]]:
    """
    Build the paragraph's textRun string AND a parallel list mapping each Python
    character index `i` to its exact UTF-16 document index in Google Docs.
    Non-textRun elements (like pageBreak) are skipped cleanly without shifting indices.
    """
    chars: List[str] = []
    doc_indices: List[int] = []
    for elem in p.get("elements", []):
        tr = elem.get("textRun")
        if not tr:
            continue
        content = tr.get("content", "")
        cur_u16 = elem.get("startIndex", 0)
        for ch in content:
            chars.append(ch)
            doc_indices.append(cur_u16)
            cur_u16 += utf16_len(ch)
    return "".join(chars), doc_indices


def tool_apply_lesson_edits(args: Dict[str, Any]) -> Dict[str, Any]:
    course_key, course_info = resolve_course(args["course"])
    lesson_num = int(args["lesson_num"])
    replacements = args.get("replacements") or []
    requested_tab = args.get("tab", "auto")
    update_local_md = bool(args.get("update_local_md", False))

    doc_url = course_info.get("google_doc")
    if not doc_url:
        raise ValueError(f"O curso '{course_key}' não possui 'google_doc' configurado.")
    doc_id = extract_doc_id(doc_url)
    doc = fetch_doc(doc_id)

    tab, active_tab, rev_last, reason = resolve_active_tab(doc, lesson_num, requested_tab)
    tab_id = tab["tabProperties"]["tabId"]
    elements = get_lesson_elements(tab, active_tab, lesson_num)

    edits: List[Tuple[int, int, str, str, int]] = []
    counts = {i: 0 for i in range(len(replacements))}

    for el in elements:
        if "paragraph" not in el:
            continue
        p = el["paragraph"]
        raw_txt, idx_map = _collect_paragraph_run_map(p)
        if not raw_txt.strip():
            continue

        p_edits = []
        for idx_r, item in enumerate(replacements):
            old_t = item.get("old", "")
            new_t = item.get("new", "")
            if not old_t or old_t == new_t:
                continue
            pos = 0
            while True:
                found = raw_txt.find(old_t, pos)
                if found == -1:
                    break
                end_char = found + len(old_t) - 1
                abs_start = idx_map[found]
                abs_end = idx_map[end_char] + utf16_len(raw_txt[end_char])
                p_edits.append((abs_start, abs_end, old_t, new_t, idx_r))
                pos = found + len(old_t)

        # Avoid overlapping edits within the same paragraph
        p_edits.sort(key=lambda x: (x[0], -(x[1] - x[0])))
        last_end = -1
        for ed in p_edits:
            if ed[0] >= last_end:
                edits.append(ed)
                last_end = ed[1]
                counts[ed[4]] += 1

    requests_payload: List[Dict[str, Any]] = []
    if edits:
        # Reverse order by startIndex so earlier indices stay valid
        edits.sort(key=lambda x: x[0], reverse=True)
        for abs_start, abs_end, _old_t, new_t, _idx_r in edits:
            new_u16 = utf16_len(new_t)
            # Insert at abs_start + 1 to inherit exact inline textStyle of first replaced char
            if abs_end > abs_start + 1 and new_u16 > 0:
                requests_payload.append(
                    {
                        "insertText": {
                            "location": {"index": abs_start + 1, "tabId": tab_id},
                            "text": new_t,
                        }
                    }
                )
                requests_payload.append(
                    {
                        "deleteContentRange": {
                            "range": {
                                "startIndex": abs_start + 1 + new_u16,
                                "endIndex": abs_end + new_u16,
                                "tabId": tab_id,
                            }
                        }
                    }
                )
                requests_payload.append(
                    {
                        "deleteContentRange": {
                            "range": {
                                "startIndex": abs_start,
                                "endIndex": abs_start + 1,
                                "tabId": tab_id,
                            }
                        }
                    }
                )
            else:
                if new_u16 > 0:
                    requests_payload.append(
                        {
                            "insertText": {
                                "location": {"index": abs_start, "tabId": tab_id},
                                "text": new_t,
                            }
                        }
                    )
                requests_payload.append(
                    {
                        "deleteContentRange": {
                            "range": {
                                "startIndex": abs_start + new_u16,
                                "endIndex": abs_end + new_u16,
                                "tabId": tab_id,
                            }
                        }
                    }
                )

        s = get_session()
        upd = s.post(
            f"https://docs.googleapis.com/v1/documents/{doc_id}:batchUpdate",
            json={"requests": requests_payload},
        )
        if upd.status_code != 200:
            raise RuntimeError(
                f"Erro ao aplicar edições no Google Docs ({upd.status_code}): {upd.text}"
            )

    local_md_path = None
    if update_local_md and course_info.get("path"):
        fresh_doc = fetch_doc(doc_id)
        fresh_tab = get_tab_by_title(fresh_doc, active_tab)
        fresh_els = get_lesson_elements(fresh_tab, active_tab, lesson_num)
        fresh_lists = fresh_tab.get("documentTab", {}).get("lists", {})
        parsed = parse_lesson_structure(fresh_els, fresh_lists)
        local_md_path = resolve_local_lesson_md_path(
            course_info["path"], fresh_doc.get("title", course_key), lesson_num
        )
        with open(local_md_path, "w", encoding="utf-8") as f:
            f.write(parsed["markdown"])

    details = []
    unmatched = []
    for i, item in enumerate(replacements):
        c = counts[i]
        details.append({"old": item.get("old", ""), "new": item.get("new", ""), "occurrences": c})
        if c == 0:
            unmatched.append(item.get("old", ""))

    return {
        "status": "ok",
        "course": course_key,
        "lesson_num": lesson_num,
        "active_tab": active_tab,
        "resolution_reason": reason,
        "doc_url": f"https://docs.google.com/document/d/{doc_id}/edit?tab={tab_id}",
        "total_occurrences_applied": sum(counts.values()),
        "unmatched_replacements": unmatched,
        "details": details,
        "local_md_path": local_md_path,
    }


def _build_rich_append_requests(
    src_elements: List[Dict[str, Any]],
    src_lists: Dict[str, Any],
    dest_tab_id: str,
    insert_index: int,
    prepend_page_break: bool = False,
    preserve_full_styles: bool = False,
) -> Tuple[List[Dict[str, Any]], int]:
    """
    Build Google Docs batchUpdate requests to append rich paragraphs (headings,
    lists/bullets, bold/italic/underline/links, and optionally full paragraph/font
    formatting such as alignment, indentation, spacing, and fontSize) starting at
    `insert_index`.
    """
    reqs: List[Dict[str, Any]] = []
    cur = insert_index

    # Extract clean paragraph specs
    para_specs = []
    for el in src_elements:
        if "paragraph" not in el:
            continue
        p = el["paragraph"]
        runs = []
        full_text_parts = []
        for elem in p.get("elements", []):
            tr = elem.get("textRun")
            if not tr:
                continue
            content = tr.get("content", "")
            if not content:
                continue
            ts = tr.get("textStyle", {})
            runs.append((content, ts))
            full_text_parts.append(content)
        full_text = "".join(full_text_parts)
        if not full_text:
            continue
        if not full_text.endswith("\n"):
            full_text += "\n"
            runs.append(("\n", {}))

        ps = p.get("paragraphStyle", {})
        named_style = ps.get("namedStyleType", "NORMAL_TEXT")
        bullet = p.get("bullet")
        list_preset = None
        list_id = None
        if bullet:
            list_id = bullet.get("listId", "")
            glyph = (
                src_lists.get(list_id, {})
                .get("listProperties", {})
                .get("nestingLevels", [{}])[0]
                .get("glyphType", "")
            )
            list_preset = (
                "NUMBERED_DECIMAL_ALPHA_ROMAN"
                if glyph == "DECIMAL"
                else "BULLET_DISC_CIRCLE_SQUARE"
            )

        para_specs.append(
            {
                "text": full_text,
                "runs": runs,
                "named_style": named_style,
                "paragraph_style": ps,
                "list_id": list_id,
                "list_preset": list_preset,
            }
        )

    # Drop leading/trailing empty paragraphs
    while para_specs and not para_specs[0]["text"].strip():
        para_specs.pop(0)
    while para_specs and not para_specs[-1]["text"].strip():
        para_specs.pop()

    if not para_specs:
        return [], cur

    # Insert full text in one insertText call so indices are 100% deterministic
    combined_text = "".join(sp["text"] for sp in para_specs)
    combined_u16 = utf16_len(combined_text)
    reqs.append(
        {
            "insertText": {
                "location": {"index": cur, "tabId": dest_tab_id},
                "text": combined_text,
            }
        }
    )
    # Explicitly strip any inherited bullets across the appended range before re-applying lists only where needed
    reqs.append(
        {
            "deleteParagraphBullets": {
                "range": {
                    "startIndex": cur,
                    "endIndex": cur + combined_u16,
                    "tabId": dest_tab_id,
                }
            }
        }
    )

    p_override_keys = (
        "alignment",
        "direction",
        "spaceAbove",
        "spaceBelow",
        "lineSpacing",
        "spacingMode",
        "indentFirstLine",
        "indentStart",
        "indentEnd",
        "keepLinesTogether",
        "keepWithNext",
        "pageBreakBefore",
    )
    t_style_keys = (
        ("bold", "italic", "underline", "strikethrough", "link", "foregroundColor", "backgroundColor", "fontSize", "weightedFontFamily")
        if preserve_full_styles
        else ("bold", "italic", "underline", "strikethrough", "link", "foregroundColor")
    )

    # Track paragraph ranges for paragraph styles, inline text styles, and list grouping
    p_cursor = cur
    list_runs: List[Tuple[int, int, str]] = []  # (start, end, preset)
    cur_list_group = None  # (list_id, preset, start, end)

    for idx_p, sp in enumerate(para_specs):
        p_len = utf16_len(sp["text"])
        p_start = p_cursor
        p_end = p_cursor + p_len

        # 1. Apply namedStyleType first (resets defaults cleanly)
        is_heading = sp["named_style"].startswith("HEADING_") and bool(sp["text"].strip())
        p_style_obj: Dict[str, Any] = {"namedStyleType": sp["named_style"]}
        fields = ["namedStyleType"]
        if is_heading:
            # Never allow a section/lesson heading to sit orphaned at the bottom of a page
            p_style_obj["keepWithNext"] = True
            p_style_obj["keepLinesTogether"] = True
            fields.extend(["keepWithNext", "keepLinesTogether"])
        if idx_p == 0 and prepend_page_break:
            p_style_obj["pageBreakBefore"] = True
            fields.append("pageBreakBefore")

        reqs.append(
            {
                "updateParagraphStyle": {
                    "range": {
                        "startIndex": p_start,
                        "endIndex": p_end,
                        "tabId": dest_tab_id,
                    },
                    "paragraphStyle": p_style_obj,
                    "fields": ",".join(fields),
                }
            }
        )

        # 2. Apply explicit paragraph overrides (alignment, indents, spacing) when preserve_full_styles=True
        if preserve_full_styles:
            src_ps = sp["paragraph_style"]
            ov_obj: Dict[str, Any] = {}
            ov_fields: List[str] = []
            for key in p_override_keys:
                if key in src_ps:
                    # Skip indent overrides on list items (bullets manage their own indent)
                    if sp["list_id"] and key in ("indentFirstLine", "indentStart"):
                        continue
                    # Never insert a blank page 1 in Tmp when the lesson starts with pageBreakBefore in Revisada
                    if idx_p == 0 and not prepend_page_break and key == "pageBreakBefore":
                        continue
                    # Never downgrade headings to keepWithNext=False or keepLinesTogether=False
                    if is_heading and key in ("keepWithNext", "keepLinesTogether") and not src_ps[key]:
                        continue
                    ov_obj[key] = src_ps[key]
                    ov_fields.append(key)
            if is_heading:
                ov_obj["keepWithNext"] = True
                ov_obj["keepLinesTogether"] = True
                if "keepWithNext" not in ov_fields:
                    ov_fields.append("keepWithNext")
                if "keepLinesTogether" not in ov_fields:
                    ov_fields.append("keepLinesTogether")
            if ov_fields:
                reqs.append(
                    {
                        "updateParagraphStyle": {
                            "range": {
                                "startIndex": p_start,
                                "endIndex": p_end,
                                "tabId": dest_tab_id,
                            },
                            "paragraphStyle": ov_obj,
                            "fields": ",".join(ov_fields),
                        }
                    }
                )

        # 3. Inline text styles
        r_cursor = p_start
        for content, ts in sp["runs"]:
            r_len = utf16_len(content)
            r_start = r_cursor
            r_end = r_cursor + r_len
            r_cursor = r_end
            if not content.strip():
                continue
            style_update: Dict[str, Any] = {}
            t_fields: List[str] = []
            for key in t_style_keys:
                if key in ts:
                    style_update[key] = ts[key]
                    t_fields.append(key)
            if t_fields:
                reqs.append(
                    {
                        "updateTextStyle": {
                            "range": {
                                "startIndex": r_start,
                                "endIndex": r_end,
                                "tabId": dest_tab_id,
                            },
                            "textStyle": style_update,
                            "fields": ",".join(t_fields),
                        }
                    }
                )

        # 4. Group contiguous list items sharing the same list_id so numbering stays 1, 2, 3
        if sp["list_id"] and sp["list_preset"]:
            if cur_list_group and cur_list_group[0] == sp["list_id"]:
                cur_list_group = (
                    cur_list_group[0],
                    cur_list_group[1],
                    cur_list_group[2],
                    p_end,
                )
            else:
                if cur_list_group:
                    list_runs.append((cur_list_group[2], cur_list_group[3], cur_list_group[1]))
                cur_list_group = (sp["list_id"], sp["list_preset"], p_start, p_end)
        else:
            if cur_list_group:
                list_runs.append((cur_list_group[2], cur_list_group[3], cur_list_group[1]))
                cur_list_group = None

        p_cursor = p_end

    if cur_list_group:
        list_runs.append((cur_list_group[2], cur_list_group[3], cur_list_group[1]))

    for l_start, l_end, preset in list_runs:
        reqs.append(
            {
                "createParagraphBullets": {
                    "range": {
                        "startIndex": l_start,
                        "endIndex": l_end,
                        "tabId": dest_tab_id,
                    },
                    "bulletPreset": preset,
                }
            }
        )

    return reqs, p_cursor


def tool_promote_tmp_to_revisada(args: Dict[str, Any]) -> Dict[str, Any]:
    course_key, course_info = resolve_course(args["course"])
    lesson_num = int(args["lesson_num"])
    clear_tmp = bool(args.get("clear_tmp", False))

    doc_url = course_info.get("google_doc")
    if not doc_url:
        raise ValueError(f"O curso '{course_key}' não possui 'google_doc' configurado.")
    doc_id = extract_doc_id(doc_url)
    doc = fetch_doc(doc_id)

    tmp_tab = get_tab_by_title(doc, "Tmp")
    rev_tab = get_tab_by_title(doc, "Revisada")
    if not tmp_tab or not rev_tab:
        raise ValueError("Documento precisa possuir tanto a aba 'Tmp' quanto a aba 'Revisada'.")

    rev_lessons = find_lessons_in_tab(rev_tab)
    if any(x["lesson_num"] == lesson_num for x in rev_lessons):
        raise ValueError(
            f"ABORTADO: A Aula {lesson_num:02d} já existe na aba 'Revisada'. "
            "Para preservar comentários existentes, edite-a diretamente na aba 'Revisada' via apply_lesson_edits."
        )

    tmp_els = get_lesson_elements(tmp_tab, "Tmp", lesson_num)
    tmp_lists = tmp_tab.get("documentTab", {}).get("lists", {})

    rev_body = rev_tab["documentTab"]["body"]["content"]
    rev_end_index = rev_body[-1]["endIndex"]
    insert_at = max(1, rev_end_index - 1)
    rev_tab_id = rev_tab["tabProperties"]["tabId"]

    # Ensure previous paragraph ends with newline before pageBreakBefore
    needs_leading_nl = False
    if len(rev_body) > 1 and "paragraph" in rev_body[-1]:
        last_txt = paragraph_plain_text(rev_body[-1])
        if last_txt.strip():
            needs_leading_nl = True

    reqs: List[Dict[str, Any]] = []
    if needs_leading_nl:
        reqs.append(
            {"insertText": {"location": {"index": insert_at, "tabId": rev_tab_id}, "text": "\n"}}
        )
        insert_at += 1

    append_reqs, _ = _build_rich_append_requests(
        src_elements=tmp_els,
        src_lists=tmp_lists,
        dest_tab_id=rev_tab_id,
        insert_index=insert_at,
        prepend_page_break=bool(rev_lessons),
    )
    reqs.extend(append_reqs)

    if clear_tmp:
        tmp_body = tmp_tab["documentTab"]["body"]["content"]
        tmp_end = tmp_body[-1]["endIndex"]
        if tmp_end > 2:
            reqs.append(
                {
                    "deleteContentRange": {
                        "range": {
                            "startIndex": 1,
                            "endIndex": tmp_end - 1,
                            "tabId": tmp_tab["tabProperties"]["tabId"],
                        }
                    }
                }
            )

    s = get_session()
    upd = s.post(
        f"https://docs.googleapis.com/v1/documents/{doc_id}:batchUpdate",
        json={"requests": reqs},
    )
    if upd.status_code != 200:
        raise RuntimeError(f"Erro ao promover Tmp -> Revisada ({upd.status_code}): {upd.text}")

    return {
        "status": "ok",
        "course": course_key,
        "lesson_num": lesson_num,
        "promoted_to": "Revisada",
        "tmp_cleared": clear_tmp,
        "doc_url": f"https://docs.google.com/document/d/{doc_id}/edit?tab={rev_tab_id}",
    }


def _duplicate_file_via_apps_script(
    template_file_id: str, folder_id: str, new_name: str
) -> Dict[str, Any]:
    if not os.path.exists(APPS_SCRIPT_SECRET_PATH):
        raise RuntimeError(
            "Configuração do Google Apps Script não encontrada em "
            f"{APPS_SCRIPT_SECRET_PATH}. Siga o guia em "
            f"{os.path.join(SERVER_DIR, 'SETUP_APPS_SCRIPT.md')} para concluir a configuração única "
            "(leva ~2 minutos) ou informe 'target_doc_id' de um doc já copiado manualmente."
        )
    with open(APPS_SCRIPT_SECRET_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    webapp_url = (cfg.get("webapp_url") or "").strip()
    secret = (cfg.get("secret") or "").strip()
    if not webapp_url or not secret or "COLE_AQUI" in webapp_url:
        raise RuntimeError(
            f"Preencha 'webapp_url' e 'secret' válidos em {APPS_SCRIPT_SECRET_PATH}."
        )

    resp = requests.post(
        webapp_url,
        json={
            "secret": secret,
            "action": "copy_file",
            "templateFileId": template_file_id,
            "folderId": folder_id,
            "newName": new_name,
        },
        timeout=30,
        allow_redirects=True,
    )
    if resp.status_code != 200:
        raise RuntimeError(
            f"Erro ao chamar Apps Script Web App ({resp.status_code}): {resp.text[:400]}"
        )
    try:
        data = resp.json()
    except Exception as exc:
        raise RuntimeError(
            f"Resposta inválida (não-JSON) do Apps Script Web App: {resp.text[:400]}"
        ) from exc

    if not data.get("ok"):
        raise RuntimeError(f"Apps Script retornou erro: {data.get('error', data)}")
    return data


def _trash_file_via_apps_script(file_id: str) -> Dict[str, Any]:
    if not os.path.exists(APPS_SCRIPT_SECRET_PATH):
        raise RuntimeError(f"Configuração do Apps Script não encontrada em {APPS_SCRIPT_SECRET_PATH}.")
    with open(APPS_SCRIPT_SECRET_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    webapp_url = (cfg.get("webapp_url") or "").strip()
    secret = (cfg.get("secret") or "").strip()
    if not webapp_url or not secret or "COLE_AQUI" in webapp_url:
        raise RuntimeError(f"Configuração inválida em {APPS_SCRIPT_SECRET_PATH}.")

    resp = requests.post(
        webapp_url,
        json={
            "secret": secret,
            "action": "trash_file",
            "fileId": file_id,
        },
        timeout=30,
        allow_redirects=True,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Erro ao mover temporário para lixeira via Apps Script ({resp.status_code}): {resp.text[:300]}")
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Apps Script trash_file retornou erro: {data.get('error', data)}")
    return data


def _extract_closing_sections_from_apostila(
    elements: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """
    Extract verbatim elements for 'Ideia Central', 'Perguntas para reflexão',
    and 'Tarefas de casa' (explicitly skipping 'Perguntas para discussão').
    """
    keep_keys = {"ideia_central", "perguntas_reflexao", "tarefas_de_casa"}
    out: List[Dict[str, Any]] = []
    capturing = False
    for el in elements:
        if "paragraph" not in el:
            continue
        p = el["paragraph"]
        st = p.get("paragraphStyle", {}).get("namedStyleType", "NORMAL_TEXT")
        clean = paragraph_clean_text(p)
        if st == "HEADING_2":
            sec = classify_special_section(clean)
            capturing = sec in keep_keys
        if capturing:
            out.append(el)
    return out


def _populate_teleprompter_tab(
    s: AuthorizedSession,
    doc_id: str,
    tab: Dict[str, Any],
    title: str,
    paragraphs: List[str],
    closing_els: Optional[List[Dict[str, Any]]] = None,
    src_lists: Optional[Dict[str, Any]] = None,
    preserve_existing_title_style: bool = True,
) -> None:
    """Clear a teleprompter tab, write HEADING_1 title + NORMAL_TEXT paragraphs (+ optional closing sections)."""
    tab_id = tab["tabProperties"]["tabId"]
    body = tab["documentTab"]["body"]["content"]
    first_para = next((el for el in body if "paragraph" in el), None)
    if not first_para:
        raise RuntimeError(f"Aba '{tab['tabProperties'].get('title')}' sem parágrafo inicial.")

    title_start = first_para["startIndex"]
    title_end = first_para["endIndex"]
    doc_end = body[-1]["endIndex"]

    prep_reqs: List[Dict[str, Any]] = []
    if doc_end - 1 > title_end:
        prep_reqs.append(
            {
                "deleteContentRange": {
                    "range": {
                        "startIndex": title_end,
                        "endIndex": doc_end - 1,
                        "tabId": tab_id,
                    }
                }
            }
        )

    old_title_len = (title_end - 1) - title_start
    title_u16 = utf16_len(title)
    if preserve_existing_title_style and old_title_len >= 1:
        prep_reqs.append(
            {
                "insertText": {
                    "location": {"index": title_start + 1, "tabId": tab_id},
                    "text": title,
                }
            }
        )
        if old_title_len > 1:
            prep_reqs.append(
                {
                    "deleteContentRange": {
                        "range": {
                            "startIndex": title_start + 1 + title_u16,
                            "endIndex": title_start + old_title_len + title_u16,
                            "tabId": tab_id,
                        }
                    }
                }
            )
        prep_reqs.append(
            {
                "deleteContentRange": {
                    "range": {
                        "startIndex": title_start,
                        "endIndex": title_start + 1,
                        "tabId": tab_id,
                    }
                }
            }
        )
        # Ensure the title paragraph has no stray bullet
        prep_reqs.append(
            {
                "deleteParagraphBullets": {
                    "range": {
                        "startIndex": title_start,
                        "endIndex": title_start + title_u16 + 1,
                        "tabId": tab_id,
                    }
                }
            }
        )
    else:
        # Brand-new or empty tab: write title + "\n" so paragraph 1 is exclusively HEADING_1
        # and paragraph 2 (the trailing empty paragraph) starts cleanly as NORMAL_TEXT.
        if old_title_len > 0:
            prep_reqs.append(
                {
                    "deleteContentRange": {
                        "range": {
                            "startIndex": title_start,
                            "endIndex": title_end - 1,
                            "tabId": tab_id,
                        }
                    }
                }
            )
        prep_reqs.append(
            {
                "insertText": {
                    "location": {"index": title_start, "tabId": tab_id},
                    "text": title + "\n",
                }
            }
        )
        prep_reqs.append(
            {
                "deleteParagraphBullets": {
                    "range": {
                        "startIndex": title_start,
                        "endIndex": title_start + title_u16 + 2,
                        "tabId": tab_id,
                    }
                }
            }
        )
        prep_reqs.append(
            {
                "updateParagraphStyle": {
                    "range": {
                        "startIndex": title_start,
                        "endIndex": title_start + title_u16 + 1,
                        "tabId": tab_id,
                    },
                    "paragraphStyle": {"namedStyleType": "HEADING_1"},
                    "fields": "namedStyleType",
                }
            }
        )
        prep_reqs.append(
            {
                "updateParagraphStyle": {
                    "range": {
                        "startIndex": title_start + title_u16 + 1,
                        "endIndex": title_start + title_u16 + 2,
                        "tabId": tab_id,
                    },
                    "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                    "fields": "namedStyleType",
                }
            }
        )

    r1 = s.post(
        f"https://docs.googleapis.com/v1/documents/{doc_id}:batchUpdate",
        json={"requests": prep_reqs},
    )
    if r1.status_code != 200:
        raise RuntimeError(
            f"Erro ao preparar título/corpo da aba '{tab['tabProperties'].get('title')}' ({r1.status_code}): {r1.text}"
        )

    # Re-fetch exact structure after title update
    doc2 = fetch_doc(doc_id)
    fresh_tab = next(
        (t for t in doc2.get("tabs", []) if t["tabProperties"]["tabId"] == tab_id), None
    )
    if not fresh_tab:
        raise RuntimeError(f"Aba {tab_id} não encontrada após atualização do título.")
    body2 = fresh_tab["documentTab"]["body"]["content"]
    para_els2 = [el for el in body2 if "paragraph" in el]

    # Guarantee there is a dedicated body paragraph AFTER paragraph 1 (HEADING_1)
    # and strip any residual list/bullet inherited from the template's last paragraph (e.g., Tarefas de casa).
    if len(para_els2) < 2:
        add_nl_at = para_els2[-1]["endIndex"] - 1
        r_nl = s.post(
            f"https://docs.googleapis.com/v1/documents/{doc_id}:batchUpdate",
            json={
                "requests": [
                    {
                        "insertText": {
                            "location": {"index": add_nl_at, "tabId": tab_id},
                            "text": "\n",
                        }
                    }
                ]
            },
        )
        if r_nl.status_code != 200:
            raise RuntimeError(f"Erro ao criar parágrafo de corpo ({r_nl.status_code}): {r_nl.text}")
        doc2 = fetch_doc(doc_id)
        fresh_tab = next(
            (t for t in doc2.get("tabs", []) if t["tabProperties"]["tabId"] == tab_id), None
        )
        body2 = fresh_tab["documentTab"]["body"]["content"]
        para_els2 = [el for el in body2 if "paragraph" in el]

    body_start = para_els2[1]["startIndex"]
    body_end = para_els2[-1]["endIndex"]
    insert_at = body_end - 1

    body_lines = ["", *[p.rstrip("\n") for p in paragraphs], "", ""]
    tp_text = "\n".join(body_lines) + "\n"
    tp_u16 = utf16_len(tp_text)

    fill_reqs: List[Dict[str, Any]] = [
        # Defense 1: strip any residual bullet on the trailing template paragraph BEFORE inserting text
        {
            "deleteParagraphBullets": {
                "range": {
                    "startIndex": body_start,
                    "endIndex": body_end,
                    "tabId": tab_id,
                }
            }
        },
        {
            "insertText": {
                "location": {"index": insert_at, "tabId": tab_id},
                "text": tp_text,
            }
        },
        # Defense 2: explicitly clear bullets across the entire inserted body + trailing newline
        {
            "deleteParagraphBullets": {
                "range": {
                    "startIndex": body_start,
                    "endIndex": insert_at + tp_u16 + 1,
                    "tabId": tab_id,
                }
            }
        },
        {
            "updateParagraphStyle": {
                "range": {
                    "startIndex": body_start,
                    "endIndex": insert_at + tp_u16 + 1,
                    "tabId": tab_id,
                },
                "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                "fields": "namedStyleType",
            }
        },
        {
            "updateTextStyle": {
                "range": {
                    "startIndex": insert_at,
                    "endIndex": insert_at + tp_u16,
                    "tabId": tab_id,
                },
                "textStyle": {"bold": False, "italic": False},
                "fields": "bold,italic",
            }
        },
    ]

    if closing_els:
        closing_reqs, _ = _build_rich_append_requests(
            src_elements=closing_els,
            src_lists=src_lists or {},
            dest_tab_id=tab_id,
            insert_index=insert_at + tp_u16,
            prepend_page_break=False,
        )
        fill_reqs.extend(closing_reqs)

    r2 = s.post(
        f"https://docs.googleapis.com/v1/documents/{doc_id}:batchUpdate",
        json={"requests": fill_reqs},
    )
    if r2.status_code != 200:
        raise RuntimeError(
            f"Erro ao preencher corpo da aba '{tab['tabProperties'].get('title')}' ({r2.status_code}): {r2.text}"
        )


def tool_publish_teleprompter(args: Dict[str, Any]) -> Dict[str, Any]:
    course_key, course_info = resolve_course(args["course"])
    lesson_num = int(args["lesson_num"])
    title = (args.get("title") or "").strip()
    teleprompter_paragraphs = args.get("teleprompter_paragraphs") or []
    original_paragraphs = args.get("original_paragraphs") or []
    source_tab_req = args.get("source_tab", "auto")
    target_doc_id = (args.get("target_doc_id") or "").strip()
    downloads_dir = args.get("downloads_dir") or DOWNLOADS_DIR
    download_docx = bool(args.get("download_docx", True))

    if not teleprompter_paragraphs:
        raise ValueError("'teleprompter_paragraphs' não pode ser vazio.")

    doc_url = course_info.get("google_doc")
    if not doc_url:
        raise ValueError(f"O curso '{course_key}' não possui 'google_doc' configurado.")
    apostila_id = extract_doc_id(doc_url)

    # 1. Read Apostila source tab to extract title (fallback) and closing sections
    apostila_doc = fetch_doc(apostila_id)
    src_tab, active_tab, _rev_last, reason = resolve_active_tab(
        apostila_doc, lesson_num, source_tab_req
    )
    src_els = get_lesson_elements(src_tab, active_tab, lesson_num)
    src_lists = src_tab.get("documentTab", {}).get("lists", {})
    # Course introductions (Aula 00) have no Ideia Central / Perguntas / Tarefas closing sections
    closing_els = [] if lesson_num == 0 else _extract_closing_sections_from_apostila(src_els)

    if not title:
        parsed_src = parse_lesson_structure(src_els, src_lists)
        title = parsed_src["title_full"] or ("Introdução ao curso" if lesson_num == 0 else f"Aula {lesson_num:02d}")

    # 2. Locate sibling Teleprompter folder & determine target doc
    tp_folder = find_sibling_folder(apostila_id, "teleprompter")
    tp_docs = list_drive_children(
        tp_folder["id"], mime_type="application/vnd.google-apps.document"
    )

    created_new = False
    doc_name = ""

    if target_doc_id:
        tp_doc_id = extract_doc_id(target_doc_id)
    else:
        indexed_docs = []
        existing_match = None
        for d in tp_docs:
            m = re.search(r"Aula\s+0*(\d+)\b", d["name"], re.IGNORECASE)
            if m:
                n = int(m.group(1))
                indexed_docs.append((n, d))
                if n == lesson_num:
                    existing_match = d

        if existing_match:
            tp_doc_id = existing_match["id"]
            doc_name = existing_match["name"]
        else:
            if not indexed_docs:
                raise FileNotFoundError(
                    f"Nenhum arquivo de teleprompter no padrão 'Aula NN' encontrado em '{tp_folder['name']}'."
                )
            indexed_docs.sort(key=lambda x: x[0], reverse=True)
            _highest_num, template_doc = indexed_docs[0]
            new_name = re.sub(
                r"(Aula\s+)0*\d+\b",
                lambda m: f"{m.group(1)}{lesson_num:02d}",
                template_doc["name"],
                count=1,
                flags=re.IGNORECASE,
            )
            copy_res = _duplicate_file_via_apps_script(
                template_file_id=template_doc["id"],
                folder_id=tp_folder["id"],
                new_name=new_name,
            )
            tp_doc_id = copy_res["id"]
            doc_name = copy_res.get("name", new_name)
            created_new = True

    # 3. Ensure tabs exist with canonical names & emojis:
    #    Tab 0: "Revisada" ("✅") -> reduced teleprompter + closing sections
    #    Tab 1: "Original" ("✍🏽") -> long/full teleprompter (when original_paragraphs provided)
    s = get_session()
    tp_doc = fetch_doc(tp_doc_id)
    doc_name = doc_name or tp_doc.get("title", "")

    rev_tab = get_tab_by_title(tp_doc, "Revisada") or tp_doc["tabs"][0]
    rev_tab_id = rev_tab["tabProperties"]["tabId"]
    orig_tab = get_tab_by_title(tp_doc, "Original")

    tab_meta_reqs: List[Dict[str, Any]] = []
    rev_props = rev_tab.get("tabProperties", {})
    if rev_props.get("title") != "Revisada" or rev_props.get("iconEmoji") != "✅":
        tab_meta_reqs.append(
            {
                "updateDocumentTabProperties": {
                    "tabProperties": {
                        "tabId": rev_tab_id,
                        "title": "Revisada",
                        "iconEmoji": "✅",
                    },
                    "fields": "title,iconEmoji",
                }
            }
        )

    added_orig_tab = False
    if original_paragraphs:
        if orig_tab is None:
            tab_meta_reqs.append(
                {
                    "addDocumentTab": {
                        "tabProperties": {
                            "title": "Original",
                            "iconEmoji": "✍🏽",
                            "index": 1,
                        }
                    }
                }
            )
            added_orig_tab = True
        else:
            orig_props = orig_tab.get("tabProperties", {})
            if orig_props.get("title") != "Original" or orig_props.get("iconEmoji") != "✍🏽":
                tab_meta_reqs.append(
                    {
                        "updateDocumentTabProperties": {
                            "tabProperties": {
                                "tabId": orig_props["tabId"],
                                "title": "Original",
                                "iconEmoji": "✍🏽",
                            },
                            "fields": "title,iconEmoji",
                        }
                    }
                )

    if tab_meta_reqs:
        r_meta = s.post(
            f"https://docs.googleapis.com/v1/documents/{tp_doc_id}:batchUpdate",
            json={"requests": tab_meta_reqs},
        )
        if r_meta.status_code != 200:
            raise RuntimeError(
                f"Erro ao configurar abas Revisada/Original no Teleprompter ({r_meta.status_code}): {r_meta.text}"
            )
        tp_doc = fetch_doc(tp_doc_id)
        rev_tab = get_tab_by_title(tp_doc, "Revisada") or tp_doc["tabs"][0]
        rev_tab_id = rev_tab["tabProperties"]["tabId"]
        orig_tab = get_tab_by_title(tp_doc, "Original")

    # 4. Populate Revisada tab (reduced version + Ideia Central / Reflexão / Tarefas)
    _populate_teleprompter_tab(
        s=s,
        doc_id=tp_doc_id,
        tab=rev_tab,
        title=title,
        paragraphs=teleprompter_paragraphs,
        closing_els=closing_els,
        src_lists=src_lists,
        preserve_existing_title_style=True,
    )

    # 5. Populate Original tab (long version) when provided
    orig_tab_id = None
    if original_paragraphs and orig_tab is not None:
        orig_tab_id = orig_tab["tabProperties"]["tabId"]
        # Re-fetch fresh orig_tab before writing
        tp_doc_fresh = fetch_doc(tp_doc_id)
        orig_tab_fresh = next(
            (t for t in tp_doc_fresh.get("tabs", []) if t["tabProperties"]["tabId"] == orig_tab_id),
            orig_tab,
        )
        _populate_teleprompter_tab(
            s=s,
            doc_id=tp_doc_id,
            tab=orig_tab_fresh,
            title=title,
            paragraphs=original_paragraphs,
            closing_els=None,
            src_lists=None,
            preserve_existing_title_style=not added_orig_tab,
        )

    # 6. Export ONLY the 'Revisada' tab as .docx to Downloads using the Google Doc title
    local_docx_path = None
    docx_filename = None
    docx_bytes_len = 0
    if download_docx:
        export_url = f"https://docs.google.com/document/d/{tp_doc_id}/export?format=docx&tab={rev_tab_id}"
        exp_resp = s.get(export_url)
        if exp_resp.status_code != 200 or not exp_resp.content.startswith(b"PK"):
            raise RuntimeError(
                f"Erro ao exportar aba 'Revisada' de '{doc_name}' como DOCX "
                f"({exp_resp.status_code}, Content-Type={exp_resp.headers.get('Content-Type')}): "
                f"{exp_resp.text[:300]}"
            )
        safe_doc_name = re.sub(r'[<>:"/\\|?*]+', "-", (doc_name or title).strip()).strip()
        if not safe_doc_name.lower().endswith(".docx"):
            docx_filename = f"{safe_doc_name}.docx"
        else:
            docx_filename = safe_doc_name
        os.makedirs(downloads_dir, exist_ok=True)
        local_docx_path = os.path.join(downloads_dir, docx_filename)
        with open(local_docx_path, "wb") as f_out:
            f_out.write(exp_resp.content)
        docx_bytes_len = len(exp_resp.content)

    return {
        "status": "ok",
        "course": course_key,
        "lesson_num": lesson_num,
        "source_tab": active_tab,
        "source_resolution_reason": reason,
        "created_new": created_new,
        "doc_id": tp_doc_id,
        "doc_title": doc_name,
        "doc_url": f"https://docs.google.com/document/d/{tp_doc_id}/edit?tab={rev_tab_id}",
        "revisada_tab_url": f"https://docs.google.com/document/d/{tp_doc_id}/edit?tab={rev_tab_id}",
        "original_tab_url": (
            f"https://docs.google.com/document/d/{tp_doc_id}/edit?tab={orig_tab_id}"
            if orig_tab_id
            else None
        ),
        "revisada_paragraphs_count": len(teleprompter_paragraphs),
        "original_paragraphs_count": len(original_paragraphs),
        "closing_sections_copied": bool(closing_els),
        "local_docx_path": local_docx_path,
        "docx_filename": docx_filename,
        "docx_bytes": docx_bytes_len,
    }


_SECTION_HEADING_KEYS = {
    "ideia central",
    "perguntas para reflexao",
    "perguntas de reflexao",
    "perguntas para discussao",
    "perguntas de discussao",
    "tarefas de casa",
    "tarefas para casa",
}


def _compact_norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", strip_accents(text).lower())


def _extract_pdf_pages_text(pdf_bytes: bytes) -> List[str]:
    """Extract ordered per-page text from a Google Docs PDF using Python stdlib only."""
    objs: Dict[int, bytes] = {}
    for m in re.finditer(rb"(\d+)\s+\d+\s+obj\b(.*?)\bendobj\b", pdf_bytes, re.DOTALL):
        objs[int(m.group(1))] = m.group(2)

    def _get_stream(obj_body: bytes) -> bytes:
        sm = re.search(rb"stream\r?\n(.*?)\r?\nendstream", obj_body, re.DOTALL)
        if not sm:
            return b""
        raw = sm.group(1)
        if b"/FlateDecode" in obj_body:
            try:
                return zlib.decompress(raw)
            except Exception:
                return b""
        return raw

    def _parse_cmap(cmap_bytes: bytes) -> Dict[int, str]:
        cmap: Dict[int, str] = {}
        for blk in re.findall(rb"beginbfchar(.*?)endbfchar", cmap_bytes, re.DOTALL):
            for src, dst in re.findall(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", blk):
                try:
                    cmap[int(src, 16)] = bytes.fromhex(dst.decode()).decode(
                        "utf-16-be", errors="ignore"
                    )
                except Exception:
                    pass
        for blk in re.findall(rb"beginbfrange(.*?)endbfrange", cmap_bytes, re.DOTALL):
            for m in re.finditer(
                rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(?:<([0-9A-Fa-f]+)>|\[(.*?)\])",
                blk,
                re.DOTALL,
            ):
                s_i, e_i = int(m.group(1), 16), int(m.group(2), 16)
                if m.group(3):
                    d_i = int(m.group(3), 16)
                    for code in range(s_i, e_i + 1):
                        cmap[code] = chr(d_i + (code - s_i))
                elif m.group(4):
                    arr = re.findall(rb"<([0-9A-Fa-f]+)>", m.group(4))
                    for idx_c, dh in enumerate(arr):
                        cmap[s_i + idx_c] = bytes.fromhex(dh.decode()).decode(
                            "utf-16-be", errors="ignore"
                        )
        return cmap

    font_cmaps: Dict[int, Dict[int, str]] = {}
    for oid, body in objs.items():
        tm = re.search(rb"/ToUnicode\s+(\d+)\s+\d+\s+R", body)
        if tm:
            c_oid = int(tm.group(1))
            if c_oid in objs:
                font_cmaps[oid] = _parse_cmap(_get_stream(objs[c_oid]))

    def _collect_pages(oid: int) -> List[int]:
        body = objs.get(oid, b"")
        if re.search(rb"/Type\s*/Pages\b", body):
            km = re.search(rb"/Kids\s*\[(.*?)\]", body, re.DOTALL)
            res: List[int] = []
            if km:
                for kid in re.findall(rb"(\d+)\s+\d+\s+R", km.group(1)):
                    res.extend(_collect_pages(int(kid)))
            return res
        if re.search(rb"/Type\s*/Page\b", body):
            return [oid]
        return []

    root_pages: Optional[int] = None
    for oid, body in objs.items():
        if re.search(rb"/Type\s*/Catalog\b", body):
            pm = re.search(rb"/Pages\s+(\d+)\s+\d+\s+R", body)
            if pm:
                root_pages = int(pm.group(1))
                break
    page_oids = (
        _collect_pages(root_pages)
        if root_pages is not None
        else [oid for oid, b in objs.items() if re.search(rb"/Type\s*/Page\b", b)]
    )

    pages_text: List[str] = []
    for poid in page_oids:
        pbody = objs[poid]
        res_body = pbody
        rm = re.search(rb"/Resources\s+(\d+)\s+\d+\s+R", pbody)
        if rm and int(rm.group(1)) in objs:
            res_body = objs[int(rm.group(1))]
        font_dict_body = res_body
        fm = re.search(rb"/Font\s+(\d+)\s+\d+\s+R", res_body)
        if fm and int(fm.group(1)) in objs:
            font_dict_body = objs[int(fm.group(1))]
        local_fonts: Dict[str, Dict[int, str]] = {}
        for fn, foid in re.findall(rb"/([A-Za-z0-9_+-]+)\s+(\d+)\s+\d+\s+R", font_dict_body):
            foid_i = int(foid)
            if foid_i in font_cmaps:
                local_fonts[fn.decode("latin1")] = font_cmaps[foid_i]

        c_bytes = b""
        cm_arr = re.search(rb"/Contents\s*\[(.*?)\]", pbody, re.DOTALL)
        cm_one = re.search(rb"/Contents\s+(\d+)\s+\d+\s+R", pbody)
        if cm_arr:
            for coid in re.findall(rb"(\d+)\s+\d+\s+R", cm_arr.group(1)):
                c_bytes += b"\n" + _get_stream(objs.get(int(coid), b""))
        elif cm_one:
            c_bytes = _get_stream(objs.get(int(cm_one.group(1)), b""))

        cur_font: Optional[str] = None
        parts: List[str] = []
        for m in re.finditer(
            rb"/([A-Za-z0-9_+-]+)\s+[\d.]+\s+Tf"
            rb"|(\[(?:<[^>]*>|\([^)]*\)|[^\]])*\]\s*TJ)"
            rb"|(<[0-9A-Fa-f]+>\s*Tj)"
            rb"|(\((?:\\.|[^\\)])*\)\s*Tj)",
            c_bytes,
            re.DOTALL,
        ):
            if m.group(1):
                cur_font = m.group(1).decode("latin1")
            else:
                cmap = local_fonts.get(cur_font or "", {})
                chunk = m.group(2) or m.group(3) or m.group(4)
                for hm in re.findall(rb"<([0-9A-Fa-f]+)>", chunk):
                    step = 4 if (len(hm) % 4 == 0 and any(k > 255 for k in (cmap.keys() or [256]))) else 2
                    for i in range(0, len(hm), step):
                        code = int(hm[i : i + step], 16)
                        parts.append(cmap.get(code, ""))
                for sm in re.findall(rb"\(((?:\\.|[^\\)])*)\)", chunk):
                    raw_s = re.sub(rb"\\(.)", lambda x: x.group(1), sm)
                    if cmap:
                        for b_val in raw_s:
                            parts.append(cmap.get(b_val, chr(b_val)))
                    else:
                        parts.append(raw_s.decode("latin1", errors="ignore"))
        pages_text.append("".join(parts))
    return pages_text


def _find_orphan_headings_in_pdf(
    pdf_bytes: bytes, rev_els: List[Dict[str, Any]]
) -> List[Tuple[str, Dict[str, Any]]]:
    """
    Detect any section/topic heading sitting orphaned at the bottom of a PDF page
    (no body content below it on that page, with its following paragraph starting on the next page).
    """
    pages_text = _extract_pdf_pages_text(pdf_bytes)
    if len(pages_text) < 2:
        return []

    # Collect non-empty paragraphs with their text & style
    non_empty: List[Tuple[str, str, Dict[str, Any]]] = []
    for el in rev_els:
        p = el.get("paragraph")
        if not p:
            continue
        txt = "".join(e.get("textRun", {}).get("content", "") for e in p.get("elements", [])).strip()
        if not txt:
            continue
        st = p.get("paragraphStyle", {}).get("namedStyleType", "")
        non_empty.append((txt, st, el))

    # Build heading candidates (skip index 0 = lesson HEADING_1)
    candidates: List[Tuple[str, str, str, Dict[str, Any]]] = []
    for idx_n, (txt, st, el) in enumerate(non_empty):
        if idx_n == 0:
            continue
        is_heading = st.startswith("HEADING_") or (norm_key(txt) in _SECTION_HEADING_KEYS)
        if not is_heading:
            continue
        next_txt = non_empty[idx_n + 1][0] if idx_n + 1 < len(non_empty) else ""
        h_compact = _compact_norm(txt)
        if len(h_compact) < 4:
            continue
        candidates.append((txt, h_compact, _compact_norm(next_txt), el))

    if not candidates:
        return []

    pages_compact = [_compact_norm(pt) for pt in pages_text]
    orphans: List[Tuple[str, Dict[str, Any]]] = []
    seen_starts = set()

    for p_idx in range(len(pages_compact) - 1):
        p_c = pages_compact[p_idx]
        if not p_c:
            continue
        # Also allow stripping a trailing page number if present in footer
        page_num_str = str(p_idx + 1)
        p_variants = [p_c]
        if p_c.endswith(page_num_str) and len(p_c) > len(page_num_str):
            p_variants.append(p_c[: -len(page_num_str)])
        next_p_c = pages_compact[p_idx + 1]

        for txt, h_compact, next_compact, el in candidates:
            if el["startIndex"] in seen_starts:
                continue
            if any(pv.endswith(h_compact) for pv in p_variants):
                # Confirm the paragraph immediately after this heading starts near the top of next page
                if not next_compact or next_compact[:20] in next_p_c[:48]:
                    orphans.append((txt, el))
                    seen_starts.add(el["startIndex"])
                    break

    return orphans


def tool_export_lesson_pdf(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Finaliza uma aula revisada em 4 passos atômicos (com correção automática de títulos órfãos):
      0. Garante keepWithNext/keepLinesTogether nos títulos da aula na aba 'Revisada';
      1. Limpa todo o conteúdo da aba 'Tmp';
      2. Copia a aula da aba 'Revisada' para a aba 'Tmp' preservando TODA a formatação (incluindo pageBreakBefore interno);
      3. Exporta a aba 'Tmp' como PDF e inspeciona cada página; se houver título órfão no fim de alguma página,
         aplica pageBreakBefore=True diretamente nesse título na aba 'Revisada', recopia para 'Tmp' e reexporta até zerar órfãos;
      4. Salva o PDF em /mnt/c/Users/lplim/Downloads e carrega/atualiza na pasta irmã 'Aulas em PDF' do Google Drive com validação MD5.
    """
    course_key, course_info = resolve_course(args["course"])
    lesson_num = int(args["lesson_num"])
    downloads_dir = args.get("downloads_dir") or DOWNLOADS_DIR

    doc_url = course_info.get("google_doc")
    if not doc_url:
        raise ValueError(f"O curso '{course_key}' não possui 'google_doc' configurado.")
    doc_id = extract_doc_id(doc_url)
    doc = fetch_doc(doc_id)

    rev_tab = get_tab_by_title(doc, "Revisada")
    tmp_tab = get_tab_by_title(doc, "Tmp")
    if not rev_tab or not tmp_tab:
        raise ValueError("Documento precisa possuir tanto a aba 'Revisada' quanto a aba 'Tmp'.")

    rev_els = get_lesson_elements(rev_tab, "Revisada", lesson_num)
    rev_lists = rev_tab.get("documentTab", {}).get("lists", {})
    rev_tab_id = rev_tab["tabProperties"]["tabId"]
    tmp_tab_id = tmp_tab["tabProperties"]["tabId"]

    s = get_session()

    # Step 0: Enforce keepWithNext=True & keepLinesTogether=True on lesson headings in Revisada
    # so headings never end up orphaned at the bottom of a page in either Revisada or Tmp/PDF.
    rev_heading_fix_reqs: List[Dict[str, Any]] = []
    for el in rev_els:
        p = el.get("paragraph")
        if not p:
            continue
        ps = p.get("paragraphStyle", {})
        st = ps.get("namedStyleType", "")
        txt = "".join(e.get("textRun", {}).get("content", "") for e in p.get("elements", [])).strip()
        if (st.startswith("HEADING_") or norm_key(txt) in _SECTION_HEADING_KEYS) and txt:
            if ps.get("keepWithNext") is False or ps.get("keepLinesTogether") is False:
                rev_heading_fix_reqs.append(
                    {
                        "updateParagraphStyle": {
                            "range": {
                                "startIndex": el["startIndex"],
                                "endIndex": el["endIndex"],
                                "tabId": rev_tab_id,
                            },
                            "paragraphStyle": {
                                "keepWithNext": True,
                                "keepLinesTogether": True,
                            },
                            "fields": "keepWithNext,keepLinesTogether",
                        }
                    }
                )
    if rev_heading_fix_reqs:
        r_fix = s.post(
            f"https://docs.googleapis.com/v1/documents/{doc_id}:batchUpdate",
            json={"requests": rev_heading_fix_reqs},
        )
        if r_fix.status_code != 200:
            raise RuntimeError(
                f"Erro ao corrigir keepWithNext nos títulos da aba 'Revisada' ({r_fix.status_code}): {r_fix.text}"
            )

    def _copy_revisada_to_tmp_and_export(current_doc: Dict[str, Any]) -> Tuple[bytes, List[Dict[str, Any]]]:
        cur_rev_tab = get_tab_by_title(current_doc, "Revisada")
        cur_tmp_tab = get_tab_by_title(current_doc, "Tmp")
        cur_rev_els = get_lesson_elements(cur_rev_tab, "Revisada", lesson_num)
        cur_rev_lists = cur_rev_tab.get("documentTab", {}).get("lists", {})
        cur_tmp_body = cur_tmp_tab["documentTab"]["body"]["content"]
        cur_tmp_end = cur_tmp_body[-1]["endIndex"]

        # Step 1: Clear Tmp tab completely (content + any residual bullets/styles)
        clear_reqs: List[Dict[str, Any]] = []
        if cur_tmp_end > 2:
            clear_reqs.append(
                {
                    "deleteContentRange": {
                        "range": {
                            "startIndex": 1,
                            "endIndex": cur_tmp_end - 1,
                            "tabId": tmp_tab_id,
                        }
                    }
                }
            )
        clear_reqs.append(
            {
                "deleteParagraphBullets": {
                    "range": {"startIndex": 1, "endIndex": 2, "tabId": tmp_tab_id}
                }
            }
        )
        clear_reqs.append(
            {
                "updateParagraphStyle": {
                    "range": {"startIndex": 1, "endIndex": 2, "tabId": tmp_tab_id},
                    "paragraphStyle": {"namedStyleType": "NORMAL_TEXT", "pageBreakBefore": False},
                    "fields": "namedStyleType,pageBreakBefore",
                }
            }
        )
        r_clear = s.post(
            f"https://docs.googleapis.com/v1/documents/{doc_id}:batchUpdate",
            json={"requests": clear_reqs},
        )
        if r_clear.status_code != 200:
            raise RuntimeError(f"Erro ao limpar aba 'Tmp' ({r_clear.status_code}): {r_clear.text}")

        # Step 2: Copy full lesson from Revisada -> Tmp preserving ALL formatting
        copy_reqs, _ = _build_rich_append_requests(
            src_elements=cur_rev_els,
            src_lists=cur_rev_lists,
            dest_tab_id=tmp_tab_id,
            insert_index=1,
            prepend_page_break=False,
            preserve_full_styles=True,
        )
        if not copy_reqs:
            raise RuntimeError(f"Nenhum conteúdo encontrado na Aula {lesson_num:02d} da aba 'Revisada'.")

        r_copy = s.post(
            f"https://docs.googleapis.com/v1/documents/{doc_id}:batchUpdate",
            json={"requests": copy_reqs},
        )
        if r_copy.status_code != 200:
            raise RuntimeError(
                f"Erro ao copiar Aula {lesson_num:02d} para a aba 'Tmp' ({r_copy.status_code}): {r_copy.text}"
            )

        export_url = f"https://docs.google.com/document/d/{doc_id}/export?format=pdf&tab={tmp_tab_id}"
        exp_resp = s.get(export_url)
        if exp_resp.status_code != 200 or not exp_resp.content.startswith(b"%PDF"):
            raise RuntimeError(
                f"Erro ao exportar aba 'Tmp' como PDF ({exp_resp.status_code}, "
                f"Content-Type={exp_resp.headers.get('Content-Type')}): {exp_resp.text[:300]}"
            )
        return exp_resp.content, cur_rev_els

    # Step 1-3 + Orphan-heading verification loop (applies pageBreakBefore=True in Revisada)
    orphan_headings_fixed: List[str] = []
    fixed_start_indices = set()
    max_orphan_passes = 5
    orphan_check_passes = 0
    current_doc = fetch_doc(doc_id) if rev_heading_fix_reqs else doc
    pdf_bytes = b""

    for _pass in range(max_orphan_passes):
        orphan_check_passes += 1
        pdf_bytes, cur_rev_els = _copy_revisada_to_tmp_and_export(current_doc)
        orphans = [
            (title_txt, el)
            for title_txt, el in _find_orphan_headings_in_pdf(pdf_bytes, cur_rev_els)
            if el["startIndex"] not in fixed_start_indices
        ]
        if not orphans:
            break

        # Push each orphaned heading to the next page directly in Revisada via pageBreakBefore=True
        pb_reqs: List[Dict[str, Any]] = []
        for title_txt, el in orphans:
            pb_reqs.append(
                {
                    "updateParagraphStyle": {
                        "range": {
                            "startIndex": el["startIndex"],
                            "endIndex": el["endIndex"],
                            "tabId": rev_tab_id,
                        },
                        "paragraphStyle": {
                            "pageBreakBefore": True,
                            "keepWithNext": True,
                            "keepLinesTogether": True,
                        },
                        "fields": "pageBreakBefore,keepWithNext,keepLinesTogether",
                    }
                }
            )
            fixed_start_indices.add(el["startIndex"])
            orphan_headings_fixed.append(title_txt)

        r_pb = s.post(
            f"https://docs.googleapis.com/v1/documents/{doc_id}:batchUpdate",
            json={"requests": pb_reqs},
        )
        if r_pb.status_code != 200:
            raise RuntimeError(
                f"Erro ao aplicar pageBreakBefore nos títulos órfãos na aba 'Revisada' "
                f"({r_pb.status_code}): {r_pb.text}"
            )
        # Re-fetch doc so next pass copies updated Revisada styles (and gets fresh Tmp endIndex)
        current_doc = fetch_doc(doc_id)

    # Derive canonical PDF filename matching existing files in Aulas em PDF (or Apostila title)
    pdf_folder = find_sibling_folder(doc_id, "pdf")
    existing_pdfs = list_drive_children(pdf_folder["id"], mime_type="application/pdf")

    suffix = None
    for f in existing_pdfs:
        m_suf = re.match(r"^Aula\s+\d+\s*(-\s*.+?\.pdf)$", f["name"], re.IGNORECASE)
        if m_suf:
            suffix = m_suf.group(1)
            break
    if not suffix:
        clean_course = re.sub(
            r"^Apostila\s*[-–:]\s*", "", doc.get("title", course_key), flags=re.IGNORECASE
        ).strip()
        suffix = f"- {clean_course}.pdf"
    pdf_filename = f"Aula {lesson_num:02d} {suffix}"

    local_md5 = hashlib.md5(pdf_bytes).hexdigest()
    est_pages = len(re.findall(rb"/Type\s*/Page\b", pdf_bytes))

    os.makedirs(downloads_dir, exist_ok=True)
    local_pdf_path = os.path.join(downloads_dir, pdf_filename)
    with open(local_pdf_path, "wb") as f:
        f.write(pdf_bytes)

    # Step 4: Upload (or update in-place) PDF in Drive folder 'Aulas em PDF'
    existing_target = next(
        (
            f
            for f in existing_pdfs
            if norm_key(f["name"]) == norm_key(pdf_filename)
            or re.match(rf"^Aula\s+0*{lesson_num}\b", f["name"], re.IGNORECASE)
        ),
        None,
    )

    updated_existing = False
    created_temp_id = None

    if existing_target:
        target_file_id = existing_target["id"]
        updated_existing = True
    else:
        if not existing_pdfs:
            raise RuntimeError(
                f"A pasta '{pdf_folder['name']}' no Drive não possui nenhum PDF modelo para duplicar via Apps Script. "
                f"O PDF já foi salvo em {local_pdf_path}; suba o primeiro PDF do curso manualmente uma única vez."
            )
        # Pick highest-index existing PDF as template slot owned by personal account
        existing_pdfs_sorted = sorted(existing_pdfs, key=lambda x: x["name"], reverse=True)
        template_pdf = existing_pdfs_sorted[0]
        copy_res = _duplicate_file_via_apps_script(
            template_file_id=template_pdf["id"],
            folder_id=pdf_folder["id"],
            new_name=pdf_filename,
        )
        target_file_id = copy_res["id"]
        created_temp_id = target_file_id

    patch_resp = s.patch(
        f"https://www.googleapis.com/upload/drive/v3/files/{target_file_id}"
        "?uploadType=media&fields=id,name,size,md5Checksum,webViewLink",
        headers={"Content-Type": "application/pdf"},
        data=pdf_bytes,
    )
    if patch_resp.status_code != 200:
        if created_temp_id:
            s.patch(
                f"https://www.googleapis.com/drive/v3/files/{created_temp_id}",
                json={"trashed": True},
            )
        raise RuntimeError(
            f"Erro ao gravar bytes do PDF no Drive ({patch_resp.status_code}): {patch_resp.text}"
        )

    meta = patch_resp.json()
    if int(meta.get("size", -1)) != len(pdf_bytes) or meta.get("md5Checksum") != local_md5:
        raise RuntimeError(
            f"Falha de integridade no upload do PDF: esperado size={len(pdf_bytes)} md5={local_md5}, "
            f"recebido {meta}"
        )

    return {
        "status": "ok",
        "course": course_key,
        "lesson_num": lesson_num,
        "pdf_filename": pdf_filename,
        "local_pdf_path": local_pdf_path,
        "bytes": len(pdf_bytes),
        "estimated_pages": est_pages,
        "orphan_headings_fixed": orphan_headings_fixed,
        "orphan_check_passes": orphan_check_passes,
        "md5": local_md5,
        "updated_existing": updated_existing,
        "drive_file_id": meta["id"],
        "drive_file_url": meta.get("webViewLink") or f"https://drive.google.com/file/d/{meta['id']}/view",
        "drive_folder_name": pdf_folder["name"],
        "drive_folder_url": f"https://drive.google.com/drive/folders/{pdf_folder['id']}",
        "tmp_tab_url": f"https://docs.google.com/document/d/{doc_id}/edit?tab={tmp_tab_id}",
    }


def _resumable_upload_file(
    s: AuthorizedSession,
    target_file_id: str,
    local_path: str,
    total_bytes: int,
    mime_type: str = "application/pdf",
) -> Dict[str, Any]:
    """Upload large files (e.g., 50+ MB Canva slide PDFs or ZIPs) reliably via Drive resumable upload."""
    init_resp = s.patch(
        f"https://www.googleapis.com/upload/drive/v3/files/{target_file_id}"
        "?uploadType=resumable&supportsAllDrives=true&fields=id,name,mimeType,size,md5Checksum,webViewLink",
        headers={
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": mime_type,
            "X-Upload-Content-Length": str(total_bytes),
        },
        json={"mimeType": mime_type},
        timeout=60,
    )
    if init_resp.status_code not in (200, 201) or "Location" not in init_resp.headers:
        raise RuntimeError(
            f"Erro ao iniciar upload resumable no Drive ({init_resp.status_code}): {init_resp.text[:400]}"
        )
    upload_url = init_resp.headers["Location"]

    chunk_size = 8 * 1024 * 1024  # 8 MB (multiple of 256 KB as required by Google Drive API)
    offset = 0
    final_meta: Optional[Dict[str, Any]] = None
    with open(local_path, "rb") as f:
        while offset < total_bytes:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            end = offset + len(chunk) - 1
            resp = s.put(
                upload_url,
                headers={
                    "Content-Type": mime_type,
                    "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes {offset}-{end}/{total_bytes}",
                },
                data=chunk,
                timeout=180,
            )
            if resp.status_code in (200, 201):
                final_meta = resp.json()
                break
            if resp.status_code == 308:
                offset = end + 1
                continue
            raise RuntimeError(
                f"Erro durante upload resumable ({resp.status_code} no offset {offset}): {resp.text[:400]}"
            )

    if not final_meta:
        raise RuntimeError("Upload resumable terminou sem retornar metadados finais do arquivo.")
    return final_meta


def _resumable_upload_pdf(
    s: AuthorizedSession, target_file_id: str, local_pdf_path: str, total_bytes: int
) -> Dict[str, Any]:
    """Backward-compatible wrapper for PDF resumable uploads."""
    return _resumable_upload_file(s, target_file_id, local_pdf_path, total_bytes, mime_type="application/pdf")


def _find_or_create_drive_subfolder(
    s: AuthorizedSession, parent_folder_id: str, subfolder_name: str
) -> Tuple[Dict[str, Any], bool]:
    """Find a direct subfolder by normalized name or create it inside parent_folder_id."""
    existing_folders = list_drive_children(
        parent_folder_id, mime_type="application/vnd.google-apps.folder"
    )
    target_key = norm_key(subfolder_name)
    for fobj in existing_folders:
        if norm_key(fobj["name"]) == target_key:
            return fobj, False

    create_resp = s.post(
        "https://www.googleapis.com/drive/v3/files",
        params={"fields": "id,name,mimeType", "supportsAllDrives": "true"},
        json={
            "name": subfolder_name,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [parent_folder_id],
        },
        timeout=60,
    )
    if create_resp.status_code not in (200, 201):
        raise RuntimeError(
            f"Erro ao criar subpasta '{subfolder_name}' no Drive ({create_resp.status_code}): "
            f"{create_resp.text[:400]}"
        )
    return create_resp.json(), True


def tool_save_slides_pdf(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Baixa o PDF de slides exportado do Canva (via URL retornada por `canva/export-design`)
    para /mnt/c/Users/lplim/Downloads e salva/atualiza na pasta irmã 'Slides' do curso no
    Google Drive com upload resumable (suporta decks >50 MB) e validação MD5 byte a byte.
    """
    course_key, course_info = resolve_course(args["course"])
    lesson_num = int(args["lesson_num"])
    pdf_url = (args.get("pdf_url") or "").strip()
    custom_filename = (args.get("filename") or "").strip()
    downloads_dir = args.get("downloads_dir") or DOWNLOADS_DIR

    if not pdf_url or not pdf_url.startswith(("https://", "http://")):
        raise ValueError("'pdf_url' deve ser uma URL HTTP(S) válida retornada por canva/export-design.")

    doc_url = course_info.get("google_doc")
    if not doc_url:
        raise ValueError(f"O curso '{course_key}' não possui 'google_doc' configurado.")
    apostila_id = extract_doc_id(doc_url)

    s = get_session()

    # 1. Locate sibling Slides folder in Google Drive and derive canonical filename
    slides_folder = find_sibling_folder(apostila_id, "slides")
    r_list = s.get(
        "https://www.googleapis.com/drive/v3/files",
        params={
            "q": f"'{slides_folder['id']}' in parents and mimeType='application/pdf' and trashed=false",
            "fields": "files(id,name,mimeType,size)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "pageSize": 100,
        },
    )
    if r_list.status_code != 200:
        raise RuntimeError(f"Erro ao listar pasta Slides ({r_list.status_code}): {r_list.text}")
    existing_pdfs = r_list.json().get("files", [])

    if custom_filename:
        pdf_filename = custom_filename if custom_filename.lower().endswith(".pdf") else f"{custom_filename}.pdf"
    else:
        suffix = None
        for fobj in existing_pdfs:
            m_suf = re.match(r"^(?:\(Slides\)\s*)?Aula\s+\d+\s*(-\s*.+?\.pdf)$", fobj["name"], re.IGNORECASE)
            if m_suf:
                suffix = m_suf.group(1)
                break
        if not suffix:
            ap_meta = s.get(
                f"https://www.googleapis.com/drive/v3/files/{apostila_id}",
                params={"fields": "name", "supportsAllDrives": "true"},
            ).json()
            clean_course = re.sub(
                r"^Apostila\s*[-–:]\s*", "", ap_meta.get("name", course_key), flags=re.IGNORECASE
            ).strip()
            suffix = f"- {clean_course}.pdf"
        pdf_filename = f"(Slides) Aula {lesson_num:02d} {suffix}"

    # 2. Stream-download PDF from Canva URL directly to Downloads folder while hashing MD5
    os.makedirs(downloads_dir, exist_ok=True)
    local_pdf_path = os.path.join(downloads_dir, pdf_filename)
    tmp_local_path = local_pdf_path + ".downloading"

    md5_hasher = hashlib.md5()
    total_bytes = 0
    first_chunk = True
    try:
        with requests.get(pdf_url, stream=True, timeout=180, allow_redirects=True) as dl:
            if dl.status_code != 200:
                raise RuntimeError(
                    f"Erro ao baixar PDF do Canva ({dl.status_code}): {dl.text[:300]}"
                )
            with open(tmp_local_path, "wb") as out_f:
                for chunk in dl.iter_content(chunk_size=1024 * 1024):
                    if not chunk:
                        continue
                    if first_chunk:
                        if not chunk.startswith(b"%PDF"):
                            raise RuntimeError(
                                f"Arquivo baixado da URL não é um PDF válido (header={chunk[:20]!r})."
                            )
                        first_chunk = False
                    out_f.write(chunk)
                    md5_hasher.update(chunk)
                    total_bytes += len(chunk)
        os.replace(tmp_local_path, local_pdf_path)
    except Exception:
        if os.path.exists(tmp_local_path):
            os.remove(tmp_local_path)
        raise

    local_md5 = md5_hasher.hexdigest()

    # 3. Upload (or update in-place) PDF in Drive folder 'Slides'
    existing_target = next(
        (
            fobj
            for fobj in existing_pdfs
            if norm_key(fobj["name"]) == norm_key(pdf_filename)
            or re.search(rf"\bAula\s+0*{lesson_num}\b", fobj["name"], re.IGNORECASE)
        ),
        None,
    )

    updated_existing = False
    created_temp_id = None

    if existing_target:
        target_file_id = existing_target["id"]
        updated_existing = True
    else:
        if not existing_pdfs:
            raise RuntimeError(
                f"A pasta '{slides_folder['name']}' no Drive não possui nenhum PDF modelo para duplicar via Apps Script. "
                f"O PDF já foi salvo em {local_pdf_path}; suba o primeiro PDF de slides do curso manualmente uma única vez."
            )
        # Pick smallest existing PDF as template slot so Apps Script makeCopy is as fast as possible
        smallest_pdf = min(existing_pdfs, key=lambda x: int(x.get("size") or 10**12))
        copy_res = _duplicate_file_via_apps_script(
            template_file_id=smallest_pdf["id"],
            folder_id=slides_folder["id"],
            new_name=pdf_filename,
        )
        target_file_id = copy_res["id"]
        created_temp_id = target_file_id

    try:
        meta = _resumable_upload_pdf(s, target_file_id, local_pdf_path, total_bytes)
    except Exception:
        if created_temp_id:
            s.patch(
                f"https://www.googleapis.com/drive/v3/files/{created_temp_id}",
                json={"trashed": True},
            )
        raise

    if int(meta.get("size", -1)) != total_bytes or meta.get("md5Checksum") != local_md5:
        raise RuntimeError(
            f"Falha de integridade no upload do PDF de slides: esperado size={total_bytes} md5={local_md5}, "
            f"recebido {meta}"
        )

    return {
        "status": "ok",
        "course": course_key,
        "lesson_num": lesson_num,
        "pdf_filename": pdf_filename,
        "local_pdf_path": local_pdf_path,
        "bytes": total_bytes,
        "size_mb": round(total_bytes / (1024 * 1024), 2),
        "md5": local_md5,
        "updated_existing": updated_existing,
        "drive_file_id": meta["id"],
        "drive_file_url": meta.get("webViewLink") or f"https://drive.google.com/file/d/{meta['id']}/view",
        "drive_folder_name": slides_folder["name"],
        "drive_folder_url": f"https://drive.google.com/drive/folders/{slides_folder['id']}",
    }


def tool_save_teleprompter_slides_zip(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Baixa as imagens PNG de slides de teleprompter exportadas do Canva (via URLs retornadas por
    `canva/export-design`), empacota em um único arquivo `.zip` em /mnt/c/Users/lplim/Downloads
    (sem deixar imagens soltas em Downloads) e faz upload/atualização automática na subpasta
    `Slides -> Teleprompter` do curso no Google Drive com validação MD5 byte a byte.
    """
    course_key, course_info = resolve_course(args["course"])
    lesson_num = int(args["lesson_num"])
    raw_urls = args.get("image_urls") or []
    if isinstance(raw_urls, str):
        raw_urls = [raw_urls]
    image_urls = [u.strip() for u in raw_urls if isinstance(u, str) and u.strip()]
    custom_filename = (args.get("filename") or "").strip()
    subfolder_name = (args.get("subfolder") or "Teleprompter").strip()
    downloads_dir = args.get("downloads_dir") or DOWNLOADS_DIR

    if not image_urls or not all(u.startswith(("https://", "http://")) for u in image_urls):
        raise ValueError(
            "'image_urls' deve conter uma ou mais URLs HTTP(S) válidas retornadas por canva/export-design."
        )

    doc_url = course_info.get("google_doc")
    if not doc_url:
        raise ValueError(f"O curso '{course_key}' não possui 'google_doc' configurado.")
    apostila_id = extract_doc_id(doc_url)

    s = get_session()

    # 1. Locate sibling Slides folder, list regular slide PDFs (for naming + template slot fallback),
    #    and find/create the Teleprompter subfolder inside Slides.
    slides_folder = find_sibling_folder(apostila_id, "slides")
    r_slides = s.get(
        "https://www.googleapis.com/drive/v3/files",
        params={
            "q": f"'{slides_folder['id']}' in parents and mimeType!='application/vnd.google-apps.folder' and trashed=false",
            "fields": "files(id,name,mimeType,size)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "pageSize": 100,
        },
    )
    if r_slides.status_code != 200:
        raise RuntimeError(f"Erro ao listar pasta Slides ({r_slides.status_code}): {r_slides.text}")
    regular_slides = r_slides.json().get("files", [])

    telep_folder, subfolder_created = _find_or_create_drive_subfolder(
        s, slides_folder["id"], subfolder_name
    )
    r_telep = s.get(
        "https://www.googleapis.com/drive/v3/files",
        params={
            "q": f"'{telep_folder['id']}' in parents and mimeType!='application/vnd.google-apps.folder' and trashed=false",
            "fields": "files(id,name,mimeType,size)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "pageSize": 100,
        },
    )
    if r_telep.status_code != 200:
        raise RuntimeError(
            f"Erro ao listar subpasta '{telep_folder['name']}' ({r_telep.status_code}): {r_telep.text}"
        )
    existing_zips = r_telep.json().get("files", [])

    # Derive canonical ZIP filename mirroring regular slides naming:
    # '(Slides - Telep) Aula XX - <Curso>.zip'
    if custom_filename:
        zip_filename = custom_filename if custom_filename.lower().endswith(".zip") else f"{custom_filename}.zip"
    else:
        suffix = None
        for fobj in existing_zips + regular_slides:
            m_suf = re.match(
                r"^(?:\(Slides(?:\s*-\s*Telep)?\)\s*)?Aula\s+\d+\s*(-\s*.+?)\.(?:zip|pdf)$",
                fobj["name"],
                re.IGNORECASE,
            )
            if m_suf:
                suffix = m_suf.group(1)
                break
        if not suffix:
            ap_meta = s.get(
                f"https://www.googleapis.com/drive/v3/files/{apostila_id}",
                params={"fields": "name", "supportsAllDrives": "true"},
            ).json()
            clean_course = re.sub(
                r"^Apostila\s*[-–:]\s*", "", ap_meta.get("name", course_key), flags=re.IGNORECASE
            ).strip()
            suffix = f"- {clean_course}"
        zip_filename = f"(Slides - Telep) Aula {lesson_num:02d} {suffix}.zip"

    # 2. Download PNG(s) (or pre-packaged ZIP from Canva) and produce ONLY the .zip in Downloads
    os.makedirs(downloads_dir, exist_ok=True)
    local_zip_path = os.path.join(downloads_dir, zip_filename)
    tmp_local_path = local_zip_path + ".building"

    slide_count = 0
    try:
        if len(image_urls) == 1:
            dl = requests.get(image_urls[0], timeout=180, allow_redirects=True)
            if dl.status_code != 200:
                raise RuntimeError(
                    f"Erro ao baixar exportação do Canva ({dl.status_code}): {dl.text[:300]}"
                )
            payload = dl.content
            if payload.startswith(b"PK\x03\x04"):
                with open(tmp_local_path, "wb") as out_f:
                    out_f.write(payload)
                with zipfile.ZipFile(tmp_local_path, "r") as zf:
                    if zf.testzip() is not None:
                        raise RuntimeError("Arquivo ZIP baixado do Canva está corrompido.")
                    slide_count = len(
                        [n for n in zf.namelist() if not n.endswith("/") and not n.startswith("__MACOSX/")]
                    )
            elif payload.startswith(b"\x89PNG\r\n\x1a\n"):
                with zipfile.ZipFile(tmp_local_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    zf.writestr("1.png", payload)
                slide_count = 1
            else:
                raise RuntimeError(
                    f"Arquivo baixado da URL não é PNG nem ZIP válido (header={payload[:16]!r})."
                )
        else:
            with zipfile.ZipFile(tmp_local_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for idx, url in enumerate(image_urls, start=1):
                    dl = requests.get(url, timeout=180, allow_redirects=True)
                    if dl.status_code != 200:
                        raise RuntimeError(
                            f"Erro ao baixar slide {idx} do Canva ({dl.status_code}): {dl.text[:300]}"
                        )
                    img_bytes = dl.content
                    if img_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
                        ext = "png"
                    elif img_bytes.startswith(b"\xff\xd8\xff"):
                        ext = "jpg"
                    else:
                        raise RuntimeError(
                            f"Slide {idx} baixado não é imagem PNG/JPG válida (header={img_bytes[:16]!r})."
                        )
                    zf.writestr(f"{idx}.{ext}", img_bytes)
                    slide_count += 1

        os.replace(tmp_local_path, local_zip_path)
    except Exception:
        if os.path.exists(tmp_local_path):
            os.remove(tmp_local_path)
        raise

    # Compute local size + MD5 of the final ZIP
    md5_hasher = hashlib.md5()
    total_bytes = 0
    with open(local_zip_path, "rb") as f_in:
        for chunk in iter(lambda: f_in.read(1024 * 1024), b""):
            md5_hasher.update(chunk)
            total_bytes += len(chunk)
    local_md5 = md5_hasher.hexdigest()

    # 3. Upload (or update in-place) ZIP in Drive folder 'Slides/<subfolder>'
    existing_target = next(
        (
            fobj
            for fobj in existing_zips
            if norm_key(fobj["name"]) == norm_key(zip_filename)
            or re.search(rf"\bAula\s+0*{lesson_num}\b", fobj["name"], re.IGNORECASE)
        ),
        None,
    )

    updated_existing = False
    created_temp_id = None

    if existing_target:
        target_file_id = existing_target["id"]
        updated_existing = True
    else:
        slot_candidates = existing_zips or regular_slides
        if not slot_candidates:
            raise RuntimeError(
                f"Nem a subpasta '{telep_folder['name']}' nem a pasta '{slides_folder['name']}' no Drive "
                f"possuem um arquivo modelo para duplicar via Apps Script. "
                f"O ZIP já foi salvo em {local_zip_path}; suba o primeiro arquivo manualmente uma única vez."
            )
        smallest_slot = min(slot_candidates, key=lambda x: int(x.get("size") or 10**12))
        copy_res = _duplicate_file_via_apps_script(
            template_file_id=smallest_slot["id"],
            folder_id=telep_folder["id"],
            new_name=zip_filename,
        )
        target_file_id = copy_res["id"]
        created_temp_id = target_file_id

    try:
        meta = _resumable_upload_file(
            s, target_file_id, local_zip_path, total_bytes, mime_type="application/zip"
        )
    except Exception:
        if created_temp_id:
            s.patch(
                f"https://www.googleapis.com/drive/v3/files/{created_temp_id}",
                json={"trashed": True},
            )
        raise

    if int(meta.get("size", -1)) != total_bytes or meta.get("md5Checksum") != local_md5:
        raise RuntimeError(
            f"Falha de integridade no upload do ZIP de slides de teleprompter: "
            f"esperado size={total_bytes} md5={local_md5}, recebido {meta}"
        )

    return {
        "status": "ok",
        "course": course_key,
        "lesson_num": lesson_num,
        "zip_filename": zip_filename,
        "local_zip_path": local_zip_path,
        "slide_count": slide_count,
        "bytes": total_bytes,
        "size_mb": round(total_bytes / (1024 * 1024), 2),
        "md5": local_md5,
        "updated_existing": updated_existing,
        "subfolder_created": subfolder_created,
        "drive_file_id": meta["id"],
        "drive_file_url": meta.get("webViewLink") or f"https://drive.google.com/file/d/{meta['id']}/view",
        "drive_folder_name": f"{slides_folder['name']}/{telep_folder['name']}",
        "drive_folder_url": f"https://drive.google.com/drive/folders/{telep_folder['id']}",
    }


def _list_binary_files_in_folder(s: AuthorizedSession, folder_id: str) -> List[Dict[str, Any]]:
    """List non-folder, non-Google-Workspace binary files inside a Drive folder (with sizes)."""
    r = s.get(
        "https://www.googleapis.com/drive/v3/files",
        params={
            "q": f"'{folder_id}' in parents and mimeType!='application/vnd.google-apps.folder' and trashed=false",
            "fields": "files(id,name,mimeType,size)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "pageSize": 100,
        },
    )
    if r.status_code != 200:
        raise RuntimeError(f"Erro ao listar arquivos da pasta {folder_id} ({r.status_code}): {r.text}")
    files = r.json().get("files", [])
    return [f for f in files if not (f.get("mimeType") or "").startswith("application/vnd.google-apps.")]


def _find_smallest_binary_slot(
    s: AuthorizedSession, apostila_id: str, primary_folder_id: Optional[str] = None
) -> Dict[str, Any]:
    """
    Locate the smallest existing binary file (PDF/ZIP/etc., never a native Google Doc)
    to duplicate via Apps Script as a personal-Drive-owned upload slot.
    Searches primary_folder_id first, then falls back to sibling 'Aulas em PDF' and 'Slides'.
    """
    candidates: List[Dict[str, Any]] = []
    if primary_folder_id:
        candidates = _list_binary_files_in_folder(s, primary_folder_id)

    if not candidates:
        for kw in ("pdf", "slides"):
            try:
                sib = find_sibling_folder(apostila_id, kw)
                candidates = _list_binary_files_in_folder(s, sib["id"])
                if candidates:
                    break
            except Exception:
                continue

    if not candidates:
        raise RuntimeError(
            "Nenhum arquivo binário modelo (PDF/ZIP) encontrado nas pastas do curso para duplicar via Apps Script."
        )
    return min(candidates, key=lambda x: int(x.get("size") or 10**12))


def _upload_binary_to_drive_folder(
    s: AuthorizedSession,
    apostila_id: str,
    folder_id: str,
    filename: str,
    local_path: str,
    mime_type: str = "application/pdf",
) -> Tuple[Dict[str, Any], bool, str, int]:
    """
    Upload or update-in-place a binary file inside folder_id using Apps Script slot duplication
    (when creating a new file) + Drive resumable upload + strict size & MD5 validation.
    Returns (drive_meta, updated_existing, local_md5, total_bytes).
    """
    md5_hasher = hashlib.md5()
    total_bytes = 0
    with open(local_path, "rb") as f_in:
        for chunk in iter(lambda: f_in.read(1024 * 1024), b""):
            md5_hasher.update(chunk)
            total_bytes += len(chunk)
    local_md5 = md5_hasher.hexdigest()

    existing_files = _list_binary_files_in_folder(s, folder_id)
    existing_target = next(
        (fobj for fobj in existing_files if norm_key(fobj["name"]) == norm_key(filename)),
        None,
    )

    updated_existing = False
    created_temp_id: Optional[str] = None

    if existing_target:
        target_file_id = existing_target["id"]
        updated_existing = True
    else:
        template_slot = _find_smallest_binary_slot(s, apostila_id, primary_folder_id=folder_id)
        copy_res = _duplicate_file_via_apps_script(
            template_file_id=template_slot["id"],
            folder_id=folder_id,
            new_name=filename,
        )
        target_file_id = copy_res["id"]
        created_temp_id = target_file_id

    try:
        meta = _resumable_upload_file(s, target_file_id, local_path, total_bytes, mime_type=mime_type)
    except Exception:
        if created_temp_id:
            s.patch(
                f"https://www.googleapis.com/drive/v3/files/{created_temp_id}",
                json={"trashed": True},
            )
        raise

    if int(meta.get("size", -1)) != total_bytes or meta.get("md5Checksum") != local_md5:
        raise RuntimeError(
            f"Falha de integridade no upload de '{filename}': "
            f"esperado size={total_bytes} md5={local_md5}, recebido {meta}"
        )
    return meta, updated_existing, local_md5, total_bytes


def _prepare_cover_image(
    image_path: str, page_width_pt: float, page_height_pt: float, crop_to_page_aspect: bool
) -> Tuple[str, str, Optional[str], Tuple[int, int]]:
    """
    Validate local cover image and optionally center-crop it to the exact page aspect ratio
    (e.g., A4 1:sqrt(2)) without modifying the source file.
    Returns (effective_path, mime_type, temp_path_to_cleanup, (width_px, height_px)).
    """
    if not os.path.isfile(image_path):
        raise FileNotFoundError(f"Imagem de capa não encontrada: {image_path}")

    with open(image_path, "rb") as f:
        hdr = f.read(16)
    if hdr.startswith(b"\xff\xd8\xff"):
        mime_type = "image/jpeg"
        ext = ".jpg"
    elif hdr.startswith(b"\x89PNG\r\n\x1a\n"):
        mime_type = "image/png"
        ext = ".png"
    else:
        raise ValueError(f"Formato de imagem não suportado (esperado JPEG ou PNG): {image_path}")

    try:
        from PIL import Image
    except ImportError:
        return image_path, mime_type, None, (0, 0)

    with Image.open(image_path) as img:
        w, h = img.size
        target_ratio = page_width_pt / page_height_pt
        cur_ratio = w / float(h)

        if not crop_to_page_aspect or abs(cur_ratio - target_ratio) < 0.003:
            return image_path, mime_type, None, (w, h)

        if cur_ratio > target_ratio:
            # Too wide (e.g. 3:4 vs A4): trim left/right equally
            new_w = max(1, int(round(h * target_ratio)))
            left = (w - new_w) // 2
            box = (left, 0, left + new_w, h)
        else:
            # Too tall (e.g. 2:3 vs A4): anchor at top (top=0) to protect top-corner logos
            new_h = max(1, int(round(w / target_ratio)))
            box = (0, 0, w, new_h)

        cropped = img.crop(box)
        if mime_type == "image/jpeg" and cropped.mode not in ("RGB", "L"):
            cropped = cropped.convert("RGB")
        fd, tmp_path = tempfile.mkstemp(prefix="ebd_cover_a4_", suffix=ext)
        os.close(fd)
        if mime_type == "image/jpeg":
            cropped.save(tmp_path, format="JPEG", quality=95, subsampling=0)
        else:
            cropped.save(tmp_path, format="PNG")
        return tmp_path, mime_type, tmp_path, cropped.size


def tool_insert_cover_image(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Insere (ou substitui) uma imagem de capa em página cheia (A4, margens 0 pt na Seção 1)
    como 1ª página da aba 'Revisada' da apostila do curso no Google Docs, preservando 100%
    das margens e formatação da Seção 2 ('Introdução ao curso' em diante) e validando no PDF
    exportado que a capa ocupa exatamente a Página 1 sem página em branco intermediária.
    """
    course_key, course_info = resolve_course(args["course"])
    image_path = (args.get("image_path") or "").strip()
    tab_name = (args.get("tab") or "Revisada").strip()
    crop_to_page_aspect = bool(args.get("crop_to_page_aspect", True))

    if not image_path:
        raise ValueError("'image_path' é obrigatório.")

    doc_url = course_info.get("google_doc")
    if not doc_url:
        raise ValueError(f"O curso '{course_key}' não possui 'google_doc' configurado.")
    doc_id = extract_doc_id(doc_url)

    s = get_session()
    doc = fetch_doc(doc_id)
    target_tab = get_tab_by_title(doc, tab_name)
    if not target_tab:
        avail = [t.get("tabProperties", {}).get("title") for t in doc.get("tabs", [])]
        raise ValueError(f"Aba '{tab_name}' não encontrada. Abas disponíveis: {avail}")

    tab_id = target_tab["tabProperties"]["tabId"]
    dt = target_tab["documentTab"]
    ds = dt.get("documentStyle", {})
    page_w = float(ds.get("pageSize", {}).get("width", {}).get("magnitude", 595.27559))
    page_h = float(ds.get("pageSize", {}).get("height", {}).get("magnitude", 841.88976))

    def _pt(key: str, default: float) -> Dict[str, Any]:
        val = ds.get(key)
        if isinstance(val, dict) and "magnitude" in val:
            return {"magnitude": val["magnitude"], "unit": val.get("unit", "PT")}
        return {"magnitude": default, "unit": "PT"}

    orig_margins = {
        "marginTop": _pt("marginTop", 72.0),
        "marginBottom": _pt("marginBottom", 72.0),
        "marginLeft": _pt("marginLeft", 72.0),
        "marginRight": _pt("marginRight", 72.0),
        "marginHeader": _pt("marginHeader", 36.0),
        "marginFooter": _pt("marginFooter", 36.0),
    }

    eff_img_path, mime_type, tmp_local_crop, img_dims = _prepare_cover_image(
        image_path, page_w, page_h, crop_to_page_aspect
    )

    # Locate first real content heading (e.g. 'Introdução ao curso' or 'Aula 01')
    body = dt.get("body", {}).get("content", [])
    first_heading_el = None
    first_heading_txt = ""
    for el in body:
        if "paragraph" not in el:
            continue
        p = el["paragraph"]
        st = p.get("paragraphStyle", {}).get("namedStyleType", "")
        raw_txt = paragraph_clean_text(p).replace("\ue907", "").strip()
        if st == "HEADING_1" and raw_txt:
            first_heading_el = el
            first_heading_txt = raw_txt
            break
    if not first_heading_el:
        raise RuntimeError(
            f"Não foi possível localizar o primeiro título HEADING_1 na aba '{tab_name}'."
        )

    # Remove existing cover page before first_heading_el if present (idempotent)
    replaced_existing = False
    if first_heading_el["startIndex"] > 1:
        has_unexpected_text = False
        for el in body:
            si = el.get("startIndex")
            ei = el.get("endIndex")
            if si is None or si < 1 or ei > first_heading_el["startIndex"]:
                continue
            if "paragraph" in el:
                clean = paragraph_clean_text(el["paragraph"]).replace("\ue907", "").strip()
                if clean:
                    has_unexpected_text = True
                    break
        if has_unexpected_text:
            raise RuntimeError(
                f"Existe texto antes de '{first_heading_txt}' na aba '{tab_name}'; "
                "abortando para evitar apagar conteúdo."
            )
        r_del = s.post(
            f"https://docs.googleapis.com/v1/documents/{doc_id}:batchUpdate",
            json={
                "requests": [
                    {
                        "deleteContentRange": {
                            "range": {
                                "startIndex": 1,
                                "endIndex": first_heading_el["startIndex"],
                                "tabId": tab_id,
                            }
                        }
                    }
                ]
            },
        )
        if r_del.status_code != 200:
            raise RuntimeError(f"Erro ao remover capa anterior ({r_del.status_code}): {r_del.text}")
        replaced_existing = True

    # Upload cover image temporarily to Drive and expose reader link for Docs insertInlineImage
    parent_folder_id = get_parent_folder_id(doc_id)
    ext = ".jpg" if mime_type == "image/jpeg" else ".png"
    tmp_drive_name = f"_tmp_cover_ebd_{re.sub(r'[^a-z0-9]+', '_', norm_key(course_key))}{ext}"
    template_slot = _find_smallest_binary_slot(s, doc_id)
    copy_res = _duplicate_file_via_apps_script(
        template_file_id=template_slot["id"],
        folder_id=parent_folder_id,
        new_name=tmp_drive_name,
    )
    tmp_drive_id = copy_res["id"]

    try:
        total_img_bytes = os.path.getsize(eff_img_path)
        _resumable_upload_file(s, tmp_drive_id, eff_img_path, total_img_bytes, mime_type=mime_type)

        r_perm = s.post(
            f"https://www.googleapis.com/drive/v3/files/{tmp_drive_id}/permissions",
            params={"supportsAllDrives": "true"},
            json={"role": "reader", "type": "anyone"},
            timeout=60,
        )
        if r_perm.status_code not in (200, 201):
            raise RuntimeError(
                f"Erro ao liberar leitura temporária da imagem de capa ({r_perm.status_code}): {r_perm.text}"
            )
        img_uri = f"https://drive.google.com/uc?export=download&id={tmp_drive_id}"

        # Step 1: Remove empty default headers/footers that reserve vertical space on Page 1,
        # and insert empty cover paragraph + NEXT_PAGE section break before first_heading
        hf_reqs: List[Dict[str, Any]] = []
        headers_map = dt.get("headers") or {}
        footers_map = dt.get("footers") or {}

        def _segment_is_empty(seg: Dict[str, Any]) -> bool:
            txt_parts = []
            for c in seg.get("content", []):
                if "paragraph" in c:
                    for el in c["paragraph"].get("elements", []):
                        if "inlineObjectElement" in el:
                            return False
                        tr = el.get("textRun")
                        if tr:
                            txt_parts.append(tr.get("content", ""))
                elif "table" in c:
                    return False
            return not "".join(txt_parts).strip()

        has_nonempty_hf = False
        for hid, hobj in headers_map.items():
            if _segment_is_empty(hobj):
                hf_reqs.append({"deleteHeader": {"headerId": hid, "tabId": tab_id}})
            else:
                has_nonempty_hf = True
        for fid, fobj in footers_map.items():
            if _segment_is_empty(fobj):
                hf_reqs.append({"deleteFooter": {"footerId": fid, "tabId": tab_id}})
            else:
                has_nonempty_hf = True

        sec_setup_reqs: List[Dict[str, Any]] = list(hf_reqs)
        sec_setup_reqs.extend(
            [
                {"insertText": {"location": {"index": 1, "tabId": tab_id}, "text": "\n"}},
                {
                    "insertSectionBreak": {
                        "location": {"index": 2, "tabId": tab_id},
                        "sectionType": "NEXT_PAGE",
                    }
                },
            ]
        )

        r_sec = s.post(
            f"https://docs.googleapis.com/v1/documents/{doc_id}:batchUpdate",
            json={"requests": sec_setup_reqs},
        )
        if r_sec.status_code != 200:
            raise RuntimeError(
                f"Erro ao criar seção da capa na aba '{tab_name}' ({r_sec.status_code}): {r_sec.text}"
            )

        # Re-fetch doc to read exact section/paragraph indices
        doc2 = fetch_doc(doc_id)
        tab2 = get_tab_by_title(doc2, tab_name)
        body2 = tab2["documentTab"]["body"]["content"]

        sec2_break = next(
            (el for el in body2 if "sectionBreak" in el and (el.get("startIndex") or 0) >= 1),
            None,
        )
        if not sec2_break:
            raise RuntimeError("Quebra de seção NEXT_PAGE não localizada após inserção.")

        # Delete redundant empty paragraph break(s) inside Section 1 so the cover image sits in
        # the single paragraph directly preceding the NEXT_PAGE sectionBreak (allows true 0-margin full-bleed).
        sec1_paras = [
            el for el in body2 if "paragraph" in el and el.get("endIndex", 0) <= sec2_break["startIndex"]
        ]
        if len(sec1_paras) > 1:
            extra_start = sec1_paras[0]["endIndex"] - 1
            extra_end = sec2_break["startIndex"] - 1
            if extra_end > extra_start:
                s.post(
                    f"https://docs.googleapis.com/v1/documents/{doc_id}:batchUpdate",
                    json={
                        "requests": [
                            {
                                "deleteContentRange": {
                                    "range": {
                                        "startIndex": extra_start,
                                        "endIndex": extra_end,
                                        "tabId": tab_id,
                                    }
                                }
                            }
                        ]
                    },
                )
                doc2 = fetch_doc(doc_id)
                tab2 = get_tab_by_title(doc2, tab_name)
                body2 = tab2["documentTab"]["body"]["content"]
                sec2_break = next(
                    (el for el in body2 if "sectionBreak" in el and (el.get("startIndex") or 0) >= 1),
                    None,
                )

        sec2_start = sec2_break["startIndex"]
        sec2_end = sec2_break["endIndex"]

        # Find first heading paragraph right after sec2_break
        post_heading_el = next(
            (el for el in body2 if "paragraph" in el and el.get("startIndex", 0) >= sec2_end),
            None,
        )

        # Step 2: Zero margins on Section 1, restore original margins on Section 2, clean cover para
        zero_pt = {"magnitude": 0.0, "unit": "PT"}
        sec1_style: Dict[str, Any] = {
            "marginTop": zero_pt,
            "marginBottom": zero_pt,
            "marginLeft": zero_pt,
            "marginRight": zero_pt,
            "marginHeader": zero_pt,
            "marginFooter": zero_pt,
        }
        sec1_fields = ["marginTop", "marginBottom", "marginLeft", "marginRight", "marginHeader", "marginFooter"]
        if has_nonempty_hf:
            sec1_style["useFirstPageHeaderFooter"] = True
            sec1_fields.append("useFirstPageHeaderFooter")

        style_reqs: List[Dict[str, Any]] = [
            {
                "updateSectionStyle": {
                    "range": {"startIndex": 0, "endIndex": sec2_start, "tabId": tab_id},
                    "sectionStyle": sec1_style,
                    "fields": ",".join(sec1_fields),
                }
            },
            {
                "updateSectionStyle": {
                    "range": {"startIndex": sec2_start, "endIndex": sec2_end, "tabId": tab_id},
                    "sectionStyle": orig_margins,
                    "fields": "marginTop,marginBottom,marginLeft,marginRight,marginHeader,marginFooter",
                }
            },
            {
                "updateParagraphStyle": {
                    "range": {"startIndex": 1, "endIndex": sec2_start, "tabId": tab_id},
                    "paragraphStyle": {
                        "namedStyleType": "NORMAL_TEXT",
                        "alignment": "CENTER",
                        "spaceAbove": zero_pt,
                        "spaceBelow": zero_pt,
                        "lineSpacing": 100,
                        "indentFirstLine": zero_pt,
                        "indentStart": zero_pt,
                        "indentEnd": zero_pt,
                        "pageBreakBefore": False,
                    },
                    "fields": (
                        "namedStyleType,alignment,spaceAbove,spaceBelow,lineSpacing,"
                        "indentFirstLine,indentStart,indentEnd,pageBreakBefore"
                    ),
                }
            },
            {
                "updateTextStyle": {
                    "range": {"startIndex": 1, "endIndex": sec2_start, "tabId": tab_id},
                    "textStyle": {"fontSize": {"magnitude": 1.0, "unit": "PT"}},
                    "fields": "fontSize",
                }
            },
        ]
        if post_heading_el:
            style_reqs.append(
                {
                    "updateParagraphStyle": {
                        "range": {
                            "startIndex": post_heading_el["startIndex"],
                            "endIndex": post_heading_el["endIndex"],
                            "tabId": tab_id,
                        },
                        "paragraphStyle": {"pageBreakBefore": False},
                        "fields": "pageBreakBefore",
                    }
                }
            )

        r_st = s.post(
            f"https://docs.googleapis.com/v1/documents/{doc_id}:batchUpdate",
            json={"requests": style_reqs},
        )
        if r_st.status_code != 200:
            raise RuntimeError(
                f"Erro ao configurar margens/estilos da capa ({r_st.status_code}): {r_st.text}"
            )

        # Step 3: Insert inline cover image and verify via exported PDF that Page 1 = Cover & Page 2 = Intro
        heading_compact = _compact_norm(first_heading_txt)[:20]
        img_ratio = (img_dims[0] / float(img_dims[1])) if img_dims[0] and img_dims[1] else (page_w / page_h)
        chosen_size_pt: Tuple[float, float] = (page_w, page_h)
        first_heading_page = None
        est_pages = 0
        height_deltas = [0.0, 0.5, 1.0, 3.0, 6.0, 10.0, 15.0, 22.0]

        for attempt_idx, dh in enumerate(height_deltas):
            if attempt_idx > 0:
                # Delete previously inserted inline image (1 UTF-16 char at index 1)
                r_rm = s.post(
                    f"https://docs.googleapis.com/v1/documents/{doc_id}:batchUpdate",
                    json={
                        "requests": [
                            {
                                "deleteContentRange": {
                                    "range": {"startIndex": 1, "endIndex": 2, "tabId": tab_id}
                                }
                            }
                        ]
                    },
                )
                if r_rm.status_code != 200:
                    raise RuntimeError(
                        f"Erro ao remover imagem de capa na tentativa {attempt_idx} ({r_rm.status_code}): {r_rm.text}"
                    )

            target_h = round(page_h - dh, 2)
            target_w = round(page_w, 2) if dh == 0.0 else round(min(page_w, target_h * img_ratio), 2)
            r_ins = s.post(
                f"https://docs.googleapis.com/v1/documents/{doc_id}:batchUpdate",
                json={
                    "requests": [
                        {
                            "insertInlineImage": {
                                "uri": img_uri,
                                "location": {"index": 1, "tabId": tab_id},
                                "objectSize": {
                                    "width": {"magnitude": target_w, "unit": "PT"},
                                    "height": {"magnitude": target_h, "unit": "PT"},
                                },
                            }
                        }
                    ]
                },
            )
            if r_ins.status_code != 200:
                raise RuntimeError(
                    f"Erro ao inserir imagem de capa no Google Docs ({r_ins.status_code}): {r_ins.text}"
                )
            chosen_size_pt = (target_w, target_h)

            exp_resp = s.get(f"https://docs.google.com/document/d/{doc_id}/export?format=pdf&tab={tab_id}")
            if exp_resp.status_code != 200 or not exp_resp.content.startswith(b"%PDF"):
                break
            pages_text = _extract_pdf_pages_text(exp_resp.content)
            est_pages = len(pages_text)
            found_idx = None
            for pi, pt in enumerate(pages_text[:5]):
                if heading_compact and heading_compact in _compact_norm(pt):
                    found_idx = pi
                    break
            first_heading_page = (found_idx + 1) if found_idx is not None else None
            if first_heading_page == 2:
                break

        return {
            "status": "ok",
            "course": course_key,
            "doc_title": doc.get("title", ""),
            "doc_id": doc_id,
            "tab": tab_name,
            "tab_url": f"https://docs.google.com/document/d/{doc_id}/edit?tab={tab_id}",
            "source_image_path": image_path,
            "cropped_to_page_aspect": crop_to_page_aspect and tmp_local_crop is not None,
            "image_dimensions_px": {"width": img_dims[0], "height": img_dims[1]},
            "page_size_pt": {"width": round(page_w, 2), "height": round(page_h, 2)},
            "inserted_size_pt": {"width": chosen_size_pt[0], "height": chosen_size_pt[1]},
            "replaced_existing_cover": replaced_existing,
            "first_heading": first_heading_txt,
            "first_heading_page": first_heading_page,
            "estimated_total_pages": est_pages,
        }
    finally:
        # Revoke temporary public reader permission, then trash via Apps Script (owner) with Drive API fallback
        try:
            s.delete(
                f"https://www.googleapis.com/drive/v3/files/{tmp_drive_id}/permissions/anyoneWithLink",
                params={"supportsAllDrives": "true"},
                timeout=30,
            )
        except Exception:
            pass
        trashed_ok = False
        try:
            _trash_file_via_apps_script(tmp_drive_id)
            trashed_ok = True
        except Exception:
            pass
        if not trashed_ok:
            try:
                s.patch(
                    f"https://www.googleapis.com/drive/v3/files/{tmp_drive_id}",
                    params={"supportsAllDrives": "true"},
                    json={"trashed": True},
                    timeout=30,
                )
            except Exception:
                pass
        if tmp_local_crop and os.path.exists(tmp_local_crop):
            try:
                os.remove(tmp_local_crop)
            except Exception:
                pass


def tool_export_guidelines_pdfs(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Exporta cada aba do Google Doc de 'Ementa e diretrizes' de um curso como PDF separado
    ('Ementa - <Curso>.pdf' e 'Diretrizes - <Curso>.pdf'), salva em /mnt/c/Users/lplim/Downloads
    e faz upload/atualização automática na mesma pasta 'Ementa(s) e diretrizes' no Google Drive
    com validação MD5 byte a byte.
    """
    course_key, course_info = resolve_course(args["course"])
    downloads_dir = args.get("downloads_dir") or DOWNLOADS_DIR

    doc_url = course_info.get("google_doc")
    if not doc_url:
        raise ValueError(f"O curso '{course_key}' não possui 'google_doc' configurado.")
    apostila_id = extract_doc_id(doc_url)

    s = get_session()
    dir_folder = find_sibling_folder(apostila_id, "diretriz")
    docs = list_drive_children(dir_folder["id"], mime_type="application/vnd.google-apps.document")
    if not docs:
        raise FileNotFoundError(f"Nenhum Google Doc encontrado na pasta '{dir_folder['name']}'.")
    dir_file = next(
        (d for d in docs if "diretriz" in norm_key(d["name"]) or "ementa" in norm_key(d["name"])),
        docs[0],
    )
    dir_doc = fetch_doc(dir_file["id"])
    dir_doc_title = dir_doc.get("title") or dir_file["name"]

    clean_course = re.sub(
        r"^Ementas?\s+e\s+diretrizes\s*[-–:]\s*", "", dir_doc_title, flags=re.IGNORECASE
    ).strip()
    if not clean_course:
        clean_course = course_key

    os.makedirs(downloads_dir, exist_ok=True)
    exported: List[Dict[str, Any]] = []

    for tab in dir_doc.get("tabs", []):
        tprops = tab.get("tabProperties", {})
        tab_id = tprops.get("tabId")
        raw_tab_title = (tprops.get("title") or "").strip()
        if not tab_id or not raw_tab_title:
            continue

        nk = norm_key(raw_tab_title)
        if nk == "ementa":
            prefix = "Ementa"
        elif nk == "diretrizes":
            prefix = "Diretrizes"
        else:
            prefix = raw_tab_title

        pdf_filename = f"{prefix} - {clean_course}.pdf"
        exp_resp = s.get(
            f"https://docs.google.com/document/d/{dir_file['id']}/export?format=pdf&tab={tab_id}"
        )
        if exp_resp.status_code != 200 or not exp_resp.content.startswith(b"%PDF"):
            raise RuntimeError(
                f"Erro ao exportar aba '{raw_tab_title}' de '{dir_doc_title}' como PDF "
                f"({exp_resp.status_code}): {exp_resp.text[:300]}"
            )
        pdf_bytes = exp_resp.content
        est_pages = len(re.findall(rb"/Type\s*/Page\b", pdf_bytes))

        local_pdf_path = os.path.join(downloads_dir, pdf_filename)
        with open(local_pdf_path, "wb") as f_out:
            f_out.write(pdf_bytes)

        meta, updated_existing, local_md5, total_bytes = _upload_binary_to_drive_folder(
            s=s,
            apostila_id=apostila_id,
            folder_id=dir_folder["id"],
            filename=pdf_filename,
            local_path=local_pdf_path,
            mime_type="application/pdf",
        )
        exported.append(
            {
                "tab_title": raw_tab_title,
                "tab_id": tab_id,
                "pdf_filename": pdf_filename,
                "local_pdf_path": local_pdf_path,
                "bytes": total_bytes,
                "estimated_pages": est_pages,
                "md5": local_md5,
                "updated_existing": updated_existing,
                "drive_file_id": meta["id"],
                "drive_file_url": meta.get("webViewLink") or f"https://drive.google.com/file/d/{meta['id']}/view",
            }
        )

    return {
        "status": "ok",
        "course": course_key,
        "source_doc_title": dir_doc_title,
        "source_doc_id": dir_file["id"],
        "drive_folder_name": dir_folder["name"],
        "drive_folder_url": f"https://drive.google.com/drive/folders/{dir_folder['id']}",
        "files": exported,
    }


def _ensure_cover_page_full_bleed(pdf_bytes: bytes) -> bytes:
    """
    Remove a faixa branca residual (~1.5 pt) que o Google Docs adiciona no topo/esquerda de
    imagens inline na Página 1 ao exportar PDF. Usa incremental update PDF padrão (sem alterar
    nenhum outro objeto, fonte ou link), expandindo o recorte e a matriz da capa para sangria
    total (-1, -1, W+2, H+2) igual ao modelo Profetas maiores.
    """
    try:
        # Locate first Page object (Page 1) and its /MediaBox & /Contents ref
        page_m = re.search(
            rb"/Type\s*/Page\b(?!s)(.*?)/Contents\s+(\d+)\s+0\s+R",
            pdf_bytes,
            re.DOTALL,
        )
        if not page_m:
            return pdf_bytes
        page_dict_body = page_m.group(1)
        contents_obj_id = int(page_m.group(2))

        mb_m = re.search(
            rb"/MediaBox\s*\[\s*([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s*\]",
            page_dict_body,
        )
        if not mb_m:
            mb_m = re.search(
                rb"/MediaBox\s*\[\s*([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s*\]",
                pdf_bytes,
            )
        if not mb_m:
            return pdf_bytes
        page_w = float(mb_m.group(3)) - float(mb_m.group(1))
        page_h = float(mb_m.group(4)) - float(mb_m.group(2))

        obj_pat = re.compile(
            rf"\b{contents_obj_id}\s+0\s+obj\b(.*?)\bendobj\b".encode("ascii"),
            re.DOTALL,
        )
        obj_m = obj_pat.search(pdf_bytes)
        if not obj_m:
            return pdf_bytes
        obj_body = obj_m.group(1)
        sm = re.search(rb"stream\r?\n(.*?)\r?\nendstream", obj_body, re.DOTALL)
        if not sm:
            return pdf_bytes
        raw_stream = sm.group(1)
        is_flate = b"/FlateDecode" in obj_body
        txt = (
            zlib.decompress(raw_stream).decode("latin1")
            if is_flate
            else raw_stream.decode("latin1")
        )

        # Only patch if Page 1 is a single cover image with no visible text (Tj/TJ)
        if "Do" not in txt or re.search(r"\bTJ\b|\bTj\b", txt):
            return pdf_bytes

        clip_img_m = re.search(
            r"(?m)^([+-]?\d*\.?\d+)\s+([+-]?\d*\.?\d+)\s+([+-]?\d*\.?\d+)\s+([+-]?\d*\.?\d+)\s+re\r?\nW\*?\s+n",
            txt,
        )
        if not clip_img_m:
            return pdf_bytes
        cm_m = re.search(
            r"(?m)^([+-]?\d*\.?\d+)\s+0\s+0\s+-([+-]?\d*\.?\d+)\s+([+-]?\d*\.?\d+)\s+([+-]?\d*\.?\d+)\s+cm$",
            txt[clip_img_m.end() :],
        )
        if not cm_m:
            return pdf_bytes

        cx, cy, cw, ch = map(float, clip_img_m.groups())
        mw, mh, mx, my2 = map(float, cm_m.groups())
        if not (0.0 < cx <= 6.0 and 0.0 < cy <= 6.0 and cw >= page_w * 0.90 and ch >= page_h * 0.90):
            return pdf_bytes
        if not (0.0 < mx <= 6.0 and mw >= page_w * 0.90 and mh >= page_h * 0.90):
            return pdf_bytes

        # Snap to exact full-bleed (-1, -1, W+2, H+2) matching Profetas maiores
        bleed_w = round(page_w + 2.0, 2)
        bleed_h = round(page_h + 2.0, 2)
        new_clip = f"-1 -1 {bleed_w} {bleed_h} re\nW* n"
        new_cm = f"{bleed_w} 0 0 -{bleed_h} -1 {round(page_h + 1.0, 2)} cm"

        cm_abs_start = clip_img_m.end() + cm_m.start()
        cm_abs_end = clip_img_m.end() + cm_m.end()
        new_txt = (
            txt[: clip_img_m.start()]
            + new_clip
            + txt[clip_img_m.end() : cm_abs_start]
            + new_cm
            + txt[cm_abs_end:]
        )

        # Parse original trailer + startxref for standard PDF incremental update
        tail = pdf_bytes[-2048:]
        tr_m = re.search(rb"trailer\s*<<(.*?)>>\s*startxref\s*(\d+)\s*%%EOF", tail, re.DOTALL)
        if not tr_m:
            return pdf_bytes
        tr_dict = tr_m.group(1)
        prev_xref = int(tr_m.group(2))
        size_m = re.search(rb"/Size\s+(\d+)", tr_dict)
        root_m = re.search(rb"/Root\s+(\d+\s+\d+\s+R)", tr_dict)
        info_m = re.search(rb"/Info\s+(\d+\s+\d+\s+R)", tr_dict)
        if not size_m or not root_m:
            return pdf_bytes

        new_stream_bytes = zlib.compress(new_txt.encode("latin1"))
        base = pdf_bytes if pdf_bytes.endswith(b"\n") else (pdf_bytes + b"\n")
        obj_offset = len(base)
        obj_chunk = (
            f"{contents_obj_id} 0 obj\n<</Filter /FlateDecode\n/Length {len(new_stream_bytes)}>>\nstream\n".encode("ascii")
            + new_stream_bytes
            + b"\nendstream\nendobj\n"
        )
        xref_offset = obj_offset + len(obj_chunk)
        info_part = (b"\n/Info " + info_m.group(1)) if info_m else b""
        xref_chunk = (
            f"xref\n{contents_obj_id} 1\n{obj_offset:010d} 00000 n \n".encode("ascii")
            + b"trailer\n<</Size "
            + size_m.group(1)
            + b"\n/Root "
            + root_m.group(1)
            + info_part
            + f"\n/Prev {prev_xref}>>\nstartxref\n{xref_offset}\n%%EOF\n".encode("ascii")
        )
        return base + obj_chunk + xref_chunk
    except Exception:
        return pdf_bytes


def tool_export_full_apostila_pdf(args: Dict[str, Any]) -> Dict[str, Any]:
    """
    Exporta integralmente a aba 'Revisada' da apostila do curso como PDF mantendo o nome
    exato do Google Doc ('Apostila - <Curso>.pdf'), salva em /mnt/c/Users/lplim/Downloads e
    faz upload/atualização automática na pasta irmã 'Aulas em PDF' do Google Drive com validação MD5.
    """
    course_key, course_info = resolve_course(args["course"])
    tab_name = (args.get("tab") or "Revisada").strip()
    downloads_dir = args.get("downloads_dir") or DOWNLOADS_DIR
    check_orphans = bool(args.get("check_orphans", True))

    doc_url = course_info.get("google_doc")
    if not doc_url:
        raise ValueError(f"O curso '{course_key}' não possui 'google_doc' configurado.")
    doc_id = extract_doc_id(doc_url)

    s = get_session()
    doc = fetch_doc(doc_id)
    doc_title = (doc.get("title") or f"Apostila - {course_key}").strip()

    target_tab = get_tab_by_title(doc, tab_name)
    if not target_tab:
        avail = [t.get("tabProperties", {}).get("title") for t in doc.get("tabs", [])]
        raise ValueError(f"Aba '{tab_name}' não encontrada. Abas disponíveis: {avail}")
    tab_id = target_tab["tabProperties"]["tabId"]

    exp_resp = s.get(
        f"https://docs.google.com/document/d/{doc_id}/export?format=pdf&tab={tab_id}"
    )
    if exp_resp.status_code != 200 or not exp_resp.content.startswith(b"%PDF"):
        raise RuntimeError(
            f"Erro ao exportar '{doc_title}' (aba '{tab_name}') como PDF "
            f"({exp_resp.status_code}): {exp_resp.text[:300]}"
        )
    pdf_bytes = _ensure_cover_page_full_bleed(exp_resp.content)
    est_pages = len(re.findall(rb"/Type\s*/Page\b", pdf_bytes))

    orphan_headings_detected: List[str] = []
    if check_orphans:
        body_els = target_tab.get("documentTab", {}).get("body", {}).get("content", [])
        orphans = _find_orphan_headings_in_pdf(pdf_bytes, body_els)
        orphan_headings_detected = [title_txt for title_txt, _ in orphans]

    pdf_filename = doc_title if doc_title.lower().endswith(".pdf") else f"{doc_title}.pdf"
    os.makedirs(downloads_dir, exist_ok=True)
    local_pdf_path = os.path.join(downloads_dir, pdf_filename)
    with open(local_pdf_path, "wb") as f_out:
        f_out.write(pdf_bytes)

    pdf_folder = find_sibling_folder(doc_id, "pdf")
    meta, updated_existing, local_md5, total_bytes = _upload_binary_to_drive_folder(
        s=s,
        apostila_id=doc_id,
        folder_id=pdf_folder["id"],
        filename=pdf_filename,
        local_path=local_pdf_path,
        mime_type="application/pdf",
    )

    return {
        "status": "ok",
        "course": course_key,
        "doc_title": doc_title,
        "tab": tab_name,
        "pdf_filename": pdf_filename,
        "local_pdf_path": local_pdf_path,
        "bytes": total_bytes,
        "size_mb": round(total_bytes / (1024 * 1024), 2),
        "estimated_pages": est_pages,
        "orphan_headings_detected": orphan_headings_detected,
        "md5": local_md5,
        "updated_existing": updated_existing,
        "drive_file_id": meta["id"],
        "drive_file_url": meta.get("webViewLink") or f"https://drive.google.com/file/d/{meta['id']}/view",
        "drive_folder_name": pdf_folder["name"],
        "drive_folder_url": f"https://drive.google.com/drive/folders/{pdf_folder['id']}",
    }


# ---------------------------------------------------------------------------
# MCP Schema & JSON-RPC 2.0 Stdio Loop
# ---------------------------------------------------------------------------

TOOLS_SCHEMA = [
    {
        "name": "list_courses",
        "description": "Lista todos os cursos cadastrados em cursos_registrados.json com seus caminhos locais, links do Google Docs e IDs de pastas do Canva.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "read_lesson",
        "description": (
            "Lê uma aula diretamente do Google Docs da apostila do curso. "
            "Com tab='auto' (padrão), verifica se a aula já está na aba 'Revisada' (ex.: casa com a última aula lá) "
            "para preservar comentários; caso contrário, lê da aba 'Tmp'. "
            "Retorna JSON estruturado com título, versículo-chave, introdução, tópicos (parágrafos lógicos limpos), "
            "Ideia Central, Perguntas para reflexão/discussão, Tarefas de casa e Markdown reconstruído. "
            "Se save_local_md=true, salva automaticamente o checkpoint .md local no repositório revisao_ebd."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "course": {"type": "string", "description": "Nome do curso (ex.: 'filipenses', 'profetas menores', 'jornada batista')."},
                "lesson_num": {"type": "integer", "description": "Número inteiro da aula (ex.: 0, 6, 7)."},
                "tab": {"type": "string", "description": "'auto' (padrão), 'Revisada' ou 'Tmp'.", "default": "auto"},
                "save_local_md": {"type": "boolean", "description": "Se true, salva/atualiza o checkpoint .md local da aula.", "default": False},
            },
            "required": ["course", "lesson_num"],
            "additionalProperties": False,
        },
    },
    {
        "name": "read_guidelines",
        "description": (
            "Lê as Diretrizes (ou Ementa, se lesson_num=0) de uma aula diretamente do Google Doc na pasta irmã "
            "'Ementa(s) e diretrizes' no Google Drive do curso."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "course": {"type": "string", "description": "Nome do curso."},
                "lesson_num": {"type": "integer", "description": "Número inteiro da aula (0 para Ementa geral)."},
            },
            "required": ["course", "lesson_num"],
            "additionalProperties": False,
        },
    },
    {
        "name": "apply_lesson_edits",
        "description": (
            "Aplica correções mecânicas diretamente na aba ativa ('Revisada' ou 'Tmp') do Google Doc da apostila, "
            "preservando 100% da formatação inline e comentários. Atualiza opcionalmente o arquivo .md checkpoint local."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "course": {"type": "string", "description": "Nome do curso."},
                "lesson_num": {"type": "integer", "description": "Número inteiro da aula."},
                "tab": {"type": "string", "description": "'auto' (padrão), 'Revisada' ou 'Tmp'.", "default": "auto"},
                "update_local_md": {"type": "boolean", "description": "Se true, atualiza o .md local após editar o Google Doc. Padrão: false.", "default": False},
                "replacements": {
                    "type": "array",
                    "description": "Lista de substituições exatas de texto a aplicar apenas dentro do intervalo desta aula.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "old": {"type": "string"},
                            "new": {"type": "string"},
                        },
                        "required": ["old", "new"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["course", "lesson_num", "replacements"],
            "additionalProperties": False,
        },
    },
    {
        "name": "promote_tmp_to_revisada",
        "description": (
            "Copia a aula finalizada da aba 'Tmp' para o final da aba 'Revisada' (com quebra de página e preservando "
            "HEADING_1, HEADING_2, listas numeradas, negrito, itálico e links). "
            "DEVE ser chamada somente após aprovação explícita do usuário. Aborta se a aula já existir na 'Revisada'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "course": {"type": "string", "description": "Nome do curso."},
                "lesson_num": {"type": "integer", "description": "Número inteiro da aula."},
                "clear_tmp": {"type": "boolean", "description": "Se true, limpa a aba 'Tmp' após copiar. Padrão: false.", "default": False},
            },
            "required": ["course", "lesson_num"],
            "additionalProperties": False,
        },
    },
    {
        "name": "publish_teleprompter",
        "description": (
            "Cria (duplicando o arquivo de maior índice na pasta irmã 'Textos para teleprompter' via Apps Script) ou atualiza "
            "o Google Doc de teleprompter da aula com duas abas padronizadas: "
            "(1) primeira aba 'Revisada' (emoji ✅) com a versão reduzida final + 'Ideia Central', 'Perguntas para reflexão' e "
            "'Tarefas de casa' copiados integralmente da apostila; "
            "(2) segunda aba 'Original' (emoji ✍🏽) com a versão longa/completa (quando original_paragraphs for informado). "
            "Por padrão, também baixa automaticamente apenas a aba 'Revisada' em formato .docx para /mnt/c/Users/lplim/Downloads "
            "com o título do documento (ex.: '(Telep) Aula XX - Curso YY.docx')."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "course": {"type": "string", "description": "Nome do curso."},
                "lesson_num": {"type": "integer", "description": "Número inteiro da aula."},
                "title": {"type": "string", "description": "Título da aula (HEADING_1) a gravar no topo. Se omitido, usa o da apostila."},
                "teleprompter_paragraphs": {
                    "type": "array",
                    "description": "Lista ordenada de parágrafos da versão REDUZIDA (Etapa 2) para a 1ª aba 'Revisada' (✅).",
                    "items": {"type": "string"},
                },
                "original_paragraphs": {
                    "type": "array",
                    "description": "Lista ordenada de parágrafos da versão LONGA/COMPLETA (Etapa 1) para a 2ª aba 'Original' (✍🏽).",
                    "items": {"type": "string"},
                },
                "source_tab": {"type": "string", "description": "'auto' (padrão), 'Revisada' ou 'Tmp' para buscar Ideia Central/Reflexão/Tarefas.", "default": "auto"},
                "target_doc_id": {"type": "string", "description": "Opcional: URL ou ID de um Doc de teleprompter já existente para atualizar diretamente."},
                "download_docx": {"type": "boolean", "description": "Se true (padrão), baixa automaticamente a aba 'Revisada' em .docx para Downloads.", "default": True},
                "downloads_dir": {"type": "string", "description": "Opcional: pasta local de destino do .docx (padrão: /mnt/c/Users/lplim/Downloads)."},
            },
            "required": ["course", "lesson_num", "teleprompter_paragraphs"],
            "additionalProperties": False,
        },
    },
    {
        "name": "export_lesson_pdf",
        "description": (
            "Finaliza e publica o PDF de uma aula revisada em 1 única chamada (sem prompts): "
            "(1) limpa todo o conteúdo da aba 'Tmp'; "
            "(2) copia a aula completa da aba 'Revisada' para a aba 'Tmp' preservando 100% da formatação; "
            "(3) baixa a aba 'Tmp' como PDF para /mnt/c/Users/lplim/Downloads; "
            "(4) carrega/atualiza o PDF na pasta 'Aulas em PDF' do curso no Google Drive com verificação MD5."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "course": {"type": "string", "description": "Nome do curso (ex.: 'jornada batista', 'filipenses', 'profetas menores')."},
                "lesson_num": {"type": "integer", "description": "Número inteiro da aula a exportar (ex.: 7)."},
                "downloads_dir": {"type": "string", "description": "Opcional: pasta local de destino do PDF (padrão: /mnt/c/Users/lplim/Downloads)."},
            },
            "required": ["course", "lesson_num"],
            "additionalProperties": False,
        },
    },
    {
        "name": "save_slides_pdf",
        "description": (
            "Baixa o PDF de slides exportado do Canva (a partir da URL retornada por canva/export-design) para "
            "/mnt/c/Users/lplim/Downloads/(Slides) Aula XX - <Curso>.pdf e faz upload/atualização automática na "
            "pasta irmã 'Slides' do curso no Google Drive via upload resumable (suporta arquivos >50 MB) com validação MD5."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "course": {"type": "string", "description": "Nome do curso (ex.: 'filipenses', 'jornada batista', 'profetas menores')."},
                "lesson_num": {"type": "integer", "description": "Número inteiro da aula (ex.: 7)."},
                "pdf_url": {"type": "string", "description": "URL de download do PDF retornada pela ferramenta canva/export-design."},
                "filename": {"type": "string", "description": "Opcional: nome customizado do arquivo PDF (padrão: '(Slides) Aula XX - <Curso>.pdf')."},
                "downloads_dir": {"type": "string", "description": "Opcional: pasta local de destino (padrão: /mnt/c/Users/lplim/Downloads)."},
            },
            "required": ["course", "lesson_num", "pdf_url"],
            "additionalProperties": False,
        },
    },
    {
        "name": "save_teleprompter_slides_zip",
        "description": (
            "Baixa as imagens PNG dos slides de teleprompter exportadas do Canva (a partir das URLs retornadas por "
            "canva/export-design com type='png', seja múltiplas URLs PNG ou 1 URL ZIP), salva exclusivamente um arquivo "
            "'.zip' em /mnt/c/Users/lplim/Downloads/(Slides - Telep) Aula XX - <Curso>.zip (sem imagens soltas) e faz "
            "upload/atualização automática na subpasta 'Slides/Teleprompter' do curso no Google Drive (criando a subpasta "
            "se não existir) via upload resumable com validação MD5."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "course": {"type": "string", "description": "Nome do curso (ex.: 'filipenses', 'jornada batista', 'profetas menores')."},
                "lesson_num": {"type": "integer", "description": "Número inteiro da aula (ex.: 6)."},
                "image_urls": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "description": "Lista ordenada de URLs retornadas por canva/export-design (múltiplas URLs PNG ou 1 URL ZIP).",
                },
                "filename": {"type": "string", "description": "Opcional: nome customizado do arquivo ZIP (padrão: '(Slides - Telep) Aula XX - <Curso>.zip')."},
                "subfolder": {"type": "string", "description": "Opcional: nome da subpasta dentro de 'Slides' no Drive (padrão: 'Teleprompter').", "default": "Teleprompter"},
                "downloads_dir": {"type": "string", "description": "Opcional: pasta local de destino (padrão: /mnt/c/Users/lplim/Downloads)."},
            },
            "required": ["course", "lesson_num", "image_urls"],
            "additionalProperties": False,
        },
    },
    {
        "name": "insert_cover_image",
        "description": (
            "Insere (ou substitui) uma imagem de capa em tela cheia (A4, margens 0 pt na Seção 1) como 1ª página "
            "da aba 'Revisada' da apostila do curso no Google Docs, mantendo as margens originais a partir de "
            "'Introdução ao curso' (Seção 2) e validando via PDF exportado que a capa ocupa exatamente a Página 1 "
            "sem gerar página em branco intermediária."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "course": {"type": "string", "description": "Nome do curso (ex.: 'filipenses', 'jornada batista', 'profetas menores')."},
                "image_path": {"type": "string", "description": "Caminho absoluto local da imagem de capa (.jpg/.jpeg/.png)."},
                "tab": {"type": "string", "description": "Aba de destino (padrão: 'Revisada').", "default": "Revisada"},
                "crop_to_page_aspect": {"type": "boolean", "description": "Se true (padrão), ajusta por recorte central leve para a proporção exata A4 da página sem distorção.", "default": True},
            },
            "required": ["course", "image_path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "export_guidelines_pdfs",
        "description": (
            "Exporta cada aba do Google Doc de 'Ementa e diretrizes' de um curso como PDF separado "
            "('Ementa - <Curso>.pdf' e 'Diretrizes - <Curso>.pdf'), salva em /mnt/c/Users/lplim/Downloads e "
            "faz upload/atualização automática na mesma pasta 'Ementa(s) e diretrizes' no Google Drive com validação MD5."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "course": {"type": "string", "description": "Nome do curso (ex.: 'filipenses', 'jornada batista', 'profetas menores')."},
                "downloads_dir": {"type": "string", "description": "Opcional: pasta local de destino (padrão: /mnt/c/Users/lplim/Downloads)."},
            },
            "required": ["course"],
            "additionalProperties": False,
        },
    },
    {
        "name": "export_full_apostila_pdf",
        "description": (
            "Exporta a aba 'Revisada' completa da apostila do curso como PDF mantendo o nome exato do Google Doc "
            "('Apostila - <Curso>.pdf'), salva em /mnt/c/Users/lplim/Downloads e faz upload/atualização automática na "
            "pasta irmã 'Aulas em PDF' do curso no Google Drive com validação MD5."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "course": {"type": "string", "description": "Nome do curso (ex.: 'filipenses', 'jornada batista', 'profetas menores')."},
                "tab": {"type": "string", "description": "Aba a exportar (padrão: 'Revisada').", "default": "Revisada"},
                "downloads_dir": {"type": "string", "description": "Opcional: pasta local de destino (padrão: /mnt/c/Users/lplim/Downloads)."},
                "check_orphans": {"type": "boolean", "description": "Se true (padrão), inspeciona o PDF final e reporta eventuais títulos órfãos.", "default": True},
            },
            "required": ["course"],
            "additionalProperties": False,
        },
    },
]

TOOL_HANDLERS = {
    "list_courses": tool_list_courses,
    "read_lesson": tool_read_lesson,
    "read_guidelines": tool_read_guidelines,
    "apply_lesson_edits": tool_apply_lesson_edits,
    "promote_tmp_to_revisada": tool_promote_tmp_to_revisada,
    "publish_teleprompter": tool_publish_teleprompter,
    "export_lesson_pdf": tool_export_lesson_pdf,
    "save_slides_pdf": tool_save_slides_pdf,
    "save_teleprompter_slides_zip": tool_save_teleprompter_slides_zip,
    "insert_cover_image": tool_insert_cover_image,
    "export_guidelines_pdfs": tool_export_guidelines_pdfs,
    "export_full_apostila_pdf": tool_export_full_apostila_pdf,
}


def send_response(obj: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle_message(msg: Dict[str, Any]) -> None:
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    # Notifications have no id and expect no response
    if req_id is None:
        return

    if method == "initialize":
        proto = params.get("protocolVersion") or "2024-11-05"
        send_response(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "ebd-google", "version": "1.0.0"},
                },
            }
        )
        return

    if method == "ping":
        send_response({"jsonrpc": "2.0", "id": req_id, "result": {}})
        return

    if method == "tools/list":
        send_response({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS_SCHEMA}})
        return

    if method == "tools/call":
        tool_name = params.get("name")
        tool_args = params.get("arguments") or {}
        handler = TOOL_HANDLERS.get(tool_name)
        if not handler:
            send_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Ferramenta desconhecida: {tool_name}"}],
                        "isError": True,
                    },
                }
            )
            return
        try:
            result = handler(tool_args)
            send_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}
                        ],
                        "isError": False,
                    },
                }
            )
        except Exception as exc:
            send_response(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Erro em {tool_name}: {exc}"}],
                        "isError": True,
                    },
                }
            )
        return

    send_response(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }
    )


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            sys.stderr.write(f"[ebd-google] JSON inválido: {exc}\n")
            sys.stderr.flush()
            continue
        handle_message(msg)


if __name__ == "__main__":
    main()
