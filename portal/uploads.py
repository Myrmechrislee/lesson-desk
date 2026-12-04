"""Validated photos and documents shared by homework and announcements."""

from io import BytesIO
from pathlib import Path
from tempfile import SpooledTemporaryFile
from zipfile import BadZipFile, ZipFile
import codecs

from bson import Binary
from flask import request
from gridfs import GridFSBucket
from PIL import Image, ImageOps, UnidentifiedImageError
from pillow_heif import register_heif_opener
from werkzeug.utils import secure_filename

from .core import Problem

MAX_PHOTO_BYTES = 8 * 1024 * 1024
MAX_HOMEWORK_BYTES = 500 * 1024 * 1024
MAX_HOMEWORK_FILES = 100
INLINE_BYTES = 1024 * 1024
MAX_PIXELS = 40_000_000
FILE_ACCEPT = "image/jpeg,image/png,image/webp,image/heic,image/heif,.heic,.heif,.pdf,.doc,.docx,.txt"
register_heif_opener()


def selected_uploads(*fields, required=True):
    uploads = [upload for field in fields for upload in request.files.getlist(field) if upload.filename]
    if len(uploads) > 5 or (required and not uploads):
        raise Problem("Choose one to five photos or documents." if required else "Choose up to five photos or documents.")
    return [prepare_attachment(upload) for upload in uploads]



def stream_size(stream):
    stream.seek(0, 2)
    size = stream.tell()
    stream.seek(0)
    return size


def prepare_photo(upload, *, max_bytes=MAX_PHOTO_BYTES, output_stream=None):
    if stream_size(upload.stream) > max_bytes:
        raise Problem("Each photo or document must be 8 MB or smaller.", 413)
    try:
        with Image.open(upload.stream, formats=("JPEG", "PNG", "WEBP", "HEIF")) as image:
            if image.width * image.height > MAX_PIXELS:
                raise Problem("Choose a photo with 40 megapixels or fewer.")
            ImageOps.exif_transpose(image, in_place=True)
            image.thumbnail((2200, 2200), Image.Resampling.LANCZOS)
            output = Image.new("RGB", image.size, "white")
            rgba = image.convert("RGBA")
            output.paste(rgba, mask=rgba.getchannel("A"))
            buffer = output_stream if output_stream is not None else BytesIO()
            output.save(buffer, format="JPEG", quality=88, optimize=True)
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError, RuntimeError):
        raise Problem("Upload a readable JPEG, PNG, WebP, or HEIC photo.") from None
    if output_stream is not None:
        buffer.seek(0)
        return None
    return Binary(buffer.getvalue())


def selected_homework_uploads(*fields, required=True):
    uploads = [upload for field in fields for upload in request.files.getlist(field) if upload.filename]
    if len(uploads) > MAX_HOMEWORK_FILES or (required and not uploads):
        raise Problem("Choose up to 100 photos or documents." if not required else "Choose one to 100 photos or documents.")
    contents, total = [], 0
    try:
        for upload in uploads:
            size = stream_size(upload.stream)
            total += size
            if size > MAX_HOMEWORK_BYTES or total > MAX_HOMEWORK_BYTES:
                raise Problem("Keep each homework upload to 500 MB total.", 413)
            contents.append(prepare_homework_attachment(upload, size))
    except Exception:
        for content in contents:
            if content.get("owned_stream"):
                content["stream"].close()
        raise
    return contents


def prepare_homework_attachment(upload, upload_size):
    extension = Path(upload.filename).suffix.lower()
    filename = (secure_filename(Path(upload.filename).stem)[:160] or "homework-file") + extension
    if extension not in {".pdf", ".doc", ".docx", ".txt"}:
        output = SpooledTemporaryFile(max_size=INLINE_BYTES)
        try:
            prepare_photo(upload, max_bytes=MAX_HOMEWORK_BYTES, output_stream=output)
            size = stream_size(output)
            result = {"filename": str(Path(filename).with_suffix(".jpg")), "mimetype": "image/jpeg",
                      "size": size, "upload_size": upload_size}
            if size <= INLINE_BYTES:
                result["data"] = Binary(output.read())
                output.close()
            else:
                result.update(stream=output, owned_stream=True)
            return result
        except Exception:
            output.close()
            raise
    stream = upload.stream
    head = stream.read(8)
    stream.seek(0)
    valid = bool(upload_size)
    mimetype = "application/octet-stream"
    if extension == ".pdf":
        valid = head.startswith(b"%PDF-")
        mimetype = "application/pdf"
    elif extension == ".doc":
        valid = head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
        mimetype = "application/msword"
    elif extension == ".docx":
        try:
            with ZipFile(stream) as archive:
                valid = {"[Content_Types].xml", "word/document.xml"}.issubset(archive.namelist())
        except (BadZipFile, OSError, ValueError):
            valid = False
        mimetype = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    elif extension == ".txt":
        decoder = codecs.getincrementaldecoder("utf-8")()
        try:
            while chunk := stream.read(1024 * 1024):
                if b"\x00" in chunk:
                    valid = False
                    break
                decoder.decode(chunk)
            decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            valid = False
        mimetype = "text/plain"
    stream.seek(0)
    if not valid:
        raise Problem("Choose a readable PDF, Word document (.doc or .docx), UTF-8 text file, or photo.")
    result = {"filename": filename, "mimetype": mimetype, "size": upload_size, "upload_size": upload_size}
    if upload_size <= INLINE_BYTES:
        result["data"] = Binary(stream.read())
    else:
        result["stream"] = stream
    return result


def homework_bucket(database):
    return GridFSBucket(database, bucket_name="homework_blobs")


def homework_data(item, database, *, max_bytes=None):
    if "data" in item:
        data = item["data"]
        if max_bytes is not None and len(data) > max_bytes:
            raise Problem("This homework file is too large to add to the whiteboard.", 413)
        return data
    if max_bytes is not None and item.get("size", 0) > max_bytes:
        raise Problem("This homework file is too large to add to the whiteboard.", 413)
    with homework_bucket(database).open_download_stream(item["blob_id"]) as stream:
        data = stream.read(max_bytes + 1 if max_bytes is not None else -1)
    if max_bytes is not None and len(data) > max_bytes:
        raise Problem("This homework file is too large to add to the whiteboard.", 413)
    return data


def prepare_attachment(upload):
    extension = Path(upload.filename).suffix.lower()
    filename = (secure_filename(Path(upload.filename).stem)[:160] or "homework-file") + extension
    if extension not in {".pdf", ".doc", ".docx", ".txt"}:
        return {"filename": str(Path(filename).with_suffix(".jpg")), "mimetype": "image/jpeg", "data": prepare_photo(upload)}
    data = upload.stream.read(MAX_PHOTO_BYTES + 1)
    if len(data) > MAX_PHOTO_BYTES:
        raise Problem("Each photo or document must be 8 MB or smaller.", 413)
    valid = bool(data)
    mimetype = "application/octet-stream"
    if extension == ".pdf":
        valid = data.startswith(b"%PDF-")
        mimetype = "application/pdf"
    elif extension == ".doc":
        valid = data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
        mimetype = "application/msword"
    elif extension == ".docx":
        try:
            with ZipFile(BytesIO(data)) as archive:
                valid = {"[Content_Types].xml", "word/document.xml"}.issubset(archive.namelist())
        except (BadZipFile, OSError, ValueError):
            valid = False
        mimetype = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    elif extension == ".txt":
        try:
            data.decode("utf-8")
            valid = valid and b"\x00" not in data
        except UnicodeDecodeError:
            valid = False
        mimetype = "text/plain"
    if not valid:
        raise Problem("Choose a readable PDF, Word document (.doc or .docx), UTF-8 text file, or photo.")
    return {"filename": filename, "mimetype": mimetype, "data": Binary(data)}

