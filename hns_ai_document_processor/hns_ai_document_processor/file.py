import base64
import datetime
import glob
import io
import json
import os
import re
import subprocess
import frappe
from frappe import _
from frappe.model.document import BaseDocument
from frappe.utils import get_datetime, now_datetime
from hns_ai_document_processor.api import generate_with_provider, get_default_ai_provider
from .utils import (
    IMAGE_EXTENSIONS,
    detect_file_extension,
    extract_document_text,
    get_file_content_with_meta,
)


def get_clean_error_message(exception_obj):
    if not exception_obj:
        return _("Unknown error occurred")

    try:
        data = exception_obj.response.json()
        err = data.get("error")
        if err:
            msg = err.get("message") if isinstance(err, dict) else str(err)
            code = err.get("code") if isinstance(err, dict) else exception_obj.response.status_code
            return f"{code}: {msg}"
    except Exception:
        pass

    return str(exception_obj)


def normalize_ai_metadata(data):
    if not isinstance(data, dict):
        return {}

    clean_keys = {re.sub(r"[\s_\-/]+", "", str(k)).lower(): v for k, v in data.items()}

    title = clean_keys.get("doctitle") or clean_keys.get("title") or clean_keys.get("name") or ""
    summary = clean_keys.get("docshortsummary") or clean_keys.get("summary") or clean_keys.get("description") or ""

    raw_tags = clean_keys.get("doctags") or clean_keys.get("tags") or clean_keys.get("keywords") or []
    if isinstance(raw_tags, str):
        tags = [t.strip() for t in re.split(r"[,;\n]+", raw_tags) if t.strip()]
    elif isinstance(raw_tags, list):
        tags = [str(t).strip() for t in raw_tags if str(t).strip()]
    else:
        tags = []

    date_val = clean_keys.get("docdatetime") or clean_keys.get("datetime") or clean_keys.get("date")

    normalized = {
        "title": str(title).strip(),
        "summary": str(summary).strip(),
        "tags": tags,
        "date": str(date_val).strip() if date_val else None,
    }

    if "_usage" in data:
        normalized["_usage"] = data["_usage"]

    if "_final_prompt" in data:
        normalized["_final_prompt"] = data["_final_prompt"]

    return normalized


def parse_ai_json_response(response_text):
    if not response_text:
        return {}

    clean_text = response_text.strip()
    if clean_text.startswith("```"):
        match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", clean_text)
        if match:
            clean_text = match.group(1).strip()

    try:
        return normalize_ai_metadata(json.loads(clean_text))
    except Exception:
        pass

    first_brace = clean_text.find("{")
    last_brace = clean_text.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        try:
            return normalize_ai_metadata(json.loads(clean_text[first_brace : last_brace + 1]))
        except Exception:
            pass

    fallback = {}
    for line in clean_text.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            fallback[k.strip()] = v.strip()

    return normalize_ai_metadata(fallback) if fallback else {}


def to_naive_datetime(dt):
    if not dt:
        return None

    try:
        if isinstance(dt, str):
            clean_str = dt.strip()
            try:
                dt = get_datetime(clean_str)
            except Exception:
                digits = re.sub(r"\D", "", clean_str[:16])
                if len(digits) >= 8:
                    dt = get_datetime(digits[:8])

        if isinstance(dt, datetime.datetime):
            if dt.tzinfo is not None:
                try:
                    from frappe.utils import convert_utc_to_system_timezone
                    dt = convert_utc_to_system_timezone(dt)
                except Exception:
                    try:
                        dt = dt.astimezone()
                    except Exception:
                        pass
                if dt.tzinfo is not None:
                    dt = dt.replace(tzinfo=None)
            return dt

        if isinstance(dt, datetime.date):
            return datetime.datetime.combine(dt, datetime.time.min)
    except Exception:
        pass

    return None


def parse_extracted_date(date_str):
    if not date_str:
        return None

    clean_str = str(date_str).strip()
    try:
        dt = get_datetime(clean_str)
        if dt:
            return to_naive_datetime(dt)
    except Exception:
        pass

    try:
        digits = re.sub(r"\D", "", clean_str[:16])
        if len(digits) >= 8:
            dt = get_datetime(digits[:8])
            if dt:
                return to_naive_datetime(dt)
    except Exception:
        pass

    return None


def parse_pdf_date_property(date_str):
    if not date_str:
        return None

    clean = str(date_str).strip()
    if clean.startswith("D:"):
        clean = clean[2:]

    digits = re.sub(r"\D", "", clean[:16])
    if len(digits) >= 14:
        try:
            return datetime.datetime.strptime(digits[:14], "%Y%m%d%H%M%S")
        except Exception:
            pass
    if len(digits) >= 8:
        try:
            return datetime.datetime.strptime(digits[:8], "%Y%m%d")
        except Exception:
            pass

    return None


def extract_pdf_doc_property_date(content):
    try:
        if isinstance(content, str):
            content = content.encode("utf-8", errors="surrogateescape")
        import fitz
        doc = fitz.open(stream=content, filetype="pdf")
        meta = doc.metadata or {}
        for key in ["creationDate", "modDate"]:
            val = meta.get(key)
            if val:
                dt = parse_pdf_date_property(val)
                if dt:
                    return dt
    except Exception as e:
        frappe.log_error(title="Extract PDF Date Property Error", message=str(e))
    return None


def extract_excel_doc_property_date(content):
    wb = None
    try:
        if isinstance(content, str):
            content = content.encode("utf-8", errors="surrogateescape")
        import io
        import openpyxl
        wb = openpyxl.load_workbook(filename=io.BytesIO(content), read_only=True)
        props = wb.properties
        if props:
            if props.created:
                return to_naive_datetime(props.created)
            if props.modified:
                return to_naive_datetime(props.modified)
    except Exception as e:
        frappe.log_error(title="Extract Excel Date Property Error", message=str(e))
    finally:
        if wb:
            wb.close()
    return None


def parse_image_exif_date(date_val):
    if not date_val:
        return None

    try:
        clean = str(date_val).strip()
        if re.match(r"^\d{4}:\d{2}:\d{2}", clean):
            clean = clean.replace(":", "-", 2)
        return to_naive_datetime(get_datetime(clean))
    except Exception:
        pass

    return parse_extracted_date(date_val)


def extract_image_doc_property_date(content):
    try:
        if isinstance(content, str):
            content = content.encode("utf-8", errors="surrogateescape")
        import io
        from PIL import Image

        img = Image.open(io.BytesIO(content))

        if hasattr(img, "_getexif"):
            try:
                raw_exif = img._getexif()
                if raw_exif:
                    for tag_id in [36867, 36868, 306]:
                        val = raw_exif.get(tag_id)
                        if val:
                            dt = parse_image_exif_date(val)
                            if dt:
                                return dt
            except Exception:
                pass

        if hasattr(img, "getexif"):
            try:
                exif = img.getexif()
                if exif:
                    for tag_id in [36867, 36868, 306]:
                        val = exif.get(tag_id)
                        if val:
                            dt = parse_image_exif_date(val)
                            if dt:
                                return dt

                    sub_ifd = exif.get_ifd(0x8769)
                    if sub_ifd:
                        for tag_id in [36867, 36868, 306]:
                            val = sub_ifd.get(tag_id)
                            if val:
                                dt = parse_image_exif_date(val)
                                if dt:
                                    return dt
            except Exception:
                pass

        info = img.info or {}
        for key in ["Creation Time", "date:create", "date:modify", "timestamp"]:
            val = info.get(key)
            if val:
                dt = parse_extracted_date(val)
                if dt:
                    return dt
    except Exception as e:
        frappe.log_error(title="Extract Image Date Property Error", message=str(e))

    return None


def extract_openxml_doc_property_date(content):
    try:
        import io
        import zipfile
        import xml.etree.ElementTree as ET

        with zipfile.ZipFile(io.BytesIO(content)) as z:
            if "docProps/core.xml" in z.namelist():
                xml_data = z.read("docProps/core.xml")
                root = ET.fromstring(xml_data)
                for elem in root.iter():
                    if elem.tag.endswith("created") and elem.text:
                        dt = parse_extracted_date(elem.text.strip())
                        if dt:
                            return dt
                    if elem.tag.endswith("modified") and elem.text:
                        dt = parse_extracted_date(elem.text.strip())
                        if dt:
                            return dt
    except Exception as e:
        frappe.log_error(title="Extract OpenXML Date Property Error", message=str(e))

    return None


def get_windows_file_creation_time(file_name):
    if not file_name:
        return None

    try:
        patterns = []
        if os.name == "nt":
            user_profile = os.environ.get("USERPROFILE", "")
            if user_profile:
                for folder in ["Downloads", "Desktop", "Pictures", "Documents"]:
                    patterns.append(os.path.join(user_profile, folder, file_name))
        else:
            for folder in ["Downloads", "Desktop", "Pictures", "Documents"]:
                patterns.append(f"/mnt/c/Users/*/{folder}/{file_name}")

        candidates = []
        for pat in patterns:
            if "*" in pat:
                candidates.extend(glob.glob(pat))
            elif os.path.exists(pat):
                candidates.append(pat)

        for cand in candidates:
            if os.path.exists(cand):
                if os.name == "nt":
                    st = os.stat(cand)
                    return datetime.datetime.fromtimestamp(st.st_ctime)

                win_path = cand.replace("/mnt/c/", "C:\\").replace("/", "\\")
                cmd = [
                    "powershell.exe",
                    "-NoProfile",
                    "-Command",
                    f"(Get-Item '{win_path}').CreationTime.ToString('yyyy-MM-dd HH:mm:ss')",
                ]
                out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL).strip()
                if out:
                    return get_datetime(out)
    except Exception as e:
        frappe.log_error(title="Get Windows Creation Time Error", message=str(e))

    return None


def get_disk_file_time(file_url):
    if not file_url:
        return None

    try:
        full_path = None
        if frappe.db.exists("File", {"file_url": file_url}):
            f_doc = frappe.get_doc("File", {"file_url": file_url})
            try:
                p = f_doc.get_full_path()
                if p and os.path.exists(p):
                    full_path = p
            except Exception:
                pass

        if not full_path:
            clean_path = str(file_url).lstrip("/")
            for prefix in ["public", "private", ""]:
                p = frappe.get_site_path(prefix, clean_path) if prefix else frappe.get_site_path(clean_path)
                if os.path.exists(p) and os.path.isfile(p):
                    full_path = p
                    break

        if full_path and os.path.exists(full_path):
            try:
                out = subprocess.check_output(
                    ["stat", "-c", "%w", full_path],
                    text=True,
                    stderr=subprocess.DEVNULL,
                ).strip()
                if out and out != "-":
                    dt = parse_extracted_date(out[:19])
                    if dt:
                        return dt
            except Exception:
                pass

            st = os.stat(full_path)
            if hasattr(st, "st_birthtime"):
                return datetime.datetime.fromtimestamp(st.st_birthtime)
            return datetime.datetime.fromtimestamp(st.st_mtime)
    except Exception as e:
        frappe.log_error(title="Get Disk File Time Error", message=str(e))

    return None


def extract_actual_doc_created_date(file_url, content=None, file_name=None, file_meta=None):
    meta = file_meta or {}
    if content is None:
        content, meta = get_file_content_with_meta(file_url)

    resolved_name = file_name or meta.get("file_name")
    ext = detect_file_extension(
        file_url=file_url,
        content=content,
        file_name=resolved_name,
        content_type=meta.get("content_type"),
    )
    if content:
        if ext == ".pdf":
            dt = extract_pdf_doc_property_date(content)
            if dt:
                return to_naive_datetime(dt)
        elif ext in (".xlsx", ".xlsm"):
            dt = extract_excel_doc_property_date(content)
            if dt:
                return to_naive_datetime(dt)
        elif ext in (".docx", ".pptx"):
            dt = extract_openxml_doc_property_date(content)
            if dt:
                return to_naive_datetime(dt)
        elif ext in (".jpg", ".jpeg", ".png", ".webp", ".tiff", ".tif"):
            dt = extract_image_doc_property_date(content)
            if dt:
                return to_naive_datetime(dt)

    for drive_date_key in ("created_time", "modified_time"):
        if meta.get(drive_date_key):
            dt = parse_extracted_date(meta.get(drive_date_key))
            if dt:
                return to_naive_datetime(dt)

    check_name = resolved_name or (os.path.basename(file_url) if file_url else None)
    if check_name:
        win_dt = get_windows_file_creation_time(check_name)
        if win_dt:
            return to_naive_datetime(win_dt)

    disk_date = get_disk_file_time(file_url)
    if disk_date:
        return to_naive_datetime(disk_date)

    return None


def resolve_doc_datetime(file_url, ai_date_str=None, file_doc=None, content=None, file_meta=None, **kwargs):
    file_name = file_doc.file_name if file_doc else None
    actual_doc_date = extract_actual_doc_created_date(
        file_url, content=content, file_name=file_name, file_meta=file_meta
    )
    if actual_doc_date:
        return to_naive_datetime(actual_doc_date)

    if ai_date_str:
        ai_dt = parse_extracted_date(ai_date_str)
        if ai_dt:
            return to_naive_datetime(ai_dt)

    if file_doc and file_doc.creation:
        return to_naive_datetime(file_doc.creation)

    try:
        return to_naive_datetime(now_datetime())
    except Exception:
        return datetime.datetime.now()


def get_ai_prompt(custom_prompt=None):
    if custom_prompt:
        return custom_prompt.strip()

    return (
        "Analyze the provided document text and extract the document metadata as JSON with "
        "doc_title, doc_short_summary, doc_tags, doc_date_time."
    )


IMAGE_MIME_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".jfif": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _prepare_image_base64(content, ext):
    if isinstance(content, str):
        content = content.encode("utf-8", errors="surrogateescape")

    mime_type = IMAGE_MIME_TYPES.get(ext)
    if mime_type:
        return base64.b64encode(content).decode("ascii"), mime_type

    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(content)) as src_img:
        img = ImageOps.exif_transpose(src_img).convert("RGB")
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=90)
        return base64.b64encode(out.getvalue()).decode("ascii"), "image/jpeg"


def execute_file_ai_generation(
    file_url,
    custom_prompt=None,
    provider_name=None,
    file_name=None,
    content=None,
    file_meta=None,
):
    meta = file_meta or {}
    if content is None:
        content, loaded_meta = get_file_content_with_meta(file_url)
        if not meta:
            meta = loaded_meta

    resolved_name = file_name or meta.get("file_name")
    ext = detect_file_extension(
        file_url=file_url,
        content=content,
        file_name=resolved_name,
        content_type=meta.get("content_type"),
    )
    is_image = ext in IMAGE_EXTENSIONS

    extracted_text = ""
    image_base64 = None
    image_mime_type = None

    try:
        extracted_text = extract_document_text(
            file_url,
            file_name=resolved_name,
            content=content,
            file_meta=meta,
        )
    except Exception as e:
        if is_image and content:
            image_base64, image_mime_type = _prepare_image_base64(content, ext)
        else:
            err_msg = get_clean_error_message(e)
            frappe.log_error(title="File Text Extraction Failed", message=err_msg)
            return {"error": f"{_('Text Extraction Failed')}: {err_msg}"}

    if not extracted_text and not image_base64:
        if is_image and content:
            image_base64, image_mime_type = _prepare_image_base64(content, ext)
        else:
            return {"error": _("No readable text could be extracted from this document.")}

    ai_provider = provider_name or get_default_ai_provider()
    if not ai_provider:
        frappe.throw(_("No enabled AI Provider found"))

    provider_doc = frappe.get_doc("Hns AI Provider", ai_provider)
    prompt_text = get_ai_prompt(custom_prompt)

    try:
        ai_response_text, usage_metadata = generate_with_provider(
            provider_doc,
            prompt_text,
            extracted_text[:15000] if extracted_text else "",
            image_base64=image_base64,
            mime_type=image_mime_type,
        )
        usage_data = dict(usage_metadata) if isinstance(usage_metadata, dict) else {}
        usage_data["ai_provider"] = provider_doc.name
        parsed_data = parse_ai_json_response(ai_response_text)
        parsed_data["_usage"] = usage_data
        parsed_data["_final_prompt"] = prompt_text
        return parsed_data
    except Exception as e:
        clean_err = get_clean_error_message(e)
        frappe.log_error(title="File AI Generation Failed", message=clean_err)
        return {"error": clean_err}


def apply_ai_metadata_to_file(doc, metadata, file_url=None, content=None, file_meta=None):
    title = metadata.get("title", "")
    summary = metadata.get("summary", "")
    tags = metadata.get("tags", [])
    date_val = metadata.get("date", "")
    usage_data = metadata.get("_usage", {})

    formatted_tags = ", ".join(tags) if isinstance(tags, list) else str(tags)
    url = file_url or doc.file_url
    formatted_dt = resolve_doc_datetime(
        url, ai_date_str=date_val, file_doc=doc, content=content, file_meta=file_meta
    )

    doc.doc_title = title
    doc.doc_short_summary = summary
    doc.doc_tags = formatted_tags
    doc.doc_datetime = to_naive_datetime(formatted_dt)
    doc.is_processed_with_ai = 1
    doc.token_usage = json.dumps(usage_data, indent=2) if usage_data else ""


def resolve_file_doc(file_source):
    if isinstance(file_source, BaseDocument):
        return file_source

    if isinstance(file_source, str):
        if frappe.db.exists("File", file_source):
            return frappe.get_doc("File", file_source)
        if frappe.db.exists("File", {"file_url": file_source}):
            return frappe.get_doc("File", {"file_url": file_source})

    return None


def process_file_with_ai(file_source, prompt=None, ai_provider=None, save=True):
    file_doc = resolve_file_doc(file_source)
    file_url = file_doc.file_url if file_doc else (file_source if isinstance(file_source, str) else None)

    if not file_url:
        return {"status": "Failed", "error": _("No file URL found")}

    raw_prompt = prompt or (file_doc.prompt if file_doc else None)
    selected_prompt = None
    if raw_prompt:
        selected_prompt = frappe.db.get_value("Hns AI Prompt", raw_prompt, "prompt") or raw_prompt

    effective_provider = ai_provider or (file_doc.get("ai_provider") if file_doc else None)
    file_name = file_doc.file_name if file_doc else None
    file_content, file_meta = get_file_content_with_meta(file_url)

    metadata = execute_file_ai_generation(
        file_url,
        custom_prompt=selected_prompt,
        provider_name=effective_provider,
        file_name=file_name,
        content=file_content,
        file_meta=file_meta,
    )
    final_prompt = metadata.get("_final_prompt", selected_prompt) if metadata else selected_prompt
    if not metadata or metadata.get("error"):
        error_message = metadata.get("error") if metadata else _("AI could not generate metadata")
        return {
            "status": "Failed",
            "error": error_message,
            "prompt": final_prompt
        }

    if file_doc:
        apply_ai_metadata_to_file(
            file_doc, metadata, file_url=file_url, content=file_content, file_meta=file_meta
        )
        if save and not file_doc.is_new():
            try:
                file_doc.flags.ignore_links = True
                file_doc.save(ignore_permissions=True)
            except Exception:
                file_doc.db_set({
                    "doc_title": file_doc.doc_title,
                    "doc_short_summary": file_doc.doc_short_summary,
                    "doc_tags": file_doc.doc_tags,
                    "doc_datetime": to_naive_datetime(file_doc.doc_datetime),
                    "token_usage": file_doc.token_usage,
                    "is_processed_with_ai": 1
                })
            frappe.db.commit()

    tags_result = (
        [t.strip() for t in file_doc.doc_tags.split(",") if t.strip()]
        if file_doc and file_doc.doc_tags
        else metadata.get("tags", [])
    )
    dt_result = (
        str(to_naive_datetime(file_doc.doc_datetime))
        if file_doc and file_doc.doc_datetime
        else str(resolve_doc_datetime(file_url, ai_date_str=metadata.get("date"), content=file_content, file_meta=file_meta))
    )
    usage_data = metadata.get("_usage", {})

    return {
        "status": "Success",
        "title": file_doc.doc_title if file_doc else metadata.get("title", ""),
        "summary": file_doc.doc_short_summary if file_doc else metadata.get("summary", ""),
        "tags": tags_result,
        "datetime": dt_result,
        "prompt": final_prompt,
        "usage": usage_data,
        "token_usage": file_doc.token_usage if file_doc else usage_data
    }


def should_auto_process_file(doc):
    if not doc.is_processed_with_ai:
        return False

    if doc.is_new():
        return True

    doc_before_save = doc.get_doc_before_save()
    if not doc_before_save:
        return True

    if doc.is_processed_with_ai and not doc_before_save.is_processed_with_ai:
        return True

    if doc.file_url != doc_before_save.file_url:
        return True

    return not doc.doc_title


def auto_process_file_with_ai(doc, method=None):
    try:
        if not should_auto_process_file(doc):
            return

        process_file_with_ai(doc, save=False)
    except Exception as e:
        frappe.log_error(title="Auto Process File AI Error", message=str(e))


@frappe.whitelist()
def process_file(file_name, prompt=None, ai_provider=None):
    return process_file_with_ai(file_name, prompt=prompt, ai_provider=ai_provider, save=True)
