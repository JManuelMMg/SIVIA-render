/* Tablero · "Analizar una foto en el servidor": el modelo YOLO11s v9 corre en la plataforma (no en este equipo).
   Sirve para fotos de campo desde cualquier celular. Cada falla encontrada llega a Validación IA como candidato
   pendiente (vehículo FOTO-<usuario>). Si la foto trae GPS en sus datos (EXIF) se usa esa ubicación. */
(() => {
  const pane = document.getElementById("pane-recorrido");
  if (!pane) return;
  const MAX = 6 * 1024 * 1024;
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const caja = document.createElement("div");
  caja.className = "cm-caja sf-caja";
  caja.innerHTML = `
    <div class="cm-cab">
      <h3>Analizar una foto en el servidor</h3>
      <p>Sube una foto de la calle y el modelo la revisa en la plataforma, sin correr nada en este equipo. Si la foto
      trae su ubicación GPS se usa esa; si no, usa la tuya o escríbela. Tarda unos segundos.</p>
    </div>
    <form class="sf-form">
      <label class="sf-archivo">Foto (JPEG o PNG)<input type="file" name="foto" accept="image/jpeg,image/png" capture="environment" required></label>
      <label>Latitud<input type="number" name="lat" step="any" placeholder="de la foto"></label>
      <label>Longitud<input type="number" name="lng" step="any" placeholder="de la foto"></label>
      <button type="button" class="cm-sec" data-sf-gps>Usar mi ubicación</button>
      <label class="rec-seguir"><input type="checkbox" name="registrar" checked> Mandar las fallas a Validación IA</label>
      <button type="submit" class="rec-btn">Analizar foto</button>
    </form>
    <p class="cm-estado" role="status" aria-live="polite"></p>
    <div class="sf-resultado" hidden><img alt="Foto analizada con las fallas marcadas"><ul></ul></div>`;
  (pane.querySelector(".cm-caja") || pane.querySelector(".intro")).after(caja);
  const form = caja.querySelector("form"), estado = caja.querySelector(".cm-estado");
  const res = caja.querySelector(".sf-resultado"), btn = form.querySelector("[type=submit]");
  const di = t => (estado.textContent = t);

  caja.querySelector("[data-sf-gps]").addEventListener("click", () => {
    if (!navigator.geolocation) return di("Este navegador no da la ubicación; escríbela.");
    di("Obteniendo tu ubicación…");
    navigator.geolocation.getCurrentPosition(p => {
      form.lat.value = p.coords.latitude.toFixed(6); form.lng.value = p.coords.longitude.toFixed(6);
      di(`Ubicación lista (±${Math.round(p.coords.accuracy)} m).`);
    }, e => di(`No se pudo obtener la ubicación: ${e.message}.`), { enableHighAccuracy: true, timeout: 15000 });
  });

  const comoB64 = blob => new Promise((ok, mal) => {
    const r = new FileReader();
    r.onload = () => ok(String(r.result).split(",")[1]); r.onerror = () => mal(r.error); r.readAsDataURL(blob);
  });

  async function reduce(archivo) {
    // fotos de más de 6 MB: se reducen a 2048 px (se pierde el GPS de la foto, por eso entonces se pide ubicación)
    const img = await createImageBitmap(archivo);
    const s = Math.min(1, 2048 / Math.max(img.width, img.height));
    const c = document.createElement("canvas");
    c.width = Math.round(img.width * s); c.height = Math.round(img.height * s);
    c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
    return new Promise(ok => c.toBlob(ok, "image/jpeg", 0.88));
  }

  form.addEventListener("submit", async e => {
    e.preventDefault();
    const archivo = form.foto.files[0];
    if (!archivo) return di("Elige una foto.");
    btn.disabled = true; res.hidden = true;
    try {
      let blob = archivo, reducida = false;
      if (archivo.size > MAX) { blob = await reduce(archivo); reducida = true; }
      if (reducida && (!form.lat.value || !form.lng.value)) throw new Error("la foto era muy grande y se redujo; indica la ubicación");
      di("Analizando en el servidor… (la primera vez carga el modelo y tarda un poco más)");
      const cuerpo = { imagen_b64: await comoB64(blob), registrar: form.registrar.checked };
      if (form.lat.value && form.lng.value) { cuerpo.lat = Number(form.lat.value); cuerpo.lng = Number(form.lng.value); }
      const r = await fetch("/api/inferencia", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(cuerpo) });
      const j = await r.json().catch(() => ({}));
      if (!r.ok || !j.ok) throw new Error(j.error || `error ${r.status}`);
      res.querySelector("img").src = `data:image/jpeg;base64,${j.vista_b64}`;
      const porId = Object.fromEntries((j.registradas || []).map(x => [x.clase, x]));
      res.querySelector("ul").innerHTML = j.detecciones.length
        ? j.detecciones.map(d => {
            const reg = porId[d.clase];
            const nota = reg ? (reg.nuevo ? ` → nuevo candidato ${esc(reg.id)}${reg.institucion ? ` cerca de ${esc(reg.institucion)}` : ""}`
                                          : ` → ya reportada (vista ${reg.vistas} veces)`) : "";
            return `<li><b>${esc(d.clase)}</b> ${Math.round(d.confianza * 100)}%${nota}</li>`;
          }).join("")
        : `<li class="rec-nada">El modelo no encontró fallas en esta foto.</li>`;
      res.hidden = false;
      const dondeGps = j.gps_de_foto ? " Ubicación tomada de la foto." : "";
      di(`Listo en ${(j.ms / 1000).toFixed(1)} s: ${j.detecciones.length} falla(s).${j.registradas.length ? " Ya están en Validación IA." : ""}${dondeGps}`);
    } catch (err) {
      di(`No se pudo analizar: ${err.message}.`);
    } finally {
      btn.disabled = false;
    }
  });
})();
