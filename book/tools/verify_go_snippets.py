#!/usr/bin/env python3
"""
Верификатор Go 1.24 листингов, тестов и бенчмарков для Томов 1–3 (`go-textbook-v2`).

Извлекает fenced `go` блоки из Markdown-файлов (включая блоки внутри цитат `> `
и спойлеров `> [!solution]` / `> [!practice]`):
- блоки с `package ...` компилируются через `go build` / `go vet` в изоляции под `go 1.24`
  + прогон `staticcheck ./...` (без явного `-go 1.24`, т. к. на хостовом Go 1.27.5
  явный флаг переопределяет версию для stdlib и ломает внутренние пакеты stdlib;
  по умолчанию `staticcheck` берёт целевую версию `go 1.24` из `go.mod`);
- блоки, содержащие `func Test...`, запускаются через `go test -race -count=1`;
- блоки, содержащие `func Benchmark...` (без Test), компилируются через `go test -c`;
- блоки с маркером `// skip-verify` или `// broken` в первых 6 строках пропускаются
  только при наличии текстового пояснения причины (≥ 4 символов помимо маркера);
- блоки с маркером `// external-deps` проверяются синтаксически через `gofmt -e`;
- блоки с маркером `// must-fail-compile` обязаны не скомпилироваться;
- фрагменты без `package ...` проверяются синтаксически через `gofmt -e`.

Использование:
    python3 book/tools/verify_go_snippets.py [--json] [--no-staticcheck] [--workers N] [targets...]
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile


def extract_go_blocks(path: str) -> list[tuple[int, str]]:
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()

    blocks: list[tuple[int, str]] = []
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
                if lang == "go":
                    blocks.append((start_line, "\n".join(buf)))
                continue
        if in_fence:
            buf.append(unquoted)

    return blocks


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


def has_skip_reason(head_lines_raw: list[str]) -> bool:
    """Проверяет, что рядом с // skip-verify или // broken есть пояснение >= 4 символов."""
    for i, ln in enumerate(head_lines_raw[:6]):
        low = ln.lower()
        for marker in ("// skip-verify", "// broken"):
            pos = low.find(marker)
            if pos != -1:
                rest = ln[pos + len(marker):].lstrip(" :-\t").strip()
                if len(rest) >= 4:
                    return True
                # Проверим соседнюю строку комментария в первых 6 строках
                for j in range(max(0, i - 1), min(len(head_lines_raw[:6]), i + 2)):
                    if j == i:
                        continue
                    adj = head_lines_raw[j].strip()
                    if adj.startswith("//"):
                        adj_text = adj[2:].strip()
                        if len(adj_text) >= 4 and "skip-verify" not in adj_text.lower() and "broken" not in adj_text.lower():
                            return True
    return False


def check_gofmt_fragment(body: str, tmp_dir: str) -> tuple[bool, str]:
    """Проверяет синтаксис фрагмента без package через 3 обёртки и gofmt -e."""
    wrappers = [
        f"package snippet\n\n{body}\n",
        f"package snippet\n\nfunc _() {{\n{body}\n}}\n",
        f"package snippet\n\nfunc _() {{\n_ = (\n{body}\n)\n}}\n",
    ]
    frag_path = os.path.join(tmp_dir, "frag.go")
    last_err = ""
    for code in wrappers:
        with open(frag_path, "w", encoding="utf-8") as gf:
            gf.write(code)
        res = subprocess.run(["gofmt", "-e", frag_path], capture_output=True, text=True)
        if res.returncode == 0:
            return True, ""
        last_err = (res.stderr or res.stdout).strip()
    return False, last_err


def has_ellipsis_placeholder(body: str) -> bool:
    """Распознаёт учебные заглушки вида '...' или '<...>' в неполных фрагментах."""
    for ln in body.splitlines():
        s = ln.strip()
        if s == "..." or s.startswith("... ") or s.endswith(" ...") or "{ ... }" in s or "{...}" in s:
            return True
        if re.search(r"<[a-zA-Z0-9_.\s-]+>", s) and not s.startswith("//"):
            return True
    return False


def parse_staticcheck_output(output: str, fp: str, base_line: int) -> list[dict]:
    findings: list[dict] = []
    for raw_ln in output.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        # Формат: file.go:line:col: message (CODE)
        m = re.match(r"^[^:]+:(\d+):\d+:\s*(.+?)\s+\(([A-Z]+\d+)\)\s*$", ln)
        if m:
            findings.append({
                "file": fp,
                "line": base_line + int(m.group(1)),
                "code": m.group(3),
                "message": m.group(2),
            })
        else:
            findings.append({
                "file": fp,
                "line": base_line,
                "code": "SC",
                "message": ln,
            })
    return findings


def verify_block(
    tmp_root: str,
    idx: int,
    fp: str,
    line_no: int,
    body: str,
    use_staticcheck: bool,
) -> dict:
    lines_raw = body.splitlines()
    head_lines = "\n".join(lines_raw[:6]).lower()
    case_dir = os.path.join(tmp_root, f"case_{idx:05d}")
    os.makedirs(case_dir, exist_ok=True)

    result: dict = {
        "ok": True,
        "kind": "",
        "message": "",
        "fragment_warning": "",
        "staticcheck": [],
    }

    if "// skip-verify" in head_lines or "// broken" in head_lines:
        if not has_skip_reason(lines_raw):
            result["ok"] = False
            result["kind"] = "skip-no-reason"
            result["message"] = f"{fp}:{line_no} [skip-no-reason]: маркер // skip-verify / // broken без пояснения причины"
            return result
        result["kind"] = "skip"
        return result

    pkg_match = re.search(r"^\s*package\s+([a-zA-Z_][a-zA-Z0-9_]*)", body, re.M)

    if "// external-deps" in head_lines:
        if pkg_match:
            ext_path = os.path.join(case_dir, "ext.go")
            with open(ext_path, "w", encoding="utf-8") as gf:
                gf.write(body + "\n")
            res = subprocess.run(["gofmt", "-e", ext_path], capture_output=True, text=True)
            ok = res.returncode == 0
            err = (res.stderr or res.stdout).strip()
        else:
            ok, err = check_gofmt_fragment(body, case_dir)
        result["kind"] = "external-deps"
        result["ok"] = ok
        if not ok:
            result["message"] = f"{fp}:{line_no} [external-deps/gofmt]:\n{err}"
        return result

    must_fail = "// must-fail-compile" in head_lines

    if not pkg_match:
        if must_fail:
            with open(os.path.join(case_dir, "go.mod"), "w", encoding="utf-8") as mf:
                mf.write("module snippetverify\n\ngo 1.24\n")
            stripped_body = body.lstrip()
            if re.match(r"^(import|func|type|const|var)\b", stripped_body):
                wrapped = f"package main\n\n{body}\n"
            else:
                wrapped = f"package main\n\nfunc main() {{\n{body}\n}}\n"
            with open(os.path.join(case_dir, "main.go"), "w", encoding="utf-8") as gf:
                gf.write(wrapped)
            res = subprocess.run(["go", "build", "-o", os.devnull, "./..."], cwd=case_dir, capture_output=True, text=True)
            if res.returncode != 0:
                result["kind"] = "expected-fail"
                return result
            result["ok"] = False
            result["kind"] = "fail"
            result["message"] = f"{fp}:{line_no}: ожидалась ошибка компиляции (// must-fail-compile), но код скомпилировался"
            return result

        ok, err = check_gofmt_fragment(body, case_dir)
        if ok:
            result["kind"] = "fragment"
            return result
        if has_ellipsis_placeholder(body):
            result["kind"] = "fragment-ellipsis"
            return result
        result["kind"] = "fragment"
        result["fragment_warning"] = f"{fp}:{line_no} [fragment-gofmt]: {err}"
        return result

    pkg_name = pkg_match.group(1)
    has_test = bool(re.search(r"^\s*func\s+Test[A-Z0-9_]\w*\s*\(", body, re.M))
    has_bench = bool(re.search(r"^\s*func\s+Benchmark[A-Z0-9_]\w*\s*\(", body, re.M))

    with open(os.path.join(case_dir, "go.mod"), "w", encoding="utf-8") as mf:
        mf.write("module snippetverify\n\ngo 1.24\n")

    filename = "main_test.go" if (has_test or has_bench) else ("main.go" if pkg_name == "main" else "lib.go")
    with open(os.path.join(case_dir, filename), "w", encoding="utf-8") as gf:
        gf.write(body + "\n")

    if must_fail:
        res = subprocess.run(["go", "build", "-o", os.devnull, "./..."], cwd=case_dir, capture_output=True, text=True)
        if res.returncode != 0:
            result["kind"] = "expected-fail"
            return result
        result["ok"] = False
        result["kind"] = "fail"
        result["message"] = f"{fp}:{line_no}: ожидалась ошибка компиляции (// must-fail-compile), но код скомпилировался"
        return result

    if has_test:
        res = subprocess.run(
            ["go", "test", "-race", "-count=1", "-timeout=20s", "./..."],
            cwd=case_dir,
            capture_output=True,
            text=True,
        )
        kind = "test-race"
    elif has_bench:
        res = subprocess.run(["go", "vet", "./..."], cwd=case_dir, capture_output=True, text=True)
        if res.returncode == 0:
            res = subprocess.run(["go", "test", "-c", "-o", os.devnull, "."], cwd=case_dir, capture_output=True, text=True)
        kind = "bench-build"
    else:
        res = subprocess.run(["go", "vet", "./..."], cwd=case_dir, capture_output=True, text=True)
        if res.returncode == 0:
            res = subprocess.run(["go", "build", "-o", os.devnull, "./..."], cwd=case_dir, capture_output=True, text=True)
        kind = "build-vet"

    result["kind"] = kind
    if res.returncode != 0:
        err_msg = (res.stderr or res.stdout).strip()
        result["ok"] = False
        result["message"] = f"{fp}:{line_no} [{kind}]:\n{err_msg}"
        return result

    if use_staticcheck:
        # Запускаем staticcheck без `-go 1.24`: на Go 1.27.5 явный `-go 1.24`
        # ломает компиляцию stdlib, а без флага staticcheck берёт go 1.24 из go.mod.
        sc_res = subprocess.run(["staticcheck", "./..."], cwd=case_dir, capture_output=True, text=True)
        if sc_res.returncode != 0:
            sc_out = (sc_res.stdout or sc_res.stderr).strip()
            result["staticcheck"] = parse_staticcheck_output(sc_out, fp, line_no)

    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Верификатор Go 1.24 сниппетов (go-textbook-v2)")
    parser.add_argument("targets", nargs="*", default=["sources"], help="Файлы или каталоги с .md")
    parser.add_argument("--json", action="store_true", help="Вывод результата в JSON")
    parser.add_argument("--no-staticcheck", action="store_true", help="Отключить staticcheck")
    parser.add_argument("--fail-on-sa", action="store_true", help="Считать SA*-диагностики staticcheck ошибкой")
    parser.add_argument("--strict-fragments", action="store_true", help="Считать fragment-gofmt предупреждения ошибкой")
    parser.add_argument("--workers", type=int, default=min(8, os.cpu_count() or 4), help="Число параллельных воркеров")
    args = parser.parse_args()

    files = find_md_files(args.targets)
    use_staticcheck = (not args.no_staticcheck) and (shutil.which("staticcheck") is not None)

    tasks: list[tuple[int, str, int, str]] = []
    idx = 0
    for fp in files:
        for line_no, body in extract_go_blocks(fp):
            idx += 1
            tasks.append((idx, fp, line_no, body))

    tmp_root = tempfile.mkdtemp(prefix="v2_go_verify_")
    stats = {
        "total": idx,
        "build-vet": 0,
        "test-race": 0,
        "bench-build": 0,
        "expected-fail": 0,
        "external-deps": 0,
        "fragment": 0,
        "fragment-ellipsis": 0,
        "skip": 0,
        "skip-no-reason": 0,
        "fail": 0,
    }
    failures: list[str] = []
    fragment_warnings: list[str] = []
    staticcheck_findings: list[dict] = []
    staticcheck_sa_findings: list[dict] = []

    try:
        ordered_results: dict[int, dict] = {}
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futs = {
                pool.submit(verify_block, tmp_root, t_idx, fp, line_no, body, use_staticcheck): t_idx
                for t_idx, fp, line_no, body in tasks
            }
            for fut in as_completed(futs):
                t_idx = futs[fut]
                ordered_results[t_idx] = fut.result()

        for t_idx in range(1, idx + 1):
            res = ordered_results[t_idx]
            kind = res["kind"]
            stats[kind] = stats.get(kind, 0) + 1
            if not res["ok"]:
                failures.append(res["message"])
            if res["fragment_warning"]:
                fragment_warnings.append(res["fragment_warning"])
            for sf in res["staticcheck"]:
                staticcheck_findings.append(sf)
                if sf["code"].startswith("SA"):
                    staticcheck_sa_findings.append(sf)
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)

    exit_fail = bool(failures)
    if args.fail_on_sa and staticcheck_sa_findings:
        exit_fail = True
    if args.strict_fragments and fragment_warnings:
        exit_fail = True

    if args.json:
        payload = {
            "stats": stats,
            "failures": failures,
            "fragment_warnings": fragment_warnings,
            "staticcheck_findings": staticcheck_findings,
            "staticcheck_sa_findings": staticcheck_sa_findings,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 1 if exit_fail else 0

    print(
        f"Проверено Go-блоков: {idx} | "
        f"build+vet: {stats['build-vet']} | "
        f"go test -race: {stats['test-race']} | "
        f"bench-build: {stats['bench-build']} | "
        f"expected-fail: {stats['expected-fail']} | "
        f"external-deps: {stats['external-deps']} | "
        f"фрагментов: {stats['fragment']} (+{stats['fragment-ellipsis']} ellipsis) | "
        f"пропущено: {stats['skip']} | "
        f"staticcheck: {len(staticcheck_findings)} (SA: {len(staticcheck_sa_findings)}) | "
        f"ошибок: {len(failures)}"
    )
    if fragment_warnings:
        print(f"Предупреждения fragment-gofmt ({len(fragment_warnings)}):")
        for fw in fragment_warnings[:20]:
            print("  WARN:", fw)
        if len(fragment_warnings) > 20:
            print(f"  ... и ещё {len(fragment_warnings) - 20}")
    if staticcheck_sa_findings:
        print(f"Staticcheck SA* ({len(staticcheck_sa_findings)}):")
        for sf in staticcheck_sa_findings:
            print(f"  [{sf['code']}] {sf['file']}:{sf['line']}: {sf['message']}")
    for f in failures:
        print("FAIL:", f, file=sys.stderr)

    return 1 if exit_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
