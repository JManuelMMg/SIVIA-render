"""
Documentos que genera la plataforma a partir de las órdenes turnadas (todos editables):

  oficio(c, id)            Oficio de turnado (.docx): se dirige a la dependencia con folio, falla, ubicación, foto
                           de evidencia, acción solicitada, plazo y firma de quien turnó.
  constancia(c, id)        Constancia de atención (.docx): solo para órdenes resueltas; fechas, días que tardó,
                           si cumplió el plazo y el historial de la bitácora.
  por_dependencia(c, ...)  Reporte de un periodo (.docx): resumen por dependencia y lista de órdenes.
  csv_ordenes(c, ...)      Exportación de las órdenes (.csv en UTF-8 con BOM, se abre directo en Excel).

Los textos del encabezado se ajustan con variables de entorno, sin tocar el código:
  OFICIO_EMISOR (área que turna), OFICIO_LUGAR (ciudad del oficio), OFICIO_CARGO (cargo de quien firma).
"""
import csv
import io
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

LOCAL = timezone(timedelta(hours=-6))                       # hora del centro de México, sin horario de verano
EMISOR = os.environ.get("OFICIO_EMISOR", "Coordinación de Inspección Preventiva · SIVIA")
LUGAR = os.environ.get("OFICIO_LUGAR", "")
CARGO = os.environ.get("OFICIO_CARGO", "Operador de la plataforma SIVIA")
ESTADOS = {"asignada": "Asignada", "en_atencion": "En atención", "resuelta": "Resuelta", "descartada": "Descartada",
           "pendiente": "Pendiente"}
MESES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
         "noviembre", "diciembre")
CAMPOS = ("id", "folio", "candidato_id", "hallazgo", "dependencia", "severidad", "plazo_dias", "accion", "ubicacion",
          "notas", "descripcion", "estado", "prioridad", "creada_por", "creada_en", "actualizada_en", "institucion",
          "lat", "lng", "imagen", "confianza", "clase", "turno_nombre", "atencion_en", "resuelta_en")
CONSULTA = (
    "SELECT o.id, o.folio, o.candidato_id, o.hallazgo, o.dependencia, o.severidad, coalesce(o.plazo_dias, 15), "
    "o.accion, o.ubicacion, o.notas, o.explicacion, o.estado, o.prioridad, o.creada_por, o.creada_en, o.actualizada_en, "
    "i.nombre, coalesce(o.lat, i.lat), coalesce(o.lng, i.lng), o.imagen, k.confianza, k.clase, u.nombre, "
    "(SELECT min(e.fecha) FROM eventos e WHERE e.tabla = 'ordenes' AND e.registro = o.id AND e.estado = 'en_atencion'), "
    "(SELECT max(e.fecha) FROM eventos e WHERE e.tabla = 'ordenes' AND e.registro = o.id AND e.estado = 'resuelta') "
    "FROM ordenes o LEFT JOIN instituciones i ON i.id = o.institucion_id "
    "LEFT JOIN candidatos k ON k.id = o.candidato_id LEFT JOIN usuarios u ON u.correo = o.creada_por "
    "WHERE o.candidato_id IS NOT NULL")


class ErrorReporte(Exception):
    def __init__(self, mensaje, codigo=400):
        super().__init__(mensaje)
        self.codigo = codigo


# ---------------------------------------------------------------------------------------------- datos
def _ordenes(c, extra="", params=()):
    return [dict(zip(CAMPOS, f)) for f in c.execute(CONSULTA + extra + " ORDER BY o.creada_en", params).fetchall()]


def orden(c, oid, dependencia=None):
    """Una orden turnada; con `dependencia` solo la devuelve si es de esa dependencia (rol dependencia)."""
    filas = _ordenes(c, " AND o.id = %s" + (" AND o.dependencia = %s" if dependencia else ""),
                     (oid, dependencia) if dependencia else (oid,))
    if not filas:
        raise ErrorReporte("no encontré esa orden", 404)
    return filas[0]


def historial(c, oid):
    return c.execute("SELECT fecha, estado, usuario, nota FROM eventos WHERE tabla = 'ordenes' AND registro = %s "
                     "ORDER BY fecha, id", (oid,)).fetchall()


def limite(o):
    return o["creada_en"] + timedelta(days=o["plazo_dias"])


def dias(desde, hasta):
    return round((hasta - desde).total_seconds() / 86400, 1)


def fecha_larga(d):
    d = d.astimezone(LOCAL)
    return f"{d.day} de {MESES[d.month - 1]} de {d.year}"


def fecha_corta(d):
    return d.astimezone(LOCAL).strftime("%d/%m/%Y %H:%M") if d else ""


def foto(o, web_img, cliente_s3=None, bucket=None, c=None):
    """Bytes JPEG de la evidencia: copia local del tablero o, si la cámara la subió, el bucket."""
    archivo = o.get("imagen")
    if not archivo or "/" in archivo or "\\" in archivo or ".." in archivo:
        return None
    local = Path(web_img) / archivo
    if local.is_file():
        return local.read_bytes()
    if cliente_s3 and c is not None:
        fila = c.execute("SELECT bucket_key FROM imagenes WHERE archivo = %s", (archivo,)).fetchone()
        if fila and fila[0]:
            try:
                return cliente_s3.get_object(Bucket=bucket, Key=fila[0])["Body"].read()
            except Exception:
                return None
    return None


# ---------------------------------------------------------------------------------------------- Word
def _doc(horizontal=False):
    from docx import Document
    from docx.enum.section import WD_ORIENT
    from docx.shared import Cm, Pt
    d = Document()
    s = d.sections[0]
    if horizontal:
        s.orientation = WD_ORIENT.LANDSCAPE
        s.page_width, s.page_height = s.page_height, s.page_width
    s.left_margin = s.right_margin = Cm(2.2)
    s.top_margin, s.bottom_margin = Cm(1.4), Cm(1.4)
    est = d.styles["Normal"]
    est.font.name, est.font.size = "Arial", Pt(10.5)
    est.paragraph_format.space_after = Pt(4)
    return d


def _p(d, texto="", negrita=False, tam=None, alin=None, color=None, despues=None, cursiva=False):
    from docx.shared import Pt, RGBColor
    p = d.add_paragraph()
    if texto:
        r = p.add_run(texto)
        r.bold, r.italic = negrita, cursiva
        if tam:
            r.font.size = Pt(tam)
        if color:
            r.font.color.rgb = RGBColor.from_string(color)
    if alin is not None:
        p.alignment = alin
    if despues is not None:
        p.paragraph_format.space_after = Pt(despues)
    return p


def _encabezado(d, logo, derecha):
    """Logo a la izquierda y datos del documento a la derecha (tabla sin bordes)."""
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Cm, Pt
    t = d.add_table(rows=1, cols=2)
    t.autofit = False
    izq, der = t.rows[0].cells
    izq.width, der.width = Cm(4.5), Cm(12.1)
    if logo and Path(logo).is_file():
        izq.paragraphs[0].add_run().add_picture(str(logo), width=Cm(2.3))
    p = der.paragraphs[0]
    p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    for i, (txt, neg) in enumerate(derecha):
        if i:
            p = der.add_paragraph()
            p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        r = p.add_run(txt)
        r.bold = neg
        r.font.size = Pt(10)
        p.paragraph_format.space_after = Pt(0)
    _p(d, despues=2)


def _bordes(tabla, color="9AA5B1"):
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    tbl = tabla._tbl
    pr = tbl.tblPr
    b = OxmlElement("w:tblBorders")
    for lado in ("top", "left", "bottom", "right", "insideH", "insideV"):
        e = OxmlElement(f"w:{lado}")
        e.set(qn("w:val"), "single")
        e.set(qn("w:sz"), "4")
        e.set(qn("w:color"), color)
        b.append(e)
    pr.append(b)


def _sombra(celda, color):
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    s = OxmlElement("w:shd")
    s.set(qn("w:val"), "clear")
    s.set(qn("w:fill"), color)
    celda._tc.get_or_add_tcPr().append(s)


def _tabla_datos(d, filas, ancho_etiqueta=5.0, ancho_valor=11.6):
    """Tabla de dos columnas: etiqueta (sombreada) y valor."""
    from docx.shared import Cm, Pt
    t = d.add_table(rows=0, cols=2)
    t.autofit = False
    _bordes(t)
    for etiqueta, valor in filas:
        a, b = t.add_row().cells
        a.width, b.width = Cm(ancho_etiqueta), Cm(ancho_valor)
        _sombra(a, "E6F0F2")
        ra = a.paragraphs[0].add_run(etiqueta)
        ra.bold, ra.font.size = True, Pt(9.5)
        rb = b.paragraphs[0].add_run(str(valor if valor not in (None, "") else "—"))
        rb.font.size = Pt(9.5)
    _p(d, despues=2)
    return t


def _tabla_lista(d, cabecera, filas, anchos):
    from docx.shared import Cm, Pt
    t = d.add_table(rows=1, cols=len(cabecera))
    t.autofit = False
    _bordes(t)
    for celda, txt, w in zip(t.rows[0].cells, cabecera, anchos):
        celda.width = Cm(w)
        _sombra(celda, "0B1F3A")
        r = celda.paragraphs[0].add_run(txt)
        r.bold, r.font.size = True, Pt(9)
        from docx.shared import RGBColor
        r.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
    for fila in filas:
        celdas = t.add_row().cells
        for celda, txt, w in zip(celdas, fila, anchos):
            celda.width = Cm(w)
            r = celda.paragraphs[0].add_run(str(txt if txt not in (None, "") else "—"))
            r.font.size = Pt(8.5)
    return t


def _ubicacion(o):
    partes = []
    if o["institucion"]:
        partes.append(f"Cerca de {o['institucion'].title()}")
    if o["ubicacion"]:
        partes.append(o["ubicacion"])
    return ". ".join(partes) or "Vía pública"


def _coordenadas(o):
    if o["lat"] is None:
        return ""
    return f"{o['lat']:.6f}, {o['lng']:.6f}"


def _origen(o):
    fuente = "cámara de vehículo" if (o["candidato_id"] or "").startswith("cam_") else "fotografía de calle"
    conf = f", confianza del modelo {o['confianza']:.0%}" if o["confianza"] else ""
    return f"Detectado por el modelo YOLO11s v9 en {fuente}{conf}; validado por personal operativo."


def _firma(d, nombre, cargo, alin=None):
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    alin = WD_ALIGN_PARAGRAPH.CENTER if alin is None else alin
    bloque = [_p(d, "A T E N T A M E N T E", negrita=True, alin=alin, despues=18),
              _p(d, "_______________________________", alin=alin, despues=0),
              _p(d, nombre, negrita=True, alin=alin, despues=0)]
    for p in bloque:                                  # la firma no se parte entre páginas
        p.paragraph_format.keep_with_next = True
    _p(d, cargo, alin=alin, despues=0)


def _bytes(d):
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def oficio(c, oid, logo=None, web_img=".", cliente_s3=None, bucket=None, dependencia=None, ahora=None):
    """Oficio de turnado de una orden a su dependencia."""
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Cm
    o = orden(c, oid, dependencia)
    ahora = ahora or datetime.now(timezone.utc)
    anio = o["creada_en"].astimezone(LOCAL).year
    d = _doc()
    lugar = f"{LUGAR}, a " if LUGAR else ""
    _encabezado(d, logo, [(EMISOR, True), (f"Oficio No. SIVIA/{o['folio']}/{anio}", True),
                          (f"{lugar}{fecha_larga(o['creada_en'])}", False),
                          ("Asunto: turnado de orden de trabajo", True)])
    _p(d, f"TITULAR DE {o['dependencia'].upper()}", negrita=True, despues=0)
    _p(d, "P R E S E N T E", negrita=True, despues=10)
    _p(d, f"Por medio del presente se turna a esa dependencia la orden de trabajo {o['folio']}, generada por el "
          f"Sistema Inteligente de Vigilancia de Infraestructura y Anomalías (SIVIA) a partir de una inspección "
          f"preventiva y validada por personal operativo, para que sea atendida en un plazo de {o['plazo_dias']} días "
          f"naturales, es decir, a más tardar el {fecha_larga(limite(o))}.", alin=WD_ALIGN_PARAGRAPH.JUSTIFY)
    _tabla_datos(d, [
        ("Folio", o["folio"]),
        ("Falla detectada", o["hallazgo"]),
        ("Severidad", (o["severidad"] or "").capitalize()),
        ("Ubicación", _ubicacion(o)),
        ("Coordenadas", _coordenadas(o)),
        ("Descripción", o["descripcion"]),
        ("Acción solicitada", o["accion"]),
        ("Notas para la cuadrilla", o["notas"]),
        ("Origen del hallazgo", _origen(o)),
        ("Fecha de turnado", fecha_corta(o["creada_en"])),
        ("Fecha límite de atención", fecha_larga(limite(o))),
    ])
    img = foto(o, web_img, cliente_s3, bucket, c)
    if img:
        try:
            titulo = _p(d, "Evidencia fotográfica", negrita=True, despues=2)
            titulo.paragraph_format.keep_with_next = True
            d.add_paragraph().add_run().add_picture(io.BytesIO(img), height=Cm(4.6))
        except Exception:                          # foto ilegible: el oficio sale sin ella
            pass
    _p(d, "Se solicita registrar el avance de la orden en la plataforma SIVIA (asignada, en atención o resuelta) "
          "o informarlo en respuesta a este oficio, citando el folio. Al resolverse, la plataforma emitirá la "
          "constancia de atención correspondiente.", alin=WD_ALIGN_PARAGRAPH.JUSTIFY, despues=8)
    _firma(d, o["turno_nombre"] or o["creada_por"] or "", CARGO)
    _p(d, f"c.c.p. Archivo SIVIA · Documento generado el {fecha_corta(ahora)}", tam=8, color="5A6470")
    return o, _bytes(d)


def constancia(c, oid, logo=None, dependencia=None, ahora=None):
    """Constancia de atención de una orden ya resuelta."""
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    o = orden(c, oid, dependencia)
    if o["estado"] != "resuelta" or not o["resuelta_en"]:
        raise ErrorReporte("la orden aún no está resuelta", 409)
    ahora = ahora or datetime.now(timezone.utc)
    tardo = dias(o["creada_en"], o["resuelta_en"])
    retraso = dias(limite(o), o["resuelta_en"])
    cumplio = retraso <= 0
    d = _doc()
    _encabezado(d, logo, [(EMISOR, True), (f"Constancia No. SIVIA/{o['folio']}/C", True),
                          (fecha_larga(o["resuelta_en"]), False), ("Asunto: constancia de atención", True)])
    _p(d, "CONSTANCIA DE ATENCIÓN DE ORDEN DE TRABAJO", negrita=True, tam=13, alin=WD_ALIGN_PARAGRAPH.CENTER, despues=8)
    _p(d, f"Se hace constar que la orden de trabajo {o['folio']}, turnada a {o['dependencia']} el "
          f"{fecha_larga(o['creada_en'])}, fue marcada como resuelta el {fecha_larga(o['resuelta_en'])}, "
          f"{tardo:g} días después de su turnado, "
          + ("dentro del plazo establecido." if cumplio else f"con {retraso:g} días de retraso sobre el plazo."),
       alin=WD_ALIGN_PARAGRAPH.JUSTIFY)
    _tabla_datos(d, [
        ("Folio", o["folio"]),
        ("Dependencia", o["dependencia"]),
        ("Falla atendida", o["hallazgo"]),
        ("Ubicación", _ubicacion(o)),
        ("Coordenadas", _coordenadas(o)),
        ("Acción solicitada", o["accion"]),
        ("Turnada", fecha_corta(o["creada_en"])),
        ("Inicio de atención", fecha_corta(o["atencion_en"])),
        ("Resuelta", fecha_corta(o["resuelta_en"])),
        ("Plazo", f"{o['plazo_dias']} días (límite {fecha_larga(limite(o))})"),
        ("Tiempo de atención", f"{tardo:g} días"),
        ("Cumplimiento", "Dentro del plazo" if cumplio else f"Fuera de plazo ({retraso:g} días de retraso)"),
    ])
    _p(d, "Historial de la orden (bitácora)", negrita=True, despues=2)
    _tabla_lista(d, ("Fecha", "Estado", "Usuario", "Nota"),
                 [(fecha_corta(f), ESTADOS.get(e, e), u, n) for f, e, u, n in historial(c, oid)], (3.4, 2.8, 4.8, 5.6))
    _p(d, despues=18)
    t = d.add_table(rows=1, cols=2)
    for celda, (titulo, quien) in zip(t.rows[0].cells, (("Entrega", f"Responsable de {o['dependencia']}"),
                                                         ("Verifica", CARGO))):
        for i, (txt, neg) in enumerate(((titulo, True), ("", False), ("", False), ("_________________________", False),
                                         (quien, False))):
            p = celda.paragraphs[0] if i == 0 else celda.add_paragraph()
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            p.add_run(txt).bold = neg
    _p(d, f"Documento generado por la plataforma SIVIA el {fecha_corta(ahora)}", tam=8, color="5A6470")
    return o, _bytes(d)


def _periodo(desde, hasta, ahora):
    try:
        h = datetime.strptime(hasta, "%Y-%m-%d").replace(tzinfo=LOCAL) + timedelta(days=1) if hasta else ahora + timedelta(seconds=1)
        de = datetime.strptime(desde, "%Y-%m-%d").replace(tzinfo=LOCAL) if desde else h - timedelta(days=30)
    except ValueError:
        raise ErrorReporte("fechas inválidas (usa AAAA-MM-DD)")
    if de >= h:
        raise ErrorReporte("la fecha inicial debe ser anterior a la final")
    if (h - de).days > 731:
        raise ErrorReporte("el periodo no puede pasar de dos años")
    return de, h


def resumen(filas, ahora):
    """Indicadores por dependencia: turnadas, abiertas, resueltas, vencidas, % en plazo y días promedio."""
    por = {}
    for o in filas:
        r = por.setdefault(o["dependencia"], {"turnadas": 0, "abiertas": 0, "resueltas": 0, "vencidas": 0,
                                               "en_plazo": 0, "dias": []})
        r["turnadas"] += 1
        if o["estado"] in ("asignada", "en_atencion"):
            r["abiertas"] += 1
            if limite(o) < ahora:
                r["vencidas"] += 1
        if o["estado"] == "resuelta" and o["resuelta_en"]:
            r["resueltas"] += 1
            r["dias"].append(dias(o["creada_en"], o["resuelta_en"]))
            r["en_plazo"] += o["resuelta_en"] <= limite(o)
    for r in por.values():
        r["pct_en_plazo"] = round(100 * r["en_plazo"] / r["resueltas"]) if r["resueltas"] else None
        r["dias_promedio"] = round(sum(r["dias"]) / len(r["dias"]), 1) if r["dias"] else None
    return por


def por_dependencia(c, dependencia=None, desde=None, hasta=None, logo=None, ahora=None):
    """Reporte de un periodo: resumen por dependencia y detalle de cada orden."""
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    ahora = ahora or datetime.now(timezone.utc)
    de, h = _periodo(desde, hasta, ahora)
    extra, params = " AND o.creada_en >= %s AND o.creada_en < %s", [de, h]
    if dependencia:
        extra += " AND o.dependencia = %s"
        params.append(dependencia)
    filas = _ordenes(c, extra, tuple(params))
    res = resumen(filas, ahora)
    d = _doc(horizontal=True)
    alcance = dependencia or "Todas las dependencias"
    _encabezado(d, logo, [(EMISOR, True), ("Reporte de órdenes de trabajo", True), (alcance, False),
                          (f"Del {fecha_larga(de)} al {fecha_larga(h - timedelta(days=1) if hasta else ahora)}", False)])
    total = {k: sum(r[k] for r in res.values()) for k in ("turnadas", "abiertas", "resueltas", "vencidas")}
    _p(d, f"En el periodo se turnaron {total['turnadas']} órdenes: {total['resueltas']} resueltas, "
          f"{total['abiertas']} abiertas y {total['vencidas']} vencidas sin atender.", alin=WD_ALIGN_PARAGRAPH.JUSTIFY)
    _p(d, "Resumen por dependencia", negrita=True, tam=11.5, despues=2)
    _tabla_lista(d, ("Dependencia", "Turnadas", "Resueltas", "Abiertas", "Vencidas", "% en plazo", "Días promedio"),
                 [(dep, r["turnadas"], r["resueltas"], r["abiertas"], r["vencidas"],
                   f"{r['pct_en_plazo']}%" if r["pct_en_plazo"] is not None else "—",
                   r["dias_promedio"] if r["dias_promedio"] is not None else "—")
                  for dep, r in sorted(res.items())], (8.0, 2.4, 2.4, 2.4, 2.4, 2.6, 2.8))
    _p(d, despues=6)
    _p(d, "Detalle de órdenes", negrita=True, tam=11.5, despues=2)
    if filas:
        _tabla_lista(d, ("Folio", "Falla", "Ubicación", "Dependencia", "Sev.", "Estado", "Turnada", "Límite", "Días"),
                     [(o["folio"], o["hallazgo"], _ubicacion(o)[:70], o["dependencia"], o["severidad"],
                       ESTADOS.get(o["estado"], o["estado"]) + (" (vencida)" if o["estado"] in ("asignada", "en_atencion")
                                                                and limite(o) < ahora else ""),
                       fecha_corta(o["creada_en"])[:10], fecha_corta(limite(o))[:10],
                       dias(o["creada_en"], o["resuelta_en"] or ahora))
                      for o in filas], (2.0, 4.2, 5.4, 3.6, 1.5, 2.6, 2.0, 2.0, 1.3))
    else:
        _p(d, "No hay órdenes turnadas en este periodo.", cursiva=True)
    _p(d, despues=6)
    _p(d, f"Generado por la plataforma SIVIA el {fecha_corta(ahora)}. Días = días desde el turnado hasta la "
          "resolución (o hasta hoy si sigue abierta).", tam=8, color="5A6470")
    return filas, _bytes(d)


def csv_ordenes(c, dependencia=None, estado=None, ahora=None):
    """Todas las órdenes turnadas en CSV (UTF-8 con BOM para que Excel respete los acentos)."""
    if estado and estado not in ESTADOS:
        raise ErrorReporte("estado inválido")
    ahora = ahora or datetime.now(timezone.utc)
    extra, params = "", []
    if dependencia:
        extra += " AND o.dependencia = %s"
        params.append(dependencia)
    if estado:
        extra += " AND o.estado = %s"
        params.append(estado)
    filas = _ordenes(c, extra, tuple(params))
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(["Folio", "Estado", "Dependencia", "Falla", "Severidad", "Institución cercana", "Ubicación", "Latitud",
                "Longitud", "Acción solicitada", "Descripción", "Notas", "Turnada", "Plazo (días)", "Fecha límite",
                "En atención", "Resuelta", "Días de atención", "Vencida", "Turnada por"])
    for o in filas:
        abierta = o["estado"] in ("asignada", "en_atencion")
        w.writerow([o["folio"], ESTADOS.get(o["estado"], o["estado"]), o["dependencia"], o["hallazgo"], o["severidad"],
                    (o["institucion"] or "").title(), o["ubicacion"], o["lat"], o["lng"], o["accion"],
                    o["descripcion"], o["notas"], fecha_corta(o["creada_en"]), o["plazo_dias"],
                    fecha_corta(limite(o)), fecha_corta(o["atencion_en"]), fecha_corta(o["resuelta_en"]),
                    dias(o["creada_en"], o["resuelta_en"]) if o["resuelta_en"] else "",
                    "Sí" if abierta and limite(o) < ahora else "No", o["creada_por"]])
    return filas, buf.getvalue().encode("utf-8-sig")
