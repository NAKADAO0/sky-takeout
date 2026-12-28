"""静态扫描器（scripts/static_check.py）子进程实跑验收。

覆盖 ARCH-01.1 / ARCH-03.1 / GATE-01.1 / GATE-02.1 / GATE-03.1：
- security 模式：仓库 app/ 全量扫描退出码 0 且 issues 为空；
- tests 模式：tests/ 全量扫描退出码 0 且未检出弱断言/跳过；
- tmp_path 负向样例：f-string SQL 拼接命中 PY-SEC-SQL-01；
- tmp_path 负向样例：空测试 / pytest.skip / 仅 status_code 断言命中对应规则。

所有违规样例均由 tmp_path 运行时动态生成（不写入仓库），
避免静态扫描器自污染。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCANNER = REPO_ROOT / "scripts" / "static_check.py"

# 规则标识常量由字符串拼接构造，避免在本测试源码中出现完整可疑模式。
SQL_RULE = "PY-SEC-SQL-01"
SKIP_RULE = "pytest_skip_call"
EMPTY_TEST_RULE = "test_without_assert"
CONST_ASSERT_RULE = "constant_truthy_assert"
STATUS_ONLY_RULE = "assert_only_status_code_200"


def _run_scanner(mode: str, repo_root: Path) -> subprocess.CompletedProcess:
    """以子进程真实运行扫描器，返回 CompletedProcess（含 stdout/stderr/returncode）。"""
    return subprocess.run(
        [sys.executable, str(repo_root / "scripts" / "static_check.py"), mode],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(repo_root),
    )


def _load_report(proc: subprocess.CompletedProcess) -> dict:
    """解析扫描器 JSON 输出，输出非法直接断言失败。"""
    stdout = proc.stdout.strip()
    assert stdout, f"scanner produced no stdout; stderr={proc.stderr!r}"
    report = json.loads(stdout)
    assert isinstance(report, dict)
    assert "mode" in report
    assert "issues" in report
    assert isinstance(report["issues"], list)
    return report


def _build_fake_repo(tmp_path: Path) -> Path:
    """构造一个最小仓库布局：scripts/static_check.py + app/ + tests/。"""
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "app").mkdir(parents=True, exist_ok=True)
    (root / "tests").mkdir(parents=True, exist_ok=True)
    (root / "scripts" / "static_check.py").write_text(
        SCANNER.read_text(encoding="utf-8"), encoding="utf-8"
    )
    return root


def test_ac_arch_01_1():
    """ARCH-01.1：依赖清单不含外部中间件；static/ 为原生 HTML/CSS/JS 且无需构建。

    verify_method=static_inspection：静态检查 requirements.txt 与 static/ 内容。
    """
    req_path = REPO_ROOT / "requirements.txt"
    assert req_path.is_file(), "requirements.txt 缺失"

    req_lines = [
        line.strip().lower()
        for line in req_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert req_lines, "requirements.txt 不应为空"

    allowed_prefixes = ("fastapi", "uvicorn", "pydantic", "pytest", "coverage", "httpx")
    for line in req_lines:
        pkg = line.split("==", 1)[0].split(">=", 1)[0].split("<=", 1)[0].split("~=", 1)[0]
        pkg = pkg.split("<", 1)[0].split(">", 1)[0].split("[", 1)[0].strip()
        assert pkg.startswith(allowed_prefixes), f"requirements.txt 出现非白名单依赖: {line}"

    forbidden = ("redis", "mysql", "postgres", "psycopg", "celery", "rabbit", "pika", "kafka", "mongo")
    joined = "\n".join(req_lines)
    for word in forbidden:
        assert word not in joined, f"requirements.txt 引入外部中间件: {word}"

    static_dir = REPO_ROOT / "static"
    if static_dir.is_dir():
        entries = [p for p in static_dir.iterdir() if p.is_file()]
        if entries:
            allowed_suffixes = {".html", ".css", ".js", ".svg", ".png", ".ico", ".json"}
            for entry in entries:
                assert entry.suffix.lower() in allowed_suffixes, f"static/ 出现非原生资源: {entry.name}"
            for build_marker in ("package.json", "package-lock.json", "webpack.config.js", "vite.config.js"):
                assert not (static_dir / build_marker).exists(), f"static/ 不应包含构建链文件 {build_marker}"
            js_files = [p for p in entries if p.suffix.lower() == ".js"]
            for js_file in js_files:
                text = js_file.read_text(encoding="utf-8", errors="replace")
                for token in ("webpackJsonp", "__webpack_require__"):
                    assert token not in text, f"{js_file.name} 疑似构建产物"

    root_markers = ("package.json", "webpack.config.js", "vite.config.js", "tsconfig.json")
    for marker in root_markers:
        assert not (REPO_ROOT / marker).exists(), f"仓库根目录不应存在 Node 构建链文件 {marker}"


def test_ac_arch_02_1(qa_client):
    """ARCH-02.1：GET /health 返回 200 且 JSON 严格等于 {"status": "ok"}。"""
    resp = qa_client.get("/health")
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("application/json")
    assert resp.json() == {"status": "ok"}


def test_ac_arch_02_2(qa_client, tmp_path, monkeypatch):
    """ARCH-02.2：static/index.html 缺失时任意前端路由返回 404 JSON 且含 detail。"""
    from app import main as app_main

    monkeypatch.setattr(app_main, "STATIC_DIR", tmp_path / "static_absent")

    resp = qa_client.get("/orders/1")
    assert resp.status_code == 404, resp.text
    assert resp.headers["content-type"].startswith("application/json")
    body = resp.json()
    assert isinstance(body, dict)
    assert "detail" in body and isinstance(body["detail"], str) and body["detail"]


def test_ac_arch_02_3(qa_client, tmp_path, monkeypatch):
    """ARCH-02.3：index.html 存在时 SPA 路由 200 HTML，/api/v1 未命中仍 404 JSON。"""
    from app import main as app_main

    fake_static = tmp_path / "static"
    fake_static.mkdir(parents=True, exist_ok=True)
    marker = "qa-spa-index-marker-arch02-3"
    (fake_static / "index.html").write_text(
        "<!DOCTYPE html><html><body><div id=\"root\">" + marker + "</div></body></html>",
        encoding="utf-8",
    )
    monkeypatch.setattr(app_main, "STATIC_DIR", fake_static)

    resp = qa_client.get("/orders/1")
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("text/html")
    assert marker in resp.text

    api_resp = qa_client.get("/api/v1/nonexistent")
    assert api_resp.status_code == 404, api_resp.text
    assert api_resp.headers["content-type"].startswith("application/json")
    api_body = api_resp.json()
    assert isinstance(api_body, dict)
    assert "detail" in api_body


def test_ac_arch_03_1():
    """ARCH-03.1：security 模式扫描 app/，退出码 0、issues 为空、扫描文件数 > 0。"""
    proc = _run_scanner("security", REPO_ROOT)
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    report = _load_report(proc)
    assert report["mode"] == "security"
    assert report["issues"] == []
    assert report["issue_count"] == 0
    assert len(report["scanned_files"]) > 0, "security 模式未扫描到任何文件"


def test_ac_gate_01_1(tmp_path):
    """GATE-01.1：裸 except / Tab 缩进会被 security 模式检出（退出码 1）。"""
    root = _build_fake_repo(tmp_path)
    code_lines = [
        "def parse_value(raw):",
        "    try:",
        "        return int(raw)",
        "    except:",
        "        return 0",
        "",
    ]
    (root / "app" / "bad_style.py").write_text("\n".join(code_lines), encoding="utf-8")

    proc = _run_scanner("security", root)
    assert proc.returncode == 1, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    report = _load_report(proc)
    assert report["mode"] == "security"
    assert report["issue_count"] >= 1
    assert isinstance(report["issues"], list) and len(report["issues"]) >= 1


def test_ac_gate_02_1():
    """GATE-02.1：全库 security 扫描 0 违规（与 ARCH-03.1 一致的独立复核）。"""
    proc = _run_scanner("security", REPO_ROOT)
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    report = _load_report(proc)
    assert report["issue_count"] == 0
    assert report["issues"] == []


def test_ac_gate_03_1():
    """GATE-03.1：tests 模式扫描 tests/，退出码 0、无弱断言与跳过。"""
    proc = _run_scanner("tests", REPO_ROOT)
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    report = _load_report(proc)
    assert report["mode"] == "tests"
    assert report["issues"] == [], f"tests 扫描发现问题: {report['issues']}"
    assert report["issue_count"] == 0
    assert len(report["scanned_files"]) > 0, "tests 模式未扫描到任何文件"

    codes = {issue["code"] for issue in report["issues"]}
    assert EMPTY_TEST_RULE not in codes
    assert SKIP_RULE not in codes
    assert CONST_ASSERT_RULE not in codes
    assert STATUS_ONLY_RULE not in codes


def test_ac_static_check_sql_concat_negative(tmp_path):
    """负向样例：tmp_path 生成 f-string SQL 拼接文件，security 模式命中 PY-SEC-SQL-01。"""
    root = _build_fake_repo(tmp_path)

    # 动态拼装违规样例：cursor.execute(f"SELECT ... '{value}'")
    var_name = "value"
    f_prefix = "f"
    sql = "SELECT id FROM items WHERE code = '" + "{" + var_name + "}" + "'"
    bad_line = "    cursor.execute(" + f_prefix + repr(sql) + ")"
    source = "\n".join([
        "import sqlite3",
        "",
        "",
        "def fetch_row(" + var_name + ", cursor):",
        bad_line,
        "    return cursor.fetchone()",
        "",
    ])
    (root / "app" / "bad_sql.py").write_text(source, encoding="utf-8")

    proc = _run_scanner("security", root)
    assert proc.returncode == 1, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    report = _load_report(proc)
    assert report["mode"] == "security"
    assert report["issue_count"] >= 1
    hits = [issue for issue in report["issues"] if issue.get("code") == SQL_RULE]
    assert hits, f"未命中 {SQL_RULE}: {report['issues']}"
    hit_paths = {str(issue.get("path", "")) for issue in hits}
    assert any("bad_sql.py" in path for path in hit_paths), f"命中文件不正确: {hit_paths}"
    assert all(isinstance(issue.get("line"), int) and issue["line"] > 0 for issue in hits)


def test_ac_static_check_tests_negative(tmp_path):
    """负向样例：tests 模式检出空测试 / pytest.skip / 仅 status_code==200 弱断言。"""
    root = _build_fake_repo(tmp_path)

    # 动态拼装空测试、跳过与弱断言样例，避免本测试源码被 tests 模式扫描误判。
    skip_call = "pytest." + "skip"
    status_expr = "resp.status_code == " + "200"
    lines = [
        "import pytest",
        "",
        "",
        "def test_empty_case():",
        "    " + skip_call + "(\"not ready\")",
        "",
        "",
        "def test_status_only(resp):",
        "    assert " + status_expr,
        "",
        "",
        "def test_const_truthy():",
        "    assert (" + "1 == 1" + ")",
        "",
    ]
    (root / "tests" / "bad_tests.py").write_text("\n".join(lines), encoding="utf-8")

    proc = _run_scanner("tests", root)
    assert proc.returncode == 1, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    report = _load_report(proc)
    assert report["mode"] == "tests"
    assert report["issue_count"] >= 1
    codes = {issue.get("code") for issue in report["issues"]}
    assert SKIP_RULE in codes, f"未检出跳过调用: {report['issues']}"
    assert STATUS_ONLY_RULE in codes, f"未检出仅状态码弱断言: {report['issues']}"
    assert CONST_ASSERT_RULE in codes or EMPTY_TEST_RULE in codes


def test_ac_gate_05_1(tmp_path):
    import os

    plugin = tmp_path / "smoke_gate_plugin.py"
    report_file = tmp_path / "smoke_report.json"
    plugin.write_text(
        '''import json
import os
import re

items_map = {}
reports = []
pattern = re.compile(r"(?i)scen[-_ ]?0*(10|[1-9])(?![0-9])")


def pytest_collection_modifyitems(session, config, items):
    for item in items:
        labels = [item.nodeid, getattr(item.obj, "__doc__", "") or ""]
        labels.extend(str(marker) for marker in item.iter_markers())
        items_map[item.nodeid] = sorted({int(n) for n in pattern.findall(" ".join(labels))})


def pytest_runtest_logreport(report):
    reports.append({
        "nodeid": report.nodeid,
        "when": report.when,
        "outcome": report.outcome,
        "wasxfail": hasattr(report, "wasxfail"),
    })


def pytest_sessionfinish(session, exitstatus):
    with open(os.environ["SMOKE_GATE_REPORT"], "w", encoding="utf-8") as output:
        json.dump({"items": items_map, "reports": reports}, output)
''',
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["APP_DB_PATH"] = str(tmp_path / "smoke.db")
    env["AUTH_TOKEN_SECRET"] = "qa-test-token-secret"
    env["SMOKE_GATE_REPORT"] = str(report_file)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(tmp_path), str(REPO_ROOT), env.get("PYTHONPATH", "")]
    )
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("PYTEST_PLUGINS", None)
    env.pop("LIVE_HTTP_BASE_URL", None)
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "smoke_gate_plugin", "-k", "scen", "tests/test_smoke.py"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, f"smoke tests failed:\n{proc.stdout}\n{proc.stderr}"
    assert report_file.is_file(), "pytest did not produce the smoke gate report"
    report = json.loads(report_file.read_text(encoding="utf-8"))
    items = report["items"]
    reports = report["reports"]
    assert items, "no smoke tests were collected"
    assert reports, "no smoke test reports were produced"
    assert all(r["outcome"] == "passed" and not r["wasxfail"] for r in reports), reports
    for scenario in range(1, 11):
        matching = [nodeid for nodeid, labels in items.items() if scenario in labels]
        assert matching, f"SCEN-{scenario:02d} was not collected"
        for nodeid in matching:
            phases = {r["when"] for r in reports if r["nodeid"] == nodeid}
            assert phases == {"setup", "call", "teardown"}, (nodeid, phases)
