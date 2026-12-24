# -*- coding: utf-8 -*-
"""벡터 레이어 품질 점검과 점수 계산.

원본 보호: 이 모듈은 레이어를 읽기만 한다(getFeatures). 편집 함수는 호출하지 않으며,
도형 보정(makeValid)은 메모리에 만든 사본에만 적용한다.
"""
import re
from collections import namedtuple

from qgis.core import (
    NULL,
    Qgis,
    QgsDistanceArea,
    QgsFeatureRequest,
    QgsGeometry,
    QgsProject,
    QgsSpatialIndex,
    QgsUnitTypes,
)

TINY_AREA_M2 = 1.0        # 미세 도형 기준(㎡ 미만)
OVERLAP_MIN_M2 = 0.01     # 이 면적 이하의 겹침은 좌표 오차로 보고 제외
FULL_PENALTY_RATIO = 0.2  # 오류 비율이 이 값 이상이면 해당 항목 배점을 모두 감점

# (키, 분류, 이름, 배점, 비율의 분모 설명)
CHECKS = [
    ("invalid", "도형", "도형 오류", 20, "피처"),
    ("empty_geom", "도형", "빈 도형", 10, "피처"),
    ("duplicate_geom", "도형", "중복 도형", 10, "피처"),
    ("overlap", "도형", "겹침", 10, "피처"),
    ("tiny", "도형", "1㎡ 미만 미세 도형", 5, "피처"),
    ("empty_value", "속성", "빈 값", 10, "속성 칸"),
    ("duplicate_id", "속성", "중복 ID", 10, "피처"),
    ("negative", "속성", "음수 값", 5, "숫자 속성 칸"),
    ("no_crs", "구조", "좌표계 없음", 15, "레이어"),
    ("field_name", "구조", "필드명 공백·특수문자", 5, "필드"),
]
CHECK_NAMES = {c[0]: c[2] for c in CHECKS}
CHECK_GROUPS = {c[0]: c[1] for c in CHECKS}

# fids: 관련 피처 ID 목록, geometry: 레이어 좌표계의 도형 사본(위치가 없으면 None)
Issue = namedtuple("Issue", "check fids field detail geometry")
# status: 'ok'(점검함) 또는 'na'(해당 없음)
CheckResult = namedtuple(
    "CheckResult", "key group name weight status count affected total penalty note"
)
Result = namedtuple(
    "Result",
    "layer_name layer_id source crs_text feature_count field_count id_field "
    "score checks issues notes",
)


def is_null(value):
    if value is None:
        return True
    try:
        return bool(value == NULL)
    except (TypeError, ValueError):
        return False


def is_blank(value):
    return is_null(value) or (isinstance(value, str) and not value.strip())


def is_bad_field_name(name):
    # \w 는 한글 등 유니코드 글자·숫자·밑줄을 포함한다.
    return re.fullmatch(r"\w+", name) is None


def penalty_of(weight, affected, total):
    if total <= 0 or affected <= 0:
        return 0.0
    return weight * min(1.0, (affected / total) / FULL_PENALTY_RATIO)


class _AreaMeter:
    """도형 면적을 ㎡ 로 환산한다."""

    def __init__(self, crs):
        self.distance_area = None
        self.factor = 1.0
        if not crs.isValid():
            return  # 좌표계가 없으면 좌표 단위를 m 로 가정
        if crs.isGeographic():
            self.distance_area = QgsDistanceArea()
            self.distance_area.setSourceCrs(crs, QgsProject.instance().transformContext())
            self.distance_area.setEllipsoid(crs.ellipsoidAcronym() or "EPSG:7030")
        else:
            unit = QgsUnitTypes.fromUnitToUnitFactor(
                crs.mapUnits(), Qgis.DistanceUnit.Meters
            )
            self.factor = unit * unit

    def area(self, geometry):
        if self.distance_area is not None:
            return self.distance_area.convertAreaMeasurement(
                self.distance_area.measureArea(geometry), Qgis.AreaUnit.SquareMeters
            )
        return geometry.area() * self.factor


def _repaired(geometry, valid):
    """겹침·면적 계산용 사본. 원본 도형은 그대로 둔다."""
    if valid:
        return geometry
    fixed = geometry.makeValid()
    return geometry if fixed.isNull() else fixed


def _polygon_parts(geometry):
    """교차 결과에서 면 부분만 모은다(접한 경계선·점은 제외)."""
    if geometry.isNull() or geometry.isEmpty():
        return None
    parts = [
        p for p in geometry.asGeometryCollection()
        if p.type() == Qgis.GeometryType.Polygon
    ]
    if not parts:
        return None
    return parts[0] if len(parts) == 1 else QgsGeometry.collectGeometry(parts)


def _normalized_wkb(geometry):
    copy = QgsGeometry(geometry)
    copy.normalize()
    return bytes(copy.asWkb())


def _same_shape(a, b, a_valid, b_valid):
    if a_valid and b_valid and a.isGeosEqual(b):
        return True
    return _normalized_wkb(a) == _normalized_wkb(b)


def diagnose(layer, id_field="", progress=None):
    """레이어를 점검해 Result 를 돌려준다. progress(0~100) 는 진행률 콜백."""

    def report(value):
        if progress:
            progress(int(value))

    fields = layer.fields()
    primary_keys = set(layer.primaryKeyAttributes())
    # 기본키(fid)는 데이터 제공자가 만드는 값이므로 속성 점검에서 제외한다.
    attr_indexes = [i for i in range(fields.count()) if i not in primary_keys]
    numeric_indexes = [i for i in attr_indexes if fields[i].isNumeric()]
    id_index = fields.indexOf(id_field) if id_field else -1

    spatial = layer.isSpatial()
    is_polygon = spatial and layer.geometryType() == Qgis.GeometryType.Polygon
    crs = layer.crs()
    meter = _AreaMeter(crs) if is_polygon else None

    issues = []
    notes = []
    feature_count = 0
    geoms = {}        # fid -> 비어 있지 않은 도형
    valid = {}        # fid -> 유효 여부
    feature_geom = {}  # fid -> 도형(속성 오류의 위치 표시에 사용)
    id_groups = {}

    expected = max(layer.featureCount(), 1)
    request = QgsFeatureRequest()
    for feature in layer.getFeatures(request):
        feature_count += 1
        if feature_count % 200 == 0:
            report(min(60, 60 * feature_count / expected))
        fid = feature.id()
        geometry = None
        if spatial:
            geometry = QgsGeometry(feature.geometry())
            if geometry.isNull() or geometry.isEmpty():
                issues.append(Issue("empty_geom", [fid], "", "도형이 없거나 비어 있음", None))
                geometry = None
            else:
                geoms[fid] = geometry
                valid[fid] = geometry.isGeosValid()
                if not valid[fid]:
                    errors = geometry.validateGeometry(Qgis.GeometryValidationEngine.Geos)
                    reason = errors[0].what() if errors else (geometry.lastError() or "유효하지 않은 도형")
                    issues.append(Issue("invalid", [fid], "", reason, geometry))
                if is_polygon:
                    area = meter.area(_repaired(geometry, valid[fid]))
                    if area < TINY_AREA_M2:
                        issues.append(
                            Issue("tiny", [fid], "", "면적 %.4f ㎡" % area, geometry)
                        )
        feature_geom[fid] = geometry

        for i in attr_indexes:
            value = feature[i]
            name = fields[i].name()
            if is_blank(value):
                issues.append(Issue("empty_value", [fid], name, "값이 비어 있음", geometry))
            elif i in numeric_indexes:
                try:
                    negative = float(value) < 0
                except (TypeError, ValueError):
                    negative = False
                if negative:
                    issues.append(Issue("negative", [fid], name, "값 %s" % value, geometry))

        if id_index >= 0:
            value = feature[id_index]
            if not is_blank(value):
                id_groups.setdefault(str(value), []).append(fid)
    report(60)

    # 중복 ID: 같은 값의 두 번째 피처부터 1건씩
    for value, fids in id_groups.items():
        for extra in fids[1:]:
            issues.append(Issue(
                "duplicate_id", [extra, fids[0]], id_field,
                "ID '%s' 가 fid %s 와 중복" % (value, fids[0]),
                _merge([feature_geom[fids[0]], feature_geom[extra]]),
            ))

    index = QgsSpatialIndex()
    for fid, geometry in geoms.items():
        index.addFeature(fid, geometry.boundingBox())

    # 중복 도형: 같은 모양의 두 번째 피처부터 1건씩
    duplicate_of = {}  # fid -> 처음 나온 같은 모양의 fid
    ordered = sorted(geoms)
    for n, fid in enumerate(ordered):
        if n % 200 == 0:
            report(60 + 15 * n / max(len(ordered), 1))
        if fid in duplicate_of:
            continue
        for other in sorted(index.intersects(geoms[fid].boundingBox())):
            if other <= fid or other in duplicate_of:
                continue
            if _same_shape(geoms[fid], geoms[other], valid[fid], valid[other]):
                duplicate_of[other] = fid
                issues.append(Issue(
                    "duplicate_geom", [other, fid], "",
                    "fid %s 와 도형이 동일" % fid, geoms[other],
                ))
    report(75)

    # 겹침: 피처 쌍 1개당 1건. 완전히 같은 도형은 '중복 도형'으로만 센다.
    if is_polygon:
        repaired = {f: _repaired(g, valid[f]) for f, g in geoms.items()}
        for n, fid in enumerate(ordered):
            if n % 100 == 0:
                report(75 + 24 * n / max(len(ordered), 1))
            for other in sorted(index.intersects(geoms[fid].boundingBox())):
                if other <= fid:
                    continue
                if duplicate_of.get(fid, fid) == duplicate_of.get(other, other):
                    continue
                if not repaired[fid].intersects(repaired[other]):
                    continue
                part = _polygon_parts(repaired[fid].intersection(repaired[other]))
                if part is None:
                    continue
                area = meter.area(part)
                if area > OVERLAP_MIN_M2:
                    issues.append(Issue(
                        "overlap", [fid, other], "",
                        "fid %s 와 fid %s 가 %.2f ㎡ 겹침" % (fid, other, area), part,
                    ))

    # 구조
    if spatial and not crs.isValid():
        issues.append(Issue("no_crs", [], "", "레이어에 좌표계가 지정되지 않음", None))
        notes.append("좌표계가 없어 면적은 좌표 단위를 m 로 가정해 계산했습니다.")
    for i in attr_indexes:
        name = fields[i].name()
        if is_bad_field_name(name):
            issues.append(Issue("field_name", [], name, "필드명 '%s'" % name, None))
    if id_index < 0:
        notes.append("ID 필드를 선택하지 않아 중복 ID 는 점검하지 않았습니다.")
    if feature_count == 0:
        notes.append("피처가 없어 점수를 계산하지 않았습니다.")

    order = {c[0]: n for n, c in enumerate(CHECKS)}
    issues.sort(key=lambda x: (order[x.check], x.fids[:1] or [0], x.field))

    checks = []
    for key, group, name, weight, unit in CHECKS:
        found = [x for x in issues if x.check == key]
        status, note = "ok", ""
        if key in ("invalid", "empty_geom", "duplicate_geom"):
            total = feature_count
            if not spatial:
                status, note = "na", "도형이 없는 레이어"
        elif key in ("overlap", "tiny"):
            total = feature_count
            if not is_polygon:
                status, note = "na", "면 레이어가 아님"
        elif key == "empty_value":
            total = feature_count * len(attr_indexes)
            if not attr_indexes:
                status, note = "na", "속성 필드 없음"
        elif key == "negative":
            total = feature_count * len(numeric_indexes)
            if not numeric_indexes:
                status, note = "na", "숫자 필드 없음"
        elif key == "duplicate_id":
            total = feature_count
            if id_index < 0:
                status, note = "na", "ID 필드 미선택"
        elif key == "no_crs":
            total = 1
            if not spatial:
                status, note = "na", "도형이 없는 레이어"
        else:  # field_name
            total = len(attr_indexes)
            if not attr_indexes:
                status, note = "na", "속성 필드 없음"
        if key == "overlap":
            affected = len({f for x in found for f in x.fids})
        else:
            affected = len(found)
        checks.append(CheckResult(
            key, group, name, weight, status, len(found), affected, total,
            penalty_of(weight, affected, total), note or unit,
        ))

    score = None
    if feature_count:
        score = round(max(0.0, 100 - sum(c.penalty for c in checks)), 1)

    report(100)
    return Result(
        layer.name(), layer.id(), layer.source(),
        crs.authid() or crs.description() if crs.isValid() else "없음",
        feature_count, len(attr_indexes), id_field if id_index >= 0 else "",
        score, checks, issues, notes,
    )


def _merge(geometries):
    parts = [g for g in geometries if g is not None]
    if not parts:
        return None
    if len(parts) == 1 or parts[0].type() != parts[1].type():
        return parts[0]
    merged = QgsGeometry.collectGeometry(parts)
    return parts[0] if merged.isNull() else merged


def formula_text():
    weights = ", ".join("%s %d" % (c[2], c[3]) for c in CHECKS)
    return (
        "점수 = 100 − 항목별 감점의 합\n"
        "항목별 감점 = 배점 × min(1, 오류 비율 ÷ %d%%)  (오류 비율이 %d%% 이상이면 배점 전부 감점)\n"
        "배점(합계 100): %s\n"
        "오류 비율: 도형·중복 ID 는 피처 수, 빈 값은 전체 속성 칸, 음수는 숫자 속성 칸, "
        "필드명은 필드 수 대비. 겹침은 겹침에 관련된 피처 수 기준. "
        "해당 없는 항목은 감점하지 않습니다.\n"
        "건수 기준: 중복 도형·중복 ID 는 두 번째부터, 겹침은 피처 쌍, 빈 값·음수는 속성 칸 1개를 "
        "1건으로 셉니다. %.2f㎡ 이하의 겹침은 제외합니다."
        % (FULL_PENALTY_RATIO * 100, FULL_PENALTY_RATIO * 100, weights, OVERLAP_MIN_M2)
    )
