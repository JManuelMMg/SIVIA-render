"""
El detector YOLO11s v9 corriendo en el servidor (Render), para fotos sueltas.

Sirve cuando quien toma la foto no puede correr el modelo: una cámara sencilla, una foto de campo subida desde
cualquier celular o una evidencia que se quiere volver a analizar. Para video en vivo sigue siendo mejor correr el
modelo en la Raspberry Pi del vehículo o en "Mi cámara" (navegador).

Hace exactamente lo mismo que agente/inspector.py + agente/camara_simulada.detectar (la prueba
pruebas/test_inferencia_servidor.py compara ambos): filtro adaptativo de brillo/contraste/nitidez, letterbox a
640 px, supresión de cajas repetidas, umbral calibrado por clase y un segundo análisis de la franja del pavimento
para no perder baches.

Cuidado del servidor (el plan gratuito tiene 0.1 CPU y 512 MB):
  - el modelo se carga la primera vez que se usa (~70 MB de RAM) y se queda en memoria;
  - se analiza UNA foto a la vez; si hay otra en curso se espera hasta INFERENCIA_ESPERA_S segundos (20 por defecto)
    y después se responde "ocupado";
  - onnxruntime usa INFERENCIA_HILOS hilos (1 por defecto) para que el tablero siga respondiendo.
"""
import ast
import base64
import io
import json
import os
import threading
import time
from pathlib import Path

MODELO = Path(__file__).resolve().parent / "modelo" / "entorno_seguro_v9_yolo11s.onnx"
ETIQUETAS = ["alcantarilla_riesgo", "alcantarilla_tapada", "arbol_riesgo", "dano_pavimento"]
UMBRALES = {"alcantarilla_riesgo": 0.5, "alcantarilla_tapada": 0.7, "arbol_riesgo": 0.5, "dano_pavimento": 0.5}
FILTRO = {"contraste": 45.0, "oscura": 85.0, "clara": 175.0, "nitidez": 60.0}
MAX_LADO = 2048            # las fotos más grandes se reducen antes de analizar (las de calle miden ~2048 px)
MAX_PIXELES = 40_000_000   # protección contra imágenes gigantes
COLORES = {"arbol_riesgo": (255, 93, 93), "dano_pavimento": (242, 179, 61), "alcantarilla_tapada": (60, 200, 212),
           "alcantarilla_riesgo": (255, 93, 93)}


class ErrorInferencia(Exception):
    def __init__(self, mensaje, codigo=400):
        super().__init__(mensaje)
        self.codigo = codigo


def disponible():
    try:
        import numpy  # noqa: F401
        import onnxruntime  # noqa: F401
        from PIL import Image  # noqa: F401
    except ImportError:
        return False
    return MODELO.exists()


# ------------------------------------------------------------------------------------- preprocesamiento
def _medir(img):
    import numpy as np
    g = img.convert("L")
    g.thumbnail((512, 512))
    a = np.asarray(g, dtype=np.float32)
    lap = a[1:-1, 1:-1] * -4 + a[:-2, 1:-1] + a[2:, 1:-1] + a[1:-1, :-2] + a[1:-1, 2:]
    return {"brillo": float(a.mean()), "contraste": float(a.std()), "nitidez": float(lap.var())}


def _gamma(img, g):
    return img.point([round(255 * (i / 255) ** g) for i in range(256)] * 3)


def filtrar(img):
    """Mismo filtro adaptativo con el que se entrenó el modelo (agente/filtros.py)."""
    from PIL import ImageFilter, ImageOps
    img = img.convert("RGB")
    m = _medir(img)
    cambio = False
    if m["contraste"] < FILTRO["contraste"]:
        img = ImageOps.autocontrast(img, cutoff=1)
        cambio = True
    b = _medir(img)["brillo"] if cambio else m["brillo"]
    if b < FILTRO["oscura"]:
        img = _gamma(img, 0.75)
    elif b > FILTRO["clara"]:
        img = _gamma(img, 1.3)
    if m["nitidez"] < FILTRO["nitidez"]:
        img = img.filter(ImageFilter.UnsharpMask(radius=2, percent=80, threshold=3))
    return img


# ------------------------------------------------------------------------------------------- detector
class Detector:
    def __init__(self, ruta=MODELO, minimo=0.25, iou=0.5, hilos=1):
        import onnxruntime as ort
        op = ort.SessionOptions()
        op.intra_op_num_threads = op.inter_op_num_threads = max(1, int(hilos))
        self.ses = ort.InferenceSession(str(ruta), sess_options=op, providers=["CPUExecutionProvider"])
        self.entrada = self.ses.get_inputs()[0]
        self.n = int(self.entrada.shape[2])
        meta = self.ses.get_modelmeta().custom_metadata_map
        nombres = ast.literal_eval(meta["names"]) if "names" in meta else dict(enumerate(ETIQUETAS))
        self.etiquetas = [nombres[i] for i in sorted(nombres)]
        self.minimo, self.iou = minimo, iou
        lateral = Path(str(ruta)[:-5] + ".umbrales.json")
        cfg = json.loads(lateral.read_text(encoding="utf-8")) if lateral.exists() else {"filtro": True}
        u = cfg.get("umbrales_campo") or cfg.get("umbrales") or UMBRALES
        self.umbrales = {k: max(minimo, u.get(k, 0.5)) for k in self.etiquetas}
        self.filtro = bool(cfg.get("filtro", True))

    def __call__(self, img):
        import numpy as np
        from PIL import Image
        img = img.convert("RGB")
        if self.filtro:
            img = filtrar(img)
        w, h = img.size
        s = self.n / max(w, h)
        nw, nh = round(w * s), round(h * s)
        lienzo = Image.new("RGB", (self.n, self.n), (114, 114, 114))
        ox, oy = (self.n - nw) // 2, (self.n - nh) // 2
        lienzo.paste(img.resize((nw, nh), Image.BILINEAR), (ox, oy))
        x = (np.asarray(lienzo, dtype=np.float32) / 255.0).transpose(2, 0, 1)[None]
        out = self.ses.run(None, {self.entrada.name: x})[0][0].T
        puntajes = out[:, 4:]
        clase = puntajes.argmax(1)
        conf = puntajes[np.arange(len(clase)), clase]
        m = conf >= self.minimo
        cajas, clase, conf = out[m, :4], clase[m], conf[m]
        xyxy = np.stack([cajas[:, 0] - cajas[:, 2] / 2, cajas[:, 1] - cajas[:, 3] / 2,
                         cajas[:, 0] + cajas[:, 2] / 2, cajas[:, 1] + cajas[:, 3] / 2], 1)
        res = []
        for c in np.unique(clase):
            idx = np.where(clase == c)[0]
            idx = idx[conf[idx].argsort()[::-1]]
            while len(idx):
                i, idx = idx[0], idx[1:]
                a = xyxy[i]
                x0, y0, x1, y1 = (a[0] - ox) / s, (a[1] - oy) / s, (a[2] - ox) / s, (a[3] - oy) / s
                k = self.etiquetas[int(c)]
                res.append({"label": k, "score": round(float(conf[i]), 3), "u": self.umbrales[k],
                            "x": round(max(0, x0)), "y": round(max(0, y0)), "w": round(x1 - x0), "h": round(y1 - y0)})
                if len(idx):
                    b = xyxy[idx]
                    inter = (np.clip(np.minimum(a[2], b[:, 2]) - np.maximum(a[0], b[:, 0]), 0, None)
                             * np.clip(np.minimum(a[3], b[:, 3]) - np.maximum(a[1], b[:, 1]), 0, None))
                    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[:, 2] - b[:, 0]) * (b[:, 3] - b[:, 1]) - inter
                    idx = idx[inter / np.maximum(union, 1e-6) < self.iou]
        return res

    def pavimento(self, img, banda=(0.50, 0.86), cortes=((0.08, 0.54), (0.46, 0.92))):
        """Franja del pavimento en dos recortes, para que los baches no se pierdan al reducir la escena."""
        img = img.convert("RGB")
        w, h = img.size
        y0, y1 = int(banda[0] * h), int(banda[1] * h)
        res = []
        for fx0, fx1 in cortes:
            x0, x1 = int(fx0 * w), int(fx1 * w)
            for r in self(img.crop((x0, y0, x1, y1))):
                r = dict(r, x=r["x"] + x0, y=r["y"] + y0)
                if not any(q["label"] == r["label"] and abs(q["x"] - r["x"]) < 40 and abs(q["y"] - r["y"]) < 40
                           for q in res):
                    res.append(r)
        return res


def confiable(d, w, h):
    """Umbral calibrado por clase; el daño de pavimento además debe estar bajo el horizonte."""
    return d["score"] >= d["u"] and (d["label"] != "dano_pavimento" or (d["y"] + d["h"] / 2) / h > 0.4)


def detectar(det, img):
    """Escena completa + franja de pavimento, sin duplicados; cajas normalizadas (x, y, ancho, alto)."""
    crudo = det(img)
    crudo += [r for r in det.pavimento(img)
              if not any(q["label"] == r["label"] and abs(q["x"] - r["x"]) < 60 for q in crudo)]
    w, h = img.size
    return [{"clase": d["label"], "confianza": d["score"],
             "caja": [round(d["x"] / w, 4), round(d["y"] / h, 4), round(d["w"] / w, 4), round(d["h"] / h, 4)]}
            for d in crudo if confiable(d, w, h)]


# ------------------------------------------------------------------------------------ servicio único
_det, _carga_lock = None, threading.Lock()
_turno = threading.Semaphore(1)


def detector():
    global _det
    if _det is None:
        with _carga_lock:
            if _det is None:
                if not disponible():
                    raise ErrorInferencia("el análisis en el servidor no está disponible en este despliegue", 503)
                _det = Detector(hilos=int(os.environ.get("INFERENCIA_HILOS", "1")))
    return _det


def cargado():
    return _det is not None


def abrir(crudo):
    """Abre una foto JPEG o PNG; devuelve (imagen RGB, (lat, lng) del EXIF o None)."""
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = MAX_PIXELES
    if not (crudo[:3] == b"\xff\xd8\xff" or crudo[:8] == b"\x89PNG\r\n\x1a\n"):
        raise ErrorInferencia("la foto debe ser JPEG o PNG")
    try:
        img = Image.open(io.BytesIO(crudo))
        img.load()
    except Exception:
        raise ErrorInferencia("no se pudo leer la foto")
    gps = gps_exif(img)
    try:
        from PIL import ImageOps
        img = ImageOps.exif_transpose(img)           # las fotos de celular vienen giradas en el EXIF
    except Exception:
        pass
    img = img.convert("RGB")
    if max(img.size) > MAX_LADO:
        img.thumbnail((MAX_LADO, MAX_LADO))
    return img, gps


def gps_exif(img):
    try:
        gps = img.getexif().get_ifd(0x8825)
        if not gps or 2 not in gps or 4 not in gps:
            return None

        def grados(v, ref):
            g = float(v[0]) + float(v[1]) / 60 + float(v[2]) / 3600
            return -g if ref in ("S", "W") else g
        return round(grados(gps[2], gps.get(1, "N")), 6), round(grados(gps[4], gps.get(3, "E")), 6)
    except Exception:
        return None


def dibuja(img, dets, ancho=1280, calidad=80):
    """JPEG con los recuadros dibujados (evidencia y vista previa)."""
    from PIL import ImageDraw
    im = img.copy()
    if im.width > ancho:
        im = im.resize((ancho, round(im.height * ancho / im.width)))
    W, H = im.size
    dib = ImageDraw.Draw(im)
    for d in dets:
        x, y, w, h = d["caja"]
        color = COLORES.get(d["clase"], (60, 200, 212))
        dib.rectangle([x * W, y * H, (x + w) * W, (y + h) * H], outline=color, width=max(3, W // 300))
        etiqueta = f"{d['clase']} {d['confianza']:.0%}"
        dib.rectangle([x * W, max(0, y * H - 22), x * W + 9 * len(etiqueta) + 10, y * H], fill=color)
        dib.text((x * W + 5, max(0, y * H - 19)), etiqueta, fill=(0, 0, 0))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=calidad)
    return buf.getvalue()


def analizar(crudo, espera_s=None):
    """Analiza una foto: devuelve (imagen, detecciones, milisegundos, gps del EXIF)."""
    img, gps = abrir(crudo)
    espera = float(os.environ.get("INFERENCIA_ESPERA_S", "20") if espera_s is None else espera_s)
    if not _turno.acquire(timeout=espera):
        raise ErrorInferencia("el servidor está analizando otra foto; intenta en un momento", 503)
    try:
        det = detector()
        t0 = time.time()
        dets = detectar(det, img)
        return img, dets, round((time.time() - t0) * 1000), gps
    finally:
        _turno.release()


def b64(datos):
    return base64.b64encode(datos).decode()
