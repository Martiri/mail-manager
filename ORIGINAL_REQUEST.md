# Original User Request

## 2026-10-31T13:37:06Z

Implementare un sistema intelligente, automatizzato e serverless in cloud per la gestione della casella Gmail di Francesco (`francesco05.martiri@gmail.com`). Il sistema monitora le email in arrivo, identifica e segna come già lette promozioni e sconti, isola e notifica immediatamente le conversazioni personali inviate da privati in un'etichetta dedicata, e recapita report di riepilogo periodici su Telegram (@Maiil78_bot).

Working directory: `/home/franco/antigravity/Mail`
Integrity mode: development

## Requirements

### R1. Connessione sicura e monitoraggio Gmail
- Connessione alla casella `francesco05.martiri@gmail.com` tramite Google Gmail API ufficiale (OAuth 2.0).
- Bootstrap iniziale: scansione ed etichettatura dello storico degli ultimi 30 giorni.
- Monitoraggio incrementale: tracciamento continuo/periodico delle sole nuove email arrivate dopo l'ultimo controllo.

### R2. Classificazione intelligente con Gemini AI & Gestione Categorie
- Analisi automatica di mittente, oggetto e anteprima corpo per categorizzare con precisione ogni email:
  - **Promozioni e Sconti**: contrassegnate automaticamente come già lette (rimozione flag `UNREAD`) ed archiviazione opzionale dalla posta in arrivo.
  - **Conversazioni Personali**: riconoscimento di email inviate da persone fisiche / privati, applicazione dell'etichetta Gmail `Conversazioni Personali` e conservazione dello stato non letto/in evidenza.
  - **Transazionali e Notifiche di servizio**: categorizzazione dedicata (ordini, sicurezza, banche, ricevute).
- **Scoperta e proposta di nuove categorie con approvazione esplicita**: se l'analisi delle email individua gruppi tematici o categorie ricorrenti utili (es. Ricevute/Fatture, Viaggi, Newsletter formative, Notifiche bancarie), il sistema NON le crea arbitrariamente ma invia una proposta all'utente (tramite messaggio/report Telegram o richiesta di conferma); la nuova etichetta e la relativa regola vengono create e applicate solo dopo esplicito consenso dell'utente.
- Generazione automatica di una sintesi concisa (1-2 frasi) per ciascuna email rilevante.

### R3. Notifiche e Report Telegram (@Maiil78_bot)
- Notifica immediata: invio istantaneo di un messaggio su Telegram per ogni nuova email classificata come `Conversazioni Personali` (con mittente, oggetto e sintesi generata dall'AI).
- Report periodico: invio programmato (digest giornaliero/serale o a intervalli configurabili) contenente:
  - Numero totale di promozioni e sconti neutralizzati/segnati come letti.
  - Elenco riepilogativo delle comunicazioni personali e delle notifiche transazionali ricevute.
- Gestione protetta dei parametri Telegram (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`).

### R4. Deployment Cloud Serverless a Costo Zero (Privacy & 100% Free Tier)
- Architettura concepita per girare 24/7 in cloud senza dipendere dal PC locale, utilizzando il Free Tier permanente di Google Cloud (Google Cloud Run / Cloud Functions triggerate da Cloud Scheduler ogni 10-15 minuti).
- Massima privacy: il flusso rimane al 100% all'interno dell'account Google personale dell'utente, senza invio di dati a terze parti o piattaforme esterne a pagamento.
- Script di deploy e configurazione pronti all'uso per Google Cloud Platform, unitamente alla modalità di esecuzione locale/CLI per test e manutenzione.

### R5. Sicurezza e conformità credenziali
- Tutte le credenziali, token (`token.json`, token Telegram) e file `.env` devono avere rigorosamente permessi `600` (`-rw-------`) e proprietà `franco:franco`.
- Nessun token o segreto deve essere salvato nel controllo di versione (`.gitignore` obbligatorio).

## Verification Resources & Mechanisms

### Test Suite Programmatica
- Suite di test automatizzati (`pytest`) con mock completi delle risposte dell'API Gmail (campioni MIME sintetici per newsletter, promozioni, email private personali e notifiche transazionali).
- Verifica oggettiva dell'accuratezza della classificazione Gemini AI tramite mock di parsing e validazione di schema strutturato.
- Modalità di esecuzione `dry-run` (simulazione senza modifiche distruttive alla casella postale).
- Script di verifica connettività e invio ping di test su Telegram.

## Acceptance Criteria

### Autenticazione e Gmail API
- [ ] Il flusso OAuth 2.0 consente l'autenticazione corretta con l'API Gmail e archivia `token.json` con permessi `600`.
- [ ] Le email promozionali/sconti degli ultimi 30 giorni (e future) vengono contrassegnate come già lette (stato `UNREAD` rimosso).
- [ ] Viene creata (se non esistente) e applicata l'etichetta `Conversazioni Personali` a tutti i messaggi provenienti da persone fisiche.

### Classificazione ed Intelligenza Artificiale
- [ ] Gemini API categorizza correttamente i mock di test differenziando promozioni, privati e notifiche con uno schema JSON strutturato.
- [ ] Viene generato un sommario conciso per ciascun messaggio utile.

### Notifiche Telegram
- [ ] Lo script di test su Telegram invia con successo un messaggio di prova al bot `@Maiil78_bot`.
- [ ] Le email personali generano una notifica immediata formattata in modo chiaro e leggibile.
- [ ] Il report riepilogativo aggrega correttamente i contatori e le categorie.

### Cloud Serverless e Configurazione
- [ ] Sono presenti il `Dockerfile`, i requisiti `requirements.txt` e gli script di deploy per GCP Cloud Run / Cloud Functions.
- [ ] Il file `.env.example` e la gestione delle variabili d'ambiente sono completi e conformi alle policy di sicurezza.
- [ ] L'esecuzione dell'intera suite di test automatizzati passa con successo (100% pass).
