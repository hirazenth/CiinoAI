/* app.js — renders site/status.json into the page. No dependencies. */
(() => {
  "use strict";

  const POLL_MS = 10000; // the bot rewrites status.json every 10 s
  const STALE_MS = 45000; // older than this and we stop trusting "online"

  const $ = (id) => document.getElementById(id);
  const state = { data: null, fetchedAt: 0, online: null, fingerprint: "" };

  // ── helpers ────────────────────────────────────────────────────────────
  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }
  function setText(node, text) {
    if (node && node.textContent !== text) node.textContent = text;
  }
  function clear(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }
  /** Everything except the two fields that change on every write. */
  function fingerprint(data) {
    if (!data) return "";
    const { updated_at, uptime_seconds, ...rest } = data;
    return JSON.stringify(rest);
  }
  function cap(text) {
    const value = String(text || "");
    return value.charAt(0).toUpperCase() + value.slice(1);
  }
  function fmtDuration(totalSeconds) {
    let seconds = Math.max(0, Math.round(Number(totalSeconds) || 0));
    const days = Math.floor(seconds / 86400);
    seconds -= days * 86400;
    const hours = Math.floor(seconds / 3600);
    seconds -= hours * 3600;
    const minutes = Math.floor(seconds / 60);
    seconds -= minutes * 60;
    const parts = [];
    if (days) parts.push(`${days}d`);
    if (hours) parts.push(`${hours}h`);
    if (minutes) parts.push(`${minutes}m`);
    if (!parts.length || (!days && seconds && parts.length < 2)) parts.push(`${seconds}s`);
    return parts.slice(0, 2).join(" ");
  }
  function ago(seconds) {
    const value = Math.max(0, Math.round(seconds));
    if (value < 60) return `${value}s ago`;
    if (value < 3600) return `${Math.round(value / 60)}m ago`;
    return `${Math.round(value / 3600)}h ago`;
  }
  function prettyVoice(id) {
    const raw = String(id || "").replace(/^en-[A-Z]+-/, "").replace(/Neural$/, "");
    if (!raw) return "—";
    const parts = raw.replace(/([a-z])([A-Z])/g, "$1 $2").split(" ");
    return parts[0] + (parts[1] ? ` · ${parts.slice(1).join(" ").toLowerCase()}` : "");
  }
  function clockOf(epoch) {
    if (!epoch) return "";
    const date = new Date(epoch * 1000);
    return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }

  /** How old is the bot's own snapshot? (epoch seconds → seconds) */
  function ageSeconds(data) {
    const at = Number(data && data.updated_at) || 0;
    return at ? Math.max(0, Date.now() / 1000 - at) : Infinity;
  }

  /** "online" only if the bot said so AND wrote that file a moment ago. */
  function isOnline(data) {
    return Boolean(data && data.online) && ageSeconds(data) * 1000 < STALE_MS;
  }

  // ── render ─────────────────────────────────────────────────────────────
  function render(data, fetchedAt) {
    const online = isOnline(data);
    const age = ageSeconds(data);
    const bot = data.bot || {};
    const stats = data.stats || {};
    const presence = data.presence || {};
    const isPublic = data.public === true;
    state.online = online;
    state.public = isPublic;

    // hero pills
    const pill = $("statusPill");
    const statusText = $("statusText");
    if (pill) pill.dataset.online = online ? "true" : "false";
    setText(
      statusText,
      isPublic
        ? `public snapshot · taken ${ago(age)}`
        : online
          ? `online · up ${fmtDuration((data.uptime_seconds || 0) + age)}`
          : data.updated_at
            ? `offline · last seen ${ago(age)}`
            : "offline",
    );
    setText(
      $("presencePill"),
      presence.status
        ? `${presence.label || "listening to my master"} · ${presence.status}`
        : presence.label || "listening to my master",
    );
    setText($("voicePill"), `voice: ${prettyVoice(bot.voice)} · ${bot.pronouns || "she/her"}`);
    if (isPublic) setText($("nowLead"), "a snapshot from the last time she was running");

    // stat tiles
    const grid = $("statGrid");
    if (grid) {
      clear(grid);
      const uptime = (data.uptime_seconds || 0) + (online ? age : 0);
      const tiles = [
        {
          label: isPublic ? "snapshot" : "state",
          value: isPublic ? clockOf(data.updated_at) || "—" : online ? "online" : "offline",
          note: isPublic
            ? `taken ${ago(age)} · static copy`
            : online
              ? `up ${fmtDuration(uptime)}`
              : "not running",
          tone: online ? "stat--on" : "stat--off",
        },
        {
          label: "voice",
          value: prettyVoice(bot.voice),
          note: `${cap(bot.gender || "female")} · ${bot.pronouns || "she/her"}`,
          tone: "stat--accent",
        },
        {
          label: "memory",
          value: `${stats.channels || 0}`,
          note: `chats · ${stats.person_notes || 0} person notes`,
        },
        {
          label: "notes",
          value: `${stats.facts || 0}`,
          note: `facts · ${stats.profiles || 0} profiles`,
        },
        {
          label: "reminders",
          value: `${stats.reminders || 0}`,
          note: !isPublic && data.reminders && data.reminders.length
            ? `next in ${fmtDuration(data.reminders[0].in_seconds)}`
            : stats.reminders
              ? "waiting — not shown publicly"
              : "nothing waiting",
        },
        {
          label: "chess",
          value: `${(data.chess || []).length}`,
          note: (data.chess || []).length ? "boards in play" : "no game",
        },
      ];
      const frag = document.createDocumentFragment();
      tiles.forEach((tile, index) => {
        const node = el("div", `stat ${tile.tone || ""}`.trim());
        node.append(el("div", "stat-label", tile.label));
        node.append(el("div", "stat-value", tile.value));
        node.append(el("div", "stat-note", tile.note));
        node.dataset.index = String(index);
        frag.append(node);
      });
      grid.append(frag);
    }

    // live feed — private: the public page never carries message text
    const feed = $("feedList");
    if (feed) {
      const card = feed.closest("article") || feed.parentElement;
      if (isPublic) {
        if (card) card.hidden = true;
      } else if (card) {
        card.hidden = false;
      }
      if (!isPublic) {
      clear(feed);
      const frag = document.createDocumentFragment();
      const events = data.events || [];
      if (!events.length) {
        frag.append(el("li", "empty", "no conversations yet"));
      } else {
        events.forEach((item) => {
          const row = el("li");
          const said = el("p", "said");
          said.append(el("span", "who", item.who));
          said.append(document.createTextNode(item.said || ""));
          row.append(said);
          row.append(el("p", "reply", item.reply || "…"));
          if (item.at) row.append(el("time", "", clockOf(item.at)));
          frag.append(row);
        });
      }
      feed.append(frag);
      }
    }

    // personalities
    const personas = $("personaList");
    if (personas) {
      clear(personas);
      const frag = document.createDocumentFragment();
      const rows = data.personalities || [];
      if (!rows.length) {
        frag.append(el("li", "empty", "normal self — no personality set"));
      } else {
        rows.forEach((row) => {
          const item = el("li");
          const lead = el("span", "lead");
          lead.append(el("b", "", cap(row.name)));
          if (row.extreme) lead.append(el("span", "chip chip--extreme", "extreme"));
          if (row.character) lead.append(el("span", "chip", `voice · ${row.character}`));
          item.append(lead);
          const who = row.personal ? row.for || "one person" : "everyone";
          const meta = isPublic
            ? row.personal ? "for one person" : "for everyone"
            : `${who} · ${row.channel}`;
          item.append(el("span", "meta", meta));
          frag.append(item);
        });
      }
      personas.append(frag);
    }

    // chess
    const chess = $("chessList");
    if (chess) {
      clear(chess);
      const frag = document.createDocumentFragment();
      const games = data.chess || [];
      if (!games.length) {
        frag.append(el("li", "empty", "no game in progress"));
      } else {
        games.forEach((game) => {
          const item = el("li");
          const where = game.where ? ` · ${game.where}` : "";
          item.append(el("span", "lead", `${game.moves} moves${where}`));
          const side = game.bot_side ? `bot plays ${game.bot_side} · ` : "";
          item.append(el("span", "meta", `${side}elo ${game.elo}`));
          frag.append(item);
        });
      }
      chess.append(frag);
    }

    // reminders
    const reminders = $("reminderList");
    if (reminders) {
      clear(reminders);
      const frag = document.createDocumentFragment();
      const rows = data.reminders || [];
      if (!rows.length) {
        frag.append(el("li", "empty", "nothing scheduled"));
      } else {
        rows.forEach((row) => {
          const item = el("li");
          item.append(el("span", "lead", row.text));
          item.append(el("span", "meta", `in ${fmtDuration(row.in_seconds)} · ${row.where}`));
          frag.append(item);
        });
      }
      reminders.append(frag);
    }

    // people / tiers — the public page only ever sees the counts
    const people = $("peopleList");
    if (people) {
      clear(people);
      const frag = document.createDocumentFragment();
      const rows = isPublic ? [] : data.people || [];
      if (isPublic) {
        const tiers = data.tiers || {};
        const order = ["master", "mommy", "admin", "guest"];
        const shown = order.filter((tier) => Number(tiers[tier]) > 0);
        if (!shown.length) {
          frag.append(el("li", "empty", "no one yet"));
        } else {
          shown.forEach((tier) => {
            const item = el("li");
            item.append(el("span", "lead", `${tiers[tier]} ${tier}${tiers[tier] > 1 ? "s" : ""}`));
            item.append(el("span", `chip tier--${tier}`, tier));
            frag.append(item);
          });
        }
      } else if (!rows.length) {
        frag.append(el("li", "empty", "allowlist is empty"));
      } else {
        rows.forEach((person) => {
          const item = el("li");
          item.append(el("span", "lead", person.name));
          item.append(el("span", `chip tier--${person.tier}`, person.tier));
          frag.append(item);
        });
      }
      people.append(frag);
    }

    // footer
    setText($("footerName"), bot.name || "ciino");
    setText($("footerModel"), bot.model || "—");
  }

  function renderStamp() {
    const stamp = $("updatedAt");
    if (!stamp) return;
    if (!state.data) {
      setText(stamp, "waiting for a heartbeat…");
      return;
    }
    setText(stamp, `updated ${ago(ageSeconds(state.data))}`);
  }

  /** Once a second: tick the clock, never rebuild the DOM. */
  function tick() {
    renderStamp();
    if (!state.data) return;
    const online = isOnline(state.data);
    if (online !== state.online) {
      // the snapshot went stale (or fresh) — that changes the whole "now" card
      render(state.data, state.fetchedAt);
      return;
    }
    if (!online) return;
    const uptime = (state.data.uptime_seconds || 0) + ageSeconds(state.data);
    setText(
      $("statusText"),
      state.public
        ? `public snapshot · taken ${ago(ageSeconds(state.data))}`
        : `online · up ${fmtDuration(uptime)}`,
    );
  }

  function goOffline() {
    const pill = $("statusPill");
    if (pill) pill.dataset.online = "false";
    if (!state.data) {
      setText($("statusText"), "offline");
      return;
    }
    // a static snapshot cannot go "offline" — it just gets older; only a live
    // page that stopped answering should say so
    if (state.public) {
      renderStamp();
      setText($("statusText"), `public snapshot · taken ${ago(ageSeconds(state.data))}`);
      return;
    }
    setText($("statusText"), "offline · last seen a moment ago");
    render({ ...state.data, online: false }, Date.now());
  }

  // ── polling ────────────────────────────────────────────────────────────
  async function refresh() {
    if (document.hidden) return; // no timers burning battery in the background
    try {
      const response = await fetch(`status.json?t=${Date.now()}`, { cache: "no-store" });
      if (!response.ok) throw new Error(`status ${response.status}`);
      const data = await response.json();
      state.data = data;
      state.fetchedAt = Date.now();
      const mark = fingerprint(data);
      if (mark !== state.fingerprint) {
        state.fingerprint = mark;
        render(data, state.fetchedAt);
      } else {
        renderStamp();
      }
    } catch (error) {
      goOffline();
    }
    renderStamp();
  }

  document.addEventListener("DOMContentLoaded", () => {
    refresh();
    setInterval(refresh, POLL_MS);
    setInterval(tick, 1000);
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refresh();
  });
})();
