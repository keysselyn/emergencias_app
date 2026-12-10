"""Procesa la imagen de la rúbrica del médico: quita el fondo y la recorta."""
from io import BytesIO

MAX_BYTES = 8 * 1024 * 1024  # archivo subido
ANCHO_MAX, ALTO_MAX = 900, 300


class RubricaError(ValueError):
    pass


def procesar(data: bytes) -> bytes:
    """Devuelve un PNG con tinta oscura sobre fondo transparente, recortado."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    if not data:
        raise RubricaError("No se recibió ninguna imagen.")
    if len(data) > MAX_BYTES:
        raise RubricaError("La imagen pesa más de 8 MB.")
    try:
        img = Image.open(BytesIO(data))
        img = ImageOps.exif_transpose(img)
        img.load()
    except (UnidentifiedImageError, OSError):
        raise RubricaError("El archivo no es una imagen válida (use JPG o PNG).")

    # Fondo transparente de un PNG → blanco
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        fondo = Image.new("RGBA", img.size, (255, 255, 255, 255))
        img = Image.alpha_composite(fondo, img)
    gris = ImageOps.autocontrast(img.convert("L"), cutoff=1)

    # Lo claro (papel) se vuelve transparente; lo oscuro (tinta) se conserva
    umbral = 170
    alfa = gris.point(lambda v: 0 if v >= umbral else min(255, int((umbral - v) * 255 / 90)))
    caja = alfa.getbbox()
    if not caja:
        raise RubricaError("No se encontró la firma en la imagen. Use fondo blanco y tinta oscura.")
    m = 6
    caja = (max(0, caja[0] - m), max(0, caja[1] - m),
            min(alfa.width, caja[2] + m), min(alfa.height, caja[3] + m))
    alfa = alfa.crop(caja)
    if alfa.width < 20 or alfa.height < 8:
        raise RubricaError("La firma es demasiado pequeña. Tome la foto más de cerca.")

    tinta = Image.new("RGBA", alfa.size, (20, 30, 90, 0))
    tinta.putalpha(alfa)
    tinta.thumbnail((ANCHO_MAX, ALTO_MAX), Image.LANCZOS)
    out = BytesIO()
    tinta.save(out, "PNG", optimize=True)
    return out.getvalue()
