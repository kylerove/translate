#!/usr/bin/env python3
import argparse, hashlib, json, os, re, sys, time, random
from typing import List, Dict, Any, Tuple, Optional
import datetime as dt

import requests
try:
    from ruamel.yaml import YAML
    from ruamel.yaml.comments import CommentedMap, CommentedSeq
except Exception:
    print("ERROR: ruamel.yaml is required. Try: pip install -U ruamel.yaml requests", file=sys.stderr)
    sys.exit(2)

UTC = getattr(dt, "UTC", dt.timezone.utc)

def _now_iso_z(timespec: str = "microseconds") -> str:
    return dt.datetime.now(UTC).isoformat(timespec=timespec).replace("+00:00", "Z")

# ---------- Helpers ----------
def sha(s: str) -> str:
    import hashlib
    return hashlib.sha256(s.encode("utf-8")).hexdigest()

def read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()

def write_text(path: str, s: str):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(s)

def load_jsonl(path: str) -> Dict[str, Any]:
    d = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                    if "key" in o and "out" in o:
                        d[o["key"]] = o
                except Exception:
                    continue
    return d

def append_jsonl(path: str, obj: Dict[str, Any]):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")

# ---------- Markdown splitting / reconstruction ----------
FENCE_RE = re.compile(r"(^```.*?$).*?(^```$)", re.MULTILINE | re.DOTALL)
TILDE_FENCE_RE = re.compile(r"(^~~~.*?$).*?(^~~~$)", re.MULTILINE | re.DOTALL)
FM_RE = re.compile(r"^---\n(.*?)\n---\n?", re.DOTALL)

def extract_fm(raw: str) -> Tuple[Optional[str], str]:
    m = FM_RE.match(raw)
    if not m:
        return None, raw
    return m.group(1), raw[m.end():]

def extract_blocks(text: str) -> List[Tuple[str, str]]:
    def pass_regex(s: str, regex: re.Pattern) -> List[Tuple[str, str]]:
        blocks, pos = [], 0
        for m in regex.finditer(s):
            if m.start() > pos:
                blocks.append(("text", s[pos:m.start()]))
            blocks.append(("fence", s[m.start():m.end()]))
            pos = m.end()
        if pos < len(s):
            blocks.append(("text", s[pos:]))
        return blocks
    blocks = pass_regex(text, FENCE_RE)
    if len(blocks) == 1 and blocks[0][0] == "text":
        blocks = pass_regex(text, TILDE_FENCE_RE)
    return blocks

def split_paragraphs_preserve(s: str) -> List[str]:
    parts = []
    for chunk in re.split(r"\n{2,}", s):
        chunk = chunk.strip("\n")
        if chunk.strip():
            parts.append(chunk)
    return parts

def stitch_blocks(blocks: List[Tuple[str, str]]) -> str:
    return "".join(c for _, c in blocks)

# ---------- Prompt & schema ----------
STRICT_INSTR = (
    "You are a professional medical translator with expertise in pediatric urology. "
    "Translate the provided content into the requested target language with high fidelity and clinical accuracy. "
    "Follow these STRICT rules:\n"
    "1) Preserve ALL Markdown syntax exactly (#, *, **, _, >, lists, tables, pipes, headings), do not add or remove markers.\n"
    "2) Preserve ALL Jekyll/Liquid tags verbatim: patterns like {% ... %} and {{ ... }} must be untouched.\n"
    "3) Preserve ALL code content: triple-fenced (``` or ~~~) blocks and inline code `like this` must remain unchanged.\n"
    "4) For Markdown links [text](URL) and HTML <a href=\"URL\">text</a>: translate ONLY the human-visible text (the [text] or between <a>...</a>); do NOT change URLs.\n"
    "5) For images ![alt](URL): translate ONLY the alt text inside [ ], not the URL.\n"
    "6) For generic HTML (e.g., <p>, <em>, <strong>): translate ONLY text nodes; preserve all tag names and attributes.\n"
    "7) Do NOT hallucinate, summarize, or omit content. Keep the same line breaks within the input chunk.\n"
    "8) Respond ONLY as JSON with a single key \"translated\" containing the translated text for the given chunk (no commentary)."
)

JSON_SCHEMA = {
    "type": "object",
    "properties": {"translated": {"type": "string"}},
    "required": ["translated"],
    "additionalProperties": False
}

# ---------- Error logging ----------
def log_error_line(log_path: str, record: Dict[str, Any]):
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        record = dict(record)
        record.setdefault("ts", _now_iso_z())
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        print("WARN: failed to write error log", file=sys.stderr)

# ---------- Responses client ----------
class ResponsesClient:
    def __init__(self, api_key: str, api_base: str, model: str, effort: str, error_log_path: Optional[str]):
        self.api_key = api_key
        self.api_base = api_base.rstrip("/")
        self.model = model
        self.effort = effort
        self.errlog = error_log_path
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        })

    def _post(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        url = f"{self.api_base}/v1/responses"
        r = self.session.post(url, data=json.dumps(payload))
        if r.status_code >= 400:
            try:
                body = r.json()
            except Exception:
                body = {"raw": r.text}
            if self.errlog:
                log_error_line(self.errlog, {
                    "event": "http_error",
                    "status": r.status_code,
                    "model": payload.get("model"),
                    "effort": payload.get("reasoning", {}).get("effort"),
                    "body": body,
                })
            raise RuntimeError(f"HTTP {r.status_code}: {body}")
        return r.json()

    @staticmethod
    def _extract_translated_from_output(data: Dict[str, Any]) -> Optional[str]:
        obj = data.get("output_parsed")
        if isinstance(obj, dict) and isinstance(obj.get("translated"), str):
            return obj["translated"]
        txt = data.get("output_text")
        if isinstance(txt, str):
            try:
                o = json.loads(txt)
                if isinstance(o, dict) and isinstance(o.get("translated"), str):
                    return o["translated"]
            except Exception:
                pass
        out = data.get("output")
        if isinstance(out, list):
            for item in out:
                if not (isinstance(item, dict) and item.get("type") == "message"):
                    continue
                for piece in item.get("content") or []:
                    if isinstance(piece, dict) and piece.get("type") in ("output_text", "text"):
                        t = piece.get("text")
                        if isinstance(t, str):
                            try:
                                o = json.loads(t)
                                if isinstance(o, dict) and isinstance(o.get("translated"), str):
                                    return o["translated"]
                            except Exception:
                                m = re.search(r"\{.*\}", t, flags=re.DOTALL)
                                if m:
                                    try:
                                        o2 = json.loads(m.group(0))
                                        if isinstance(o2, dict) and isinstance(o2.get("translated"), str):
                                            return o2["translated"]
                                    except Exception:
                                        pass
        return None

    def translate(self, src: str, lang: str, max_retries: int = 6) -> str:
        effort = self.effort
        if self.model.startswith("gpt-5") and effort == "low":
            effort = "minimal"

        payload = {
            "model": self.model,
            "reasoning": {"effort": effort},
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "translation",
                    "schema": JSON_SCHEMA,
                    "strict": True
                }
            },
            "input": [
                {"role":"system","content": STRICT_INSTR},
                {"role":"user","content": f"Target language: {lang}\n\nChunk:\n{src}"}
            ]
        }

        attempt, last_err = 0, None
        chunk_info = {"sha": sha(src), "len": len(src), "lang": lang}

        while attempt <= max_retries:
            try:
                data = self._post(payload)
                translated = self._extract_translated_from_output(data)
                if not isinstance(translated, str):
                    if self.errlog:
                        log_error_line(self.errlog, {
                            "event": "unexpected_response",
                            "model": self.model,
                            "effort": effort,
                            **chunk_info,
                            "response": data
                        })
                    raise RuntimeError("Unexpected response format (see errors.log)")
                translated = translated.replace("\r\n", "\n")
                if "\\n" in translated and "\n" not in translated and "\n" in src:
                    translated = translated.replace("\\n", "\n")
                return translated
            except Exception as e:
                last_err = e
                if self.errlog:
                    log_error_line(self.errlog, {
                        "event": "translate_exception",
                        "model": self.model,
                        "effort": effort,
                        **chunk_info,
                        "error": str(e)
                    })
                time.sleep(min(10, 2 ** attempt) + random.random())
                attempt += 1
        raise RuntimeError(f"translate failed after retries (see errors.log): {last_err}")

# ---------- YAML surgery helpers (string-level) ----------
def _replace_seq_titles_block(yml: str, block_name: str, new_titles: List[str]) -> str:
    """
    Replace titles inside a YAML block that is a sequence of maps (e.g., breadcrumbs:, v1-permalinks:).
    Preserves indentation/quotes/order. Replaces the first `title:` found in each item, in order.
    """
    lines = yml.splitlines()
    n = len(lines)
    # locate '<block_name>:'
    start, base_indent = -1, None
    for i, line in enumerate(lines):
        m = re.match(rf'^([ \t]*){re.escape(block_name)}:[ \t]*$', line)
        if m:
            start, base_indent = i, len(m.group(1))
            break
    if start == -1:
        return yml

    # block ends when indentation <= base_indent (non-empty, non-comment)
    end = n
    for j in range(start + 1, n):
        s = lines[j]
        if s.strip() == '' or s.lstrip().startswith('#'):
            continue
        cur_indent = len(s) - len(s.lstrip(' '))
        if cur_indent <= base_indent:
            end = j
            break

    # iterate items and replace title per item
    idx = start + 1
    repl_idx = 0
    title_re = re.compile(r'^([ \t]*)title:[ \t]*([\'"]?)(.*?)(\2)[ \t]*$')
    while idx < end and repl_idx < len(new_titles):
        # find start of next item ("- ...")
        while idx < end and not re.match(r'^[ \t]*-[ \t]*($|#)', lines[idx]):
            idx += 1
        if idx >= end:
            break

        # item indent = current line's indent
        item_indent = len(lines[idx]) - len(lines[idx].lstrip(' '))
        idx += 1

        # within this item, find title:
        pos = idx
        while pos < end:
            s = lines[pos]
            if s.strip() and not s.lstrip().startswith('#'):
                cur_indent = len(s) - len(s.lstrip(' '))
                if cur_indent <= item_indent:
                    # next item starts / end of list
                    break
            m = title_re.match(s)
            if m:
                prefix, quote = m.group(1) + "title: ", m.group(2) or ''
                lines[pos] = f"{prefix}{quote}{new_titles[repl_idx]}{quote}"
                repl_idx += 1
                break
            pos += 1

        idx = pos

    return "\n".join(lines)


def _update_review_fc_scalar(yml: str, today: str) -> str:
    """
    Replace only the date (YYYY-MM-DD) on the scalar line:
      review-formatting-complete: <anything possibly including a date>
    Preserves initials/order/quotes; if no date present, leaves line unchanged.
    """
    line_pat = re.compile(r'^([ \t]*review-formatting-complete:[ \t]*)(["\']?)(.*?)(\2)[ \t]*$', re.MULTILINE)

    def sub(m):
        prefix, quote, val = m.group(1), m.group(2) or '', m.group(3)
        # Replace the first date in the value, if present
        new_val, count = re.subn(r'\d{4}-\d{2}-\d{2}', today, val, count=1)
        return f"{prefix}{quote}{(new_val if count else val)}{quote}"

    return line_pat.sub(sub, yml, count=1)

def _replace_top_scalar(yml: str, key: str, new_val: str) -> str:
    # Replace a simple one-line scalar, preserve quotes/indent
    pat = re.compile(rf'^([ \t]*{re.escape(key)}:[ \t]*)(["\']?)(.*?)(\2)[ \t]*$', re.MULTILINE)
    def sub(m):
        prefix, quote = m.group(1), m.group(2) or ''
        return f"{prefix}{quote}{new_val}{quote}"
    if pat.search(yml):
        return pat.sub(sub, yml, count=1)
    return yml

def _replace_nested_scalar(yml: str, parent: str, child: str, new_val: str) -> str:
    # Find 'parent:' line, then within its block, replace 'child: ...'
    lines = yml.splitlines()
    n = len(lines)
    parent_idx, parent_indent = -1, None
    for i, line in enumerate(lines):
        m = re.match(rf'^([ \t]*){re.escape(parent)}:[ \t]*$', line)
        if m:
            parent_idx, parent_indent = i, len(m.group(1))
            break
    if parent_idx == -1:
        return yml
    # block ends when indentation <= parent_indent (and not empty/comment)
    end = n
    for j in range(parent_idx+1, n):
        s = lines[j]
        if s.strip() == '' or s.lstrip().startswith('#'):
            continue
        cur_indent = len(s) - len(s.lstrip(' '))
        if cur_indent <= parent_indent:
            end = j
            break
    # search child within parent block
    child_re = re.compile(rf'^([ \t]*){re.escape(child)}:[ \t]*([\'"]?)(.*?)(\2)[ \t]*$')
    for j in range(parent_idx+1, end):
        m = child_re.match(lines[j])
        if m:
            prefix, quote = m.group(1) + f"{child}: ", m.group(2) or ''
            lines[j] = f"{prefix}{quote}{new_val}{quote}"
            return "\n".join(lines)
    return yml

def _update_thumbnail_line(yml: str, lang: str) -> str:
    # thumbnail: 00-00_preface[-xx].png  -> thumbnail: 00-00_preface-xx.png
    def repl(m):
        prefix, q, path = m.group(1), m.group(2) or '', m.group(3)
        new = re.sub(r'(-[a-z]{2})?(\.png)$', rf'-{lang}\2', path, flags=re.IGNORECASE)
        return f"{prefix}{q}{new}{q}"
    pat = re.compile(r'^([ \t]*thumbnail:[ \t]*)([\'"]?)(.+?)(\2)[ \t]*$', re.MULTILINE | re.IGNORECASE)
    return pat.sub(repl, yml, count=1)

def _update_lang_line(yml: str, lang: str) -> str:
    return _replace_top_scalar(yml, "lang", lang)

def _validate_yaml_or_none(yml_text: str) -> Optional[CommentedMap]:
    try:
        yaml = YAML(typ="rt")
        yaml.preserve_quotes = True
        data = yaml.load(yml_text) or CommentedMap()
        if not isinstance(data, CommentedMap):
            cm = CommentedMap()
            for k, v in (data or {}).items():
                cm[k] = v
            data = cm
        return data
    except Exception:
        return None

def _fallback_roundtrip_modify(fm_obj: CommentedMap, updates: Dict[str, Any]) -> str:
    # Apply programmatic updates to ruamel object; then dump
    # updates: dict with keys: title, description, breadcrumbs_title, v1p_title, today, thumbnail, lang
    if "title" in updates and isinstance(fm_obj.get("title"), (str, type(None))):
        fm_obj["title"] = updates["title"]
    if "description" in updates and isinstance(fm_obj.get("description"), (str, type(None))):
        fm_obj["description"] = updates["description"]

    bc = fm_obj.get("breadcrumbs")
    if isinstance(bc, CommentedMap) and "breadcrumbs_title" in updates:
        if isinstance(bc.get("title"), (str, type(None))):
            bc["title"] = updates["breadcrumbs_title"]

    v1p = fm_obj.get("v1-permalinks")
    if isinstance(v1p, CommentedMap) and "v1p_title" in updates:
        if isinstance(v1p.get("title"), (str, type(None))):
            v1p["title"] = updates["v1p_title"]

    # review-formatting-complete: replace date(s) on strings inside list
    k = "review-formatting-complete"
    if k in fm_obj:
        val = fm_obj[k]
        if isinstance(val, CommentedSeq):
            for i in range(len(val)):
                if isinstance(val[i], str):
                    val[i] = re.sub(r'(\b[A-Za-z]{1,10}\s)(\d{4}-\d{2}-\d{2})\b',
                                    rf'\g<1>{updates["today"]}', val[i])
        elif isinstance(val, list):
            seq = CommentedSeq(val)
            for i in range(len(seq)):
                if isinstance(seq[i], str):
                    seq[i] = re.sub(r'(\b[A-Za-z]{1,10}\s)(\d{4}-\d{2}-\d{2})\b',
                                    rf'\g<1>{updates["today"]}', seq[i])
            fm_obj[k] = seq
        elif isinstance(val, str):
            fm_obj[k] = re.sub(r'(\b[A-Za-z]{1,10}\s)(\d{4}-\d{2}-\d{2})\b',
                               rf'\g<1>{updates["today"]}', val)
    else:
        # Do not create if missing (per your ask: just replace when present)
        pass

    if "thumbnail" in updates and isinstance(fm_obj.get("thumbnail"), (str, type(None))):
        fm_obj["thumbnail"] = updates["thumbnail"]

    fm_obj["lang"] = updates.get("lang", fm_obj.get("lang"))

    yaml = YAML(typ="rt")
    yaml.preserve_quotes = True
    yaml.indent(mapping=2, sequence=2, offset=2)
    yaml.width = 4096
    from io import StringIO
    buf = StringIO()
    yaml.dump(fm_obj, buf)
    return buf.getvalue().rstrip()

# ---------- Main translate flow ----------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True, help="Path to a single chapter .md/.markdown")
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--workdir", required=True, help="Per-language cache dir for resume")
    ap.add_argument("--lang", required=True)
    ap.add_argument("--model", default="gpt-5")
    ap.add_argument("--effort", default="medium", choices=["low","medium","high"])
    ap.add_argument("--api-base", default=os.environ.get("OPENAI_API_BASE", "https://api.openai.com"))
    ap.add_argument("--api-key", default=os.environ.get("OPENAI_API_KEY"))
    ap.add_argument("--with-yaml", action="store_true")
    ap.add_argument("--resume", action="store_true")
    args = ap.parse_args()

    if not args.api_key:
        print("ERROR: OPENAI_API_KEY is required", file=sys.stderr)
        return 2

    err_log_path = os.path.join(args.workdir, "errors.log")
    client = ResponsesClient(
        api_key=args.api_key,
        api_base=args.api_base,
        model=args.model,
        effort=args.effort,
        error_log_path=err_log_path
    )

    raw = read_text(args.input)
    fm_text, body = extract_fm(raw)

    cache_path = os.path.join(args.workdir, "cache.jsonl")
    cache = load_jsonl(cache_path)

    # --- FRONT MATTER: translate + surgical edits on original string ---
    if args.with_yaml and fm_text is not None:
        yaml_rt = YAML(typ="rt"); yaml_rt.preserve_quotes = True
        fm_obj = None
        try:
            fm_obj = yaml_rt.load(fm_text) or CommentedMap()
            if not isinstance(fm_obj, CommentedMap):
                cm = CommentedMap()
                for k, v in (fm_obj or {}).items():
                    cm[k] = v
                fm_obj = cm
        except Exception as e:
            log_error_line(err_log_path, {"event":"yaml_parse_failed", "error": str(e), "fm_text": fm_text})

        # Read current values (if present)
        cur_title = (isinstance(fm_obj, CommentedMap) and isinstance(fm_obj.get("title"), str) and fm_obj["title"]) or None
        cur_desc  = (isinstance(fm_obj, CommentedMap) and isinstance(fm_obj.get("description"), str) and fm_obj["description"]) or None
        bc_titles: List[str] = []
        if isinstance(fm_obj, CommentedMap) and isinstance(fm_obj.get("breadcrumbs"), CommentedSeq):
            for it in fm_obj["breadcrumbs"]:
                if isinstance(it, CommentedMap) and isinstance(it.get("title"), str):
                    bc_titles.append(it["title"])
        
        v1p_titles: List[str] = []
        if isinstance(fm_obj, CommentedMap) and isinstance(fm_obj.get("v1-permalinks"), CommentedSeq):
            for it in fm_obj["v1-permalinks"]:
                if isinstance(it, CommentedMap) and isinstance(it.get("title"), str):
                    v1p_titles.append(it["title"])

        # Translate selected fields (cache-aware)
        def _tr(text: Optional[str]) -> Optional[str]:
            if not text or not text.strip():
                return None
            key = sha(f"FM::{args.lang}::{text}")
            if args.resume and key in cache:
                return cache[key]["out"]
            out = client.translate(text, args.lang)
            append_jsonl(cache_path, {"key": key, "in": text, "out": out})
            return out

        tr_title = _tr(cur_title) or cur_title
        tr_desc  = _tr(cur_desc)  or cur_desc
        tr_bc_list: List[str] = []
        for t in bc_titles:
            tr_bc = _tr(t)
            tr_bc_list.append(tr_bc or t)
        tr_v1p_list: List[str] = []
        for t in v1p_titles:
            tr_v1p = _tr(t)
            tr_v1p_list.append(tr_v1p or t)
            
        # Build edited fm_text by regex surgery
        edited = fm_text
        if tr_title is not None:
            edited = _replace_top_scalar(edited, "title", tr_title)
        if tr_desc is not None:
            edited = _replace_top_scalar(edited, "description", tr_desc)
            
        # Replace titles inside sequence blocks (order preserved)
        if tr_bc_list:
            edited = _replace_seq_titles_block(edited, "breadcrumbs", tr_bc_list)
        if tr_v1p_list:
            edited = _replace_seq_titles_block(edited, "v1-permalinks", tr_v1p_list)
        
        # review-formatting-complete: scalar-only date swap
        today = dt.date.today().isoformat()
        edited = _update_review_fc_scalar(edited, today)

        # thumbnail: ensure -xx.png
        lang_tag = re.split(r"[-_]", args.lang)[0][:2].lower() or args.lang[:2].lower()
        edited = _update_thumbnail_line(edited, lang_tag)

        # lang: set to language code as given
        edited = _update_lang_line(edited, args.lang)

        # Validate YAML; on failure, fall back to round-trip rewrite (logged)
        if _validate_yaml_or_none(edited) is None:
            log_error_line(err_log_path, {"event":"yaml_validate_failed", "note":"falling back to roundtrip dump"})
            # compute thumbnail again (from possibly existing value)
            cur_thumb = None
            if isinstance(fm_obj, CommentedMap) and isinstance(fm_obj.get("thumbnail"), str):
                cur_thumb = fm_obj["thumbnail"]
            new_thumb = None
            if isinstance(cur_thumb, str):
                new_thumb = re.sub(r'(-[a-z]{2})?(\.png)$', rf'-{lang_tag}\2', cur_thumb, flags=re.IGNORECASE)

            fm_dump = _fallback_roundtrip_modify(fm_obj or CommentedMap(), {
                "title": tr_title, "description": tr_desc,
                "breadcrumbs_title": tr_bc, "v1p_title": tr_v1p,
                "today": today, "thumbnail": new_thumb if new_thumb else cur_thumb,
                "lang": args.lang
            })
            fm_text_final = fm_dump
        else:
            fm_text_final = edited
        # ensure exactly one blank line after closing ---
        fm_block = f"---\n{fm_text_final.rstrip()}\n---\n\n"
    else:
        fm_block = ""
        body = raw  # no FM, treat entire file as body

    # --- BODY (unchanged) ---
    body_text = body
    blocks = extract_blocks(body_text)
    new_blocks: List[Tuple[str, str]] = []
    para_count = 0
    for t, c in blocks:
        if t == "fence":
            new_blocks.append((t, c))
            continue
        paras = split_paragraphs_preserve(c)
        out_paras: List[str] = []
        for para in paras:
            key = sha("P::" + para)
            if args.resume and key in cache:
                out_paras.append(cache[key]["out"])
            else:
                out = client.translate(para, args.lang)
                append_jsonl(cache_path, {"key": key, "in": para, "out": out})
                out_paras.append(out)
            para_count += 1
        new_blocks.append(("text", ("\n\n".join(out_paras) + "\n\n") if out_paras else c))

    # --- RECONSTRUCT & WRITE ---
    base = os.path.basename(args.input)
    root, ext = os.path.splitext(base)
    tag2 = re.split(r"[-_]", args.lang)[0][:2].lower() or args.lang[:2].lower()
    root = re.sub(r"-[A-Za-z]{2}$", "", root, flags=re.IGNORECASE)
    out_name = f"{root}-{tag2}{ext}"
    out_path = os.path.join(args.output_dir, out_name)

    out_md = fm_block + stitch_blocks(new_blocks).rstrip() + "\n"
    write_text(out_path, out_md)

    print(json.dumps({
        "chapter": base,
        "lang": args.lang,
        "paras_translated": para_count,
        "output": out_path,
        "endpoint": "responses",
        "model": args.model,
        "effort": args.effort
    }, ensure_ascii=False))
    return 0

if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(f"FATAL: {e}", file=sys.stderr)
        print("Hint: see errors.log under the per-language workdir (e.g., .../cache/<lang>/errors.log)", file=sys.stderr)
        sys.exit(1)