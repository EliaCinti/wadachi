# Correzioni W-P1.1 dopo la seconda review Codex (R2-01 … R2-06)

- **Task:** `W-P1.1` (Security-Critical) · esecuzione Claude Code / Opus 5.5 (High) · terza review Codex
- **Base:** `task/W-P1.1-server-mode-and-acl` @ `c5d4ceb` (worktree `/Volumes/ExtremeSSD/wadachi-wt/w-p1-1`)
- **Verbale:** HQ `docs/audit/2026-12-07-w-p1-1-seconda-review.md`; prove indipendenti in HQ `docs/audit/2026-12-07-w-p1-1-r2/`
- **Contratto:** `v1.0-frozen`, SHA-256 `8c9bf025…f63d` (ricontrollato il 7 dic 2026). Non cambia.
- **Vincoli:** solo brain sintetici. Nessun merge su `main`. Nessuna modifica ai permessi dell'host.

## Punto di partenza misurato (7 dic 2026, prima di toccare codice)

- Suite su `git archive c5d4ceb`, con ambiente pulito (HOME, TMPDIR e cache fastembed in scratch, `HF_HUB_OFFLINE=1`): **462 passati** in 21,7 s su Darwin 27.0.0 arm64, bind UDS consentito.
- Prove Codex `docs/audit/2026-12-07-w-p1-1-r2/` sulla stessa base:
  - 4 passate;
  - 1 fallita: `test_history_policy[None-False]`. Riproduce R2-01.

## Approccio per ID

Ogni ID ha un commit suo, una regressione che **fallisce su `c5d4ceb` e passa sul commit di correzione** (matrice di mutazione come nel round precedente) e un esito per ID nel report.

### R2-01 · storia legacy (priorità 1)

Oggi, in `_version_label`, un'etichetta NULL o sconosciuta diventa `restricted`. Un grant operativo può leggere quel livello.

- **Decisione proposta:**
  - Un'etichetta storica non dimostrata vale **`excluded`** ai fini dell'autorizzazione: mai sul piano operativo, visibile solo dal canale admin (§4.2 p.2).
  - Una sentinella nuova (`unclassified`) richiederebbe di toccare `SENSITIVITY_ORDER` e il contratto, quindi la scarto.
- **Effetto:**
  - `memory_history` omette anche la data (`replaced_at`) di queste versioni, perché è un metadato;
  - `as_of` omette la memoria se la versione valida alla data non è classificata. Non ripiega sull'etichetta corrente.
- **Difesa in profondità:** `Grant.allows` restituisce `False` su qualunque sensibilità fuori da `SENSITIVITY_ORDER`, invece di sollevare `KeyError`.
- **Riclassificazione autorevole:** fuori da questo task. Resta un punto aperto per l'admin/Inspector (`W-P2.1`). Fino ad allora le righe legacy restano escluse.
- **Test:**
  - un DB sintetico portato a v5 con il vero runner di migrazione, con versioni scritte prima della 0005 (NULL);
  - `as_of` e `memory_history` sotto lease `restricted` non vedono né contenuto né date;
  - controllo positivo: una versione storica classificata `internal` o `restricted` resta visibile.

### R2-02 · durata dello slot MCP/SSE (priorità 2)

Oggi, nel ramo SSE, `released_by_stream=True` salta `_release_when_done`. Dopo un timeout la chiusura dello stream libera lo slot mentre il thread del tool lavora ancora.

- **Correzione:** un unico oggetto `_SlotGuard` per richiesta, con due "detentori", `work` e `stream`.
  - Lo slot si rilascia **una sola volta**, quando tutti i detentori registrati hanno finito.
  - Vale per REST e MCP JSON: detentore `work`, se il thread è partito.
  - Vale per MCP SSE: detentori `work` e `stream`. La chiusura per fine normale, disconnessione o revoca fra frame segna solo `stream`.
  - Se la risposta non viene mai inviata, il `finally` dell'handler chiude il detentore `stream`.
  - Il rilascio è idempotente, protetto da un flag sotto lock: un doppio `release` non porta mai il contatore sotto zero.
- **Regressione deterministica:**
  - il tool resta bloccato su un `threading.Event`; con `op_timeout_s` basso arriva la risposta SSE di timeout e lo stream si chiude;
  - lo slot **resta occupato**, verificato su `limiter._total` e con una seconda richiesta che riceve 429;
  - si rilascia l'evento: lo slot torna a 0 e la richiesta successiva passa;
  - ci sono varianti con disconnessione del client a metà stream e con lavoro già concluso: un solo rilascio, contatore mai negativo.

### R2-03 · un solo writer per brain prima del recovery (priorità 3)

- **Lock per brain:**
  - `build_server` acquisisce `fcntl.flock(LOCK_EX | LOCK_NB)` su `brain_dir/.serve.lock` **prima** di costruire `ServerStore`, cioè prima di migrazioni, recovery del journal e gate;
  - il descrittore resta aperto per tutta la vita di `serve`, dentro `ServerContext`;
  - un secondo avvio fallisce subito, con exit 1 e un messaggio chiaro, senza aprire il DB né toccare i socket;
  - dopo un crash il kernel rilascia il lock, quindi il riavvio funziona.
- **Socket preesistente**, in `_prepare_socket_path`. Oltre a tipo, UID e modo:
  - si verifica il **GID** atteso del piano;
  - si distingue **vivo da obsoleto** con un `connect()` non bloccante: una connessione accettata, o una risposta diversa da `ECONNREFUSED`/`ENOENT`, significa listener attivo e quindi rifiuto di partire;
  - solo `ECONNREFUSED` porta a `unlink`.
- **Prova reale:**
  - in un sottoprocesso, `serve` su UDS veri con brain sintetico;
  - un secondo `serve` sullo stesso brain esce con 1. I socket del primo esistono ancora e il primo risponde a `GET /v1/health`;
  - `kill -9` del primo, poi riavvio: parte, sostituisce il socket obsoleto e risponde.
  - Più un caso con socket preesistente di GID errato, e un caso con listener vivo di un altro processo sullo stesso percorso.
- **Residuo dichiarato:**
  - la modalità locale legacy (MCP stdio, `store.py`) non prende questo lock;
  - in produzione la directory del brain appartiene a `paios-wadachi` e nessun altro account può aprirla (§2.1, D3);
  - lo scrivo nel report invece di estendere il lock a tutto il CLI.

### R2-04 · forma wire dei comandi firmati

La forma diventa esattamente quella del contratto, con tutti i campi elencati **obbligatori**.

| Comando | Campi (contratto) | Rapporto con `iat`/`exp` |
|---|---|---|
| heartbeat §3.5 | `seq, issued_at, state, min_valid_epoch, policy_version` | `issued_at == iat` |
| emergency_stop §3.6 | `stop_id, nonce, issued_at, expires_at, reason` | `issued_at == iat`, `expires_at == exp` (coerenza interna). **Nessun** confronto con l'orologio: con firma valida, uno STOP scaduto o con clock sfasato resta accettato |
| resume §3.6 | `stop_id, nonce, issued_at, expires_at, approved_by, amr` | `issued_at == iat`, `expires_at == exp`, `exp - iat ≤ 120` |
| revocation §3.3 | solo `lease_ids, principals, task_ids, min_valid_epoch` (almeno una) | `revoked_at := iat` firmato |

- **Decisione proposta sulla revoca:**
  - il contratto dice *«qualunque altro campo → 400»*, ma oggi il codice accetta anche `revoked_at` e `reason` (e voci `{sub, revoked_at}` dentro `principals`) e, in assenza, usa l'orologio del server;
  - li tolgo: il cutoff `iat ≤ revoked_at` usa l'`iat` del JWS di revoca, cioè l'istante della decisione del Broker, sotto firma;
  - `principals` e `task_ids` diventano liste di stringhe.
  - Un'estensione normativa passerebbe per `v1.1` del contratto.
- **Test:** vettori per comando con:
  - campo mancante → 400;
  - campo in più → 400;
  - tempi incoerenti → 400.
  - STOP con firma valida, `exp` passato e clock spostato di ±1 h → accettato;
  - un documento di fixture JSON per comando, la forma condivisa da riusare lato Go.

### R2-05 · precedenza dei dinieghi

- **Ordine proposto in `check_operational_access`:**
  1. passi 1–6 sul token (invariati, in `parse_and_validate_lease`);
  2. **EMERGENCY_STOP**: precedenza globale (§3.5: «503 su tutto, tranne health»; §3.6 p.3);
  3. scadenza in volo;
  4. **7** epoch;
  5. **8** revoche;
  6. **9** stato (`DEGRADED`, `FROZEN` per le scritture);
  7. **10** `X-Policy-Version`.
- **Scelta:** lo STOP viene dopo la verifica del token e non prima. Un token falso riceve 401 anche durante lo stop; entrambi gli esiti negano.
- **Test** su REST **e** `/mcp`, con coppie di condizioni:
  - FROZEN + lease revocato su scrittura → 401 (prima 503);
  - FROZEN + epoch superato → 401;
  - DEGRADED + revocato → 401;
  - STOP + revocato → 503 `EMERGENCY_STOP_ACTIVE`;
  - STOP + header policy errato → 503.

### R2-06 · profilo keyring di produzione

- **Profilo esatto del §3.8:** `KeyringProfile(uid=0, gid=0, mode=0o444)`.
  - In produzione `_read_protected_file` lo confronta sullo stesso `fstat` del descrittore: owner, gruppo e modo esatti, oltre agli antenati fidati già presenti.
  - Il controllo gira all'avvio, dentro `load_keyring_pair`. Un rifiuto porta a EMERGENCY_STOP, come oggi.
- **Evidenza senza toccare i permessi dell'host:**
  - (a) la funzione pura di verifica, su `os.stat_result` sintetici: il profilo conforme è accettato, mentre gid ≠ 0, `0644`, `0440` e uid ≠ 0 sono rifiutati;
  - (b) il percorso reale su un file in `tmp_path` con profilo iniettato `(euid, egid, 0o444)`: accettato a `0444`, rifiutato a `0644` e con gid diverso. Il profilo iniettabile esiste solo nei test; la produzione usa la costante.

## Ordine di esecuzione

1. R2-01, poi R2-02, poi R2-03 (la priorità del verbale); poi R2-04, R2-05, R2-06.
2. Per ogni ID: prima la regressione, che deve fallire sulla base; poi la correzione, la suite completa e il commit.
3. Alla fine:
   - suite completa più prove Codex `r2/` su `git archive` dell'ultimo SHA, su host con bind UDS;
   - matrice di mutazione R2;
   - sezione «Esiti R2» per ID e SHA in `docs/audit/2026-12-07-w-p1-1-red-team.md` del branch, evidenze in `docs/audit/2026-12-07-w-p1-1-r2-evidence/`.
4. HQ:
   - `ROADMAP.md` resta `IN_REVIEW` con il nuovo SHA;
   - voce in `docs/CHANGELOG_AGENTI.md`;
   - `docs/handoffs/NEXT_HANDOFF.md` con il prompt per la terza review Codex · `Astra`.
   - Il merge su `main` resta bloccato.

## Fatto quando

1. R2-01…R2-06 hanno ciascuno un commit, una regressione con esito di mutazione (fallisce sulla base, passa sul fix) e un esito per ID nel report del branch.
2. Le 5 prove Codex `r2/` passano tutte sull'ultimo SHA, compresa `None-False`.
3. Suite completa verde su `git archive` dell'ultimo SHA, su host con bind UDS. Il log ha SHA, data e piattaforma.
4. HQ aggiornato (ROADMAP, CHANGELOG, NEXT_HANDOFF) per la terza review. Nessun merge.

## Punti aperti che non decido io

- La riclassificazione autorevole delle versioni legacy (admin/Inspector, `W-P2.1`).
- Il lock esteso anche alla modalità locale legacy, se Codex lo ritiene necessario oltre all'isolamento OS di produzione.
- Il lato Go: deve emettere i comandi con la forma wire fissata in R2-04. Le fixture JSON sono il riferimento.
