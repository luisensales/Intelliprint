"""
hotfolder_engine.py – Procesamiento por Lote y Carpeta Caliente de Producción (Batch Prepress & Hot-Folder Engine).

Módulos incluidos:
  1. HotFolderService:
     - Demonio en segundo plano que vigila hotfolder/in/.
     - Detección de estabilidad de escritura (evita procesar archivos incompletos durante copia/FTP).
     - Preflight automático y cadena acumulativa de auto-corrección (100% K, sangrado, líneas finas, TAC, etc.).
     - Generación automática de Certificado Técnico y de Informe Pedagógico para el Cliente.
     - Enrutamiento inteligente a hotfolder/out_aprobados/ o hotfolder/out_rechazados/.
     - Historial y telemetría de eventos en tiempo real.
  2. BatchQueueManager:
     - Subida masiva de múltiples PDFs (Multi-PDF Drop).
     - Preflight en un proceso independiente con memoria y concurrencia acotadas.
     - Auto-corrección masiva de todo el lote en 1 clic.
     - Empaquetado y descarga consolidada en ZIP organizado (PDFs corregidos + certificados + informes).
"""

from __future__ import annotations

import io
import hashlib
from document_identity import update_pdf_identity
from analysis_history import capture_original_analysis, ensure_original_analysis
from pdf_utils import atomic_output, copy_pdf
import json
import logging
import os
import shutil
import threading
import time
import uuid
import zipfile
from pdf_workers import run_pdf_task, preflight_in_worker, hotfolder_in_worker, profile_paths
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
from upload_security import validate_pdf_filename, discard_failed_upload

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).parent
_PERSISTENT_DATA_DIR = os.environ.get("INTELLIPRINT_DATA_DIR") or os.environ.get("RENDER_DISK_PATH")
DATA_DIR = Path(_PERSISTENT_DATA_DIR) if _PERSISTENT_DATA_DIR else BASE_DIR
UPLOAD_DIR = DATA_DIR / "uploads"
JOBS_DIR = DATA_DIR / "jobs"
HOTFOLDER_DIR = DATA_DIR / "hotfolder"

IN_DIR = HOTFOLDER_DIR / "in"
PROCESSING_DIR = HOTFOLDER_DIR / "processing"
APPROVED_DIR = HOTFOLDER_DIR / "out_aprobados"
REJECTED_DIR = HOTFOLDER_DIR / "out_rechazados"
LOGS_FILE = HOTFOLDER_DIR / "hotfolder_events.json"

for d in (IN_DIR, PROCESSING_DIR, APPROVED_DIR, REJECTED_DIR):
    d.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Cadena de Auto-Corrección Completa (Reutilizable)
# ---------------------------------------------------------------------------

def _resolve_hotfolder_cmyk_icc(profile: Dict[str, Any], icc_dir: Path) -> Tuple[Path, str]:
    """Select the target CMYK ICC profile matching coated vs uncoated/newspaper press profiles."""
    hint = f"{profile.get('id', '')} {profile.get('name', '')} {profile.get('destination', '')}".lower()
    is_uncoated_or_news = (
        any(k in hint for k in ("uncoated", "prensa", "periódico", "periodico", "rotativa", "news"))
        or float(profile.get("max_tac") or 300) <= 260
    )
    candidates = (
        ["PSOuncoated_v3_FOGRA52.icc", "ISOcoated_v2_300_bas.icc", "ISOcoated_v2_eci.icc"]
        if is_uncoated_or_news
        else ["ISOcoated_v2_eci.icc", "ISOcoated_v2_300_bas.icc", "PSOcoated_v3.icc"]
    )
    for name in candidates:
        cand = icc_dir / name
        if cand.exists():
            return cand, name
    fallback = icc_dir / "ISOcoated_v2_300_bas.icc"
    return fallback, fallback.name


def apply_full_batch_fix(
    source_pdf: str | Path,
    output_pdf: str | Path,
    profile_id: str = "OFFSET_300",
    job_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Ejecuta la cadena acumulativa de correcciones estándar de prepress:
      1. White Overprint Killer + Rich Black Killer + Auto-Trapping 100% K
      2. Sobreimpresión de capas técnicas (barnices/troqueles)
      3. Engrosamiento de líneas finas (Hairlines -> 0.3 pt)
      4. Conversión de imágenes RGB a CMYK (ISO Coated v2)
      5. Limitación de Cobertura Total de Tinta (TAC <= 300%)
      6. Inyección de OutputIntent ICC
      7. Corrección de códigos de barras/QR a 100% K puro y reserva blanca
      8. Generación de sangre espejo si no tiene sangrado (Mirror Bleed)
    """
    source_pdf = Path(source_pdf)
    output_pdf = Path(output_pdf)
    safe_id = job_id or str(uuid.uuid4())[:8]

    # Importaciones dinámicas de los módulos del proyecto
    from overprint_fixer import (
        fix_white_overprint,
        fix_rich_black_small_text,
        apply_overprint_to_technical_inks,
        apply_overprint_to_dark_text,
    )
    from hairline_fixer import fix_hairlines
    from color_converter import convert_rgb_images_to_cmyk
    from tac_limiter import limit_pdf_tac
    from icc_manager import apply_icc_to_pdf, ICC_DIR
    from barcode_engine import fix_barcodes_in_pdf
    from mirror_bleed_generator import generate_mirror_bleed
    import pymupdf

    from profile_manager import get_profile_by_id
    profile = get_profile_by_id(profile_id)
    print_color = profile["color_family"] == "CMYK"

    current_in = source_pdf
    steps_applied: List[Dict[str, Any]] = []
    temp_files: List[Path] = []

    try:
        # 1. Trapping & Overprint
        t1_out = JOBS_DIR / f"{safe_id}_hf_t1.pdf"
        temp_files.append(t1_out)
        w_res = fix_white_overprint(str(current_in), str(t1_out))
        cur = t1_out if (w_res.get("success") and w_res.get("objects_fixed", 0) > 0) else current_in

        t2_out = JOBS_DIR / f"{safe_id}_hf_t2.pdf"
        temp_files.append(t2_out)
        rb_res = fix_rich_black_small_text(str(cur), str(t2_out))
        cur2 = t2_out if (rb_res.get("success") and rb_res.get("texts_fixed", 0) > 0) else cur

        t3_out = JOBS_DIR / f"{safe_id}_hf_t3.pdf"
        temp_files.append(t3_out)
        v_res = apply_overprint_to_technical_inks(str(cur2), str(t3_out))
        cur3 = t3_out if (v_res.get("success") and v_res.get("ops_fixed", 0) > 0) else cur2

        t4_out = JOBS_DIR / f"{safe_id}_hf_t4.pdf"
        temp_files.append(t4_out)
        trap_res = apply_overprint_to_dark_text(str(cur3), str(t4_out), dark_k_threshold=0.99)
        if trap_res.get("success") and t4_out.exists():
            current_in = t4_out
            steps_applied.append({"action": "trapping", "details": trap_res})

        # 2. Líneas Finas (Hairlines)
        hl_out = JOBS_DIR / f"{safe_id}_hf_hl.pdf"
        temp_files.append(hl_out)
        hl_res = fix_hairlines(str(current_in), str(hl_out), hairline_threshold=profile["min_hairline_pt"], target_width=max(0.3, profile["min_hairline_pt"]))
        if hl_res.get("success") and hl_res.get("lines_fixed", 0) > 0 and hl_out.exists():
            current_in = hl_out
            steps_applied.append({"action": "hairlines", "details": hl_res})

        # 3. Imágenes RGB a CMYK
        if print_color:
            cmyk_out = JOBS_DIR / f"{safe_id}_hf_cmyk.pdf"
            temp_files.append(cmyk_out)
            dst_icc, target_icc = _resolve_hotfolder_cmyk_icc(profile, ICC_DIR)
            cmyk_res = convert_rgb_images_to_cmyk(
                pdf_path=str(current_in),
                dst_icc_path=str(dst_icc),
                output_path=str(cmyk_out)
            )
            if cmyk_res.get("success") and cmyk_res.get("images_converted", 0) > 0 and cmyk_out.exists():
                current_in = cmyk_out
                steps_applied.append({"action": "cmyk_images", "details": cmyk_res})

            # 4. Limitación de TAC al máximo del perfil
            tac_out = JOBS_DIR / f"{safe_id}_hf_tac.pdf"
            temp_files.append(tac_out)
            tac_res = limit_pdf_tac(str(current_in), str(tac_out), max_tac_percent=profile["max_tac"])
            if tac_res.get("success") and tac_res.get("images_clamped", 0) > 0 and tac_out.exists():
                current_in = tac_out
                steps_applied.append({"action": "tac", "details": tac_res})

            # 5. OutputIntent ICC
            icc_out = JOBS_DIR / f"{safe_id}_hf_icc.pdf"
            temp_files.append(icc_out)
            shutil.copyfile(str(current_in), str(icc_out))
            applied_icc = apply_icc_to_pdf(icc_out, target_icc)
            if applied_icc and icc_out.exists():
                current_in = icc_out
                steps_applied.append({"action": "icc", "details": applied_icc})

        # 6. Códigos de Barras y QR a 100% K
        bc_out = JOBS_DIR / f"{safe_id}_hf_bc.pdf"
        temp_files.append(bc_out)
        bc_res = fix_barcodes_in_pdf(str(current_in), str(bc_out), force_pure_k=True, add_quiet_zone=True)
        if bc_res.get("status") == "success" and bc_res.get("codes_fixed", 0) > 0 and bc_out.exists():
            current_in = bc_out
            steps_applied.append({"action": "barcodes", "details": bc_res})

        # 7. Mirror Bleed si el documento no tiene sangrado
        has_bleed = False
        with pymupdf.open(str(current_in)) as doc:
            if len(doc) > 0:
                p0 = doc[0]
                try:
                    tb = p0.trimbox
                    bb = p0.bleedbox
                    if tb and bb and (bb.width - tb.width > 3 or bb.height - tb.height > 3):
                        has_bleed = True
                except Exception:
                    pass

        if not has_bleed and profile["min_bleed_mm"] > 0:
            mb_out = JOBS_DIR / f"{safe_id}_hf_mb.pdf"
            temp_files.append(mb_out)
            mb_res = generate_mirror_bleed(str(current_in), str(mb_out), bleed_mm=profile["min_bleed_mm"])
            if mb_res.get("status") == "success" and mb_out.exists():
                current_in = mb_out
                steps_applied.append({"action": "mirror_bleed", "details": mb_res})

        # Copiar al archivo final
        copy_pdf(current_in, output_pdf)

        return {
            "status": "success",
            "output_pdf_path": str(output_pdf),
            "steps_count": len(steps_applied),
            "steps": steps_applied,
        }
    finally:
        for tf in temp_files:
            try:
                if tf.exists():
                    tf.unlink()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# SERVICIO DE CARPETA CALIENTE (HOT-FOLDER WATCHER)
# ---------------------------------------------------------------------------

class HotFolderService:
    def __init__(self):
        self._running = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self.profile_id = "OFFSET_300"
        self.auto_fix = True
        self.generate_reports = True
        self.poll_interval = 3.0  # segundos
        self.events_log: List[Dict[str, Any]] = self._load_persisted_events()

    def _load_persisted_events(self) -> List[Dict[str, Any]]:
        if LOGS_FILE.exists():
            try:
                with open(LOGS_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)[-100:]  # Últimos 100 eventos
            except Exception:
                pass
        return []

    def _save_event(self, event: Dict[str, Any]):
        with self._lock:
            self.events_log.insert(0, event)
            if len(self.events_log) > 100:
                self.events_log = self.events_log[:100]
            try:
                with atomic_output(LOGS_FILE) as tmp_log:
                    tmp_log.write_text(json.dumps(self.events_log, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            in_files = [f.name for f in IN_DIR.glob("*.pdf")]
            approved_files = [f.name for f in APPROVED_DIR.glob("*.pdf")]
            rejected_files = [f.name for f in REJECTED_DIR.glob("*.pdf")]

            return {
                "running": self._running,
                "profile_id": self.profile_id,
                "auto_fix": self.auto_fix,
                "generate_reports": self.generate_reports,
                "poll_interval_sec": self.poll_interval,
                "paths": {
                    "in": str(IN_DIR),
                    "processing": str(PROCESSING_DIR),
                    "out_approved": str(APPROVED_DIR),
                    "out_rejected": str(REJECTED_DIR),
                },
                "queue_counts": {
                    "in": len(in_files),
                    "approved": len(approved_files),
                    "rejected": len(rejected_files),
                },
                "in_files": in_files[:10],
                "recent_events": self.events_log[:20],
            }

    def start(self):
        with self._lock:
            if self._running:
                return
            self._running = True
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._worker_loop, daemon=True)
            self._thread.start()
            logger.info("[HotFolder] Servicio iniciado.")

    def stop(self):
        with self._lock:
            self._running = False
            self._stop_event.set()
            worker = self._thread
        if worker and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=2.0)
        logger.info("[HotFolder] Servicio detenido.")

    def _is_file_ready(self, file_path: Path) -> bool:
        """Comprueba que el archivo no esté aún siendo escrito por el cliente (FTP o copia)."""
        try:
            s1 = file_path.stat().st_size
            time.sleep(0.5)
            s2 = file_path.stat().st_size
            return s1 == s2 and s1 > 0
        except Exception:
            return False

    def process_file_sync(self, file_path: Path) -> Optional[Dict[str, Any]]:
        """Procesa un archivo PDF individual a través del ciclo completo de prepress."""
        file_path = Path(file_path)
        if not file_path.exists() or not file_path.name.lower().endswith('.pdf'):
            return None
        job_id = str(uuid.uuid4())[:8]
        paths = {name: str(globals()[name]) for name in (
            'UPLOAD_DIR', 'JOBS_DIR', 'IN_DIR', 'PROCESSING_DIR', 'APPROVED_DIR', 'REJECTED_DIR', 'LOGS_FILE')}
        options = {name: getattr(self, name) for name in ('profile_id', 'auto_fix', 'generate_reports')}
        try:
            event = run_pdf_task(hotfolder_in_worker, str(file_path), paths, options, profile_paths(), job_id)
            with self._lock:
                self.events_log = self._load_persisted_events()
            return event
        except Exception as exc:
            event = dict(job_id=job_id, filename=file_path.name,
                         timestamp=datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                         status='ERROR', message=str(exc))
            self._save_event(event)
            # Quarantine the unfinished input after a native worker crash.
            pending = PROCESSING_DIR / f'{job_id}_{file_path.name}'
            source = pending if pending.exists() else file_path
            if source.exists():
                shutil.move(str(source), str(REJECTED_DIR / f'ERROR_{job_id}_{file_path.name}'))
            return event

    def _process_file_in_worker(self, file_path: Path, job_id: str) -> Optional[Dict[str, Any]]:
        """Entire native PDF pipeline; called only by the spawned worker process."""
        if not file_path.exists() or not file_path.name.lower().endswith(".pdf"):
            return None

        from preflight_engine import IntelliPrintEngine
        from report_generator import generate_preflight_certificate_pdf
        from client_report_generator import generate_client_educational_report_pdf

        engine = IntelliPrintEngine()
        filename = file_path.name
        stem = file_path.stem

        # 1. Mover a processing
        proc_path = PROCESSING_DIR / f"{job_id}_{filename}"
        try:
            shutil.move(str(file_path), str(proc_path))
        except Exception as e:
            logger.error(f"[HotFolder] Error al mover a processing {filename}: {e}")
            return None

        timestamp_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        event: Dict[str, Any] = {
            "job_id": job_id,
            "filename": filename,
            "timestamp": timestamp_str,
            "status": "PROCESSING",
            "message": "Analizando...",
        }

        try:
            # 2. Preflight inicial
            report = engine.run_preflight(
                pdf_path=str(proc_path),
                profile_id=self.profile_id,
                icc_choice="preserve"
            )

            job_meta = {
                "job_id": job_id,
                "filename": filename,
                "pdf_path": str(proc_path),
                "profile_id": self.profile_id,
            }
            report["job_meta"] = job_meta
            update_pdf_identity(report, proc_path)
            capture_original_analysis(report)

            # Contar incidencias
            findings = report.get("findings", [])
            errors = [f for f in findings if f.get("severity") in ("ERROR", "CRITICAL")]
            warnings = [f for f in findings if f.get("severity") == "WARNING"]

            final_pdf_path = proc_path

            # 3. Auto-corrección si está habilitada
            if self.auto_fix and (len(errors) > 0 or len(warnings) > 0):
                fixed_out = PROCESSING_DIR / f"{job_id}_corregido_{filename}"
                fix_res = apply_full_batch_fix(proc_path, fixed_out, profile_id=self.profile_id, job_id=job_id)
                if fix_res.get("status") == "success" and fixed_out.exists():
                    final_pdf_path = fixed_out
                    # Re-preflight sobre el archivo corregido
                    report_fixed = engine.run_preflight(str(final_pdf_path), profile_id=self.profile_id)
                    report_fixed["job_meta"] = job_meta
                    if "original_analysis" in report:
                        report_fixed["original_analysis"] = report["original_analysis"]
                    report_fixed["job_meta"]["last_fixed_pdf_path"] = str(final_pdf_path)
                    report = report_fixed
                    findings = report.get("findings", [])
                    errors = [f for f in findings if f.get("severity") in ("ERROR", "CRITICAL")]
                    warnings = [f for f in findings if f.get("severity") == "WARNING"]

            # 4. Decisión Aprobado vs Rechazado
            is_approved = (len(errors) == 0)

            target_out_dir = APPROVED_DIR if is_approved else REJECTED_DIR
            dest_pdf_name = f"{stem}_CORREGIDO.pdf" if (self.auto_fix and is_approved) else filename
            dest_pdf_name = f"{job_id}_{dest_pdf_name}"
            dest_pdf = target_out_dir / dest_pdf_name

            shutil.copyfile(str(final_pdf_path), str(dest_pdf))
            report["job_meta"]["pdf_path"] = str(dest_pdf)
            if "last_fixed_pdf_path" in report["job_meta"]:
                report["job_meta"]["last_fixed_pdf_path"] = str(dest_pdf)
            update_pdf_identity(report, dest_pdf)
            job_json = JOBS_DIR / f"{job_id}.json"
            with atomic_output(job_json) as temporary:
                temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


            # 5. Generar Informes
            if self.generate_reports:
                cert_pdf = target_out_dir / f"{job_id}_{stem}_Certificado_Preflight.pdf"
                try:
                    generate_preflight_certificate_pdf(report, cert_pdf)
                except Exception as ce:
                    logger.warning(f"Error generando certificado en hot-folder: {ce}")

                edu_pdf = target_out_dir / f"{job_id}_{stem}_Informe_Cliente.pdf"
                try:
                    generate_client_educational_report_pdf(report, edu_pdf)
                except Exception as ee:
                    logger.warning(f"Error generando informe cliente en hot-folder: {ee}")

            # Limpiar de processing
            try:
                proc_path.unlink(missing_ok=True)
                if final_pdf_path != proc_path:
                    final_pdf_path.unlink(missing_ok=True)
            except Exception:
                pass

            event["status"] = "APPROVED" if is_approved else "REJECTED"
            event["errors_count"] = len(errors)
            event["warnings_count"] = len(warnings)
            event["message"] = (
                f"{'✓ Aprobado y corregido' if is_approved else '✗ Rechazado por errores técnicos'} "
                f"({len(errors)} err, {len(warnings)} adv)"
            )
            event["destination"] = str(target_out_dir.name)
            event["output_pdf"] = dest_pdf_name

            self._save_event(event)
            return event

        except Exception as e:
            logger.error(f"[HotFolder] Excepción procesando {filename}: {e}", exc_info=True)
            event["status"] = "ERROR"
            event["message"] = f"Error crítico: {e}"
            self._save_event(event)
            # Mover a rejected para no atascar
            try:
                dest_err = REJECTED_DIR / f"ERROR_{filename}"
                shutil.move(str(proc_path), str(dest_err))
            except Exception:
                pass
            return event

    def _worker_loop(self):
        """Bucle en segundo plano que vigila IN_DIR periódicamente."""
        while self._running:
            try:
                pdf_candidates = sorted(list(IN_DIR.glob("*.pdf")), key=lambda p: p.stat().st_mtime)
                for pdf_file in pdf_candidates:
                    if not self._running:
                        break
                    if self._is_file_ready(pdf_file):
                        self.process_file_sync(pdf_file)
            except Exception as e:
                logger.error(f"[HotFolder] Error en bucle: {e}")

            self._stop_event.wait(self.poll_interval)


# Instancia única del servicio
hotfolder_service = HotFolderService()


# ---------------------------------------------------------------------------
# GESTOR DE COLA DE TRABAJO Y PROCESAMIENTO MASIVO (BATCH QUEUE MANAGER)
# ---------------------------------------------------------------------------

def process_batch_upload(
    files: List[Tuple[str, bytes]],
    profile_id: str = "OFFSET_300",
    icc_option: str = "preserve",
    selected_icc: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Recibe una lista de archivos (nombre, bytes), los analiza en un proceso aislado
    de Preflight y devuelve la lista de resultados para poblar la tabla de la cola.
    """
    files = [(validate_pdf_filename(name), content) for name, content in files]
    results: List[Dict[str, Any]] = []

    def _process_one(item: Tuple[str, bytes]) -> Dict[str, Any]:
        fname, fbytes = item
        job_id = str(uuid.uuid4())[:8]
        job_folder = UPLOAD_DIR / job_id
        job_folder.mkdir(parents=True, exist_ok=True)
        file_path = job_folder / "source.pdf"

        with open(file_path, "wb") as f:
            f.write(fbytes)

        file_size_mb = round(len(fbytes) / (1024 * 1024), 2)
        try:
            report = run_pdf_task(preflight_in_worker, str(file_path), profile_id,
                                  icc_option, selected_icc, profile_paths())
            report["job_meta"] = {
                "job_id": job_id,
                "filename": fname,
                "file_size_mb": file_size_mb,
                "profile_id": profile_id,
                "icc_option": icc_option,
                "selected_icc": selected_icc,
                "pdf_path": str(file_path),
                "sha256": hashlib.sha256(fbytes).hexdigest(),
            }
            update_pdf_identity(report, file_path, original_sha256=report["job_meta"]["sha256"])
            capture_original_analysis(report)

            job_json = JOBS_DIR / f"{job_id}.json"
            with atomic_output(job_json) as temporary:
                temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

            findings = report.get("findings", [])
            errors = [f for f in findings if f.get("severity") in ("ERROR", "CRITICAL")]
            warnings = [f for f in findings if f.get("severity") == "WARNING"]
            status = "APPROVED" if len(errors) == 0 else "REJECTED"

            return {
                "job_id": job_id,
                "filename": fname,
                "file_size_mb": file_size_mb,
                "status": status,
                "total_findings": len(findings),
                "errors_count": len(errors),
                "warnings_count": len(warnings),
                "pages_count": report.get("job_summary", {}).get("pages", 1),
                "summary": report.get("triple_result", {}).get("technical", {}).get("description", "Analizado"),
                "pdf_path": str(file_path),
            }
        except Exception as e:
            discard_failed_upload(job_folder, UPLOAD_DIR)
            return {
                "job_id": job_id,
                "filename": fname,
                "file_size_mb": file_size_mb,
                "status": "ERROR",
                "total_findings": 0,
                "errors_count": 1,
                "warnings_count": 0,
                "pages_count": 0,
                "summary": f"Fallo al procesar: {e}",
                "pdf_path": str(file_path),
            }

    # Keep original order and never run MuPDF from concurrent parent threads.
    for item in files:
        results.append(_process_one(item))

    return results


def batch_fix_jobs(job_ids):
    from preflight_engine import IntelliPrintEngine
    from report_generator import generate_preflight_certificate_pdf
    results = []
    engine = IntelliPrintEngine()
    for jid in job_ids:
        safe_id = Path(jid).name
        job_json = JOBS_DIR / f"{safe_id}.json"
        try:
            job_data = json.loads(job_json.read_text(encoding="utf-8"))
            meta = job_data["job_meta"]
            if meta.get("exam_mode") or meta.get("strict_exam_mode"):
                raise ValueError("Modo Examen activo: Taller en 1 Clic deshabilitado para este trabajo.")
            job_data.pop("production_validation", None)
            source = meta.get("last_fixed_pdf_path") or meta.get("pdf_path")
            if not source or not Path(source).is_file():
                raise ValueError("PDF no encontrado.")
            ensure_original_analysis(job_data, engine.run_preflight,
                                     (UPLOAD_DIR, APPROVED_DIR, REJECTED_DIR, PROCESSING_DIR))
            output = JOBS_DIR / f"{safe_id}_batch_fixed.pdf"
            fix = apply_full_batch_fix(source, output, profile_id=meta.get("profile_id", "OFFSET_300"), job_id=safe_id)
            if fix.get("status") != "success":
                raise ValueError("No se pudo completar la correccion.")
            verified = engine.run_preflight(str(output), profile_id=meta.get("profile_id", "OFFSET_300"))
            job_data["job_summary"] = verified["job_summary"]
            job_data["findings"] = verified["findings"]
            job_data["triple_result"]["technical"] = verified["triple_result"]["technical"]
            job_data["triple_result"]["release"] = verified["triple_result"]["release"]
            meta.update(last_fixed_pdf_path=str(output), batch_fixed_pdf_path=str(output))
            update_pdf_identity(job_data, output)
            with atomic_output(JOBS_DIR / f"{safe_id}_ficha_tecnica.pdf") as temporary:
                generate_preflight_certificate_pdf(job_data, temporary)
            with atomic_output(job_json) as temporary:
                temporary.write_text(json.dumps(job_data, ensure_ascii=False, indent=2), encoding="utf-8")
            technical = verified["triple_result"]["technical"]
            results.append({"job_id": safe_id, "filename": meta.get("filename"), "status": "success",
                            "technical_status": technical["status"], "errors_count": technical["errors_count"],
                            "warnings_count": technical["warnings_count"], "steps_applied": fix.get("steps_count", 0),
                            "summary": technical["label"]})
        except Exception as exc:
            results.append({"job_id": safe_id, "status": "error", "errors_count": 1, "message": str(exc)})
    return results


def create_batch_zip(job_ids: List[str]) -> bytes:
    """Empaqueta los PDFs corregidos, certificados e informes de los trabajos en un archivo ZIP."""
    from report_generator import generate_preflight_certificate_pdf
    from client_report_generator import generate_client_educational_report_pdf

    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        manifest = []

        for jid in job_ids:
            safe_id = Path(jid).name
            job_json = JOBS_DIR / f"{safe_id}.json"
            if not job_json.exists():
                continue

            with open(job_json, "r", encoding="utf-8") as f:
                job_data = json.load(f)

            job_meta = job_data.get("job_meta", {})
            orig_name = job_meta.get("filename", f"documento_{safe_id}.pdf")
            stem = Path(orig_name).stem

            # PDF final corregido o original
            best_pdf = (
                job_meta.get("last_fixed_pdf_path")
                or job_meta.get("batch_fixed_pdf_path")
                or job_meta.get("pdf_path")
            )

            if best_pdf and Path(best_pdf).exists():
                zf.write(best_pdf, arcname=f"PDFs_Listos_Impresion/{safe_id}_{stem}_CORREGIDO.pdf")

            # Certificado técnico PDF
            cert_temp = JOBS_DIR / f"{safe_id}_temp_cert.pdf"
            try:
                generate_preflight_certificate_pdf(job_data, cert_temp)
                if cert_temp.exists():
                    zf.write(cert_temp, arcname=f"Certificados_Tecnicos/{safe_id}_{stem}_Certificado.pdf")
                    cert_temp.unlink(missing_ok=True)
            except Exception:
                pass

            # Informe pedagógico cliente PDF
            edu_temp = JOBS_DIR / f"{safe_id}_temp_edu.pdf"
            try:
                generate_client_educational_report_pdf(job_data, edu_temp)
                if edu_temp.exists():
                    zf.write(edu_temp, arcname=f"Informes_Pedagogicos_Cliente/{safe_id}_{stem}_Informe_Cliente.pdf")
                    edu_temp.unlink(missing_ok=True)
            except Exception:
                pass

            manifest.append({
                "job_id": safe_id,
                "archivo": orig_name,
                "resultado": job_data.get("triple_result", {}).get("technical", {}).get("status", "ANALIZADO"),
            })

        # Manifest JSON de trazabilidad
        manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
        zf.writestr("Manifiesto_Lote_IntelliPrint.json", manifest_bytes)

    zip_buffer.seek(0)
    return zip_buffer.getvalue()
