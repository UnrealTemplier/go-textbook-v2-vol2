#!/usr/bin/env python3
"""
Единый скрипт авто-пречека Этапа 0 (Фактчек v5) для Томов 1–3 (`go-textbook-v2`).

Выполняет 6 проверок (0 токенов LLM):
1. Go-сниппеты через `verify_go_snippets.py --json` (go 1.24, vet, test -race, staticcheck).
2. Граница stdlib Go 1.24 по `/usr/local/go/api/go1.*.txt` (поиск утечек API из Go 1.25–1.27).
3. Структурная проверка не-Go блоков (`json`, `yaml`/`yml`, `dockerfile`, `sql`) + KaTeX `$N`/`$$`.
4. Сверка атрибутированных цитат и эпиграфов с `../QUOTES_BANK.md`.
5. Сводка упоминаний версий ПО и RFC.
6. Проверка доступности Docker / `postgres:17-alpine`, томных линтеров и (опционально `--with-project`) `project/`.

Использование:
    python3 book/tools/fc_precheck.py [targets...] [--output PATH] [--with-project] [--no-linters]
"""

import argparse
from collections import Counter
import json
import os
import re
import shutil
import subprocess
import sys
import time

try:
    import yaml
    HAS_YAML = True
except ImportError:
    HAS_YAML = False


DOCKERFILE_INSTRUCTIONS = {
    "FROM", "RUN", "CMD", "LABEL", "MAINTAINER", "EXPOSE", "ENV",
    "ADD", "COPY", "ENTRYPOINT", "VOLUME", "USER", "WORKDIR",
    "ARG", "ONBUILD", "STOPSIGNAL", "HEALTHCHECK", "SHELL",
}

BARE_PG_PARAM_RE = re.compile(r"(?<![\\A-Za-z0-9_])\$[1-9][0-9]*(?!\s*\\)")

VERSION_PATTERNS = [
    ("Go", re.compile(r"\bGo\s+1\.\d+(?:\.\d+)?\b")),
    ("PostgreSQL", re.compile(r"\b(?:PostgreSQL|Postgres|PG)\s+\d+(?:\.\d+)?\b", re.I)),
    ("MySQL", re.compile(r"\bMySQL\s+\d+\.\d+(?:\.\d+)?\b", re.I)),
    ("MariaDB", re.compile(r"\bMariaDB\s+\d+\.\d+(?:\.\d+)?\b", re.I)),
    ("Redis", re.compile(r"\bRedis\s+\d+(?:\.\d+)?\b", re.I)),
    ("Valkey", re.compile(r"\bValkey\s+\d+(?:\.\d+)?\b", re.I)),
    ("Kafka", re.compile(r"\bKafka\s+\d+\.\d+(?:\.\d+)?\b", re.I)),
    ("RabbitMQ", re.compile(r"\bRabbitMQ\s+\d+\.\d+(?:\.\d+)?\b", re.I)),
    ("OpenAPI", re.compile(r"\bOpenAPI\s+\d+\.\d+(?:\.\d+)?\b", re.I)),
    ("HTTP", re.compile(r"\bHTTP/[123](?:\.\d+)?\b")),
    ("TLS", re.compile(r"\bTLS\s+1\.\d\b")),
    ("Linux", re.compile(r"\bLinux\s+\d+\.\d+(?:\.\d+)?\b")),
    ("RFC", re.compile(r"\bRFC\s+\d{3,5}\b")),
]


def find_md_files(targets: list[str]) -> list[str]:
    files: list[str] = []
    for t in targets:
        if os.path.isfile(t):
            files.append(t)
        elif os.path.isdir(t):
            for root, _, names in os.walk(t):
                for name in sorted(names):
                    if name.endswith(".md"):
                        files.append(os.path.join(root, name))
        else:
            raise FileNotFoundError(t)
    files.sort()
    return files


def extract_fences(text: str) -> list[tuple[int, str, str]]:
    """Возвращает список (start_line, lang, body) для всех fenced code blocks."""
    blocks: list[tuple[int, str, str]] = []
    in_fence = False
    fence_marker = ""
    fence_len = 0
    lang = ""
    start_line = 0
    buf: list[str] = []
    for idx, line in enumerate(text.splitlines(), 1):
        unquoted = re.sub(r"^(?:\s*>\s*)+", "", line)
        stripped = unquoted.lstrip()
        m = re.match(r"^(`{3,}|~{3,})(.*)$", stripped)
        if m:
            marker = m.group(1)
            rest = m.group(2).strip()
            if not in_fence:
                in_fence = True
                fence_marker = marker[0]
                fence_len = len(marker)
                lang = rest.split()[0].lower() if rest else ""
                start_line = idx
                buf = []
                continue
            elif marker[0] == fence_marker and len(marker) >= fence_len and not rest:
                in_fence = False
                blocks.append((start_line, lang, "\n".join(buf)))
                continue
        if in_fence:
            buf.append(unquoted)
    return blocks


def strip_fences_and_inline_code(text: str) -> str:
    out_lines = []
    in_fence = False
    fence_marker = ""
    for line in text.splitlines():
        unquoted = re.sub(r"^(?:\s*>\s*)+", "", line)
        stripped = unquoted.lstrip()
        m = re.match(r"^(`{3,}|~{3,})", stripped)
        if m:
            marker = m.group(1)
            if not in_fence:
                in_fence = True
                fence_marker = marker[0]
            elif stripped.startswith(fence_marker * len(marker)):
                in_fence = False
                fence_marker = ""
            out_lines.append("")
            continue
        if in_fence:
            out_lines.append("")
            continue
        out_lines.append(re.sub(r"`[^`\n]+`", "", unquoted))
    return "\n".join(out_lines)


# --- 1. Go-сниппеты ---

def run_go_snippets(targets: list[str]) -> dict:
    script = os.path.join("book", "tools", "verify_go_snippets.py")
    if not os.path.exists(script):
        return {"error": f"не найден {script}"}
    cmd = [sys.executable, script, "--json", *targets]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if not res.stdout.strip():
        return {"error": f"verify_go_snippets.py не вернул JSON: {res.stderr.strip()}"}
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError as e:
        return {"error": f"ошибка парсинга JSON: {e}"}


# --- 2. Граница stdlib Go 1.24 ---

def load_go_api_boundary(api_dir: str) -> tuple[set[str], dict[tuple[str, str], str], list[tuple[str, str, str]]]:
    """
    Возвращает:
    - new_pkgs: пакеты, отсутствующие в Go <= 1.24
    - new_pkg_syms: {(pkg_base, sym): version} для символов, впервые появившихся в 1.25..1.27
    """
    if not os.path.isdir(api_dir):
        return set(), {}, []

    allowed_pkgs: set[str] = set()
    allowed_syms: set[tuple[str, str]] = set()

    def parse_api_line(ln: str) -> tuple[str, str, str] | None:
        if "//deprecated" in ln:
            return None
        m = re.match(r"^pkg\s+(\S+),\s+(?:func|type|const|var)\s+([A-Za-z_][A-Za-z0-9_]*)\b", ln)
        if not m:
            return None
        full_pkg = m.group(1)
        sym = m.group(2)
        pkg_base = full_pkg.split("/")[-1]
        return full_pkg, pkg_base, sym

    for fn in sorted(os.listdir(api_dir)):
        m = re.match(r"^go1(?:\.(\d+))?\.txt$", fn)
        if not m:
            continue
        minor = int(m.group(1) or 0)
        if minor <= 24:
            with open(os.path.join(api_dir, fn), "r", encoding="utf-8") as f:
                for ln in f:
                    parsed = parse_api_line(ln)
                    if parsed:
                        full_pkg, pkg_base, sym = parsed
                        allowed_pkgs.add(full_pkg)
                        allowed_syms.add((pkg_base, sym))

    new_pkgs: dict[str, str] = {}
    new_syms: dict[tuple[str, str], str] = {}
    for minor in (25, 26, 27):
        p = os.path.join(api_dir, f"go1.{minor}.txt")
        if not os.path.exists(p):
            continue
        ver = f"Go 1.{minor}"
        with open(p, "r", encoding="utf-8") as f:
            for ln in f:
                parsed = parse_api_line(ln)
                if not parsed:
                    continue
                full_pkg, pkg_base, sym = parsed
                if full_pkg not in allowed_pkgs and full_pkg not in new_pkgs:
                    new_pkgs[full_pkg] = ver
                if len(sym) >= 3 and (pkg_base, sym) not in allowed_syms and (pkg_base, sym) not in new_syms:
                    new_syms[(pkg_base, sym)] = ver

    extra_features = [
        ("testing/synctest", "Go 1.25", r'"testing/synctest"|\bsynctest\.'),
        ("encoding/json/v2", "Go 1.25", r'"encoding/json/v2"'),
        ("sync.WaitGroup.Go", "Go 1.25", r'\bWaitGroup\.Go\b|\bwg\.Go\s*\('),
        ("trace.FlightRecorder", "Go 1.25", r'\bFlightRecorder\b|\bflightrecorder\b'),
        ("errors.AsType", "Go 1.26", r'\berrors\.AsType\b'),
    ]
    return set(new_pkgs.keys()), new_syms, extra_features


def check_go_api_leaks(files: list[str], api_dir: str) -> list[dict]:
    new_pkgs, new_syms, extra_features = load_go_api_boundary(api_dir)
    if not new_pkgs and not new_syms:
        return []

    pkg_patterns = [(pkg, re.compile(rf'(?<![A-Za-z0-9_/]){re.escape(pkg)}(?![A-Za-z0-9_/])')) for pkg in sorted(new_pkgs)]
    sym_patterns = [
        (pkg_base, sym, ver, re.compile(rf'\b{re.escape(pkg_base)}\.{re.escape(sym)}\b'))
        for (pkg_base, sym), ver in sorted(new_syms.items())
    ]
    feat_patterns = [(name, ver, re.compile(pat)) for name, ver, pat in extra_features]

    leaks: list[dict] = []
    seen: set[tuple[str, int, str]] = set()

    for fp in files:
        text = open(fp, "r", encoding="utf-8").read()
        # Проверяем go-блоки и inline-код
        for start_line, lang, body in extract_fences(text):
            if lang != "go":
                continue
            for offset, ln in enumerate(body.splitlines(), 1):
                line_no = start_line + offset
                for pkg, rx in pkg_patterns:
                    if rx.search(ln):
                        key = (fp, line_no, pkg)
                        if key not in seen:
                            seen.add(key)
                            leaks.append({"file": fp, "line": line_no, "symbol": pkg, "version": "Go 1.25+"})
                for pkg_base, sym, ver, rx in sym_patterns:
                    if rx.search(ln):
                        sym_name = f"{pkg_base}.{sym}"
                        key = (fp, line_no, sym_name)
                        if key not in seen:
                            seen.add(key)
                            leaks.append({"file": fp, "line": line_no, "symbol": sym_name, "version": ver})
                for name, ver, rx in feat_patterns:
                    if rx.search(ln):
                        key = (fp, line_no, name)
                        if key not in seen:
                            seen.add(key)
                            leaks.append({"file": fp, "line": line_no, "symbol": name, "version": ver})
    return leaks


# --- 3. Не-Go конфиги и SQL ---

def check_yaml_block(body: str) -> list[str]:
    errs: list[str] = []
    for i, ln in enumerate(body.splitlines(), 1):
        if "\t" in ln[:len(ln) - len(ln.lstrip("\t "))]:
            errs.append(f"L{i}: табуляция в отступе YAML")
    if HAS_YAML:
        class UniqueKeyLoader(yaml.SafeLoader):
            pass

        def construct_mapping(loader, node, deep=False):
            seen_keys = set()
            for key_node, _ in node.value:
                key = loader.construct_object(key_node, deep=deep)
                if isinstance(key, (str, int, float, bool)) and key in seen_keys:
                    raise yaml.constructor.ConstructorError(
                        "while constructing a mapping",
                        node.start_mark,
                        f"дубликат ключа YAML: {key!r}",
                        key_node.start_mark,
                    )
                seen_keys.add(key)
            return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)

        UniqueKeyLoader.add_constructor(
            yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
            construct_mapping,
        )
        try:
            list(yaml.load_all(body, Loader=UniqueKeyLoader))
        except Exception as e:
            if "..." not in body and "<" not in body:
                errs.append(f"YAML syntax: {str(e).splitlines()[0]}")
    return errs


def check_sql_block(body: str) -> list[str]:
    errs: list[str] = []
    paren_depth = 0
    in_single = False
    in_block_comment = False
    i = 0
    n = len(body)
    line = 1
    while i < n:
        ch = body[i]
        nxt = body[i + 1] if i + 1 < n else ""
        if ch == "\n":
            line += 1
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if in_single:
            if ch == "'" and nxt == "'":
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if ch == "-" and nxt == "-":
            nl = body.find("\n", i)
            if nl == -1:
                break
            i = nl
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == "(":
            paren_depth += 1
        elif ch == ")":
            paren_depth -= 1
            if paren_depth < 0:
                errs.append(f"L{line}: лишняя закрывающая скобка ')'")
                paren_depth = 0
        i += 1
    if in_block_comment:
        errs.append("незакрытый комментарий /* ... */")
    if in_single:
        errs.append("незакрытый строковый литерал '...'")
    if paren_depth > 0:
        errs.append(f"незакрытые скобки '(' (баланс: +{paren_depth})")
    return errs


def check_dockerfile_block(body: str) -> tuple[list[str], list[str]]:
    errs: list[str] = []
    warns: list[str] = []
    continuation = False
    has_from = False
    lines = body.splitlines()
    for i, raw_ln in enumerate(lines, 1):
        s = raw_ln.strip()
        if not s or s.startswith("#"):
            continue
        if continuation:
            continuation = s.endswith("\\")
            continue
        cmd = s.split()[0].upper()
        if cmd not in DOCKERFILE_INSTRUCTIONS:
            errs.append(f"L{i}: неизвестная инструкция Dockerfile '{cmd}'")
        if cmd == "FROM":
            has_from = True
            if ":latest" in s:
                warns.append(f"L{i}: базовый образ с тегом :latest")
        if cmd == "MAINTAINER":
            warns.append(f"L{i}: устаревшая инструкция MAINTAINER")
        continuation = s.endswith("\\")
    if len([l for l in lines if l.strip() and not l.strip().startswith("#")]) > 2 and not has_from:
        warns.append("многострочный Dockerfile без FROM")
    return errs, warns


def check_non_go_blocks(files: list[str]) -> dict:
    counts = Counter()
    errors: list[str] = []
    warnings: list[str] = []
    katex_issues: list[str] = []

    for fp in files:
        raw = open(fp, "r", encoding="utf-8").read()
        for start_line, lang, body in extract_fences(raw):
            if lang == "json":
                counts["json"] += 1
                try:
                    json.loads(body)
                except json.JSONDecodeError as e:
                    if "..." not in body and "//" not in body and "<" not in body:
                        errors.append(f"{fp}:{start_line} [json]: {e.msg} (строка {e.lineno})")
            elif lang in ("yaml", "yml"):
                counts["yaml"] += 1
                for e in check_yaml_block(body):
                    errors.append(f"{fp}:{start_line} [yaml]: {e}")
            elif lang == "dockerfile":
                counts["dockerfile"] += 1
                d_errs, d_warns = check_dockerfile_block(body)
                for e in d_errs:
                    errors.append(f"{fp}:{start_line} [dockerfile]: {e}")
                for w in d_warns:
                    warnings.append(f"{fp}:{start_line} [dockerfile]: {w}")
            elif lang == "sql":
                counts["sql"] += 1
                for e in check_sql_block(body):
                    errors.append(f"{fp}:{start_line} [sql]: {e}")

        # Проверка голых $N и нечётных $$ в прозе
        no_code = strip_fences_and_inline_code(raw)
        no_latex = re.sub(r"\$\$[^$]+\$\$", "", no_code, flags=re.S)
        no_latex = re.sub(r"\$[^$\n]+\$", "", no_latex)
        for idx, ln in enumerate(no_latex.splitlines(), 1):
            if BARE_PG_PARAM_RE.search(ln):
                katex_issues.append(f"{fp}:{idx}: голый параметр $N вне бэктиков")
        if no_code.count("$$") % 2 != 0:
            katex_issues.append(f"{fp}: нечётное число '$$' в прозе")

    return {
        "counts": dict(counts),
        "errors": errors,
        "warnings": warnings,
        "katex_issues": katex_issues,
    }


# --- 4. Цитаты и QUOTES_BANK.md ---

def normalize_words(text: str) -> set[str]:
    cleaned = re.sub(r"[*`«»\"'().,:;!?—–-]", " ", text.lower())
    return {w for w in cleaned.split() if len(w) >= 4}


def load_quotes_bank(bank_path: str) -> list[dict]:
    if not os.path.exists(bank_path):
        return []
    text = open(bank_path, "r", encoding="utf-8").read()
    entries: list[dict] = []
    cur: dict | None = None
    for ln in text.splitlines():
        m = re.match(r"^###\s+`\[(Q-\d+)\]`\s*(.+)$", ln)
        if m:
            if cur:
                entries.append(cur)
            cur = {"id": m.group(1), "title": m.group(2).strip(), "quotes": []}
            continue
        if cur and ln.lstrip().startswith(">"):
            q = re.sub(r"^>\s*", "", ln).strip()
            if q:
                cur["quotes"].append(q)
    if cur:
        entries.append(cur)
    for e in entries:
        joined = " ".join(e["quotes"])
        e["words"] = normalize_words(joined)
        e["norm"] = re.sub(r"\s+", " ", joined.lower())
    return entries


def check_quotes(files: list[str], bank_path: str) -> dict:
    bank = load_quotes_bank(bank_path)
    total = 0
    matched = 0
    unmatched: list[dict] = []

    for fp in files:
        lines = open(fp, "r", encoding="utf-8").read().splitlines()
        i = 0
        while i < len(lines):
            ln = lines[i]
            if ln.lstrip().startswith(">") and not re.match(r"^\s*>\s*\[!", ln):
                block_start = i + 1
                block_lines = []
                while i < len(lines) and lines[i].lstrip().startswith(">") and not re.match(r"^\s*>\s*\[!", lines[i]):
                    block_lines.append(re.sub(r"^\s*>\s*", "", lines[i]))
                    i += 1
                # Проверяем, заканчивается ли блок атрибуцией `— Автор`
                if block_lines and re.match(r"^[—–]\s+\S+", block_lines[-1].strip()):
                    attr = block_lines[-1].strip().lstrip("—– ").strip()
                    body = " ".join(block_lines[:-1]).strip()
                    if len(body) >= 20:
                        total += 1
                        body_words = normalize_words(body)
                        body_norm = re.sub(r"\s+", " ", body.lower())
                        found_id = None
                        for entry in bank:
                            if body_norm[:40] and body_norm[:40] in entry["norm"]:
                                found_id = entry["id"]
                                break
                            if body_words and entry["words"]:
                                overlap = len(body_words & entry["words"]) / len(body_words)
                                if overlap >= 0.45:
                                    found_id = entry["id"]
                                    break
                        if found_id:
                            matched += 1
                        else:
                            unmatched.append({
                                "file": fp,
                                "line": block_start,
                                "author": attr,
                                "snippet": body[:90],
                            })
            else:
                i += 1

    return {
        "bank_loaded": len(bank),
        "total": total,
        "matched": matched,
        "unmatched": unmatched,
    }


# --- 5. Версии ПО и RFC ---

def extract_versions(files: list[str]) -> dict[str, list[tuple[str, int]]]:
    counters: dict[str, Counter] = {name: Counter() for name, _ in VERSION_PATTERNS}
    for fp in files:
        text = open(fp, "r", encoding="utf-8").read()
        for name, rx in VERSION_PATTERNS:
            for m in rx.finditer(text):
                counters[name][m.group(0)] += 1
    return {name: cnt.most_common(12) for name, cnt in counters.items() if cnt}


# --- 6. Docker, project/, линтеры ---

def check_docker() -> dict:
    if not shutil.which("docker"):
        return {"available": False, "version": "не установлен", "pg17": False}
    res = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, text=True)
    if res.returncode != 0:
        return {"available": False, "version": res.stderr.strip(), "pg17": False}
    pg_res = subprocess.run(["docker", "image", "inspect", "postgres:17-alpine"], capture_output=True, text=True)
    return {
        "available": True,
        "version": res.stdout.strip(),
        "pg17": pg_res.returncode == 0,
    }


def run_project_checks() -> list[dict]:
    if not os.path.isdir("project"):
        return []
    checks = [
        ("go vet ./...", ["go", "vet", "./..."]),
        ("staticcheck ./...", ["staticcheck", "./..."]),
        ("golangci-lint run ./...", ["golangci-lint", "run", "./..."]),
        ("go test -race -count=1 ./...", ["go", "test", "-race", "-count=1", "./..."]),
    ]
    results = []
    for label, cmd in checks:
        if not shutil.which(cmd[0]):
            results.append({"cmd": label, "ok": False, "summary": "не установлен"})
            continue
        res = subprocess.run(cmd, cwd="project", capture_output=True, text=True)
        out = (res.stdout or res.stderr).strip()
        tail = " | ".join(out.splitlines()[-3:]) if out else "OK"
        results.append({"cmd": label, "ok": res.returncode == 0, "summary": tail[:220]})
    return results


def run_volume_linters(targets: list[str]) -> list[dict]:
    results = []
    prereq = os.path.join("book", "tools", "check_prerequisites.py")
    if os.path.exists(prereq):
        res = subprocess.run([sys.executable, prereq], capture_output=True, text=True)
        out = (res.stdout or res.stderr).strip().splitlines()
        results.append({
            "tool": prereq,
            "ok": res.returncode == 0,
            "summary": out[-1] if out else "OK",
        })
    for fn in sorted(os.listdir(os.path.join("book", "tools"))):
        if re.match(r"^check_style_vol\d+\.py$", fn):
            path = os.path.join("book", "tools", fn)
            res = subprocess.run([sys.executable, path, *targets], capture_output=True, text=True)
            out = [l for l in (res.stdout or res.stderr).strip().splitlines() if l.strip()]
            results.append({
                "tool": path,
                "ok": res.returncode == 0,
                "summary": out[-1] if out else "OK",
            })
    return results


def render_markdown(
    targets: list[str],
    files: list[str],
    elapsed: float,
    go_res: dict,
    api_leaks: list[dict],
    nongo_res: dict,
    quotes_res: dict,
    versions: dict,
    docker_res: dict,
    project_res: list[dict],
    linter_res: list[dict],
) -> str:
    lines: list[str] = []
    lines.append(f"# Авто-пречек Этапа 0 (`{', '.join(targets)}`)")
    lines.append("")
    lines.append(f"- **Проверено файлов:** `{len(files)}` | **Время:** `{elapsed:.1f}s`")
    lines.append(
        f"- **Docker:** `{'OK ' + docker_res['version'] if docker_res['available'] else 'НЕДОСТУПЕН'}` | "
        f"**`postgres:17-alpine`:** `{'локально готов' if docker_res['pg17'] else 'отсутствует локально'}`"
    )
    lines.append("")

    # 1. Go
    lines.append("## 1. Go-сниппеты (`verify_go_snippets.py`, профиль Go 1.24)")
    if "error" in go_res:
        lines.append(f"- ❌ Ошибка запуска: `{go_res['error']}`")
    else:
        st = go_res["stats"]
        lines.append(
            f"- Всего: `{st['total']}` | `build+vet`: `{st['build-vet']}` | `test -race`: `{st['test-race']}` | "
            f"`bench-build`: `{st['bench-build']}` | `expected-fail`: `{st['expected-fail']}` | "
            f"`external-deps`: `{st['external-deps']}` | фрагментов: `{st['fragment']}` (+`{st['fragment-ellipsis']}` ellipsis) | "
            f"пропущено: `{st['skip']}` | **ошибок:** `{len(go_res['failures'])}`"
        )
        lines.append(
            f"- `staticcheck`: `{len(go_res['staticcheck_findings'])}` "
            f"(уровень `SA*`: `{len(go_res['staticcheck_sa_findings'])}`) | "
            f"предупреждений `fragment-gofmt`: `{len(go_res['fragment_warnings'])}`"
        )
        if go_res["failures"]:
            lines.append("\n**Ошибки компиляции/вета/тестов:**")
            for f in go_res["failures"][:25]:
                lines.append(f"- `{f.splitlines()[0]}`")
        if go_res["staticcheck_sa_findings"]:
            lines.append("\n**Staticcheck `SA*`:**")
            for sf in go_res["staticcheck_sa_findings"]:
                lines.append(f"- `{sf['file']}:{sf['line']}` `[{sf['code']}]` {sf['message']}")
    lines.append("")

    # 2. Go 1.24 boundary
    lines.append("## 2. Граница stdlib Go 1.24 (утечки API Go 1.25–1.27)")
    lines.append(f"- Обнаружено совпадений: `{len(api_leaks)}`")
    for lk in api_leaks[:30]:
        lines.append(f"- `{lk['file']}:{lk['line']}` — `{lk['symbol']}` ({lk['version']})")
    lines.append("")

    # 3. Не-Go и SQL
    lines.append("## 3. Не-Go блоки (`json`, `yaml`, `dockerfile`, `sql`) и KaTeX")
    cnts = nongo_res["counts"]
    lines.append(
        f"- Проверено блоков: `json={cnts.get('json', 0)}`, `yaml={cnts.get('yaml', 0)}`, "
        f"`dockerfile={cnts.get('dockerfile', 0)}`, `sql={cnts.get('sql', 0)}` | "
        f"ошибок: `{len(nongo_res['errors'])}` | предупреждений: `{len(nongo_res['warnings'])}` | "
        f"KaTeX-замечаний: `{len(nongo_res['katex_issues'])}`"
    )
    for e in nongo_res["errors"][:25]:
        lines.append(f"- ❌ {e}")
    for w in nongo_res["warnings"][:15]:
        lines.append(f"- ⚠️ {w}")
    for k in nongo_res["katex_issues"][:15]:
        lines.append(f"- ❌ KaTeX: {k}")
    lines.append("")

    # 4. Цитаты
    lines.append("## 4. Эпиграфы и цитаты (`QUOTES_BANK.md`)")
    lines.append(
        f"- Загружено из банка: `{quotes_res['bank_loaded']}` | "
        f"Атрибутированных цитат: `{quotes_res['total']}` | "
        f"Совпало: `{quotes_res['matched']}` | "
        f"Вне банка (проверить на Этапе 2): `{len(quotes_res['unmatched'])}`"
    )
    for u in quotes_res["unmatched"][:30]:
        lines.append(f"- `{u['file']}:{u['line']}` — **{u['author']}**: «{u['snippet']}…»")
    if len(quotes_res["unmatched"]) > 30:
        lines.append(f"- *… и ещё {len(quotes_res['unmatched']) - 30} цитат*")
    lines.append("")

    # 5. Версии ПО и RFC
    lines.append("## 5. Сводка версий ПО и RFC")
    if not versions:
        lines.append("- Явных версий ПО/RFC не обнаружено.")
    else:
        for cat, items in versions.items():
            formatted = ", ".join(f"`{val}` ({cnt})" for val, cnt in items)
            lines.append(f"- **{cat}:** {formatted}")
    lines.append("")

    # 6. Линтеры и project/
    lines.append("## 6. Линтеры тома и `project/`")
    for lr in linter_res:
        icon = "✅" if lr["ok"] else "❌"
        lines.append(f"- {icon} `{lr['tool']}`: {lr['summary']}")
    for pr in project_res:
        icon = "✅" if pr["ok"] else "❌"
        lines.append(f"- {icon} `project` `{pr['cmd']}`: {pr['summary']}")
    lines.append("")

    return "\n".join(lines)


def main() -> int:
    t0 = time.monotonic()
    parser = argparse.ArgumentParser(description="Авто-пречек Этапа 0 (Фактчек v5)")
    parser.add_argument("targets", nargs="*", default=["sources"], help="Файлы или каталоги .md")
    parser.add_argument("--output", help="Путь для сохранения Markdown-отчёта")
    parser.add_argument("--with-project", action="store_true", help="Дополнительно прогнать проверки project/")
    parser.add_argument("--no-linters", action="store_true", help="Пропустить томные линтеры")
    parser.add_argument("--quotes-bank", default=os.path.join("..", "QUOTES_BANK.md"), help="Путь к QUOTES_BANK.md")
    parser.add_argument("--go-api-dir", default="/usr/local/go/api", help="Каталог Go API файлов")
    args = parser.parse_args()

    files = find_md_files(args.targets)
    go_res = run_go_snippets(args.targets)
    api_leaks = check_go_api_leaks(files, args.go_api_dir)
    nongo_res = check_non_go_blocks(files)
    quotes_res = check_quotes(files, args.quotes_bank)
    versions = extract_versions(files)
    docker_res = check_docker()
    project_res = run_project_checks() if args.with_project else []
    linter_res = [] if args.no_linters else run_volume_linters(args.targets)

    elapsed = time.monotonic() - t0
    report = render_markdown(
        args.targets, files, elapsed,
        go_res, api_leaks, nongo_res, quotes_res,
        versions, docker_res, project_res, linter_res,
    )

    if args.output:
        os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(report)
        print(f"Отчёт сохранён: {args.output} ({elapsed:.1f}s)")
    else:
        print(report)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
