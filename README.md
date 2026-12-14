# Fork Auto Sync

Aggiornamento automatico di tutte le repository forkate dell'account GitHub ogni 15 minuti tramite **GitHub Actions** + notifiche su **Telegram** (`@dulps_bot`).

## Come funziona

1. Il workflow [`.github/workflows/sync-forks.yml`](.github/workflows/sync-forks.yml) viene eseguito ogni 15 minuti (`*/15 * * * *`) o manualmente via `workflow_dispatch`.
2. `scripts/sync_forks.py` interroga tutte le repository forkate con **una sola query GraphQL**, disabilita automaticamente **GitHub Actions** sulle eventuali nuove fork (evitando email di build/deploy falliti ereditati dai dev originali) e confronta l'ultimo commit della fork con quello del repository originale (`parent`).
3. Solo per le fork non allineate chiama `POST /repos/{owner}/{repo}/merge-upstream`:
   - **Aggiornamento pulito (`fast-forward` / `merge`)**: sincronizza automaticamente su GitHub e invia notifica su Telegram.
   - **Conflitto (`409 Conflict`)**: non sovrascrive le modifiche locali, salta la repository e avvisa una sola volta su Telegram in attesa di risoluzione manuale.
   - **Keepalive automatico**: aggiorna `sync_state.json` almeno ogni 25 giorni per evitare la disattivazione automatica di GitHub Actions dopo 60 giorni senza commit.

## Secrets richiesti (`Settings -> Secrets and variables -> Actions`)

- `FORK_SYNC_TOKEN`: token GitHub con permessi `repo` e `workflow`
- `TG_BOT_TOKEN`: token del bot Telegram
- `TG_CHAT_ID`: chat ID Telegram destinatario
