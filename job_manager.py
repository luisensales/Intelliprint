"""Job conservation, persistence, expiration, recovery, search, filtering and production package bundling.

Ensures reliable 24-hour retention across restarts, transparent expiration tracking,
fast multi-field job searching and filtering, instant job recovery, and full production package export.
"""

from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Dict, List, Optional, Tuple
import zipfile

from client_report_generator import generate_client_educational_report_pdf
from db_store import list_cloud_job_snapshots
from report_generator import generate_preflight_certificate_pdf
from security_limits import contained_job_path, validate_job_id
from version_history import public_history, version_path


JOB_TTL_HOURS = 24


class JobManagerError(ValueError):
    pass


def format_remaining_time(seconds: int) -> str:
    """Formatea los segundos restantes en un texto legible en español."""
    if seconds <= 0:
        return "Vencido"
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    if hours >= 24:
        days = hours // 24
        rem_h = hours % 24
        return f"{days} d {rem_h} h" if rem_h > 0 else f"{days} d"
    if hours > 0:
        return f"{hours} h {minutes} min" if minutes > 0 else f"{hours} h"
    return f"{minutes} min" if minutes > 0 else "< 1 min"


def calculate_job_expiration(
    job_data: Dict[str, Any],
    manifest_path: Optional[Path] = None,
    ttl_hours: int = JOB_TTL_HOURS,
) -> Dict[str, Any]:
    """Calcula la caducidad y tiempo restante de un trabajo basándose en su última actividad."""
    meta = job_data.get("job_meta") or {}
    now = time.time()

    # Determinar la marca temporal más reciente (mtime o timestamps registrados)
    timestamps = []
    if manifest_path and manifest_path.exists():
        try:
            timestamps.append(manifest_path.stat().st_mtime)
        except OSError:
            pass

    for key in ("timestamp", "created_at", "updated_at", "registered_at"):
        val = meta.get(key)
        if isinstance(val, (int, float)):
            timestamps.append(float(val))
        elif isinstance(val, str):
            try:
                dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
                timestamps.append(dt.timestamp())
            except (ValueError, TypeError):
                pass

    last_active = max(timestamps) if timestamps else now
    ttl_seconds = ttl_hours * 3600
    expires_at_timestamp = last_active + ttl_seconds
    remaining_seconds = max(0, int(expires_at_timestamp - now))

    expires_dt = datetime.fromtimestamp(expires_at_timestamp, tz=timezone.utc)
    created_val = meta.get("timestamp") or meta.get("created_at") or last_active
    if isinstance(created_val, (int, float)):
        created_dt = datetime.fromtimestamp(created_val, tz=timezone.utc).isoformat()
    else:
        created_dt = str(created_val)

    is_expiring_soon = 0 < remaining_seconds <= (2 * 3600)  # Menos de 2 horas
    is_expired = remaining_seconds == 0

    return {
        "ttl_hours": ttl_hours,
        "created_at": created_dt,
        "last_activity_timestamp": last_active,
        "expires_at_timestamp": expires_at_timestamp,
        "expires_at_iso": expires_dt.isoformat(),
        "remaining_seconds": remaining_seconds,
        "remaining_human": format_remaining_time(remaining_seconds),
        "is_expiring_soon": is_expiring_soon,
        "is_expired": is_expired,
        "persistent_storage": True,
    }


def list_managed_jobs(
    jobs_dir: Path,
    query: Optional[str] = None,
    status_filter: Optional[str] = None,
    limit: int = 50,
    ttl_hours: int = JOB_TTL_HOURS,
    owner_username: Optional[str] = None,
    cloud_snapshots: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Lista los trabajos almacenados (locales + nube 24h) con búsqueda y filtros multifunción."""
    jobs_root = Path(jobs_dir).resolve()
    q = (query or "").strip().lower()
    sf = (status_filter or "all").strip().lower()
    owner_filter = (owner_username or "").strip().lower()

    entries_by_id: Dict[str, Dict[str, Any]] = {}

    if jobs_root.exists() and jobs_root.is_dir():
        try:
            manifest_files = [p for p in jobs_root.iterdir() if p.suffix == ".json" and p.is_file()]
        except OSError:
            manifest_files = []
        for manifest in manifest_files:
            try:
                job_id = validate_job_id(manifest.stem)
                with open(manifest, "r", encoding="utf-8") as f:
                    job_data = json.load(f)
                entries_by_id[job_id] = {
                    "job_data": job_data,
                    "manifest_path": manifest,
                    "storage_source": "local",
                }
            except Exception:
                continue

    snapshots = cloud_snapshots if cloud_snapshots is not None else list_cloud_job_snapshots(jobs_root, limit=max(limit, 100))
    for snap in snapshots or []:
        raw_id = snap.get("job_id")
        if not raw_id:
            continue
        try:
            job_id = validate_job_id(str(raw_id))
        except ValueError:
            continue
        if job_id in entries_by_id:
            continue
        job_data = snap.get("job_data")
        if not isinstance(job_data, dict):
            continue
        snap_updated = snap.get("updated_at")
        if snap_updated is not None:
            meta_copy = dict(job_data.get("job_meta") or {})
            if not any(meta_copy.get(k) for k in ("timestamp", "created_at", "updated_at", "registered_at")):
                meta_copy["updated_at"] = snap_updated
                job_data = {**job_data, "job_meta": meta_copy}
        entries_by_id[job_id] = {
            "job_data": job_data,
            "manifest_path": None,
            "storage_source": "cloud",
        }

    try:
        from auth_manager import list_latest_client_approvals_map
        approvals_map = list_latest_client_approvals_map()
    except Exception:
        approvals_map = {}

    results = []
    for job_id, entry in entries_by_id.items():
        job_data = entry["job_data"]
        manifest = entry["manifest_path"]
        storage_source = entry["storage_source"]

        meta = job_data.get("job_meta") or {}
        summary = job_data.get("job_summary") or {}
        tr = job_data.get("triple_result") or {}
        rel = tr.get("release") or {}
        tech = tr.get("technical") or {}

        filename = meta.get("filename") or "documento.pdf"
        profile_name = (
            meta.get("profile_name")
            or summary.get("profile_name")
            or (job_data.get("perfil_seleccionado") or {}).get("nombre")
            or meta.get("profile_id")
            or "Estándar"
        )
        profile_id = meta.get("profile_id") or summary.get("profile_id") or (job_data.get("perfil_seleccionado") or {}).get("id") or ""
        release_status = rel.get("status") or "PENDING"
        uploaded_by = str(meta.get("uploaded_by") or "").strip()
        uploaded_by_name = str(meta.get("uploaded_by_name") or uploaded_by).strip()
        operator = str(rel.get("operator") or rel.get("operator_name") or uploaded_by_name or "").strip()
        is_approved = release_status == "AUTHORIZED"

        tech_summary = tech.get("summary") or {}
        errors_count = tech.get("errors_count") if tech.get("errors_count") is not None else tech_summary.get("errors", 0)
        warnings_count = tech.get("warnings_count") if tech.get("warnings_count") is not None else tech_summary.get("warnings", 0)

        page_count = summary.get("pages") or meta.get("page_count") or (job_data.get("paginas") or {}).get("total_paginas") or 1
        file_size_bytes = meta.get("file_size_bytes") or 0

        exp = calculate_job_expiration(job_data, manifest_path=manifest, ttl_hours=ttl_hours)

        # Omitir trabajos totalmente vencidos de la lista activa
        if exp["is_expired"]:
            continue

        # Filtro opcional por usuario propietario ("Solo mis trabajos")
        if owner_filter:
            candidates = {
                uploaded_by.lower(),
                uploaded_by_name.lower(),
                str(rel.get("operator") or "").strip().lower(),
                str(rel.get("operator_name") or "").strip().lower(),
            }
            candidates.discard("")
            if owner_filter not in candidates:
                continue

        # Filtro de texto (q): busca en job_id, filename, profile_name, operator, uploaded_by
        if q:
            searchable = f"{job_id} {filename} {profile_name} {profile_id} {operator} {uploaded_by} {uploaded_by_name}".lower()
            if q not in searchable:
                continue

        # Filtro de estado
        if sf in ("approved", "authorized"):
            if not is_approved:
                continue
        elif sf in ("rejected", "rechazado"):
            if release_status != "REJECTED":
                continue
        elif sf in ("pending", "pendiente"):
            if release_status not in ("PENDING", "PENDING_AUTHORIZATION"):
                continue
        elif sf in ("errors", "con_errores"):
            if errors_count == 0:
                continue

        history = job_data.get("version_history") or job_data.get("version_history_summary") or {}
        versions_count = len(history.get("versions", []))
        has_imposed_pdf = bool(meta.get("imposed_pdf_path"))
        has_ppf = bool(contained_job_path(jobs_root, f"{job_id}").exists() and list(contained_job_path(jobs_root, f"{job_id}").glob("*.ppf"))) if (jobs_root.exists() and (jobs_root / job_id).exists()) else False

        db_appr = approvals_map.get(job_id)
        rec_appr = job_data.get("client_approval_record") if isinstance(job_data.get("client_approval_record"), dict) else None
        pend_appr = job_data.get("client_approval") if isinstance(job_data.get("client_approval"), dict) else None
        eff_appr = db_appr or rec_appr or pend_appr
        client_approval_status = str(eff_appr.get("status") or "").upper() or None if eff_appr else None
        client_approval_client = (eff_appr.get("client_name") or None) if eff_appr else None
        client_approval_notes = str(eff_appr.get("notes") or "").strip()[:160] if eff_appr else ""
        client_approval_decided_at = eff_appr.get("decided_at") if eff_appr else None

        item = {
            "job_id": job_id,
            "filename": filename,
            "profile_name": profile_name,
            "profile_id": profile_id,
            "release_status": release_status,
            "is_approved": is_approved,
            "operator": operator,
            "uploaded_by": uploaded_by,
            "uploaded_by_name": uploaded_by_name,
            "storage_source": storage_source,
            "errors_count": errors_count,
            "warnings_count": warnings_count,
            "page_count": page_count,
            "file_size_bytes": file_size_bytes,
            "has_imposed_pdf": has_imposed_pdf,
            "has_ppf": has_ppf,
            "versions_count": versions_count,
            "client_approval_status": client_approval_status,
            "client_approval_client": client_approval_client,
            "client_approval_notes": client_approval_notes,
            "client_approval_decided_at": client_approval_decided_at,
            "expiration": exp,
            "last_activity_timestamp": exp["last_activity_timestamp"],
        }
        results.append(item)

    # Ordenar por actividad más reciente (descendente)
    results.sort(key=lambda x: x["last_activity_timestamp"], reverse=True)
    total_matches = len(results)
    sliced = results[:max(1, limit)]

    return {
        "total": total_matches,
        "limit": limit,
        "query": q,
        "status_filter": sf,
        "jobs": sliced,
    }


def get_job_data_for_recovery(
    job_id: str,
    jobs_dir: Path,
    ttl_hours: int = JOB_TTL_HOURS,
) -> Dict[str, Any]:
    """Carga y rehidrata completamente un trabajo para su recuperación en la interfaz."""
    safe_id = validate_job_id(job_id)
    jobs_root = Path(jobs_dir).resolve()
    manifest_path = contained_job_path(jobs_root, f"{safe_id}.json")

    if not manifest_path.exists():
        raise JobManagerError(f"El trabajo '{safe_id}' no existe o ha superado el tiempo de retención.")

    with open(manifest_path, "r", encoding="utf-8") as f:
        job_data = json.load(f)

    # Inyectar metadatos de caducidad calculados dinámicamente
    job_data["expiration_info"] = calculate_job_expiration(job_data, manifest_path=manifest_path, ttl_hours=ttl_hours)

    # Asegurar que el resumen de historial está actualizado
    try:
        job_data["version_history_summary"] = public_history(job_data, jobs_root)
    except Exception:
        pass

    return job_data


def build_production_package(
    job_id: str,
    jobs_dir: Path,
    upload_dir: Optional[Path] = None,
    engine: Optional[Any] = None,
) -> Tuple[bytes, str]:
    """
    Empaqueta el entregable completo de producción en un archivo .zip profesional.
    Incluye:
      01_Arte_Final_Impresion/: PDF final / aprobado
      02_Documentacion_Tecnica/: Ficha técnica preflight, Guía de cliente e Informe JSON
      03_Taller_e_Imposicion/: Pliego de imposición y tinteros CIP3 (si existen)
      04_Historial_de_Versiones/: Registro cronológico de versiones
      MANIFIESTO_PRODUCCION.txt: Resumen formal con firmas, hashes y parámetros de taller
    """
    safe_id = validate_job_id(job_id)
    jobs_root = Path(jobs_dir).resolve()
    manifest_path = contained_job_path(jobs_root, f"{safe_id}.json")

    if not manifest_path.exists():
        raise JobManagerError(f"No se encontró el trabajo '{safe_id}' para empaquetar.")

    with open(manifest_path, "r", encoding="utf-8") as f:
        job_data = json.load(f)

    meta = job_data.get("job_meta") or {}
    filename = meta.get("filename") or "documento.pdf"
    stem = Path(filename).stem
    exp = calculate_job_expiration(job_data, manifest_path=manifest_path)

    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        # 1. ARTE FINAL (PDF de Producción)
        # Buscar el PDF más reciente corregido o aprobado
        final_pdf_path = None
        for candidate_key in (
            "last_fixed_pdf_path",
            "cmyk_converted_pdf_path",
            "cmyk_pdf_path",
            "overprint_fixed_pdf_path",
            "pdf_path",
            "file_path",
        ):
            cand = meta.get(candidate_key)
            if cand and Path(cand).exists():
                final_pdf_path = Path(cand)
                break

        history = job_data.get("version_history") or {}
        approved_id = history.get("approved_version_id")
        if approved_id:
            try:
                approved_path = version_path(job_data, jobs_root, approved_id)
                if approved_path.exists():
                    zf.writestr(
                        f"01_Arte_Final_Impresion/IntelliPrint_{stem}_APROBADO.pdf",
                        approved_path.read_bytes(),
                    )
            except Exception:
                pass

        if final_pdf_path and final_pdf_path.exists():
            zf.writestr(
                f"01_Arte_Final_Impresion/IntelliPrint_{stem}_FINAL.pdf",
                final_pdf_path.read_bytes(),
            )

        # 2. DOCUMENTACIÓN TÉCNICA
        # Ficha técnica
        cert_path = jobs_root / f"{safe_id}_ficha_tecnica.pdf"
        if not cert_path.exists():
            try:
                generate_preflight_certificate_pdf(job_data, cert_path)
            except Exception:
                pass
        if cert_path.exists():
            zf.writestr("02_Documentacion_Tecnica/Ficha_Tecnica_Preflight.pdf", cert_path.read_bytes())

        # Guía para el cliente
        guide_path = jobs_root / f"{safe_id}_guia_cliente.pdf"
        if not guide_path.exists():
            try:
                generate_client_educational_report_pdf(
                    job_data, guide_path, pdf_path=str(final_pdf_path) if final_pdf_path else None
                )
            except Exception:
                pass
        if guide_path.exists():
            zf.writestr("02_Documentacion_Tecnica/Guia_Cliente_Correcciones.pdf", guide_path.read_bytes())

        # Hoja de Ruta / Job Ticket si existe
        ticket_path = jobs_root / f"{safe_id}_job_ticket.pdf"
        if ticket_path.exists():
            zf.writestr("02_Documentacion_Tecnica/Hoja_de_Ruta_JobTicket.pdf", ticket_path.read_bytes())

        # Informe de auditoría JSON
        zf.writestr(
            "02_Documentacion_Tecnica/Informe_Auditoria.json",
            json.dumps(job_data, ensure_ascii=False, indent=2).encode("utf-8"),
        )

        # 3. TALLER E IMPOSICIÓN
        imposed_path = meta.get("imposed_pdf_path")
        if imposed_path and Path(imposed_path).exists():
            zf.writestr("03_Taller_e_Imposicion/Pliego_Imposicion.pdf", Path(imposed_path).read_bytes())

        # CIP3 PPF
        job_dir = jobs_root / safe_id
        if job_dir.exists():
            for ppf_file in job_dir.glob("*.ppf"):
                zf.writestr(f"03_Taller_e_Imposicion/{ppf_file.name}", ppf_file.read_bytes())

        # 4. HISTORIAL DE VERSIONES
        try:
            pub_hist = public_history(job_data, jobs_root)
            zf.writestr(
                "04_Historial_de_Versiones/Historial_Versiones.json",
                json.dumps(pub_hist, ensure_ascii=False, indent=2).encode("utf-8"),
            )
        except Exception:
            pass

        # 5. MANIFIESTO DE PRODUCCIÓN (TXT)
        tr = job_data.get("triple_result") or {}
        tech_status = (tr.get("technical") or {}).get("status", "REVISAR")
        prod_status = (tr.get("production") or {}).get("status", "NO_CONFORME")
        rel_info = tr.get("release") or {}
        rel_status = rel_info.get("status", "PENDING")
        operator = rel_info.get("operator") or rel_info.get("operator_name") or "No asignado"
        notes = rel_info.get("notes") or "Sin notas adicionales"
        profile_name = (job_data.get("perfil_seleccionado") or {}).get("nombre") or "Estándar"

        pdf_sha = meta.get("current_sha256") or meta.get("original_sha256") or "N/D"

        manifest_text = f"""================================================================================
PAQUETE COMPLETO DE PRODUCCIÓN · INTELLIPRINT
================================================================================

DATOS GENERALES DEL TRABAJO:
  - Identificador de Trabajo (Job ID) : {safe_id}
  - Archivo Original                 : {filename}
  - Fecha de Registro                : {exp.get('created_at', 'N/D')}
  - Fecha de Generación de Paquete   : {datetime.now(timezone.utc).isoformat()}
  - Perfil Técnico de Preflight       : {profile_name}

RESULTADO TRIPLE DE CALIDAD:
  1. Estado Técnico de Preflight     : {tech_status}
  2. Aptitud para Producción         : {prod_status}
  3. Autorización de Salida (Release): {rel_status}
     * Operador Responsable          : {operator}
     * Observaciones de Taller       : {notes}

INTEGRIDAD Y SEGURIDAD:
  - Huella Digital SHA-256 (PDF)     : {pdf_sha}
  - Política de Conservación         : Retención garantizada de 24 horas.
  - Caducidad Programada             : {exp.get('expires_at_iso', 'N/D')} ({exp.get('remaining_human', 'Vencido')} restantes)

ESTRUCTURA DE ESTE PAQUETE ZIP:
  ├── 01_Arte_Final_Impresion/       -> PDF de producción con correcciones aplicadas
  ├── 02_Documentacion_Tecnica/      -> Ficha técnica oficial, Guía de cliente e Informe JSON
  ├── 03_Taller_e_Imposicion/        -> Pliego de imposición y tinteros CIP3 (si generados)
  ├── 04_Historial_de_Versiones/     -> Registro cronológico inmutable de intervenciones
  └── MANIFIESTO_PRODUCCION.txt      -> Este documento de entrega

================================================================================
CPIFP Salesianos Urnieta · CIFP Mendizabala · IntelliPrint Prepress Suite
================================================================================
"""
        zf.writestr("MANIFIESTO_PRODUCCION.txt", manifest_text.encode("utf-8"))

    zip_buffer.seek(0)
    zip_bytes = zip_buffer.getvalue()
    zip_name = f"Paquete_Produccion_IntelliPrint_{stem}_{safe_id[:8]}.zip"
    return zip_bytes, zip_name
