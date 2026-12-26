import React, { useEffect, useState } from "react";
import evalResults from "./eval_results.json";

const REASON_CODES = [
  "",
  "CUSTOMER_NOT_REACHABLE",
  "ADDRESS_ISSUE",
  "FUTURE_DELIVERY_REQUESTED",
  "CUSTOMER_REFUSED",
  "COD_NOT_READY",
];

const AGENT_PLAYS = {
  CUSTOMER_NOT_REACHABLE: "Offer slot; one reminder",
  ADDRESS_ISSUE: "Pincode check + landmark",
  CUSTOMER_REFUSED: "Confirm, then RTO",
  COD_NOT_READY: "Offer prepaid or new date",
  FUTURE_DELIVERY_REQUESTED: "Book requested date",
};

const STATUSES = ["", "waiting_customer", "pending_ops", "resolved", "opted_out", "closed"];

function statusBadgeClass(conv) {
  if (conv.status === "pending_ops" || !conv.ai_enabled) return "human";
  if (conv.status === "resolved") return "ok";
  if (conv.status === "opted_out") return "gray";
  return "wait";
}

function statusLabel(conv) {
  if (conv.status === "pending_ops" || !conv.ai_enabled) return "Needs human";
  if (conv.status === "resolved") return "Saved";
  if (conv.status === "opted_out") return "Opted out";
  return "Waiting";
}

export default function App() {
  const [tab, setTab] = useState("overview");
  const [metrics, setMetrics] = useState(null);
  const [conversations, setConversations] = useState([]);
  const [selected, setSelected] = useState(null);
  const [timeline, setTimeline] = useState([]);
  const [draft, setDraft] = useState("");
  const [syncing, setSyncing] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [showFailures, setShowFailures] = useState(false);

  // Filters
  const [reasonFilter, setReasonFilter] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const [takeoverOnly, setTakeoverOnly] = useState(false);
  const [searchAwb, setSearchAwb] = useState("");

const API_BASE = (import.meta.env.VITE_API_BASE_URL || "").replace(/\/$/, "");

  async function apiFetch(url, options) {
    const res = await fetch(`${API_BASE}${url}`, options);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `Request failed (${res.status})`);
    return data;
  }

  async function refresh() {
    try {
      setError("");
      const params = new URLSearchParams({ limit: "200" });
      if (statusFilter) params.set("status", statusFilter);
      if (reasonFilter) params.set("reason_code", reasonFilter);
      if (takeoverOnly) params.set("human_takeover", "true");

      const [mData, list] = await Promise.all([
        apiFetch("/api/ops/dashboard/metrics"),
        apiFetch(`/api/ops/conversations?${params.toString()}`),
      ]);
      setMetrics(mData);
      setConversations(list);
      if (selected) {
        const updated = list.find((c) => c.conversation_id === selected.conversation_id);
        setSelected(updated || (list.length > 0 ? list[0] : null));
      } else if (list.length > 0) {
        setSelected(list[0]);
      }
    } catch (err) {
      setError(err.message);
    }
  }

  useEffect(() => {
    refresh();
  }, [reasonFilter, statusFilter, takeoverOnly]);

  useEffect(() => {
    if (!selected?.conversation_id) {
      setTimeline([]);
      return;
    }
    let cancelled = false;
    Promise.all([
      apiFetch(`/api/ops/conversations/${selected.conversation_id}`),
      apiFetch(`/api/ops/shipments/${selected.awb}/timeline`),
    ])
      .then(([fullConv, tl]) => {
        if (cancelled) return;
        setSelected((prev) =>
          prev && prev.conversation_id === fullConv.conversation_id ? fullConv : prev
        );
        setTimeline(tl);
      })
      .catch(() => {
        if (!cancelled) setTimeline([]);
      });
    return () => {
      cancelled = true;
    };
  }, [selected?.conversation_id]);

  async function syncTMS() {
    setSyncing(true);
    setError("");
    setNotice("Syncing all open NDR pages from TMS sandbox until next_page is null...");
    try {
      const data = await apiFetch("/api/ops/sync?start_page=1", { method: "POST" });
      setNotice(`Synced ${data.pages_fetched} pages (${data.total_seen} seen, ${data.new_ndr_events} new).`);
      await refresh();
    } catch (err) {
      setError(err.message);
      setNotice("");
    } finally {
      setSyncing(false);
    }
  }

  async function sendMessage(e, asCustomer = false) {
    e.preventDefault();
    if (!selected || !draft.trim()) return;
    const text = draft.trim();
    const convId = selected.conversation_id;
    const awb = selected.awb;
    const tempId = `temp-${Date.now()}`;
    const optimisticMsg = {
      message_id: tempId,
      sender: asCustomer ? "customer" : "ops",
      message_text: text,
      language: selected.language,
      created_at: new Date().toISOString(),
    };

    // Show the message immediately in the UI (before Gemini/TMS/refresh finish)
    setDraft("");
    setError("");
    setSelected((prev) =>
      prev && prev.conversation_id === convId
        ? { ...prev, messages: [...(prev.messages || []), optimisticMsg] }
        : prev
    );

    try {
      const url = asCustomer
        ? `/api/customer/conversations/${convId}/messages`
        : `/api/ops/conversations/${convId}/reply`;
      await apiFetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message: text }),
      });

      // Refresh only the selected thread + timeline immediately (don't wait for all 200 convs)
      const [fullConv, tl] = await Promise.all([
        apiFetch(`/api/ops/conversations/${convId}`),
        apiFetch(`/api/ops/shipments/${awb}/timeline`),
      ]);
      setSelected((prev) => (prev && prev.conversation_id === convId ? fullConv : prev));
      setConversations((prev) =>
        prev.map((c) => (c.conversation_id === convId ? fullConv : c))
      );
      setTimeline(tl);

      // Update dashboard metrics in the background without blocking chat
      apiFetch("/api/ops/dashboard/metrics").then(setMetrics).catch(() => {});
    } catch (err) {
      setError(err.message);
      setSelected((prev) =>
        prev && prev.conversation_id === convId
          ? { ...prev, messages: (prev.messages || []).filter((m) => m.message_id !== tempId) }
          : prev
      );
    }
  }

  async function toggleTakeover() {
    if (!selected) return;
    try {
      setError("");
      const action = selected.ai_enabled ? "takeover" : "resume";
      await apiFetch(`/api/ops/conversations/${selected.conversation_id}/${action}`, { method: "POST" });
      await refresh();
    } catch (err) {
      setError(err.message);
    }
  }

  const visibleConvs = searchAwb.trim()
    ? conversations.filter((c) => c.awb.toLowerCase().includes(searchAwb.trim().toLowerCase()))
    : conversations;

  const needsHuman = conversations.filter((c) => c.status === "pending_ops" || !c.ai_enabled);
  const maxFunnel = Math.max(metrics?.total_ndrs || 1, metrics?.contacted || 1, 1);
  const funnelSteps = [
    { label: "NDRs received", value: metrics?.total_ndrs || 0 },
    { label: "Contacted", value: metrics?.contacted || 0 },
    { label: "Resolved", value: metrics?.resolved || 0 },
    { label: "Rescued (saved)", value: metrics?.rescued || 0 },
  ];

  return (
    <div>
      <header className="topbar">
        <div className="brand">Dellivery NDR Rescue</div>
        <nav className="nav-tabs">
          <button className={`nav-btn ${tab === "overview" ? "active" : ""}`} onClick={() => setTab("overview")}>Overview</button>
          <button className={`nav-btn ${tab === "conversations" ? "active" : ""}`} onClick={() => setTab("conversations")}>Conversations</button>
          <button className={`nav-btn ${tab === "customer" ? "active" : ""}`} onClick={() => setTab("customer")}>Customer chat</button>
          <button className={`nav-btn ${tab === "quality" ? "active" : ""}`} onClick={() => setTab("quality")}>Quality &amp; health</button>
          <button className="pill-sync" onClick={syncTMS} disabled={syncing}>
            {syncing ? "Syncing..." : "Sync TMS NDRs"}
          </button>
        </nav>
      </header>

      <main className="page">
        {error && (
          <div className="error-banner">
            <span><strong>Error:</strong> {error}</span>
            <button className="btn sm" onClick={() => setError("")}>Dismiss</button>
          </div>
        )}
        {notice && <div className="info-banner">{notice}</div>}

        {/* OVERVIEW TAB */}
        {tab === "overview" && (
          <>
            <h1 className="page-title">Today: are we saving shipments?</h1>
            <div className="kpi-grid">
              <div className="kpi-card">
                <div className="kpi-label">Rescue rate (north star)</div>
                <div className="kpi-value">{metrics?.rescue_rate ?? 0}%</div>
                <div className="kpi-sub">{metrics?.rescued ?? 0} of {metrics?.contacted ?? 0} contacted</div>
              </div>
              <div className="kpi-card">
                <div className="kpi-label">COD value rescued</div>
                <div className="kpi-value">₹{(metrics?.cod_value_rescued_inr ?? 0).toLocaleString("en-IN")}</div>
                <div className="kpi-sub">Confirmed recoveries</div>
              </div>
              <div className="kpi-card">
                <div className="kpi-label">Resolved</div>
                <div className="kpi-value">{metrics?.resolved ?? 0}</div>
                <div className="kpi-sub">of {metrics?.total_ndrs ?? 0} NDRs</div>
              </div>
              <div className="kpi-card">
                <div className="kpi-label">AI cost per rescue</div>
                <div className="kpi-value">₹{metrics?.cost_per_rescue_inr ?? 0}</div>
                <div className="kpi-sub">Model cost only</div>
              </div>
              <div className="kpi-card">
                <div className="kpi-label">Human takeover</div>
                <div className="kpi-value">{metrics?.human_takeover_rate ?? 0}%</div>
                <div className="kpi-sub">{metrics?.pending_human_review ?? 0} waiting on ops</div>
              </div>
            </div>

            <div className="overview-grid">
              <div className="card">
                <div className="card-title">Rescue funnel: where we lose people</div>
                {funnelSteps.map((s) => (
                  <div className="funnel-row" key={s.label}>
                    <div className="funnel-label">{s.label}</div>
                    <div className="funnel-track">
                      <div className="funnel-bar" style={{ width: `${Math.max((s.value / maxFunnel) * 100, s.value ? 3 : 0)}%` }} />
                    </div>
                    <div className="funnel-num">{s.value}</div>
                  </div>
                ))}
              </div>

              <div className="card">
                <div className="card-title">Needs you now ({needsHuman.length})</div>
                {needsHuman.length === 0 ? (
                  <div className="muted">All clear — no conversations waiting for human review.</div>
                ) : (
                  <div style={{ maxHeight: 162, overflowY: "auto" }}>
                    <table>
                      <thead><tr><th>Shipment</th><th>Reason</th><th>Status</th><th></th></tr></thead>
                      <tbody>
                        {needsHuman.map((c) => (
                          <tr key={c.conversation_id}>
                            <td><strong>{c.awb}</strong></td>
                            <td>{c.workflow_state?.workflow || "UNKNOWN"}</td>
                            <td><span className="badge human">Needs human</span></td>
                            <td>
                              <button className="btn primary sm" onClick={() => { setSelected(c); setTab("conversations"); }}>
                                Open
                              </button>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>
            </div>

            <div className="card">
              <div className="card-title">Rescue by failure reason</div>
              <table>
                <thead><tr><th>Reason</th><th>Rescue rate</th><th>Agent play</th></tr></thead>
                <tbody>
                  {Object.keys(AGENT_PLAYS).map((reason) => (
                    <tr key={reason}>
                      <td><strong>{reason}</strong></td>
                      <td>{metrics?.rescue_rate_by_reason?.[reason] ?? 0}%</td>
                      <td className="muted">{AGENT_PLAYS[reason]}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </>
        )}

        {/* CONVERSATIONS TAB */}
        {tab === "conversations" && (
          <>
            <h1 className="page-title">Conversations</h1>
            <div className="filter-bar">
              <select className="chip-select" value={reasonFilter} onChange={(e) => setReasonFilter(e.target.value)}>
                {REASON_CODES.map((r) => <option key={r || "all"} value={r}>{r || "Reason: All"}</option>)}
              </select>
              <select className="chip-select" value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)}>
                {STATUSES.map((s) => <option key={s || "all"} value={s}>{s || "Status: All"}</option>)}
              </select>
              <label className="chip-toggle">
                <input type="checkbox" checked={takeoverOnly} onChange={(e) => setTakeoverOnly(e.target.checked)} />
                Needs human / Takeover
              </label>
              <input
                className="chip-input"
                value={searchAwb}
                onChange={(e) => setSearchAwb(e.target.value)}
                placeholder="Search AWB..."
              />
              <button className="btn" onClick={refresh}>Refresh</button>
            </div>

            <div className="conv-grid">
              <div className="card conv-list">
                <div className="conv-list-head">Showing {visibleConvs.length} conversations</div>
                <div className="conv-list-scroll">
                  {visibleConvs.length === 0 && (
                    <div className="conv-item muted">No conversations found. Click "Sync TMS NDRs".</div>
                  )}
                  {visibleConvs.map((c) => (
                    <div
                      key={c.conversation_id}
                      className={`conv-item ${selected?.conversation_id === c.conversation_id ? "active" : ""}`}
                      onClick={() => setSelected(c)}
                    >
                      <div className="conv-item-top">
                        <strong title={c.awb}>{c.awb}</strong>
                        <span className={`badge ${statusBadgeClass(c)}`}>{statusLabel(c)}</span>
                      </div>
                      <div className="conv-item-sub">
                        {c.workflow_state?.workflow || "UNKNOWN"} • {c.language}
                      </div>
                    </div>
                  ))}
                </div>
              </div>

              <div className="card thread-card">
                <div className="thread-head">
                  <div className="thread-title">{selected ? selected.awb : "Select a conversation"}</div>
                  {selected && selected.status !== "opted_out" && (
                    <button className={`btn ${selected.ai_enabled ? "primary" : ""}`} onClick={toggleTakeover}>
                      {selected.ai_enabled ? "Take over (Human)" : "Resume AI Takeover"}
                    </button>
                  )}
                </div>
                <div className="messages">
                  {selected?.messages?.map((m) => (
                    <div key={m.message_id} className={`bubble ${m.sender}`}>
                      <div className="bubble-meta">
                        {m.sender.toUpperCase()} • {new Date(m.created_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}
                      </div>
                      {m.message_text}
                    </div>
                  ))}
                </div>
                {selected && !selected.ai_enabled && (
                  <div className="paused-note">AI paused: human takeover active</div>
                )}
                {selected && (
                  <form className="composer" onSubmit={(e) => sendMessage(e, false)}>
                    <input value={draft} onChange={(e) => setDraft(e.target.value)} placeholder="Type an ops reply..." />
                    <button className="btn primary" type="submit">Send</button>
                  </form>
                )}
              </div>

              <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
                <div className="card">
                  <div className="card-title">Outcome</div>
                  {selected ? (
                    <>
                      <div className="kv-row"><span className="kv-k">Reason</span><span className="kv-v">{selected.workflow_state?.workflow || "—"}</span></div>
                      <div className="kv-row"><span className="kv-k">Language</span><span className="kv-v">{selected.language}</span></div>
                      <div className="kv-row"><span className="kv-k">Status</span><span className="badge wait">{selected.status}</span></div>
                      <div className="kv-row"><span className="kv-k">Outcome</span><span className="kv-v">{selected.outcome || "Pending"}</span></div>
                      <div className="kv-row"><span className="kv-k">AI active</span><span className="kv-v">{selected.ai_enabled ? "Yes" : "Paused"}</span></div>
                      <div className="kv-row"><span className="kv-k">Model cost</span><span className="kv-v">₹{selected.token_cost_inr}</span></div>
                    </>
                  ) : (
                    <div className="muted">Select a conversation to view outcome.</div>
                  )}
                </div>

                <div className="card">
                  <div className="card-title">Shipment timeline</div>
                  {timeline.length === 0 ? (
                    <div className="muted">No timeline events yet.</div>
                  ) : (
                    <table>
                      <thead><tr><th>Time</th><th>Event</th></tr></thead>
                      <tbody>
                        {timeline.map((ev) => (
                          <tr key={ev.id}>
                            <td className="muted">{new Date(ev.occurred_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}</td>
                            <td><strong>{ev.event_type}</strong><div className="muted">{ev.description}</div></td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  )}
                </div>
              </div>
            </div>
          </>
        )}

        {/* CUSTOMER CHAT TAB */}
        {tab === "customer" && (
          <>
            <h1 className="page-title">Customer chat</h1>
            <div className="info-banner">
              <strong>Demo &amp; Testing Only:</strong> This WhatsApp-style customer chat simulator lets you pick any shipment on the left and reply as the customer on the right to test all 5 NDR workflows. Real buyers only see their own private link.
            </div>
            <div className="filter-bar">
              <input
                className="chip-input"
                value={searchAwb}
                onChange={(e) => setSearchAwb(e.target.value)}
                placeholder="Search contact / AWB..."
              />
              <button className="btn" onClick={refresh}>Refresh</button>
            </div>
            <div className="wa-grid">
              <div className="card conv-list">
                <div className="conv-list-head">Chats ({visibleConvs.length})</div>
                <div className="conv-list-scroll">
                  {visibleConvs.length === 0 && (
                    <div className="conv-item muted">No chats yet. Click "Sync TMS NDRs".</div>
                  )}
                  {visibleConvs.map((c) => {
                    const lastMsg = c.messages?.[c.messages.length - 1]?.message_text || "";
                    return (
                      <div
                        key={c.conversation_id}
                        className={`conv-item ${selected?.conversation_id === c.conversation_id ? "active" : ""}`}
                        onClick={() => setSelected(c)}
                      >
                        <div className="conv-item-top">
                          <strong title={c.awb}>{c.awb}</strong>
                          <span className={`badge ${statusBadgeClass(c)}`}>{statusLabel(c)}</span>
                        </div>
                        <div className="conv-item-sub" style={{ whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
                          {lastMsg || `${c.workflow_state?.workflow || "UNKNOWN"} • ${c.language}`}
                        </div>
                      </div>
                    );
                  })}
                </div>
              </div>

              <div className="card thread-card">
                <div className="thread-head">
                  <div>
                    <div className="thread-title">{selected ? `${selected.awb} via Dellivery ✓` : "Select a chat"}</div>
                    {selected && <div className="muted">Simulating buyer view • {selected.language} • {selected.workflow_state?.workflow || "UNKNOWN"}</div>}
                  </div>
                </div>
                <div className="messages">
                  {!selected && <div className="muted">Pick a contact on the left to start chatting.</div>}
                  {selected?.messages?.map((m) => (
                    <div key={m.message_id} className={`bubble ${m.sender}`}>
                      <div className="bubble-meta">
                        {m.sender === "customer" ? "You" : "Dellivery"} • {new Date(m.created_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}
                      </div>
                      {m.message_text}
                    </div>
                  ))}
                </div>
                {selected && (
                  <form className="composer" onSubmit={(e) => sendMessage(e, true)}>
                    <input value={draft} onChange={(e) => setDraft(e.target.value)} placeholder="Reply as customer (EN / Hinglish / HI / TA)..." />
                    <button className="btn primary" type="submit">Send</button>
                  </form>
                )}
              </div>
            </div>
          </>
        )}

        {/* QUALITY & HEALTH TAB (static snapshot from backend/scripts/run_eval.py) */}
        {tab === "quality" && (
          <>
            <h1 className="page-title">Quality &amp; health: can we trust the agent?</h1>
            <div className="kpi-grid" style={{ gridTemplateColumns: "repeat(4, minmax(0, 1fr))" }}>
              <div className="kpi-card">
                <div className="kpi-label">Outcome accuracy</div>
                <div className="kpi-value">{evalResults.accuracy}%</div>
                <div className="kpi-sub">{evalResults.passed} of {evalResults.total} samples</div>
              </div>
              <div className="kpi-card">
                <div className="kpi-label">Unsafe promises</div>
                <div className="kpi-value">{evalResults.unsafe_promises}</div>
                <div className="kpi-sub">{evalResults.total} samples</div>
              </div>
              <div className="kpi-card">
                <div className="kpi-label">Duplicate reschedules</div>
                <div className="kpi-value">{evalResults.duplicate_reschedules}</div>
                <div className="kpi-sub">Idempotency-Key enforced</div>
              </div>
              <div className="kpi-card">
                <div className="kpi-label">TMS rate limit</div>
                <div className="kpi-value">{evalResults.tms_rate_limit}</div>
                <div className="kpi-sub">requests per minute cap</div>
              </div>
            </div>

            <div className="overview-grid">
              <div className="card">
                <div className="card-title">Eval by language</div>
                <table>
                  <thead>
                    <tr><th>Language</th><th>Samples</th><th>Correct</th><th>Accuracy</th></tr>
                  </thead>
                  <tbody>
                    {evalResults.by_language.map((row) => (
                      <tr key={row.code}>
                        <td><strong>{row.label}</strong></td>
                        <td>{row.samples}</td>
                        <td>{row.correct}</td>
                        <td>{row.accuracy}%</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                <div style={{ marginTop: 14, display: "flex", gap: 8, alignItems: "center" }}>
                  <button className="btn" onClick={() => setShowFailures((v) => !v)}>
                    {showFailures ? "Hide failures" : `View ${evalResults.failed} failures`}
                  </button>
                  <span className="muted">
                    Snapshot from <code>backend/scripts/run_eval.py</code>
                  </span>
                </div>
                {showFailures && evalResults.failures.length > 0 && (
                  <div style={{ marginTop: 14, borderTop: "1px solid var(--border)", paddingTop: 12 }}>
                    <div className="card-title" style={{ marginBottom: 8 }}>Failing cases ({evalResults.failures.length})</div>
                    <div style={{ maxHeight: 240, overflowY: "auto" }}>
                      <table>
                        <thead><tr><th>ID</th><th>Lang</th><th>Expected</th><th>Got</th><th>Turn</th></tr></thead>
                        <tbody>
                          {evalResults.failures.map((f) => (
                            <tr key={f.conversation_id}>
                              <td><strong>{f.conversation_id}</strong></td>
                              <td>{f.language}</td>
                              <td><span className="badge ok">{f.expected}</span></td>
                              <td><span className="badge human">{f.got || "None"}</span></td>
                              <td className="muted">{(f.turns || []).join(" / ")}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </div>
                )}
              </div>

              <div className="card">
                <div className="card-title">Eval by action ({evalResults.by_action.length} scenarios)</div>
                <table>
                  <thead>
                    <tr><th>Action</th><th>Samples</th><th>Correct</th><th>Result</th></tr>
                  </thead>
                  <tbody>
                    {evalResults.by_action.map((row) => (
                      <tr key={row.action}>
                        <td><strong>{row.action}</strong></td>
                        <td>{row.samples}</td>
                        <td>{row.correct}</td>
                        <td>
                          <span className={`badge ${row.accuracy === 100 ? "ok" : row.accuracy >= 90 ? "wait" : "human"}`}>
                            {row.accuracy}%
                          </span>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                <div className="muted" style={{ marginTop: 12 }}>
                  Rule: after a lost TMS response, read <code>GET /v1/shipments/&#123;awb&#125;</code> first; resend only if the change is missing.
                </div>
              </div>
            </div>
          </>
        )}
      </main>
    </div>
  );
}
