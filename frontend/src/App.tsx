import { useCallback, useEffect, useRef, useState } from "react";
import { AlertTriangle, ChevronLeft, Copy, Menu, RefreshCw, X } from "lucide-react";
import {
  ApiError,
  fetchClusters,
  fetchSession,
  fetchVolumeDetail,
  fetchVolumes,
  queueVolumeBackup,
} from "./api";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Badge, type BadgeProps } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Select } from "@/components/ui/select";
import { cn } from "@/lib/utils";
import type {
  ClusterSummary,
  SessionInfo,
  VolumeDetailResponse,
  VolumeFilters,
  VolumeItem,
  VolumesResponse,
} from "./types";

const DEFAULT_FILTERS: VolumeFilters = {
  cluster_id: "",
  q: "",
  state: "all",
  coverage: "all",
  bootable: "all",
  sort: "name_asc",
  page: 1,
};

function statusBadgeVariant(status: string): BadgeProps["variant"] {
  const s = (status || "").toLowerCase();
  if (s === "available") return "success";
  if (s === "in-use") return "info";
  if (s.includes("error")) return "destructive";
  if (
    [
      "creating",
      "running",
      "pending",
      "queued",
      "restoring",
      "restoring-backup",
      "maintenance",
      "reserved",
      "attaching",
      "detaching",
      "backing-up",
    ].includes(s)
  ) {
    return "warning";
  }
  return "muted";
}

function formatSize(sizeGib: number | null): string {
  if (sizeGib === null || sizeGib === undefined) return "N/A";
  return `${sizeGib} GiB`;
}

export function App() {
  const [session, setSession] = useState<SessionInfo | null>(null);
  const [clusters, setClusters] = useState<ClusterSummary[]>([]);
  const [filters, setFilters] = useState<VolumeFilters>(DEFAULT_FILTERS);
  const [searchDraft, setSearchDraft] = useState("");
  const [data, setData] = useState<VolumesResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [sessionExpired, setSessionExpired] = useState(false);
  const [selectedVolume, setSelectedVolume] = useState<VolumeItem | null>(null);
  const [detail, setDetail] = useState<VolumeDetailResponse | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [copyStatus, setCopyStatus] = useState<{ text: string; error: boolean } | null>(null);
  const [flash, setFlash] = useState<{ tone: "success" | "error" | "info"; text: string } | null>(null);
  const [backupModes, setBackupModes] = useState<Record<string, "full" | "incremental" | "automatic">>({});
  const [submittingKey, setSubmittingKey] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [collapsed, setCollapsed] = useState(false);
  const inventoryAbort = useRef<AbortController | null>(null);
  const detailAbort = useRef<AbortController | null>(null);

  useEffect(() => {
    let active = true;
    (async () => {
      try {
        const [sess, clusterList] = await Promise.all([fetchSession(), fetchClusters()]);
        if (!active) return;
        setSession(sess);
        setClusters(clusterList);
      } catch (err) {
        if (!active) return;
        if (err instanceof ApiError && err.status === 401) {
          setSessionExpired(true);
        } else {
          setError(err instanceof Error ? err.message : "Failed to load session.");
        }
        setLoading(false);
      }
    })();
    return () => {
      active = false;
    };
  }, []);

  const loadInventory = useCallback(async (nextFilters: VolumeFilters) => {
    if (inventoryAbort.current) inventoryAbort.current.abort();
    const controller = new AbortController();
    inventoryAbort.current = controller;
    setLoading(true);
    setError(null);
    try {
      const resp = await fetchVolumes(nextFilters, controller.signal);
      if (inventoryAbort.current !== controller) return;
      setData(resp);
      setSelectedVolume((prev) => {
        if (prev && resp.items.some((v) => v.id === prev.id && v.cluster_id === prev.cluster_id)) {
          return resp.items.find((v) => v.id === prev.id && v.cluster_id === prev.cluster_id) || null;
        }
        return resp.items[0] || null;
      });
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") return;
      if (err instanceof ApiError && err.status === 401) {
        setSessionExpired(true);
      } else {
        setError(err instanceof Error ? err.message : "Failed to load volumes.");
      }
    } finally {
      if (inventoryAbort.current === controller) {
        setLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    if (!session) return;
    loadInventory(filters);
  }, [session, filters, loadInventory]);

  useEffect(() => {
    if (!selectedVolume || !session) {
      setDetail(null);
      return;
    }
    if (detailAbort.current) detailAbort.current.abort();
    const controller = new AbortController();
    detailAbort.current = controller;
    setDetailLoading(true);
    setCopyStatus(null);
    (async () => {
      try {
        const resp = await fetchVolumeDetail(
          selectedVolume.cluster_id,
          selectedVolume.id,
          controller.signal,
        );
        if (detailAbort.current === controller) {
          setDetail(resp);
        }
      } catch (err) {
        if (err instanceof DOMException && err.name === "AbortError") return;
        if (err instanceof ApiError && err.status === 401) {
          setSessionExpired(true);
        }
      } finally {
        if (detailAbort.current === controller) {
          setDetailLoading(false);
        }
      }
    })();
  }, [selectedVolume, session]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && drawerOpen) {
        setDrawerOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [drawerOpen]);

  useEffect(() => {
    document.documentElement.classList.toggle("sidebar-collapsed", collapsed);
    document.body.classList.toggle("drawer-open", drawerOpen);
    return () => {
      document.documentElement.classList.remove("sidebar-collapsed");
      document.body.classList.remove("drawer-open");
    };
  }, [collapsed, drawerOpen]);

  const canBackup = session?.user.role === "admin" || session?.user.role === "operator";
  const isAdmin = session?.user.role === "admin";
  const defaultMode = session?.default_backup_mode || "full";

  const handleApplyFilters = (event: React.FormEvent) => {
    event.preventDefault();
    setFilters((prev) => ({ ...prev, q: searchDraft, page: 1 }));
  };

  const handleReset = () => {
    setSearchDraft("");
    setFilters(DEFAULT_FILTERS);
  };

  const handleRetryCluster = (clusterId: number) => {
    setFilters((prev) => ({ ...prev, cluster_id: String(clusterId), page: 1 }));
  };

  const handleQueueBackup = async (vol: VolumeItem) => {
    if (!session || !canBackup) return;
    const key = `${vol.cluster_id}:${vol.id}`;
    const mode = backupModes[key] || defaultMode;
    setSubmittingKey(key);
    setFlash(null);
    try {
      const res = await queueVolumeBackup(session.csrf_token, {
        cluster_id: vol.cluster_id,
        volume_id: vol.id,
        volume_name: vol.name || vol.id,
        backup_mode: mode,
      });
      if (res.created) {
        setFlash({
          tone: "success",
          text: `${mode[0].toUpperCase()}${mode.slice(1)} backup queued for ${vol.display_name} on ${vol.cluster_name} (task #${res.task_id}).`,
        });
      } else {
        setFlash({
          tone: "info",
          text: res.message || `An equivalent backup task already exists (task #${res.task_id}).`,
        });
      }
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setSessionExpired(true);
      } else {
        setFlash({ tone: "error", text: err instanceof Error ? err.message : "Failed to queue backup." });
      }
    } finally {
      setSubmittingKey(null);
    }
  };

  const handleCopyId = async (volumeId: string) => {
    try {
      await navigator.clipboard.writeText(volumeId);
      setCopyStatus({ text: "Volume ID copied to clipboard.", error: false });
    } catch {
      setCopyStatus({ text: "Copy failed. Select and copy the Volume ID manually.", error: true });
    }
  };

  if (sessionExpired) {
    return (
      <div className="auth-container">
        <Alert variant="destructive" role="alert">
          <AlertDescription>
            <p><strong>Session expired.</strong> Sign in again to access Volume Inventory.</p>
          </AlertDescription>
          <Button asChild>
            <a href="/login">Sign in</a>
          </Button>
        </Alert>
      </div>
    );
  }

  return (
    <div className="app-shell">
      <div
        className="drawer-backdrop"
        hidden={!drawerOpen}
        onClick={() => setDrawerOpen(false)}
      />
      <aside className="sidebar" id="sidebar-nav" aria-label="Primary navigation">
        <div className="sidebar-head">
          <a href="/dashboard" className="brand">
            <svg className="brand-mark" aria-hidden="true" viewBox="0 0 24 24" fill="none">
              <rect x="2.5" y="4.5" width="8.5" height="15" rx="2.2" stroke="#60a5fa" strokeWidth="2" />
              <rect x="13" y="4.5" width="8.5" height="15" rx="2.2" stroke="#38bdf8" strokeWidth="2" />
              <path d="M6.8 12h10.4m-2.7-2.6L17.2 12l-2.7 2.6" stroke="#f8fafc" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" />
            </svg>
            <span className="brand-text">
              <span className="brand-name">ops-dras</span>
              <span className="brand-sub">Disaster Recovery</span>
            </span>
          </a>
          <button
            type="button"
            className="collapse-btn"
            aria-expanded={!collapsed}
            aria-controls="sidebar-nav"
            aria-label={collapsed ? "Expand sidebar" : "Collapse sidebar"}
            onClick={() => setCollapsed((v) => !v)}
          >
            <ChevronLeft className="ico ico-sm ui-icon" aria-hidden="true" />
          </button>
          <button
            type="button"
            className="drawer-close"
            aria-label="Close navigation menu"
            onClick={() => setDrawerOpen(false)}
          >
            <X className="ico ico-sm ui-icon" aria-hidden="true" />
            <span>Close</span>
          </button>
        </div>
        <nav id="main-nav" aria-label="Main">
          <div className="nav-group">
            <div className="nav-group-label">Overview</div>
            <ul className="nav-list">
              <li><a className="nav-item" href="/dashboard"><span className="nav-item-label">Dashboard</span></a></li>
              <li><a className="nav-item" href="/app/volumes" aria-current="page"><span className="nav-item-label">Volume Inventory</span></a></li>
            </ul>
          </div>
          <div className="nav-group">
            <div className="nav-group-label">Protection</div>
            <ul className="nav-list">
              <li><a className="nav-item" href="/backups"><span className="nav-item-label">Backups</span></a></li>
              <li><a className="nav-item" href="/protection?tab=backup"><span className="nav-item-label">Create Backup</span></a></li>
              <li><a className="nav-item" href="/protection?tab=restore"><span className="nav-item-label">Recovery</span></a></li>
              <li><a className="nav-item" href="/backup-policies"><span className="nav-item-label">Policies</span></a></li>
            </ul>
          </div>
          <div className="nav-group">
            <div className="nav-group-label">Disaster Recovery</div>
            <ul className="nav-list">
              <li><a className="nav-item" href="/topology"><span className="nav-item-label">DR Topology</span></a></li>
            </ul>
          </div>
          <div className="nav-group">
            <div className="nav-group-label">Operations</div>
            <ul className="nav-list">
              <li><a className="nav-item" href="/tasks"><span className="nav-item-label">Tasks</span></a></li>
            </ul>
          </div>
          <div className="nav-group">
            <div className="nav-group-label">System</div>
            <ul className="nav-list">
              <li><a className="nav-item" href="/clusters"><span className="nav-item-label">Clusters</span></a></li>
              {isAdmin && (
                <li><a className="nav-item" href="/admin"><span className="nav-item-label">Administration</span></a></li>
              )}
            </ul>
          </div>
        </nav>
        {session && (
          <div className="sidebar-foot">
            <a className="sidebar-user" href="/account">
              <span className={`sidebar-avatar avatar-tone-${session.user.avatar_tone}`} aria-hidden="true">
                {session.user.initials}
              </span>
              <span className="sidebar-user-meta">
                <strong>{session.user.display_name}</strong>
                <span className="sidebar-role">{session.user.role}</span>
              </span>
            </a>
            <a className="sidebar-logout" href="/logout" aria-label="Log out">
              <span className="sidebar-logout-label">Log out</span>
            </a>
          </div>
        )}
      </aside>

      <div className="workspace">
        <header className="topbar">
          <div className="topbar-left">
            <Button
              type="button"
              variant="secondary"
              size="sm"
              className="min-[1080px]:hidden"
              aria-expanded={drawerOpen}
              aria-controls="sidebar-nav"
              onClick={() => setDrawerOpen(true)}
            >
              <Menu className="h-4 w-4 ui-icon" aria-hidden="true" />
              <span>Menu</span>
            </Button>
            <nav className="crumb" aria-label="Breadcrumb">
              <span>Overview</span>
              <span aria-hidden="true">/</span>
              <span aria-current="page"><strong>Volume Inventory</strong></span>
            </nav>
          </div>
          <div className="topbar-right">
            <Button variant="secondary" size="xs" asChild>
              <a href="/volumes">Classic view</a>
            </Button>
          </div>
        </header>

        <main className="container" id="main">
          {flash && (
            <div className="mb-4">
              <Alert
                variant={flash.tone === "error" ? "destructive" : flash.tone === "success" ? "success" : "info"}
                role={flash.tone === "error" ? "alert" : "status"}
                aria-live={flash.tone === "error" ? "assertive" : "polite"}
              >
                <AlertDescription>{flash.text}</AlertDescription>
              </Alert>
            </div>
          )}

          <div className="vol-page-head">
            <div>
              <h1>Volume Inventory</h1>
              <p className="muted small">
                {data && data.total_clusters > 0
                  ? `${filters.cluster_id ? "Selected cluster" : "All clusters"} (${data.responded_clusters}/${data.total_clusters} responded) · Updated ${data.fetched_at_utc}`
                  : "Browse live volumes across all permitted clusters."}
              </p>
            </div>
            {data && !data.all_failed && (
              <nav className="vol-coverage-tabs" aria-label="Backup coverage filter">
                {(["all", "with_backup", "without_backup"] as const).map((cov) => {
                  const label =
                    cov === "all"
                      ? `All (${data.coverage_counts.all})`
                      : cov === "with_backup"
                        ? `With backup (${data.coverage_counts.with_backup})`
                        : `Without backup (${data.coverage_counts.without_backup})`;
                  return (
                    <button
                      key={cov}
                      type="button"
                      className={cn("vol-cov-tab", filters.coverage === cov && "is-active")}
                      aria-pressed={filters.coverage === cov}
                      onClick={() => setFilters((prev) => ({ ...prev, coverage: cov, page: 1 }))}
                    >
                      {label}
                    </button>
                  );
                })}
              </nav>
            )}
          </div>

          {error && (
            <Alert variant="destructive" className="mb-4" role="alert">
              <AlertDescription className="flex items-start gap-2">
                <AlertTriangle className="mt-0.5 h-4 w-4 text-bad ui-icon" aria-hidden="true" />
                <p>{error}</p>
              </AlertDescription>
              <Button type="button" variant="secondary" size="xs" onClick={() => loadInventory(filters)}>
                <RefreshCw className="h-3.5 w-3.5 ui-icon" aria-hidden="true" />
                Retry
              </Button>
            </Alert>
          )}

          {data?.partial && (
            <Alert variant="warning" className="mb-4" role="status" aria-live="polite">
              <AlertDescription>
                <p className="text-wait">
                  <strong>Partial results:</strong> Showing volumes from {data.responded_clusters} of {data.total_clusters} clusters.
                </p>
                <ul className="vol-cluster-error-list">
                  {data.cluster_statuses
                    .filter((cs) => !cs.ok)
                    .map((cs) => (
                      <li key={cs.cluster_id}>
                        <span><strong>{cs.cluster_name}:</strong> {cs.error_summary}</span>
                        <Button
                          type="button"
                          variant="secondary"
                          size="xs"
                          onClick={() => handleRetryCluster(cs.cluster_id)}
                        >
                          Retry cluster
                        </Button>
                      </li>
                    ))}
                </ul>
              </AlertDescription>
              <Button type="button" variant="secondary" size="xs" onClick={() => loadInventory(filters)}>
                Retry all
              </Button>
            </Alert>
          )}

          {data?.all_failed && data.error && (
            <Alert variant="destructive" className="mb-4" role="alert">
              <AlertDescription className="text-bad">{data.error}</AlertDescription>
              <Button type="button" variant="secondary" size="xs" onClick={() => loadInventory(filters)}>
                Retry all
              </Button>
            </Alert>
          )}

          <div className="vol-layout">
            <Card className="vol-list-card p-0" aria-label="Volume inventory list">
              <form className="vol-toolbar vol-toolbar-extended" onSubmit={handleApplyFilters}>
                <div className="field vol-search-field">
                  <label className="f" htmlFor="hy-search-q">Search name, ID, or cluster</label>
                  <Input
                    id="hy-search-q"
                    type="search"
                    value={searchDraft}
                    onChange={(e) => setSearchDraft(e.target.value)}
                    placeholder="e.g. db-primary"
                  />
                </div>
                <div className="field">
                  <label className="f" htmlFor="hy-cluster">Cluster</label>
                  <Select
                    id="hy-cluster"
                    value={filters.cluster_id}
                    onChange={(e) => setFilters((prev) => ({ ...prev, cluster_id: e.target.value, page: 1 }))}
                  >
                    <option value="">All clusters</option>
                    {clusters.map((c) => (
                      <option key={c.id} value={String(c.id)}>{c.name}</option>
                    ))}
                  </Select>
                </div>
                <div className="field">
                  <label className="f" htmlFor="hy-state">State</label>
                  <Select
                    id="hy-state"
                    value={filters.state}
                    onChange={(e) => setFilters((prev) => ({ ...prev, state: e.target.value, page: 1 }))}
                  >
                    <option value="all">All states</option>
                    {(data?.available_states || []).map((st) => (
                      <option key={st} value={st}>{st}</option>
                    ))}
                  </Select>
                </div>
                <div className="field">
                  <label className="f" htmlFor="hy-bootable">Bootable</label>
                  <Select
                    id="hy-bootable"
                    value={filters.bootable}
                    onChange={(e) =>
                      setFilters((prev) => ({ ...prev, bootable: e.target.value as VolumeFilters["bootable"], page: 1 }))
                    }
                  >
                    <option value="all">All types</option>
                    <option value="true">Bootable only</option>
                    <option value="false">Data only</option>
                  </Select>
                </div>
                <div className="field">
                  <label className="f" htmlFor="hy-sort">Sort</label>
                  <Select
                    id="hy-sort"
                    value={filters.sort}
                    onChange={(e) =>
                      setFilters((prev) => ({ ...prev, sort: e.target.value as VolumeFilters["sort"], page: 1 }))
                    }
                  >
                    <option value="name_asc">Name (A-Z)</option>
                    <option value="name_desc">Name (Z-A)</option>
                    <option value="size_desc">Size (largest)</option>
                    <option value="size_asc">Size (smallest)</option>
                    <option value="cluster_asc">Cluster (A-Z)</option>
                    <option value="last_backup_desc">Newest backup</option>
                  </Select>
                </div>
                <div className="vol-toolbar-actions">
                  <Button type="submit" variant="secondary">Apply</Button>
                  <Button type="button" variant="secondary" onClick={handleReset}>Reset</Button>
                </div>
              </form>

              {loading && (
                <div className="empty-box" role="status" aria-live="polite">
                  <p className="muted">Loading volumes from permitted clusters...</p>
                </div>
              )}

              {!loading && data && data.items.length === 0 && (
                <div className="empty-box">
                  <p className="muted">No volumes match the current filters.</p>
                  <Button type="button" variant="secondary" onClick={handleReset}>Clear filters</Button>
                </div>
              )}

              {!loading && data && data.items.length > 0 && (
                <>
                  <div className="vol-scope-bar">
                    <span className="muted small">{data.total_volumes} volume{data.total_volumes === 1 ? "" : "s"} shown</span>
                    <ul className="vol-cluster-pills" aria-label="Cluster fetch status">
                      {data.cluster_statuses.map((cs) => (
                        <li key={cs.cluster_id}>
                          <Badge variant={cs.ok ? "success" : "destructive"}>
                            {cs.cluster_name} ({cs.ok ? cs.volume_count : "error"})
                          </Badge>
                        </li>
                      ))}
                    </ul>
                  </div>

                  <div className="vol-list-head" aria-hidden="true">
                    <span>Volume</span>
                    <span>Size</span>
                    <span>State</span>
                    <span>Backup record</span>
                    <span>Action</span>
                  </div>
                  <ul className="vol-rows">
                    {data.items.map((vol) => {
                      const key = `${vol.cluster_id}:${vol.id}`;
                      const isSelected = selectedVolume?.id === vol.id && selectedVolume?.cluster_id === vol.cluster_id;
                      return (
                        <li key={key} className={cn("vol-row", isSelected && "is-selected")}>
                          <div className="vol-cell vol-cell-name">
                            <button
                              type="button"
                              className="vol-name-link vol-name-btn"
                              onClick={() => setSelectedVolume(vol)}
                            >
                              {vol.display_name}
                            </button>
                            <span className="vol-sub muted small">
                              <span className="vol-cluster-tag">{vol.cluster_name}</span> &middot;{" "}
                              <code title={vol.id}>{vol.id.slice(0, 12)}...</code>
                              {vol.bootable ? " · bootable" : ""}
                            </span>
                          </div>
                          <div className="vol-cell vol-cell-size">
                            <span className="vol-m-label">Size</span>
                            <span>{formatSize(vol.size_gib)}</span>
                          </div>
                          <div className="vol-cell vol-cell-status">
                            <span className="vol-m-label">State</span>
                            <Badge variant={statusBadgeVariant(vol.status)}>{vol.status}</Badge>
                          </div>
                          <div className="vol-cell vol-cell-record">
                            <span className="vol-m-label">Backup record</span>
                            {vol.backup_count > 0 ? (
                              <>
                                <span className="st ok">{vol.backup_count} successful</span>
                                {vol.last_succeeded_at && <span className="vol-last-sub muted small">{vol.last_succeeded_at}</span>}
                              </>
                            ) : (
                              <span className="st off">None recorded</span>
                            )}
                          </div>
                          <div className="vol-cell vol-cell-action">
                            {canBackup ? (
                              <div className="vol-backup-form">
                                <Select
                                  className="min-h-[30px] w-auto text-[13px]"
                                  aria-label={`Backup type for ${vol.display_name}`}
                                  value={backupModes[key] || defaultMode}
                                  onChange={(e) =>
                                    setBackupModes((prev) => ({
                                      ...prev,
                                      [key]: e.target.value as "full" | "incremental" | "automatic",
                                    }))
                                  }
                                >
                                  <option value="full">Full</option>
                                  <option value="incremental">Incremental</option>
                                  <option value="automatic">Automatic</option>
                                </Select>
                                <Button
                                  type="button"
                                  size="xs"
                                  disabled={submittingKey === key}
                                  onClick={() => handleQueueBackup(vol)}
                                >
                                  {submittingKey === key ? "Queuing..." : "Backup"}
                                </Button>
                              </div>
                            ) : (
                              <span className="muted small">Read only</span>
                            )}
                          </div>
                        </li>
                      );
                    })}
                  </ul>

                  {data.total_pages > 1 && (
                    <nav className="pagination" aria-label="Volume pages">
                      <Button
                        type="button"
                        variant="secondary"
                        disabled={data.page <= 1}
                        onClick={() => setFilters((prev) => ({ ...prev, page: Math.max(1, prev.page - 1) }))}
                      >
                        Previous
                      </Button>
                      <span className="muted small">Page {data.page} of {data.total_pages}</span>
                      <Button
                        type="button"
                        variant="secondary"
                        disabled={data.page >= data.total_pages}
                        onClick={() => setFilters((prev) => ({ ...prev, page: Math.min(data.total_pages, prev.page + 1) }))}
                      >
                        Next
                      </Button>
                    </nav>
                  )}
                </>
              )}
            </Card>

            {selectedVolume && (
              <Card className="vol-drilldown" role="complementary" aria-labelledby="hy-drilldown-heading">
                <div className="vol-drill-top">
                  <span className="muted small">Volume drilldown</span>
                  <Badge variant={selectedVolume.backup_count > 0 ? "success" : "muted"}>
                    {selectedVolume.backup_count > 0
                      ? `${selectedVolume.backup_count} backup${selectedVolume.backup_count === 1 ? "" : "s"}`
                      : "No backups"}
                  </Badge>
                </div>
                <h2 id="hy-drilldown-heading" className="vol-drill-name">{selectedVolume.display_name}</h2>
                <div className="vol-uuid-box">
                  <code className="vol-uuid-code">{selectedVolume.id}</code>
                  <Button type="button" variant="secondary" size="xs" onClick={() => handleCopyId(selectedVolume.id)}>
                    <Copy className="h-3.5 w-3.5 ui-icon" aria-hidden="true" />
                    Copy ID
                  </Button>
                </div>
                {copyStatus && (
                  <p className={cn("vol-copy-status small", copyStatus.error ? "is-error" : "is-ok")} role="status" aria-live="polite">
                    {copyStatus.text}
                  </p>
                )}
                <dl className="vol-drill-meta">
                  <div><dt>Cluster</dt><dd>{selectedVolume.cluster_name}</dd></div>
                  <div><dt>Size</dt><dd>{formatSize(selectedVolume.size_gib)}</dd></div>
                  <div><dt>State</dt><dd><Badge variant={statusBadgeVariant(selectedVolume.status)}>{selectedVolume.status}</Badge></dd></div>
                  <div><dt>Backup records</dt><dd>{selectedVolume.backup_count} successful recorded</dd></div>
                  <div><dt>Last success</dt><dd>{selectedVolume.last_succeeded_at || "None recorded"}</dd></div>
                </dl>

                {detailLoading && <p className="muted small">Loading recovery points...</p>}

                {!detailLoading && detail?.incident && (
                  <div
                    className={cn(
                      "vol-incident-box",
                      detail.incident.is_unverified
                        ? "is-warn"
                        : detail.incident.state_class === "pending"
                          ? "is-info"
                          : "is-bad",
                    )}
                  >
                    <div className="vol-incident-head">
                      <strong className="small">Related restore #{detail.incident.id}</strong>
                      <Badge
                        variant={
                          detail.incident.is_unverified
                            ? "warning"
                            : detail.incident.state_class === "pending"
                              ? "info"
                              : "destructive"
                        }
                      >
                        {detail.incident.is_unverified ? "Result unknown" : detail.incident.status}
                      </Badge>
                    </div>
                    <p className="small muted">
                      {detail.incident.is_unverified
                        ? "Check destination status before retrying."
                        : detail.incident.message || `Stage: ${detail.incident.stage}`}
                    </p>
                  </div>
                )}

                {!detailLoading && detail && (
                  <div className="vol-rp-section">
                    <h3>Latest recovery points</h3>
                    {detail.recovery_points.length > 0 ? (
                      <ul className="vol-rp-list">
                        {detail.recovery_points.map((rp) => (
                          <li key={rp.id}>
                            <a className="vol-rp-link" href={`/protection?tab=restore&recovery_q=${encodeURIComponent(rp.source_backup_id)}`}>
                              <span className="vol-rp-main">
                                <strong>Backup #{rp.id}</strong>
                                <span className="muted small">{rp.finished_at_utc}</span>
                              </span>
                              <span className="vol-rp-action">Review</span>
                            </a>
                          </li>
                        ))}
                      </ul>
                    ) : (
                      <p className="muted small">No succeeded recovery points recorded for this volume yet.</p>
                    )}
                  </div>
                )}

                <Button className="w-full" asChild>
                  <a
                    href={`/protection?tab=restore&recovery_cluster_id=${selectedVolume.cluster_id}&recovery_q=${encodeURIComponent(selectedVolume.id)}`}
                  >
                    Open Backup &amp; Recovery calendar
                  </a>
                </Button>
              </Card>
            )}
          </div>
        </main>

        <footer className="site-footer">ops-dras v{session?.version || "0.5.0"}</footer>
      </div>
    </div>
  );
}
