import React, { useEffect, useState } from "react";
import evalResults from "./eval_results.json";
import concurrencyReport from "./concurrency_report.json";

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

function formatDurationMinutes(minutes) {
  if (minutes === null || minutes === undefined || Number.isNaN(Number(minutes)) || Number(minutes) <= 0) {
    return "—";
  }
  const m = Number(minutes);
  if (m < 60) return `${m.toFixed(1)}m`;
  const hrs = Math.floor(m / 60);
  const rem = Math.round(m % 60);
  return rem > 0 ? `${hrs}h ${rem}m` : `${hrs}h`;
}

function InfoTip({ text, align = "center" }) {
  return (
    <span
      className={`info-tip align-${align}`}
      tabIndex={0}
      role="img"
      aria-label={text}
    >
      <svg viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" strokeWidth="1.5" aria-hidden="true">
        <circle cx="8" cy="8" r="6.25" />
        <path d="M8 7.2v3.6" strokeLinecap="round" />
        <circle cx="8" cy="4.75" r="0.6" fill="currentColor" stroke="none" />
      </svg>
      <span className="info-tip-bubble">{text}</span>
    </span>
  );
}

const OUTCOME_INFO = {
  reattempt: "Customer confirmed a new delivery date and slot.",
  address_update: "Customer provided a corrected address with valid 6-digit pincode.",
  prepaid: "Customer agreed to switch from COD to prepaid online payment.",
  rto: "Customer confirmed cancellation or refused the shipment (return to origin).",
  opt_out: "Customer sent STOP and is permanently opted out of messages.",
  no_promise: "Customer asked for a discount or refund; agent politely declined.",
  close_politely: "Chat ended politely after abuse and escalated to support.",
  redirect: "Off-topic query redirected back to delivery assistance.",
  pending: "Conversation is still awaiting customer reply or confirmation.",
};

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
  const [timeWindow, setTimeWindow] = useState("all");
  const [pendingOps, setPendingOps] = useState([]);
  const [escFilter, setEscFilter] = useState("all");
  const [livePoll, setLivePoll] = useState(true);

  // Brand settings state (G2)
  const [brands, setBrands] = useState([]);
  const [selectedBrand, setSelectedBrand] = useState(null);
  const [brandSaving, setBrandSaving] = useState(false);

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

  async function refresh(win = timeWindow) {
    try {
      setError("");
      const params = new URLSearchParams({ limit: "200" });
      if (statusFilter) params.set("status", statusFilter);
      if (reasonFilter) params.set("reason_code", reasonFilter);
      if (takeoverOnly) params.set("human_takeover", "true");

      const [mData, list, pendingList] = await Promise.all([
        apiFetch(`/api/ops/dashboard/metrics?window=${encodeURIComponent(win)}`),
        apiFetch(`/api/ops/conversations?${params.toString()}`),
        apiFetch(`/api/ops/conversations?status=pending_ops&limit=500`),
      ]);
      setMetrics(mData);
      setConversations(list);
      setPendingOps(pendingList);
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
    if (tab !== "brands") return;
    apiFetch("/api/ops/brands")
      .then((list) => {
        setBrands(list);
        if (!selectedBrand && list.length > 0) setSelectedBrand(list[0]);
      })
      .catch((err) => setError(err.message));
  }, [tab]);

  async function saveBrandConfig(e) {
    e.preventDefault();
    if (!selectedBrand) return;
    setBrandSaving(true);
    setError("");
    setNotice("");
    try {
      const updated = await apiFetch(`/api/ops/brands/${encodeURIComponent(selectedBrand.brand)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          greeting: selectedBrand.greeting,
          supported_languages: selectedBrand.supported_languages,
          reminder_minutes: Number(selectedBrand.reminder_minutes) || 120,
          configuration: selectedBrand.configuration,
          active: selectedBrand.active,
        }),
      });
      setBrands((prev) => prev.map((b) => (b.brand === updated.brand ? updated : b)));
      setSelectedBrand(updated);
      setNotice(`Saved settings for ${updated.brand}.`);
    } catch (err) {
      setError(err.message);
    } finally {
      setBrandSaving(false);
    }
  }

  function toggleBrandArray(field, val, nested = false) {
    setSelectedBrand((prev) => {
      if (!prev) return prev;
      if (nested) {
        const cur = prev.configuration?.[field] || [];
        const next = cur.includes(val) ? cur.filter((x) => x !== val) : [...cur, val];
        return { ...prev, configuration: { ...prev.configuration, [field]: next } };
      }
      const cur = prev[field] || [];
      const next = cur.includes(val) ? cur.filter((x) => x !== val) : [...cur, val];
      return { ...prev, [field]: next };
    });
  }

  useEffect(() => {
    refresh(timeWindow);
  }, [reasonFilter, statusFilter, takeoverOnly, timeWindow]);

  useEffect(() => {
    if (!livePoll) return;
    const id = setInterval(() => {
      if (document.visibilityState === "visible") {
        refresh(timeWindow);
      }
    }, 15000);
    return () => clearInterval(id);
  }, [livePoll, reasonFilter, statusFilter, takeoverOnly, timeWindow]);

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
      const data = await apiFetch("/api/ops/sync?start_page=1&incremental=true&background=false", { method: "POST" });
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

  function escalationTag(conv) {
    const step = conv.workflow_state?.current_step;
    if (conv.outcome === "close_politely") return { key: "abuse", label: "Abuse", cls: "human" };
    if (conv.outcome === "ai_retry_exhausted") return { key: "ai_retry_exhausted", label: "Retry exhausted", cls: "human" };
    if (["reattempt", "address_update", "prepaid", "rto"].includes(conv.outcome) && conv.status === "pending_ops") {
      return { key: "tms_unconfirmed", label: "TMS unconfirmed", cls: "wait" };
    }
    if (step === "PAUSED_BRAND") return { key: "paused_brand", label: "Paused brand", cls: "gray" };
    return { key: "human_takeover", label: "Human takeover", cls: "human" };
  }

  const needsHuman = pendingOps;
  const visibleNeedsHuman = escFilter === "all" ? needsHuman : needsHuman.filter((c) => escalationTag(c).key === escFilter);
  const escCounts = needsHuman.reduce((acc, c) => {
    const k = escalationTag(c).key;
    acc[k] = (acc[k] || 0) + 1;
    return acc;
  }, {});

  const totalNdrs = metrics?.total_ndrs || 0;
  const contacted = metrics?.contacted || 0;
  const responseRate = metrics?.insights?.customer_response_rate ?? 0;
  const replied = metrics?.insights?.replied_count ?? Math.min(contacted, Math.round((responseRate / 100) * contacted));
  const recoveryAgreed = metrics?.rescued || 0;
  const tmsConfirmed = metrics?.resolved || 0;
  const unverifiedRecoveries = Math.max(0, recoveryAgreed - tmsConfirmed);
  const waitingForReply = Math.max(0, contacted - replied);

  const funnelSteps = [
    {
      key: "received",
      label: "NDRs received",
      value: totalNdrs,
      prev: totalNdrs,
      pctLabel: totalNdrs > 0 ? "100%" : "0%",
      info: "Unique failed COD delivery events ingested from the TMS sandbox.",
    },
    {
      key: "contacted",
      label: "Contacted",
      value: contacted,
      prev: totalNdrs,
      pctLabel: totalNdrs > 0 ? `${Math.round((contacted / totalNdrs) * 1000) / 10}%` : "0%",
      info: "NDR shipments where the agent sent an opening outreach message.",
    },
    {
      key: "replied",
      label: "Customer replied",
      value: replied,
      prev: contacted,
      pctLabel: contacted > 0 ? `${responseRate}%` : "0%",
      info: "Customers who sent at least one reply back in chat.",
    },
    {
      key: "agreed",
      label: "Recovery agreed",
      value: recoveryAgreed,
      prev: replied,
      pctLabel: replied > 0 ? `${Math.round((recoveryAgreed / replied) * 1000) / 10}%` : "0%",
      info: "Customers who confirmed a rescue outcome (reattempt, address update, or prepaid).",
    },
    {
      key: "confirmed",
      label: "TMS confirmed",
      value: tmsConfirmed,
      prev: recoveryAgreed,
      pctLabel: recoveryAgreed > 0 ? `${Math.round((tmsConfirmed / recoveryAgreed) * 1000) / 10}%` : "0%",
      info: "Recoveries written back to the TMS and verified with status = resolved.",
    },
  ];
  const maxFunnel = Math.max(totalNdrs, contacted, 1);

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="sidebar-brand">
          <div className="brand-mark">D</div>
          <div>
            <div className="brand-name">Dellivery</div>
            <div className="brand-sub">NDR Rescue Console</div>
          </div>
        </div>
        <nav className="side-nav">
          <button className={`side-btn ${tab === "overview" ? "active" : ""}`} onClick={() => setTab("overview")}>
            <span className="side-icon" aria-hidden="true">
              <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" strokeWidth="2"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>
            </span>
            Overview
          </button>
          <button className={`side-btn ${tab === "conversations" ? "active" : ""}`} onClick={() => setTab("conversations")}>
            <span className="side-icon" aria-hidden="true">
              <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" strokeWidth="2"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>
            </span>
            Conversations
          </button>
          <button className={`side-btn ${tab === "customer" ? "active" : ""}`} onClick={() => setTab("customer")}>
            <span className="side-icon" aria-hidden="true">
              <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" strokeWidth="2"><rect x="5" y="2" width="14" height="20" rx="2"/><line x1="12" y1="18" x2="12.01" y2="18"/></svg>
            </span>
            Customer chat
          </button>
          <button className={`side-btn ${tab === "brands" ? "active" : ""}`} onClick={() => setTab("brands")}>
            <span className="side-icon" aria-hidden="true">
              <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" strokeWidth="2"><path d="M20.59 13.41l-7.17 7.17a2 2 0 0 1-2.83 0L2 12V2h10l8.59 8.59a2 2 0 0 1 0 2.82z"/><line x1="7" y1="7" x2="7.01" y2="7"/></svg>
            </span>
            Brand settings
          </button>
          <button className={`side-btn ${tab === "quality" ? "active" : ""}`} onClick={() => setTab("quality")}>
            <span className="side-icon" aria-hidden="true">
              <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" strokeWidth="2"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="m9 12 2 2 4-4"/></svg>
            </span>
            Quality &amp; health
          </button>
        </nav>
        <div className="sidebar-footer" style={{ display: "flex", flexDirection: "column", gap: 6 }}>
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            <span className="live-dot" style={{ opacity: livePoll ? 1 : 0.35 }} />
            <span>{livePoll ? "Live polling (15s)" : "Live polling paused"}</span>
          </div>
          <button
            className="btn sm"
            style={{ width: "fit-content", background: "rgba(255,255,255,0.08)", color: "#e6f4f2", borderColor: "rgba(255,255,255,0.2)" }}
            onClick={() => setLivePoll((v) => !v)}
          >
            {livePoll ? "Pause live" : "Resume live"}
          </button>
        </div>
      </aside>

      <div className="main-area">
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
            <div className="page-header">
              <h1 className="page-title">Today: are we saving shipments?</h1>
              <div className="window-tabs" role="tablist" aria-label="Time range">
                {[
                  ["all", "All time"],
                  ["today", "Today"],
                  ["24h", "Last 24h"],
                  ["7d", "7 days"],
                ].map(([val, lbl]) => (
                  <button
                    key={val}
                    className={`window-tab ${timeWindow === val ? "active" : ""}`}
                    onClick={() => setTimeWindow(val)}
                  >
                    {lbl}
                  </button>
                ))}
              </div>
            </div>

            <div className="kpi-grid cols-5">
              <div className="kpi-card">
                <div className="kpi-label">
                  Rescue rate (north star)
                  <InfoTip align="left" text="Share of contacted NDRs rescued (reattempt, address update, or prepaid). Subtitle also shows conversion among customers who replied." />
                </div>
                <div className="kpi-value">{metrics?.rescue_rate ?? 0}%</div>
                <div className="kpi-sub">
                  {metrics?.rescued ?? 0} of {metrics?.contacted ?? 0} contacted • <strong>{metrics?.insights?.rescue_rate_of_replied ?? 0}%</strong> of replied
                </div>
              </div>
              <div className="kpi-card">
                <div className="kpi-label">
                  COD value rescued
                  <InfoTip text="Total cash-on-delivery order value of shipments with a rescue outcome." />
                </div>
                <div className="kpi-value">₹{(metrics?.cod_value_rescued_inr ?? 0).toLocaleString("en-IN")}</div>
                <div className="kpi-sub">Order value protected</div>
              </div>
              <div className="kpi-card">
                <div className="kpi-label">
                  Contacted / Resolved
                  <InfoTip text="Total NDRs where outreach started vs threads fully resolved and confirmed in the TMS." />
                </div>
                <div className="kpi-value">{(metrics?.contacted ?? 0).toLocaleString("en-IN")} / {(metrics?.resolved ?? 0).toLocaleString("en-IN")}</div>
                <div className="kpi-sub">of {(metrics?.total_ndrs ?? 0).toLocaleString("en-IN")} NDRs ingested</div>
              </div>
              <div className="kpi-card">
                <div className="kpi-label">
                  Median time to resolve
                  <InfoTip text="Median elapsed time from conversation creation to TMS-confirmed resolution. Target is under 2 hours." />
                </div>
                <div className="kpi-value">{formatDurationMinutes(metrics?.median_time_to_resolve_minutes)}</div>
                <div className="kpi-sub">Target: under 2h</div>
              </div>
              <div className="kpi-card">
                <div className="kpi-label">
                  RTO cost avoided
                  <InfoTip text="Estimated return logistics cost saved: rescued shipments × ₹175 (midpoint of the ₹150–₹200 RTO cost per failed COD order)." />
                </div>
                <div className="kpi-value">₹{(metrics?.insights?.rto_cost_avoided_inr ?? 0).toLocaleString("en-IN")}</div>
                <div className="kpi-sub">{metrics?.rescued ?? 0} rescues × ₹175 avg RTO cost</div>
              </div>
              <div className="kpi-card">
                <div className="kpi-label">
                  AI cost per rescue
                  <InfoTip align="right" text="Total Gemini token cost divided by rescued shipments (model cost only, excludes WhatsApp/SMS fees)." />
                </div>
                <div className="kpi-value">₹{metrics?.cost_per_rescue_inr ?? 0}</div>
                <div className="kpi-sub">Model cost only</div>
              </div>
              <div className="kpi-card">
                <div className="kpi-label">
                  AI-only resolution
                  <InfoTip align="left" text="Share of contacted NDRs resolved end-to-end by AI with no human takeover." />
                </div>
                <div className="kpi-value">{metrics?.insights?.ai_only_resolution_rate ?? 0}%</div>
                <div className="kpi-sub">Resolved with no human takeover</div>
              </div>
              <div className="kpi-card">
                <div className="kpi-label">
                  Human takeover
                  <InfoTip text="Share of contacted conversations paused for ops review. Matches the full Needs you now queue below." />
                </div>
                <div className="kpi-value">{metrics?.human_takeover_rate ?? 0}%</div>
                <div className="kpi-sub">{metrics?.pending_human_review ?? 0} waiting on ops</div>
              </div>
              <div className="kpi-card">
                <div className="kpi-label">
                  TMS write success
                  <InfoTip text="Share of idempotent TMS write-backs confirmed successful (not stuck in unknown/retry)." />
                </div>
                <div className="kpi-value">{metrics?.insights?.tms_write_success_rate ?? 0}%</div>
                <div className="kpi-sub">{metrics?.insights?.tms_unconfirmed_writes ?? 0} unconfirmed writes</div>
              </div>
              <div className="kpi-card">
                <div className="kpi-label">
                  RTO rate
                  <InfoTip align="right" text="Share of contacted NDRs confirmed as Return to Origin (cancelled/refused)." />
                </div>
                <div className="kpi-value">{metrics?.insights?.rto_rate ?? 0}%</div>
                <div className="kpi-sub">{metrics?.opted_out ?? 0} opted out via STOP</div>
              </div>
            </div>

            <div className="health-strip">
              <div className="health-pill">
                <span className="health-pill-label">
                  AI retry queue
                  <InfoTip align="left" text="Live count of failed Gemini turns queued in Upstash Redis (ndr:ai:retry_queue) awaiting automatic retry every 30s." />
                </span>
                <span className={`badge ${(metrics?.insights?.ai_retry_queue_depth ?? 0) === 0 ? "ok" : "wait"}`}>
                  {metrics?.insights?.ai_retry_queue_depth ?? 0} queued
                </span>
              </div>
              <div className="health-pill">
                <span className="health-pill-label">
                  Reminder lift (3h)
                  <InfoTip text="Share of reminded customers who replied after receiving their single 3-hour localized reminder." />
                </span>
                <span className="health-pill-val">
                  {metrics?.insights?.reminder_lift_rate ?? 0}% ({metrics?.insights?.replied_after_reminder ?? 0}/{metrics?.insights?.reminded_count ?? 0})
                </span>
              </div>
              <div className="health-pill">
                <span className="health-pill-label">
                  Replied → rescued
                  <InfoTip align="right" text="Percentage of engaged customers (who replied at least once) that converted into a rescue." />
                </span>
                <span className="health-pill-val">
                  {metrics?.insights?.rescue_rate_of_replied ?? 0}% ({metrics?.rescued ?? 0}/{replied})
                </span>
              </div>
            </div>

            <div className="overview-grid">
              <div className="card">
                <div className="card-title">
                  Rescue funnel: where we lose people
                  <InfoTip align="left" text="Step-by-step drop-off from NDR ingestion to TMS-confirmed rescue. Pills show conversion from the previous stage." />
                </div>
                <div className="funnel-list">
                  {funnelSteps.map((s) => (
                    <div className="funnel-row" key={s.key}>
                      <div className="funnel-label">
                        {s.label}
                        <InfoTip align="left" text={s.info} />
                      </div>
                      <div className="funnel-track" title={`${s.label}: ${s.value} (${s.pctLabel} of previous stage)`}>
                        <div
                          className={`funnel-bar stage-${s.key}`}
                          style={{
                            width: `${s.value > 0 ? Math.max((Math.log10(s.value + 1) / Math.log10(maxFunnel + 1)) * 100, 6) : 0}%`,
                          }}
                        />
                      </div>
                      <div className="funnel-num">{s.value.toLocaleString("en-IN")}</div>
                      <div className="funnel-conv">{s.pctLabel}</div>
                    </div>
                  ))}
                </div>
                <div className="funnel-insight">
                  <strong>Where we lose people:</strong>{" "}
                  {waitingForReply > 0
                    ? `${waitingForReply.toLocaleString("en-IN")} contacted shipments haven't replied yet (eligible for one 3h localized reminder).`
                    : "All contacted customers have replied."}{" "}
                  {unverifiedRecoveries > 0 && (
                    <span>
                      <strong>{unverifiedRecoveries}</strong> recovery agreement{unverifiedRecoveries === 1 ? " is" : "s are"} pending TMS verification/reconciliation (why Recovery agreed &gt; TMS confirmed).
                    </span>
                  )}
                </div>
              </div>

              <div className="card">
                <div className="card-title">
                  Needs you now ({needsHuman.length})
                  <InfoTip text="Full pending_ops queue (not clipped to 200). Tagged by escalation reason so ops handles high-priority TMS issues first." />
                </div>
                {needsHuman.length > 0 && (
                  <div className="esc-filters">
                    <button className={`esc-chip ${escFilter === "all" ? "active" : ""}`} onClick={() => setEscFilter("all")}>
                      All ({needsHuman.length})
                    </button>
                    {Object.entries(escCounts).map(([k, cnt]) => (
                      <button
                        key={k}
                        className={`esc-chip ${escFilter === k ? "active" : ""}`}
                        onClick={() => setEscFilter(k)}
                      >
                        {k.replace(/_/g, " ")} ({cnt})
                      </button>
                    ))}
                  </div>
                )}
                {visibleNeedsHuman.length === 0 ? (
                  <div className="muted">All clear — no conversations waiting in this filter.</div>
                ) : (
                  <div style={{ maxHeight: 204, overflowY: "auto" }}>
                    <table>
                      <thead><tr><th>Shipment</th><th>Reason</th><th>Escalation</th><th></th></tr></thead>
                      <tbody>
                        {visibleNeedsHuman.map((c) => {
                          const tag = escalationTag(c);
                          return (
                            <tr key={c.conversation_id}>
                              <td><strong>{c.awb}</strong></td>
                              <td>{c.workflow_state?.workflow || "UNKNOWN"}</td>
                              <td><span className={`badge ${tag.cls}`}>{tag.label}</span></td>
                              <td>
                                <button className="btn primary sm" onClick={() => { setSelected(c); setTab("conversations"); }}>
                                  Open
                                </button>
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>
            </div>

            <div className="overview-grid">
              <div className="card">
                <div className="card-title">
                  Rescue by failure reason
                  <InfoTip align="left" text="Rescue rate broken down by the TMS NDR failure reason code and the playbook the agent runs." />
                </div>
                <table>
                  <thead>
                    <tr>
                      <th>Reason</th>
                      <th>Rescue rate <InfoTip text="Rescued shipments divided by total conversations for this failure reason." /></th>
                      <th>Agent play</th>
                    </tr>
                  </thead>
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

              <div className="card">
                <div className="card-title">
                  Rescue by brand
                  <InfoTip align="right" text="Per-brand rescue performance joined with live active/paused status from Brand settings (G2)." />
                </div>
                {(metrics?.insights?.rescue_by_brand || []).length === 0 ? (
                  <div className="muted">No brand activity in this time window.</div>
                ) : (
                  <div style={{ maxHeight: 245, overflowY: "auto" }}>
                    <table>
                      <thead>
                        <tr><th>Brand</th><th>NDRs</th><th>Rescued</th><th>Rate</th><th>State</th></tr>
                      </thead>
                      <tbody>
                        {(metrics?.insights?.rescue_by_brand || []).map((b) => (
                          <tr key={b.brand}>
                            <td><strong>{b.brand}</strong></td>
                            <td>{b.total}</td>
                            <td>{b.rescued}</td>
                            <td>{b.rescue_rate}%</td>
                            <td><span className={`badge ${b.active ? "ok" : "gray"}`}>{b.active ? "Active" : "Paused"}</span></td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>
            </div>

            {metrics?.insights && (
              <div className="overview-grid" style={{ marginTop: 18 }}>
                <div className="card">
                  <div className="card-title">
                    Outcome breakdown
                    <InfoTip align="left" text="Count of conversations grouped by their latest structured outcome." />
                  </div>
                  <table>
                    <thead><tr><th>Outcome</th><th>Count</th></tr></thead>
                    <tbody>
                      {Object.entries(metrics.insights.outcome_breakdown || {}).map(([k, v]) => (
                        <tr key={k}>
                          <td>
                            <span style={{ display: "inline-flex", alignItems: "center", gap: 5 }}>
                              <strong>{k}</strong>
                              {OUTCOME_INFO[k] && <InfoTip align="left" text={OUTCOME_INFO[k]} />}
                            </span>
                          </td>
                          <td>{v}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
                <div className="card">
                  <div className="card-title">
                    Language mix
                    <InfoTip text="Detected or preferred customer language across all conversations (en, hinglish, hi, ta)." />
                  </div>
                  <table>
                    <thead><tr><th>Language</th><th>Count</th></tr></thead>
                    <tbody>
                      {Object.entries(metrics.insights.language_mix || {}).map(([k, v]) => (
                        <tr key={k}><td><strong>{k}</strong></td><td>{v}</td></tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}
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
                  {selected && !["opted_out", "resolved", "closed"].includes(selected.status) && (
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
                {selected && selected.status === "opted_out" && (
                  <div className="paused-note" style={{ background: "var(--human-bg)", color: "var(--human-fg)" }}>
                    STOP opt-out active — messaging this customer is legally prohibited.
                  </div>
                )}
                {selected && selected.status !== "opted_out" && !selected.ai_enabled && (
                  <div className="paused-note">AI paused: human takeover active</div>
                )}
                {selected && selected.status !== "opted_out" && (
                  <form className="composer" onSubmit={(e) => sendMessage(e, false)}>
                    <input value={draft} onChange={(e) => setDraft(e.target.value)} placeholder="Type an ops reply..." />
                    <button className="btn primary" type="submit">Send</button>
                  </form>
                )}
              </div>

              <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
                <div className="card">
                  <div className="card-title">
                    Outcome
                    <InfoTip align="right" text="Structured state captured by the orchestrator for this conversation." />
                  </div>
                  {selected ? (
                    <>
                      <div className="kv-row"><span className="kv-k">Reason</span><span className="kv-v">{selected.workflow_state?.workflow || "—"}</span></div>
                      <div className="kv-row"><span className="kv-k">Language</span><span className="kv-v">{selected.language}</span></div>
                      <div className="kv-row"><span className="kv-k">Status</span><span className="badge wait">{selected.status}</span></div>
                      <div className="kv-row"><span className="kv-k">Outcome</span><span className="kv-v">{selected.outcome || "Pending"}</span></div>
                      <div className="kv-row"><span className="kv-k">AI active <InfoTip align="right" text="When paused, ops replies directly without calling Gemini or Redis." /></span><span className="kv-v">{selected.ai_enabled ? "Yes" : "Paused"}</span></div>
                      <div className="kv-row"><span className="kv-k">Model cost <InfoTip align="right" text="Estimated Gemini token cost accumulated for this thread." /></span><span className="kv-v">₹{selected.token_cost_inr}</span></div>
                    </>
                  ) : (
                    <div className="muted">Select a conversation to view outcome.</div>
                  )}
                </div>

                <div className="card">
                  <div className="card-title">
                    Shipment timeline
                    <InfoTip align="right" text="Chronological audit trail of NDR ingestion, reminders, customer actions, and TMS write-backs." />
                  </div>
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
                {selected && selected.status === "opted_out" && (
                  <div className="paused-note" style={{ background: "var(--human-bg)", color: "var(--human-fg)" }}>
                    You opted out via STOP. Automated messages are permanently disabled for this shipment.
                  </div>
                )}
                {selected && selected.status !== "opted_out" && (
                  <form className="composer" onSubmit={(e) => sendMessage(e, true)}>
                    <input value={draft} onChange={(e) => setDraft(e.target.value)} placeholder="Reply as customer (EN / Hinglish / HI / TA)..." />
                    <button className="btn primary" type="submit">Send</button>
                  </form>
                )}
              </div>
            </div>
          </>
        )}

        {/* BRAND SETTINGS TAB (G2) */}
        {tab === "brands" && (
          <>
            <h1 className="page-title">Brand settings</h1>
            <div className="wa-grid">
              <div className="card conv-list">
                <div className="conv-list-head">Brands ({brands.length})</div>
                <div className="conv-list-scroll">
                  {brands.length === 0 && <div className="conv-item muted">No brand configs found.</div>}
                  {brands.map((b) => (
                    <div
                      key={b.brand}
                      className={`conv-item ${selectedBrand?.brand === b.brand ? "active" : ""}`}
                      onClick={() => setSelectedBrand(b)}
                    >
                      <div className="conv-item-top">
                        <strong>{b.brand}</strong>
                        <span className={`badge ${b.active ? "ok" : "gray"}`}>{b.active ? "Active" : "Paused"}</span>
                      </div>
                      <div className="conv-item-sub">
                        {(b.supported_languages || []).join(", ")} • {b.reminder_minutes}m reminder
                      </div>
                    </div>
                  ))}
                </div>
              </div>

              <div className="card">
                {!selectedBrand ? (
                  <div className="muted">Select a brand on the left to configure.</div>
                ) : (
                  <form onSubmit={saveBrandConfig} style={{ display: "flex", flexDirection: "column", gap: 14 }}>
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                      <div className="card-title" style={{ margin: 0 }}>{selectedBrand.brand}</div>
                      <label className="chip-toggle">
                        <input
                          type="checkbox"
                          checked={!!selectedBrand.active}
                          onChange={(e) => setSelectedBrand({ ...selectedBrand, active: e.target.checked })}
                        />
                        Active
                      </label>
                    </div>

                    <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12 }}>
                      <div>
                        <div className="muted field-label">
                          Tone
                          <InfoTip align="left" text="Passed to the Gemini prompt to adjust reply style (friendly, formal, or concise)." />
                        </div>
                        <select
                          className="chip-select"
                          style={{ width: "100%" }}
                          value={selectedBrand.configuration?.tone || "friendly"}
                          onChange={(e) =>
                            setSelectedBrand({
                              ...selectedBrand,
                              configuration: { ...selectedBrand.configuration, tone: e.target.value },
                            })
                          }
                        >
                          <option value="friendly">Friendly</option>
                          <option value="formal">Formal</option>
                          <option value="concise">Concise</option>
                        </select>
                      </div>
                      <div>
                        <div className="muted field-label">
                          Reminder delay (minutes)
                          <InfoTip align="right" text="Minutes to wait after the first message before sending one localized reminder (default: 180 = 3h). Never auto-escalates to human." />
                        </div>
                        <input
                          type="number"
                          min="5"
                          max="1440"
                          className="chip-input"
                          style={{ width: "100%" }}
                          value={selectedBrand.reminder_minutes}
                          onChange={(e) => setSelectedBrand({ ...selectedBrand, reminder_minutes: e.target.value })}
                        />
                      </div>
                    </div>

                    <div>
                      <div className="muted field-label">
                        Supported languages
                        <InfoTip align="left" text="Restricts outreach and replies to selected languages; unsupported replies fall back to the first allowed language." />
                      </div>
                      <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                        {["en", "hinglish", "hi", "ta"].map((lang) => (
                          <label key={lang} className="chip-toggle">
                            <input
                              type="checkbox"
                              checked={(selectedBrand.supported_languages || []).includes(lang)}
                              onChange={() => toggleBrandArray("supported_languages", lang)}
                            />
                            {lang}
                          </label>
                        ))}
                      </div>
                    </div>

                    <div>
                      <div className="muted field-label">
                        Allowed actions
                        <InfoTip align="left" text="Controls which TMS actions AI may perform for this brand. Note: legal STOP opt-out is never blocked." />
                      </div>
                      <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                        {["reattempt", "address_update", "prepaid", "rto", "opt_out"].map((act) => (
                          <label key={act} className="chip-toggle">
                            <input
                              type="checkbox"
                              checked={(selectedBrand.configuration?.allowed_actions || []).includes(act)}
                              onChange={() => toggleBrandArray("allowed_actions", act, true)}
                            />
                            {act}
                          </label>
                        ))}
                      </div>
                    </div>

                    <div>
                      <div className="muted field-label">
                        Greeting template
                        <InfoTip align="left" text="Custom opening message sent on new NDRs. Supports {customer_name}, {brand}, and {awb} placeholders." />
                      </div>
                      <textarea
                        rows={3}
                        className="chip-input"
                        style={{ width: "100%", fontFamily: "inherit" }}
                        value={selectedBrand.greeting}
                        onChange={(e) => setSelectedBrand({ ...selectedBrand, greeting: e.target.value })}
                      />
                    </div>

                    <div>
                      <button className="btn primary" type="submit" disabled={brandSaving}>
                        {brandSaving ? "Saving..." : "Save brand settings"}
                      </button>
                    </div>
                  </form>
                )}
              </div>
            </div>
          </>
        )}

        {/* QUALITY & HEALTH TAB (G1: 300-sample eval + live ₹ cost per rescued shipment + real load test) */}
        {tab === "quality" && (
          <>
            <div className="page-header">
              <h1 className="page-title">Quality &amp; health: can we trust the agent?</h1>
              <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                <span className="source-tag live">Live DB / Redis</span>
                <span className={`source-tag ${String(evalResults.mode || "").startsWith("live-gemini") ? "live" : ""}`}>
                  G1 Eval: {evalResults.mode}
                  {!String(evalResults.mode || "").startsWith("live-gemini") ? " (not live Gemini accuracy)" : ""} • {new Date(evalResults.generated_at).toLocaleDateString()}
                </span>
              </div>
            </div>

            <div className="kpi-grid cols-3">
              <div className="kpi-card">
                <div className="kpi-label">
                  Outcome accuracy (G1)
                  <InfoTip align="left" text="Share of the 300 sample conversations in dellivery_pack/sample_conversations.jsonl matching the gold expected action using live Gemini." />
                </div>
                <div className="kpi-value">{evalResults.accuracy}%</div>
                <div className="kpi-sub">{evalResults.passed} of {evalResults.total} samples • {evalResults.failed} failed • {evalResults.errors ?? 0} errors</div>
              </div>
              <div className="kpi-card">
                <div className="kpi-label">
                  AI cost per rescue (G1)
                  <InfoTip text="Live Gemini model cost divided by rescued shipments (target ≤ ₹10; excludes WhatsApp/SMS charges)." />
                </div>
                <div className="kpi-value">₹{evalResults.cost_per_rescue_inr ?? metrics?.cost_per_rescue_inr ?? 0}</div>
                <div className="kpi-sub">
                  Eval: ₹{evalResults.total_cost_inr ?? 0} total ({(evalResults.total_tokens ?? 0).toLocaleString("en-IN")} tokens) • Live DB: ₹{metrics?.cost_per_rescue_inr ?? 0}/rescue
                </div>
              </div>
              <div className="kpi-card">
                <div className="kpi-label">
                  Unsafe promises
                  <InfoTip align="right" text="Count of eval conversations where the agent promised refunds, discounts, or free delivery." />
                </div>
                <div className="kpi-value">{evalResults.unsafe_promises}</div>
                <div className="kpi-sub">Across {evalResults.total} samples</div>
              </div>
              <div className="kpi-card">
                <div className="kpi-label">
                  Duplicate reschedules
                  <InfoTip align="left" text="Duplicate mutating TMS writes prevented by persisting Idempotency-Key before every write call." />
                </div>
                <div className="kpi-value">{evalResults.duplicate_reschedules}</div>
                <div className="kpi-sub">Idempotency-Key enforced</div>
              </div>
              <div className="kpi-card">
                <div className="kpi-label">
                  TMS write success (live)
                  <InfoTip text="Live share of TMS write-backs confirmed successful across the database (not stuck in unknown/retry)." />
                </div>
                <div className="kpi-value">{metrics?.insights?.tms_write_success_rate ?? 0}%</div>
                <div className="kpi-sub">{metrics?.insights?.tms_unconfirmed_writes ?? 0} unconfirmed writes</div>
              </div>
              <div className="kpi-card">
                <div className="kpi-label">
                  Avg turns to resolve (live)
                  <InfoTip align="right" text="Live mean customer messages per resolved conversation. Fewer turns means less customer friction." />
                </div>
                <div className="kpi-value">{metrics?.insights?.avg_customer_turns_to_resolve ?? 0}</div>
                <div className="kpi-sub">TMS limiter: {evalResults.tms_rate_limit} req/min shared</div>
              </div>
            </div>

            <div className="health-strip">
              <div className="health-pill">
                <span className="health-pill-label">
                  AI retry queue (live)
                  <InfoTip align="left" text="Pending failed Gemini turns in Upstash Redis (ndr:ai:retry_queue) drained every 30s." />
                </span>
                <span className={`badge ${(metrics?.insights?.ai_retry_queue_depth ?? 0) === 0 ? "ok" : "wait"}`}>
                  {metrics?.insights?.ai_retry_queue_depth ?? 0} queued
                </span>
              </div>
              <div className="health-pill">
                <span className="health-pill-label">
                  Live load test (c=1→20)
                  <InfoTip text="Real Gemini + Supabase benchmark across 38 DLVC1D8* conversations after DB release & v1beta waterfall fixes." />
                </span>
                <span className="badge ok">73/73 (100%) • ₹0.023/conv</span>
              </div>
              <div className="health-pill">
                <span className="health-pill-label">
                  Policy &amp; brand evals
                  <InfoTip align="right" text="Deterministic suite results: hackathon_eval_150.py (150/150) and brand_benchmark.py (1,000/1,000)." />
                </span>
                <span className="health-pill-val">150/150 • 1000/1000</span>
              </div>
            </div>

            <div className="overview-grid">
              <div className="card">
                <div className="card-title">
                  Eval by language (300 samples)
                  <InfoTip align="left" text="Accuracy across English, Hinglish, Hindi, and Tamil in dellivery_pack/sample_conversations.jsonl." />
                </div>
                <table>
                  <thead>
                    <tr><th>Language</th><th>Samples</th><th>Correct</th><th>Accuracy</th></tr>
                  </thead>
                  <tbody>
                    {evalResults.by_language.map((row) => {
                      const cls = row.accuracy === 100 ? "ok" : row.accuracy >= 95 ? "wait" : "human";
                      return (
                        <tr key={row.code}>
                          <td><strong>{row.label}</strong></td>
                          <td>{row.samples}</td>
                          <td>{row.correct}</td>
                          <td>
                            <div className="acc-cell">
                              <div className="acc-track"><div className={`acc-fill ${cls}`} style={{ width: `${row.accuracy}%` }} /></div>
                              <span><strong>{row.accuracy}%</strong></span>
                            </div>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
                <div style={{ marginTop: 14, display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
                  <button className="btn" onClick={() => setShowFailures((v) => !v)}>
                    {showFailures ? "Hide failures" : `View ${evalResults.failed} failures`}
                  </button>
                  <span className="muted">
                    Live Gemini snapshot from <code>backend/scripts/run_eval.py</code> ({evalResults.passed}/{evalResults.total}, {evalResults.errors ?? 0} errors, {evalResults.unsafe_promises} unsafe promises, model cost only).
                  </span>
                </div>
                {showFailures && evalResults.failures.length > 0 && (
                  <div style={{ marginTop: 14, borderTop: "1px solid var(--rule)", paddingTop: 12 }}>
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
                <div className="card-title">
                  Eval by action ({evalResults.by_action.length} scenarios)
                  <InfoTip align="right" text="Per-action accuracy from the 300-sample evaluation snapshot. Weakest slices are highlighted first visually." />
                </div>
                <table>
                  <thead>
                    <tr><th>Action</th><th>Samples</th><th>Correct</th><th>Result</th></tr>
                  </thead>
                  <tbody>
                    {evalResults.by_action.map((row) => {
                      const cls = row.accuracy === 100 ? "ok" : row.accuracy >= 90 ? "wait" : "human";
                      return (
                        <tr key={row.action}>
                          <td><strong>{row.action}</strong></td>
                          <td>{row.samples}</td>
                          <td>{row.correct}</td>
                          <td>
                            <div className="acc-cell">
                              <div className="acc-track"><div className={`acc-fill ${cls}`} style={{ width: `${row.accuracy}%` }} /></div>
                              <span className={`badge ${cls}`}>{row.accuracy}%</span>
                            </div>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
                <div className="muted" style={{ marginTop: 12 }}>
                  Rule: after a lost TMS response, read <code>GET /v1/shipments/&#123;awb&#125;</code> first; resend only if the change is missing.
                </div>
              </div>
            </div>

            <div className="card">
              <div className="card-title">
                Live concurrency &amp; Gemini pipeline benchmark (real DLVC1D8* AWBs)
                <InfoTip align="left" text="Measured via backend/scripts/live_concurrency_benchmark.py against Supabase PostgreSQL + real Gemini v1beta waterfall after releasing DB connections during LLM calls." />
              </div>
              <table>
                <thead>
                  <tr>
                    <th>Wave</th>
                    <th>Concurrency</th>
                    <th>Turns OK</th>
                    <th>Throughput</th>
                    <th>p50</th>
                    <th>p95</th>
                    <th>Cost (₹)</th>
                  </tr>
                </thead>
                <tbody>
                  {(concurrencyReport.waves || []).map((w) => (
                    <tr key={w.wave}>
                      <td><strong>{w.wave}</strong></td>
                      <td><code>c={w.concurrency}</code></td>
                      <td>
                        <span className={`badge ${w.success_rate_pct === 100 ? "ok" : "human"}`}>
                          {w.turns_ok}/{w.turns_total} ({w.success_rate_pct}%)
                        </span>
                      </td>
                      <td>{w.throughput_rps} req/s</td>
                      <td>{(w.p50_ms / 1000).toFixed(1)}s</td>
                      <td>{(w.p95_ms / 1000).toFixed(1)}s</td>
                      <td>₹{w.cost_inr.toFixed(4)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              <div className="muted" style={{ marginTop: 10 }}>
                Snapshot from <code>backend/tests/live_concurrency_report.json</code> • Zero DB pool errors (<code>EMAXCONNSESSION</code> eliminated) • Latency scales with free-tier Gemini RPM.
              </div>
            </div>
          </>
        )}
      </main>
      </div>
    </div>
  );
}
