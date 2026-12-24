# -*- coding: utf-8 -*-
"""진단 패널(도킹 창). 지도를 보면서 결과 표를 누를 수 있도록 도킹 창을 쓴다."""
import os
import re

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDockWidget,
    QFileDialog,
    QFrame,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from qgis.core import Qgis, QgsGeometry, QgsProject, QgsRectangle
from qgis.gui import QgsFieldComboBox, QgsMapLayerComboBox, QgsRubberBand

from . import checker, report


# 배경·글자색은 QGIS 테마(palette)를 따르고, 색은 강조색 하나만 더한다.
_QSS = """
#body QLabel#muted { color: gray; font-size: 11px; }
#body QComboBox { border: none; border-bottom: 1px solid rgba(128,128,128,90);
                  background: transparent; padding: 4px 2px; }
#body QPushButton { border: none; border-radius: 4px; padding: 8px 14px; }
#body QPushButton#primary { background: %(accent)s; color: white; font-weight: bold; }
#body QPushButton#primary:disabled { background: rgba(128,128,128,60); }
#body QPushButton#secondary { background: transparent; color: %(accent)s; }
#body QPushButton#secondary:hover { background: rgba(128,128,128,35); }
#body QPushButton#secondary:disabled { color: gray; }
#body QToolButton { border: none; background: transparent; color: gray; }
#body QProgressBar { border: none; background: rgba(128,128,128,40); }
#body QProgressBar::chunk { background: %(accent)s; }
#body QScrollArea, #body QScrollArea > QWidget > QWidget { border: none; background: transparent; }
#body QSplitter::handle { background: transparent; }
#body QTableWidget { border: none; background: transparent; outline: 0;
    selection-background-color: transparent; selection-color: palette(text); }
#body QTableWidget::item { border: none; border-bottom: 1px solid rgba(128,128,128,45);
                           padding: 0 3px; }
#body QTableWidget::item:selected { background: rgba(37,99,235,45); color: palette(text); }
#body QHeaderView { background: transparent; }
#body QHeaderView::section { background: transparent; color: gray; font-size: 11px;
    border: none; border-bottom: 1px solid rgba(128,128,128,120); padding: 4px 3px; }
""" % {"accent": report.ACCENT}

_HINT = "아래 표의 행을 누르면 지도에서 해당 위치를 강조합니다."


class CheckerDock(QDockWidget):
    def __init__(self, iface, parent=None):
        super().__init__("AI-Ready 데이터 진단기", parent)
        self.setObjectName("AiReadyCheckerDock")
        self.iface = iface
        self.result = None
        self.bands = []
        self._build_ui()
        self.layer_combo.layerChanged.connect(self._on_layer_changed)
        self._on_layer_changed(self.layer_combo.currentLayer())

    # ---- 화면 구성 ----------------------------------------------------
    def _build_ui(self):
        body = QWidget()
        body.setObjectName("body")
        body.setStyleSheet(_QSS)
        body.setMinimumWidth(380)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(16, 16, 16, 12)
        layout.setSpacing(12)

        form = QFormLayout()
        self.layer_combo = QgsMapLayerComboBox()
        self.layer_combo.setFilters(Qgis.LayerFilter.VectorLayer)
        self.id_combo = QgsFieldComboBox()
        self.id_combo.setAllowEmptyFieldName(True)
        form.addRow("레이어", self.layer_combo)
        form.addRow("ID 필드", self.id_combo)
        layout.addLayout(form)

        form.setHorizontalSpacing(16)

        buttons = QHBoxLayout()
        self.run_button = QPushButton("진단")
        self.save_button = QPushButton("보고서 저장")
        self.save_button.setEnabled(False)
        self.run_button.setObjectName("primary")
        self.save_button.setObjectName("secondary")
        self.run_button.clicked.connect(self.run_diagnosis)
        self.save_button.clicked.connect(self.save_report)
        buttons.addWidget(self.run_button, 1)
        buttons.addWidget(self.save_button)
        layout.addLayout(buttons)

        self.progress = QProgressBar()
        self.progress.setVisible(False)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(3)
        layout.addWidget(self.progress)

        score_box = QVBoxLayout()
        score_box.setSpacing(0)
        self.score_label = QLabel("–")
        self.score_label.setTextFormat(Qt.TextFormat.RichText)
        self.info_label = self._muted_label("레이어를 고르고 [진단]을 누르세요.")
        score_box.addWidget(self.score_label)
        score_box.addWidget(self.info_label)
        layout.addLayout(score_box)
        self._set_score("–", "")

        splitter = QSplitter(Qt.Orientation.Vertical)
        self.summary_table = self._make_table(report.SUMMARY_HEADERS)
        self.issue_table = self._make_table(report.ISSUE_HEADERS)
        self.issue_table.cellClicked.connect(lambda row, _col: self.show_issue(row))
        self.summary_table.cellClicked.connect(lambda row, _col: self._jump_to_check(row))
        splitter.addWidget(self.summary_table)
        splitter.addWidget(self.issue_table)
        splitter.setHandleWidth(16)
        splitter.setSizes([400, 300])
        layout.addWidget(splitter, 1)

        self.hint_label = self._muted_label(_HINT)
        layout.addWidget(self.hint_label)

        self.formula_button = QToolButton()
        self.formula_button.setText("점수 계산 방법")
        self.formula_button.setCheckable(True)
        self.formula_button.setArrowType(Qt.ArrowType.RightArrow)
        self.formula_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.formula_button.toggled.connect(self._toggle_formula)
        layout.addWidget(self.formula_button)

        formula = self._muted_label(checker.formula_text())
        formula.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.formula_area = QScrollArea()
        self.formula_area.setFrameShape(QFrame.Shape.NoFrame)
        self.formula_area.setWidgetResizable(True)
        self.formula_area.setWidget(formula)
        self.formula_area.setFixedHeight(120)
        self.formula_area.setVisible(False)
        layout.addWidget(self.formula_area)

        self.setWidget(body)

    def _muted_label(self, text):
        label = QLabel(text)
        label.setObjectName("muted")
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        return label

    def _set_score(self, score, detail):
        self.score_label.setText(
            "<span style='font-size:44px; font-weight:bold'>%s</span>"
            "<span style='font-size:13px; color:gray'>&nbsp;&nbsp;%s</span>" % (score, detail))

    def _toggle_formula(self, opened):
        self.formula_button.setArrowType(
            Qt.ArrowType.DownArrow if opened else Qt.ArrowType.RightArrow)
        self.formula_area.setVisible(opened)

    def _make_table(self, headers):
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.verticalHeader().setVisible(False)
        table.setShowGrid(False)
        table.setColumnHidden(0, True)  # 좁은 패널에서는 '분류' 열을 접는다(보고서에는 표시)
        table.setFrameShape(QFrame.Shape.NoFrame)
        header_align = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        table.horizontalHeader().setDefaultAlignment(header_align)
        table.horizontalHeader().setHighlightSections(False)
        table.verticalHeader().setMinimumSectionSize(18)
        table.verticalHeader().setDefaultSectionSize(table.fontMetrics().height() + 10)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        header = table.horizontalHeader()
        header.setMinimumSectionSize(28)
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setStretchLastSection(True)
        return table

    def _fill(self, table, rows):
        table.setRowCount(len(rows))
        # 행마다 열 너비를 다시 계산하지 않도록 채우는 동안 고정한다.
        header = table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        for r, cells in enumerate(rows):
            for c, value in enumerate(cells):
                table.setItem(r, c, QTableWidgetItem(str(value)))
        table.resizeColumnsToContents()

    # ---- 동작 ---------------------------------------------------------
    def _on_layer_changed(self, layer):
        self.id_combo.setLayer(layer)
        self.run_button.setEnabled(layer is not None)
        if layer is None:
            return
        keys = set(layer.primaryKeyAttributes())
        guess = ""
        for i, field in enumerate(layer.fields()):
            if i not in keys and field.name().lower().endswith("id"):
                guess = field.name()
                break
        self.id_combo.setField(guess)

    def run_diagnosis(self):
        layer = self.layer_combo.currentLayer()
        if layer is None:
            return
        self.clear_highlight()
        self.run_button.setEnabled(False)
        self.save_button.setEnabled(False)
        self.progress.setValue(0)
        self.progress.setVisible(True)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)

        def on_progress(value):
            self.progress.setValue(value)
            QApplication.processEvents()

        try:
            # processEvents 중에 레이어가 바뀌지 않도록 입력을 잠근다.
            self.layer_combo.setEnabled(False)
            self.id_combo.setEnabled(False)
            result = checker.diagnose(layer, self.id_combo.currentField(), on_progress)
        finally:
            QApplication.restoreOverrideCursor()
            self.progress.setVisible(False)
            self.layer_combo.setEnabled(True)
            self.id_combo.setEnabled(True)
            self.run_button.setEnabled(True)
        self.show_result(result)

    def show_result(self, result):
        self.result = result
        count = "오류 %d건" % len(result.issues)
        if result.score is None:
            self._set_score("–", "점수 계산 안 함 · " + count)
        else:
            self._set_score("%g" % result.score, "/ 100점 · " + count)
        self.info_label.setText("\n".join([result.layer_name] + result.notes))
        self._fill(self.summary_table, [report.check_cells(c) for c in result.checks])
        self._fill(self.issue_table, [report.issue_cells(i) for i in result.issues])
        dim = QColor(128, 128, 128, 140)
        for row, check in enumerate(result.checks):
            if report.is_clear(check):
                for column in range(self.summary_table.columnCount()):
                    self.summary_table.item(row, column).setForeground(dim)
        self.save_button.setEnabled(True)
        self.hint_label.setText(_HINT)

    def _jump_to_check(self, row):
        if self.result is None:
            return
        key = self.result.checks[row].key
        for n, issue in enumerate(self.result.issues):
            if issue.check == key:
                self.issue_table.selectRow(n)
                self.issue_table.scrollToItem(
                    self.issue_table.item(n, 0),
                    QAbstractItemView.ScrollHint.PositionAtTop,
                )
                self.show_issue(n)
                return

    def show_issue(self, row):
        self.clear_highlight()
        if self.result is None or not 0 <= row < len(self.result.issues):
            return
        issue = self.result.issues[row]
        layer = QgsProject.instance().mapLayer(self.result.layer_id)
        if layer is None:
            self.hint_label.setText("진단한 레이어가 프로젝트에서 제거되었습니다.")
            return
        if issue.geometry is None:
            self.hint_label.setText(
                "이 항목은 지도에 표시할 위치가 없습니다 (%s)." % issue.detail)
            return

        canvas = self.iface.mapCanvas()
        settings = canvas.mapSettings()
        geometry = QgsGeometry(issue.geometry)
        band = QgsRubberBand(canvas, geometry.type())
        band.setColor(QColor(255, 0, 0, 230))
        band.setFillColor(QColor(255, 0, 0, 70))
        band.setWidth(3)
        band.setToGeometry(geometry, layer)
        self.bands.append(band)

        extent = settings.layerExtentToOutputExtent(layer, geometry.boundingBox())
        center = extent.center()
        # 아주 작은 도형도 보이도록 최소 범위를 둔다(지도 단위가 도이면 약 20m).
        geographic = settings.destinationCrs().isGeographic()
        minimum = 0.0002 if geographic else 20.0
        width = max(extent.width() * 2.5, minimum)
        height = max(extent.height() * 2.5, minimum)
        canvas.setExtent(QgsRectangle(
            center.x() - width / 2, center.y() - height / 2,
            center.x() + width / 2, center.y() + height / 2,
        ))

        # 확대해도 점처럼 보이는 도형을 위해 중심에 표식을 함께 그린다.
        marker = QgsRubberBand(canvas, Qgis.GeometryType.Point)
        marker.setColor(QColor(255, 0, 0, 230))
        marker.setFillColor(QColor(255, 0, 0, 0))
        marker.setIcon(QgsRubberBand.IconType.ICON_CIRCLE)
        marker.setIconSize(18)
        marker.setWidth(2)
        marker.addPoint(center)
        self.bands.append(marker)
        canvas.refresh()
        self.hint_label.setText("%s: %s" % (checker.CHECK_NAMES[issue.check], issue.detail))

    def clear_highlight(self):
        for band in self.bands:
            self.iface.mapCanvas().scene().removeItem(band)
        self.bands = []

    def save_report(self):
        if self.result is None:
            return
        safe = re.sub(r'[\\/:*?"<>|]+', "_", self.result.layer_name)
        folder = QgsProject.instance().homePath() or os.path.expanduser("~")
        path, _ = QFileDialog.getSaveFileName(
            self, "보고서 저장",
            os.path.join(folder, "진단보고서_%s.html" % safe),
            "HTML 파일 (*.html)",
        )
        if not path:
            return
        # 원본 데이터 파일을 덮어쓰지 않도록 확장자를 항상 .html 로 맞춘다.
        if not path.lower().endswith((".html", ".htm")):
            path += ".html"
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(report.build_html(self.result))
        except OSError as error:
            self.iface.messageBar().pushMessage(
                "진단기", "보고서를 저장하지 못했습니다: %s" % error,
                level=Qgis.MessageLevel.Critical)
            return
        self.iface.messageBar().pushMessage(
            "진단기", "보고서를 저장했습니다: %s" % path,
            level=Qgis.MessageLevel.Success)

    def closeEvent(self, event):
        self.clear_highlight()
        super().closeEvent(event)
