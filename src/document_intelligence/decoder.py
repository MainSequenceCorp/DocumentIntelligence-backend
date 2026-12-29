"""Isolated binary decoder. Run as a fresh interpreter with stdin/stdout pipes only."""

import base64
import ctypes
import errno
import io
import json
import math
import resource
import sys
import unicodedata
import warnings
from hashlib import sha256


def confine():
    resource.setrlimit(resource.RLIMIT_CPU, (15, 16))
    resource.setrlimit(resource.RLIMIT_AS, (768 * 1024**2, 768 * 1024**2))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.restype = ctypes.c_void_p
    ctx = ctypes.c_void_p(lib.seccomp_init(0x7FFF0000))
    if not ctx:
        raise RuntimeError()
    for name in (
        b"socket",
        b"socketpair",
        b"connect",
        b"ptrace",
        b"execve",
        b"execveat",
        b"io_uring_setup",
    ):
        nr = lib.seccomp_syscall_resolve_name(name)
        if nr >= 0 and lib.seccomp_rule_add(ctx, 0x50000 | errno.EPERM, nr, 0):
            raise RuntimeError()
    if lib.seccomp_load(ctx):
        raise RuntimeError()


def decode(raw, options):
    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = 25_000_000
    warnings.simplefilter("error", Image.DecompressionBombWarning)
    mode = options["mode"]
    pdf = None
    if raw.startswith(b"%PDF-"):
        import pypdf

        pdf = pypdf.PdfReader(io.BytesIO(raw), strict=True)
        if (
            not raw.rstrip().endswith(b"%%EOF")
            or pdf.is_encrypted
            or not 1 <= len(pdf.pages) <= 100
        ):
            raise ValueError()
        if any(k in pdf.root_object for k in ("/OpenAction", "/AA", "/AcroForm", "/AF")):
            raise ValueError()
        if any(k in pdf.root_object.get("/Names", {}) for k in ("/JavaScript", "/EmbeddedFiles")):
            raise ValueError()
        if any(
            "/AA" in p
            or any(
                any(k in a.get_object() for k in ("/A", "/AA", "/FS", "/RichMediaContent"))
                for a in p.get("/Annots", [])
            )
            for p in pdf.pages
        ):
            raise ValueError()
        count = len(pdf.pages)
        media = "application/pdf"
    else:
        image = Image.open(io.BytesIO(raw), formats=("JPEG", "PNG"))
        if getattr(image, "n_frames", 1) != 1 or image.width * image.height > 25_000_000:
            raise ValueError()
        media = Image.MIME[image.format]
        image = ImageOps.exif_transpose(image).convert("RGB")
        image.load()
        count = 1
    result = dict(media_type=media, page_count=count)
    if mode == "inspect":
        return result
    if mode == "text":
        texts = []
        left = 200_000
        for page in pdf.pages:
            text = (
                unicodedata.normalize("NFC", page.extract_text())
                .replace("\r\n", "\n")
                .replace("\r", "\n")
            )
            left -= len(text)
            if left < 0:
                raise ValueError()
            texts.append(text)
        result["texts"] = texts
        result["decoder"] = "pypdf/" + pypdf.__version__
        return result
    if mode == "images" and count > 8:
        raise ValueError()
    if pdf:
        import pypdfium2 as pdfium

        render = pdfium.PdfDocument(raw)
        if len(render) != count:
            raise ValueError()
    pages = [options["page"] - 1] if mode == "crop" else range(count)
    if mode == "digests":
        pages = [i - 1 for i in options["pages"]]
    result["renders"] = {}
    result["images"] = []
    total = 0
    for i in pages:
        if pdf:
            page = render[i]
            w, h = page.get_size()
            if min(w, h) < 1 or max(w, h) > 50_000:
                raise ValueError()
            image = page.render(scale=min(2, 2000 / max(w, h))).to_pil().convert("RGB")
        if mode in ("digests", "crop"):
            result["renders"][i + 1] = dict(
                width=image.width,
                height=image.height,
                digest=sha256(image.tobytes()).hexdigest(),
                transform="upright-rgb@1",
            )
            if mode == "digests":
                continue
        if mode == "crop":
            x, y, r, b = options["bbox"]
            image = image.crop(
                (
                    int(x * image.width),
                    int(y * image.height),
                    math.ceil(r * image.width),
                    math.ceil(b * image.height),
                )
            )
        buf = io.BytesIO()
        image.save(buf, "PNG")
        data = buf.getvalue()
        total += len(data)
        if len(data) > 4 * 1024**2 or total > 16 * 1024**2:
            raise ValueError()
        result["images"].append(base64.b64encode(data).decode())
    return result


if __name__ == "__main__":
    try:
        confine()
        data = sys.stdin.buffer.read(16 * 1024**2 + 1)
        if not 0 < len(data) <= 16 * 1024**2:
            raise ValueError()
        print(json.dumps(decode(data, json.loads(sys.argv[1]))))
    except Exception:
        sys.exit(2)
