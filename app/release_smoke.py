"""Isolated integration probe executed by the actual frozen Windows binary.

This is NOT a normal user command. The required profile guard prevents accidental
use of the customer's database. All records, PDFs and images are synthetic.
"""
from __future__ import annotations

import os
import re
import tempfile
import traceback
import zipfile
from pathlib import Path
from unittest.mock import patch

from app.app_icon import load_application_icon
from app.version import APP_VERSION
from app.core.service import CalculationService
from app.data import database as db
from app.qa_profile import validate_qa_profile, validate_qa_result_path


def _verify_pdf_images(pdf: bytes, *, signed: bool) -> None:
    if not pdf.startswith(b"%PDF-") or len(pdf) < 1000:
        raise AssertionError("Не создан корректный PDF.")
    # ReportLab writes image XObject dictionaries in clear text. The two
    # synthetic RGB fixtures have different dimensions and no transparency mask.
    images = []
    for image in re.finditer(rb"<<([^<>]*/Subtype\s*/Image\b[^<>]*)>>", pdf):
        size = tuple(int(re.search(rb"/" + key + rb"\s+(\d+)", image[1])[1])
                     for key in (b"Width", b"Height"))
        images.append(size)
    expected = [(12, 12)]
    if signed:
        expected.append((16, 8))
    if sorted(images) != sorted(expected):
        raise AssertionError(f"Неверные изображения PDF: {images}, ожидались {expected}.")


def _probe() -> str:
    # The caller MUST redirect the default database location to a dedicated
    # absolute test profile. Never open or overwrite a normal user profile.
    root = validate_qa_profile()
    expected = root / "ElectricityReports" / "app.db"

    from PySide6.QtCore import QDate, QSettings
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox, QPushButton
    from app.ui.common import appearance_settings, import_image, read_appearance
    from app.ui.forms import BulkExportDialog, ExportDialog
    from app.ui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    app.setApplicationName("контакт")
    app.setApplicationVersion(APP_VERSION)
    app.setWindowIcon(load_application_icon())
    if app.windowIcon().pixmap(32, 32).isNull():
        raise AssertionError("Иконка Qt не отображается в тестовом EXE.")
    first_launch = not expected.exists()
    # This must be INI in the isolated test profile, never Qt's HKCU registry.
    preferences = appearance_settings()
    if Path(preferences.fileName()).resolve() != root / "qa-appearance.ini":
        raise AssertionError("Qt appearance settings escaped the synthetic profile.")
    if first_launch:
        if read_appearance() != (100, 400):
            raise AssertionError("Тестовый профиль не содержит исходных настроек.")
        preferences.setValue("font_size_percent", 125)
        preferences.setValue("font_weight_value", 700)
        preferences.sync()
        if preferences.status() != QSettings.Status.NoError:
            raise AssertionError("Не удалось записать изолированные настройки Qt.")
    elif read_appearance() != (125, 700):
        raise AssertionError("Настройки шрифта не пережили обновление каталога программы.")

    database = db.Database()
    database.initialize()

    with database.connection() as connection:
        tenants = db.list_tenants(connection, include_archived=True)
    if first_launch and tenants:
        raise AssertionError("В первой пустой базе обнаружены арендаторы.")
    if not first_launch and len(tenants) != 1:
        raise AssertionError("После замены папки программы данные арендатора потеряны.")

    service = CalculationService(database)
    if first_launch:
        with database.transaction() as connection:
            db.update_settings(connection, performer_name="ИП Синтетический")
        service.set_tariff(2026, 10, "11.0704")
        tenant = service.create_tenant(name="ООО Вымышленный арендатор")
        calculation = service.create_calculation(
            tenant["id"], 2026, 10, start_reading="100.125", end_reading="109.625"
        )
        with tempfile.TemporaryDirectory(prefix="kontakt-image-") as temp:
            paths = {}
            for kind, width, height, color in (
                    ("signature", 16, 8, 0xFF000099), ("stamp", 12, 12, 0xFFFF0000)):
                image_path = Path(temp) / f"{kind}.png"
                image = QImage(width, height, QImage.Format.Format_RGB32)
                image.fill(color)
                if not image.save(str(image_path)):
                    raise AssertionError("Qt не смог записать синтетическое PNG.")
                stored = import_image(str(image_path), kind, database=database)
                if stored.parent != expected.parent / "images" or not stored.is_file():
                    raise AssertionError("Изображение сохранено не рядом с пользовательской БД.")
                paths[f"{kind}_path"] = str(stored)
            service.update_settings(**paths)
    else:
        tenant = tenants[0]
        with database.connection() as connection:
            calculations = db.list_calculations(connection, tenant_id=tenant["id"])
            settings = db.get_settings(connection)
        if len(calculations) != 1:
            raise AssertionError("После обновления не найден сохранённый расчёт.")
        if settings["performer_name"] != "ИП Синтетический":
            raise AssertionError("Настройки исполнителя не сохранились.")
        for key in ("signature_path", "stamp_path"):
            image = Path(settings[key] or "")
            if not image.is_file() or image.parent != expected.parent / "images":
                raise AssertionError(f"После обновления не найдено изображение {key}.")
        calculation = calculations[0]

    def export_from_dialog(dialog, button_label, paths):
        dialog.show()
        app.processEvents()
        if not dialog.isVisible():
            raise AssertionError("Диалог выгрузки не открылся.")
        button = next(button for button in dialog.findChildren(QPushButton)
                      if button.text() == button_label)
        with patch.object(QFileDialog, "getSaveFileName",
                          side_effect=[(str(path), "") for path in paths]) as picker, \
             patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No), \
             patch.object(QMessageBox, "information"), \
             patch.object(QMessageBox, "warning") as warning, \
             patch.object(QMessageBox, "critical") as critical:
            button.click()
            if dialog.result() != QDialog.DialogCode.Accepted:
                raise AssertionError(f"Выгрузка не завершена: {warning.call_args or critical.call_args}.")
            if picker.call_count != len(paths):
                raise AssertionError("Неверное количество диалогов сохранения.")

    window = MainWindow(database)
    try:
        window.show()
        app.processEvents()
        if not window.isVisible():
            raise AssertionError("Нативное главное окно не открылось.")

        with tempfile.TemporaryDirectory(prefix="kontakt-pdfs-") as temp:
            output = Path(temp)
            act, invoice, target = output / "act.pdf", output / "invoice.pdf", output / "synthetic.zip"
            individual = ExportDialog(service, database, calculation["id"], window)
            for _, _, document_date in individual.options.values():
                document_date.setDate(QDate(2026, 11, 2))
            individual.signature_checks["act"].click()
            export_from_dialog(individual, "Выбрать файлы и выгрузить", (act, invoice))
            _verify_pdf_images(act.read_bytes(), signed=False)
            _verify_pdf_images(invoice.read_bytes(), signed=True)

            bulk = BulkExportDialog(service, 2026, 10, window)
            bulk.signature_checks["invoice"].click()
            export_from_dialog(bulk, "Выбрать ZIP и выгрузить", (target,))
            with zipfile.ZipFile(target) as archive:
                if archive.testzip() is not None or len(archive.namelist()) != 2:
                    raise AssertionError("Повреждён ZIP или неверное число документов.")
                kinds = {Path(entry).name.split("_", 1)[0]: entry for entry in archive.namelist()}
                if set(kinds) != {"Акт", "Счет"}:
                    raise AssertionError("В ZIP нет акта и счёта.")
                _verify_pdf_images(archive.read(kinds["Акт"]), signed=True)
                _verify_pdf_images(archive.read(kinds["Счет"]), signed=False)
    finally:
        window.close()
        app.processEvents()

    # A fresh Database object must see the same durable records.
    reopened = db.Database()
    reopened.initialize()
    with reopened.connection() as connection:
        if len(db.list_tenants(connection)) != 1:
            raise AssertionError("Записи не сохранились после повторного открытия SQLite.")
        if len(db.list_documents(connection, calculation_id=calculation["id"])) != 2:
            raise AssertionError("Не сохранились метаданные акта и счёта.")

    return "fresh" if first_launch else "existing"


def run_release_smoke() -> int:
    """Write a machine-readable result because a windowed EXE has no console."""
    if os.environ.get("KONTAKT_RELEASE_SMOKE") != "1":
        return 2
    result_path = os.environ.get("KONTAKT_SMOKE_RESULT")
    if not result_path:
        return 2
    try:
        # Do this BEFORE _probe() and before either success/error report.
        root = validate_qa_profile()
        safe_path = validate_qa_result_path(result_path, root)
    except Exception:
        # A missing/invalid marker must NEVER redirect diagnostics elsewhere.
        return 2

    try:
        phase = _probe()
    except Exception:
        report = "FAIL\n" + traceback.format_exc()
        exit_code = 1
    else:
        report = "PASS " + phase + "\n"
        exit_code = 0

    try:
        # Exclusive creation: never truncate an existing file, even under races.
        with safe_path.open("x", encoding="utf-8") as output:
            output.write(report)
    except OSError:
        return 1
    return exit_code
