# Changelog

All notable changes to this project are documented here.
Format: [Keep a Changelog](https://keepachangelog.com) · versioning: [SemVer](https://semver.org) (pre-1.0: minor = può rompere).

## [Unreleased]

### Added — Server Mode ASGI opt-in, identità Ed25519, ACL e tombstone (`W-P1.1`, contratto `v1.0-frozen`)

- **Extra opzionale `wadachi[server]`** (`PyJWT`, `cryptography`, `starlette`,
  `uvicorn`, `httpx`): nessuna nuova dipendenza obbligatoria in modalità
  Standalone (`W24` intatta: `wadachi` senza argomenti resta il server MCP stdio
  locale su `BRAIN_DIR`).
- **Migrazione additiva schema v4 (`0004_server_mode_v1.py`):** aggiunge
  `uid` (UUIDv7), `namespace`, `kind`, `origin`, `source_trust`, `sensitivity`,
  `status`, `revision`, `quarantine`, `valid_from`/`valid_to`/`retention_until`,
  `owner`, `content_hash` su `memories` (con backfill deterministico), tabella
  1-a-1 `desk_meta` (schema `desks` v3 invariato), `system_state`,
  `revoked_leases`, `used_nonces`, `idempotency_records`, `tombstones`,
  `audit_events`, `feedback`, `write_journal` e indice FTS5 `memories_fts`.
- **Due piani ASGI separati (`wadachi serve`):** socket operativo e socket
  amministrativo in directory UDS dedicate (`0750`, fail-closed) con verifica
  obbligatoria `getpeereid()` / `SO_PEERCRED` all'`accept()` (`PEER_REJECTED`
  in audit prima del parsing HTTP) e reload keyring JWKS su `SIGHUP` (errore →
  `EMERGENCY_STOP`). `--dev-tcp` consentito solo con `.synthetic-brain` e mai
  con `WADACHI_ENV=production`. `wadachi/web.py` mai avviato in Server Mode.
- **Auth JWS/Ed25519 in 10 passi (`wadachi/auth.py`):** keyring separati
  Broker/Sovereign (`JWKS` OKP Ed25519), revoche in tempo reale su 4 forme
  restrittive + `min_valid_epoch` monotono + doppio controllo pre-ritorno/per-chunk
  (`W03`, `W25`), heartbeat Sovereign con timeout 15 s (`DEGRADED`/`FROZEN`),
  kill-switch persistente `EMERGENCY_STOP`/`resume` (`W18`, `A52`) e admin token
  monouso legato a `req_digest` + `step_up`.
- **ACL, Anti-Oracle, Context Compiler e Difese Poisoning (`wadachi/acl.py`, `wadachi/server_store.py`):**
  grammatica namespace `default DENY`, sensibilità high-water mark,
  `X-Owner-Attestation` per `origin=declared`, `404` anti-oracle, idempotenza
  isolata per `(sub, task_id, method, path)`, OCC `expected_revision` (`W06`),
  ricerca ibrida pre-filtrata senza score grezzi, grafo e cache segregati per
  scope (`W23`), quarantena anti-poisoning + escaping delimitatori + secret
  detector (`W04`, `W29`), `audit_events` transazionale a catena SHA-256 (`W15`),
  tombstone minimi senza hash del contenuto + registro esterno `WADACHI_TOMBSTONE_LOG`
  (`W08`, `W09`, `W30`), crash recovery `write_journal` (`W22`) e adapter MCP
  stdio sottile `wadachi --remote` senza token locale (§2.2).

### Fixed — `desks/` inclusa in export/restore/backup e redazione log (`W15`, `W16`)

- **`wadachi export` / `restore` / `backup-brain.sh`:** inclusa la cartella
  `desks/` (scrivanie aperte e archiviate) in `_INCLUDE` di `portability.py`
  (con conteggi `desks` e `desk_files` in `MANIFEST.json`) e in
  `scripts/backup-brain.sh`.
- **Nessun segreto nei log (`W15`):** `_instrumented` in `server.py` non
  logga più `args=%r kwargs=%r` in chiaro su eccezione (solo nome tool,
  conteggio e chiavi); aggiunto `RedactingFormatter` in `wadachi/log.py` che
  maschera Bearer JWT, chiavi API, password e blocchi PEM su `stderr` e
  `logs/wadachi.log`.

## [0.17.1] — 2026-11-25

### Fixed — percorsi Windows (`\`) portabili nel database

**Su Windows `store_memory` salvava `memories.filepath` con il separatore `\`**
(`str(filepath.relative_to(brain_dir))`), rendendo i file irraggiungibili su
macOS/Linux e rompendo la normalizzazione di `entities.py`, `graph.py`,
`reflect.py` e `obsidian.py` anche su Windows.

- `store_memory` ora scrive sempre percorsi POSIX con `.as_posix()` (`/`).
- Difesa in lettura su `store`, `graph`, `entities`, `reflect` e `obsidian`:
  i brain già creati su Windows funzionano subito anche su macOS/Linux senza
  interventi manuali.
- `wadachi doctor` rileva eventuali percorsi con `\` già presenti nel DB senza
  segnalarli come file mancanti, e `wadachi doctor --fix` li normalizza in `/`
  nel database.

## [0.17.0] — 2026-11-22

### Changed — risposte più leggere: `desk_read` corto, UTF-8 vero, niente doppio JSON

**Due sprechi gonfiavano ogni ripresa di lavoro.** `desk_read` restituiva l'intero
registro della scrivania (anche 20 KB di vecchi tentativi), e FastMCP avvolgeva
ogni stringa JSON in `{"result": "<stringa escaped>"}` mentre `json.dumps`
emetteva escape ASCII (`\u00e8`, `\u00ab`) su tutto il testo italiano.

- **`desk_read(full=False)`** taglia `## Registro` alle **ultime 3 voci**
  (lasciando intatti obiettivo, «fatto quando», piano, «Aperto» e il file su
  disco) e aggiunge una riga con il conteggio delle voci omesse; `full=True`
  restituisce il file intero. `read_desk` espone anche `log_total` e `log_shown`.
- **UTF-8 leggibile:** tutte le risposte JSON di `server.py` passano da
  `_dumps()` con `ensure_ascii=False` — niente più `\u00..` sul filo MCP.
- **Un solo livello sul filo:** il decoratore `tool()` imposta
  `structured_output=False`, eliminando l'involucro `{"result": …}` e il doppio
  escaping di FastMCP.
- **Manuale della scrivania:** `manual()` documenta le tre regole operative
  (niente passo-ombrello, posizione esplicita con `before=`/`at_end`, non-passi
  in `open_question`).

### Changed — `desk_log` chiede dove va un passo nuovo

**Accodare in silenzio metteva i passi nuovi dietro la review o i passi rimandati.**
Quando `## Piano` ha ancora passi aperti, `desk_log(add=[…])` richiede ora una
posizione esplicita — `before="<etichetta o prefisso univoco>"` oppure
`at_end=True`. Senza posizione (o con `before` sconosciuto, ambiguo o già
spuntato) la chiamata è rifiutata per intero senza scritture a metà e restituisce
`open_steps` nell'ordine corrente. Su un piano finito o vuoto accoda come prima.

### Fixed — installazione su Python 3.15 (`onnxruntime` senza wheel `cp315`)

`fastembed` dipende da `onnxruntime`, che su PyPI pubblica wheel binarie fino a
Python 3.14 e nessun sdist: installare `wadachi[semantic]` su Python 3.15
falliva in risoluzione. L'extra `semantic` usa ora il marker
`python_version < "3.15"`, degradando pulitamente a ricerca keyword su Python
3.15 invece di rompere l'installazione; `wadachi doctor`, `wadachi init` e
`brain_status` avvisano in chiaro e indicano
`uv tool install --python 3.14 "wadachi[semantic]"` per avere subito la ricerca
semantica.

### Added — il peso della sessione

**Una chat lunga si ripaga a ogni turno, e nessuno lo diceva.** Il contesto
intero viene rifatturato a ogni messaggio, quindi il costo di una sessione
cresce col quadrato della sua durata. Misurato il 16 Set: lo stesso lavoro
costava 589k token all'agente ripreso quattro volte e 218k a uno fresco che
leggeva il brief da file. La regola — «chiudere e ripartire da una memoria è più
economico che continuare» — era già scritta e non è mai stata applicata, perché
il punto di pareggio si scopriva dalla fattura.

`scripts/session-weight.py` legge il transcript che la CLI sta già scrivendo,
somma il contesto dell'ultimo turno e, **solo oltre una soglia**, parla al
modello via `hookSpecificOutput.additionalContext` dell'hook `UserPromptSubmit`:
il peso, quanto costa continuare, quanto costa ripartire, e l'invito a
distillare nella scrivania. Sotto soglia è muto, e il silenzio costa zero token.
Un invito si dice una volta per banda, non a ogni turno.

`scripts/statusline.sh` mostra la stessa percentuale nella statusline, in verde,
giallo o rosso sulle stesse soglie.

**La finestra non è deducibile dal nome del modello:** il transcript registra
`claude-opus-5` anche quando la sessione gira sulla variante `[1m]`. La prima
versione annunciava «108% (215k/200k)» a una sessione che era al 21%. Ora la
finestra si ricava dal contesto stesso — uno che ha superato i 200k dimostra di
essere nella finestra grande, perché una sessione non può eccedere la propria.

Nessun tool MCP nuovo: la scrivania era già il posto dove si salva.

### Added — la cache ha un orologio

**Lo spreco più grosso dipendeva dal tempo, non dal peso.** Il contesto resta
nella cache dei prompt per un'ora dall'ultimo turno (cinque minuti fuori dal
piano), e ogni turno la rinnova. Il primo messaggio dopo una pausa più lunga
riscrive tutto in cache a 2×: con 132k di contesto sono ~264k token
equivalenti, quanto venti turni normali. Succede ogni volta che ci si alza e si
torna, e nessuno lo vedeva.

- **La guardia** (`session-weight.py`). Se la cache è scaduta e il contesto
  supera 40k, l'hook `UserPromptSubmit` **blocca il messaggio una volta**
  (`decision: "block"`): il messaggio non arriva al modello, quindi il blocco
  costa zero. Il motivo, che legge l'utente e non il modello, dice da quanto è
  scaduta, quanto costerebbe e se la scrivania è stata aggiornata durante
  l'ultimo turno — cioè se `/clear` è sicuro. Il secondo invio passa.
  `WADACHI_CACHE_GUARD=off` la spegne, `WADACHI_GUARD_MIN` sposta la soglia.
- **La durata si legge, non si indovina.** Ogni `usage` del transcript divide
  la scrittura in cache fra `ephemeral_1h` ed `ephemeral_5m`: la guardia usa
  quella, e `WADACHI_CACHE_TTL` la sovrascrive.
- **La ripresa** (`scripts/resume-desk.py`, hook `SessionStart` su `startup` e
  `clear`). Inietta la scrivania aperta del progetto — obiettivo, «fatto
  quando», prossimo passo, ultime due voci del registro, «Aperto» — entro
  ~1,2k token; con più scrivanie aperte le elenca senza sceglierne una. Così
  `/clear` riparte dal punto giusto senza tool call.
- **Il conto alla rovescia** nella statusline: `cache 42m`, poi `cache fredda`.
  Legge solo la coda del transcript.

### Added — la ripresa anche fuori da un progetto

**Dalla home la ripresa taceva.** Con la sessione aperta su una directory che
non è di nessun progetto — VSCode sulla home, il caso più comune —
`detect_project` dà `None` e `resume-desk.py` usciva muto: dopo `/clear`, il
28 Ott, sono servite sei tool call per ritrovare il filo.

Ora, fuori da un progetto, l'hook mostra le **cinque scrivanie aperte più
recenti di tutti i progetti**, una riga ciascuna con progetto, età («oggi»,
«ieri», «N g fa», in giorni di calendario) e prossimo passo, e conta le altre.
Nessun dettaglio, nemmeno con una sola: senza progetto non si sa quale sia
quella giusta, e il modello chiede invece di scegliere. Il piede indica
`desk_read(slug=…, project=…)`, perché dalla home `cwd=` risolverebbe a
`global`. Sul brain vero: ~260 token. Dentro un progetto non cambia niente.

### Fixed — i conti del peso ignoravano la cache

Gli avvisi di `session-weight.py` dicevano «continuare costa ~160k a turno»:
sbagliato di un fattore 10, perché a cache calda il contesto si rilegge a 0,1×.
Ora dicono il costo del turno caldo e di quello dopo la pausa, con i rapporti
in costanti che citano la fonte. Ne cambia anche il consiglio: mentre si lavora
senza pause continuare conviene; il rischio è la pausa.

I record dei subagenti (`isSidechain`) non contano più nella misura: hanno un
contesto e una cache loro.

### Changed — le istruzioni del server nominano la scrivania

**Il server spiegava come si ricorda, non come si riprende un lavoro.** Le
istruzioni iniettate in ogni sessione — cinque punti su memorie e decisioni —
non citavano `desk` una sola volta, pur essendo la scrivania la ragione per cui
un lavoro sopravvive alla fine della finestra di contesto. Un client che leggeva
solo quelle non sapeva di averla.

Ora la nominano per prima, e dicono la cosa che non si deduce dalla firma:
`desk_log` **restituisce il passo successivo**, quindi la scrivania è il cursore
del lavoro e non un verbale da compilare dopo. Aggiunto anche l'avvertimento su
`cwd`, che il server non può dedurre e senza il quale attribuisce il lavoro al
progetto sbagliato.

Più corte del 30% (481 → 343 token stimati): il testo tolto era la pubblicità
del ricordare, quello aggiunto è operativo.

## [0.16.0] — 2026-09-07

### Added — la scrivania

**Il lavoro in corso ora sopravvive alla fine della sessione, non solo quello già
imparato.** Il caso concreto è la memoria #222 di questo stesso brain: la consegna
del lavoro su M34, scritta a mano — millecinquecento parole di stato, cosa fatto,
cosa provato e fallito, cosa resta — perché altrimenti se la sarebbe portata via la
fine della finestra di contesto. Non è un caso isolato: è quello che succede ogni
volta che una sessione finisce prima del lavoro, e finora l'unico rimedio era
scriverlo a mano o perderlo.

Una scrivania è un record di avanzamento in markdown, uno per filo di lavoro —
`<brain>/desks/<progetto>/<slug>.md` — con un obiettivo, una condizione d'arresto
(`fatto quando`), un piano a checkbox e un registro che cresce a ogni tentativo. Tre
strumenti la portano:

- **`desk`** — apre una scrivania (titolo, obiettivo, `fatto quando`, piano), la
  chiude, o elenca quelle aperte.
- **`desk_log`** — spunta il passo fatto e annota cosa non ha funzionato — i
  fallimenti sono il punto — poi restituisce il prossimo passo: è anche come si
  chiede «e adesso?».
- **`desk_read`** — riprende il filo in una sessione che non sa nulla: piano,
  passo successivo, cosa è già stato tentato.

`get_context` la mostra da sola, sopra le memorie e dentro un budget proprio: sapere
dove si era rimasti non costa una chiamata in più.

**Il confine resta netto: una scrivania non entra mai in recall.** Chiuderla genera
al più UNA memoria — la lezione, se ce n'è una — scritta da chi ha fatto il lavoro,
mai dalla scrivania stessa. Piano, tentativi e rumore di lavorazione restano nel
file archiviato, e basta.

### Changed — il menù degli strumenti: 26 invece di 33, e le descrizioni dicono *quando*

Contate le invocazioni su **741 trascrizioni** di sessioni reali: **19 strumenti su 33
non erano mai stati chiamati**. Non è un dettaglio estetico — la ricerca 2026 misura
l'accuratezza nella scelta dello strumento passare da oltre il 90% con pochi strumenti a
circa il **13%** con molti, con la soglia intorno ai 20-25. Trentatré è oltre, e costava
~3.400 token di descrizioni in **ogni** sessione.

Ma la causa non era una sola, e questo cambia il rimedio. Classificando per **momento
d'uso** invece che per funzione: gli strumenti *del lavoro* erano 13 usati su 22 con 180
chiamate; quelli di *manutenzione* 1 su 11, con **una chiamata in tutto**.

**Gli undici della manutenzione escono dal menù** (`sleep`, `consolidate`,
`merge_memories`, `reflect`, `review_beliefs`, `set_belief`, `review_procedures`, gli
insight, `rebuild_entity_graph`). Non erano descritti male: chiedono il momento in cui ci
si siede a curare il brain, che dentro una sessione di lavoro non arriva mai — erano in
menù al pasto sbagliato. Restano **invocabili**: dal CLI (`wadachi sleep`), e riattivabili
per una sessione con `WADACHI_TOOLSETS=work,maintenance`. È il pattern *toolsets* del
GitHub MCP Server.

**Le diciotto descrizioni che dicevano l'implementazione ora dicono la situazione.**
L'unico strumento di ricerca che veniva scelto era l'unico la cui prima riga conteneva un
momento — «use this to find relevant memories before starting work» — mentre gli altri
aprivano con HippoRAG e la spreading activation, che al momento della scelta non servono a
nulla. Ora `recall_associative` dice «quando `recall` torna scarno e sospetti che ci sia
una memoria collegata che semplicemente non ne condivide le parole».

### Added — `manual`, il «tipo man» degli strumenti

Una descrizione breve sempre in contesto, il resto su richiesta: `manual()` restituisce la
descrizione completa di ogni strumento in menù **e** di quelli fuori, con i due modi per
raggiungerli. Generato dal codice, quindi non può andare fuori sincrono con ciò che
descrive.

**Risultato: 26 strumenti in menù invece di 33 (23 dopo il taglio, tre tornati con i
tool della scrivania sopra), e ~1.340 token in meno in ogni sessione.**


### Added — `.wadachi`, il file che dichiara a quale progetto appartiene una cartella

Il rilevamento dal percorso è un'inferenza, e ogni inferenza ha un caso limite:
una cartella non registrata, un progetto spostato su un altro disco, due lavori
nella stessa directory. Un file `.wadachi` che contiene `project: nome` toglie
di mezzo la deduzione — è una dichiarazione, e vince su tutto.

Si risale come fa `.git`, quindi funziona da qualunque sottodirectory, e fra due
marcatori vince il più vicino. Uno vuoto o illeggibile non rompe niente: si
ricade sui percorsi registrati. Un `.wadachi` che è una *directory* non è un
marcatore — è un brain.

### Fixed — un brain che manca viene detto, non inventato

`MemoryStore` faceva `mkdir(parents=True, exist_ok=True)` su qualunque percorso,
compreso quello di default. Così nascono due brain sulla stessa macchina: uno
vero da qualche parte, e uno vuoto che sembra funzionare — successo silenzioso,
la peggiore specie di errore.

La regola ora è che **chiedere una directory è un'intenzione, cadere su un
default è un incidente**: un percorso esplicito o `BRAIN_DIR` viene creato come
sempre, mentre un default mancante solleva `BrainNotFound` con la frase che dice
cosa fare (`BRAIN_DIR=…` oppure `wadachi init`). `wadachi init` chiede la
creazione esplicitamente e continua a funzionare su una macchina pulita.

### Fixed — due dei sette progetti non erano rilevabili, e nessuno lo diceva

`detect_project` confrontava percorsi con `str.startswith` e restituiva la prima
riga che il database le passava. Due conseguenze, entrambe misurate su un brain
reale prima di toccare il codice.

**Un progetto dentro un altro era irraggiungibile.** Con `feynotes` registrato su
`University/` e `studycoach` su `University/StudyCoach/`, stare dentro StudyCoach
rispondeva `feynotes` — e lo stesso per `cem`, due cartelle più in basso. Non era
neppure sbagliato in modo stabile: senza `ORDER BY`, il verdetto dipendeva
dall'ordine di inserimento. Ogni memoria salvata da lì senza nominare il progetto
a mano è finita nello scaffale sbagliato, in silenzio.

**E una cartella sorella veniva assorbita per omonimia.** `…/overmind-site-v2` e
`…/overmind-backup` risultavano entrambe `overmind`, perché la stringa comincia
allo stesso modo. Che nel primo caso fosse anche semanticamente giusto è stata
una coincidenza, non una scelta.

Ora il confronto è fra segmenti di percorso, non fra stringhe, e fra tutte le
corrispondenze vince **la più specifica** — il progetto che descrive più da
vicino dove sei. Il risultato non dipende più dall'ordine delle righe. Cinque
test lo tengono, compresi la barra finale di un percorso registrato e un progetto
senza percorsi.

## [0.15.0] — 2026-08-13

### Added — sapere che qualcun altro ha toccato la stessa cosa (Overmind ADR-0026)

Con più agenti sullo stesso brain, ciascuno legge all'inizio e scrive alla fine.
In mezzo il brain si muove e nessuno lo dice: due agenti possono arrivare a
conclusioni opposte, salvarle entrambe, e lasciare l'organizzazione con una
contraddizione che nessuno ha notato.

**La visibilità non era il problema.** Misurato prima di progettare: 8 processi
che scrivono un brain **appena creato** committano tutti (8/8, 0,07s) e 4
processi lettori vedono immediatamente tutte le scritture. Non manca la
capacità di vedere un cambiamento — manca un motivo per guardare.

- **`brain_watermark(project)`** — la posizione corrente del brain (`MAX(id)`).
  Un lookup su indice, niente embedding: si prende a ogni checkout senza pensarci.
- **`changed_since(watermark, project)`** — cos'è comparso dopo quella posizione.
  Scansione su intervallo indicizzato, nessuna query semantica: risponde a «cosa
  mi sono perso mentre lavoravo».
- **`store_memory` / `store_decision` accettano `since_watermark`** e
  restituiscono `collisions`: ciò che qualcun altro ha scritto nel frattempo ed
  è vicino a quello che hai appena salvato. **Avvisa, non blocca mai** — la
  memoria viene salvata comunque.

Corretto perché le scritture serializzano: dalla 0.14.1 ogni transazione è
`BEGIN IMMEDIATE`, quindi gli id sono assegnati in ordine di commit e chi ha
visto la filigrana W non può essere scavalcato da una riga sotto W.

### I punteggi sono centrati sulla media del corpus, e non è un dettaglio

`bge-small-en-v1.5` è un modello inglese: sull'italiano comprime tutto verso
l'alto. Su coseno grezzo, misurato:

| | collisione | scorrelate |
|---|---|---|
| italiano | 0,900 | fino a **0,709** |
| inglese | 0,767 | fino a 0,428 |

Gli intervalli si sovrappongono fra lingue — le collisioni inglesi stanno *sotto*
dove arriva ancora il rumore italiano — quindi **nessuna soglia assoluta separa
entrambe**. Un primo tentativo a 0,72 è stato beccato da un test in cui due
memorie italiane del tutto scorrelate facevano 0,753.

Sottraendo la media del corpus si toglie la componente comune (lingua, dominio,
boilerplate) e la separazione si apre: italiano 0,818 contro 0,371 · inglese
0,700 contro 0,106. La soglia (0,55) sta nel mezzo con margine da entrambi i lati.

La media è quella del **brain**, non della finestra: centrare sulla finestra è
degenere quando è piccola — con un solo elemento i due vettori sono simmetrici
rispetto al loro punto medio e il coseno vale esattamente −1, collisione o no.
Una finestra da uno è il caso comune.

### Onestà su cosa rileva

La vicinanza coseno **non è** contraddizione: due memorie possono essere quasi
identiche e concordare del tutto. Quello che viene rilevato è *prossimità sotto
concorrenza* — qualcun altro ha toccato questa cosa mentre non guardavi — e viene
riportato come candidato da far giudicare a un umano.

Su un brain troppo giovane per avere un corpus (meno di 5 embedding), o dove
`fastembed` non è installato, la rilevazione ricade sulla **sovrapposizione di
token (Jaccard)**: collisioni 0,40 (it) / 0,50 (en) contro rumore 0,105 / 0,143.

Non su `keyword_score`, che è deliberatamente *asimmetrico* — divide per i token
della query perché confronta una query corta con un documento lungo. Qui i lati
sono due documenti, e quell'asimmetria schiaccia il punteggio verso lo zero man
mano che il nuovo elemento si allunga: una collisione vera faceva 0,245 contro
una soglia di 0,5, ed è il motivo per cui la prima versione del ripiego non
trovava nulla. Jaccard non ha un lato privilegiato, e confrontando token invece
di posizioni in uno spazio appreso è neutro rispetto alla lingua.

## [0.14.1] — 2026-08-10

### Fixed — la concorrenza di 0.14.0 era incompleta

0.14.0 dichiarava il brain sicuro sotto accesso concorrente. Misurato con
**processi** separati — non thread — non lo era: 8 processi che scrivevano lo
stesso brain perdevano 1–3 memorie per run, quattro run su cinque, e potevano
non riuscire ad aprirlo affatto.

Il test di 0.14.0 non poteva accorgersene: usa 24 **thread in un solo
processo**, dove il GIL serializza abbastanza da rendere rare le collisioni. Il
caso reale (il pool stdio di Overmind) sono processi separati su core diversi.

- **Le migrazioni ora sono serializzate fra processi** (file lock su
  `brain.db.migrate.lock`). `run_migrations` legge la versione, decide cosa è
  pendente e applica: tre passi corretti solo se nessun altro fa lo stesso. Su
  un brain **nuovo** tutti leggevano 0, tutti applicavano 0001, e i perdenti
  morivano con `UNIQUE constraint failed: schema_version.version` — cioè non
  riuscivano ad aprire il brain. È esattamente ciò che succede la prima volta
  che più agenti partono insieme su un brain appena creato.
- **`PRAGMA journal_mode=WAL` non viene più rieseguito a ogni connessione.**
  Vive nell'header del file, quindi va impostato una volta sola — e impostarlo
  richiede un lock esclusivo per cui SQLite **non** consulta il busy handler,
  quindi ripeterlo restituisce `SQLITE_BUSY` mentre un altro processo scrive,
  senza che i 30s di `busy_timeout` abbiano voce. Ora è in `_ensure_wal`, nel
  runner delle migrazioni: lettura senza lock su un brain esistente, una sola
  scrittura su uno nuovo.
- **Ogni transazione che scrive apre `BEGIN IMMEDIATE`** (`MemoryStore._write`).
  Python apre le transazioni *deferred*: una che legge e poi scrive nasce
  lettrice e prova a promuoversi, e se qualcuno ha committato nel frattempo
  SQLite risponde `SQLITE_BUSY_SNAPSHOT` — anche lì il busy handler non viene
  consultato. Prendere il lock in anticipo trasforma un errore irrecuperabile in
  un'attesa. Riguarda `store_memory`, `update_memory`, `delete_memory`,
  `store_decision`, `set_belief`, `store_insight`, `set_insight_status`,
  `register_project`, `save_embedding`, `touch_access`.
- **Niente più file orfani.** `store_memory` scrive il `.md` prima della riga
  (serve a `O_EXCL` per prendersi il nome senza gara): se l'insert falliva, il
  payload restava nel vault e invisibile a `list_memories` — 176 file contro 175
  righe. Ora un insert fallito si porta via il file.

### Tests

- `test_concurrent_open_of_a_new_brain`: N processi che aprono lo stesso brain
  nuovo insieme, nessuno deve morire.
- `test_concurrent_writes_across_processes`: 12 processi × 50 scritture con
  barriera, zero perdite **e** coerenza file ↔ righe. Quest'ultima asserzione è
  quella che i test a thread non fanno: contare solo le righe direbbe "perse
  25", contare anche i file dice che il brain era *incoerente*, che è peggio.

**Nota onesta sull'attribuzione:** i due difetti si mascherano a vicenda e non è
stato possibile isolare quale dei due causasse quali perdite — applicandone uno
solo, la riproduzione smetteva di fallire in entrambi i casi. La gara sulle
migrazioni ha una riproduzione deterministica e un test dedicato; gli altri tre
cambiamenti sono correzioni giustificate dal comportamento documentato di
SQLite, non dalla singola misura.

## [0.14.0] — 2026-07-20

### Added — accesso concorrente (multi-client)
- **Il brain è ora sicuro sotto accesso concorrente** da più client MCP
  contemporaneamente (es. più agenti di Overmind in parallelo). Il DB gira in
  **WAL** con `busy_timeout`: i lettori non bloccano mai lo scrittore, e uno
  scrittore *aspetta* il lock invece di fallire con "database is locked".
- **Scritture su file atomiche**: `index.md` viene riscritto via file
  temporaneo + `os.replace`, e i file memoria vengono creati con
  `O_CREAT|O_EXCL` — due scritture concorrenti con lo stesso titolo ottengono
  file distinti invece che una sovrascriva l'altra (era una race TOCTOU).

### Fixed — interazioni con il WAL
- `wadachi export` archivia ora uno **snapshot completo** del DB (`VACUUM INTO`,
  legge anche il WAL) restando **rigorosamente read-only** sul brain sorgente.
- `restore`/`restore --replace` e il backup pre-migrazione ripuliscono/consolidano
  i sidecar `brain.db-wal`/`-shm` così un brain ripristinato non eredita mai un
  WAL stantìo del brain precedente.

## [0.13.0] — 2026-07-15

### Added
- **`wadachi restore --replace`** — "riparti da qui": sostituisce il brain
  ATTIVO con un export precedente, in un comando. Prima di toccare qualsiasi
  cosa, lo stato corrente viene esportato in `backups/pre-restore-<ts>.tar.gz`
  — anche il viaggio nel passato è reversibile. `backups/` e `logs/` correnti
  sono preservati; il MANIFEST non resta nel brain vivo.

## [0.12.0] — 2026-07-15

### Added — la rete di sicurezza
- **`wadachi export`** — archivio portabile e datato dell'intero brain
  (markdown + DB + MANIFEST.json con versione, conteggi, schema).
  **Rigorosamente read-only**: nessuna migrazione parte, il brain resta
  byte-identico — sicuro anche su un brain dell'era Engram, PRIMA
  dell'upgrade. Il percorso prudente: installa → esporta → poi migra.
- **`wadachi restore <archivio> --to <dir>`** — ripristino in una cartella
  nuova (rifiuta destinazioni non vuote senza `--force`), con guardia
  path-traversal. Roundtrip testato: il brain ripristinato è subito usabile.

### Changed
- Cartelle canoniche su disco rinominate (`wadachi/`, `wadachi-brain/`)
  con symlink di compatibilità dai vecchi nomi.

### Tests
- 6 test nuovi (131 totali), incluso il caso "brain Engram legacy esportato
  senza che nulla lo tocchi".

## [0.11.0] — 2026-07-15

### Added
- **`wadachi obsidian`** — SU RICHIESTA (mai automatico): genera i wikilink
  `[[slug]]` per il grafo di Obsidian, appendendo una sezione `Links` marcata
  in coda ai file che citano altre memorie per id. La prosa non si tocca mai;
  ogni riscrittura è versionata (memory_versions) e invalida l'embedding del
  file. `--dry-run` per vedere prima. Sul brain reale: 46 wikilink in 30 file.
- **Release automatica** (`.github/workflows/release.yml`): su ogni tag `vX.Y.Z`
  → test → build → pubblicazione su PyPI via Trusted Publishing (OIDC, zero
  token). Richiede il setup una-tantum del publisher su pypi.org.
- **`scripts/deploy-site.sh`**: deploy della landing con pill di versione
  allineata automaticamente al package e bump opzionale del cache-buster.
- **`scripts/backup-brain.sh`**: backup del brain con rotazione (pensato per
  l'hook Stop di Claude Code).

### Sito
- Grafo hero "dezoomato": viewBox più ampio, 35 nodi (nuovo anello di
  satelliti), label più grandi e nitide; repulsione al cursore ammorbidita.

## [0.10.0] — 2026-07-15

### Added — il brain propone
- **Le proposte in `get_context`**: a inizio sessione il brain dice cosa
  suggerisce di fare — insight in attesa di giudizio, risultati dell'ultimo
  sonno ("N gruppi da fondere, M memorie in decadimento"), o l'invito a far
  girare il sonno se non gira da tempo. Il software propone spiegando cosa e
  perché; l'umano decide. Sezione "## il brain propone" nel formato denso.
- **CLI `wadachi sleep`**: il job periodico (perfetto in cron/launchd) — report
  umano leggibile + cache che alimenta le proposte del prossimo get_context.

### Sito (Fase 6 — non impatta il package)
- **Hero full-screen**: il grafo tipizzato full-bleed è il protagonista (27
  nodi: memorie, facoltà, decisioni a rombo, arco *supersedes* vermiglio),
  hover su un nodo → card col dettaglio; repulsione al cursore ricalibrata
  (morbida). Motore vanilla esteso — niente d3, la CSP resta senza CDN.
- **Sezione "Why wadachi"**: confronto onesto con Mem0/Zep/Supermemory,
  colonna wadachi con velo di tinta.
- **Coerenza Sumi**: un solo accento — via il verde/rosso isolati dei kicker;
  layout allargato a 1280px.
- **SEO**: og:image, canonical, JSON-LD SoftwareApplication.
- **Scena problema→soluzione**: il loop dell'amnesia (terminale spettrale che
  ridigita le stesse spiegazioni, contatore che sale) contro "One call.
  Everything back." — attraversati dalle due pennellate wadachi.

## [0.9.0] — 2026-07-15

### Added — Fase 7.B (parte 2): sonno, scoping, vetrina (31 tool)
- **`sleep`** — il "sonno" del brain (read-only): community detection sul grafo
  (label propagation pesata, puro Python) → gruppi di memorie ridondanti come
  candidati merge; foglie senza link espliciti, mai richiamate e in decadimento
  → candidati flag_stale; orfani. Propone, non tocca nulla. Sul brain reale:
  12 community tematicamente coerenti, il cluster del progetto CEM concluso
  emerso come candidato naturale al consolidamento.
- **Evidence scoping**: i risultati di recall portano `project`, e nelle
  ricerche scoped l'evidenza cross-cutting è dichiarata (`scope: global`) —
  l'inferenza sa da dove viene ogni prova.
- **La vetrina** (`python -m wadachi.web`): il grafo D3 non è più un'euristica
  sui tag — mostra il VERO MemoryGraph: decisioni come rombi, archi tipizzati
  (supersedes vermiglio, contradicts tratteggiato, citation/semantic/entity),
  **slider temporale "As of"** (as_of visualizzato), click su una decisione →
  pannello con perché/alternative scartate/contesto (why visualizzato).

### Fixed
- I candidati decay del sonno contano solo i link ESPLICITI (citation/entity):
  i kNN semantici automatici davano grado a tutto, nascondendo le foglie vere.

### Tests
- 6 test nuovi (117 totali).

## [0.8.0] — 2026-07-15

### Added — Fase 7.B roadmap (parte 1): il grafo funzionale (30 tool)
- **Nodi tipizzati**: le decisioni entrano nel grafo come nodi veri (esagoni nel
  Mermaid). "decisione #19" in prosa e `[[D19]]` diventano archi; il razionale
  di una decisione che cita "memoria #82" crea l'arco inverso. Le supersession
  dei belief (`superseded_by`) diventano archi tipizzati **supersedes** — le
  contraddizioni nel tempo sono struttura, non rumore.
- **Graph-aware recall**: `recall(neighbors=True)` allega a ogni risultato i
  vicini più forti a 1 hop con la relazione tipizzata — ciò che è CONNESSO
  emerge anche quando non è testualmente simile.
- **`why(question)`** — la provenienza interrogabile: "perché usiamo X e non Y?"
  → decisione, razionale, alternative scartate, contesto, e le memorie che la
  citano nel grafo come evidenza.
- **`as_of(date, query)`** — time-travel: cosa credeva il brain a una certa
  data, con il contenuto ricostruito dalla cronologia non-distruttiva delle
  versioni e le memorie già superate/scadute annotate.

### Rimandati alla parte 2
Consolidamento "sonno" (Louvain), evidence scoping formale, vetrina web del
grafo tipizzato (si incastra con la Fase 6 — sito).

### Tests
- 12 test nuovi (111 totali).

## [0.7.0] — 2026-07-14

### Added — Fase 7.A roadmap: LLM Wiki + OKF (il posizionamento)
- **Pattern LLM Wiki (Karpathy)**: il brain è ora un wiki mantenuto dall'agente —
  `index.md` (catalogo generato, una riga per memoria con wikilink), `log.md`
  (cronologia append-only, grep-abile), `SCHEMA.md` (le convenzioni del brain,
  create da `wadachi init`, editabili dall'utente: "the schema file is everything").
- **Wikilink Obsidian**: `[[slug-del-file]]` (con alias `[[slug|testo]]`) e
  `[[#id]]` diventano archi *citation* del grafo, insieme alla prosa storica
  "memoria #42". Chiuso un gap latente: i link di provenienza scritti da
  `merge_memories`/`accept_insight` non generavano archi. **Il brain dir è un
  vault Obsidian valido**: grafo nativo gratis, zero lock-in.
- **Conformità OKF** (Open Knowledge Format, Google): il frontmatter canonico
  include `type` (l'unico campo richiesto dalla spec); il brain è un bundle OKF
  conforme. `wadachi doctor --fix` porta i brain pre-OKF alla conformità in
  place, senza mai toccare i contenuti.

### Changed
- Le scritture dei file memoria passano da `mdio.render_memory_file` (unica
  fonte di verità del formato, prima erano f-string duplicate in store.py).

### Added — Fase 5 (parziale): community
- `CONTRIBUTING.md`, issue templates (bug report integrato con `wadachi doctor`
  + log), **"Share your setup"** (feedback loop privacy-first), template PR.

### Tests
- 11 test nuovi (99 totali).

## [0.6.0] — 2026-07-14

### Added — Fase 4 roadmap: efficienza token (28 tool)
- **`get_context` a livelli** (4.12/4.14): default in formato **denso** — righe
  compatte con puntatori `#id`, categoria e score invece del JSON verboso.
  Sul brain reale: **~3.600 → ~430 token (-89%)**. `format="json"` resta come
  escape hatch.
- **Budget esplicito** (4.13): `get_context(max_tokens=N)` tronca **per
  rilevanza** (mai per età): prima si accorciano needs_review e decisioni, poi
  le memorie dalla coda; header, stats e footer sopravvivono sempre.
- **`expand_memory(ids)`**: drill-down batch dal contesto compatto al contenuto
  completo.
- **Consolidamento** (4.15): `consolidate()` propone gruppi di memorie
  ridondanti (similarità coseno, read-only); `merge_memories(...)` salva la TUA
  sintesi e marca le fonti *superseded* via belief system — mai cancellate,
  sempre recuperabili, con provenienza `[[#id]]` automatica.
- **Decay score** (4.16): migrazione **0002** (access_count + last_accessed);
  ogni `get_memory`/`expand_memory` ringiovanisce la memoria; le memorie mai
  richiamate perdono fino al 12% di score (-2%/mese oltre il primo), in modo
  trasparente (campo `decay` nei risultati).

### Changed
- Prima migrazione incrementale reale: i brain a schema v1 passano a v2 con
  backup automatico (validato sul brain di produzione, 100 memorie).

### Tests
- 15 test nuovi (88 totali); i test delle migrazioni sono ora version-agnostic.

## [0.5.0] — 2026-07-14

### Added — Fase 3 roadmap: robustezza
- **Parser Markdown tollerante** (`wadachi/mdio.py`): i file memoria si leggono
  sempre — frontmatter assente, malformato o non chiuso, tag in JSON/YAML/CSV,
  `---` nel corpo: mai un'eccezione. Usato da `get_memory` al posto dello split
  fragile. **Backfill**: riscrittura trasparente nel formato canonico usando i
  metadata del DB come fonte autorevole (il contenuto non si tocca mai).
- **Logging strutturato** (`wadachi/log.py`): stderr per i soli WARNING+ (mai
  stdout: è il canale MCP), file rotante `<brain>/logs/wadachi.log` con livello
  da `$WADACHI_LOG`. Ogni tool è strumentato: durata a DEBUG, errori con
  traceback completo — un utente può allegare un log leggibile a una segnalazione.
- **`wadachi doctor`**: diagnostica di config, permessi, DB (integrity_check,
  versione schema vs migrazioni disponibili), file .md (mancanti / orfani /
  frontmatter rotto), fastembed, registrazione in Claude Code. La diagnosi è
  **read-only** (DB aperto in modalità ro, nessuna migrazione applicata);
  `--fix` ripara solo ciò che è sicuro: directory mancanti e frontmatter
  (backfill dal DB). Exit code 0/1.

### Tests
- 16 test nuovi (73 totali): parser su input degeneri, doctor su brain sano /
  DB corrotto / file mancanti / orfani, garanzia read-only della diagnosi.

## [0.4.0] — 2026-07-14

### Added — Fase 2 roadmap: distribuzione
- **CLI `wadachi init`** — setup guidato in un comando: crea la brain dir
  (default `~/.wadachi`, rispetta un `~/.engram` legacy), porta il DB all'ultima
  versione dello schema (con backup automatico se esisteva già), registra il
  server MCP in Claude Code (`claude mcp add`) e scrive la config Antigravity.
  Idempotente. `wadachi` senza argomenti resta il server MCP (compatibilità
  con le config esistenti). `wadachi --version`.
- **Packaging da prodotto**: metadata pyproject completi (authors, classifiers,
  Homepage → wadachi.eliacinti.dev), installabile via `pipx install wadachi` /
  `uv tool install wadachi`; le migrazioni viaggiano dentro il wheel.
- **README**: quickstart in 3 comandi, badge PyPI, sezione *Upgrading* (le
  memorie sopravvivono sempre: migrazioni versionate + backup automatico).

## [0.3.0] — 2026-07-14

### Added — Fase 1 roadmap: fondamenta
- **Migrazioni DB versionate** (`wadachi/migrations/`): tabella `schema_version`,
  runner all'avvio che applica gli script `000N_*.py` in ordine, ognuno nella sua
  transazione (BEGIN/COMMIT espliciti, rollback su errore). **Backup automatico**
  del `.db` in `backups/` prima di ogni migrazione su un DB non vuoto. I DB
  pre-esistenti vengono adottati dal baseline idempotente senza toccare i dati.
- **Suite pytest**: 51 test su migrazioni, store e tutti i 25 tool MCP — DB vuoto,
  DB corrotto, ID inesistenti, titoli duplicati/malformati, versioning, beliefs,
  insights, progetti. Hermetic (BRAIN_DIR temporanei), gira anche senza fastembed.
- **CI GitHub Actions**: test a ogni push/PR, matrice Python 3.11–3.14.

### Fixed
- `recall_associative` senza fastembed non crasha più il tool MCP: restituisce un
  errore chiaro + i risultati del fallback keyword (bug trovato dalla nuova suite).
- Il rollback delle migrazioni è garantito anche per le DDL (il modulo sqlite3 di
  Python committa implicitamente fuori transazione: ora BEGIN/COMMIT sono espliciti
  e `executescript` è vietato negli script di migrazione).

## [0.2.0] — 2026-07-14

### Changed — Rebrand: Engram → wadachi 轍 (Fase 0 roadmap)
- **Nuovo nome: wadachi** (轍 — i solchi che le ruote lasciano sulla strada). Scelto dopo un
  naming workshop con verifica sistematica di ~30 candidati (PyPI, domini, GitHub, collisioni
  nello spazio AI/memory). Nome PyPI riservato: [pypi.org/project/wadachi](https://pypi.org/project/wadachi/).
- **Package Python rinominato**: `engram` → `wadachi` (`from wadachi.store import …`).
- **Server MCP rinominato**: si registra come `wadachi` (era `engram`).
- **Entry point**: `wadachi` (+ alias legacy `engram`, così le config MCP esistenti che puntano
  a `venv/bin/engram` continuano a funzionare).
- **BRAIN_DIR default**: ora `~/.wadachi`; un brain legacy esistente in `~/.engram` viene
  rilevato e continua a funzionare senza modifiche.
- **Repo GitHub rinominato**: `EliaCinti/engram` → `EliaCinti/wadachi` (redirect automatici).
- **Sito**: engram.eliacinti.dev → **wadachi.eliacinti.dev** (301 dal vecchio dominio).

### Added
- **Brand identity "Sumi"** (`BRAND.md` + `assets/brand/`): palette inchiostro/vermiglio,
  tipografia Fraunces + Inter + JetBrains Mono, logomark a due pennellate con sigillo hanko,
  favicon, banner GitHub 1280×640.
- **Landing rebrandizzata** in stile Sumi (font self-hosted per CSP rigida, grafo hero
  ricolorato: hub vermiglio, nodi inchiostro, categorie in toni terra).
- Questo CHANGELOG.

## [0.1.0] — 2026-06-29

Stato pre-rebrand ("Engram 2.0"): 25 tool MCP — memoria persistente versionata (markdown +
SQLite), ricerca semantica locale (fastembed), auto-contesto, decision log, Constellation
(recall associativo con spreading activation + grafo entità via Graphify/claude-cli),
belief revision, reflection & insights, memoria procedurale, visualizzatore web del grafo.
