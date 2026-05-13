(() => {
  const $ = (id) => document.getElementById(id);
  const fileInput = $("file");
  const audioModel = $("audio-model");
  const analysisModel = $("analysis-model");
  const onlyConnected = $("only-connected");
  const maxRows = $("max-rows");
  const scanBtn = $("scan-btn");
  const startBtn = $("start-btn");
  const healthBtn = $("health-btn");
  const status = $("status");
  const previewInfo = $("preview-info");
  const bar = $("progress-bar");
  const fill = $("progress-fill");
  const downloads = $("downloads");
  const resultsCard = $("results-card");
  const resultsBody = document.querySelector("#results tbody");

  let currentUploadId = null;
  const setStatus = (msg) => { status.textContent = msg; };
  const setBusy = (b) => { scanBtn.disabled = b; startBtn.disabled = b; healthBtn.disabled = b; };

  scanBtn.addEventListener("click", async () => {
    if (!fileInput.files[0]) return setStatus("pick a CSV file first");
    setBusy(true);
    setStatus("parsing CSV…");
    previewInfo.innerHTML = "";
    try {
      const fd = new FormData();
      fd.append("file", fileInput.files[0]);
      const r = await fetch("/preview", { method: "POST", body: fd });
      const data = await r.json();
      if (!r.ok) { setStatus(`error: ${data.error}`); return; }
      currentUploadId = data.upload_id;
      renderPreview(data);
      setStatus(`ready — ${data.rows_with_recording}/${data.total_rows} rows have a recording URL`);
    } catch (e) {
      setStatus(`error: ${e.message}`);
    } finally {
      setBusy(false);
    }
  });

  healthBtn.addEventListener("click", async () => {
    setStatus("checking…");
    try {
      const r = await fetch("/health");
      const data = await r.json();
      setStatus(JSON.stringify(data, null, 2));
    } catch (e) {
      setStatus(`error: ${e.message}`);
    }
  });

  startBtn.addEventListener("click", async () => {
    if (!fileInput.files[0] && !currentUploadId) return setStatus("pick a CSV file first");
    setBusy(true);
    resultsBody.innerHTML = "";
    resultsCard.style.display = "block";
    bar.style.display = "block";
    fill.style.width = "0%";
    downloads.innerHTML = "";
    setStatus("starting job…");

    let jobId;
    try {
      const fd = new FormData();
      if (currentUploadId) fd.append("upload_id", currentUploadId);
      else fd.append("file", fileInput.files[0]);
      fd.append("audio_model", audioModel.value.trim());
      fd.append("analysis_model", analysisModel.value.trim());
      fd.append("only_connected", onlyConnected.checked);
      if (maxRows.value) fd.append("max_rows", maxRows.value);
      const resp = await fetch("/process", { method: "POST", body: fd });
      const data = await resp.json();
      if (!resp.ok) { setStatus(`error: ${data.error}`); setBusy(false); return; }
      jobId = data.job_id;
      setStatus(`job ${jobId} started — running BOTH pipelines per row`);
    } catch (e) {
      setStatus(`error: ${e.message}`);
      setBusy(false);
      return;
    }

    const es = new EventSource(`/events/${jobId}`);

    es.onmessage = (ev) => {
      const evt = JSON.parse(ev.data);
      switch (evt.type) {
        case "warning":
          appendWarning(evt.message);
          break;
        case "start":
          setStatus(`processing ${evt.total} rows (${evt.inbound} inbound, ${evt.outbound} outbound, modes: ${(evt.modes||[]).join('+')}, skip <${evt.min_seconds}s)`);
          break;
        case "row_start":
          setStatus(`→ [${evt.index}/${evt.total}] ${evt.call_uuid.slice(0, 8)} · ${evt.customer_number} · ${evt.agent} · ${evt.duration_seconds}s`);
          break;
        case "row_done": {
          appendResultRow(evt);
          fill.style.width = `${(evt.index / evt.total) * 100}%`;
          setStatus(`progress: ${evt.index}/${evt.total}`);
          break;
        }
        case "done": {
          const parts = [];
          if (evt.combined_csv) parts.push(`combined: ${evt.ok_combined}/${evt.total}`);
          if (evt.assemblyai_csv) parts.push(`assemblyai: ${evt.ok_assemblyai}/${evt.total}`);
          parts.push(`skipped <min: ${evt.skipped}`);
          setStatus(`done — ${parts.join(' · ')}`);
          renderDownloads(jobId, evt);
          setBusy(false);
          es.close();
          break;
        }
        case "error":
          setStatus(`error: ${evt.message}`);
          setBusy(false);
          es.close();
          break;
      }
    };
    es.addEventListener("end", () => { es.close(); setBusy(false); });
    es.onerror = () => { setStatus("stream closed"); setBusy(false); es.close(); };
  });

  function renderPreview(data) {
    const rows = (data.sample || []).map((r) => `
      <tr>
        <td>${escapeHtml(r.call_uuid.slice(0, 8))}…</td>
        <td>${escapeHtml(r.customer_name || "")}</td>
        <td>${escapeHtml(r.customer_number || "")}</td>
        <td>${escapeHtml(r.agent_name || "")}</td>
        <td><span class="tag">${escapeHtml(r.call_type || "")}</span></td>
        <td>${escapeHtml(r.duration || "")}</td>
        <td>${r.has_recording ? "✓" : "—"}</td>
      </tr>
    `).join("");
    const warnings = (data.warnings || []).map(w => `<div class="warn">⚠ ${escapeHtml(w)}</div>`).join("");
    const skipInfo = (data.short_calls_count !== undefined)
      ? ` · <span class="warn">skipped (&lt;${data.min_seconds}s): <b>${data.short_calls_count}</b></span>`
      : "";
    previewInfo.innerHTML = `
      <div>total rows: <b>${data.total_rows}</b> · with recording: <b>${data.rows_with_recording}</b> · inbound: <b>${data.inbound_count}</b> · outbound: <b>${data.outbound_count}</b>${skipInfo}</div>
      ${warnings}
      <details open style="margin-top: 10px;">
        <summary>first 5 rows</summary>
        <table>
          <thead><tr><th>uuid</th><th>customer</th><th>number</th><th>agent</th><th>type</th><th>dur</th><th>rec</th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
      </details>`;
  }

  function appendResultRow(evt) {
    const tr = document.createElement("tr");
    if (evt.skipped) {
      tr.innerHTML = `
        <td>${evt.index}</td>
        <td>${escapeHtml(evt.call_uuid.slice(0, 8))}…</td>
        <td>—</td>
        <td>—</td>
        <td class="warn">SKIP</td>
        <td class="warn">SKIP</td>
        <td class="summary warn">${escapeHtml(evt.reason || '')} (${evt.duration_seconds}s)</td>`;
      resultsBody.appendChild(tr);
      return;
    }
    const statusCell = (ok, err) => {
      if (ok === null || ok === undefined) return `<td style="color:#555">—</td>`;
      return ok ? `<td class="ok">✓</td>` : `<td class="err" title="${escapeHtml(err || '')}">✗</td>`;
    };
    const summaryText = evt.combined_summary || evt.assemblyai_summary
                     || evt.combined_error || evt.assemblyai_error || "";
    tr.innerHTML = `
      <td>${evt.index}</td>
      <td>${escapeHtml(evt.call_uuid.slice(0, 8))}…</td>
      <td>—</td>
      <td>—</td>
      ${statusCell(evt.combined_ok, evt.combined_error)}
      ${statusCell(evt.assemblyai_ok, evt.assemblyai_error)}
      <td class="summary">${escapeHtml(summaryText)}</td>`;
    resultsBody.appendChild(tr);
  }

  function renderDownloads(jobId, evt) {
    let html = "";
    if (evt.combined_csv) {
      html += `<a class="download-btn" href="/download/${jobId}/${evt.combined_csv}">⬇ Gemini combined (${evt.ok_combined}/${evt.total})</a>`;
    }
    if (evt.assemblyai_csv) {
      html += `<a class="download-btn alt" href="/download/${jobId}/${evt.assemblyai_csv}">⬇ AssemblyAI + Sonnet (${evt.ok_assemblyai}/${evt.total})</a>`;
    }
    downloads.innerHTML = html;
  }

  function appendWarning(msg) {
    const div = document.createElement("div");
    div.className = "warn";
    div.textContent = "⚠ " + msg;
    previewInfo.appendChild(div);
  }

  function escapeHtml(s) {
    return String(s || "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  }
})();
