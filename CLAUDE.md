# Watchdog PickD

Daemon de la MacBook de Bay 2 que maneja el AS400 (Mocha TN5250) para PickD: captura las órdenes nuevas y las que PickD pide, las publica en `as400_captures` y las envía como picking lists cuando PickD las trae (`door.py`); relee el stock que PickD pide, llena el catálogo de bicis y los teléfonos de los dealers desde el AS400.

> **Sin PDFs ni pantalla propia desde el 10 dic 2026 (decisión de Rafael).** Se quitaron el
> lector de PDFs (`watcher.py`, `extractor.py`, `pdfplumber`, `watchdog` y su LaunchAgent
> `com.antigravity.watchdog-pickd`, que `update.sh` desinstala una vez), la web de Bay 2 de
> `app.py` (Flask: capturar a mano, archivar, Send, Maintenance, el botón ⟳; nadie la abría
> desde el 6 nov), `maintenance.py` con el backfill de cuentas, `migrations.py` (las 12
> columnas ya existen en prod y en las migraciones de PickD) y la exploración de pantallas
> del dealer (apagada desde el 29 sep). Medido antes en prod: 1 PDF en 30 días, ninguna
> captura manual desde el 4 nov. `app.py` sólo arranca los hilos y responde `/api/version`.
> Es el paso previo a portar el watcher a Rust (rust-anything).

> **El watcher reinicia solo la sesión del AS400 (11 oct 2026, decisión de Rafael).** Si la sesión del AS400
> se cae o congela (pantalla de búsqueda vacía, Sign On, o desconexión), `auto_scanner` abre una ventana nueva
> con `Cmd+N`, cierra la muerta detrás (`Ctrl+Shift+Tab` + `Cmd+W` + `Enter`), se reautentica vía `bootstrap_session`
> y reintenta la captura (`AS400_AUTO_RESTART=1` por defecto; `0` desactiva). Sujeto a una **única regla de inactividad
> de 60 s** (`AS400_RESTART_IDLE_SEC`, que también gobierna `hard_restart`) y `operator_sentinel.hands_off()`. Si un reinicio
> falla, aplica espera exponencial creciente (4, 8, 16, 32, 64 min tope; un éxito vuelve la cuenta a 4). Cada intento se
> registra en el log local como `session_restart` (antes en `as400_screens`; quitado el 21 dic 2026 por Disk IO de Supabase).

> **Una orden que el AS400 no abre se aparta, no reinicia (28 oct 2026, #64).** La 882082 existía
> pero su búsqueda volvía vacía; el escáner lo leyó como sesión muerta y reinició 69 veces con el
> cursor parado. Ahora, antes de reiniciar, se prueba la última orden capturada: si esa abre, la
> sesión está bien y el número se **aparta** en `.scan_parked.json` (`SCAN_PARKED_PATH`), el cursor
> sigue, y `run_scan_step` lo repasa cada 15 min (`PARKED_REVISIT_SEC`) hasta 3 días
> (`PARKED_MAX_AGE_SEC`). Si por fin abre, entra como cualquier captura y sale de la lista.

> **Un `Invalid Order Number` sólo se cree si la sesión demuestra que está viva (21 dic 2026, #882580).**
> La sesión de Bay 2 quedó congelada mostrando «Invalid Order Number, REENTER» y desde las 08:39 NY
> el barrido dejó parada la 882580 (real) en `not_found` y una petición de PickD contestó
> «Not in AS400». La única señal es la prueba con la última orden capturada (`_probe_known_order`,
> no «pantalla sin cambio», porque el AS400 repinta un `Invalid` idéntico al limpiar el campo):
> (1) `is_empty_order_search_screen` excluye `Invalid`, así que nunca se aparca;
> (2) en el barrido se prueba a partir del segundo `not_found` seguido del mismo número (y si la
> conocida abre, la sesión queda marcada viva `SESSION_PROVEN_ALIVE_SEC`, por defecto
> `max(NOT_FOUND_WAIT_SEC * 3, 3600)` — 1 h con la espera normal de 20 min —, sólo para el barrido);
> en `serve_request` **siempre** se prueba en el momento y, si la conocida abre, se reteclea una vez
> el número antes de contestar `not_in_as400`;
> (3) sin orden conocida con la que probar nunca se reinicia (barrido → `not_found`, petición →
> `retry`/`incomplete` hasta fallar al 3er intento);
> (4) cualquier fallo posterior a un `Invalid` (prueba con la conocida, aunque sea `CaptureError`
> tras F5 sin `.screen`, retecleo de la petición, o reintento inmediato tras un reinicio nacido de
> un `Invalid` con `allow_restart=False`) pasa por un único punto de decisión
> (`_after_invalid_failure`), que **relee la pantalla actual** del terminal (si la lectura falla,
> se trata como bloqueado), aplica `blocks_restart`, `OPERATOR_SCREENS`, backoff y tope de 1 intento
> de reinicio por número cada 20 min (`SCAN_INVALID_RESTART_COOLDOWN_SEC`), salga bien o mal. Desde
> ahí nunca sale `unavailable`: devuelve `incomplete` (o `retry`/`incomplete` en petición) con
> `as400_ok=False` y `as400_parked` para que el latido no marque el AS400 sano sin disparar
> `_recover_unavailable` ni `bootstrap_session`.
> - **Pendiente (preexistente):** al paginar artículos tras F5 en `as400_capture.py`, puede pulsar
>   `Enter` una vez sobre una pantalla ajena (`Sign On`, desconexión, `Customer Display`) antes de
>   detenerse por pantalla estancada.

> **Una orden pedida desde la búsqueda de PickD se teclea antes que el barrido, sin mover el
> cursor (5 nov 2026, PR 2 de `docs/prds/ask-as400-from-search.md` en pickd-docs).** El board deja una
> fila `queued` en `as400_order_requests` (migración `20261105164051` de pickd, aplicada **antes**
> de mergear esto). `door.py` la lee cada tick (10 s de día, 300 s fuera; sólo las de < 60 min,
> las demás el board ya las enseña `expired`) y se la pasa a `auto_scanner.set_request_queue`.
> El bucle, tras la compuerta del operario y `capture_lock`, llama a `serve_request` en vez de
> `run_scan_step`. El escáner no toca la BD: deja eventos (`started`, `result`) que la puerta
> escribe en menos de 1 s (`request_events_ready` la despierta): `opening`, `not_in_as400`,
> `void`, `wont_open`, o de vuelta a `queued` (al tercer intento, `failed`). Una captura buena
> entra al caché como `pickd_request`, se publica en el acto y `as400_request_captured` decide en
> SQL (`in_pickd`, `shipped` por `Invoice No`, `held`, o `send` y la puerta la envía sin esperar
> al tick). Reglas que no se tocan:
> - **Nunca** `park`, `skip` ni `put(source="auto_scan")` en ese camino: adelantan el cursor, y
>   un error de dedo (892090) saltaría diez mil órdenes. `scanned_store.NOT_THE_SWEEP` excluye
>   `pickd_request` (y `manual_capture`) del cursor y de `latest_number`.
> - «No abre» es la misma prueba que b108f36 (`_another_order_opens`): si la última capturada
>   abre, la petición queda `wont_open`, **sin** apartar el número.
> - La petición despierta las esperas y hace ceder al catálogo (`_request`, como `_kick`) pero
>   **no** salta la compuerta del operario: con alguien en Bay 2 espera, y el latido lleva
>   `operator_seen_at` para que el board diga «in use». Un «get orders now» de Bay 2 va antes.
> - Una `opening` de más de 3 min que este proceso no tiene entre manos (un reinicio la cortó)
>   vuelve a `queued` (`recover_stuck_requests`).

> **El auto-deploy se paró solo, y así se ve (10 sep 2026).** Un push es el deploy
> (`auto_update.py`), pero `update.sh` hace `mkdir -p logs`, `logs/` no estaba en `.gitignore` y el
> gate leía `git status --porcelain` — que cuenta lo no trackeado. O sea: **el primer auto-update
> exitoso creó el directorio que bloqueó todos los siguientes**. Bay 2 estuvo 18 h en `812012d`
> diciendo «there are uncommitted changes here» cada 5 min a nadie (el poller solo loguea un motivo
> **nuevo**, que es la regla correcta y es también por lo que pasó desapercibido). Arreglado en los dos
> sitios: `logs/` ignorado y `dirty` con `--untracked-files=no` — `git pull --ff-only` **no** se niega
> por archivos sin trackear que no va a sobrescribir, así que el gate solo debe mirar trabajo local
> real. **Para saber qué corre de verdad:** `select version, seen_at from as400_watcher_heartbeat`; la
> versión se sella al arrancar el proceso, así que si no se mueve es que no se ha reiniciado.

> **El watcher tampoco decide de dónde se recoge (10 sep 2026).** `_to_cart_items` ya no asigna
> `location` / `sublocation` / `location_hint` / `distribution` ni publica `available_qty`: manda la
> línea con `location: None` y **PickD la planifica** al tomar la orden (`planPickForList`), contra el
> stock vivo y descontando lo que otras órdenes abiertas ya tienen apartado. Con eso murió el espejo
> `_is_return_to_stock` — la copia a mano de `isReturnToStock` de pickd — junto con el ranking
> PALLET > LINE > TOWER y la reserva por ubicación. Lo que **queda** aquí es transcripción y resolución
> de SKU: `_pick_by_stock` sigue eligiendo entre hermanos de variante por stock total, y
> `insufficient_stock` sigue saliendo del total menos lo reservado — nunca dependió de una ubicación,
> así que significa exactamente lo mismo que antes. Ojo: la reserva por SKU **ya no exige** que la
> línea tenga ubicación, o una orden sin planificar sería invisible para esa cuenta.

> **El watcher no combina órdenes (9 sep 2026).** Tenía un auto-combine por cliente en ventana de
> 24 h (`find_combinable_order_by_customer` + `combine_into_order`, paso 4 del pipeline) que metía la
> orden nueva en el `group_id` de otra del mismo cliente — incluida una en `double_checking`, o sea
> una que alguien estaba verificando en ese momento. PickD tuvo el mismo agujero por su lado
> (`auto_group_fedex_orders`, bug-023: #881394 se completó a los 5 segundos de nacer, sin una sola
> línea verificada) y allá se cerró con `group_is_held`. Acá se quitó entero, que era lo que
> correspondía: decidir que dos órdenes son un solo envío es una decisión de negocio, y la toma una
> persona en PickD con el botón Combine. `STOCK_HOLDING_STATUSES` es lo único que sobrevive de ese
> código, con su nombre real: los estados en los que una orden todavía reserva stock.

## Funcionalidades principales

- Captura de órdenes del AS400: barrido de las nuevas y las que PickD pide (`auto_scanner.py`)
- La puerta con PickD: publicar capturas, enviar las que se traen, AS400 check (`door.py`)
- Relectura de stock, catálogo de bicis, números de S/D libres y teléfonos de dealers en los huecos
- Deteccion de duplicados via hash SHA-256 (`pipeline.compute_hash`, en `pdf_import_log`)
- Creacion, append y reopen de ordenes (**combinar NO**: es decisión de PickD, con una persona confirmando)
- Resolucion de SKUs contra inventario (con fuzzy matching)
- Auto-start via launchd (macOS)

## Como correr

```bash
# 1. Crear y activar virtualenv
python3 -m venv venv
source venv/bin/activate

# 2. Instalar dependencias
pip install -r requirements.txt

# 3. Configurar variables de entorno
cp .env.example .env
# Editar .env con las credenciales de Supabase

# 4. Ejecutar
python3 app.py
```

En Bay 2 lo arranca el LaunchAgent `com.antigravity.pickd-app` (`scripts/install_autostart.py`
→ `scripts/start_pickd.py`).

## La puerta: pickd ve las capturas, Bay 2 ejecuta (8 sep 2026)

Rafael: *«el watcher se encarga de la parte operativa y pickd de la visual»*. `door.py` publica
cada entrada de la caché en `as400_captures` (migración `20260909030530` de pickd) — parseo,
ítems con `is_bike` embebido y grafía canónica, texto crudo — para que el Live Board pinte la
orden FedEx/regular con cliente, pallets, bicis y partes **antes** de que nadie la traiga. «Traer»
sólo marca `requested`; `door.py` la sondea cada 10 s de lunes a viernes de 06 a 19 h NY y cada 300 s fuera. El latido y la reconciliación pasan de 60 a 300 s en ese mismo horario nocturno y de fin de semana. La puerta envía por `process_order_text`. **Nada viaja de pickd a Bay 2**: este Mac está detrás del NAT.

Tres decisiones de diseño que no son obvias y hay que respetar al tocarlo:
- **No se publica desde `run_scan_step`.** Con la tabla ausente PostgREST daría 404 en cada
  captura y el escáner pasaría a una orden cada 5 min. Publica un reconciliador en su hilo,
  idempotente, con backoff — que además es el backfill.
- **El lock de envío es `door.sending`, por número de orden.** Sin él, dos envíos de la
  misma orden a la vez crearían dos filas (no hay UNIQUE en `order_number`). Hasta el 10 dic
  2026 lo compartía con el botón Send de Bay 2.
- **`door.busy` frena `auto_update`**: el envío no toma `capture_lock` y un reinicio a medias
  dejaría la fila en `sending` (se recupera a los 2 min, pero mejor no fabricarlo).

Las reglas de basura viven en `door.classify` (ebay → junk; sin cliente, página perdida, stale →
held; 8 días → archived) porque antes sólo corrían cuando alguien abría la UI de Bay 2.
`picking_lists.source` es ahora `as400` para todo lo que viene del terminal
(`supabase_client.source_for`). Apagar todo: `AS400_DOOR=0` + restart.

### Escucha en vez de sondeo cada 10 s (`work_listener.py`, 21 dic 2026)

Con `BAY2_WATCHER_DB_URL` puesta y `psycopg` instalado, `work_listener.py` mantiene una
conexión en el pooler de Supabase (puerto 5432, modo sesión, rol `bay2_watcher`) sólo de
lunes a viernes de 06 a 19 h NY (`door.is_daytime_ny`) y ejecuta `LISTEN bay2_work`.

- **Qué quita:** `door.py` pasa de ~3.450 llamadas/día a `bay2_poll_work` (casi todas vacías)
  a unos pocos drenajes por pedido más un tope de seguridad cada 5 min
  (`AS400_DOOR_LISTEN_SAFETY_SEC=300`, ~156 llamadas/día en las 13 h laborales). Usa una sola
  marca pegajosa `work_poll_pending` (se activa con aviso, confirmación de `LISTEN`, tope de
  300 s, fallo de la RPC o respuesta con 20 filas en cualquiera de las dos colas, y sólo se
  borra tras una RPC correcta que devuelva menos de 20 en ambas) con un único ritmo mínimo
  `poll_sec()` evaluado en el momento de la comprobación (excepto tras confirmar una nueva
  sesión de `LISTEN`, que consulta al instante). Una ráfaga durante el procesado produce un
  solo drenaje extra.
- **Degradación y horario:** fuera de horario cierra la conexión y sigue el ritmo de 300 s.
  Tras confirmar `LISTEN` despierta una vez a `door.py` para recoger lo que llegó mientras no
  escuchaba. Si la conexión cae (o falla `SELECT 1` de keepalive), reconecta con espera
  exponencial 1, 2, 4… hasta 60 s mientras `door.py` vuelve a 10 s (`poll_sec()`). Sin
  `BAY2_WATCHER_DB_URL` o sin `psycopg`, no arranca, lo loguea una vez y todo sigue como
  antes. Nunca escribe la URL ni la contraseña en los logs.
- **Certificado:** `certs/prod-ca-2021.crt` (Supabase Root 2021 CA), usado con
  `sslmode=verify-full` y `sslrootcert` (ajustable con `BAY2_WATCHER_SSLROOTCERT`).
- **Despliegue en Bay 2:** `auto_update.py` ejecuta `scripts/update.sh`, que detecta el cambio
  de `requirements.txt` (`venv/.requirements.sha256`) e instala `psycopg[binary]>=3.2` solo.
  El paso a mano en Bay 2 es añadir `BAY2_WATCHER_DB_URL` al `.env` y reiniciar
  `com.antigravity.pickd-app` (o correr `./scripts/update.sh`; `FORCE_DEPS=1 ./scripts/update.sh`
  si hiciera falta reinstalar dependencias).
- **Vuelta atrás:** quitar o vaciar `BAY2_WATCHER_DB_URL` en el `.env` de Bay 2 y reiniciar.
- **Pendiente (preexistente):** un pedido que cumple 60 min mientras se teclea puede
  publicarse; cerrar con una captura provisional hasta que door confirme `opening`.

## Actualizar: un push es el deploy (8 sep 2026)

> **Desde el 11 oct 2026 a `main` sólo se llega por PR: nunca push directo.** El deploy ahora
> es el merge del PR (Bay 2 lo ve igual, sondea `origin/main`). Lo rechaza `.githooks/pre-push`,
> que activa el `SessionStart` de `.claude/settings.json` (`core.hooksPath=.githooks`); en un
> clon a mano sin Claude, correr una vez `git config core.hooksPath .githooks`.

`auto_update.py` mira `origin` cada 5 minutos desde Bay 2 y, cuando es seguro, corre el
mismo `scripts/update.sh` que se corre a mano. **Pregunta esta máquina; GitHub no llama.**

**Lo que cuesta, medido en el repo real:** `git ls-remote` = **0,26 s por sondeo**, casi
todo espera de red y no CPU, 288 veces al día — menos de una décima de porcentaje de la
máquina y menos que dos capturas del AS400. `ls-remote` en vez de `fetch` **no escribe
nada** en el repo (ni objetos, ni `FETCH_HEAD`, ni refs), que es lo que corresponde a un
proceso que corre en una Mac donde alguien está trabajando. El `fetch` además sobraba:
`update.sh` hace su propio `git pull`.

**Que avisara GitHub sería mejor forma en abstracto y peor aquí**, y se mide igual: toda
vía de "que avise" exige o exponer esta Mac a internet o mantener un demonio con conexión
permanente (`cloudflared`, o un runner self-hosted de Actions, que es un long-poll
disfrazado de servicio). Cualquiera de los dos es **más** corriendo en la máquina, no
menos.

Se niega a actualizar **durante una captura** (`update.sh` reinicia los LaunchAgents y
dejaría a Mocha en una pantalla desconocida, perdiendo la orden), **mientras alguien usa
el Mac** (un reinicio le quita la UI de delante) y **con cambios sin commitear** (el pull
es `--ff-only` y fallaría igual; lo dice una vez, no cada cinco minutos). Si lanza una
actualización y `HEAD` no se mueve, no lo repite: algo va mal y repetirlo sólo enterraría
el motivo.

La decisión vive en `why_not_now()`, que es pura y está testeada — un argumento de
seguridad que sólo existiera dentro de un hilo en una Mac del almacén no lo podría
revisar nadie. Se apaga con `AUTO_UPDATE=0`.

**El repo es público a propósito, y así se queda** (decisión de Rafael, analizada en su momento;
escrita aquí el 7 dic 2026 porque una sesión la encontró sin documentar y propuso volverlo
privado). Público, Bay 2 sondea y hace `pull` sin credenciales: la computadora de la compañía
no guarda las credenciales de GitHub de Rafael. Pasarlo a privado rompería la autoactualización
en silencio (el daemon seguiría corriendo con su build viejo; lo delataría
`as400_watcher_heartbeat.version` quieta). Por eso **nunca se versiona un secreto aquí**: la
`service_role` y demás viven en el `.env` de Bay 2, y `.env.example` sólo lleva ejemplos.

## Actualizar a mano (un solo comando)

```bash
./scripts/update.sh        # rama actual: git pull + deps + reinicia LaunchAgents
./scripts/update.sh main   # o una rama especifica
```

Hace `git pull` (fast-forward), reinstala dependencias en el venv si cambió
`requirements.txt`, quita el LaunchAgent viejo de PDFs si sigue ahí y reinicia
`com.antigravity.pickd-app`.

**El esquema es de PickD.** El watcher escribe columnas de tablas de PickD, y
PostgREST **descarta en silencio** una columna que no existe: toda columna nueva que el
watcher escriba va antes en una migración de PickD, aplicada en prod antes de mergear
aquí. (`migrations.py` repetía los `ADD COLUMN IF NOT EXISTS` con `SUPABASE_DB_URL`; se
quitó el 10 dic 2026.)

### La clase de envío cuenta BICIS, no unidades (8 sep 2026)

`classify_shipping` (pipeline.py) es el **tercer espejo** de una regla que vive además en
`src/utils/shippingClassification.ts` de pickd y en la función `classify_picking_list_fedex`
de la DB. El archivo de pickd lleva una nota de «keep both in sync» que este lado nunca vio,
y este lado se desvió: contaba **todas** las unidades, así que **cinco pedales salían como
camión**. Lo cazó Rafael comparándolo con Double Check View.

La regla real, en palabras de pickd: *«Parts never make an order 'regular' on their own: an
order of 50 small parts still ships FedEx. Only bike volume (or a heavy item) forces a
truck.»* Ahora `preview_order` cuenta bicis con `get_bike_skus()` (cacheado con TTL) y
devuelve `shipping_type_basis` = `bikes` o `units-fallback`, para que un respaldo nunca se
confunda con una respuesta.

**No portada a propósito:** la regla 1 de pickd, «cualquier ítem de más de 50 lb → camión».
Necesita pesos por SKU que este lado no tiene al previsualizar, y adivinarlos sería una
cuarta respuesta en vez de una tercera. Sólo AÑADE órdenes `regular`, así que su ausencia
puede dejar una parte pesada como FedEx **en el color local**, nunca en el envío.

### Cuenta AS400 y ship-to → la llave de FedEx (`fedex_recipient_id`)

El header `Order Number: 880036   Account Number: 0010495 00` trae la cuenta bill-to
(7 dígitos) y el sufijo ship-to (2). `parser.split_account_number` los separa en
`("10495", "00")` y `parse_order()` los expone como `as400_account` y `as400_ship_to`
(`account_number` sigue siendo el valor crudo). El Recipient ID que el ship station
teclea en FedEx Ship Manager es `cuenta sin ceros + sufijo` = `1049500`, y FSM ya tiene
951 destinatarios con esa convención — por eso la llave se guarda y no se inventa.

- **El cliente es el Ship-to; la cuenta sólo si es la misma tienda (29 oct 2026).**
  `parser.parse_parties` compara el Bill-to con el Ship-to. Si son el mismo nombre
  (`same_party`), `customer_name` es ese nombre y la cuenta identifica y sella la ficha
  como siempre. Si no coinciden —cuenta de rep 055xxxx mandando una muestra a una tienda,
  eBay a una persona, Consumer All Access a un dealer— `customer_name` es el **Ship-to**,
  la ficha se busca o se crea por nombre + calle del Ship-to, la cuenta **no** se usa ni se
  sella (`seal_account = False`; `picking_lists.as400_account_number` la guarda cruda), y el
  Bill-to va a `picking_lists.contact_name` con el teléfono que PickD ya tenga de esa cuenta
  en `contact_phone`. Un Ship-to que es una instrucción (`PICK UP`, `CONTAINER LOAD`) o sin
  calle ni ciudad no cuenta como otra tienda. Motivo: la 882087 (cuenta 0550369 = JOHN
  EPPLEY, Ship SIC TRANSIT CYCLES) nació a nombre del rep porque la cuenta ganaba sobre el
  nombre. La puerta lee el Ship-to para `no_customer` y el Bill-to para `junk`.
- **Cuenta → `customers.as400_account`.** Con `seal_account`, `_resolve_customer` busca
  **primero por cuenta**; solo sin match cae al nombre + calle de siempre, y al encontrar o
  crear la fila **sella** la cuenta (`UPDATE … IS NULL`: rellena si está vacía, nunca la pisa).
- **Una dirección que no lo es no se guarda.** `looks_like_address`: sin ciudad, o con una
  calle que es una línea de artículos (`03 4868 BL N HUDSON … 1368.95`), se descarta y se
  loguea. 36 fichas llegaron a prod con la calle «Price» + artículos porque una captura sin
  cabecera leía la columna `Ord Ship` de la tabla como Ship-to; `_extract_ship_to_lines` ya la
  salta.
- **Sufijo → `customer_addresses.as400_ship_to`.** El watcher **nunca escribe
  `fedex_recipient_id`**: lo deriva un trigger de la DB a partir del sufijo y la cuenta
  del cliente. Localmente solo se calcula para *buscar* el slot.
- **Regla del slot que se mudó:** la llave identifica un ship-to, no un cliente (dos
  tiendas = `xxxx00` y `xxxx01`). Si ya existe una dirección con ese `fedex_recipient_id`
  y otra calle, es el mismo dealer que se mudó → se **actualiza esa fila** (el trigger
  pone `fedex_synced_at = NULL`), no se crea otra. Con la misma dirección no se escribe
  nada. Sin slot → upsert por `(customer_id, normalized_address)` con `as400_ship_to`.
- **`customers.ship_to_varies`** (consumidor directo, Facebook, garantía, eBay…): el
  destinatario cambia en cada orden, así que sus direcciones se guardan como siempre y
  **nunca** llevan `as400_ship_to` ni Recipient ID. También se omite si el cliente no
  tiene cuenta sellada o el header no trae sufijo.
- **La orden** guarda `picking_lists.as400_account_number` (crudo, para auditoría) y
  `ship_to_address_id` (la fila que devuelve `_save_shipping_address`). Ambas se omiten
  del insert cuando no se conocen.

Las columnas, los CHECKs, el índice único parcial y el trigger viven en la migración
`20260826230000_fedex_recipient_key.sql` de Pickd — se aplica en prod **antes** de
desplegar el watcher. (El backfill de cuentas de una sola vez, `maintenance.py`, se corrió
en septiembre y se quitó el 10 dic 2026.)

## Estructura

| Archivo | Descripcion |
|---------|-------------|
| `app.py` | El proceso: arranca escáner, auto-update y puerta; sirve `/api/version` en 127.0.0.1 |
| `auto_scanner.py` | Hilo que maneja Mocha: barrido, peticiones de PickD y el trabajo de los huecos |
| `as400_capture.py` | Teclas, lectura y clasificación de pantallas del AS400 |
| `door.py` | La puerta con PickD: publica capturas, envía, AS400 check, latido |
| `work_listener.py` | Hilo `LISTEN bay2_work` en horario NY que despierta a `door.py` |
| `scanned_store.py` | Caché local de capturas (`.scanned_orders.json`) y cursor del barrido |
| `session_keeper.py` | Vigila y reinicia la sesión del AS400 |
| `operator_sentinel.py` | Mouse y parada de emergencia del operario (`scripts/operator_sentinel.js`) |
| `obstructions.py` | Quita la ventana que tape a Mocha |
| `stock_reread.py` | Relectura de stock que pide PickD (`app_flags.as400_stock_reread`) |
| `sku_enrichment.py` | Catálogo de bicis desde STOCK INQUIRY y números de S/D libres |
| `customer_enrichment.py` | Teléfono y correo del dealer desde CUSTOMER DISPLAY |
| `as400_explore.py` | Expedición de STOCK INQUIRY al arrancar (`SKU_ENRICH_EXPLORE`) |
| `parser.py` | Parseo de texto a datos estructurados (orden, cliente, items) |
| `pipeline.py` | Texto de orden → Supabase (create/append/reopen); lo usa la puerta |
| `supabase_client.py` | Operaciones contra Supabase (CRUD picking lists, clientes, inventario) |
| `auto_update.py` | Un merge a main es el deploy: sondea origin y corre `scripts/update.sh` |
| `tests/` | Tests del proyecto |

## Variables de entorno

- `SUPABASE_URL` — URL del proyecto Supabase
- `SUPABASE_SERVICE_ROLE_KEY` — Service role key (bypass RLS)
- `PDF_IMPORT_USER_ID` — User ID con el que se crean las picking lists (el nombre es de
  cuando venían de PDFs)
- El resto (tiempos del AS400, catálogo, puerta, auto-update) está comentado en `.env.example`.

## Linting

```bash
ruff check .
ruff format --check .
```

## Skills

Las skills **globales** vienen del plugin `globals@rafael-skills` (marketplace `RAFAEL-TOOLS/skills`), declarado en `.claude/settings.json`: Claude Code lo instala solo al abrir el proyecto, también en Claude Code web y en otra máquina. Se invocan como `/globals:<skill>` (p. ej. `/globals:commit-craft`). Tras un push al repo de skills: `claude plugin marketplace update rafael-skills && claude plugin update globals@rafael-skills`. Nunca copiar ni enlazar skills globales a mano (el esquema de symlinks + hook `link-skills.sh` se retiró el 29 ago 2026).

