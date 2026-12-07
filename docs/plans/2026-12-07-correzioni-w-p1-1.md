# Correzioni W-P1.1 dopo la review Codex (W11-01 … W11-16)

- **Task:** `W-P1.1` (Security-Critical) · esecuzione Claude Code / Opus 5.5 (High) · seconda review Codex
- **Base:** `task/W-P1.1-server-mode-and-acl` @ `ed9efe6`
- **Contratto:** `docs/contracts/wadachi-contract-v1.md` (HQ) `v1.0-frozen`, SHA-256 `8c9bf025…f63d` (verificato il 7 dic 2026)
- **Report:** `docs/audit/2026-12-07-w-p1-1-red-team.md` (copiato dall'HQ)
- **Vincolo:** solo brain sintetici (`tmp_path` + marker `.synthetic-brain`). Il contratto non cambia: dove un'interpretazione tocca il lato Go la segnalo nell'handoff e non la decido io.

## Problema emerso in [PM], fuori dai 16 finding

Il brain personale `/Volumes/ExtremeSSD/wadachi-brain/brain.db` è già a **schema v4**. La migrazione `0004_server_mode_v1` è stata applicata il 7 dic 2026 alle 12:33 UTC. Il server MCP `wadachi` di Claude Code parte da `/Volumes/ExtremeSSD/wadachi/venv/bin/wadachi`, un'installazione *editable* del checkout, e il checkout è sul branch del task.

- È una migrazione additiva: aggiunge colonne e tabelle. Le 297 memorie ci sono ancora. `audit_events`, `tombstones`, `write_journal` e `memories_fts` sono vuote.
- Il runner ha fatto il backup automatico `backups/brain.db.bak.20261207-123355.v3`. Esiste anche il backup verificato di `W-P0.2`.
- Il codice di `main` (0.17.1) funziona su un DB v4: non trova migrazioni da applicare, ignora le colonne in più, e l'indice unico su `uid` accetta più NULL.
- **Rischio per questo lavoro:** con l'aggiunta di una migrazione `0005` sul branch, il prossimo processo MCP avviato la applicherebbe al brain personale. **Non si sviluppa nel checkout usato dal server MCP.**

Proposta (da approvare):
1. Il checkout principale torna su `main`. Il server MCP personale gira sul codice rilasciato, compatibile con v4.
2. Il lavoro si fa in un worktree separato, `/Volumes/ExtremeSSD/wadachi-wt/w-p1-1` (branch `task/W-P1.1-server-mode-and-acl`), con venv proprio. L'installazione editable del venv principale non lo vede.
3. Il ritorno del brain personale a v3 (dal backup) **non** fa parte di questo task: lo decide Elia.

## Approccio per finding

Ogni finding ha un commit dedicato, un test che fallisce prima della correzione e un esito per ID nel report. I raggruppamenti sotto indicano soltanto le dipendenze.

### Blocco A: durabilità (W11-01, W11-02, W11-03, W11-04, W11-15)

Questi finding condividono un unico modello.

- **Migrazione `0005`** (additiva):
  - aggiunge a `write_journal` le colonne `target_rel`, `temp_name`, `uid` e `content_hash`;
  - aggiunge a `tombstones` la colonna `event_id`;
  - crea la tabella `emergency_stops`.
- **W11-04 (staging privato):** i temporanei finiscono in `brain/.staging/<tx_id>.tmp`, con fsync del file e della directory.
  - All'avvio:
    - un file in staging senza una riga `committed` è un residuo di una transazione abortita, quindi si rimuove;
    - una riga `committed` si finalizza solo dopo questi controlli:
      - percorso relativo che si risolve dentro il brain di destinazione, senza symlink in uscita;
      - `uid` e `content_hash` uguali a quelli del DB.
    - Se il temporaneo manca, la proiezione Markdown si rigenera da SQLite, che è la fonte canonica (D1).
    - Uno stato indeterminato non diventa mai `done`: chiude il gate.
- **W11-01 (registro esterno write-ahead):** l'evento tombstone, con `event_id` stabile, si scrive nel registro esterno *prima* del COMMIT, dopo tutti i controlli e sotto il lock di scrittura.
  - La scrittura usa `O_APPEND`, `fsync` sul file e sulla directory alla creazione, e verifica la lunghezza scritta.
  - Se il commit fallisce senza crash, si accoda un record `void` con lo stesso `event_id`.
  - Se il crash cade fra append e commit, all'avvio il gate applica il tombstone e completa la cancellazione autorizzata. La cancellazione viene completata, non persa.
  - Se l'append fallisce, il DELETE risponde 503 e non tocca nulla.
- **W11-02 (gate di integrità persistente):** `system_state.integrity_gate` si chiude all'avvio e si apre solo dopo, in quest'ordine:
  - recovery del journal;
  - lettura completa del registro esterno;
  - purga di ogni uid, con la **stessa** funzione del DELETE (DB, FTS, beliefs, insights, versioni, feedback, file, sleep-cache, graphify-out, cache);
  - controllo delle collisioni (W11-03).

  Finché il gate è chiuso, l'heartbeat non porta il piano operativo fuori da `DEGRADED`.
  - In produzione `WADACHI_TOMBSTONE_LOG` è **obbligatorio**, senza default dentro il brain.
  - Un log mancante è accettato solo con `--init-tombstone-log` esplicito (primo avvio). Un log illeggibile o con una riga corrotta tiene il gate chiuso.
  - `wadachi serve` passa da una funzione testabile (`build_server`), così i test esercitano il vero entry point.
- **W11-03:** il nome del file usa l'UID intero (`<slug>-<uuid7>.md`), creato con `O_EXCL`. Il gate rileva le collisioni preesistenti di `filepath` su uid diversi e resta chiuso.
- **W11-15:** la purga di un tombstone viene rifiutata (`409 RETENTION_NOT_ELAPSED`) prima di `WADACHI_TOMBSTONE_MIN_RETENTION_DAYS`.
  - Il default è 100 giorni (R63: 3 mesi più margine). In produzione non si può scendere sotto 100.
  - La compattazione del registro esterno (`POST /v1/admin/tombstones/compact`, con step_up) rimuove solo le voci già purgate dal DB e oltre la retention. La riscrittura è atomica.

### Blocco B: piano di controllo (W11-05, W11-06, W11-07, W11-14, W11-16)

- **W11-05:** heartbeat, revoche, stop e resume applicano **solo i claim firmati**. Ogni tipo di comando ha i suoi campi fissi, presi dal contratto.
  - Un body non vuoto deve coincidere canonicamente con il comando firmato, altrimenti `400` senza mutazioni.
  - Un campo sconosciuto nei claim dà `400`.
  - L'asimmetria temporale resta solo per lo STOP.
  - *Per il lato Go:* il Broker e il Supervisor mettono il comando nel payload JWS (§3.3: "corpo firmato").
- **W11-06:** un UPSERT monotono `MAX(revoked_at)`, `MAX(expires_at)` vale per tutte le forme di revoca, con la stessa fusione in RAM. Test: consegna duplicata o fuori ordine, poi riavvio, poi lo stesso insieme di lease negati.
- **W11-07:** tabella `emergency_stops`. Uno `stop_id` già visto (attivo o già ripreso) restituisce l'esito persistito senza toccare epoch né stato, anche dopo un riavvio.
- **W11-14:**
  - il body si legge in streaming, con limite a 64 KB e controllo di `Content-Length`;
  - lo slot di concorrenza resta occupato fino alla fine reale del thread, anche dopo un timeout;
  - prima del COMMIT di ogni scrittura parte una guardia che ricontrolla lease, revoche, stato e scadenza;
  - stato e revoche passano sotto un lock leggero separato dal lock dello scrittore. Le restrizioni (stop, revoca) entrano in RAM *subito* e su disco poi: il 200 arriva sempre dopo il commit;
  - i tool MCP e gli handler admin girano in thread, quindi il loop resta reattivo;
  - la quota SSE si rilascia quando lo stream finisce.
- **W11-16:** l'ordine della validazione JWS diventa `alg → header vietati → kid → firma → iss/aud/typ → tempi`. `X-Policy-Version` si controlla dopo i passi 7–9, anche su `/mcp`. Aggiungo vettori con due errori e il codice atteso.

### Blocco C: trasporto, chiavi, ACL, audit, MCP (W11-08, W11-09, W11-10, W11-11, W11-12, W11-13)

- **W11-08:** prima di qualsiasi bind la validazione controlla:
  - owner, gruppo atteso (`--op-gid`/`--admin-gid`) e modo `0750` delle directory;
  - gli antenati: root o il servizio, e mai scrivibili da altri salvo sticky di root;
  - che directory, UID e GID dei due piani siano distinti, e diversi dall'EUID del servizio.

  Un socket preesistente si rimuove solo se è un socket del servizio con modo `0660`. Altrimenti si rifiuta l'avvio. Dopo il bind si ricontrollano tipo, owner e gruppo. Il peer si verifica su `accept()` **e** nel protocollo uvicorn (`connection_made`), che inietta nello scope l'UID letto *su quella connessione*. Il middleware a UID fisso sparisce.
- **W11-09:**
  - Lettura dei keyring:
    - apertura con `O_NOFOLLOW` e `fstat` sullo stesso descrittore;
    - in produzione: file `root` con modo senza bit di scrittura, antenati fidati;
    - nessun `kid` né chiave pubblica condivisi fra Broker e Sovereign.
  - Rotazione: si caricano entrambi i ring e si pubblica la coppia atomicamente. Un errore porta a EMERGENCY_STOP.
- **W11-10:**
  - Ricerca lessicale: FTS5 serve solo come filtro di match sui candidati in scope. Il ranking è un BM25 calcolato sul **solo corpus autorizzato**. Le statistiche globali di FTS5 dipendono anche da record fuori scope, quindi non si usano.
  - Grafo: si costruisce solo sui nodi autorizzati prima di esplorare e di applicare il limite.
  - ContextPack: si compila in un'unica transazione di lettura sulle righe già filtrate, senza seconda lettura per UID non ricontrollata.
  - Test: una variazione fuori scope non cambia risultati, ordine, conteggi né omissioni.
- **W11-11:**
  - Un'unica funzione calcola etichetta e autorizzazione per oggetto. La patch applica `max(attuale, richiesta, max_sensitivity del grant)`.
  - Desk: visibilità e sensibilità si verificano **prima** del CAS. Una desk invisibile dà `404`, non `409`.
  - Replay idempotente: si riautorizza sullo stato *corrente* dell'oggetto. Un oggetto tombstoned o non più visibile dà `404`, un grant mancante dà `403`.
- **W11-12:**
  - Ogni diniego (401, 403, 404, 409, 400 su segreti) va in audit in una transazione separata *dopo* il rollback, in un solo punto nello store.
  - `seq` è assegnato dentro la transazione `BEGIN IMMEDIATE` ed è incluso nell'evento canonico. Il verificatore controlla anche la continuità.
  - Documento la forma canonica e la provo con un verificatore indipendente che non importa `wadachi`.
  - Le catene v4 senza `seq` esistono solo in brain sintetici, più il brain personale, che ha zero eventi.
- **W11-13:**
  - Il server MCP gestisce `initialize` (negoziazione della versione), `notifications/initialized` (202), `ping`, `tools/list` con `inputSchema` e `tools/call`. GET e DELETE su `/mcp` danno 405.
  - Il catalogo si riconcilia con i 25 tool del §4.5, ciascuno mappato sugli stessi controlli `/v1`; `maintenance` e `register_project` restano assenti.
  - Adapter:
    - in produzione accetta solo `unix:///var/run/paios/tasks/<task_id>/memory.sock` e mai `wadachi-op.sock`/`wadachi-admin.sock`;
    - HTTP su loopback solo fuori produzione e con opt-in esplicito;
    - le notifiche non scrivono nulla su stdout.
  - Test con il **client SDK `mcp` vero**: initialize, initialized, tools/list, una lettura via stdio, poi l'adapter, poi un Broker stub su UDS, poi il piano op su UDS reale.

## Fatto quando

1. `W11-01…W11-16` hanno ciascuno un esito per ID, con commit e test, in `docs/audit/2026-12-07-w-p1-1-red-team.md` (sezione "Esiti").
2. La suite completa è verde su questo host, compresi i due test dei listener UDS (qui il bind AF_UNIX è ammesso; verificato in [PM]: 2/2 su `ed9efe6`).
3. Le prove del report (`review_checks.py`, `transport_checks.py`) girano sul nuovo SHA. Gli output attesi cambiano per i finding chiusi:
   - `same-title … paths 2`;
   - `before-db … tmp=0 journal=[]`;
   - `external log exists True`;
   - `MCP initialize 200`;
   - `OCC conflict audit entries 1`;
   - epoch dello STOP invariato.

   Gli output sono salvati come evidenza.
4. Nessun accesso al brain personale.
5. Nuovo SHA consegnato a Codex con l'handoff. `ROADMAP.md`, `CHANGELOG_AGENTI.md` e `NEXT_HANDOFF.md` sono aggiornati. Il branch resta separato da `main`.

## Limiti dichiarati in anticipo

- **Attestazione cross-UID reale:** richiede account di servizio distinti, quindi root e modifiche agli account macOS, vietate senza Gate B0. La prova si fa con l'EUID corrente come peer ammesso e con un UID atteso diverso come peer rifiutato prima dell'HTTP, sui due listener reali. La prova con identità realmente separate resta a Codex o alla P2.
- `launchd`, `/var/run` e i keyring `root:wheel` non si esercitano. Il profilo di produzione si prova con un owner fidato iniettato nei test.
- I tempi (canale laterale) non vengono misurati.
