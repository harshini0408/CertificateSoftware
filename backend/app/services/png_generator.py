"""
PNG / Image generation service.

This module uses the Pillow overlay pipeline for image-based templates.
It loads a pre-built PNG from ``static/certificate_templates/`` and overlays
text, logo, and signature at positions saved in the ``field_positions``
collection.

Requirements
------------
* Pillow ≥ 9 (pip install Pillow)
"""

import logging
import asyncio
import re
from datetime import datetime, date
from pathlib import Path
from typing import Optional, Dict

logger = logging.getLogger(__name__)


def _normalize_role_key(value: str) -> str:
    return "_".join(str(value or "").strip().lower().replace("-", " ").split())


def _normalize_field_key(value: str) -> str:
    """Normalize template/field headings to a canonical lookup key."""
    txt = str(value or "").strip().lower().replace("_", " ")
    txt = re.sub(r"[^a-z0-9]+", " ", txt)
    return " ".join(txt.split())


def _format_print_value(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, float) and value.is_integer():
        return str(int(value))

    text = str(value).strip()
    if text.endswith(" 00:00:00") and re.match(r"^\d{4}-\d{2}-\d{2} 00:00:00$", text):
        return text.split(" ")[0]
    if re.match(r"^-?\d+\.0$", text):
        return text[:-2]
    return text

# ── Static paths ──────────────────────────────────────────────────────────────
_STATIC_DIR    = Path(__file__).parent.parent / "static"
_CERT_TMPL_DIR = _STATIC_DIR / "certificate_templates"
_FONTS_DIR     = _STATIC_DIR / "fonts"
_DEFAULT_FONT  = _FONTS_DIR / "Montserrat-Bold.ttf"

# ══════════════════════════════════════════════════════════════════════════════
# PILLOW OVERLAY PIPELINE — PNG image templates
# ══════════════════════════════════════════════════════════════════════════════

def _load_font(size: int):
    """Load Montserrat-Bold if available, else fall back to the default PIL font."""
    try:
        from PIL import ImageFont
        if _DEFAULT_FONT.exists():
            return ImageFont.truetype(str(_DEFAULT_FONT), size)
        else:
            logger.warning("Font missing: %s. Using default PIL font (very small fallback).", _DEFAULT_FONT)
        return ImageFont.load_default()
    except Exception as exc:
        logger.warning("Error loading font %s: %s", _DEFAULT_FONT, exc)
        from PIL import ImageFont
        return ImageFont.load_default()


def _paste_with_alpha(base_img, overlay_img, xy):
    """Paste *overlay_img* onto *base_img* at *xy*, using alpha channel as mask."""
    from PIL import Image
    if overlay_img.mode == "RGBA":
        mask = overlay_img.split()[3]
    else:
        mask = None
    base_img.paste(overlay_img, xy, mask)


async def generate_certificate_pillow(
    event,
    participant,
    output_path: str,
    club_slug: str = "default",
    cert_number: str = "",
    cert_type: str = "participant",
) -> None:
    """Overlay text, logo, and signature on a PNG template using Pillow."""
    from PIL import Image, ImageDraw
    from ..models.field_position import FieldPosition
    from ..models.role_template_preset import RoleTemplatePreset

    role_val = str((participant.fields or {}).get("Role", "")) or getattr(participant, "role", "") or "participant"
    normalized_role = _normalize_role_key(role_val)
    
    preset = await RoleTemplatePreset.find_one(
        RoleTemplatePreset.role_name == normalized_role,
        RoleTemplatePreset.is_active == True,
    )

    column_positions = {}
    asset_positions = {}
    template_filename = event.template_filename
    
    if preset:
        column_positions = preset.column_positions or {}
        asset_positions = preset.asset_positions or {}
        template_filename = preset.template_filename or template_filename
    else:
        fp = await FieldPosition.find_one(FieldPosition.event_id == event.id, FieldPosition.cert_type == cert_type)
        if not fp: fp = await FieldPosition.find_one(FieldPosition.event_id == event.id, FieldPosition.cert_type == "participant")
        if fp:
            column_positions = getattr(fp, "column_positions", {}) or {}
            asset_positions = getattr(fp, "asset_positions", {}) or {}

    if not preset and not column_positions:
        raise ValueError(
            f"No field positions found for event {event.id}, cert_type='{cert_type}'. "
            "Coordinator must configure field positions in the Template Selector before generating."
        )

    # ── 2. Load template PNG from FieldPosition (per cert_type) ──────────────
    template_filename = template_filename
    if not template_filename:
        raise ValueError(
            f"No template_filename in FieldPosition for cert_type='{cert_type}'. "
            "Go to Template Selector and save field positions."
        )
    template_path = _CERT_TMPL_DIR / template_filename
    if not template_path.exists():
        raise FileNotFoundError(
            f"Template PNG not found: {template_path}. "
            f"Expected file: backend/app/static/certificate_templates/{template_filename}"
        )

    # Resolve asset paths once and render in a worker thread because Pillow
    # operations are CPU-bound and block the event loop under load.
    assets = getattr(event, "assets", None)
    logo_path = None
    sig_path = None
    if assets and getattr(assets, "logo_path", None):
        lp = Path(assets.logo_path)
        if lp.exists():
            logo_path = str(lp)
    if assets and getattr(assets, "signature_path", None):
        sp = Path(assets.signature_path)
        if sp.exists():
            sig_path = str(sp)

    if not logo_path or not sig_path:
        soc_id = getattr(event, "society_id", None) or getattr(event, "club_id", None)
        if soc_id:
            try:
                from ..models.society_asset import SocietyAsset
                from ..models.professional_society import ProfessionalSociety
                from ..models.club import Club
                soc_asset = await SocietyAsset.find_one(SocietyAsset.society_id == soc_id)
                if soc_asset:
                    if not logo_path and soc_asset.logo_path and Path(soc_asset.logo_path).exists():
                        logo_path = str(Path(soc_asset.logo_path))
                    if not sig_path and soc_asset.signature_path and Path(soc_asset.signature_path).exists():
                        sig_path = str(Path(soc_asset.signature_path))
                if not logo_path or not sig_path:
                    soc = await ProfessionalSociety.get(soc_id)
                    if soc and soc.assets:
                        if not logo_path and soc.assets.logo_path and Path(soc.assets.logo_path).exists():
                            logo_path = str(Path(soc.assets.logo_path))
                        if not sig_path and soc.assets.signature_path and Path(soc.assets.signature_path).exists():
                            sig_path = str(Path(soc.assets.signature_path))
                if not logo_path or not sig_path:
                    club_inst = await Club.get(soc_id)
                    if club_inst and club_inst.assets:
                        if not logo_path and club_inst.assets.logo_path and Path(club_inst.assets.logo_path).exists():
                            logo_path = str(Path(club_inst.assets.logo_path))
                        if not sig_path and club_inst.assets.signature_path and Path(club_inst.assets.signature_path).exists():
                            sig_path = str(Path(club_inst.assets.signature_path))
            except Exception:
                pass

    display_fields: Dict[str, str] = dict(participant.fields or {})
    if preset and preset.display_label:
        display_fields["Role"] = preset.display_label

    await asyncio.to_thread(
        _render_certificate_pillow,
        template_path,
        display_fields,
        column_positions,
        asset_positions or {},
        logo_path,
        sig_path,
        output_path,
        cert_number,
    )


async def generate_certificate_from_role_preset(
    role_name: str,
    participant_fields: dict,
    output_path: str,
    cert_number: str = "",
    logo_path: str = None,
    sig_path: str = None,
    role_label_override: Optional[str] = None,
) -> None:
    """Generate certificate from RoleTemplatePreset without FieldPosition lookup."""
    from ..models.role_template_preset import RoleTemplatePreset

    normalized = _normalize_role_key(role_name or "participant")
    candidate_roles = [normalized]
    if normalized in {"volunteer", "student_volunteer"}:
        candidate_roles = ["student_volunteer", "volunteer"]

    preset = await RoleTemplatePreset.find_one(
        {"role_name": {"$in": candidate_roles}, "is_active": True}
    )
    if not preset:
        raise ValueError(
            f"No role preset found for role='{role_name}' (normalized='{normalized}')"
        )

    template_path = _CERT_TMPL_DIR / preset.template_filename
    if not template_path.exists():
        raise FileNotFoundError(f"Template PNG not found: {template_path}")

    display_fields: Dict[str, str] = dict(participant_fields or {})
    role_display_map = {
        "organizer": "Organized",
        "coordinator": "Coordinated",
        "first_place": "First position",
        "second_place": "Second position",
        "third_place": "Third position",
        "student_volunteer": "volunteered",
        "volunteer": "volunteered",
        "paper_presenter": "paper",
    }
    role_label = (role_label_override or preset.display_label or "").strip()
    if not role_label:
        role_label = role_display_map.get(normalized, "")
    if role_label:
        display_fields["Role"] = role_label

    await asyncio.to_thread(
        _render_certificate_pillow,
        template_path,
        display_fields,
        preset.column_positions,
        preset.asset_positions or {},
        logo_path,
        sig_path,
        output_path,
        cert_number,
    )


def _render_certificate_pillow(
    template_path: Path,
    fields: dict,
    column_positions: dict,
    asset_positions: dict,
    logo_path: Optional[str],
    sig_path: Optional[str],
    output_path: str,
    cert_number: str,
) -> None:
    from PIL import Image, ImageDraw

    img = Image.open(str(template_path)).convert("RGBA")
    draw = ImageDraw.Draw(img)
    img_w, img_h = img.size

    # DEFAULT_FONT_PERCENT: slightly smaller than the body text for safer first-pass rendering.
    # Override per-field via font_size_percent in column_positions.
    DEFAULT_FONT_PERCENT = 2.7

    fields_dict = fields or {}
    normalized_fields = {
        _normalize_field_key(k): v
        for k, v in fields_dict.items()
    }

    alias_map = {
        "club": ["club", "club name", "clubname"],
        "club name": ["club name", "club", "clubname"],
        "clubname": ["clubname", "club name", "club"],
        "event": ["event", "event name", "eventname"],
        "event name": ["event name", "event", "eventname"],
        "eventname": ["eventname", "event name", "event"],
    }
    cert_number_keys = {
        "cert",
        "certificate no",
        "certificate no.",
        "certificate number",
        "certificate no :",
        "certificate number :",
    }
    cert_drawn_from_mapping = False

    for col_header, pos in (column_positions or {}).items():
        normalized_key = _normalize_field_key(col_header)
        value_raw = fields_dict.get(col_header)
        if value_raw is None and cert_number and normalized_key in cert_number_keys:
            value_raw = cert_number
        if value_raw is None:
            value_raw = normalized_fields.get(normalized_key)
            if value_raw is None:
                for candidate in alias_map.get(normalized_key, []):
                    value_raw = normalized_fields.get(_normalize_field_key(candidate))
                    if value_raw is not None:
                        break

        value = _format_print_value(value_raw)
        if not value:
            continue

        # Per-field font size — coordinator can set this in the UI.
        # Falls back to DEFAULT_FONT_PERCENT if not stored (backward-compatible).
        fsp = float(pos.get("font_size_percent") or DEFAULT_FONT_PERCENT)
        fsp = max(1.0, min(fsp, 8.0))
        field_font_size = max(20, int(img_w * fsp / 100) - 3)
        if normalized_key in cert_number_keys:
            field_font_size = max(12, field_font_size - 8)
        field_font = _load_font(field_font_size)

        x = (pos["x_percent"] / 100) * img_w
        y = (pos["y_percent"] / 100) * img_h
        draw.text(
            (x, y),
            value,
            font=field_font,
            fill=(30, 30, 30, 255),
            anchor="mm",
            stroke_width=1,
            stroke_fill=(30, 30, 30, 255),
        )
        if cert_number and normalized_key in cert_number_keys:
            cert_drawn_from_mapping = True

    # Certificate number fallback for templates not yet configured with Cert position.
    if cert_number and not cert_drawn_from_mapping:
        cert_font = _load_font(max(12, int(img_w * 0.025) - 11))
        cert_x = int(img_w * 0.83)
        cert_y = int(img_h * 0.048)
        draw.text(
            (cert_x, cert_y),
            cert_number,
            font=cert_font,
            fill=(44, 61, 127, 255),
            anchor="lm",
            stroke_width=1,
            stroke_fill=(44, 61, 127, 255),
        )

    # ── Assets (placed positions if present) ─────────────────────────────
    def _place_asset(path: str, key: str, fallback_wh: tuple[int, int], fallback_xy: tuple[float, float]):
        try:
            a_img = Image.open(path).convert("RGBA")
            pos = (asset_positions or {}).get(key)
            if pos:
                width_percent = float(pos.get("width_percent", 0) or 0)
                target_w = int((img_w * width_percent / 100.0)) if width_percent > 0 else fallback_wh[0]
                target_w = max(16, target_w)
                ratio = target_w / max(1, a_img.width)
                target_h = max(16, int(a_img.height * ratio))
                a_img = a_img.resize((target_w, target_h), Image.LANCZOS)
                cx = int((float(pos.get("x_percent", 50.0)) / 100.0) * img_w)
                cy = int((float(pos.get("y_percent", 50.0)) / 100.0) * img_h)
                x = cx - (a_img.width // 2)
                y = cy - (a_img.height // 2)
            else:
                a_img.thumbnail(fallback_wh, Image.LANCZOS)
                x = int(img_w * fallback_xy[0])
                y = int(img_h * fallback_xy[1])
            _paste_with_alpha(img, a_img, (x, y))
        except Exception as exc:
            logger.warning("Could not overlay %s: %s", key, exc)

    if logo_path:
        _place_asset(logo_path, "logo", (180, 180), (0.05, 0.04))
    if sig_path:
        _place_asset(sig_path, "signature", (180, 60), (0.08, 0.82))

    # ── Save ──────────────────────────────────────────────────────────────
    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if img.mode == "RGBA":
        background = Image.new("RGB", img.size, "white")
        background.paste(img, mask=img.split()[3])
        final_img = background
    elif img.mode != "RGB":
        final_img = img.convert("RGB")
    else:
        final_img = img
    final_img.save(str(out_path), format="PNG", optimize=False)
    logger.info("Generated certificate PNG (Pillow): %s", output_path)
