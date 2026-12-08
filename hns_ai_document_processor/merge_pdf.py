import io
import os
import re
from PIL import Image, ImageOps
import frappe
from frappe import _
from frappe.utils import cint, now_datetime
from frappe.utils.file_manager import save_file

IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff", ".tif", ".jfif", ".gif")


def is_image_file_record(file_row):
    file_type = (file_row.file_type or "").strip().lower()
    if file_type and f".{file_type}" in IMAGE_EXTENSIONS:
        return True

    for candidate in (file_row.file_name, file_row.file_url):
        if candidate:
            clean = str(candidate).split("?", 1)[0].split("#", 1)[0]
            if os.path.splitext(clean)[1].lower() in IMAGE_EXTENSIONS:
                return True
    return False


def get_attachment_merge_context(doctype, docname):
    rows = frappe.get_all(
        "File",
        fields=[
            "name",
            "file_name",
            "file_url",
            "file_type",
            "is_private",
            "is_merged_to_pdf",
            "is_generated_merged_pdf",
        ],
        filters={
            "attached_to_doctype": doctype,
            "attached_to_name": str(docname),
            "is_folder": 0,
        },
        order_by="creation asc, name asc",
    )
    images = []
    merged_pdfs = []
    for row in rows:
        if cint(row.is_generated_merged_pdf):
            merged_pdfs.append(row.name)
        elif is_image_file_record(row):
            images.append(row)
    return images, merged_pdfs


def read_image_bytes(file_row):
    content = frappe.get_doc("File", file_row.name).get_content()
    if isinstance(content, str):
        return content.encode("utf-8", errors="surrogateescape")
    return content


def _open_rgb_image(raw_bytes):
    with Image.open(io.BytesIO(raw_bytes)) as src_img:
        img = ImageOps.exif_transpose(src_img)
        if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[3])
            return bg
        rgb = img.convert("RGB")
        rgb.load()
        return rgb


def build_pdf_from_image_rows(images):
    pages = []
    try:
        for img_row in images:
            raw_bytes = read_image_bytes(img_row)
            if not raw_bytes:
                frappe.throw(_("Could not read image attachment: {0}").format(img_row.file_name or img_row.name))
            pages.append(_open_rgb_image(raw_bytes))

        out = io.BytesIO()
        pages[0].save(out, format="PDF", save_all=True, append_images=pages[1:])
        return out.getvalue()
    finally:
        for page in pages:
            page.close()


def build_merged_pdf_filename(docname):
    safe_docname = re.sub(r"[^A-Za-z0-9._-]+", "_", str(docname)).strip("_") or "document"
    timestamp = now_datetime().strftime("%Y%m%d_%H%M%S")
    return f"merged_{safe_docname}_{timestamp}.pdf"


def validate_merge_target(doctype, docname, ptype):
    if not doctype:
        frappe.throw(_("Document type is required."))
    if not docname:
        frappe.throw(_("Document name is required."))
    frappe.get_doc(doctype, docname).check_permission(ptype)


def _get_merge_state(doctype, docname):
    images, merged_pdfs = get_attachment_merge_context(doctype, docname)
    unmerged_images = (
        images
        if not merged_pdfs
        else [row for row in images if not cint(row.is_merged_to_pdf)]
    )
    return images, unmerged_images, merged_pdfs


def reset_merged_images_on_pdf_delete(doc, method=None):
    try:
        if not cint(doc.is_generated_merged_pdf):
            return
        if not doc.attached_to_doctype or not doc.attached_to_name:
            return

        images, merged_pdfs = get_attachment_merge_context(
            doc.attached_to_doctype,
            doc.attached_to_name,
        )
        if any(pdf_name != doc.name for pdf_name in merged_pdfs):
            return

        to_reset = [row.name for row in images if cint(row.is_merged_to_pdf)]
        if to_reset:
            frappe.db.set_value("File", {"name": ["in", to_reset]}, "is_merged_to_pdf", 0)
    except (frappe.ValidationError, frappe.PermissionError):
        raise
    except Exception as e:
        frappe.log_error(title="Reset Merged Images Flag Error", message=str(e))


@frappe.whitelist()
def get_mergeable_image_attachments(doctype, docname):
    try:
        validate_merge_target(doctype, docname, "read")
        images, unmerged_images, merged_pdfs = _get_merge_state(doctype, docname)
        return {
            "count": len(images),
            "unmerged_count": len(unmerged_images),
            "has_merged_pdf": bool(merged_pdfs),
            "can_merge": len(images) >= 2 and len(unmerged_images) >= 1,
            "files": [row.name for row in images],
        }
    except (frappe.ValidationError, frappe.PermissionError):
        raise
    except Exception as e:
        frappe.log_error(title="Get Mergeable Image Attachments Error", message=str(e))
        frappe.throw(_("Failed to check image attachments: {0}").format(str(e)))


@frappe.whitelist()
def merge_image_attachments_to_pdf(doctype, docname):
    try:
        validate_merge_target(doctype, docname, "write")
        images, unmerged_images, previous_pdfs = _get_merge_state(doctype, docname)
        if len(images) < 2:
            frappe.throw(_("At least two image attachments are required to merge into a PDF."))
        if not unmerged_images:
            frappe.throw(_("All attached images are already merged into a PDF."))

        pdf_bytes = build_pdf_from_image_rows(images)
        if not pdf_bytes:
            frappe.throw(_("Failed to generate merged PDF."))

        is_private = 1 if any(cint(row.is_private) for row in images) else 0
        pdf_file_doc = save_file(
            build_merged_pdf_filename(docname),
            pdf_bytes,
            doctype,
            str(docname),
            folder="Home/Attachments",
            is_private=is_private,
        )
        frappe.db.set_value("File", pdf_file_doc.name, "is_generated_merged_pdf", 1)

        removed_previous_pdfs = [name for name in previous_pdfs if name != pdf_file_doc.name]
        for prev_pdf_name in removed_previous_pdfs:
            frappe.delete_doc("File", prev_pdf_name, ignore_permissions=True)

        to_mark = [row.name for row in images if not cint(row.is_merged_to_pdf)]
        if to_mark:
            frappe.db.set_value("File", {"name": ["in", to_mark]}, "is_merged_to_pdf", 1)

        return {
            "status": "Success",
            "file_name": pdf_file_doc.file_name,
            "file_url": pdf_file_doc.file_url,
            "file_doc_name": pdf_file_doc.name,
            "merged_count": len(images),
            "merged_files": [row.name for row in images],
            "removed_previous_pdfs": removed_previous_pdfs,
        }
    except (frappe.ValidationError, frappe.PermissionError):
        raise
    except Exception as e:
        frappe.log_error(title="Merge Image Attachments Error", message=str(e))
        frappe.throw(_("Failed to merge image attachments into PDF: {0}").format(str(e)))
