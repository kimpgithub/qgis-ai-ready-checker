# -*- coding: utf-8 -*-
"""진단 결과를 HTML 보고서로 만든다."""
from datetime import datetime
from html import escape

from . import checker

# 화면과 보고서가 함께 쓰는 유일한 강조색
ACCENT = "#2563eb"

_STYLE = """
body { font-family: 'Malgun Gothic', sans-serif; max-width: 880px; margin: 0 auto;
       padding: 48px 32px; color: #1f2328; font-size: 13px; line-height: 1.6; }
h1 { font-size: 13px; font-weight: normal; color: #8b9098; margin: 0; }
h2 { font-size: 15px; margin: 40px 0 8px; }
.score { margin: 4px 0 24px; }
.score b { font-size: 56px; color: %(accent)s; }
.score span { font-size: 14px; color: #8b9098; margin-left: 8px; }
table { border-collapse: collapse; width: 100%%; }
th, td { border: none; border-bottom: 1px solid #ececec; padding: 7px 10px;
         text-align: left; vertical-align: top; }
th { font-size: 11px; font-weight: normal; color: #8b9098; border-bottom-color: #cfd2d6; }
table.info { width: auto; }
table.info td { border: none; padding: 1px 24px 1px 0; }
table.info td:first-child { color: #8b9098; }
tr.muted td { color: #b4b8be; }
details { margin-top: 24px; }
summary { cursor: pointer; color: %(accent)s; }
pre { font-family: inherit; white-space: pre-wrap; font-size: 12px; color: #5c6168; }
""" % {"accent": ACCENT}


def _row(cells, tag="td", muted=False):
    return "<tr%s>%s</tr>" % (
        " class='muted'" if muted else "",
        "".join("<%s>%s</%s>" % (tag, escape(str(c)), tag) for c in cells),
    )


def score_text(result):
    return "계산 안 함" if result.score is None else "%g / 100점" % result.score


def is_clear(check):
    """오류가 없거나 해당 없는 항목(흐리게 표시한다)."""
    return check.status == "na" or check.count == 0


def check_cells(check):
    """요약 표 한 줄: 분류, 점검 항목, 건수, 감점, 배점, 오류 비율."""
    if check.status == "na":
        return [check.group, check.name, "-", "0", check.weight, "해당 없음 (%s)" % check.note]
    ratio = "%d / %d %s" % (check.affected, check.total, check.note)
    return [check.group, check.name, check.count, "%.1f" % check.penalty, check.weight, ratio]


SUMMARY_HEADERS = ["분류", "점검 항목", "건수", "감점", "배점", "오류 비율"]
ISSUE_HEADERS = ["분류", "점검 항목", "fid", "필드", "내용"]


def issue_cells(issue):
    return [
        checker.CHECK_GROUPS[issue.check],
        checker.CHECK_NAMES[issue.check],
        ", ".join(str(f) for f in issue.fids) or "-",
        issue.field or "-",
        issue.detail,
    ]


def build_html(result):
    # 원본 경로에는 사용자 폴더명이 들어갈 수 있어 파일 이름만 싣는다.
    source = result.source.split("|")[0].replace("\\", "/").rsplit("/", 1)[-1]
    layer_suffix = result.source.partition("|")[2]
    if layer_suffix:
        source += " (%s)" % layer_suffix
    info = [
        ("레이어", result.layer_name),
        ("원본", source),
        ("좌표계", result.crs_text),
        ("피처 수", result.feature_count),
        ("속성 필드 수", result.field_count),
        ("ID 필드", result.id_field or "선택 안 함"),
        ("작성 시각", datetime.now().strftime("%Y-%m-%d %H:%M")),
    ]
    parts = [
        "<!DOCTYPE html><html lang='ko'><head><meta charset='utf-8'>",
        "<title>AI-Ready 진단 보고서 - %s</title>" % escape(result.layer_name),
        "<style>%s</style></head><body>" % _STYLE,
        "<h1>AI-Ready 데이터 진단 보고서</h1>",
        "<div class='score'><b>%s</b><span>%s오류 %d건</span></div>" % (
            "계산 안 함" if result.score is None else "%g" % result.score,
            "" if result.score is None else "/ 100점 · ",
            len(result.issues),
        ),
        "<table class='info'>%s</table>" % "".join(_row(pair) for pair in info),
    ]
    if result.notes:
        parts.append("<ul>%s</ul>" % "".join("<li>%s</li>" % escape(n) for n in result.notes))
    parts.append("<h2>항목별 결과</h2><table>%s%s</table>" % (
        _row(SUMMARY_HEADERS, "th"),
        "".join(_row(check_cells(c), muted=is_clear(c)) for c in result.checks),
    ))
    parts.append("<details><summary>점수 계산 방법</summary><pre>%s</pre></details>"
                 % escape(checker.formula_text()))
    parts.append("<h2>발견한 오류 (%d건)</h2>" % len(result.issues))
    if result.issues:
        parts.append("<table>%s%s</table>" % (
            _row(ISSUE_HEADERS, "th"),
            "".join(_row(issue_cells(i)) for i in result.issues),
        ))
    else:
        parts.append("<p>발견한 오류가 없습니다.</p>")
    parts.append("</body></html>")
    return "".join(parts)
