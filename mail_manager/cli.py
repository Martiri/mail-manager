"""Command Line Interface for Mail Manager."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from typing import Optional, Sequence

from mail_manager.core.config import get_settings
from mail_manager.pipeline import MailPipeline
from mail_manager.telegram.bot import ping_telegram_command


def _process_forwarded_update(pipeline: MailPipeline, raw_json: str) -> None:
    """Processes a Telegram update forwarded by the Cloudflare Worker (webhook mode).

    The Worker already answered the callback query (spinner/toast), so the callback
    query id is stripped to avoid a duplicate (and failing) answerCallbackQuery call.
    """
    if not raw_json:
        return
    try:
        update = json.loads(raw_json)
    except json.JSONDecodeError as err:
        logging.warning("[WEBHOOK] TELEGRAM_UPDATE_JSON non valido: %s", err)
        return

    cq = update.get("callback_query")
    if not cq:
        return
    cq.pop("id", None)

    from mail_manager.telegram.callback import process_telegram_callback_update

    pipeline.ensure_authenticated()
    try:
        res_text = process_telegram_callback_update(
            update=update,
            gmail_client=pipeline.gmail,
            tracker=pipeline.discovery_tracker,
            bot_client=pipeline.notifier.client,
        )
        if res_text:
            logging.info("[WEBHOOK] Callback elaborata: %s", res_text)
            pipeline.notifier.client.send_message(text=f"<b>{res_text}</b>", parse_mode="HTML")
    except Exception as err:
        logging.exception("[WEBHOOK] Errore elaborazione callback: %s", err)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mail-manager",
        description="Assistente intelligente Gmail & Telegram per Francesco (francesco05.martiri@gmail.com)",
    )
    parser.add_argument(
        "--bootstrap",
        action="store_true",
        help="Esegue la scansione storica degli ultimi 30 giorni.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simula l'esecuzione senza modificare etichette o stato di lettura su Gmail.",
    )
    parser.add_argument(
        "--send-digest",
        "--digest",
        dest="send_digest",
        action="store_true",
        help="Invia il report di riepilogo su Telegram al termine del ciclo.",
    )
    parser.add_argument(
        "--ping-telegram",
        action="store_true",
        help="Verifica la connettività inviando un messaggio di test a @Maiil78_bot.",
    )
    parser.add_argument(
        "--poll-callbacks",
        "--process-callbacks",
        dest="poll_callbacks",
        action="store_true",
        help="Controlla ed esegue le risposte ai pulsanti di approvazione categorie su Telegram.",
    )
    parser.add_argument(
        "--max-messages",
        type=int,
        default=None,
        help="Limita il numero massimo di email da elaborare in questo ciclo.",
    )
    parser.add_argument(
        "--realtime-alerts",
        action="store_true",
        help="Forza l'invio degli alert singoli anche durante il bootstrap.",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=30,
        help="Giorni di storico da considerare (default: 30).",
    )
    parser.add_argument(
        "--sweep-inbox",
        action="store_true",
        help="Ripulisce la Posta in arrivo archiviando tutte le email non personali nelle rispettive etichette.",
    )
    parser.add_argument(
        "--digest-type",
        choices=["morning", "evening", "weekly", "auto"],
        default="auto",
        help="Tipo di digest da inviare ('morning', 'evening', 'weekly' o 'auto').",
    )
    parser.add_argument(
        "--weekly-promo",
        action="store_true",
        help="Invia immediatamente il recap promozionale settimanale a @Maiil78_bot (max 10 righe).",
    )
    parser.add_argument(
        "--auto-reports",
        action="store_true",
        help="Invia automaticamente il report mattutino, serale o settimanale se dovuto in base alla finestra oraria e allo storico salvato.",
    )
    parser.add_argument(
        "--process-update",
        action="store_true",
        help="Elabora l'update Telegram inoltrato in TELEGRAM_UPDATE_JSON (modalità webhook Cloudflare).",
    )
    parser.add_argument(
        "--daemon",
        action="store_true",
        help="Avvia il demone continuo in background (ascolto istantaneo tasti Telegram + sync Gmail ogni 3 min + doppi report 08:00 e 20:00 + recap promo Domenica ore 20:00).",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    settings = get_settings()
    logging.basicConfig(
        level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    # Enforce security (chmod 600 & .gitignore check)
    settings.validate_security()

    if args.ping_telegram:
        return ping_telegram_command()

    dry_run = args.dry_run or settings.DRY_RUN
    pipeline = MailPipeline(settings=settings, dry_run=dry_run)

    if args.weekly_promo:
        pipeline.ensure_authenticated()
        print("🏷️ Invio recap promozioni settimanale in corso...")
        ok = pipeline.send_weekly_promotions_summary()
        print(f"✅ Esito invio recap promozioni settimanale: {ok}")
        return 0 if ok else 1

    if args.daemon:
        from datetime import datetime
        import time
        from zoneinfo import ZoneInfo

        logging.info(
            "Avvio demone Mail Manager (sync Gmail ogni %d min + ascolto tasti Telegram + doppi report: mattutino 08:00 e serale 20:00 + recap promo Domenica ore 20:00)...",
            settings.SYNC_INTERVAL_MINUTES,
        )
        last_sync = 0.0
        sync_interval = settings.SYNC_INTERVAL_MINUTES * 60
        rome_tz = ZoneInfo("Europe/Rome")

        while True:
            # 1. Telegram interactive callback polling (isolated)
            try:
                pipeline.poll_and_process_callbacks()
            except Exception as cb_err:
                logging.warning("[CALLBACKS] Errore ascolto pulsanti Telegram: %s", cb_err)

            now = time.time()
            now_rome = datetime.now(rome_tz)

            # 2. Check daily reports from persistent state
            state = pipeline.state_manager.load()
            send_daily = False
            cycle_digest_type = "standard"
            if state.should_send_morning_report(now_rome):
                send_daily = True
                cycle_digest_type = "morning"
                logging.info("🌅 Innescato report mattutino (finestra 08:00-14:00)...")
            elif state.should_send_evening_report(now_rome):
                send_daily = True
                cycle_digest_type = "evening"
                logging.info("🌙 Innescato report serale (ore >= 20:00)...")

            # 3. Check weekly promo recap from persistent state
            send_weekly_promo = state.should_send_weekly_promo(now_rome)
            if send_weekly_promo:
                logging.info("🏷️ Innescato recap settimanale promozioni (Domenica ore >= 20:00)...")

            # 4. Gmail sync cycle (strictly every 180s or when daily report is due)
            if send_daily or (now - last_sync >= sync_interval):
                last_sync = now
                logging.info("[CYCLE] Inizio scansione posta...")
                try:
                    summary = pipeline.run_cycle(
                        bootstrap=False,
                        send_digest=send_daily,
                        digest_type=cycle_digest_type,
                    )
                    logging.info("[CYCLE] Concluso. Prossimo controllo tra 180s")
                    if send_daily and summary.digest_sent and not dry_run:
                        s = pipeline.state_manager.load()
                        if cycle_digest_type == "morning":
                            s.mark_morning_report_sent(now_rome)
                        elif cycle_digest_type in ("evening", "standard"):
                            s.mark_evening_report_sent(now_rome)
                        pipeline.state_manager.save(s)
                except Exception as cycle_err:
                    logging.exception("[CYCLE] Errore durante la scansione posta: %s", cycle_err)

                # Send weekly promo recap on Sunday evening
                if send_weekly_promo:
                    try:
                        logging.info("[WEEKLY] Invio recap promozionale settimanale...")
                        ok_w = pipeline.send_weekly_promotions_summary()
                        if ok_w and not dry_run:
                            s = pipeline.state_manager.load()
                            s.mark_weekly_promo_sent(now_rome)
                            pipeline.state_manager.save(s)
                    except Exception as weekly_err:
                        logging.exception("[WEEKLY] Errore invio recap settimanale: %s", weekly_err)

            time.sleep(3.0)

    if args.sweep_inbox:
        print(f"🧹 Avvio ripulitura Posta in arrivo (ultimi {args.days} giorni)...")
        stats = pipeline.sweep_inbox(days=args.days, max_messages=args.max_messages or 500)
        print("✅ Posta in arrivo ripulita con successo!")
        for lbl, count in stats.items():
            print(f"  📁 {lbl}: {count}")
        return 0

    if args.poll_callbacks:
        handled = pipeline.poll_and_process_callbacks()
        print(f"✅ Callback Telegram processate: {handled}")
        if not args.bootstrap and not args.send_digest:
            return 0

    # Also check pending callbacks before running sync
    webhook_mode = os.getenv("TELEGRAM_WEBHOOK_MODE", "").lower() in ("1", "true", "yes")
    forwarded_update = (os.getenv("TELEGRAM_UPDATE_JSON") or "").strip()

    if args.process_update or forwarded_update:
        _process_forwarded_update(pipeline, forwarded_update)
    elif not webhook_mode:
        # Legacy polling (only when no Telegram webhook is registered)
        pipeline.poll_and_process_callbacks()

    send_digest = args.send_digest
    digest_type = args.digest_type
    send_weekly = False
    now_rome = None

    if args.auto_reports:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now_rome = datetime.now(ZoneInfo("Europe/Rome"))
        state = pipeline.state_manager.load()
        if state.should_send_morning_report(now_rome):
            send_digest = True
            digest_type = "morning"
            logging.info("🌅 Auto-report: innescato report mattutino (finestra 08:00-14:00)")
        elif state.should_send_evening_report(now_rome):
            send_digest = True
            digest_type = "evening"
            logging.info("🌙 Auto-report: innescato report serale (ore >= 20:00)")
        else:
            send_digest = False
            digest_type = "standard"

        if state.should_send_weekly_promo(now_rome):
            send_weekly = True
            logging.info("🏷️ Auto-report: innescato recap settimanale promozioni (Domenica)")
    elif digest_type == "auto":
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now_rome = datetime.now(ZoneInfo("Europe/Rome"))
        digest_type = "morning" if now_rome.hour < 14 else "evening"

    summary = pipeline.run_cycle(
        bootstrap=args.bootstrap,
        send_digest=send_digest,
        max_messages=args.max_messages,
        send_realtime_alerts=True if args.realtime_alerts else None,
        digest_type=digest_type,
    )

    if not dry_run and send_digest and summary.digest_sent and now_rome:
        state = pipeline.state_manager.load()
        if digest_type == "morning":
            state.mark_morning_report_sent(now_rome)
        elif digest_type in ("evening", "standard"):
            state.mark_evening_report_sent(now_rome)
        pipeline.state_manager.save(state)

    if send_weekly:
        try:
            ok_w = pipeline.send_weekly_promotions_summary()
            if ok_w and not dry_run and now_rome:
                state = pipeline.state_manager.load()
                state.mark_weekly_promo_sent(now_rome)
                pipeline.state_manager.save(state)
        except Exception as w_err:
            logging.exception("Errore invio recap promo settimanale: %s", w_err)

    # Automatic sweep of INBOX to keep inbox clean of non-personal, non-daily-word emails
    if not dry_run and not args.bootstrap:
        try:
            sweep_stats = pipeline.sweep_inbox(days=args.days, max_messages=args.max_messages or 500)
            archived_total = sum(v for k, v in sweep_stats.items() if k not in ("personal_kept", "parola_kept"))
            logging.info(
                "🧹 Inbox Sweep automatico: archiviate %d email, mantenute %d personali e %d Parola del Giorno",
                archived_total,
                sweep_stats.get("personal_kept", 0),
                sweep_stats.get("parola_kept", 0),
            )
        except Exception as sweep_err:
            logging.exception("Errore durante Inbox Sweep automatico: %s", sweep_err)

    mode_str = "[DRY-RUN] " if summary.dry_run else ""
    print(
        f"\n{mode_str}=== RIEPILOGO ESECUZIONE MAIL MANAGER ===\n"
        f"📩 Email trovate:              {summary.fetched_count}\n"
        f"⚙️  Email analizzate:           {summary.processed_count}\n"
        f"🧹 Promozioni segnate lette:   {summary.promotions_neutralized}\n"
        f"👤 Conversazioni personali:    {summary.personal_detected}\n"
        f"🔔 Notifiche transazionali:    {summary.transactional_detected}\n"
        f"📂 Altre email:                {summary.other_detected}\n"
        f"💡 Nuove categorie proposte:   {summary.proposals_triggered}\n"
        f"📊 Report Telegram inviato:    {'Sì' if summary.digest_sent else 'No'}\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
