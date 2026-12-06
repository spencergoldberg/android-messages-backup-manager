(() => {
  "use strict";

  const AVATAR_COLORS = [
    "#1a73e8", "#0d9488", "#d97706", "#7c3aed",
    "#db2777", "#059669", "#ea580c", "#2563eb",
  ];

  const CAT_LABELS = {
    "1_People_and_Pets": "People & Pets",
    "2_Other_Photos": "Other Photos",
    "3_Screenshots_and_Documents": "Screenshots",
    "4_GIFs_Stickers_and_Memes": "GIFs & Stickers",
    "5_Videos": "Videos",
    "6_Audio": "Audio",
    "7_PDFs": "PDFs",
  };

  const state = {
    overview: null,
    conversations: [],
    ownerName: "Me",
    timezoneLabel: "Local",
    totalMessages: 0,
    hasMediaFiles: true,
    hasCategories: true,
    activeTab: "chats",
    inboxFilter: "all",
    activeConvId: null,
    tPage: 1,
    tPages: 1,
    tMedia: "all",
    tAroundId: null,
    gPage: 1,
    gPages: 1,
    gMedia: "all",
    mPage: 1,
    mPages: 1,
    mCat: "all",
    covLoaded: false,
    lbItems: [],
    lbIdx: -1,
  };

  const $ = (id) => document.getElementById(id);

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatBytes(b) {
    if (!b || b < 1024) return `${b || 0} B`;
    if (b < 1048576) return `${(b / 1024).toFixed(1)} KB`;
    return `${(b / 1048576).toFixed(2)} MB`;
  }

  function initials(name) {
    const parts = (name || "?").replace(/[^a-zA-Z0-9 ]/g, " ").trim().split(/\s+/).filter(Boolean);
    if (!parts.length) return "?";
    if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
    return (parts[0][0] + parts[1][0]).toUpperCase();
  }

  function avatarColor(id) {
    return AVATAR_COLORS[Math.abs(id || 0) % AVATAR_COLORS.length];
  }

  function formatShortDate(ts) {
    if (!ts || ts.startsWith("0000")) return "";
    const [y, m, d] = ts.slice(0, 10).split("-").map(Number);
    if (!y || !m || !d) return ts.slice(0, 10);
    const dt = new Date(y, m - 1, d);
    return dt.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
  }

  function formatDayPill(dateOnly) {
    if (!dateOnly || dateOnly === "0000-00-00") return "Unknown Date";
    const [y, m, d] = dateOnly.split("-").map(Number);
    if (!y || !m || !d) return dateOnly;
    const dt = new Date(y, m - 1, d);
    return dt.toLocaleDateString(undefined, {
      weekday: "short",
      month: "short",
      day: "numeric",
      year: "numeric",
    });
  }

  function formatTimeOnly(tsLocal) {
    if (!tsLocal || tsLocal.length < 16) return tsLocal || "";
    const hh = Number(tsLocal.slice(11, 13));
    const mm = tsLocal.slice(14, 16);
    const ampm = hh >= 12 ? "PM" : "AM";
    const h12 = hh % 12 || 12;
    return `${h12}:${mm} ${ampm}`;
  }

  function debounce(fn, ms = 240) {
    let timer;
    return (...args) => {
      clearTimeout(timer);
      timer = setTimeout(() => fn(...args), ms);
    };
  }

  async function apiGet(url) {
    const res = await fetch(url);
    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      try {
        const j = await res.json();
        if (j.error) msg = j.error;
      } catch (_) {}
      throw new Error(msg);
    }
    return res.json();
  }

  function mediaPreviewUrl(filename) {
    return `/media/${encodeURIComponent(filename)}?preview=1`;
  }
  function mediaRawUrl(filename, download = false) {
    return `/media/${encodeURIComponent(filename)}${download ? "?download=1" : ""}`;
  }

  function switchTab(tab) {
    state.activeTab = tab;
    document.querySelectorAll(".nav-item").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tab);
    });
    document.querySelectorAll(".tab-screen").forEach((s) => {
      s.classList.toggle("active", s.id === `screen-${tab}`);
    });
    if (tab === "photos" && !$("m-grid").dataset.loaded) loadGallery(1);
    if (tab === "coverage" && !state.covLoaded) loadCoverage();
    if (tab === "search" && !$("g-results").dataset.loaded) runSearch(1);
  }

  function renderInbox() {
    const q = $("inbox-search").value.trim().toLowerCase();
    let list = state.conversations.slice();
    if (state.inboxFilter === "direct") list = list.filter((c) => !c.is_group);
    if (state.inboxFilter === "group") list = list.filter((c) => c.is_group);
    if (state.inboxFilter === "pdfs") list = list.filter((c) => (c.media_breakdown?.pdf || 0) > 0);
    if (q) {
      list = list.filter(
        (c) =>
          c.title.toLowerCase().includes(q) ||
          (c.subtitle || "").toLowerCase().includes(q)
      );
    }

    const container = $("inbox-list");
    if (!list.length) {
      container.innerHTML = `<div class="empty-box">No conversations match "${esc(q)}".<br><button class="pill-btn primary" style="margin-top:10px;" id="btn-jump-global-q">Search inside all ${state.totalMessages.toLocaleString()} messages &rarr;</button></div>`;
      const btn = $("btn-jump-global-q");
      if (btn) {
        btn.onclick = () => {
          $("g-q").value = $("inbox-search").value.trim();
          switchTab("search");
          runSearch(1);
        };
      }
      return;
    }

    container.innerHTML = list
      .map((c) => {
        const active = c.id === state.activeConvId ? " active" : "";
        const av = c.is_group ? "GRP" : initials(c.title);
        return `
          <button class="inbox-row${active}" data-cid="${c.id}">
            <div class="avatar" style="background:${avatarColor(c.id)};">${esc(av)}</div>
            <div class="inbox-info">
              <div class="inbox-top">
                <span class="inbox-name">${esc(c.title)}</span>
                <span class="inbox-date">${esc(formatShortDate(c.last_date_local))}</span>
              </div>
              <div class="inbox-preview">${esc(c.last_preview || c.subtitle)}</div>
              <div class="inbox-counts">${c.msg_count.toLocaleString()} msgs &middot; ${c.media_count.toLocaleString()} media &middot; ${(c.first_date_local || "").slice(0, 4)}–${(c.last_date_local || "").slice(0, 4)}</div>
            </div>
          </button>
        `;
      })
      .join("");

    container.querySelectorAll(".inbox-row").forEach((btn) => {
      btn.addEventListener("click", () => {
        openConversation(Number(btn.dataset.cid), { openThreadPane: true });
      });
    });
  }

  async function openConversation(convId, opts = {}) {
    state.activeConvId = convId;
    state.tAroundId = opts.aroundId || null;
    if (opts.switchToChats) switchTab("chats");
    if (opts.openThreadPane !== false) {
      $("chats-shell").classList.add("in-thread");
    }
    renderInbox();

    const conv = state.conversations.find((c) => c.id === convId);
    if (conv) {
      $("thread-avatar").textContent = conv.is_group ? "GRP" : initials(conv.title);
      $("thread-avatar").style.background = avatarColor(conv.id);
      $("thread-title").textContent = conv.title;
      $("thread-sub").textContent = `${conv.msg_count.toLocaleString()} msgs · ${conv.media_count.toLocaleString()} media · ${(conv.first_date_local || "").slice(0, 4)}–${(conv.last_date_local || "").slice(0, 4)}`;
    }

    if (opts.resetFilters) {
      $("t-search").value = "";
      $("t-from").value = "";
      $("t-to").value = "";
      $("t-month").value = "";
      state.tMedia = "all";
      setActiveChip("t-media-chips", "all", "tmedia");
    }
    if (opts.dateFrom !== undefined) $("t-from").value = opts.dateFrom;
    if (opts.dateTo !== undefined) $("t-to").value = opts.dateTo;

    try {
      const tl = await apiGet(`/api/conversations/${convId}/timeline`);
      $("t-month").innerHTML =
        `<option value="">All months / Jump to…</option>` +
        tl.months
          .map(
            (m) =>
              `<option value="${esc(m.year_month)}">${esc(m.year_month)} (${m.msg_count.toLocaleString()} msgs${
                m.media_msgs ? `, ${m.media_msgs} media` : ""
              })</option>`
          )
          .join("");
    } catch (_) {}

    await loadThreadMessages(opts.page || 1);
  }

  async function loadThreadMessages(page = 1) {
    if (!state.activeConvId) return;
    state.tPage = page;
    $("t-page-info").textContent = "Loading…";

    const params = new URLSearchParams();
    if (state.tAroundId) {
      params.set("around_id", String(state.tAroundId));
    } else {
      params.set("page", String(page));
      params.set("limit", "80");
      params.set("order", $("t-order").value);
      params.set("media_type", state.tMedia);
      if ($("t-search").value.trim()) params.set("q", $("t-search").value.trim());
      if ($("t-from").value) params.set("date_from", $("t-from").value);
      if ($("t-to").value) params.set("date_to", $("t-to").value);
      if ($("t-month").value) params.set("year_month", $("t-month").value);
    }

    try {
      const data = await apiGet(`/api/conversations/${state.activeConvId}/messages?${params}`);
      const isAround = data.mode === "around";
      state.tPage = data.page || 1;
      state.tPages = data.pages || 1;

      $("context-banner").style.display = isAround ? "flex" : "none";
      $("t-prev").disabled = isAround || state.tPage <= 1;
      $("t-next").disabled = isAround || state.tPage >= state.tPages;
      $("t-page-info").textContent = isAround
        ? `Context (${data.messages.length} msgs)`
        : `Page ${state.tPage} / ${state.tPages} (${data.total.toLocaleString()} msgs)`;

      renderThreadMessages(data.messages, data.conversation, data.highlight_id, data.order);
    } catch (err) {
      $("thread-messages").innerHTML = `<div class="empty-box">Error: ${esc(err.message)}</div>`;
    }
  }

  function renderThreadMessages(messages, conv, highlightId, order) {
    const el = $("thread-messages");
    if (!messages.length) {
      el.innerHTML = `<div class="empty-box">No messages match these filters.</div>`;
      return;
    }

    const lbPool = [];
    let currentDay = null;
    const html = [];

    for (const m of messages) {
      const day = m.date_local || m.date_only;
      if (day !== currentDay) {
        currentDay = day;
        html.push(`<div class="day-pill"><span>${esc(formatDayPill(day))}</span></div>`);
      }

      const cls = m.direction === "sent" ? "sent" : m.direction === "received" ? "received" : "other";
      const hl = highlightId && m.id === highlightId ? " highlighted" : "";
      const showSender = conv.is_group && cls !== "sent";
      const hasText = Boolean((m.body && m.body.trim()) || (m.subject && m.subject.trim()));
      const mediaOnly = !hasText && m.attachments && m.attachments.length > 0;

      let attHtml = "";
      if (m.attachments && m.attachments.length) {
        const items = m.attachments.map((a) => {
          const lbIdx = lbPool.length;
          lbPool.push({ ...a, message_body: m.body, conversation_title: conv.title });
          const label = esc(a.original_name || a.filename);
          const sz = formatBytes(a.size_bytes);

          if (!state.hasMediaFiles) {
            return `<button class="att-card" data-lb="${lbIdx}">&#128206; ${esc(CAT_LABELS[a.category] || a.ct_type.toUpperCase())}: ${label} (${sz}) — Complete Archive</button>`;
          }
          if (a.ct_type === "image") {
            return `<button class="att-photo-btn" data-lb="${lbIdx}"><img src="${mediaPreviewUrl(a.filename)}" alt="${label}" loading="lazy"></button>`;
          }
          if (a.ct_type === "video") {
            return `<div class="att-video"><video controls preload="metadata" src="${mediaRawUrl(a.filename)}"></video></div>`;
          }
          if (a.ct_type === "audio") {
            return `<div class="att-audio"><audio controls preload="none" src="${mediaRawUrl(a.filename)}"></audio></div>`;
          }
          return `<button class="att-card" data-lb="${lbIdx}">&#128196; ${label} (${sz})</button>`;
        });
        attHtml = `<div class="att-stack">${items.join("")}</div>`;
      }

      html.push(`
        <div class="msg-row ${cls}${hl}" id="msg-${m.id}">
          ${showSender ? `<div class="msg-sender">${esc(m.sender)}</div>` : ""}
          <div class="bubble${mediaOnly ? " media-only" : ""}">
            ${m.subject ? `<div class="msg-subject">Subject: ${esc(m.subject)}</div>` : ""}
            ${m.body ? `<div class="msg-body">${esc(m.body)}</div>` : ""}
            ${attHtml}
          </div>
          <div class="msg-time">${esc(formatTimeOnly(m.timestamp_local))}${m.kind === "mms" ? " · MMS" : ""}</div>
        </div>
      `);
    }

    el.innerHTML = html.join("");
    el.querySelectorAll("[data-lb]").forEach((btn) => {
      btn.addEventListener("click", () => openLightbox(lbPool, Number(btn.dataset.lb)));
    });

    const scroller = $("thread-scroll");
    if (highlightId) {
      const target = document.getElementById(`msg-${highlightId}`);
      if (target) target.scrollIntoView({ behavior: "smooth", block: "center" });
    } else if (order === "desc" && state.tPage === 1) {
      scroller.scrollTop = scroller.scrollHeight;
    } else {
      scroller.scrollTop = 0;
    }
  }

  async function runSearch(page = 1) {
    state.gPage = page;
    $("g-results").dataset.loaded = "1";
    $("g-page-info").textContent = "Searching…";

    const params = new URLSearchParams();
    params.set("page", String(page));
    params.set("limit", "40");
    params.set("media_type", state.gMedia);
    if ($("g-q").value.trim()) params.set("q", $("g-q").value.trim());
    if ($("g-conv").value) params.set("conversation_id", $("g-conv").value);
    if ($("g-from").value) params.set("date_from", $("g-from").value);
    if ($("g-to").value) params.set("date_to", $("g-to").value);

    try {
      const data = await apiGet(`/api/search?${params}`);
      state.gPage = data.page || 1;
      state.gPages = data.pages || 1;
      $("g-prev").disabled = state.gPage <= 1;
      $("g-next").disabled = state.gPage >= state.gPages;
      $("g-page-info").textContent = `${data.total.toLocaleString()} hits · Page ${state.gPage}/${state.gPages}`;

      const hasQ = Boolean($("g-q").value.trim());
      const lbPool = [];
      if (!data.results.length) {
        $("g-results").innerHTML = `<div class="empty-box">No matching messages found.</div>`;
        return;
      }

      $("g-results").innerHTML = data.results
        .map((r) => {
          const snip =
            hasQ && r.snippet
              ? esc(r.snippet).replace(/&lt;mark&gt;/g, "<mark>").replace(/&lt;\/mark&gt;/g, "</mark>")
              : esc(r.body || "(media attachment)");
          let thumbs = "";
          if (r.attachments && r.attachments.length) {
            thumbs =
              `<div class="result-thumbs">` +
              r.attachments
                .map((a) => {
                  const idx = lbPool.length;
                  lbPool.push({ ...a, message_body: r.body, conversation_title: r.conversation_title });
                  if (state.hasMediaFiles && a.ct_type === "image") {
                    return `<img src="${mediaPreviewUrl(a.filename)}" data-lb="${idx}" loading="lazy" alt="">`;
                  }
                  return `<button class="pill-btn" data-lb="${idx}">${esc(CAT_LABELS[a.category] || a.ct_type)}: ${esc(a.original_name || a.filename)}</button>`;
                })
                .join("") +
              `</div>`;
          }
          return `
            <div class="result-card">
              <div class="result-top">
                <span class="result-conv">${esc(r.conversation_title)}</span>
                <button class="pill-btn" data-jump-c="${r.conversation_id}" data-jump-m="${r.id}">Open &rarr;</button>
              </div>
              <div class="result-time">${r.direction === "sent" ? esc(state.ownerName) : esc(r.sender)} &middot; ${esc(r.timestamp_local)}</div>
              <div class="result-snippet">${snip}</div>
              ${thumbs}
            </div>
          `;
        })
        .join("");

      $("g-results").querySelectorAll("[data-jump-m]").forEach((b) => {
        b.addEventListener("click", () => {
          openConversation(Number(b.dataset.jumpC), {
            switchToChats: true,
            openThreadPane: true,
            aroundId: Number(b.dataset.jumpM),
          });
        });
      });
      $("g-results").querySelectorAll("[data-lb]").forEach((b) => {
        b.addEventListener("click", () => openLightbox(lbPool, Number(b.dataset.lb)));
      });
      $("g-scroll").scrollTop = 0;
    } catch (err) {
      $("g-results").innerHTML = `<div class="empty-box">Error: ${esc(err.message)}</div>`;
    }
  }

  async function loadGallery(page = 1) {
    state.mPage = page;
    $("m-grid").dataset.loaded = "1";
    $("m-page-info").textContent = "Loading…";

    const params = new URLSearchParams();
    params.set("page", String(page));
    params.set("limit", "48");
    params.set("order", $("m-order").value);
    if (state.hasCategories && state.mCat !== "all") {
      params.set("category", state.mCat);
    }
    if ($("m-conv").value) params.set("conversation_id", $("m-conv").value);
    if ($("m-from").value) params.set("date_from", $("m-from").value);
    if ($("m-to").value) params.set("date_to", $("m-to").value);
    if ($("m-q").value.trim()) params.set("q", $("m-q").value.trim());

    try {
      const data = await apiGet(`/api/media?${params}`);
      state.mPage = data.page || 1;
      state.mPages = data.pages || 1;
      $("m-prev").disabled = state.mPage <= 1;
      $("m-next").disabled = state.mPage >= state.mPages;
      $("m-page-info").textContent = `${data.total.toLocaleString()} items · Page ${state.mPage}/${state.mPages}`;

      if (!data.items.length) {
        $("m-grid").innerHTML = `<div class="empty-box" style="grid-column:1/-1;">No media matches these filters.</div>`;
        return;
      }

      $("m-grid").innerHTML = data.items
        .map((item, idx) => {
          const catTag = CAT_LABELS[item.category] || item.ct_type;
          let inner = "";
          if (state.hasMediaFiles && item.ct_type === "image") {
            inner = `<img src="${mediaPreviewUrl(item.filename)}" loading="lazy" alt="${esc(item.original_name)}">`;
          } else {
            inner = `<div class="gallery-tile-label">${esc(item.ct_type.toUpperCase())}<br>${esc((item.original_name || item.filename).slice(0, 26))}<br>${formatBytes(item.size_bytes)}</div>`;
          }
          return `
            <button class="gallery-tile" data-idx="${idx}" title="${esc(item.conversation_title)} · ${esc(item.timestamp_local)}">
              ${inner}
              <span class="gallery-cat-tag">${esc(catTag)}</span>
              <span class="gallery-badge">${esc((item.exif_date || item.timestamp_local || "").slice(0, 10))}</span>
            </button>
          `;
        })
        .join("");

      $("m-grid").querySelectorAll(".gallery-tile").forEach((tile) => {
        tile.addEventListener("click", () => openLightbox(data.items, Number(tile.dataset.idx)));
      });
      $("m-scroll").scrollTop = 0;
    } catch (err) {
      $("m-grid").innerHTML = `<div class="empty-box" style="grid-column:1/-1;">Error: ${esc(err.message)}</div>`;
    }
  }

  async function loadCoverage() {
    state.covLoaded = true;
    const el = $("cov-body");
    el.innerHTML = `<div class="empty-box">Loading coverage…</div>`;
    try {
      const cov = await apiGet("/api/coverage");
      const cats = state.overview.category_totals || {};
      const catRows = Object.entries(cats)
        .sort(([a], [b]) => a.localeCompare(b))
        .map(([k, v]) => `<tr><td>${esc(CAT_LABELS[k] || k)}</td><td class="num">${v.toLocaleString()}</td></tr>`)
        .join("");

      const yearRows = cov.by_year
        .map((r) => {
          const a = r.attachments || {};
          return `<tr>
            <td><strong>${esc(r.year)}</strong></td>
            <td class="num">${r.msg_count.toLocaleString()}</td>
            <td class="num">${(a.image || 0).toLocaleString()}</td>
            <td class="num">${(a.video || 0).toLocaleString()}</td>
            <td class="num">${(a.pdf || 0).toLocaleString()}</td>
          </tr>`;
        })
        .join("");

      el.innerHTML = `
        ${
          catRows
            ? `<h3 style="margin:0 0 8px;font-size:0.9rem;">Categorized Media (Google Photos Ready)</h3>
               <table class="cov-table" style="margin-bottom:18px;">
                 <thead><tr><th>Category Folder</th><th class="num">Unique Files</th></tr></thead>
                 <tbody>${catRows}</tbody>
               </table>`
            : ""
        }
        <h3 style="margin:0 0 8px;font-size:0.9rem;">Year-by-Year History</h3>
        <table class="cov-table">
          <thead><tr><th>Year</th><th class="num">Messages</th><th class="num">Photos</th><th class="num">Videos</th><th class="num">PDFs</th></tr></thead>
          <tbody>${yearRows}</tbody>
        </table>
      `;
    } catch (err) {
      el.innerHTML = `<div class="empty-box">Error: ${esc(err.message)}</div>`;
    }
  }

  function openLightbox(items, idx) {
    state.lbItems = items;
    state.lbIdx = idx;
    renderLightbox();
    $("lightbox").classList.add("open");
  }

  function closeLightbox() {
    $("lightbox").classList.remove("open");
    $("lb-stage").innerHTML = "";
  }

  function renderLightbox() {
    const item = state.lbItems[state.lbIdx];
    if (!item) return;

    const stage = $("lb-stage");
    const rawUrl = mediaRawUrl(item.filename, false);
    const dlUrl = mediaRawUrl(item.filename, true);

    if (!state.hasMediaFiles) {
      stage.innerHTML = `<div style="color:#fff;text-align:center;padding:24px;">Media files are stored in the Complete Archive.<br><br><code>${esc(item.rel_path || item.filename)}</code></div>`;
    } else if (item.ct_type === "image") {
      stage.innerHTML = `<img src="${mediaPreviewUrl(item.filename)}" alt="${esc(item.original_name)}">`;
    } else if (item.ct_type === "video") {
      stage.innerHTML = `<video controls autoplay src="${rawUrl}"></video>`;
    } else if (item.ct_type === "audio") {
      stage.innerHTML = `<audio controls autoplay src="${rawUrl}" style="width:82%;"></audio>`;
    } else if (item.filename.toLowerCase().endsWith(".pdf")) {
      stage.innerHTML = `<iframe src="${rawUrl}"></iframe>`;
    } else {
      stage.innerHTML = `<div style="color:#fff;text-align:center;"><p>${esc(item.original_name || item.filename)}</p></div>`;
    }

    $("lb-title").textContent = `${CAT_LABELS[item.category] || item.ct_type.toUpperCase()} (${state.lbIdx + 1}/${state.lbItems.length})`;

    const gpsHtml =
      item.has_gps && item.gps_lat != null && item.gps_lon != null
        ? `<div><dt>Location (Original GPS)</dt><dd><a href="https://maps.google.com/?q=${item.gps_lat},${item.gps_lon}" target="_blank" rel="noopener" style="color:var(--primary);">${Number(item.gps_lat).toFixed(5)}, ${Number(item.gps_lon).toFixed(5)} &nearr;</a></dd></div>`
        : "";

    $("lb-meta").innerHTML = `
      <div><dt>Conversation</dt><dd>${esc(item.conversation_title || "")}</dd></div>
      <div><dt>Message Date (${esc(state.timezoneLabel)})</dt><dd style="font-family:var(--font-mono);">${esc(item.timestamp_local || item.timestamp)}</dd></div>
      ${item.exif_date ? `<div><dt>EXIF Photo Date</dt><dd style="font-family:var(--font-mono);">${esc(item.exif_date)}${item.has_original_exif ? " (original)" : " (from message)"}</dd></div>` : ""}
      ${item.camera_model ? `<div><dt>Camera</dt><dd>${esc(item.camera_model)}</dd></div>` : ""}
      ${gpsHtml}
      ${item.detected_labels ? `<div><dt>Detected Tags</dt><dd>${esc(item.detected_labels)}</dd></div>` : ""}
      <div><dt>Folder / File</dt><dd style="font-family:var(--font-mono);font-size:0.74rem;">${esc(item.rel_path || item.filename)} (${formatBytes(item.size_bytes)})</dd></div>
      ${item.message_body ? `<div><dt>Message</dt><dd style="white-space:pre-wrap;">${esc(item.message_body)}</dd></div>` : ""}
    `;

    $("lb-download").href = dlUrl;
    $("lb-download").style.display = state.hasMediaFiles ? "block" : "none";
    $("lb-prev").disabled = state.lbIdx <= 0;
    $("lb-next").disabled = state.lbIdx >= state.lbItems.length - 1;
    $("lb-jump").onclick = () => {
      closeLightbox();
      openConversation(item.conversation_id, {
        switchToChats: true,
        openThreadPane: true,
        aroundId: item.message_id,
      });
    };
  }

  function setActiveChip(containerId, val, dataKey) {
    $(containerId)
      .querySelectorAll(".gm-chip")
      .forEach((c) => c.classList.toggle("active", c.dataset[dataKey] === val));
  }

  function updatePhoneClock() {
    const now = new Date();
    const h = now.getHours() % 12 || 12;
    const m = String(now.getMinutes()).padStart(2, "0");
    $("phone-clock").textContent = `${h}:${m}`;
  }

  function bindEvents() {
    $("btn-layout-phone").addEventListener("click", () => {
      document.body.classList.remove("layout-wide");
      $("btn-layout-phone").classList.add("active");
      $("btn-layout-wide").classList.remove("active");
    });
    $("btn-layout-wide").addEventListener("click", () => {
      document.body.classList.add("layout-wide");
      $("btn-layout-wide").classList.add("active");
      $("btn-layout-phone").classList.remove("active");
    });
    $("btn-theme").addEventListener("click", () => {
      const root = document.documentElement;
      const isDark = root.getAttribute("data-theme") === "dark";
      root.setAttribute("data-theme", isDark ? "light" : "dark");
      $("btn-theme").textContent = isDark ? "Dark Mode" : "Light Mode";
    });

    document.querySelectorAll(".nav-item").forEach((b) => {
      b.addEventListener("click", () => switchTab(b.dataset.tab));
    });

    $("inbox-search").addEventListener("input", renderInbox);
    $("inbox-search").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && $("inbox-search").value.trim()) {
        $("g-q").value = $("inbox-search").value.trim();
        switchTab("search");
        runSearch(1);
      }
    });
    $("inbox-chips").querySelectorAll(".gm-chip").forEach((c) => {
      c.addEventListener("click", () => {
        const mode = c.dataset.inbox;
        if (mode === "people_pets") {
          state.mCat = "1_People_and_Pets";
          setActiveChip("m-cat-chips", "1_People_and_Pets", "cat");
          switchTab("photos");
          loadGallery(1);
          return;
        }
        state.inboxFilter = mode;
        setActiveChip("inbox-chips", mode, "inbox");
        renderInbox();
      });
    });

    $("btn-back-inbox").addEventListener("click", () => {
      $("chats-shell").classList.remove("in-thread");
    });
    $("btn-toggle-drawer").addEventListener("click", () => {
      const open = $("thread-drawer").classList.toggle("open");
      $("btn-toggle-drawer").classList.toggle("active", open);
    });
    $("btn-thread-photos").addEventListener("click", () => {
      if (state.activeConvId) $("m-conv").value = String(state.activeConvId);
      state.mCat = "all";
      setActiveChip("m-cat-chips", "all", "cat");
      switchTab("photos");
      loadGallery(1);
    });

    const reloadThread = debounce(() => {
      state.tAroundId = null;
      loadThreadMessages(1);
    }, 240);
    $("t-search").addEventListener("input", reloadThread);
    $("t-month").addEventListener("change", () => {
      $("t-from").value = "";
      $("t-to").value = "";
      state.tAroundId = null;
      loadThreadMessages(1);
    });
    $("t-from").addEventListener("change", () => {
      $("t-month").value = "";
      state.tAroundId = null;
      loadThreadMessages(1);
    });
    $("t-to").addEventListener("change", () => {
      $("t-month").value = "";
      state.tAroundId = null;
      loadThreadMessages(1);
    });
    $("t-order").addEventListener("change", () => {
      state.tAroundId = null;
      loadThreadMessages(1);
    });
    $("t-media-chips").querySelectorAll(".gm-chip").forEach((c) => {
      c.addEventListener("click", () => {
        state.tMedia = c.dataset.tmedia;
        state.tAroundId = null;
        setActiveChip("t-media-chips", state.tMedia, "tmedia");
        loadThreadMessages(1);
      });
    });
    $("t-reset").addEventListener("click", () => {
      if (state.activeConvId) openConversation(state.activeConvId, { resetFilters: true });
    });
    $("btn-exit-context").addEventListener("click", () => {
      state.tAroundId = null;
      loadThreadMessages(1);
    });
    $("t-prev").addEventListener("click", () => loadThreadMessages(state.tPage - 1));
    $("t-next").addEventListener("click", () => loadThreadMessages(state.tPage + 1));

    const triggerSearch = debounce(() => runSearch(1), 260);
    $("g-q").addEventListener("input", triggerSearch);
    $("g-q").addEventListener("keydown", (e) => {
      if (e.key === "Enter") runSearch(1);
    });
    $("g-go").addEventListener("click", () => runSearch(1));
    $("g-conv").addEventListener("change", () => runSearch(1));
    $("g-from").addEventListener("change", () => runSearch(1));
    $("g-to").addEventListener("change", () => runSearch(1));
    $("g-media-chips").querySelectorAll(".gm-chip").forEach((c) => {
      c.addEventListener("click", () => {
        state.gMedia = c.dataset.gmedia;
        setActiveChip("g-media-chips", state.gMedia, "gmedia");
        runSearch(1);
      });
    });
    $("g-prev").addEventListener("click", () => runSearch(state.gPage - 1));
    $("g-next").addEventListener("click", () => runSearch(state.gPage + 1));

    const triggerGallery = debounce(() => loadGallery(1), 260);
    $("m-q").addEventListener("input", triggerGallery);
    $("m-conv").addEventListener("change", () => loadGallery(1));
    $("m-from").addEventListener("change", () => loadGallery(1));
    $("m-to").addEventListener("change", () => loadGallery(1));
    $("m-order").addEventListener("change", () => loadGallery(1));
    $("m-cat-chips").querySelectorAll(".gm-chip").forEach((c) => {
      c.addEventListener("click", () => {
        state.mCat = c.dataset.cat;
        setActiveChip("m-cat-chips", state.mCat, "cat");
        loadGallery(1);
      });
    });
    $("m-prev").addEventListener("click", () => loadGallery(state.mPage - 1));
    $("m-next").addEventListener("click", () => loadGallery(state.mPage + 1));

    $("lb-close").addEventListener("click", closeLightbox);
    $("lightbox").addEventListener("click", (e) => {
      if (e.target === $("lightbox")) closeLightbox();
    });
    $("lb-prev").addEventListener("click", () => {
      if (state.lbIdx > 0) {
        state.lbIdx -= 1;
        renderLightbox();
      }
    });
    $("lb-next").addEventListener("click", () => {
      if (state.lbIdx < state.lbItems.length - 1) {
        state.lbIdx += 1;
        renderLightbox();
      }
    });
    document.addEventListener("keydown", (e) => {
      if (!$("lightbox").classList.contains("open")) return;
      if (e.key === "Escape") closeLightbox();
      if (e.key === "ArrowLeft" && state.lbIdx > 0) {
        state.lbIdx -= 1;
        renderLightbox();
      }
      if (e.key === "ArrowRight" && state.lbIdx < state.lbItems.length - 1) {
        state.lbIdx += 1;
        renderLightbox();
      }
    });
  }

  async function init() {
    updatePhoneClock();
    setInterval(updatePhoneClock, 30000);
    bindEvents();

    const overview = await apiGet("/api/overview");
    state.overview = overview;
    state.conversations = overview.conversations || [];
    state.ownerName = overview.owner_name || "Me";
    state.timezoneLabel = overview.timezone_label || "Local";
    state.hasMediaFiles = overview.has_media_files !== false;
    state.hasCategories = overview.has_categories !== false;

    const appTitle = overview.title || "Android Messages Archive";
    document.title = appTitle;
    $("stage-brand").textContent = appTitle;

    const totalMsgs = overview.totals.total_messages || 0;
    state.totalMessages = totalMsgs;
    const uniqueMedia =
      (overview.summary && overview.summary.media_unique_saved) ||
      overview.unique_media_count ||
      0;
    $("stage-summary").textContent = `${totalMsgs.toLocaleString()} msgs · ${uniqueMedia.toLocaleString()} media${
      state.hasMediaFiles ? "" : " (Fast Search Mode)"
    }`;

    $("chip-inbox-all").textContent = `All (${state.conversations.length})`;
    $("g-q").placeholder = `Search all ${totalMsgs.toLocaleString()} messages, tags, filenames…`;

    const minY = (overview.totals.min_date || "").slice(0, 4);
    const maxY = (overview.totals.max_date || "").slice(0, 4);
    if (minY && maxY) {
      $("cov-heading").textContent = `Archive Coverage (${minY === maxY ? minY : `${minY}–${maxY}`})`;
    }

    const ppCount = (overview.category_totals && overview.category_totals["1_People_and_Pets"]) || 0;
    if (state.hasCategories && ppCount > 0) {
      state.mCat = "1_People_and_Pets";
      setActiveChip("m-cat-chips", "1_People_and_Pets", "cat");
    } else {
      state.mCat = "all";
      setActiveChip("m-cat-chips", "all", "cat");
      if (!state.hasCategories) {
        $("chip-inbox-pp").style.display = "none";
      }
    }

    if (overview.has_verifier_report) $("link-verifier").style.display = "inline-flex";

    const opts =
      `<option value="">All conversations (${state.conversations.length})</option>` +
      state.conversations
        .map((c) => `<option value="${c.id}">${esc(c.title)} (${c.msg_count.toLocaleString()})</option>`)
        .join("");
    $("g-conv").innerHTML = opts;
    $("m-conv").innerHTML = opts;

    renderInbox();
    if (state.conversations.length) {
      openConversation(state.conversations[0].id, { openThreadPane: false });
    }
  }

  init().catch((err) => {
    $("stage-summary").textContent = `Error: ${err.message}`;
  });
})();
