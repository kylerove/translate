#!/usr/bin/env bash
# --- ensure bash >= 4; re-exec with Homebrew bash if available ---
if ! { [[ -n "${BASH_VERSINFO:-}" ]] && [[ "${BASH_VERSINFO[0]}" -ge 4 ]]; }; then
  for B in /opt/homebrew/bin/bash /usr/local/bin/bash ; do
    if [[ -x "$B" ]]; then exec "$B" "$0" "$@"; fi
  done
  echo "ERROR: This script needs Bash >= 4. Try: brew install bash; then /opt/homebrew/bin/bash $0 ..." >&2
  exit 1
fi
set -euo pipefail

# Optional trace to file: TRACE=1 TRACE_LOG=/path/trace.log ./translate_book.sh ...
if [[ "${TRACE:-0}" == "1" ]]; then
  : "${TRACE_FD:=9}"
  : "${TRACE_LOG:=${PWD}/trace.log}"
  exec {TRACE_FD}> "${TRACE_LOG}"
  export BASH_XTRACEFD="${TRACE_FD}"
  set -x
fi

usage() {
  cat <<'USAGE'
translate_book.sh — parallel translator (non-Batch) using the /v1/responses API

Subcommands:
  run       -> translate all chapters for one/more languages, in parallel
  status    -> summarize a previous run (from workdir)
  test      -> translate a single chapter/language, once
  test_yaml -> Test ONLY the YAML front matter translation on a single chapter.
                Example: OPENAI_API_KEY=... ./translate_book.sh test_yaml \
                         -i path/to/chapter.md -l es [-m gpt-5] [--effort low|medium|high] [--api-base URL] [--workdir DIR] [--show-diff]
Common flags:
  -i, --input <dir|file>     Input chapters directory (run) or single file (test)
  -o, --output <dir>         Output directory for translated files
  -w, --workdir <dir>        Work directory for logs + caches
  -l, --langs "es,pt,..."    Comma-separated target languages
  -m, --model <name>         Model (default: gpt-5)
      --effort <low|medium|high>  Reasoning effort (default: medium)
      --jobs <N>             Parallel workers (run only; default: 2)
      --with-yaml|--no-yaml  Translate selected YAML fields (default: on)
      --resume|--no-resume   Resume if outputs exist (default: on)
USAGE
  exit 1
}

# two-letter, LOWERCASE language tag
_lang_tag2() {
  local l="$1"
  l="${l%%[-_]*}"   # cut at first -/_ (pt-BR -> pt)
  l="${l,,}"        # lowercase
  l="${l:0:2}"      # first two letters
  printf '%s' "$l"
}

_outfile_with_lang() {
  local ch_base="$1" lang="$2"
  local ext="${ch_base##*.}"          # md
  local root="${ch_base%.*}"          # 01-intro
  if [[ "$root" =~ -[A-Za-z]{2}$ ]]; then
    root="${root::-3}"                # drop existing -XX (any case)
  fi
  local tag; tag="$(_lang_tag2 "$lang")"
  printf '%s' "${root}-${tag}.${ext}"
}

# Extract YAML front matter block (without the surrounding --- lines).
# Prints to stdout; exits 1 if not found.
_extract_fm() {
  local file="$1"
  awk '
    BEGIN{inblock=0}
    /^---[[:space:]]*$/ {
      if(inblock==0){inblock=1; next}
      else if(inblock==1){exit}
    }
    inblock==1 { print }
  ' "$file"
}

# Render a file that contains ONLY front matter (with correct --- fences) and a blank body.
#  - Ensures exactly one extra blank line after the closing fence.
_write_fm_only_file() {
  local fm_text="$1" out_file="$2"
  mkdir -p "$(dirname "$out_file")"
  {
    printf -- '---\n'
    printf '%s\n' "$fm_text"
    printf -- '---\n\n'
  } >"$out_file"
}

# Parse YAML to validate; prints 'ok' or 'error: ...' (requires Python + ruamel)
_validate_yaml_text() {
  python3 - "$@" <<'PY'
import sys, json
from ruamel.yaml import YAML
y = YAML(typ="rt")
txt = sys.stdin.read()
try:
    y.load(txt)
    print("ok")
except Exception as e:
    print("error: "+str(e))
PY
}

cmd="${1:-}"; shift || true
[[ -z "${cmd}" ]] && usage

API_BASE="${OPENAI_API_BASE:-https://api.openai.com}"

# --- tiny mutex using mkdir (portable, no flock needed) ---
mutex_do() {
  local lockdir="$1"; shift
  while ! mkdir "$lockdir" 2>/dev/null; do sleep 0.05; done
  "$@"
  rmdir "$lockdir"
}

case "$cmd" in
  run)
    INPUT_DIR=""
    OUTPUT_DIR=""
    WORKDIR=""
    LANGS="es"
    MODEL="gpt-5"
    EFFORT="medium"          # <--- NEW default
    WITH_YAML="true"
    RESUME="true"
    JOBS=2

    while [[ $# -gt 0 ]]; do
      case "$1" in
        -i|--input)    INPUT_DIR="$2"; shift 2;;
        -o|--output)   OUTPUT_DIR="$2"; shift 2;;
        -w|--workdir)  WORKDIR="$2"; shift 2;;
        -l|--langs)    LANGS="$2"; shift 2;;
        -m|--model)    MODEL="$2"; shift 2;;
        --effort)      EFFORT="$2"; shift 2;;          # <--- NEW
        --with-yaml)   WITH_YAML="true"; shift 1;;
        --no-yaml)     WITH_YAML="false"; shift 1;;
        --resume)      RESUME="true"; shift 1;;
        --no-resume)   RESUME="false"; shift 1;;
        --jobs)        JOBS="$2"; shift 2;;
        -h|--help) usage;;
        *) echo "Unknown arg: $1" >&2; usage;;
      esac
    done

    for v in INPUT_DIR OUTPUT_DIR WORKDIR; do
      [[ -n "${!v}" ]] || { echo "ERROR: run requires --input, --output, --workdir" >&2; exit 2; }
    done
    [[ -d "$INPUT_DIR" ]] || { echo "ERROR: input dir not found: $INPUT_DIR" >&2; exit 2; }
    [[ -n "${OPENAI_API_KEY:-}" ]] || { echo "ERROR: OPENAI_API_KEY is required" >&2; exit 2; }

    mkdir -p "$OUTPUT_DIR" "$WORKDIR" "$WORKDIR/cache"
    ERR_LOG="${WORKDIR}/run_errors.log"; : > "$ERR_LOG"
    RUN_LOG="${WORKDIR}/run.tsv"
    [[ -f "$RUN_LOG" ]] || echo -e "timestamp\tlang\tchapter\tstatus\tout_path\tnote" > "$RUN_LOG"

    shopt -s nullglob
    mapfile -t CHAPS < <(find "$INPUT_DIR" -maxdepth 1 -type f \( -name "*.md" -o -name "*.markdown" \) | sort)
    IFS=',' read -r -a LANG_ARR <<< "$LANGS"

    echo "== plan =="
    echo "  chapters: ${#CHAPS[@]}"
    echo "  langs:    ${#LANG_ARR[@]} (${LANGS})"
    echo "  model:    ${MODEL}"
    echo "  effort:   ${EFFORT}"
    echo "  jobs:     ${JOBS}"

    run_one() {
      local ch="$1" lang="$2" model="$3" effort="$4" output_dir="$5" workdir="$6" with_yaml="$7" resume="$8"
      local ch_base out_file ts cache_dir
      ch_base="$(basename "$ch")"
      out_file="${output_dir}/$(_outfile_with_lang "$ch_base" "$lang")"
      ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
      cache_dir="${workdir}/cache/${lang}"
      mkdir -p "$cache_dir"

      if [[ "$resume" == "true" && -s "$out_file" ]]; then
        mutex_do "${workdir}/.lock.runlog" bash -c \
          "echo -e '${ts}\t${lang}\t${ch_base}\tSKIP\t${out_file}\talready exists' >> '$RUN_LOG'"
        echo "[SKIP] $ch_base [$lang]"
        return 0
      fi

      echo "[RUN ] $ch_base [$lang]"
      set +e
      PYOUT="$(OPENAI_API_KEY="${OPENAI_API_KEY}" OPENAI_API_BASE="${API_BASE}" \
        python3 "$(dirname "$0")/llm_translate.py" \
          --input "$ch" \
          --output-dir "$output_dir" \
          --workdir "$cache_dir" \
          --lang "$lang" \
          --model "$model" \
          --effort "$effort" \
          $([[ "$with_yaml" == "true" ]] && echo "--with-yaml" || true) \
          --resume 2>&1)"
      rc=$?
      set -e

      if [[ $rc -eq 0 ]]; then
        mutex_do "${workdir}/.lock.runlog" bash -c \
          "echo -e '${ts}\t${lang}\t${ch_base}\tOK\t${out_file}\t-' >> '$RUN_LOG'"
        echo "[ OK ] $ch_base [$lang]"
      else
        echo "[FAIL] $ch_base [$lang] (rc=$rc)"
        mutex_do "${workdir}/.lock.errlog" bash -c \
          "{ echo '---- ${ts} ${ch_base} ${lang} rc='${rc}; printf '%s\n' '\$PYOUT'; } >> '$ERR_LOG'"
        mutex_do "${workdir}/.lock.runlog" bash -c \
          "echo -e '${ts}\t${lang}\t${ch_base}\tFAIL\t${out_file}\trc=${rc}' >> '$RUN_LOG'"
      fi
      return $rc
    }

    running=0
    fails=0
    for ch in "${CHAPS[@]}"; do
      for lang in "${LANG_ARR[@]}"; do
        while (( running >= JOBS )); do
          if ! wait -n; then (( ++fails )); fi
          (( running-- ))
        done
        run_one "$ch" "$lang" "$MODEL" "$EFFORT" "$OUTPUT_DIR" "$WORKDIR" "$WITH_YAML" "$RESUME" &
        (( ++running ))
      done
    done
    while (( running > 0 )); do
      if ! wait -n; then (( ++fails )); fi
      (( running-- ))
    done

    echo "== run summary =="
    total=$(tail -n +2 "$RUN_LOG" | wc -l | tr -d ' ')
    ok=$(awk -F'\t' 'NR>1 && $4=="OK"{c++} END{print c+0}' "$RUN_LOG")
    fail=$(awk -F'\t' 'NR>1 && $4=="FAIL"{c++} END{print c+0}' "$RUN_LOG")
    skip=$(awk -F'\t' 'NR>1 && $4=="SKIP"{c++} END{print c+0}' "$RUN_LOG")
    echo "  total: $total   ok: $ok   fail: $fail   skip: $skip"
    [[ $fail -gt 0 ]] && echo "  See errors: ${ERR_LOG}"
    exit $(( fail > 0 ? 1 : 0 ))
    ;;

  status)
    WORKDIR=""
    while [[ $# -gt 0 ]]; do
      case "$1" in
        -w|--workdir) WORKDIR="$2"; shift 2;;
        -h|--help) usage;;
        *) echo "Unknown arg: $1" >&2; usage;;
      esac
    done
    [[ -n "$WORKDIR" ]] || { echo "ERROR: status requires --workdir" >&2; exit 2; }
    RUN_LOG="${WORKDIR}/run.tsv"
    if [[ ! -s "$RUN_LOG" ]]; then
      echo "No run log at ${RUN_LOG}"
      exit 0
    fi
    total=$(tail -n +2 "$RUN_LOG" | wc -l | tr -d ' ')
    ok=$(awk -F'\t' 'NR>1 && $4=="OK"{c++} END{print c+0}' "$RUN_LOG")
    fail=$(awk -F'\t' 'NR>1 && $4=="FAIL"{c++} END{print c+0}' "$RUN_LOG")
    skip=$(awk -F'\t' 'NR>1 && $4=="SKIP"{c++} END{print c+0}' "$RUN_LOG")
    echo "runs: total=$total ok=$ok fail=$fail skip=$skip"
    echo "last 10:"
    tail -n 10 "$RUN_LOG"
    ;;

  test)
    INPUT_FILE=""
    OUTPUT_DIR=""
    WORKDIR=""
    LANG="es"
    MODEL="gpt-5"
    EFFORT="medium"   # <--- NEW
    WITH_YAML="true"
    while [[ $# -gt 0 ]]; do
      case "$1" in
        -i|--input)   INPUT_FILE="$2"; shift 2;;
        -o|--output)  OUTPUT_DIR="$2"; shift 2;;
        -w|--workdir) WORKDIR="$2"; shift 2;;
        -l|--lang)    LANG="$2"; shift 2;;
        -m|--model)   MODEL="$2"; shift 2;;
        --effort)     EFFORT="$2"; shift 2;;         # <--- NEW
        --with-yaml)  WITH_YAML="true"; shift 1;;
        --no-yaml)    WITH_YAML="false"; shift 1;;
        -h|--help) usage;;
        *) echo "Unknown arg: $1" >&2; usage;;
      esac
    done
    for v in INPUT_FILE OUTPUT_DIR WORKDIR; do
      [[ -n "${!v}" ]] || { echo "ERROR: test requires --input, --output, --workdir" >&2; exit 2; }
    done
    [[ -f "$INPUT_FILE" ]] || { echo "ERROR: input file not found: $INPUT_FILE" >&2; exit 2; }
    [[ -n "${OPENAI_API_KEY:-}" ]] || { echo "ERROR: OPENAI_API_KEY is required" >&2; exit 2; }

    mkdir -p "$OUTPUT_DIR" "$WORKDIR/cache/${LANG}"
    echo "[TEST] $(basename "$INPUT_FILE") [$LANG]"

    ERR_JSON_LOG="${WORKDIR}/cache/${LANG}/errors.log"   # python writes here

    set +e
    OPENAI_API_KEY="${OPENAI_API_KEY}" OPENAI_API_BASE="${API_BASE}" \
      python3 "$(dirname "$0")/llm_translate.py" \
        --input "$INPUT_FILE" \
        --output-dir "$OUTPUT_DIR" \
        --workdir "$WORKDIR/cache/${LANG}" \
        --lang "$LANG" \
        --model "$MODEL" \
        --effort "$EFFORT" \
        $([[ "$WITH_YAML" == "true" ]] && echo "--with-yaml" || true) \
        --resume
    rc=$?
    set -e

    if [[ $rc -ne 0 ]]; then
      echo "== TEST ERROR SUMMARY =="
      if [[ -s "$ERR_JSON_LOG" ]]; then
        echo "A full error log is available at:"
        echo "  $ERR_JSON_LOG"
        if command -v jq >/dev/null 2>&1; then
          echo "-- last error (compact) --"
          tail -n 1 "$ERR_JSON_LOG" | jq -c '{event,status,model,effort,lang:.lang,chunk_sha:.sha,why:(.error // .message // .body.error.message // "see log")}'
        else
          echo "-- last error (raw line) --"
          tail -n 1 "$ERR_JSON_LOG"
        fi
      else
        echo "The translator exited with rc=$rc but no JSON error log was found at:"
        echo "  $ERR_JSON_LOG"
        echo "Review the console output above."
      fi
      exit $rc
    fi
    ;;
  
  test_yaml)
  # Defaults
  INPUT_FILE=""
  LANG=""
  MODEL="${MODEL:-gpt-5}"
  EFFORT="${EFFORT:-medium}"
  API_BASE="${API_BASE:-https://api.openai.com}"
  WORKDIR=""
  SHOW_DIFF=false

  # Parse args
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -i|--input)        INPUT_FILE="$2"; shift 2 ;;
      -l|--lang)         LANG="$2"; shift 2 ;;
      -m|--model)        MODEL="$2"; shift 2 ;;
      --effort)          EFFORT="$2"; shift 2 ;;
      --api-base)        API_BASE="$2"; shift 2 ;;
      -w|--workdir)      WORKDIR="$2"; shift 2 ;;
      --show-diff)       SHOW_DIFF=true; shift 1 ;;
      -h|--help)         usage; exit 0 ;;
      *) echo "Unknown arg: $1" >&2; usage; exit 2 ;;
    esac
  done

  [[ -z "$INPUT_FILE" || -z "$LANG" ]] && { echo "ERROR: -i and -l are required." >&2; exit 2; }
  [[ ! -f "$INPUT_FILE" ]] && { echo "ERROR: input file not found: $INPUT_FILE" >&2; exit 2; }
  [[ -z "$OPENAI_API_KEY" ]] && { echo "ERROR: OPENAI_API_KEY not set." >&2; exit 2; }

  # Work dirs
  TS=$(date +"%Y%m%d-%H%M%S")
  WORKDIR="${WORKDIR:-$(dirname "$0")/_work_test_yaml_${TS}}"
  TMP_IN="${WORKDIR}/fm_only/input.md"
  TMP_OUT="${WORKDIR}/fm_only_out"
  CACHE_DIR="${WORKDIR}/cache/${LANG}"
  ERR_LOG="${CACHE_DIR}/errors.log"
  mkdir -p "$TMP_OUT" "$CACHE_DIR"

  echo "== test_yaml =="
  echo "chapter:  $(basename "$INPUT_FILE")"
  echo "lang:     $LANG"
  echo "model:    $MODEL"
  echo "effort:   $EFFORT"
  echo "workdir:  $WORKDIR"

  # Extract current FM
  FM_ORIG="$(_extract_fm "$INPUT_FILE")" || { echo "ERROR: No YAML front matter found in file."; exit 2; }
  if [[ -z "$FM_ORIG" ]]; then
    echo "ERROR: Empty YAML front matter."
    exit 2
  fi

  # Build a temporary FM-only file and run llm_translate.py with --with-yaml
  _write_fm_only_file "$FM_ORIG" "$TMP_IN"

  set +e
  JSON_SUMMARY=$(
    OPENAI_API_KEY="$OPENAI_API_KEY" OPENAI_API_BASE="$API_BASE" \
      python3 "$(dirname "$0")/llm_translate.py" \
        --input "$TMP_IN" \
        --output-dir "$TMP_OUT" \
        --workdir "$CACHE_DIR" \
        --lang "$LANG" \
        --model "$MODEL" \
        --effort "$EFFORT" \
        --with-yaml \
        --resume \
        2>>"$ERR_LOG"
  )
  RC=$?
  set -e

  if [[ $RC -ne 0 ]]; then
    {
      echo "---- $(date -u +%Y-%m-%dT%H:%M:%SZ) test_yaml failed rc=$RC"
      echo "--- stdout (captured) ---"
      printf '%s\n' "$JSON_SUMMARY"
      echo "-------------------------"
    } >> "$ERR_LOG"
    echo "ERROR: YAML-only translation failed (rc=$RC). See: $ERR_LOG"
    if command -v tail >/dev/null 2>&1; then
      tail -n 50 "$ERR_LOG"
    fi
    exit $RC
  fi

  # Determine output file path (read from JSON or detect)
  if command -v jq >/dev/null 2>&1; then
    OUT_PATH=$(printf '%s' "$JSON_SUMMARY" | jq -r '.output // empty')
  else
    OUT_PATH=$(printf '%s\n' "$JSON_SUMMARY" | awk -F'"' '/"output":/ {print $4; exit}')
  fi
  
  if [[ -z "$OUT_PATH" || ! -f "$OUT_PATH" ]]; then
    # Fallback: pick any md in TMP_OUT
    OUT_PATH="$(ls -1 "$TMP_OUT"/*.md 2>/dev/null | head -n1)"
  fi
  [[ -z "$OUT_PATH" || ! -f "$OUT_PATH" ]] && { echo "ERROR: Could not locate YAML-only output."; exit 1; }

  # Extract translated FM and validate
  FM_NEW="$(_extract_fm "$OUT_PATH")"
  if [[ -z "$FM_NEW" ]]; then
    echo "ERROR: Translated file has no front matter."
    exit 1
  fi

  VALID_RES="$(printf -- '---\n%s\n---\n' "$FM_NEW" | _validate_yaml_text)"
  echo "yaml-validated: $VALID_RES"

  echo "output: $OUT_PATH"

  # Optional diff
  if $SHOW_DIFF; then
    echo "== YAML DIFF (original → translated) =="
    if command -v diff >/dev/null 2>&1; then
      diff -u <(printf '%s\n' "$FM_ORIG") <(printf '%s\n' "$FM_NEW") || true
    else
      echo "(diff not available)"
    fi
  fi

  # High-level summary: which sections changed
  changed=()
  # quick checks: title/description/lang/thumbnail, plus counts for breadcrumbs/v1-permalinks and date bump
  get_field() { echo "$1" | awk -F': ' -v k="$2" '$1==k{print substr($0, index($0,$2))}' ; }
  TITLE_OLD=$(printf '%s\n' "$FM_ORIG" | awk -F': ' '$1=="title"{print substr($0, index($0,$2))}' | head -n1)
  TITLE_NEW=$(printf '%s\n' "$FM_NEW"  | awk -F': ' '$1=="title"{print substr($0, index($0,$2))}'  | head -n1)
  [[ "$TITLE_OLD" != "$TITLE_NEW" ]] && changed+=("title")

  DESC_OLD=$(printf '%s\n' "$FM_ORIG" | awk -F': ' '$1=="description"{print substr($0, index($0,$2))}' | head -n1)
  DESC_NEW=$(printf '%s\n' "$FM_NEW"  | awk -F': ' '$1=="description"{print substr($0, index($0,$2))}'  | head -n1)
  [[ "$DESC_OLD" != "$DESC_NEW" ]] && changed+=("description")

  LANG_OLD=$(printf '%s\n' "$FM_ORIG" | awk -F': ' '$1=="lang"{print $2}' | head -n1)
  LANG_NEW=$(printf '%s\n' "$FM_NEW"  | awk -F': ' '$1=="lang"{print $2}'  | head -n1)
  [[ "$LANG_OLD" != "$LANG_NEW" ]] && changed+=("lang")

  THUM_OLD=$(printf '%s\n' "$FM_ORIG" | awk -F': ' '$1=="thumbnail"{print $2}' | head -n1)
  THUM_NEW=$(printf '%s\n' "$FM_NEW"  | awk -F': ' '$1=="thumbnail"{print $2}'  | head -n1)
  [[ "$THUM_OLD" != "$THUM_NEW" ]] && changed+=("thumbnail")

  # Count list titles (breadcrumbs & v1-permalinks)
  bc_old=$(printf '%s\n' "$FM_ORIG" | awk '/^breadcrumbs:/,0' | awk '/^v1-permalinks:/{exit} {print}' | grep -E '^[[:space:]]*title:' | wc -l | tr -d ' ')
  bc_new=$(printf '%s\n' "$FM_NEW"  | awk '/^breadcrumbs:/,0' | awk '/^v1-permalinks:/{exit} {print}' | grep -E '^[[:space:]]*title:' | wc -l | tr -d ' ')
  v1_old=$(printf '%s\n' "$FM_ORIG" | awk '/^v1-permalinks:/,0' | grep -E '^[[:space:]]*title:' | wc -l | tr -d ' ')
  v1_new=$(printf '%s\n' "$FM_NEW"  | awk '/^v1-permalinks:/,0' | grep -E '^[[:space:]]*title:' | wc -l | tr -d ' ')
  [[ "$bc_old" != "$bc_new" || "$v1_old" != "$v1_new" ]] && changed+=("list-titles")

  # Review date change
  RFC_OLD=$(printf '%s\n' "$FM_ORIG" | awk -F': ' '$1=="review-formatting-complete"{print $2}' | head -n1)
  RFC_NEW=$(printf '%s\n' "$FM_NEW"  | awk -F': ' '$1=="review-formatting-complete"{print $2}'  | head -n1)
  [[ "$RFC_OLD" != "$RFC_NEW" ]] && changed+=("review-formatting-complete")

  echo "changed: ${changed[*]:-(none)}"
  echo "errors-log: $ERR_LOG"
  ;;

  *) usage;;
esac