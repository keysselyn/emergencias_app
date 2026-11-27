"""
hc_formato.py

Dibuja desde cero (vectorial, sin PDF de fondo) el formulario SNS
"Historia Clínica Sala de Emergencia" DEM-FOCEAS-001 Versión 02.

Toda la geometría (líneas, recuadros, casillas, posición y ancho de cada
etiqueta) fue medida sobre el formulario oficial, por lo que el resultado
coincide con el original. Lo único variable son los logos (hospital y
regional), que se reciben como rutas de imagen.

Tipografía: el original usa Geomanist. Si existen
  static/fonts/Geomanist-Regular.ttf y static/fonts/Geomanist-Bold.ttf
se usan; si no, se usa Helvetica ajustada al ancho exacto de cada etiqueta.

Coordenadas en puntos, origen ARRIBA-IZQUIERDA (como se ven en el papel).
"""

from __future__ import annotations

import os

from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

PAGE_W, PAGE_H = 612.0, 792.0
AZUL = (0.0, 0.329, 0.463)          # #005476 — color de todo el formulario
GROSOR = 0.6                         # grosor de líneas

TITULO = "Historia Clínica Sala de Emergencia"
CODIGO = "DEM-FOCEAS-001 Versión: 02"
APROBACION = "Fecha de aprobación: 20/6/2022"

TRIAJE_COLORES = [
    (399.8, (1.0, 0.0, 0.0)),
    (440.5, (1.0, 0.753, 0.0)),
    (481.2, (1.0, 1.0, 0.0)),
    (521.9, (0.0, 0.69, 0.314)),
    (562.6, (0.0, 0.69, 0.941)),
]

_fuentes = {"reg": "Helvetica", "bold": "Helvetica-Bold", "ttf": False}


def configurar_fuentes(static_folder: str) -> None:
    """Registra Geomanist si los TTF están disponibles (una sola vez)."""
    if _fuentes.get("_hecho"):
        return
    _fuentes["_hecho"] = True
    base = os.path.join(static_folder, "fonts")
    reg = os.path.join(base, "Geomanist-Regular.ttf")
    bold = os.path.join(base, "Geomanist-Bold.ttf")
    if os.path.isfile(reg):
        try:
            pdfmetrics.registerFont(TTFont("Geomanist", reg))
            _fuentes["reg"] = "Geomanist"
            _fuentes["ttf"] = True
            if os.path.isfile(bold):
                pdfmetrics.registerFont(TTFont("Geomanist-Bold", bold))
                _fuentes["bold"] = "Geomanist-Bold"
            else:
                _fuentes["bold"] = "Geomanist"
        except Exception:  # pragma: no cover - fuente corrupta
            pass


# ======================================================================
#   PRIMITIVAS
# ======================================================================
def _y(y: float) -> float:
    return PAGE_H - y


def hline(c, x0, x1, y, g=GROSOR):
    c.rect(x0, _y(y) - g, x1 - x0, g, stroke=0, fill=1)


def vline(x, y0, y1, c, g=GROSOR):
    c.rect(x, _y(y1), g, y1 - y0, stroke=0, fill=1)


def casilla(c, x, y, w=14.16, h=13.56):
    """Casilla vacía: (x, y) esquina superior izquierda exterior."""
    hline(c, x, x + w, y)
    hline(c, x, x + w, y + h - GROSOR)
    vline(x, y, y + h, c)
    vline(x + w - GROSOR, y, y + h, c)


def texto(c, s, x0, x1, base, size=7.5, bold=False, ajustar=True, alinear="izq"):
    """Escribe una etiqueta ocupando el mismo ancho que en el original."""
    font = _fuentes["bold"] if bold else _fuentes["reg"]
    w = pdfmetrics.stringWidth(s, font, size)
    escala = 100.0
    if ajustar and len(s) > 2 and w > 0:
        escala = max(80.0, min(120.0, (x1 - x0) / w * 100.0))
    t = c.beginText()
    t.setFont(font, size)
    t.setHorizScale(escala)
    real = w * escala / 100.0
    if alinear == "der":
        x = x1 - real
    elif alinear == "centro":
        x = (x0 + x1 - real) / 2
    else:
        x = x0
    t.setTextOrigin(x, _y(base))
    t.textOut(s)
    c.drawText(t)


def marco(c, top, bottom, titulo, tx0, tx1, tbase, linea_desde, muesca_y=None,
          lado_desde=None):
    """Recuadro de sección con su título interrumpiendo la línea superior."""
    hline(c, 22.6, 35.9, muesca_y if muesca_y is not None else top)
    hline(c, linea_desde, 590.0, top)
    hline(c, 22.6, 590.0, bottom)
    y0 = lado_desde if lado_desde is not None else top
    vline(22.0, y0, bottom + GROSOR, c)
    vline(589.4, y0 + GROSOR, bottom + GROSOR, c)
    texto(c, titulo, tx0, tx1, tbase, size=7.2, bold=True)


def _logo(c, ruta, x0, y0, x1, y1, alinear="izq"):
    """Dibuja un logo dentro de la caja (x0,y0)-(x1,y1) conservando proporción."""
    if not ruta or not os.path.isfile(ruta):
        return False
    try:
        img = ImageReader(ruta)
        iw, ih = img.getSize()
    except Exception:
        return False
    bw, bh = x1 - x0, y1 - y0
    k = min(bw / iw, bh / ih)
    w, h = iw * k, ih * k
    if alinear == "centro":
        x = x0 + (bw - w) / 2
    else:
        x = x0
    y = y0 + (bh - h) / 2
    c.drawImage(img, x, _y(y + h), w, h, mask="auto", preserveAspectRatio=True)
    return True


def _logo_texto_hospital(c, nombre):
    """Si el hospital no tiene logo, escribe su nombre con el estilo del original."""
    palabras = (nombre or "").upper().split()
    if not palabras:
        return
    c.saveState()
    c.setFillColorRGB(0.161, 0.659, 0.878)  # celeste del logo original
    texto(c, palabras[0], 30, 140, 31.0, size=8.2, ajustar=False)
    resto = " ".join(palabras[1:])
    # dos líneas como "MUNICIPAL / LOS CACAOS"
    if len(palabras) > 2:
        l1, l2 = palabras[1], " ".join(palabras[2:])
    else:
        l1, l2 = resto, ""
    for linea, base in ((l1, 44.0), (l2, 57.0)):
        if not linea:
            continue
        size = 13.5
        while size > 6 and pdfmetrics.stringWidth(linea, _fuentes["bold"], size) > 120:
            size -= 0.5
        texto(c, linea, 30, 150, base, size=size, bold=True, ajustar=False)
    c.restoreState()


# ======================================================================
#   PÁGINAS
# ======================================================================
def _pagina1(c, logo_hospital, logo_regional, nombre_hospital):
    # ---- Encabezado ----
    if not _logo(c, logo_hospital, 26.0, 20.9, 145.4, 61.1):
        _logo_texto_hospital(c, nombre_hospital)
    # Caja centrada en x=306.4 (centro del sello original); admite logos anchos
    _logo(c, logo_regional, 236.4, 11.8, 376.4, 64.5, alinear="centro")
    c.setFillColorRGB(*AZUL)
    texto(c, TITULO, 474.9, 586.2, 32.2, size=7.31, alinear="der")
    texto(c, CODIGO, 492.0, 584.3, 42.0, size=7.31, alinear="der")
    texto(c, APROBACION, 508.4, 585.1, 51.1, size=5.39, alinear="der")
    c.rect(22.2, _y(84.2), 567.6, 9.8, stroke=0, fill=1)

    # ---- Información general ----
    marco(c, 95.2, 175.6, "INFORMACIÓN GENERAL", 42.6, 123.6, 97.4, 135.5)
    hline(c, 81.2, 188.2, 121.2, 0.15)
    hline(c, 81.2, 188.2, 166.1, 0.15)
    vline(81.24, 121.2, 166.2, c, 0.12)
    vline(188.04, 121.2, 166.2, c, 0.12)
    texto(c, "No. de", 37.8, 58.5, 136.2)
    texto(c, "Expediente", 32.1, 67.6, 145.7)
    texto(c, "Clínico:", 37.5, 60.3, 155.4)
    texto(c, "Hora de Llegada:", 215.5, 269.1, 130.2)
    texto(c, "Hora de Clasificación:", 199.1, 267.1, 143.1)
    texto(c, "Hora de Fin de la", 216.1, 269.5, 155.0)
    texto(c, "Clasificación:", 227.6, 268.2, 163.9)
    for y in (128.9, 142.0, 162.8):
        hline(c, 274.2, 372.8, y)
    texto(c, "Fecha:", 471.5, 491.1, 115.9)
    hline(c, 494.8, 576.2, 115.0)
    texto(c, "Prioridad del Triaje", 446.6, 505.6, 129.7)
    for (x, rgb), num, cx in zip(
        TRIAJE_COLORES, ("I", "II", "III", "IV", "V"), (393.3, 433.1, 472.5, 512.0, 551.7)
    ):
        c.setFillColorRGB(*rgb)
        c.rect(x, _y(148.3), 13.7, 14.1, stroke=0, fill=1)
        c.setFillColorRGB(*AZUL)
        texto(c, num, cx - 5, cx + 5, 143.5, size=7.0, ajustar=False, alinear="centro")

    # ---- Información personal ----
    marco(c, 190.1, 405.0, "INFORMACIÓN PERSONAL", 41.4, 127.0, 192.3, 135.5)
    filas = [
        ("Nombre:", 32.0, 59.4, 215.1), ("Apodo:", 400.6, 424.3, 215.1),
        ("Sexo:", 31.0, 47.9, 232.3), ("Edad:", 114.8, 132.9, 232.3),
        ("Fecha de Nacimiento:", 221.2, 292.8, 232.3),
        ("Cédula/Pasaporte/ NUI:", 394.1, 469.1, 232.3),
        ("Aseguradora:", 32.6, 77.4, 250.5), ("NSS:", 212.6, 226.2, 250.5),
        ("Grupo Sanguíneo:", 410.8, 468.0, 250.5),
        ("Peso:", 32.5, 48.4, 268.7), ("Talla:", 114.8, 130.2, 268.7),
        ("Alérgico(a):", 213.6, 249.7, 268.2),
        ("Dirección:", 32.2, 63.1, 286.1),
        ("Nacionalidad:", 32.9, 78.1, 301.2), ("Teléfono:", 301.0, 331.5, 301.2),
        ("Vía de Llegada:", 32.9, 81.8, 317.2),
        ("Medios propios", 53.3, 103.1, 331.3), ("9-1-1", 53.1, 65.7, 347.5),
        ("CRUE", 53.0, 69.5, 363.7), ("Privada", 53.3, 75.4, 379.9),
        ("Ambulancia No.", 52.8, 101.6, 396.1),
        ("Paramédico:", 212.5, 251.2, 336.3), ("Acompañante:", 205.6, 252.1, 352.4),
        ("Parentesco:", 215.5, 251.5, 368.7), ("Teléfono:", 434.6, 464.3, 368.7),
        ("Dirección:", 219.8, 250.7, 384.9),
    ]
    for s, x0, x1, b in filas:
        texto(c, s, x0, x1, b)
    for x0, x1, y in [
        (62.9, 372.8, 214.3), (427.0, 576.2, 214.3),
        (50.8, 96.4, 232.6), (135.5, 188.2, 232.6), (295.3, 386.4, 232.6),
        (481.2, 576.2, 232.6),
        (80.0, 200.5, 250.8), (228.7, 400.0, 250.8), (481.2, 576.2, 250.8),
        (51.6, 92.4, 268.1), (135.8, 188.4, 268.1), (255.8, 576.2, 268.1),
        (67.8, 562.8, 284.3), (94.8, 295.4, 300.7), (334.7, 429.7, 300.7),
        (104.5, 140.8, 395.6),
        (255.8, 576.2, 335.5), (255.8, 576.2, 351.7), (255.8, 413.5, 367.9),
        (467.6, 576.2, 367.9), (255.8, 576.2, 384.1),
    ]:
        hline(c, x0, x1, y, 0.5 if y == 395.6 else GROSOR)
    for y in (322.5, 338.7, 354.9, 371.1, 387.3):
        casilla(c, 35.5, y)

    # ---- Motivos de la consulta ----
    marco(c, 418.0, 484.1, "MOTIVOS DE LA CONSULTA", 41.9, 132.2, 420.2, 135.5)
    motivos = [
        [("Cefalea", 51.2, 76.2), ("Tos", 110.1, 121.0), ("Palpitaciones", 170.1, 213.8),
         ("Hematemesis", 252.5, 296.7), ("Disuria", 345.8, 368.5), ("Melena", 412.1, 435.9)],
        [("Mareos", 51.5, 74.6), ("Epistaxis", 109.4, 135.4), ("Nauseas", 170.1, 196.0),
         ("Dolor torácico", 252.2, 296.8), ("Hematuria", 345.9, 377.7),
         ("Herida de arma blanca o arma de fuego", 411.1, 538.3)],
        [("Fiebre", 51.5, 70.7), ("Disnea", 108.3, 128.4), ("Vómitos", 169.9, 196.3),
         ("Dolor abdominal", 252.8, 305.2), ("Diarrea", 345.8, 367.1), ("Otro:", 410.4, 426.1)],
    ]
    for fila, ybox, base in zip(motivos, (430.0, 448.6, 467.2), (439.7, 457.4, 476.6)):
        for (s, x0, x1), xb in zip(fila, (32.3, 91.4, 154.0, 233.7, 326.9, 393.5)):
            casilla(c, xb, ybox)
            texto(c, s, x0, x1, base)
    hline(c, 440.5, 576.2, 480.8)

    # ---- Historia de la enfermedad actual ----
    marco(c, 501.8, 577.6, "HISTORIA DE LA ENFERMEDAD ACTUAL", 43.2, 168.6, 502.9, 188.0)
    for y in (519.6, 535.8, 548.4, 561.4):
        hline(c, 35.8, 576.2, y)

    # ---- Antecedentes ----
    marco(c, 592.1, 684.4, "ANTECEDENTES", 41.6, 91.3, 593.1, 94.8)
    for y in (609.8, 626.0, 642.2, 655.2):
        hline(c, 35.8, 576.2, y)
    texto(c, "Antecedentes Obstetricos:", 37.4, 121.9, 672.1)
    for xb, (s, x0, x1) in zip(
        (129.6, 159.0, 190.3, 221.9, 251.4),
        (("G", 146.4, 151.1), ("P", 177.8, 180.7), ("A", 207.3, 211.7),
         ("C", 238.3, 242.5), ("FUM", 267.8, 281.3)),
    ):
        casilla(c, xb, 663.3)
        texto(c, s, x0, x1, 672.1, ajustar=False)

    # ---- Origen de la enfermedad ----
    marco(c, 698.9, 745.8, "ORIGEN DE LA ENFERMEDAD", 47.6, 139.7, 701.1, 149.0)
    for xb, yb, s, x0, x1, b in [
        (35.5, 710.2, "Enfermedad general", 53.3, 117.4, 718.9),
        (148.8, 710.2, "Embarazo", 166.6, 197.4, 718.9),
        (260.8, 710.2, "Enfermedad Profesional", 278.2, 353.2, 718.9),
        (399.6, 710.2, "Violencia Intrafamiliar", 415.0, 482.9, 719.4),
        (35.5, 726.4, "Accidente de transito", 52.8, 120.7, 735.1),
        (148.8, 726.4, "Accidente Laboral", 166.1, 223.5, 735.1),
    ]:
        casilla(c, xb, yb)
        texto(c, s, x0, x1, b)
    texto(c, "Otro:", 274.8, 290.4, 735.1)
    hline(c, 295.3, 576.2, 739.3)


def _pagina2(c):
    c.setFillColorRGB(*AZUL)
    # ---- Signos vitales ----
    marco(c, 65.2, 112.1, "SIGNOS VITALES", 47.4, 101.3, 67.4, 108.4, muesca_y=61.2)
    for s, x0, x1, b in [
        ("TA:", 36.4, 46.8, 85.2), ("mmHg", 125.2, 146.5, 85.2), ("FC", 191.0, 199.0, 85.2),
        ("Lpm", 251.9, 264.9, 85.2), ("SaO2", 313.2, 329.5, 85.2), ("%", 376.7, 381.7, 85.7),
        ("Escala de Coma de Glasgow", 438.1, 529.4, 85.2),
        ("FR", 39.8, 46.6, 101.3), ("rpm", 101.3, 113.4, 101.3), ("Pulso", 128.2, 144.1, 101.4),
        ("FCF", 216.1, 226.7, 101.6), ("Temp.", 309.2, 327.4, 101.3), ("°C", 376.9, 382.9, 101.6),
        ("(O", 418.0, 425.2, 101.4), ("/4, V", 448.1, 463.1, 101.4),
        ("/5, M", 485.8, 501.7, 101.4), ("/6,", 524.9, 533.0, 101.4),
        ("/15)", 557.9, 568.7, 101.4),
    ]:
        texto(c, s, x0, x1, b, ajustar=len(s) > 3)
    texto(c, "/", 88.3, 93.0, 83.3, size=11, ajustar=False)
    for x0, x1, y in [
        (49.3, 122.0, 85.4), (201.6, 242.4, 85.4), (332.0, 372.8, 85.4),
        (49.3, 94.9, 101.6), (149.0, 201.7, 101.6), (228.7, 274.3, 101.6),
        (332.0, 372.8, 101.6),
    ]:
        hline(c, x0, x1, y)
    for x0, x1 in ((425.6, 447.7), (463.4, 485.4), (502.0, 524.6), (533.4, 557.6)):
        hline(c, x0, x1, 101.2, 0.45)

    # ---- Examen físico relevante ----
    marco(c, 136.3, 478.0, "EXAMEN FÍSICO RELEVANTE", 47.9, 138.5, 138.6, 149.0)
    etiquetas = [
        ("Aspecto General:", 23.8, 78.7, 160.8, (160.6, 173.5), 94.8),
        ("Cabeza:", 52.5, 77.4, 186.3, (186.6, 199.7), 81.2),
        ("Cuello:", 55.5, 76.9, 212.4, (212.6, 225.6), 81.2),
        ("Corazón:", 49.6, 77.5, 241.3, (241.4, 254.0), 81.2),
        ("Tórax:", 58.4, 77.3, 266.8, (267.0, 280.0), 81.2),
        ("Abdomen:", 44.2, 77.8, 294.1, (295.9, 311.9), 81.2),
        ("Genitales:", 45.6, 76.3, 325.6, (326.9, 341.9), 81.2),
        ("Pulmones:", 45.3, 77.1, 354.6, (354.8, 367.8), 81.2),
        ("Extremidades:", 31.1, 75.1, 380.5, (380.8,), 81.2),
        ("Ex. Neurológico:", 31.2, 82.7, 406.4, (393.7, 406.7, 419.6), 94.8),
        ("Tacto Rectal:", 37.0, 76.9, 432.4, (432.6, 445.6), 81.2),
        ("Tacto Vaginal:", 31.7, 76.0, 458.8, (458.5, 471.5), 81.2),
    ]
    for s, x0, x1, b, ys, xl in etiquetas:
        texto(c, s, x0, x1, b)
        for y in ys:
            hline(c, xl, 576.2, y)

    # ---- Exámenes de laboratorio e imágenes ----
    marco(c, 511.7, 731.1, "EXAMENES DE LABORATORIO E IMÁGENES", 58.7, 197.7, 516.0, 215.2)
    texto(c, "Laboratorios", 39.8, 79.0, 531.7)
    labs = [
        [("Hemograma", 53.3, 92.6), ("Glicemia", 124.4, 151.9), ("Urea", 205.9, 220.0),
         ("Creatinina", 278.3, 309.5), ("Ex Orina", 363.3, 388.7), ("TGO", 430.5, 445.0),
         ("TGP", 498.3, 510.8)],
        [("Troponinas", 52.9, 88.3), ("CK", 125.6, 134.8), ("CPK - MB", 205.2, 235.5),
         ("TP", 277.7, 285.3), ("TPT", 362.6, 374.4), ("INR", 430.9, 441.7),
         ("Gases arteriales", 498.3, 551.9)],
        [("Sodio", 53.0, 71.1), ("Potasio", 125.6, 147.8), ("Cloro", 204.0, 221.0),
         ("BHCG", 276.3, 294.5), ("Amilasa", 363.2, 387.2), ("Lipasa", 430.1, 449.0),
         ("Coprologico", 497.9, 538.1)],
    ]
    cols = (35.5, 108.1, 187.8, 256.2, 345.4, 413.2, 481.0)
    for fila, yb, base in zip(labs, (542.4, 558.6, 574.8), (551.1, 567.3, 583.6)):
        for (s, x0, x1), xb in zip(fila, cols):
            if xb == 256.2:
                casilla(c, xb, yb, 18.4, 13.56)
            else:
                casilla(c, xb, yb)
            texto(c, s, x0, x1, base, ajustar=len(s) > 3)
    casilla(c, 35.5, 591.6)
    texto(c, "Tipificacion", 51.0, 86.9, 600.7)
    casilla(c, 108.1, 591.6)
    texto(c, "Otros:", 125.6, 144.2, 600.3)
    hline(c, 149.0, 440.6, 600.6)

    texto(c, "Imágenes", 39.8, 70.5, 616.7)
    for xb, s, x0, x1 in [(35.5, "EKG", 53.3, 65.2), (108.1, "Rayos X", 123.9, 148.3),
                          (187.8, "Sonografía", 205.3, 239.0), (256.2, "TAC", 277.8, 290.5)]:
        if xb == 256.2:
            casilla(c, xb, 627.4, 18.4, 13.56)
        else:
            casilla(c, xb, 627.4)
        texto(c, s, x0, x1, 636.1)
    texto(c, "Indicar parte del cuerpo:", 328.4, 406.0, 636.1)
    hline(c, 413.4, 576.2, 636.3)
    casilla(c, 35.5, 643.6)
    texto(c, "Otras:", 53.0, 70.8, 652.3)
    hline(c, 81.2, 576.2, 652.5)
    texto(c, "Diagnósticos", 39.8, 79.9, 680.0)
    for y in (692.2, 708.4, 724.6):
        hline(c, 35.8, 576.2, y)


def _pagina3(c):
    c.setFillColorRGB(*AZUL)
    # ---- Manejo y medicación ----
    marco(c, 52.1, 129.9, "MANEJO Y MEDICACIÓN DE EMERGENCIA", 36.6, 172.1, 54.8, 175.0)
    for y in (81.3, 97.5, 113.7):
        hline(c, 35.8, 576.2, y)

    # ---- Procedimientos y/o destino ----
    marco(c, 144.4, 320.7, "PROCEDIMIENTOS Y/O DESTINO", 40.2, 143.9, 146.0, 148.5)
    for xb, s, x0, x1 in [(35.5, "Sutura", 53.0, 72.0), (108.1, "Inmovilización", 124.5, 169.3),
                          (184.0, "Reanimación", 201.1, 241.3),
                          (253.7, "Nebulización", 271.5, 312.2),
                          (345.4, "Observación", 361.0, 401.2)]:
        casilla(c, xb, 155.7)
        texto(c, s, x0, x1, 164.4)
    casilla(c, 35.5, 171.5)
    texto(c, "Otros:", 53.6, 72.2, 179.8)
    hline(c, 81.2, 295.4, 183.7)
    texto(c, "Interconsulta", 39.8, 79.7, 196.4)
    casilla(c, 35.5, 203.1)
    texto(c, "No", 53.3, 62.1, 211.8, ajustar=False)
    casilla(c, 108.1, 203.1)
    texto(c, "Si", 125.6, 130.1, 211.8, ajustar=False)
    texto(c, "Especialidad:", 167.5, 208.1, 211.8)
    hline(c, 215.2, 576.2, 211.1)
    texto(c, "Especialista:", 51.5, 88.3, 228.0)
    for y in (227.3, 241.3, 255.3):
        hline(c, 94.8, 576.2, y)
    texto(c, "Destino", 39.8, 62.9, 274.4)
    for xb, s, x0, x1 in [(35.5, "Admitido", 52.8, 82.1), (108.1, "Fallecido", 124.3, 152.1),
                          (187.8, "Fuga", 205.5, 220.0), (256.2, "Alta", 278.5, 290.1),
                          (345.4, "Alta a Petición", 362.7, 406.9)]:
        if xb == 256.2:
            casilla(c, xb, 285.1, 18.4, 13.56)
        else:
            casilla(c, xb, 285.1)
        texto(c, s, x0, x1, 293.8)
    casilla(c, 35.5, 301.3)
    texto(c, "Referido a:", 53.3, 86.7, 310.0)
    hline(c, 94.8, 576.2, 314.2)

    # ---- Observaciones ----
    texto(c, "Observaciones y Comentario Final", 24.0, 132.9, 337.9)
    for i in range(18):
        hline(c, 22.2, 576.2, 349.9 + i * 19.27)

    # ---- Firmas ----
    for x0, x1 in ((22.2, 149.2), (162.6, 310.6), (332.0, 454.2), (467.6, 589.8)):
        hline(c, x0, x1, 728.8)
    texto(c, "Médico Tratante", 58.7, 111.0, 737.5)
    texto(c, "Firma del Médico", 205.3, 260.4, 737.5)
    texto(c, "Exequátur", 375.5, 406.7, 737.5)
    texto(c, "Firma del Paciente o", 492.1, 556.0, 739.3)
    texto(c, "Acompañante", 504.1, 549.2, 749.0)


def dibujar_formulario(c, pagina: int, logo_hospital=None, logo_regional=None,
                       nombre_hospital=""):
    """Dibuja la página 1, 2 o 3 del formulario en blanco sobre el canvas."""
    c.saveState()
    c.setFillColorRGB(*AZUL)
    c.setStrokeColorRGB(*AZUL)
    if pagina == 1:
        _pagina1(c, logo_hospital, logo_regional, nombre_hospital)
    elif pagina == 2:
        _pagina2(c)
    else:
        _pagina3(c)
    c.restoreState()
