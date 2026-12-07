# Catena di audit del Server Mode

Documento vivo: descrive la forma che un verificatore esterno (Broker,
Sovereign Control) deve ricalcolare sugli eventi ottenuti da
`GET /v1/admin/audit?after_seq=N`. Nasce dalla correzione W11-12.

## Evento

Ogni riga di `audit_events` contiene solo metadati: identità, operazione,
UID dell'oggetto, namespace, esito. Mai titoli, contenuti, query o segreti.

| Campo | Tipo | Note |
|---|---|---|
| `seq` | intero | 1, 2, 3, … senza buchi. Assegnato nella transazione di scrittura |
| `hash_format` | intero | `2` per gli eventi correnti; `1` solo per righe precedenti a W11-12 |
| `id` | stringa | `aud_<uuid7>` |
| `timestamp` | stringa | ISO-8601 UTC |
| `actor`, `peer_uid_role`, `lease_id`, `operation`, `object_uid` | stringa | |
| `namespaces` | lista di stringhe | ordinata, senza duplicati |
| `policy_version`, `result`, `correlation_id`, `request_id` | stringa | `result` ∈ `allow`, `deny` |
| `status_code` | intero | |
| `prev_hash` | stringa | `hash` dell'evento precedente; per `seq = 1` è `sha256:` + 64 zeri |
| `hash` | stringa | vedi sotto |

## Hash (formato 2)

```
payload   = { tutti i campi della tabella tranne `hash` }      # seq e hash_format inclusi
canonical = UTF-8( json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False) )
hash      = "sha256:" + hex( SHA-256( UTF-8(prev_hash) || canonical ) )
```

Il formato 1 è identico ma senza `seq` e `hash_format` nel payload.

## Regole di verifica

1. Il primo evento ha `seq = 1` e `prev_hash` genesi; ogni evento successivo
   ha `seq` = precedente + 1 e `prev_hash` = `hash` del precedente.
2. Dopo il primo evento di formato 2 non compaiono eventi di formato 1.
3. L'hash ricalcolato coincide con `hash`.

Una riga tolta, rinumerata o modificata rompe la regola 1 o la 3. La catena
non è firmata: chi ha accesso in scrittura al database può riscriverla tutta.
La garanzia vale contro la manomissione **dopo** che il verificatore esterno ha
già ritirato gli eventi e ne conserva l'ultimo `hash`.

## Dinieghi

Un diniego di scrittura (404 anti-oracolo, 403, 409 OCC, revoca o STOP
osservati prima del commit) viene registrato **dopo** il rollback, in una
transazione propria: la transazione annullata non porta via l'evento. Ogni
diniego produce un solo evento. Un errore nello scrivere l'evento non cambia
la risposta di diniego.

Implementazione: `ServerStore.audit_canonical_payload`, `audit_event_hash`,
`verify_audit_events` in `wadachi/server_store.py`. Test con un verificatore
indipendente (solo `hashlib` e `json`): `tests/test_server_audit_chain.py`.
