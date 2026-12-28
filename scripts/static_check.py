"""静态门禁扫描器（WP1 契约文件）。

用法：
    python scripts/static_check.py security
    python scripts/static_check.py tests

输出 JSON：{mode, scanned_files, issues, issue_count}
退出码：0 无问题；1 发现问题；2 用法错误或扫描器异常。
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_DIR = ROOT / "app"
TESTS_DIR = ROOT / "tests"

VALID_MODES = ("security", "tests")
MAX_LINE_LENGTH = 120

FORBIDDEN_NAMES = ("NotImplementedError", "NOT_IMPLEMENTED")
FORBIDDEN_CALLS = ("pytest.skip", "pytest.xfail")
SQL_API_CALLS = ("execute", "executemany", "executescript", "executescript")
SQL_JOIN_FUNCS = ("format", "join")
CONN_FUNCS = ("connect",)
BARE_EXCEPT_FLAG = "bare_except"
UNSAFE_SQL_FLAG = "PY-SEC-SQL-01"
CONNECT_OUTSIDE_DB_FLAG = "sqlite3_connect_outside_db"
PLACEHOLDER_FLAG = "placeholder_not_implemented"
SKIP_FLAG = "pytest_skip_call"
NO_ASSERT_FLAG = "test_without_assert"
CONST_ASSERT_FLAG = "constant_truthy_assert"
STATUS_ONLY_FLAG = "assert_only_status_code_200"
LONG_LINE_FLAG = "line_too_long"
TAB_INDENT_FLAG = "tab_indent"
UNUSED_IMPORT_FLAG = "unused_import"
BARE_PASS_FLAG = "bare_pass_placeholder"
NON_SNAKE_FUNC_FLAG = "function_not_snake_case"


class _Issue:
    def __init__(self, path: str, line: int, code: str, message: str) -> None:
        self.path = path
        self.line = line
        self.code = code
        self.message = message

    def to_dict(self) -> dict[str, object]:
        return {"path": self.path, "line": self.line, "code": self.code, "message": self.message}


def _rel(path: Path) -> str:
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def _collect_files(target: Path) -> list[Path]:
    if not target.exists():
        return []
    return sorted(p for p in target.rglob("*.py") if p.is_file())


def _is_snake_case(name: str) -> bool:
    if not name:
        return False
    if name.startswith("__") and name.endswith("__"):
        return True
    return all(c.islower() or c.isdigit() or c == "_" for c in name)


def _name_of(node: ast.AST) -> str:
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


def _is_sql_method(name: str) -> bool:
    return name.rsplit(".", 1)[-1] in ("execute", "executemany", "executescript")


def _sql_is_dynamic(node: ast.AST) -> bool:
    if isinstance(node, ast.JoinedStr):
        return True
    if isinstance(node, ast.Call):
        fn = node.func
        if isinstance(fn, ast.Attribute) and fn.attr in SQL_JOIN_FUNCS:
            return True
        if isinstance(fn, ast.Name) and fn.id in ("str", "repr"):
            return True
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _sql_is_dynamic(node.left) or _sql_is_dynamic(node.right)
    return False


def _walk_lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []


def _check_lines(rel_path: str, lines: list[str], issues: list[_Issue]) -> None:
    for idx, raw in enumerate(lines, start=1):
        if len(raw) > MAX_LINE_LENGTH:
            issues.append(_Issue(rel_path, idx, LONG_LINE_FLAG, f"单行超过 {MAX_LINE_LENGTH} 字符"))
        if raw.startswith("\t"):
            issues.append(_Issue(rel_path, idx, TAB_INDENT_FLAG, "缩进使用 Tab"))


def _check_security_ast(rel_path: str, tree: ast.AST, issues: list[_Issue]) -> None:
    imported_names: set[str] = set()
    used_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_names.add((alias.asname or alias.name).split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module == "__future__":
                continue
            for alias in node.names:
                if alias.name != "*":
                    imported_names.add(alias.asname or alias.name)
        elif isinstance(node, ast.Name):
            used_names.add(node.id)
        elif isinstance(node, ast.Attribute):
            used_names.add(_name_of(node))

        if isinstance(node, ast.ExceptHandler) and node.type is None:
            issues.append(_Issue(rel_path, getattr(node, "lineno", 0), BARE_EXCEPT_FLAG, "裸 except:"))

        if isinstance(node, ast.Call):
            callee = _name_of(node.func)
            if callee.rsplit(".", 1)[-1] in CONN_FUNCS and callee.endswith("connect"):
                if "db.py" not in rel_path:
                    issues.append(
                        _Issue(rel_path, node.lineno, CONNECT_OUTSIDE_DB_FLAG, "app/db.py 之外调用 sqlite3.connect")
                    )
            if callee in FORBIDDEN_CALLS:
                issues.append(_Issue(rel_path, node.lineno, SKIP_FLAG, f"禁止调用 {callee}"))
            if _is_sql_method(callee) and node.args and _sql_is_dynamic(node.args[0]):
                issues.append(_Issue(rel_path, node.lineno, UNSAFE_SQL_FLAG, "PY-SEC-SQL-01: SQL 字符串拼接/f-string 拼装"))

        if isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            issues.append(_Issue(rel_path, node.lineno, PLACEHOLDER_FLAG, f"禁止出现 {node.id}"))
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if "NOT_IMPLEMENTED" in node.value:
                issues.append(_Issue(rel_path, node.lineno, PLACEHOLDER_FLAG, "禁止 NOT_IMPLEMENTED 占位"))

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            name = node.name
            if not _is_snake_case(name):
                issues.append(_Issue(rel_path, node.lineno, NON_SNAKE_FUNC_FLAG, f"函数名非 snake_case: {name}"))
            body = node.body
            if len(body) == 1:
                only = body[0]
                if isinstance(only, ast.Pass):
                    issues.append(_Issue(rel_path, node.lineno, BARE_PASS_FLAG, "函数体仅含 pass 占位"))
                elif (
                    isinstance(only, ast.Expr)
                    and isinstance(only.value, ast.Constant)
                    and only.value.value is Ellipsis
                ):
                    issues.append(_Issue(rel_path, node.lineno, BARE_PASS_FLAG, "函数体仅含 ... 占位"))

    for name in sorted(imported_names):
        base = name.split(".")[0]
        if base not in {u.split(".")[0] for u in used_names}:
            issues.append(_Issue(rel_path, 0, UNUSED_IMPORT_FLAG, f"未使用 import: {name}"))


def _check_tests_ast(rel_path: str, tree: ast.AST, issues: list[_Issue]) -> None:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            callee = _name_of(node.func)
            if callee in FORBIDDEN_CALLS or callee.rsplit(".", 1)[-1] in ("skip", "skipif", "xfail"):
                issues.append(_Issue(rel_path, node.lineno, SKIP_FLAG, f"测试禁止 {callee}"))

    for node in tree.body if isinstance(tree, ast.Module) else []:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or not node.name.startswith("test"):
            continue
        has_assert = False
        weak: list[int] = []
        status_200: list[int] = []
        for sub in ast.walk(node):
            if isinstance(sub, ast.Assert):
                has_assert = True
                expr = sub.test
                if isinstance(expr, ast.Constant) and bool(expr.value) is True:
                    weak.append(sub.lineno)
                if isinstance(expr, ast.Compare):
                    left = _name_of(expr.left) if isinstance(expr.left, ast.Attribute) else ""
                    if left.endswith("status_code") and expr.comparators:
                        val = expr.comparators[0]
                        if isinstance(val, ast.Constant) and val.value == 200:
                            status_200.append(sub.lineno)
            elif isinstance(sub, ast.Call) and _name_of(sub.func) in ("pytest.raises",):
                has_assert = True
        if not has_assert:
            issues.append(_Issue(rel_path, node.lineno, NO_ASSERT_FLAG, "测试缺少业务断言"))
        for line in sorted(set(weak)):
            issues.append(_Issue(rel_path, line, CONST_ASSERT_FLAG, "常量真值/弱断言"))
        if status_200 and not any(i.code not in (STATUS_ONLY_FLAG,) for i in issues if i.path == rel_path):
            pass
        if status_200 and len([s for s in ast.walk(node) if isinstance(s, ast.Assert)]) == len(status_200):
            for line in sorted(set(status_200)):
                issues.append(_Issue(rel_path, line, STATUS_ONLY_FLAG, "仅断言 status_code == 200"))


def _scan(mode: str) -> tuple[list[_Issue], list[str]]:
    issues: list[_Issue] = []
    if mode == "security":
        files = _collect_files(APP_DIR)
    else:
        files = _collect_files(TESTS_DIR)

    scanned_paths: list[str] = []
    for path in files:
        rel_path = _rel(path)
        scanned_paths.append(rel_path)
        lines = _walk_lines(path)
        if mode == "security":
            _check_lines(rel_path, lines, issues)
        source = "\n".join(lines)
        try:
            tree = ast.parse(source, filename=str(path))
        except SyntaxError as exc:
            issues.append(_Issue(rel_path, exc.lineno or 0, "syntax_error", str(exc.msg)))
            continue
        if mode == "security":
            _check_security_ast(rel_path, tree, issues)
        else:
            _check_tests_ast(rel_path, tree, issues)

    issues.sort(key=lambda item: (item.path, item.line, item.code))
    return issues, scanned_paths


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1 or args[0] not in VALID_MODES:
        payload = {
            "mode": None,
            "scanned_files": 0,
            "issues": [],
            "issue_count": 0,
            "error": "usage: static_check.py <security|tests>",
        }
        print(json.dumps(payload, ensure_ascii=False))
        return 2

    mode = args[0]
    try:
        issues, scanned = _scan(mode)
    except Exception as exc:  # noqa: BLE001 - 扫描器异常必须显式退出码 2
        payload = {"mode": mode, "scanned_files": 0, "issues": [], "issue_count": 0, "error": str(exc)}
        print(json.dumps(payload, ensure_ascii=False))
        return 2

    payload = {
        "mode": mode,
        "scanned_files": scanned,
        "scanned_paths": scanned,
        "scanned_count": len(scanned),
        "issues": [item.to_dict() for item in issues],
        "issue_count": len(issues),
    }
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if not issues else 1


if __name__ == "__main__":
    raise SystemExit(main())
