#!/usr/bin/env python3
"""
book/tools/verify_editorial.py
Инструмент валидации авторской редактуры "ДО и ПОСЛЕ".
Гарантирует сохранение технических сущностей, тем, терминов,
выносок, wikilinks и диаграмм при правках текста.
"""

import argparse
import os
import re
import subprocess
import sys
from typing import Any


KEY_CALLOUTS = ("solution", "practice", "check", "interview")


def extract_entities(content: str) -> dict[str, Any]:
    """Извлечение смысловых сущностей из статьи для контроля покрытия."""
    headings = [m.group(2).strip() for m in re.finditer(r"^(#{2,4})\s+(.+)$", content, re.MULTILINE)]

    code_terms = set(re.findall(r"`([^`\n]+)`", content))
    identifiers = {t.strip() for t in code_terms if 1 <= len(t.strip()) <= 40 and not t.strip().startswith("//")}

    callouts: list[dict[str, str]] = []
    callout_counts: dict[str, int] = {k: 0 for k in KEY_CALLOUTS}
    for m in re.finditer(r"^\s*>\s*\[!([a-zA-Z0-9_-]+)\]\s*(.*)$", content, re.MULTILINE):
        ctype = m.group(1).lower()
        callouts.append({"type": ctype, "title": m.group(2).strip()})
        if ctype in callout_counts:
            callout_counts[ctype] += 1

    mermaid_blocks = re.findall(r"```mermaid(.*?)```", content, re.DOTALL | re.IGNORECASE)
    wikilinks = set(re.findall(r"\[\[(.*?)\]\]", content))

    return {
        "headings": headings,
        "identifiers": identifiers,
        "callouts": callouts,
        "callout_counts": callout_counts,
        "mermaid_count": len(mermaid_blocks),
        "wikilinks": wikilinks,
        "bytes": len(content.encode("utf-8")),
        "words": len(content.split()),
    }


def compare_articles(
    original_content: str,
    edited_content: str,
    allow_link_changes: bool = False,
) -> dict[str, Any]:
    """Сравнение статьи ДО и ПОСЛЕ редактуры."""
    before = extract_entities(original_content)
    after = extract_entities(edited_content)

    missing_identifiers = []
    for ident in sorted(before["identifiers"]):
        if ident not in edited_content and ident.lower() not in edited_content.lower():
            missing_identifiers.append(ident)

    missing_headings = []
    for h in before["headings"]:
        words = [w.lower() for w in re.findall(r"[а-яёa-z0-9]+", h) if len(w) > 3]
        matched = False
        for after_h in after["headings"]:
            after_words = [w.lower() for w in re.findall(r"[а-яёa-z0-9]+", after_h) if len(w) > 3]
            overlap = set(words) & set(after_words)
            if len(overlap) >= min(len(words), 2):
                matched = True
                break
        if not matched and words:
            text_overlap = sum(1 for w in words if w in edited_content.lower())
            if text_overlap < len(words) * 0.6:
                missing_headings.append(h)

    missing_callouts = {
        k: (before["callout_counts"][k], after["callout_counts"][k])
        for k in KEY_CALLOUTS
        if after["callout_counts"][k] < before["callout_counts"][k]
    }
    missing_wikilinks = sorted(before["wikilinks"] - after["wikilinks"])

    total_before_terms = len(before["identifiers"])
    preserved_terms_count = total_before_terms - len(missing_identifiers)
    terms_ratio = (preserved_terms_count / total_before_terms * 100) if total_before_terms > 0 else 100.0

    is_passed = (
        terms_ratio >= 90.0
        and len(missing_headings) == 0
        and after["mermaid_count"] >= before["mermaid_count"]
        and after["bytes"] >= int(before["bytes"] * 0.8)
        and len(missing_callouts) == 0
        and (allow_link_changes or len(missing_wikilinks) == 0)
    )

    return {
        "passed": is_passed,
        "terms_ratio": terms_ratio,
        "before_terms_count": total_before_terms,
        "after_terms_count": len(after["identifiers"]),
        "missing_identifiers": missing_identifiers,
        "missing_headings": missing_headings,
        "missing_callouts": missing_callouts,
        "missing_wikilinks": missing_wikilinks,
        "before_callouts": len(before["callouts"]),
        "after_callouts": len(after["callouts"]),
        "before_mermaid": before["mermaid_count"],
        "after_mermaid": after["mermaid_count"],
        "before_bytes": before["bytes"],
        "after_bytes": after["bytes"],
        "before_words": before["words"],
        "after_words": after["words"],
    }


def print_diff_report(file_label: str, report: dict[str, Any]) -> None:
    """Форматированный вывод отчета проверки ДО и ПОСЛЕ."""
    status_icon = "✅" if report["passed"] else "❌"
    status_text = "ПРОЙДЕНО (БЕЗ ПОТЕРЬ)" if report["passed"] else "ОБНАРУЖЕНЫ ПОТЕРИ"

    print(f"\n{status_icon} Отчет валидации редактуры: {file_label}")
    print("=" * 70)
    print(f"Статус проверки:           {status_text}")
    print(
        f"Сохранение терминов/кода:  {report['terms_ratio']:.1f}% "
        f"({report['before_terms_count'] - len(report['missing_identifiers'])} из {report['before_terms_count']})"
    )
    print(f"Новых терминов/концепций:  +{max(0, report['after_terms_count'] - report['before_terms_count'])}")
    print(f"Диаграммы Mermaid:         ДО: {report['before_mermaid']} | ПОСЛЕ: {report['after_mermaid']}")
    print(f"Блоки-выноски (Callouts):  ДО: {report['before_callouts']} | ПОСЛЕ: {report['after_callouts']}")
    print(
        f"Объем текста (байты):      ДО: {report['before_bytes']} | ПОСЛЕ: {report['after_bytes']} "
        f"(прирост: {report['after_bytes'] - report['before_bytes']:+d} байт)"
    )
    print(f"Слов в статье:             ДО: {report['before_words']} | ПОСЛЕ: {report['after_words']}")

    if report["missing_headings"]:
        print("\n⚠️ ВНИМАНИЕ: Возможно утеряны темы заголовков:")
        for h in report["missing_headings"]:
            print(f"  - {h}")

    if report["missing_callouts"]:
        print("\n⚠️ ВНИМАНИЕ: Уменьшилось число ключевых выносок:")
        for k, (b_cnt, a_cnt) in report["missing_callouts"].items():
            print(f"  - [!{k}]: ДО {b_cnt} -> ПОСЛЕ {a_cnt}")

    if report["missing_wikilinks"]:
        print(f"\n⚠️ ВНИМАНИЕ: Пропавшие [[wikilinks]] ({len(report['missing_wikilinks'])}):")
        for wl in report["missing_wikilinks"][:10]:
            print(f"  - [[{wl}]]")

    if report["missing_identifiers"]:
        print(f"\n⚠️ ВНИМАНИЕ: Утерянные технические идентификаторы/термины ({len(report['missing_identifiers'])}):")
        for ident in report["missing_identifiers"][:10]:
            print(f"  - `{ident}`")
        if len(report["missing_identifiers"]) > 10:
            print(f"  ... и еще {len(report['missing_identifiers']) - 10} терминов.")
    print("=" * 70)


def get_git_diff_md_files(git_ref: str) -> list[str]:
    res = subprocess.run(
        ["git", "diff", "--name-only", git_ref, "--", "*.md"],
        capture_output=True,
        text=True,
        check=True,
    )
    return [ln.strip() for ln in res.stdout.splitlines() if ln.strip() and os.path.exists(ln.strip())]


def main() -> int:
    parser = argparse.ArgumentParser(description="Валидатор ДО и ПОСЛЕ редактуры")
    parser.add_argument("current_files", nargs="*", help="Пути к отредактированным файлам")
    parser.add_argument("--git-ref", default="HEAD", help="Git ревизия для сравнения (по умолчанию HEAD)")
    parser.add_argument("--git-diff", action="store_true", help="Проверить все изменённые .md файлы из git diff")
    parser.add_argument("--original-file", help="Путь к исходному файлу до правки (только для 1 файла)")
    parser.add_argument("--allow-link-changes", action="store_true", help="Не считать удаление [[wikilinks]] ошибкой")

    args = parser.parse_args()

    targets = list(args.current_files)
    if args.git_diff:
        targets.extend(get_git_diff_md_files(args.git_ref))
    targets = list(dict.fromkeys(targets))

    if not targets:
        print("Нет файлов для проверки.")
        return 0

    if args.original_file and len(targets) != 1:
        print("Ошибка: --original-file допустим только при проверке одного файла.", file=sys.stderr)
        return 2

    all_passed = True
    for current_file in targets:
        if not os.path.exists(current_file):
            print(f"Ошибка: Файл {current_file} не найден.", file=sys.stderr)
            all_passed = False
            continue

        with open(current_file, "r", encoding="utf-8") as f:
            edited_content = f.read()

        if args.original_file:
            with open(args.original_file, "r", encoding="utf-8") as f:
                original_content = f.read()
        else:
            rel_path = os.path.relpath(current_file, ".")
            try:
                res = subprocess.run(
                    ["git", "show", f"{args.git_ref}:{rel_path}"],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                original_content = res.stdout
            except Exception as e:
                print(f"Не удалось получить версию из Git ({args.git_ref}:{rel_path}): {e}", file=sys.stderr)
                all_passed = False
                continue

        report = compare_articles(original_content, edited_content, allow_link_changes=args.allow_link_changes)
        print_diff_report(current_file, report)
        if not report["passed"]:
            all_passed = False

    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
