/**
 * Mail Manager - Cloudflare Worker (free tier)
 *
 * 1. scheduled(): cron affidabile -> avvia il workflow GitHub Actions (workflow_dispatch).
 * 2. fetch(): webhook Telegram -> risponde subito al click (toast) e avvia il workflow
 *    passando l'update come input, cosi' "Sincronizza Ora" / "Segna come Letta" /
 *    "Approva categoria" vengono elaborati in ~30s invece di aspettare il prossimo cron.
 *
 * Secrets richiesti: GH_DISPATCH_TOKEN, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, WEBHOOK_SECRET
 * Vars: GH_REPO (es. "Martiri/mail-manager"), GH_WORKFLOW (default "mail_sync.yml"), GH_REF (default "main")
 */

async function dispatchWorkflow(env, inputs = {}) {
  const repo = env.GH_REPO;
  const workflow = env.GH_WORKFLOW || "mail_sync.yml";
  const ref = env.GH_REF || "main";
  const resp = await fetch(
    `https://api.github.com/repos/${repo}/actions/workflows/${workflow}/dispatches`,
    {
      method: "POST",
      headers: {
        Authorization: `Bearer ${env.GH_DISPATCH_TOKEN}`,
        Accept: "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "mail-manager-trigger",
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ ref, inputs }),
    }
  );
  if (resp.status !== 204) {
    console.error(`GitHub dispatch failed: ${resp.status} ${await resp.text()}`);
  }
  return resp.status === 204;
}

async function telegram(env, method, payload) {
  return fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/${method}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(dispatchWorkflow(env));
  },

  async fetch(request, env, ctx) {
    const url = new URL(request.url);

    if (request.method === "GET") {
      return new Response("mail-manager trigger OK", { status: 200 });
    }

    if (request.method !== "POST" || url.pathname !== `/tg/${env.WEBHOOK_SECRET}`) {
      return new Response("Not found", { status: 404 });
    }
    if (request.headers.get("X-Telegram-Bot-Api-Secret-Token") !== env.WEBHOOK_SECRET) {
      return new Response("Forbidden", { status: 403 });
    }

    let update;
    try {
      update = await request.json();
    } catch {
      return new Response("ok", { status: 200 });
    }

    const cq = update.callback_query;
    if (!cq || String(cq.from?.id) !== String(env.TELEGRAM_CHAT_ID)) {
      return new Response("ok", { status: 200 });
    }

    ctx.waitUntil(
      (async () => {
        await telegram(env, "answerCallbackQuery", {
          callback_query_id: cq.id,
          text: "⏳ Richiesta ricevuta, elaboro...",
          show_alert: false,
        });
        await dispatchWorkflow(env, { update_json: JSON.stringify(update) });
      })()
    );
    return new Response("ok", { status: 200 });
  },
};
