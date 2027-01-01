import makeWASocket, {
  DisconnectReason,
  downloadMediaMessage,
  extractMessageContent,
  fetchLatestBaileysVersion,
  getContentType,
  useMultiFileAuthState,
} from "baileys";
import pino from "pino";
import qrcode from "qrcode-terminal";

const WA_ENABLED = String(process.env.WA_ENABLED ?? "true").toLowerCase() !== "false";
const BOT_API_URL = (process.env.BOT_API_URL || "http://bot:8765").replace(/\/+$/, "");
const BRIDGE_SECRET = process.env.WA_BRIDGE_SECRET || "yume-local-bridge";
const WA_PHONE_NUMBER = (process.env.WA_PHONE_NUMBER || "").replace(/\D/g, "");
const AUTH_DIR = process.env.WA_AUTH_DIR || "/app/auth";
const MAX_MEDIA_BYTES = 12 * 1024 * 1024; // 12 MB cap aligned with Python doc_reader

const logger = pino({ level: "warn" });
const groupNameCache = new Map(); // jid -> { name, expiresAt }

let reconnectDelayMs = 3000;
let pairingRequested = false;

function normalizeJidUser(jid) {
  if (!jid || typeof jid !== "string") return "";
  return jid.split("@")[0].split(":")[0].toLowerCase();
}

/**
 * Recursively unwrap WhatsApp message wrappers (ephemeral, viewOnce, documentWithCaption, edited)
 * so forwarded documents, PDFs, DOCX, and captions are never missed.
 */
function unwrapMessage(rawMsg) {
  let current = extractMessageContent(rawMsg) || rawMsg;
  for (let depth = 0; depth < 6 && current && typeof current === "object"; depth += 1) {
    if (current.ephemeralMessage?.message) {
      current = current.ephemeralMessage.message;
    } else if (current.viewOnceMessage?.message) {
      current = current.viewOnceMessage.message;
    } else if (current.viewOnceMessageV2?.message) {
      current = current.viewOnceMessageV2.message;
    } else if (current.viewOnceMessageV2Extension?.message) {
      current = current.viewOnceMessageV2Extension.message;
    } else if (current.documentWithCaptionMessage?.message) {
      current = current.documentWithCaptionMessage.message;
    } else if (current.editedMessage?.message) {
      current = current.editedMessage.message;
    } else {
      break;
    }
  }
  return current || null;
}

function extractTextFromMessage(rawMsg) {
  const msg = unwrapMessage(rawMsg);
  if (!msg) return "";
  if (typeof msg.conversation === "string") return msg.conversation;
  if (msg.extendedTextMessage?.text) return msg.extendedTextMessage.text;
  if (msg.imageMessage?.caption) return msg.imageMessage.caption;
  if (msg.documentMessage?.caption) return msg.documentMessage.caption;
  if (msg.videoMessage?.caption) return msg.videoMessage.caption;
  if (msg.buttonsResponseMessage?.selectedDisplayText) return msg.buttonsResponseMessage.selectedDisplayText;
  if (msg.listResponseMessage?.title) return msg.listResponseMessage.title;
  return "";
}

function getContextInfo(rawMsg) {
  const msg = unwrapMessage(rawMsg);
  if (!msg) return null;
  const type = getContentType(msg);
  if (!type) return null;
  return msg[type]?.contextInfo || null;
}

async function getGroupName(sock, chatJid) {
  if (!chatJid.endsWith("@g.us")) return chatJid;
  const cached = groupNameCache.get(chatJid);
  if (cached && cached.expiresAt > Date.now()) {
    return cached.name;
  }
  try {
    const meta = await sock.groupMetadata(chatJid);
    const subject = meta?.subject || chatJid;
    groupNameCache.set(chatJid, { name: subject, expiresAt: Date.now() + 15 * 60 * 1000 });
    return subject;
  } catch {
    return chatJid;
  }
}

async function postToBot(path, body) {
  const resp = await fetch(`${BOT_API_URL}${path}`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Bridge-Secret": BRIDGE_SECRET,
    },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(120_000),
  });
  if (!resp.ok) {
    const errText = await resp.text().catch(() => "");
    throw new Error(`Bot API HTTP ${resp.status}: ${errText.slice(0, 200)}`);
  }
  return resp.json();
}

async function waitForBotReady() {
  for (let i = 0; i < 30; i += 1) {
    try {
      const resp = await fetch(`${BOT_API_URL}/internal/health`, {
        signal: AbortSignal.timeout(3000),
      });
      if (resp.ok) {
        console.log("[wa-bridge] Terhubung ke Yume Python API di", BOT_API_URL);
        return;
      }
    } catch {
      // retry until bot boots
    }
    await new Promise((r) => setTimeout(r, 2000));
  }
  console.warn("[wa-bridge] Yume Python API belum merespons, lanjut inisialisasi socket WA...");
}

async function extractAttachment(sock, waMsg) {
  const content = unwrapMessage(waMsg.message);
  if (!content) return null;

  const docMsg = content.documentMessage;
  const imgMsg = content.imageMessage;
  if (!docMsg && !imgMsg) return null;

  const rawLen = Number(docMsg?.fileLength ?? imgMsg?.fileLength ?? 0);
  if (rawLen > MAX_MEDIA_BYTES) {
    console.warn(`[wa-bridge] Lampiran dilewati karena terlalu besar (${rawLen} bytes)`);
    return null;
  }

  try {
    // Pass normalized unwrapped message copy so downloadMediaMessage handles documentWithCaptionMessage reliably
    const normalizedMsg = { ...waMsg, message: content };
    const buffer = await downloadMediaMessage(
      normalizedMsg,
      "buffer",
      {},
      { logger, reuploadRequest: sock.updateMediaMessage }
    );
    if (!buffer || buffer.length === 0 || buffer.length > MAX_MEDIA_BYTES) {
      return null;
    }

    if (docMsg) {
      return {
        filename: docMsg.fileName || docMsg.title || "dokumen.bin",
        mime_type: docMsg.mimetype || "application/octet-stream",
        data_b64: buffer.toString("base64"),
      };
    }

    const mime = imgMsg.mimetype || "image/jpeg";
    const ext = mime.includes("png") ? "png" : mime.includes("webp") ? "webp" : "jpg";
    return {
      filename: `foto_wa.${ext}`,
      mime_type: mime,
      data_b64: buffer.toString("base64"),
    };
  } catch (err) {
    console.warn("[wa-bridge] Gagal mengunduh lampiran WA:", err?.message || err);
    return null;
  }
}

async function startSocket() {
  const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
  const { version } = await fetchLatestBaileysVersion();

  const sock = makeWASocket({
    version,
    auth: state,
    logger,
    syncFullHistory: false,
    markOnlineOnConnect: false,
    browser: ["Yume Server", "Chrome", "1.0.0"],
  });

  sock.ev.on("creds.update", saveCreds);

  sock.ev.on("connection.update", async (update) => {
    const { connection, lastDisconnect, qr } = update;

    if (qr) {
      if (WA_PHONE_NUMBER && !pairingRequested) {
        pairingRequested = true;
        try {
          const code = await sock.requestPairingCode(WA_PHONE_NUMBER);
          console.log("==================================================");
          console.log(`[wa-bridge] PAIRING CODE WHATSAPP (${WA_PHONE_NUMBER}): ${code}`);
          console.log("Buka WhatsApp di HP -> Perangkat Tertaut -> Tautkan dengan Nomor Telepon");
          console.log("==================================================");
        } catch (err) {
          pairingRequested = false;
          console.error("[wa-bridge] Gagal meminta pairing code, menampilkan QR:", err?.message || err);
          qrcode.generate(qr, { small: true });
        }
      } else if (!WA_PHONE_NUMBER) {
        console.log("\n[wa-bridge] Scan QR ini lewat WhatsApp -> Perangkat Tertaut (Linked Devices):");
        qrcode.generate(qr, { small: true });
      }
    }

    if (connection === "open") {
      reconnectDelayMs = 3000;
      pairingRequested = false;
      console.log(`[wa-bridge] WhatsApp terhubung 24/7 sebagai ${sock.user?.id || "bot"}!`);
    } else if (connection === "close") {
      const statusCode = lastDisconnect?.error?.output?.statusCode;
      const loggedOut = statusCode === DisconnectReason.loggedOut;
      console.warn(`[wa-bridge] Koneksi WA terputus (code=${statusCode}, loggedOut=${loggedOut})`);

      if (loggedOut) {
        console.error(
          "[wa-bridge] Sesi WhatsApp telah logout. Jalankan `docker volume rm proactive-discord-bot_wa-auth` lalu `docker compose up -d wa-bridge` untuk scan ulang."
        );
        return;
      }

      const waitMs = reconnectDelayMs;
      reconnectDelayMs = Math.min(30_000, reconnectDelayMs * 2);
      console.log(`[wa-bridge] Menyambungkan ulang WhatsApp dalam ${Math.round(waitMs / 1000)} detik...`);
      setTimeout(() => {
        startSocket().catch((err) => console.error("[wa-bridge] Reconnect error:", err));
      }, waitMs);
    }
  });

  sock.ev.on("messaging-history.set", async ({ messages }) => {
    if (!Array.isArray(messages) || messages.length === 0) return;
    const batch = [];
    for (const m of messages.slice(-300)) {
      const chatJid = m?.key?.remoteJid || "";
      if (!chatJid || chatJid === "status@broadcast" || chatJid.endsWith("@newsletter")) continue;
      const text = extractTextFromMessage(m.message).trim();
      if (!text) continue;
      const rawTs = Number(m.messageTimestamp || 0);
      batch.push({
        chat_jid: chatJid,
        chat_name: chatJid,
        sender_jid: m.key?.participant || chatJid,
        sender_name: m.pushName || normalizeJidUser(m.key?.participant || chatJid) || "User",
        message_id: m.key?.id || "",
        from_me: Boolean(m.key?.fromMe),
        text,
        timestamp: rawTs > 0 ? rawTs : undefined,
      });
    }
    if (batch.length > 0) {
      try {
        await postToBot("/internal/wa/history-sync", { messages: batch });
      } catch (err) {
        console.warn("[wa-bridge] History sync gagal dikirim ke bot:", err?.message || err);
      }
    }
  });

  sock.ev.on("messages.upsert", async ({ messages, type }) => {
    if (type !== "notify" || !Array.isArray(messages)) return;

    const myUsers = new Set(
      [normalizeJidUser(sock.user?.id), normalizeJidUser(sock.user?.lid)].filter(Boolean)
    );

    for (const waMsg of messages) {
      try {
        if (!waMsg?.message) continue;
        const chatJid = waMsg.key?.remoteJid || "";
        if (!chatJid || chatJid === "status@broadcast" || chatJid.endsWith("@newsletter")) continue;

        // Handle message delete/revoke so deleted links & files are purged from SQLite/bucket
        const protoMsg = waMsg.message?.protocolMessage;
        if (protoMsg && Number(protoMsg.type) === 0 && protoMsg.key?.id) {
          await postToBot("/internal/wa/revoke", {
            chat_jid: chatJid,
            message_id: protoMsg.key.id,
          }).catch(() => {});
          continue;
        }

        if (waMsg.key?.fromMe) continue;

        const isGroup = chatJid.endsWith("@g.us");
        const senderJid = waMsg.key?.participant || chatJid;
        const senderName = waMsg.pushName || normalizeJidUser(senderJid) || "User";
        const text = extractTextFromMessage(waMsg.message).trim();
        const attachment = await extractAttachment(sock, waMsg);

        if (!text && !attachment) continue;

        const ctx = getContextInfo(waMsg.message);
        const quotedText = ctx?.quotedMessage ? extractTextFromMessage(ctx.quotedMessage).trim() : "";
        const quotedParticipant = normalizeJidUser(ctx?.participant);
        const isReplyToBot = Boolean(quotedParticipant && myUsers.has(quotedParticipant));

        const mentionedList = Array.isArray(ctx?.mentionedJid) ? ctx.mentionedJid : [];
        const isMentioned = mentionedList.some((j) => myUsers.has(normalizeJidUser(j)));

        const chatName = isGroup ? await getGroupName(sock, chatJid) : senderName;

        const result = await postToBot("/internal/wa/message", {
          chat_jid: chatJid,
          chat_name: chatName,
          is_group: isGroup,
          sender_jid: senderJid,
          sender_name: senderName,
          message_id: waMsg.key?.id || "",
          text,
          quoted_text: quotedText,
          is_mentioned: isMentioned,
          is_reply_to_bot: isReplyToBot,
          attachment,
        });

        if (!result?.should_reply) continue;

        await sock.sendPresenceUpdate("composing", chatJid).catch(() => {});
        const quoteOpts = isGroup ? { quoted: waMsg } : {};
        const attachments = Array.isArray(result.attachments) ? result.attachments : [];
        const replyText = result.text ? String(result.text).trim() : "";

        // Single-bubble optimization: if there is exactly 1 file/image and a short reply, combine into 1 caption
        if (attachments.length === 1 && replyText && replyText.length <= 700 && attachments[0]?.data_b64) {
          const outAtt = attachments[0];
          const buf = Buffer.from(outAtt.data_b64, "base64");
          if (outAtt.is_image) {
            await sock.sendMessage(chatJid, { image: buf, caption: replyText }, quoteOpts);
          } else {
            await sock.sendMessage(
              chatJid,
              {
                document: buf,
                mimetype: outAtt.mime_type || "application/octet-stream",
                fileName: outAtt.filename || "dokumen",
                caption: replyText,
              },
              quoteOpts
            );
          }
        } else {
          if (replyText) {
            await sock.sendMessage(chatJid, { text: replyText }, quoteOpts);
          }

          for (const outAtt of attachments) {
            if (!outAtt?.data_b64) continue;
            const buf = Buffer.from(outAtt.data_b64, "base64");
            if (outAtt.is_image) {
              await sock.sendMessage(
                chatJid,
                { image: buf, caption: outAtt.caption || "" },
                quoteOpts
              );
            } else {
              await sock.sendMessage(
                chatJid,
                {
                  document: buf,
                  mimetype: outAtt.mime_type || "application/octet-stream",
                  fileName: outAtt.filename || "dokumen",
                  caption: outAtt.caption || "",
                },
                quoteOpts
              );
            }
          }
        }
        await sock.sendPresenceUpdate("paused", chatJid).catch(() => {});
      } catch (err) {
        console.error("[wa-bridge] Error memproses pesan WA:", err?.message || err);
      }
    }
  });
}

if (!WA_ENABLED) {
  console.log("[wa-bridge] WA_ENABLED=false — bridge WhatsApp dalam mode standby (nonaktif).");
  setInterval(() => {}, 3600_000);
} else {
  await waitForBotReady();
  await startSocket();
}
