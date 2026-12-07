# 0002 — Registro tombstone write-ahead e gate di integrità all'avvio

- **Stato:** proposta (da approvare con il piano `2026-12-07-correzioni-w-p1-1.md`)
- **Data:** 2026-12-07
- **Contesto:** finding W11-01, W11-02 e W11-04 della review Codex su `ed9efe6`. Contratto `v1.0-frozen` §7.3: il registro tombstone vive fuori dallo snapshot e un restore lo riapplica prima di uscire da `DEGRADED`.

## Decisione

1. **Il registro esterno è autorevole e si scrive per primo.** L'evento `tombstone` contiene `{event_id, uid, namespace, deleted_at, reason_code, actor_role}`, senza contenuto né hash. Si accoda con fsync *prima* del COMMIT SQLite del DELETE. Se il commit fallisce senza crash, segue un evento `void` con lo stesso `event_id`.
2. **Un gate di integrità persistente si chiude a ogni avvio** (`system_state.integrity_gate`). Si apre solo quando:
   - il journal è riconciliato;
   - il registro è letto per intero ed è valido;
   - ogni uid del registro è stato purgato con la stessa funzione del DELETE;
   - non ci sono collisioni di proiezione.

   Con il gate chiuso il piano operativo risponde 503, anche se arriva l'heartbeat.
3. **In produzione `WADACHI_TOMBSTONE_LOG` non ha default.** Un default dentro il brain finirebbe nello snapshot. Un log assente blocca l'avvio, salvo `--init-tombstone-log` esplicito al primo avvio.

## Perché

- Con il registro scritto dopo il commit, un crash fra i due passi o un restore fatto prima del riavvio perdono il tombstone. Era il caso osservato da Codex. Con il registro scritto prima, il caso peggiore è un DELETE autorizzato che viene **completato** al riavvio. In un sistema di cancellazione è l'errore nella direzione giusta.
- Il gate trasforma "ricordarsi di chiamare `apply_tombstone_log`" in un invariante del normale entry point.

## Scartate

- **Outbox nel DB, consegna dopo il commit.** Ha identità e ripetibilità, ma l'outbox vive nello snapshot: un restore fatto prima del riavvio la perde.
- **Default del log sotto il brain.** È proprio il difetto di W11-02.
- **Saltare le righe corrotte del registro.** Sarebbe fail-open su una sorgente di cancellazioni.

## Conseguenze

- Il Supervisor deve fornire e conservare `WADACHI_TOMBSTONE_LOG` su storage di servizio. Lo segnalo nell'handoff per P2.3/P4.1.
- Un registro illeggibile ferma il piano operativo finché il proprietario non interviene. È una scelta voluta.
