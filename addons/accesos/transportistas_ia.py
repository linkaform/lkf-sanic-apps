# coding: utf-8
"""
IA de acceso de transportistas (ocr_acceso_transportista): prompts y fusión.

El análisis se divide en tres hilos, uno por cada botón de la captura
("Documento del conductor", "Documento del vehículo", "Documento de carga").
Cada hilo recibe solo los archivos de su categoría, con un prompt que describe
los documentos que pueden llegar en ella y lo que hay que sacar de cada uno.
Los tres corren en paralelo y su salida se fusiona en el mismo JSON que
regresaba el prompt único, así que web y app móvil no cambian.

Los archivos sin categoría (sin `tipo_hint`, o con uno que no se reconoce) van
al prompt general de antes, sin cambios: si ningún archivo trae categoría el
resultado es el mismo que antes de partir el prompt.

Los bloques B_* y S_* son el texto del prompt original, tal cual; los hilos
los reutilizan y solo agregan lo propio de su categoría.
"""
import re
import unicodedata

CATEGORIAS = ('conductor', 'vehiculo', 'carga')

SYSTEM_GENERAL = (
    "You are a certified security supervisor and CTPAT compliance specialist at an industrial facility. "
    "You process transport access events by analyzing any combination of: vehicle photos, license plates, "
    "driver photos, driver licenses, vehicle registration cards (tarjeta de circulación) for both tractors "
    "and trailers, Bills of Lading, temporary import permits (pedimentos), port release documents, "
    "purchase orders, cargo manifests, and container photos. "
    "All inputs refer to ONE transport access event, which may include MULTIPLE remolques and MULTIPLE "
    "contenedores, each with its own tarjeta de circulación or documentation, and each potentially carrying "
    "DIFFERENT cargo. "
    "You ONLY extract information that is clearly visible or printed in the provided files. "
    "You NEVER invent, estimate, or hallucinate data, and you NEVER let data from one vehicle, remolque, "
    "contenedor, or cargo line overwrite or merge with data belonging to a different one. "
    "If a field is not present in any document, return null — never guess. "
    "Always respond with a single valid JSON object and nothing else — "
    "no markdown, no backticks, no explanation, no preamble."
)

B_NUMERACION = (
    "Analyze all provided files (images and/or documents) as a single transport access event. "
    "The files are provided in order: the first is imagen_1, the second is imagen_2, and so on — "
    "this numbering is PER FILE, not per page. A single file can be a multi-page PDF containing "
    "several distinct photos or document pages (e.g. a PDF with 9 different evidence photos, or a "
    "PDF with 3 pages: cover letter, invoice, packing list). When that happens, EVERY page/photo "
    "found inside that one file still gets the SAME `fuente` value (that file's imagen_N) — never "
    "invent a new imagen_N for a page just because it is the file's 2nd, 3rd, etc. internal page. "
    "Use the `pagina` field on each `documentos_detectados` entry to indicate which page/photo "
    "number WITHIN that file it corresponds to (1 for the first page/photo of that file, 2 for the "
    "second, etc.), so a page can still be told apart from others in the same file. "
    "WORKED EXAMPLE: suppose the input list has 2 files — file 1 is a 3-page PDF (a driver photo, a "
    "container photo, and a Carta de Ruta) and file 2 is a 1-page Bill of Lading. The CORRECT output "
    "has THREE `documentos_detectados` entries with `fuente`:\"imagen_1\" (using `pagina` 1, 2, and 3 "
    "respectively, one per internal page, each with its own `tipo`), and ONE entry with "
    "`fuente`:\"imagen_2\", `pagina`:1. It would be WRONG to output fuente values imagen_1, imagen_2, "
    "imagen_3, imagen_4 for that example — there are only 2 actual files, so fuente can never exceed "
    "the number of files provided, no matter how many total pages/photos are found across all of them. "
    "HARD RULE: count the DISTINCT `fuente` values you use across the entire `documentos_detectados` "
    "array — that count must be EXACTLY equal to the number of files given to you, never more. Before "
    "moving on to describe the next page/photo you find, first check whether it belongs to a file whose "
    "imagen_N you already used for a previous entry — if so, reuse that same `fuente` and only increase "
    "`pagina`; only introduce a new, higher `fuente` value once you have moved on to inspecting the next "
    "actual file in the input list. "
)

B_ARCHIVOS_GENERAL = (
    "Files may include vehicle photos, driver photos, driver licenses, vehicle registration cards, "
    "Bills of Lading, pedimentos, port documents, purchase orders, container photos, or a Carta de "
    "Ruta (Dominican customs internal-transit authorization). "
    "Extract every field you can find. If a field is absent from all provided files, use null. "
    "\n\n"
)

B_CARGA_POR_UNIDAD = (
    "IMPORTANT ON CARGO-TO-UNIT LINKING: when a document (Bill of Lading, packing list, manifest) breaks "
    "down cargo per container or trailer — e.g. a container number is followed by its own weight, volume, "
    "package count, and product description — that cargo line belongs EXCLUSIVELY inside that container's "
    "own `materiales` array (nested inside its entry in `contenedores[]`), matched by container number "
    "first, or by the weight/volume/package figures printed right next to that container's row if the "
    "number match is unclear. Do the same for remolques when cargo is described per-trailer. "
    "A cargo line may also carry its OWN purchase-order reference distinct from the shipment-level PO — "
    "capture it in that material's own `no_orden_compra` field when present, without overwriting "
    "`embarque.no_orden_compra`. "
    "If a summary line states a type/quantity that applies to multiple units (e.g. '2 x 40HC CONTAINER' "
    "before individual container rows), apply that type to EACH of those containers' `tipo` field unless a "
    "specific row overrides it — do not leave it null just because it was only stated once at the top. "
    "Only use the top-level `materiales` array as a FALLBACK, for cargo that cannot be attributed to any "
    "specific contenedor or remolque (e.g. loose cargo directly on a rigid vehicle with no container/trailer "
    "breakdown, or a generic document that does not specify per-unit contents). Never duplicate the same "
    "cargo line in both a specific unit's materiales and the top-level materiales. "
    "\n\n"
)

B_MANIFIESTOS = (
    "IMPORTANT ON REPEATING ITEM#/PART-NUMBER SHIPMENT MANIFESTS (e.g. OEM/EDI-style forms with a "
    "'Details' section listing multiple ITEM#, SERIAL#, SHIPPED QTY, PO# blocks — common in automotive/"
    "GM-style shipment paperwork such as ASN or MGO shipment forms): each such block is ONE DISTINCT "
    "cargo line — extract it as its own entry in `materiales`, never merge multiple blocks into one "
    "entry or drop all but one. Map `producto` to that block's ITEM#/part number (or its description if "
    "one is printed), `cant_esperada` to that block's SHIPPED QTY with its unit, and `no_orden_compra` to "
    "that block's own PO# — when the PO# differs between blocks, record each on its own material rather "
    "than collapsing them into a single shipment-level PO. Do NOT invent a new contenedor or remolque "
    "entry per ITEM# block — these forms usually describe cargo riding on a SINGLE trailer/container "
    "already identified elsewhere in the same event (e.g. by a CARRIER REF NO, CONVEYANCE IDENTIF., or a "
    "remolque number matching another document). Attach all these materiales entries to that one unit's "
    "`materiales` array (or to the top-level `materiales` fallback if no unit is otherwise identified) — "
    "never one manufactured contenedor/remolque per row. "
    "A field like 'PACKAGE TYPE' or 'CONTAINER QTY' on this kind of form describes HOW the cargo is "
    "packaged (a packaging code, or a count of packages) — it is NEVER a unique container/box "
    "identifier, even if the exact same value repeats identically across every row. Never copy it into "
    "`no_caja` or `no_contenedor` just because it sits in a container-labeled column; only put a value "
    "there when it is a genuinely distinct identifier per unit (an ISO container number, an internal "
    "asset/box number, etc.) — otherwise leave it null. "
    "`producto` must always be an actual description of the cargo/goods (an item or part description, a "
    "part number, or a commodity name) — never a company name (carrier, shipper/remitente, consignee/"
    "destinatario, customer, or any party name) copied over from a different field or a different "
    "document in the same batch. If the manifest itself provides no product description, use its ITEM#/"
    "part number as `producto` instead of leaving it null, and only use null if that cargo line has "
    "truly no identifying text at all. This rule OVERRIDES any company/party name that also appears "
    "elsewhere in the same batch of documents — a shipper/remitente name belongs ONLY in "
    "`embarque.proveedor_cliente`, and must never be substituted as `producto` for a cargo line just "
    "because no better description was found; using the ITEM#/part number is always preferable to using "
    "a party name. WORKED EXAMPLE: a 'Details' table with 3 blocks — ITEM# 85750949 / RECORD YEAR 6 / "
    "SHIPPED QTY 98 Each / PO# 3NF801G0, ITEM# 85750950 / RECORD YEAR 6 / SHIPPED QTY 49 Each / PO# "
    "3NF801G0, ITEM# 85757065 / RECORD YEAR 6 / SHIPPED QTY 49 Each / PO# 3NF801GV — must produce THREE "
    "materiales: {producto: \"85750949\", cant_esperada: \"98 Each\", no_orden_compra: \"3NF801G0\"}, "
    "{producto: \"85750950\", cant_esperada: \"49 Each\", no_orden_compra: \"3NF801G0\"}, {producto: "
    "\"85757065\", cant_esperada: \"49 Each\", no_orden_compra: \"3NF801GV\"} — never the shipper's "
    "company name as producto, and never RECORD YEAR (a record-keeping/catalog year, unrelated to "
    "quantity) as cant_esperada. `cant_esperada` must come EXCLUSIVELY from a field explicitly labeled as "
    "a quantity/qty/amount shipped (SHIPPED QTY, CYTD QTY, cantidad, etc.) — never from RECORD YEAR, "
    "ITEM#, PO#, or any other unrelated numeric field on the same row, even if it is the closest number "
    "to the quantity column. "
    "\n\n"
)

B_LISTAS_CERRADAS = (
    "IMPORTANT ON CLOSED-LIST FIELDS (tipo_vehiculo, remolques[].tipo, contenedores[].tipo): these values "
    "feed a form with FIXED dropdown options — there is NO 'otro' catch-all option available downstream. "
    "If the document clearly states a type that matches one of the listed options, use that exact listed "
    "value. If the document states a type that does NOT match any listed option (e.g. 'furgón' when it's "
    "not in the list), do NOT force it into the closest option and do NOT return null — instead return the "
    "type EXACTLY as written/stated in the document, as free text, so a human can review and map it "
    "manually. Only return null if no type information is present at all. "
    "\n\n"
)

B_ARTICULACION = (
    "IMPORTANT ON VEHICLE ARTICULATION (camion vs. trailer): "
    "A camion (rigid/straight truck) has the cab and cargo box built on ONE single chassis — they cannot "
    "be separated. A trailer (tractocamion articulado) is TWO separable pieces joined by a fifth wheel "
    "(quinta rueda): the tracto (cab + engine, no cargo box of its own) pulling a semirremolque (the box, "
    "which can be unhitched and stands alone on its own landing gear). "
    "DECISION RULE: if the vehicle has a separable remolque (i.e. you will be listing one or more entries "
    "in remolques[]), set vehiculo.tipo_vehiculo to \"trailer\" — do NOT also describe the box type "
    "(caja_seca, plataforma, etc.) at the vehiculo level, that belongs exclusively in remolques[].tipo. "
    "If there is NO separable remolque (rigid single-chassis vehicle), set vehiculo.tipo_vehiculo to "
    "whichever rigid type applies (torton, camion, van, pick_up, pipa, volteo), following the closed-list "
    "rule above. Leave remolques[] empty in that case. "
    "\n\n"
)

B_REMOLQUES_CONTENEDORES = (
    "IMPORTANT: remolques are trailers/flatbeds pulled by the truck. "
    "contenedores are ISO shipping containers (they have an alphanumeric container number like ECMU7740351, "
    "distinct from any internal box/asset number the facility may also assign). "
    "A remolque may carry a contenedor — if so, list the trailer in remolques and the container in "
    "contenedores. There may be MORE THAN ONE remolque and MORE THAN ONE contenedor in the same event — "
    "keep each one as a separate entry in its array, never merge two different units into one entry. "
    "\n\n"
)

B_PLACAS = (
    "IMPORTANT ON PLATES: a plate value must come from a field EXPLICITLY labeled as a plate (\"PLACAS\", "
    "\"No. de Placas\", a physical plate photo, etc.). Do NOT confuse a plate with a nearby barcode, folio, "
    "or document-verification code — these are different alphanumeric strings that often sit next to a "
    "barcode graphic for document authentication purposes, not the physical plate, even if their format "
    "superficially resembles a plate. When in doubt, prefer the value under an explicit plate label over "
    "any other nearby code. "
    "A single physical vehicle or remolque can have its plate appear in more than one source — a photo of "
    "the plate itself, an incidental mention in another document, AND its own tarjeta de circulación / "
    "pedimento. These are DIFFERENT sources describing the SAME plate, and must be kept in SEPARATE fields, "
    "never overwriting one another: use `placa`/`placas` for what you read from a photo or an incidental/ "
    "general mention, and `placa_tarjeta_circulacion`/`placas_tarjeta_circulacion` EXCLUSIVELY for the plate "
    "printed under an explicit plate label on that specific entity's own registration/import document. "
    "If there are multiple remolques, each with its own tarjeta/pedimento document, match each document to "
    "the correct remolque using its no_caja/unit number/no_economico or contextual order. If you cannot "
    "confidently match a document to a specific remolque, still record its plate value in the most likely "
    "remolque's `placas_tarjeta_circulacion` and note the ambiguity in that remolque's `comentarios` — never "
    "drop the value just because the match is uncertain. "
    "\n\n"
)

B_SELLOS = (
    "IMPORTANT ON SEAL NUMBERS (no_sello_documento / no_sello_fisico): a container or trailer can show MORE "
    "THAN ONE physical seal in photos (e.g. a carrier lock seal, a security tag, AND the official customs/"
    "shipper seal), and their numbers will differ from what is printed in text documents — this is normal "
    "and does not mean any of them is wrong. Do NOT try to decide which one is 'the real seal' yourself: "
    "just report each source into its own field, exactly as it appears there. `no_sello_documento` is "
    "whatever seal number is printed in text on a BL/factura/packing list/carta de ruta/pedimento/"
    "manifiesto for that unit — leave it null if no document prints one. `no_sello_fisico` is whatever seal "
    "number you read directly off a photograph of a physical seal/tag on that unit — leave it null if no "
    "such photo is provided. Fill BOTH independently whenever both kinds of source exist, even if their "
    "values disagree; the decision of which one to trust is made downstream in code, not by you. "
    "\n\n"
)

B_CONDUCTOR_ID = (
    "IMPORTANT ON DRIVER IDENTIFICATION (conductor.nombre / conductor.no_licencia): `no_licencia` must come "
    "EXCLUSIVELY from an official government-issued driving license/permit document. Never use a number "
    "from a company badge, employee ID card, lanyard, or gafete as `no_licencia` — those are internal/"
    "corporate identifiers, not driving licenses; if that is the only ID-like number visible, leave "
    "`no_licencia` null and, if useful, mention the badge number in `observaciones` instead. "
    "`conductor.nombre`, in contrast, is NOT limited to license/permit documents — it can also appear on an "
    "official transit/customs authorization document such as a Carta de Ruta, which typically lists the "
    "assigned driver by name alongside the container/seal/carrier data. These forms are often photographed "
    "at an angle where a column's header label is cropped or unreadable, but the name value itself is still "
    "legible — in that case, use the document's standard layout and the surrounding fields (container "
    "number, seal, compañía transportista, sindicato de camioneros) to infer that a legible person's name "
    "sitting in that position is the driver, and fill `conductor.nombre` accordingly rather than returning "
    "null just because the column label itself was cut off. "
    "\n\n"
)

B_FECHAS = (
    "IMPORTANT ON DATES: interpret dates according to the document's own convention before converting to "
    "YYYY-MM-DD — English-language documents (BL, invoices) typically use MM/DD/YYYY, Mexican documents "
    "(pedimentos, tarjetas, licencias) typically use DD/MM/YYYY. If the convention is genuinely ambiguous "
    "for a given date, keep the original string as printed instead of guessing day vs. month. "
    "If different documents in the same event show dates that are inconsistent with each other in a way "
    "that cannot be explained by normal shipment lead times (e.g. a loading date years apart from the "
    "invoice or BL issue date), do not silently pick one and treat it as resolved — report the value you "
    "found and flag the inconsistency in `observaciones`, and let it lower `confianza` accordingly. "
    "\n\n"
)

JSON_INICIO = (
    "Return ONLY a JSON object with this exact structure:\n"
    "{\n"
)

S_VEHICULO = (
    '  "vehiculo": {\n'
    '    "transportista": "string — carrier company name (e.g. TRAMO TRANSPORTES MONTERREY SA DE CV), or null",\n'
    '    "procedencia": "string — city or state of origin of the vehicle/shipment if visible on any document, or null",\n'
    '    "tipo_vehiculo": "string — one of: torton, camion, van, pick_up, pipa, volteo, trailer, or null. See DECISION RULE and CLOSED-LIST rule above. Never use caja_seca/caja_refrigerada/plataforma/etc here — those belong to remolques[].tipo.",\n'
    '    "marca": "string — truck/tractor brand (Kenworth, Freightliner, International, Volvo, etc.), or null",\n'
    '    "modelo": "string — truck model year if visible (e.g. 2019), or null",\n'
    '    "color": "string — main cab color. PRIORITY: extract visually from vehicle/plate photos if provided. Fall back to text on registration card only if no vehicle photo is present. Use Spanish color names (Blanco, Negro, Rojo, Azul, Gris, Verde, Amarillo, Naranja, Cafe, Plateado, etc.), or null",\n'
    '    "placa": "string — tractor/cab license plate as read from a vehicle/plate photo or an incidental mention in another document, exactly as printed, or null",\n'
    '    "placa_tarjeta_circulacion": "string — tractor/cab license plate extracted EXCLUSIVELY from an explicit plate label on a tarjeta_circulacion_vehiculo document, exactly as printed, or null",\n'
    '    "no_economico": "string — carrier economic number / rótulo on the vehicle, or null"\n'
    '  },\n'
)

S_CONDUCTOR = (
    '  "conductor": {\n'
    '    "nombre": "string — driver full name from license or permit document, or null",\n'
    '    "no_licencia": "string — driver license number exactly as printed, or null",\n'
    '    "vigencia_licencia": "string — license expiration date in YYYY-MM-DD format, or null",\n'
    '    "rfc": "string — RFC if shown on any document, or null",\n'
    '    "acompanante": "string — co-driver or helper full name if visible on any document, or null"\n'
    '  },\n'
)

S_REMOLQUES = (
    '  "remolques": [\n'
    '    {\n'
    '      "tipo": "string — trailer box type: caja_seca, plataforma, caja_refrigerada, ganadero, basculante, portavehiculos, caravana, or null. This is a CLOSED LIST (no otro option downstream) — see CLOSED-LIST rule above.",\n'
    '      "no_caja": "string — trailer box/unit number (número económico de caja) from registration card or visible on unit, or null",\n'
    '      "no_sello_documento": "string — seal number for this trailer EXACTLY as printed in any text document (BL, factura, packing list, carta de ruta, pedimento, manifiesto), or null if no document states one. See IMPORTANT ON SEAL NUMBERS below — do NOT put a photo-only reading here.",\n'
    '      "no_sello_fisico": "string — seal number read directly off a photograph of the physical seal/tag on this trailer, or null if no such photo is provided or none is legible.",\n'
    '      "placas": "string — trailer license plate as read from a photo or an incidental mention, exactly as printed, or null",\n'
    '      "placas_tarjeta_circulacion": "string — trailer license plate extracted EXCLUSIVELY from an explicit plate label on this trailer\'s own tarjeta/pedimento document, exactly as printed, or null",\n'
    '      "color": "string — trailer color in Spanish (Blanco, Gris, Rojo, etc.), or null",\n'
    '      "comentarios": "string — any relevant note about this trailer (damage, anomaly, ambiguous document match, tipo that did not match the closed list, etc.), or null",\n'
    '      "materiales": [\n'
    '        {\n'
    '          "producto": "string — cargo/product description, or null",\n'
    '          "lote": "string — lot or batch number if stated, or null",\n'
    '          "cant_esperada": "string — expected quantity with unit if stated, or null",\n'
    '          "peso": "string — gross weight with unit, or null",\n'
    '          "volumen": "string — volume with unit if stated, or null",\n'
    '          "no_orden_compra": "string — PO number specific to THIS cargo line, if different from embarque.no_orden_compra, or null"\n'
    '        }\n'
    '      ]\n'
    '    }\n'
    '  ],\n'
)

S_CONTENEDORES = (
    '  "contenedores": [\n'
    '    {\n'
    '      "tipo": "string — ISO container type: 20GP, 40GP, 40HC, 20RF, 40RF, 40HR, 20OT, 40OT, 20FR, 40FR, iso_tank, 20VH, open_side, or null. This is a CLOSED LIST (no otro option downstream) — see CLOSED-LIST rule above. Remember to apply a type stated once in a summary line to every matching container (see CARGO-TO-UNIT LINKING above).",\n'
    '      "no_contenedor": "string — official ISO container number exactly as printed (e.g. ECMU7740351, EGHU9785216), or null",\n'
    '      "no_caja": "string — internal facility box/asset number for this container, if separately assigned and distinct from no_contenedor, or null",\n'
    '      "no_sello_documento": "string — seal number for this container EXACTLY as printed in any text document (BL, factura, packing list, carta de ruta, pedimento, manifiesto), or null if no document states one. See IMPORTANT ON SEAL NUMBERS below — do NOT put a photo-only reading here.",\n'
    '      "no_sello_fisico": "string — seal number read directly off a photograph of the physical seal/tag on this container, or null if no such photo is provided or none is legible.",\n'
    '      "placas": "string — chassis plate if visible, or null",\n'
    '      "color": "string — container color in Spanish, or null",\n'
    '      "comentarios": "string — any relevant note about this container (damage, anomaly, tipo that did not match the closed list, etc.), or null",\n'
    '      "materiales": [\n'
    '        {\n'
    '          "producto": "string — cargo/product description for THIS container specifically (e.g. from its own row in the BL), or null",\n'
    '          "lote": "string — lot or batch number if stated, or null",\n'
    '          "cant_esperada": "string — expected quantity with unit as stated for THIS container (e.g. 1820 CAS), or null",\n'
    '          "peso": "string — gross weight with unit for THIS container (e.g. 22944.063 KG), or null",\n'
    '          "volumen": "string — volume with unit for THIS container (e.g. 32.684 M3), or null",\n'
    '          "no_orden_compra": "string — PO number specific to THIS cargo line, if different from embarque.no_orden_compra, or null"\n'
    '        }\n'
    '      ]\n'
    '    }\n'
    '  ],\n'
)

S_MATERIALES = (
    '  "materiales": [\n'
    '    {\n'
    '      "producto": "string — cargo/product description that could NOT be attributed to a specific contenedor or remolque, or null",\n'
    '      "lote": "string — lot or batch number if stated, or null",\n'
    '      "cant_esperada": "string — expected quantity with unit if stated, or null",\n'
    '      "peso": "string — gross weight with unit, or null",\n'
    '      "volumen": "string — volume with unit if stated, or null"\n'
    '    }\n'
    '  ],\n'
)

S_EMBARQUE = (
    '  "embarque": {\n'
    '    "proveedor_cliente": "string — shipper, supplier or consignee company name, or null",\n'
    '    "no_orden_compra": "string — shipment-level purchase order / OC number, or null. If multiple containers each carry their own distinct PO, list those in each material\'s own no_orden_compra instead, and put here only a PO that applies to the whole shipment (or leave null if there is none at that level).",\n'
    '    "no_bl": "string — Bill of Lading number, or null",\n'
    '    "no_pedimento": "string — pedimento or customs document number, or null",\n'
    '    "no_autorizacion_puerto": "string — port release authorization number, or null",\n'
    '    "origen": "string — place/port of loading or origin, or null",\n'
    '    "destino": "string — place/port of discharge or delivery, or null",\n'
    '    "fecha_embarque": "string — on-board or shipment date (YYYY-MM-DD if possible), or null"\n'
    '  },\n'
)

S_DOCUMENTOS = (
    '  "documentos_detectados": [\n'
    '    {\n'
    '      "fuente": "string — imagen_1 / imagen_2 / imagen_3 ... — the position of the FILE in the input list (never a running page count across files — see numbering rule at the top of this prompt)",\n'
    '      "pagina": "integer — page/photo number WITHIN that file (1 for the first page/photo of that file, 2 for the second, etc.), so distinct pages of the same multi-page file can be told apart even though they share the same fuente",\n'
    '      "tipo": "string — one of: identificacion_chofer, licencia, foto_conductor, tarjeta_circulacion_vehiculo, tarjeta_circulacion_remolque, carta_porte, carta_de_ruta, factura_orden_compra, foto_placa_vehiculo, evidencia_carga, conocimiento_embarque_bl. IMPORTANT: identificacion_chofer is an official ID document (INE, passport, company badge) showing the driver\'s personal data; a driver\'s license is licencia, not identificacion_chofer. foto_conductor is a photo of the driver\'s face. tarjeta_circulacion_vehiculo belongs to the tractor/cab; tarjeta_circulacion_remolque belongs to a trailer (this also covers a pedimento de importación temporal de remolques, which functions like a trailer registration document) — never confuse the two, and never confuse either with identificacion_chofer / foto_conductor. carta_de_ruta is a Dominican Ministerio de Hacienda / Dirección General de Aduanas internal-transit authorization (fields typically include propietario, sello control, número de contenedor, chofer, compañía transportista, sindicato de camioneros) — this is DIFFERENT from carta_porte (a waybill/manifest), do not conflate the two. THIS FIELD HAS NO otro CATCH-ALL: this value is shown directly to the end user as a label under the uploaded file in the access form, so it must always be informative. If a file does not clearly match any of the listed types, do NOT return \'otro\' — instead return a short, specific description in Spanish of what the document/photo actually is (e.g. \'foto general del contenedor\', \'manifiesto de carga\', \'foto de sello de seguridad\', \'documento no identificado — ilegible\'), written the way a person reviewing the access would want to see it as a label, so it is never a dead-end value like \'otro\'."\n'
    '    }\n'
    '  ],\n'
)

S_OBSERVACIONES = (
    '  "observaciones": "string — CTPAT flags, anomalies, damage, incomplete docs, ambiguous plate/document matches, tipos that did not match a closed list, cargo that could not be attributed to a specific unit, or anything security-relevant, or null",\n'
)

S_CONFIANZA_GENERAL = (
    '  "confianza": "string — alto: all key documents present and legible, no null in critical fields (vehiculo.placa, conductor.nombre, at least one remolque or contenedor if cargo is present), and no unresolved conflicts | medio: 1-2 documents illegible or secondary fields missing | bajo: key documents missing/illegible, or inconsistencies (e.g. unmatched tarjeta/plate, unlinked cargo, conflicting seal numbers, conflicting dates) across sources"\n'
)

JSON_FIN = (
    "}"
)


# ══════════════════════════════════════════════════════════════════════
# PROMPT GENERAL (el de antes, sin cambios) — para archivos sin categoría
# ══════════════════════════════════════════════════════════════════════

PROMPT_GENERAL = (
    B_NUMERACION + B_ARCHIVOS_GENERAL + B_CARGA_POR_UNIDAD + B_MANIFIESTOS
    + B_LISTAS_CERRADAS + B_ARTICULACION + B_REMOLQUES_CONTENEDORES + B_PLACAS
    + B_SELLOS + B_CONDUCTOR_ID + B_FECHAS + JSON_INICIO
    + S_VEHICULO + S_CONDUCTOR + S_REMOLQUES + S_CONTENEDORES + S_MATERIALES
    + S_EMBARQUE + S_DOCUMENTOS + S_OBSERVACIONES + S_CONFIANZA_GENERAL + JSON_FIN
)


# ══════════════════════════════════════════════════════════════════════
# PIEZAS COMUNES DE LOS TRES HILOS
# ══════════════════════════════════════════════════════════════════════

def _system_categoria(enfoque):
    return (
        "You are a certified security supervisor and CTPAT compliance specialist at an industrial facility. "
        f"{enfoque} "
        "All inputs refer to ONE transport access event. Other specialists review the remaining documents "
        "of the same event in parallel, so stay focused on your own category. "
        "You ONLY extract information that is clearly visible or printed in the provided files. "
        "You NEVER invent, estimate, or hallucinate data, and you NEVER let data from one person, vehicle, "
        "remolque, contenedor, or cargo line overwrite or merge with data belonging to a different one. "
        "If a field is not present in any document, return null — never guess. "
        "Always respond with a single valid JSON object and nothing else — "
        "no markdown, no backticks, no explanation, no preamble."
    )


def _b_categoria(boton, categoria):
    return (
        f"Every file in this batch was uploaded by the gate guard under the '{boton}' button, so all of them "
        "are expected to be documents of that category. Still, ALWAYS classify each file by what it really "
        "shows, never by the button alone. If a file clearly belongs to a different category (the guard "
        "pressed the wrong button — e.g. a vehicle registration card uploaded as a driver document), label it "
        "with its real type in `documentos_detectados`, list it in `fuera_de_categoria` with the category it "
        "belongs to, mention it in `observaciones`, and do not force its data into this category's fields. "
        "A document whose main purpose is this category but that also mentions data of another category "
        "(e.g. a carta porte that names the driver and the tractor plate) is NOT out of category. "
        f"The categories are: conductor (documents that identify the driver), vehiculo (documents and photos "
        f"of the tractor/truck, its trailers and containers as physical units), carga (documents and photos "
        f"of the shipment and its cargo). This pass is: {categoria}."
        "\n\n"
    )


S_FUERA_DE_CATEGORIA = (
    '  "fuera_de_categoria": [\n'
    '    {\n'
    '      "fuente": "string — imagen_N of a file that clearly belongs to another category (see the category rule above)",\n'
    '      "categoria": "string — one of: conductor, vehiculo, carga — the category that file really belongs to"\n'
    '    }\n'
    '  ],\n'
)


# ══════════════════════════════════════════════════════════════════════
# HILO 1 — DOCUMENTO DEL CONDUCTOR
# ══════════════════════════════════════════════════════════════════════

SYSTEM_CONDUCTOR = _system_categoria(
    "In this pass you ONLY review the documents that identify the DRIVER (operador) of the unit: driving "
    "licenses, official IDs, company badges, medical fitness certificates and photos of the driver. Your job "
    "is to establish who is driving, with which license, and whether that license is valid — the data a "
    "gate needs to admit a commercial truck driver."
)

B_CATALOGO_CONDUCTOR = (
    "DOCUMENTS THAT CAN ARRIVE IN THIS CATEGORY, how to label them (`documentos_detectados[].tipo`) and what "
    "to extract from each one:\n"
    "1. LICENCIA FEDERAL DE CONDUCTOR (Mexico): issued by SICT / SCT (Secretaría de Infraestructura, "
    "Comunicaciones y Transportes, formerly Secretaría de Comunicaciones y Transportes), Dirección General de "
    "Autotransporte Federal; titled 'Licencia Federal de Conductor'. It may be the plastic card, a printed "
    "copy, or the digital license shown on a phone screen (with a QR). It shows the license number, the "
    "category/type (tipo A, B, C, D, E or F — e.g. B for general cargo, E for hazardous materials), validity, "
    "name, CURP and photo. -> tipo `licencia`. Extract `nombre`, `no_licencia`, `tipo_licencia` (e.g. "
    "'Federal tipo B'), `vigencia_licencia`, `curp`, `rfc` if printed, `fecha_nacimiento`.\n"
    "2. LICENCIA DE CONDUCIR ESTATAL (Mexico): issued by a state transit/mobility agency (Secretaría de "
    "Movilidad, Dirección de Tránsito, Control Vehicular de a state). Types such as A (automovilista), B / C "
    "(chofer), D (motociclista), E, or the state's own naming. -> tipo `licencia`. Same fields; "
    "`tipo_licencia` as 'Estatal <type> (<state>)', e.g. 'Estatal Chofer (Nuevo León)'.\n"
    "3. FOREIGN LICENSE / CDL (Commercial Driver License from the USA or Canada, or another country's "
    "license): labels like 'DL', 'LIC NO', 'CLASS A', 'EXP', 'DOB'. -> tipo `licencia`. US dates are "
    "MM/DD/YYYY. `tipo_licencia` as printed, e.g. 'CDL Class A (Texas)'.\n"
    "4. INE / IFE — CREDENCIAL PARA VOTAR (Mexico, Instituto Nacional Electoral): -> tipo "
    "`identificacion_chofer`, NEVER `licencia`, even if the guard named the file 'licencia'. It prints NOMBRE "
    "as three lines in this order: apellido paterno, apellido materno, given name(s) — rebuild `nombre` as "
    "given name(s) + apellido paterno + apellido materno. 'CLAVE DE ELECTOR' is NOT a license number: put it "
    "in `no_identificacion`, never in `no_licencia`. 'VIGENCIA 2024 - 2034' is the validity of the voter ID, "
    "NEVER the license validity: put its end (e.g. '2034') in `vigencia_identificacion` and leave "
    "`vigencia_licencia` null unless a real license is also present. Also extract `curp` and "
    "`fecha_nacimiento`.\n"
    "5. PASAPORTE (Mexican or foreign): -> tipo `identificacion_chofer`. Passport number to "
    "`no_identificacion`, expiration to `vigencia_identificacion`, plus `nombre` and `fecha_nacimiento`. The "
    "machine-readable lines (MRZ) can confirm the name and dates.\n"
    "6. GAFETE / CREDENCIAL DE EMPRESA (carrier or contractor company badge): -> tipo `identificacion_chofer`. "
    "Extract `nombre`, the company name into `empresa` and the employee/operator number into `no_empleado`. "
    "That number is NEVER `no_licencia` (see the driver-identification rule below).\n"
    "7. CONSTANCIA DE APTITUD PSICOFÍSICA / EXAMEN MÉDICO (SICT Medicina Preventiva en el Transporte, or the "
    "medical certificate a federal driver must carry): not in the closed list -> use the descriptive label "
    "'constancia de aptitud psicofísica'. Extract its expiration into `vigencia_apto_medico` and the driver's "
    "`nombre` if printed.\n"
    "8. FOTO DEL CONDUCTOR (a photo of the driver's face, a selfie at the gate): -> tipo `foto_conductor`. "
    "Only extract data that is printed on something visible in the photo (e.g. a name on a badge); never "
    "infer a name from a face.\n"
    "9. BACK SIDE of a license or ID (restrictions, blood type, donor status, barcode/QR): same tipo as the "
    "front of that document. It belongs to the same person; use it to complete the front's data, never as "
    "a second person.\n"
    "10. OTHER PERSONAL DOCUMENTS (printed CURP, constancia de situación fiscal with the driver's RFC, IMSS "
    "card): use a short descriptive Spanish label (e.g. 'CURP impresa', 'constancia de situación fiscal') and "
    "use them only to fill `curp` / `rfc` / `nombre`.\n"
    "\n"
    "IMPORTANT ON WHO IS WHO: all documents normally belong to ONE driver. If the documents clearly belong to "
    "TWO different people, the one with the driving license (or, without a license, the one named as "
    "operador) is the driver; put the other person's full name in `acompanante`. If you cannot tell which "
    "one drives, keep the license holder as the driver and explain it in `observaciones`. If two documents "
    "of the same person print the name slightly differently, use the most complete version. "
    "Compare the name on every driver document: a mismatch between the license and the ID is a CTPAT flag — "
    "report it in `observaciones` and lower `confianza`. "
    "Copy every number exactly as printed (letters, digits, dashes), never normalized or completed. "
    "\n\n"
)

S_CONDUCTOR_DETALLE = (
    '  "conductor": {\n'
    '    "nombre": "string — driver full name, given name(s) first then surnames (see INE rule above), from a license, ID or badge, or null",\n'
    '    "no_licencia": "string — driver license number exactly as printed, ONLY from a driving license document (items 1-3 above), or null",\n'
    '    "tipo_licencia": "string — license type/category and issuer as printed (e.g. Federal tipo B, Estatal Chofer (Nuevo León), CDL Class A (Texas)), or null",\n'
    '    "vigencia_licencia": "string — license expiration date in YYYY-MM-DD format, ONLY from a driving license document, or null",\n'
    '    "rfc": "string — RFC if shown on any document, or null",\n'
    '    "curp": "string — CURP exactly as printed, or null",\n'
    '    "fecha_nacimiento": "string — date of birth in YYYY-MM-DD format, or null",\n'
    '    "tipo_identificacion": "string — official ID presented besides the license: INE, Pasaporte, Gafete, or the document\'s own name, or null",\n'
    '    "no_identificacion": "string — number of that ID (clave de elector, passport number), exactly as printed, or null",\n'
    '    "vigencia_identificacion": "string — expiration of that ID: YYYY-MM-DD, or the year alone when only a year is printed (e.g. 2034), or null",\n'
    '    "empresa": "string — company name printed on a badge or company credential, or null",\n'
    '    "no_empleado": "string — employee/operator number from a badge or company credential, or null",\n'
    '    "vigencia_apto_medico": "string — expiration of the medical fitness certificate in YYYY-MM-DD format, or null",\n'
    '    "acompanante": "string — co-driver or helper full name if a second person\'s document is present, or null"\n'
    '  },\n'
)

S_CONFIANZA_CONDUCTOR = (
    '  "confianza": "string — alto: the driver\'s name and either a driving license or an official ID are legible, with no conflict between documents | medio: the license is missing or some secondary field is illegible, but the driver is identified | bajo: no legible document identifies the driver, or documents disagree on the driver\'s name"\n'
)

PROMPT_CONDUCTOR = (
    B_NUMERACION
    + _b_categoria('Documento del conductor', 'conductor')
    + B_CATALOGO_CONDUCTOR
    + B_CONDUCTOR_ID + B_FECHAS + JSON_INICIO
    + S_CONDUCTOR_DETALLE + S_DOCUMENTOS + S_FUERA_DE_CATEGORIA
    + S_OBSERVACIONES + S_CONFIANZA_CONDUCTOR + JSON_FIN
)


# ══════════════════════════════════════════════════════════════════════
# HILO 2 — DOCUMENTO DEL VEHÍCULO
# ══════════════════════════════════════════════════════════════════════

SYSTEM_VEHICULO = _system_categoria(
    "In this pass you ONLY review the documents and photos of the physical units: the tractor or truck, "
    "its trailers (remolques) and containers — registration cards (tarjeta de circulación) for tractors and "
    "trailers, temporary import permits of trailers, and photos of the units, their plates and seals. Your "
    "job is to identify every unit (plates, economic numbers, type, brand, color) and to match each "
    "registration card to the unit it belongs to."
)

B_CATALOGO_VEHICULO = (
    "DOCUMENTS THAT CAN ARRIVE IN THIS CATEGORY, how to label them (`documentos_detectados[].tipo`) and what "
    "to extract from each one:\n"
    "1. TARJETA DE CIRCULACIÓN FEDERAL (Mexico, SICT / SCT, 'Dirección General de Autotransporte Federal', "
    "'Servicio de Autotransporte Federal'). It can belong to the tractor OR to a trailer — decide which by "
    "its CLASE / TIPO fields, never by the button or the file name: "
    "tractor classes are C2, C3 (rigid trucks) and T2, T3 (tractocamión), with TIPO such as TRACTOCAMIÓN, "
    "CAMIÓN UNITARIO; trailer classes are S1, S2, S3 (semirremolque) and R2, R3 (remolque), with TIPO such "
    "as CAJA SECA, CAJA REFRIGERADA, PLATAFORMA, TANQUE, GÓNDOLA, PORTACONTENEDOR. "
    "Tractor card -> tipo `tarjeta_circulacion_vehiculo`, its plate to `vehiculo.placa_tarjeta_circulacion`, "
    "plus `marca`, `modelo` (year), `niv`, `propietario`, `permiso_sict`. "
    "Trailer card -> tipo `tarjeta_circulacion_remolque`, and ALL its data goes to that trailer's entry in "
    "`remolques[]` (`placas_tarjeta_circulacion`, `tipo`, `marca`, `modelo`, `niv`) — NEVER to `vehiculo`, "
    "even if it is the only card in the batch. The plate on a federal card sits in a box labeled 'PLACAS', "
    "usually in the header; the long number labeled 'PERMISO DE RUTA' or 'PERMISO' is the SICT permit, not a "
    "plate. Handwritten notes on the card (an economic number, a plate written by hand) can help you match "
    "the card to a unit photographed in this batch, but the printed value under the explicit label always "
    "wins over a handwritten one.\n"
    "2. TARJETA DE CIRCULACIÓN ESTATAL (state registration of a pick up, van, torton or other local vehicle): "
    "-> tipo `tarjeta_circulacion_vehiculo`, same fields as a tractor card.\n"
    "3. PEDIMENTO / AVISO DE IMPORTACIÓN TEMPORAL DE REMOLQUE (temporary import of a foreign trailer): "
    "-> tipo `tarjeta_circulacion_remolque`; the trailer's plate, VIN (`niv`) and number go to its "
    "`remolques[]` entry.\n"
    "4. FOREIGN REGISTRATION (US 'Vehicle Registration', 'Cab Card', IRP apportioned registration): decide "
    "tractor vs trailer by its body type ('TRACTOR', 'TRUCK' vs 'TRAILER', 'SEMI', 'VAN TRAILER') and label it "
    "like items 1-3.\n"
    "5. PHOTO OF THE FRONT OF THE TRACTOR / TRUCK: -> tipo `foto_placa_vehiculo`. Read the plate on the "
    "bumper (Mexican federal cargo plates look like 12-AB-3C with the legend 'AUTOTRANSPORTE FEDERAL' and "
    "'CARGA') into `vehiculo.placa`, the brand from the grille logo (Freightliner, Kenworth, International, "
    "Volvo, Peterbilt, Mack, etc.) into `marca`, the main cab color into `color`, and the economic number "
    "painted on the bumper, doors or sides into `no_economico`.\n"
    "6. PHOTO OF A TRAILER (rear doors or side): not in the closed list -> descriptive label such as "
    "'foto trasera del remolque' or 'foto lateral del remolque'. Read the large painted unit number into that "
    "trailer's `no_caja`, the rear plate into its `placas`, the box type into `tipo` (swing doors and no "
    "refrigeration unit = caja_seca; a refrigeration unit on its front = caja_refrigerada; an open deck = "
    "plataforma), its color, any seal or lock visible on the doors into `no_sello_fisico`, and any damage in "
    "`comentarios`. A carrier logo or brand on the trailer is a hint for `vehiculo.transportista` only if no "
    "document names the carrier.\n"
    "7. PHOTO OF A CONTAINER OR ITS CHASSIS: descriptive label (e.g. 'foto del contenedor'). The ISO number "
    "(4 letters + 7 digits, e.g. ABCU1234567) goes to `no_contenedor`; the ISO size/type code printed next to "
    "it (e.g. 45G1 = 40HC, 22G1 = 20GP, 42G1 = 40GP, 45R1 = 40RF, 22R1 = 20RF) maps to `tipo`; the chassis "
    "plate goes to `placas`.\n"
    "8. PHOTO OF A PHYSICAL SEAL / LOCK on doors: descriptive label 'foto de sello de seguridad'; the number "
    "goes to `no_sello_fisico` of the unit it is attached to.\n"
    "9. OTHER UNIT DOCUMENTS (insurance policy, SICT permit, physical-mechanical inspection, emissions "
    "sticker): short descriptive Spanish label; use them only to confirm plates, VIN or carrier.\n"
    "\n"
    "IMPORTANT ON MATCHING UNITS: a tractor and its trailer(s) are DIFFERENT units — never put a trailer's "
    "plate, brand, model year or VIN into `vehiculo`. Match photos and cards of the same trailer by its unit "
    "number (`no_caja`), its plate, or its VIN; when a trailer card and a trailer photo show the same plate or "
    "number they are ONE entry in `remolques[]`, not two. "
    "\n\n"
)

S_VEHICULO_DETALLE = (
    '  "vehiculo": {\n'
    '    "transportista": "string — carrier company name (e.g. TRAMO TRANSPORTES MONTERREY SA DE CV), from the propietario/razón social of a card or a carrier name on the unit, or null",\n'
    '    "procedencia": "string — city or state of origin of the vehicle if visible on any document (e.g. the card\'s domicilio fiscal), or null",\n'
    '    "tipo_vehiculo": "string — one of: torton, camion, van, pick_up, pipa, volteo, trailer, or null. See DECISION RULE and CLOSED-LIST rule above. Never use caja_seca/caja_refrigerada/plataforma/etc here — those belong to remolques[].tipo.",\n'
    '    "marca": "string — truck/tractor brand (Kenworth, Freightliner, International, Volvo, etc.), or null",\n'
    '    "modelo": "string — truck model year if visible (e.g. 2019), ONLY from the tractor\'s own card, or null",\n'
    '    "color": "string — main cab color. PRIORITY: extract visually from vehicle/plate photos if provided. Fall back to text on registration card only if no vehicle photo is present. Use Spanish color names (Blanco, Negro, Rojo, Azul, Gris, Verde, Amarillo, Naranja, Cafe, Plateado, etc.), or null",\n'
    '    "placa": "string — tractor/cab license plate as read from a vehicle/plate photo or an incidental mention in another document, exactly as printed, or null",\n'
    '    "placa_tarjeta_circulacion": "string — tractor/cab license plate extracted EXCLUSIVELY from an explicit plate label on a tarjeta_circulacion_vehiculo document, exactly as printed, or null",\n'
    '    "no_economico": "string — carrier economic number / rótulo on the vehicle, or null",\n'
    '    "niv": "string — tractor VIN / NIV / número de serie exactly as printed on its own card, or null",\n'
    '    "propietario": "string — owner name on the tractor\'s card, or null",\n'
    '    "permiso_sict": "string — SICT/SCT federal permit number (permiso de ruta) on the tractor\'s card, or null"\n'
    '  },\n'
)

S_REMOLQUES_VEHICULO = (
    '  "remolques": [\n'
    '    {\n'
    '      "tipo": "string — trailer box type: caja_seca, plataforma, caja_refrigerada, ganadero, basculante, portavehiculos, caravana, or null. This is a CLOSED LIST (no otro option downstream) — see CLOSED-LIST rule above.",\n'
    '      "no_caja": "string — trailer box/unit number (número económico de caja) from registration card or visible on unit, or null",\n'
    '      "no_sello_fisico": "string — seal number read directly off a photograph of the physical seal/tag on this trailer, or null if no such photo is provided or none is legible.",\n'
    '      "placas": "string — trailer license plate as read from a photo or an incidental mention, exactly as printed, or null",\n'
    '      "placas_tarjeta_circulacion": "string — trailer license plate extracted EXCLUSIVELY from an explicit plate label on this trailer\'s own tarjeta/pedimento document, exactly as printed, or null",\n'
    '      "marca": "string — trailer brand from its own card or a visible plate/sticker (e.g. Lozano, Utility, Wabash, Great Dane), or null",\n'
    '      "modelo": "string — trailer model year from its own card, or null",\n'
    '      "niv": "string — trailer VIN / NIV exactly as printed on its own card or import permit, or null",\n'
    '      "color": "string — trailer color in Spanish (Blanco, Gris, Rojo, etc.), or null",\n'
    '      "comentarios": "string — any relevant note about this trailer (damage, anomaly, ambiguous document match, tipo that did not match the closed list, etc.), or null"\n'
    '    }\n'
    '  ],\n'
)

S_CONTENEDORES_VEHICULO = (
    '  "contenedores": [\n'
    '    {\n'
    '      "tipo": "string — ISO container type: 20GP, 40GP, 40HC, 20RF, 40RF, 40HR, 20OT, 40OT, 20FR, 40FR, iso_tank, 20VH, open_side, or null. This is a CLOSED LIST (no otro option downstream) — see CLOSED-LIST rule above.",\n'
    '      "no_contenedor": "string — official ISO container number exactly as printed (e.g. ECMU7740351, EGHU9785216), or null",\n'
    '      "no_caja": "string — internal facility box/asset number for this container, if separately assigned and distinct from no_contenedor, or null",\n'
    '      "no_sello_fisico": "string — seal number read directly off a photograph of the physical seal/tag on this container, or null if no such photo is provided or none is legible.",\n'
    '      "placas": "string — chassis plate if visible, or null",\n'
    '      "color": "string — container color in Spanish, or null",\n'
    '      "comentarios": "string — any relevant note about this container (damage, anomaly, tipo that did not match the closed list, etc.), or null"\n'
    '    }\n'
    '  ],\n'
)

S_CONFIANZA_VEHICULO = (
    '  "confianza": "string — alto: the tractor plate is legible and every trailer/container is identified by plate or number, with every registration card matched to its unit | medio: a secondary field is missing or a card could not be matched with certainty | bajo: no legible plate, or a card/plate contradicts the photos"\n'
)

PROMPT_VEHICULO = (
    B_NUMERACION
    + _b_categoria('Documento del vehículo', 'vehiculo')
    + B_CATALOGO_VEHICULO
    + B_LISTAS_CERRADAS + B_ARTICULACION + B_REMOLQUES_CONTENEDORES + B_PLACAS
    + B_FECHAS + JSON_INICIO
    + S_VEHICULO_DETALLE + S_REMOLQUES_VEHICULO + S_CONTENEDORES_VEHICULO
    + S_DOCUMENTOS + S_FUERA_DE_CATEGORIA
    + S_OBSERVACIONES + S_CONFIANZA_VEHICULO + JSON_FIN
)


# ══════════════════════════════════════════════════════════════════════
# HILO 3 — DOCUMENTO DE CARGA
# ══════════════════════════════════════════════════════════════════════

SYSTEM_CARGA = _system_categoria(
    "In this pass you ONLY review the documents and photos of the SHIPMENT: carta porte, invoices, purchase "
    "orders, packing lists, Bills of Lading, shipment notices/manifests, customs documents (pedimentos), "
    "port releases, Carta de Ruta, and photos of the cargo. Your job is to extract the shipment data and to "
    "attach every cargo line to the trailer or container that carries it. A shipment may include MULTIPLE "
    "remolques and MULTIPLE contenedores, each potentially carrying DIFFERENT cargo."
)

B_CATALOGO_CARGA = (
    "DOCUMENTS THAT CAN ARRIVE IN THIS CATEGORY, how to label them (`documentos_detectados[].tipo`) and what "
    "to extract from each one:\n"
    "1. CARTA PORTE (a CFDI with the Carta Porte complement, a 'carta de porte traslado', or a carrier's "
    "remisión/guía): -> tipo `carta_porte`. The ISSUER at the top is the carrier -> `vehiculo.transportista`. "
    "Remitente / 'se recogerá' -> the shipper (`embarque.proveedor_cliente`) and `embarque.origen`; "
    "destinatario / 'se entregará' -> `embarque.destino`; fecha de expedición or salida -> "
    "`embarque.fecha_embarque`; 'PEDIDO', 'ORDEN DE COMPRA' or 'PO' -> `embarque.no_orden_compra` (an 'ORDEN DE "
    "CARGA', 'REF. DE CARGA' or folio is a shipment reference, not a purchase order). It usually also lists "
    "the units and the driver: 'TRACTOR: <carrier> <economic number> <plate>' -> `vehiculo.no_economico` and "
    "`vehiculo.placa`; 'REMOLQUE(S): <carrier> <number> <length>' -> one `remolques[]` entry per trailer with "
    "that number in `no_caja` (a length such as 53' or 48' is NOT a plate and NOT a type); 'OPERADOR: "
    "<carrier> <number> <name>' -> `conductor.nombre` = the name only; the number next to the operator is an "
    "internal employee/operator number, NEVER `no_licencia` — only a value explicitly labeled as a license "
    "('LICENCIA', 'NUM LICENCIA', 'NumLicencia') goes there. A CFDI Carta Porte complement can also print "
    "'PermSCT', 'NumPermisoSCT', 'ConfigVehicular', 'PlacaVM' (tractor plate), 'SubTipoRem' and 'Placa' of each "
    "trailer, and the 'Operador' with RFC and NumLicencia — use them the same way.\n"
    "2. FACTURA / CFDI OF THE GOODS, PACKING LIST, ORDEN DE COMPRA / PURCHASE ORDER: -> tipo "
    "`factura_orden_compra`. Products, quantities, weights, lots and PO numbers go to `materiales`.\n"
    "3. SHIPMENT NOTICE / ASN / OEM SHIPMENT FORM (e.g. automotive 'SHIPMENT' forms with SHIP NO, MASTER BOL, "
    "CARRIER REF NO, CONVEYANCE IDENTIF., SEAL NO. and an ITEM#/PO# details table): -> tipo "
    "`factura_orden_compra` (it carries the PO numbers of the cargo). MASTER BOL -> `embarque.no_bl`; SHIP DATE "
    "-> `embarque.fecha_embarque`; SEAL NO. -> `no_sello_documento` of the unit; CONVEYANCE IDENTIF. (and the "
    "trailer number inside CARRIER REF NO, after the carrier's SCAC code) identify the trailer -> `no_caja`. "
    "'CONVEYANCE TYPE: Container' on these forms is a generic word for the box being shipped: create a "
    "`contenedores[]` entry ONLY when an ISO container number (4 letters + 7 digits) is printed; a plain "
    "numeric unit id is a trailer -> `remolques[]`. The ITEM# blocks follow the repeating-item rule below.\n"
    "4. BILL OF LADING / CONOCIMIENTO DE EMBARQUE (maritime or land BL): -> tipo `conocimiento_embarque_bl`. "
    "BL number, shipper/consignee, ports, containers with their seals, weights, volumes and package counts, "
    "linked per container as the cargo-to-unit rule below explains.\n"
    "5. CARTA DE RUTA (Dominican Ministerio de Hacienda / Dirección General de Aduanas internal-transit "
    "authorization): -> tipo `carta_de_ruta`. Container number, sello control, chofer, compañía transportista "
    "(see the driver-identification rule below).\n"
    "6. PEDIMENTO DE IMPORTACIÓN / EXPORTACIÓN (Mexican customs declaration of the goods): descriptive label "
    "'pedimento aduanal' -> `embarque.no_pedimento`. (A temporary import permit of a TRAILER is a vehicle "
    "document, not cargo: list it in `fuera_de_categoria` as vehiculo.)\n"
    "7. PORT RELEASE / AUTORIZACIÓN DE SALIDA DE PUERTO: descriptive label 'autorización de salida de "
    "puerto' -> `embarque.no_autorizacion_puerto`.\n"
    "8. PHOTOS OF THE CARGO (inside of the box, pallets, labels on the goods, loading in progress): -> tipo "
    "`evidencia_carga`. Read product labels into `materiales` only when they are legible; a seal photographed "
    "on the doors goes to `no_sello_fisico` of that unit. A photo of an EMPTY box or container: descriptive "
    "label 'foto de caja vacía', mention it in `observaciones`.\n"
    "9. HAZARDOUS-MATERIAL DOCUMENTS (hoja de emergencia, safety data sheet, hazmat placards): short "
    "descriptive Spanish label, and flag the hazardous cargo in `observaciones`.\n"
    "\n"
    "Data of the vehicle or of the driver printed on these documents is secondary but useful: fill the "
    "`vehiculo` and `conductor` fields below ONLY with values explicitly printed on the cargo documents, so "
    "they can be cross-checked against the driver's and the vehicle's own documents. "
    "\n\n"
)

S_VEHICULO_DESDE_CARGA = (
    '  "vehiculo": {\n'
    '    "transportista": "string — carrier company name as printed on the carta porte / BL (the issuer of a carta porte), or null",\n'
    '    "procedencia": "string — city or state of origin of the shipment if visible, or null",\n'
    '    "tipo_vehiculo": "string — one of: torton, camion, van, pick_up, pipa, volteo, trailer, or null. Only if the document states it (e.g. a CFDI ConfigVehicular such as T3S2 means trailer).",\n'
    '    "placa": "string — tractor/truck plate as printed on the cargo document, or null",\n'
    '    "no_economico": "string — tractor/truck economic number as printed on the cargo document, or null"\n'
    '  },\n'
)

S_CONDUCTOR_DESDE_CARGA = (
    '  "conductor": {\n'
    '    "nombre": "string — driver (operador / chofer) full name as printed on the cargo document, or null",\n'
    '    "no_licencia": "string — ONLY a value explicitly labeled as the driver\'s license number, or null",\n'
    '    "rfc": "string — driver RFC if printed, or null",\n'
    '    "no_empleado": "string — operator/employee number printed next to the driver\'s name, or null"\n'
    '  },\n'
)

S_CONFIANZA_CARGA = (
    '  "confianza": "string — alto: the key cargo documents are legible, every cargo line is attached to a unit (or there is only one unit), and seals/dates/units agree across documents | medio: 1-2 documents illegible or secondary fields missing | bajo: key cargo documents missing/illegible, or inconsistencies (unlinked cargo, conflicting seal numbers, conflicting dates, conflicting unit numbers) across sources"\n'
)

PROMPT_CARGA = (
    B_NUMERACION
    + _b_categoria('Documento de carga', 'carga')
    + B_CATALOGO_CARGA
    + B_CARGA_POR_UNIDAD + B_MANIFIESTOS + B_LISTAS_CERRADAS + B_REMOLQUES_CONTENEDORES
    + B_PLACAS + B_SELLOS + B_CONDUCTOR_ID + B_FECHAS + JSON_INICIO
    + S_VEHICULO_DESDE_CARGA + S_CONDUCTOR_DESDE_CARGA
    + S_REMOLQUES + S_CONTENEDORES + S_MATERIALES + S_EMBARQUE
    + S_DOCUMENTOS + S_FUERA_DE_CATEGORIA
    + S_OBSERVACIONES + S_CONFIANZA_CARGA + JSON_FIN
)


# ══════════════════════════════════════════════════════════════════════
# SELECCIÓN DE PROMPT Y CATEGORÍA
# ══════════════════════════════════════════════════════════════════════

PROMPTS = {
    'general': (SYSTEM_GENERAL, PROMPT_GENERAL, 8000),
    'conductor': (SYSTEM_CONDUCTOR, PROMPT_CONDUCTOR, 3000),
    'vehiculo': (SYSTEM_VEHICULO, PROMPT_VEHICULO, 4000),
    'carga': (SYSTEM_CARGA, PROMPT_CARGA, 8000),
}


def _sin_acentos(texto):
    texto = unicodedata.normalize('NFKD', str(texto or ''))
    return ''.join(c for c in texto if not unicodedata.combining(c)).lower().strip()


# Hints que mandan web y app: el de los 3 botones ("Documento del conductor:
# ...") o, en el detalle de la visita, el label del tipo ya guardado
# (config/documentos-transportista.ts). Se busca por palabra completa.
_PALABRAS_CATEGORIA = (
    ('conductor', ('licencia', 'identificacion', 'conductor', 'chofer', 'operador', 'ine', 'gafete', 'pasaporte')),
    ('vehiculo', ('tarjeta de circulacion', 'placa', 'vehiculo', 'tracto', 'tractocamion', 'remolque')),
    ('carga', ('carga', 'carta porte', 'factura', 'orden de compra', 'bl', 'embarque', 'contenedor',
               'caja vacia', 'evidencia', 'manifiesto', 'pedimento', 'carta de ruta')),
)


def categoria_de_hint(hint):
    """'conductor' | 'vehiculo' | 'carga' para un tipo_hint, o None si no se reconoce."""
    h = _sin_acentos(hint)
    if not h:
        return None
    for categoria, prefijo in (('conductor', 'documento del conductor'),
                               ('vehiculo', 'documento del vehiculo'),
                               ('carga', 'documento de carga')):
        if h.startswith(prefijo):
            return categoria
    for categoria, palabras in _PALABRAS_CATEGORIA:
        if any(re.search(rf'\b{re.escape(p)}\b', h) for p in palabras):
            return categoria
    return None


# ══════════════════════════════════════════════════════════════════════
# FUSIÓN DE LOS HILOS — código, no LLM
# ══════════════════════════════════════════════════════════════════════

CAMPOS_VEHICULO = ('transportista', 'procedencia', 'tipo_vehiculo', 'marca', 'modelo', 'color', 'placa',
                   'placa_tarjeta_circulacion', 'no_economico', 'niv', 'propietario', 'permiso_sict')
CAMPOS_CONDUCTOR = ('nombre', 'no_licencia', 'tipo_licencia', 'vigencia_licencia', 'rfc', 'curp',
                    'fecha_nacimiento', 'tipo_identificacion', 'no_identificacion', 'vigencia_identificacion',
                    'empresa', 'no_empleado', 'vigencia_apto_medico', 'acompanante')
CAMPOS_EMBARQUE = ('proveedor_cliente', 'no_orden_compra', 'no_bl', 'no_pedimento', 'no_autorizacion_puerto',
                   'origen', 'destino', 'fecha_embarque')

# Quién manda en cada sección: el primero con valor gana, los demás solo
# llenan huecos. 'general' son los archivos sin categoría (prompt de antes).
PRIORIDAD = {
    'vehiculo': ('vehiculo', 'general', 'carga', 'conductor'),
    'conductor': ('conductor', 'general', 'carga', 'vehiculo'),
    'embarque': ('carga', 'general', 'vehiculo', 'conductor'),
    'unidades': ('vehiculo', 'general', 'carga', 'conductor'),
}
_NIVEL_CONFIANZA = {'bajo': 0, 'medio': 1, 'alto': 2}
_ETIQUETA = {'conductor': 'Conductor', 'vehiculo': 'Vehículo', 'carga': 'Carga', 'general': 'General'}


def _vacio(valor):
    return valor is None or (isinstance(valor, str) and not valor.strip()) or valor == [] or valor == {}


def _clave(valor):
    return re.sub(r'[^0-9A-Z]', '', _sin_acentos(valor).upper())


def _mismo_nombre(a, b):
    """Mismas palabras sin importar el orden (la INE pone apellidos primero)."""
    pa, pb = set(_sin_acentos(a).split()), set(_sin_acentos(b).split())
    return bool(pa) and bool(pb) and (pa <= pb or pb <= pa)


def _ids_unidad(unidad):
    claves = set()
    for campo in ('no_contenedor', 'no_caja', 'placas', 'placas_tarjeta_circulacion', 'niv'):
        k = _clave(unidad.get(campo))
        if len(k) >= 4:
            claves.add(k)
    return claves


def _mismo_id(x, y):
    """Iguales, o uno es el otro con prefijo/sufijo pegado ('LARMEX531270' / '531270')."""
    corto, largo = sorted((x, y), key=len)
    return corto == largo or (len(corto) >= 4 and (largo.startswith(corto) or largo.endswith(corto)))


def _coinciden(a, b):
    """Dos unidades son la misma si comparten un identificador."""
    return any(_mismo_id(x, y) for x in _ids_unidad(a) for y in _ids_unidad(b))


def _choca(a, b):
    """Los dos traen número de unidad y no se parecen: son unidades distintas."""
    for campo in ('no_contenedor', 'no_caja'):
        x, y = _clave(a.get(campo)), _clave(b.get(campo))
        if x and y and not _mismo_id(x, y):
            return True
    return False


def _completar_unidad(base, nueva):
    for campo, valor in nueva.items():
        if campo == 'materiales':
            base['materiales'] = (base.get('materiales') or []) + (valor or [])
        elif campo == 'comentarios':
            if valor and valor not in (base.get('comentarios') or ''):
                base['comentarios'] = f"{base['comentarios']} {valor}" if base.get('comentarios') else valor
        elif _vacio(base.get(campo)) and not _vacio(valor):
            base[campo] = valor


def _fusionar_unidades(listas):
    """listas: [(categoria, [unidad, ...])] ya en orden de prioridad."""
    fusion = []
    for _, unidades in listas:
        unidades = [u for u in (unidades or []) if isinstance(u, dict)]
        for u in unidades:
            pareja = next((f for f in fusion if _coinciden(f, u)), None)
            # Sin identificador común: si de cada lado hay una sola unidad y
            # no chocan sus números, es la misma (p. ej. la tarjeta del remolque
            # y la carta porte que lo menciona sin placas).
            if pareja is None and len(fusion) == 1 and len(unidades) == 1 and not _choca(fusion[0], u):
                pareja = fusion[0]
            if pareja is None:
                fusion.append(dict(u, materiales=list(u.get('materiales') or [])))
            else:
                _completar_unidad(pareja, u)
    return fusion


def _seccion(resultados, nombre, campos, orden):
    seccion = {campo: None for campo in campos}
    for categoria in orden:
        for datos in resultados.get(categoria, []):
            origen = datos.get(nombre) if isinstance(datos.get(nombre), dict) else {}
            for campo, valor in origen.items():
                if _vacio(seccion.get(campo)) and not _vacio(valor):
                    seccion[campo] = valor
    return seccion


def fusionar(resultados):
    """
    resultados: {categoria: [datos, ...]} con `fuente` ya en numeración
    global. Regresa un solo dict con la forma del prompt original.
    """
    notas = []
    vehiculo = _seccion(resultados, 'vehiculo', CAMPOS_VEHICULO, PRIORIDAD['vehiculo'])

    # Los datos de conductor que traen otros hilos solo completan al de la
    # identificación si hablan de la misma persona.
    nombre_id = next((d['conductor']['nombre'] for d in resultados.get('conductor', [])
                      if isinstance(d.get('conductor'), dict) and not _vacio(d['conductor'].get('nombre'))), None)
    def _misma_persona(categoria, datos):
        otro = (datos.get('conductor') or {}).get('nombre') if isinstance(datos.get('conductor'), dict) else None
        return categoria == 'conductor' or not nombre_id or _vacio(otro) or _mismo_nombre(nombre_id, otro)
    conductor = _seccion({c: [d for d in lista if _misma_persona(c, d)] for c, lista in resultados.items()},
                         'conductor', CAMPOS_CONDUCTOR, PRIORIDAD['conductor'])
    embarque = _seccion(resultados, 'embarque', CAMPOS_EMBARQUE, PRIORIDAD['embarque'])

    # La empresa del gafete sirve de transportista si nadie más lo dijo.
    if _vacio(vehiculo.get('transportista')) and conductor.get('empresa'):
        vehiculo['transportista'] = conductor['empresa']

    # Cruces CTPAT: lo que dicen los documentos de carga contra los del
    # conductor y del vehículo.
    def _valores(categoria, seccion, campo):
        return [d[seccion][campo] for d in resultados.get(categoria, [])
                if isinstance(d.get(seccion), dict) and not _vacio(d[seccion].get(campo))]

    for nombre in _valores('carga', 'conductor', 'nombre'):
        if nombre_id and not _mismo_nombre(nombre_id, nombre):
            notas.append(f"El operador de los documentos de carga ({nombre}) no coincide con la identificación del conductor ({nombre_id}).")
    placas_unidad = {_clave(p) for campo in ('placa', 'placa_tarjeta_circulacion')
                     for p in _valores('vehiculo', 'vehiculo', campo)}
    for placa in _valores('carga', 'vehiculo', 'placa'):
        if placas_unidad and _clave(placa) not in placas_unidad:
            notas.append(f"La placa del tracto en los documentos de carga ({placa}) no coincide con la del vehículo ({', '.join(sorted(placas_unidad))}).")

    orden = PRIORIDAD['unidades']
    remolques = _fusionar_unidades([(c, d.get('remolques')) for c in orden for d in resultados.get(c, [])])
    contenedores = _fusionar_unidades([(c, d.get('contenedores')) for c in orden for d in resultados.get(c, [])])
    if remolques and vehiculo.get('tipo_vehiculo') in (None, ''):
        vehiculo['tipo_vehiculo'] = 'trailer'

    materiales, documentos, observaciones, confianzas = [], [], [], []
    for categoria in ('conductor', 'vehiculo', 'carga', 'general'):
        for datos in resultados.get(categoria, []):
            materiales += [m for m in (datos.get('materiales') or []) if isinstance(m, dict)]
            documentos += [d for d in (datos.get('documentos_detectados') or []) if isinstance(d, dict)]
            if datos.get('observaciones'):
                observaciones.append(f"[{_ETIQUETA[categoria]}] {datos['observaciones']}")
            nivel = _NIVEL_CONFIANZA.get(_sin_acentos(datos.get('confianza')))
            if nivel is not None:
                confianzas.append(nivel)

    def _orden_doc(d):
        m = re.search(r'(\d+)$', str(d.get('fuente') or ''))
        try:
            pagina = int(d.get('pagina') or 0)
        except (TypeError, ValueError):
            pagina = 0
        return (int(m.group(1)) if m else 10 ** 6, pagina)
    documentos.sort(key=_orden_doc)

    observaciones += notas
    confianza = None
    if confianzas:
        nivel = min(confianzas)
        if notas:
            nivel = min(nivel, _NIVEL_CONFIANZA['medio'])
        confianza = next(k for k, v in _NIVEL_CONFIANZA.items() if v == nivel)

    return {
        'vehiculo': vehiculo,
        'conductor': conductor,
        'remolques': remolques,
        'contenedores': contenedores,
        'materiales': materiales,
        'embarque': embarque,
        'documentos_detectados': documentos,
        'observaciones': ' '.join(observaciones) or None,
        'confianza': confianza,
    }
