"""Native CMYK image/vector limiting and explicit, bounded TAC measurement."""

import math
import shutil
import zlib

import numpy as np
import pikepdf
import pymupdf

from pdf_graphics import new_graphics_state, painting_components, rewrite_page_graphics
from pdf_utils import atomic_output, iter_resources
from security_limits import release_pdf_memory


def _peak(samples):
    flat = samples.reshape(-1, 4)
    peak = 0
    for offset in range(0, len(flat), 250_000):
        total = flat[offset:offset + 250_000].sum(axis=1, dtype=np.uint16)
        peak = max(peak, int(total.max()))
    return peak * 100 / 255


def _printable_clip_rect(page):
    """Clip composite TAC measurement to BleedBox/TrimBox so outer registration marks are excluded."""
    rect = page.rect
    try:
        media = page.mediabox
        bleed = page.bleedbox
        trim = page.trimbox
        candidate = None
        if bleed.width > 0 and bleed.height > 0 and (
            abs(bleed.width - media.width) > 2.0 or abs(bleed.height - media.height) > 2.0
        ):
            candidate = bleed
        elif trim.width > 0 and trim.height > 0 and (
            abs(trim.width - media.width) > 2.0 or abs(trim.height - media.height) > 2.0
        ):
            candidate = trim
        if candidate is not None:
            inter = (candidate * page.rotation_matrix) & rect
            if not inter.is_empty and inter.width > 5.0 and inter.height > 5.0:
                return inter
    except Exception:
        pass
    return rect


def _clamp_cmyk_tuple(c, m, y, k, limit_frac):
    c = min(1.0, max(0.0, float(c)))
    m = min(1.0, max(0.0, float(m)))
    y = min(1.0, max(0.0, float(y)))
    k = min(1.0, max(0.0, float(k)))
    total = c + m + y + k
    if total <= limit_frac + 1e-4:
        return [round(c, 4), round(m, 4), round(y, 4), round(k, 4)]
    k_clamped = min(k, limit_frac)
    available = max(0.0, limit_frac - k_clamped)
    cmy_sum = c + m + y
    ratio = (available / cmy_sum) if cmy_sum > 1e-6 else 0.0
    return [
        round(min(1.0, max(0.0, c * ratio)), 4),
        round(min(1.0, max(0.0, m * ratio)), 4),
        round(min(1.0, max(0.0, y * ratio)), 4),
        round(min(1.0, max(0.0, k_clamped)), 4),
    ]


def _clamp_shading_function(fn_obj, limit_frac):
    clamped = 0
    if not isinstance(fn_obj, pikepdf.Dictionary):
        return 0
    fn_type = int(fn_obj.get("/FunctionType", -1))
    if fn_type == 2:
        for key in ("/C0", "/C1"):
            arr = fn_obj.get(key)
            if isinstance(arr, pikepdf.Array) and len(arr) == 4:
                vals = [float(v) for v in arr]
                if sum(vals) > limit_frac + 1e-4:
                    fn_obj[key] = pikepdf.Array(_clamp_cmyk_tuple(*vals, limit_frac))
                    clamped += 1
    elif fn_type == 3 and "/Functions" in fn_obj:
        for sub in fn_obj["/Functions"]:
            clamped += _clamp_shading_function(sub, limit_frac)
    return clamped


def _is_cmyk_shading_cs(cs_obj):
    if cs_obj is None:
        return False
    if str(cs_obj) == "/DeviceCMYK":
        return True
    if isinstance(cs_obj, pikepdf.Array) and len(cs_obj) >= 2 and str(cs_obj[0]) == "/ICCBased":
        try:
            return int(cs_obj[1].get("/N", 0)) == 4
        except Exception:
            return False
    return False


def measure_pdf_tac(pdf_path):
    """Estimate composite TAC at up to 72 dpi, also checking native CMYK images.

    This is an explicit measurement, not a press/RIP certification. Render size
    is bounded to one million pixels per page. Images are released individually.
    """
    peak = 0.0
    seen = set()
    with pymupdf.open(pdf_path) as doc:
        doc.xref_set_key(doc.pdf_catalog(), "OutputIntents", "null")
        for page in doc:
            for image in page.get_images(full=True):
                if image[0] in seen:
                    continue
                seen.add(image[0])
                pix = pymupdf.Pixmap(doc, image[0])
                if pix.colorspace and pix.colorspace.n == 4 and not pix.alpha:
                    peak = max(peak, _peak(np.frombuffer(pix.samples_mv, dtype=np.uint8).reshape(pix.height, pix.width, 4)))
                del pix
            clip_rect = _printable_clip_rect(page)
            scale = min(1.0, math.sqrt(1_000_000 / max(1, clip_rect.width * clip_rect.height)))
            pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csCMYK, clip=clip_rect, alpha=False)
            peak = max(peak, _peak(np.frombuffer(pix.samples_mv, dtype=np.uint8).reshape(pix.height, pix.width, 4)))
            del pix
    release_pdf_memory()
    return {"measured": True, "peak_percent": round(peak, 2),
            "method": "native_cmyk_images_and_composite_up_to_72dpi", "estimated": True}


def limit_pdf_tac(pdf_path, output_path, max_tac_percent=300.0, include_vectors=False):
    if not math.isfinite(max_tac_percent) or not 100 <= max_tac_percent <= 400:
        raise ValueError("El limite TAC debe estar entre 100 y 400 %.")
    limit = int(math.floor(max_tac_percent * 255 / 100))
    limit_frac = max_tac_percent / 100.0
    inspected = clamped = vectors_clamped = 0
    peak = 0.0
    errors = []
    with atomic_output(output_path) as temporary:
        with pymupdf.open(pdf_path) as doc, pikepdf.open(pdf_path) as pdf:
            seen = set()
            for page in doc:
                for image in page.get_images(full=True):
                    xref = image[0]
                    if xref in seen:
                        continue
                    seen.add(xref)
                    pix = None
                    try:
                        obj = pdf.get_object(xref, 0)
                        cs_obj = obj.get("/ColorSpace")
                        is_native_cmyk = str(cs_obj) == "/DeviceCMYK" or (
                            isinstance(cs_obj, pikepdf.Array)
                            and len(cs_obj) >= 2
                            and str(cs_obj[0]) == "/ICCBased"
                            and int(cs_obj[1].get("/N", 0)) == 4
                        )
                        if not is_native_cmyk or obj.get("/ImageMask"):
                            continue
                        pix = pymupdf.Pixmap(doc, xref)
                        if not pix.colorspace or pix.colorspace.n != 4 or pix.alpha:
                            continue
                        inspected += 1
                        samples = np.frombuffer(pix.samples_mv, dtype=np.uint8).reshape(pix.height, pix.width, 4)
                        image_peak = _peak(samples)
                        peak = max(peak, image_peak)
                        if image_peak * 255 / 100 <= limit:
                            continue
                        flat = samples.reshape(-1, 4)
                        compressor = zlib.compressobj(level=3)
                        compressed = bytearray()
                        # Transform bounded chunks instead of allocating several
                        # full-resolution float arrays in the 512 MB deployment.
                        for offset in range(0, len(flat), 250_000):
                            block = flat[offset:offset + 250_000].copy()
                            mask = block.sum(axis=1, dtype=np.uint16) > limit
                            cmy = block[mask, :3].astype(np.float32)
                            available = limit - block[mask, 3].astype(np.float32)
                            ratio = available / np.maximum(cmy.sum(axis=1), 1)
                            block[mask, :3] = np.floor(cmy * ratio[:, None]).clip(0, 255).astype(np.uint8)
                            compressed.extend(compressor.compress(block.tobytes()))
                        compressed.extend(compressor.flush())
                        obj = pdf.get_object(xref, 0)
                        obj.write(bytes(compressed), filter=pikepdf.Name.FlateDecode)
                        obj.ColorSpace = pikepdf.Name.DeviceCMYK
                        obj.BitsPerComponent = 8
                        # Pixmap already applied Decode; do not invert normalized samples again.
                        for key in ("/Decode", "/DecodeParms", "/Intent", "/Alternates"):
                            if key in obj:
                                del obj[key]
                        clamped += 1
                    except Exception as exc:
                        errors.append(f"Imagen {xref}: {exc}")
                    finally:
                        pix = None
            release_pdf_memory()
            if errors:
                raise ValueError("; ".join(errors))

            if include_vectors:
                seen_shadings = set()
                for _pidx, res in iter_resources(pdf):
                    shadings = res.get("/Shading")
                    if not isinstance(shadings, pikepdf.Dictionary):
                        continue
                    for sh in shadings.values():
                        if not isinstance(sh, pikepdf.Dictionary):
                            continue
                        if sh.objgen != (0, 0):
                            if sh.objgen in seen_shadings:
                                continue
                            seen_shadings.add(sh.objgen)
                        if _is_cmyk_shading_cs(sh.get("/ColorSpace")) and "/Function" in sh:
                            vectors_clamped += _clamp_shading_function(sh["/Function"], limit_frac)

                for page in pdf.pages:
                    def clamp_vec_op(operands, op, state, _res):
                        nonlocal vectors_clamped
                        fill, stroke = painting_components(op, operands, state)
                        if not (fill or stroke):
                            return [], []
                        before, after = [], []
                        if fill and state["fill_cs"][0] == "DeviceCMYK" and len(state["fill_color"]) >= 4:
                            orig = [float(v) for v in state["fill_color"][:4]]
                            if sum(orig) > limit_frac + 1e-4:
                                clamped_vals = _clamp_cmyk_tuple(*orig, limit_frac)
                                before.append((clamped_vals, pikepdf.Operator("k")))
                                after.append((orig, pikepdf.Operator("k")))
                                vectors_clamped += 1
                        if stroke and state["stroke_cs"][0] == "DeviceCMYK" and len(state["stroke_color"]) >= 4:
                            orig = [float(v) for v in state["stroke_color"][:4]]
                            if sum(orig) > limit_frac + 1e-4:
                                clamped_vals = _clamp_cmyk_tuple(*orig, limit_frac)
                                before.append((clamped_vals, pikepdf.Operator("K")))
                                after.append((orig, pikepdf.Operator("K")))
                                vectors_clamped += 1
                        return before, after

                    try:
                        rewrite_page_graphics(pdf, page, clamp_vec_op)
                    except Exception:
                        pass

            if clamped or vectors_clamped:
                pdf.save(temporary)
            else:
                shutil.copyfile(pdf_path, temporary)
    release_pdf_memory()
    return {"success": True, "status": "success", "images_inspected": inspected,
            "images_clamped": clamped, "vectors_clamped": vectors_clamped,
            "peak_tac_before": round(peak, 2),
            "target_max_tac": max_tac_percent, "errors": []}
