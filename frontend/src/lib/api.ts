/**
 * API client — connects the frontend to the FastAPI backend.
 * Base URL reads from VITE_API_URL env var, defaults to localhost for dev.
 */

const BASE = import.meta.env.VITE_API_URL || 'https://ap-automation-production.up.railway.app';
export const API_BASE = BASE;

async function request<T>(
  method: string,
  path: string,
  body?: unknown,
  isForm = false,
): Promise<T> {
  const headers: Record<string, string> = {};
  if (!isForm) headers['Content-Type'] = 'application/json';

  const token = localStorage.getItem('ap_token');
  if (token) headers['Authorization'] = `Bearer ${token}`;

  const res = await fetch(`${BASE}${path}`, {
    method,
    headers,
    body: isForm
      ? (body as FormData)
      : body
      ? JSON.stringify(body)
      : undefined,
  });

  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText }));
    throw new Error(err.detail || `HTTP ${res.status}`);
  }
  return res.json();
}

/**
 * Drop-in replacement for `fetch` that attaches the logged-in user's auth token.
 * Use for pages that call the API with raw fetch (so the backend can require auth).
 * Identical to fetch otherwise — preserves method, body, and any headers passed.
 */
export function authFetch(input: RequestInfo | URL, init: RequestInit = {}): Promise<Response> {
  const token = localStorage.getItem('ap_token');
  const headers = new Headers(init.headers || {});
  if (token && !headers.has('Authorization')) headers.set('Authorization', `Bearer ${token}`);
  return fetch(input, { ...init, headers });
}

// ── Auth ──────────────────────────────────────────────────────────────────────

export interface AuthUser { id: number; email: string; name: string; role: string; phone?: string | null; areas?: Area[]; }

// Access areas — must match backend app/api/permissions.py. Admins hold all of them.
export type Area = 'finance' | 'hr' | 'customers' | 'operations' | 'admin' | 'training';
export const AREAS: { key: Area; label: string; hint: string }[] = [
  { key: 'finance',    label: 'Finance',           hint: 'Invoices, vendors, reconciliation, revenue, customer billing' },
  { key: 'hr',         label: 'HR',                hint: 'Staff records, incident reports' },
  { key: 'customers',  label: 'Customers & Sales', hint: 'Customer 360, sales activity, client emails, estimates' },
  { key: 'operations', label: 'Operations',        hint: 'Construction plan & schedule, crews, documents, keys, safety admin' },
  { key: 'admin',      label: 'Admin',             hint: 'Users, backups, email settings, system tools' },
  { key: 'training',   label: 'Training',          hint: 'Courses. Tick only this for crew leads so they see the courses and nothing else' },
];

/** Signed in with no area but Training (e.g. a crew lead's account). */
export function isTrainingOnly(): boolean {
  const u = currentUser();
  return !!u && u.role !== 'admin' && Array.isArray(u.areas) && u.areas.length === 1 && u.areas[0] === 'training';
}

export async function login(email: string, password: string): Promise<AuthUser> {
  const form = new URLSearchParams({ username: email, password });
  const res = await fetch(`${BASE}/auth/login`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: form.toString(),
  });
  if (!res.ok) throw new Error('Invalid email or password');
  const data = await res.json();
  localStorage.setItem('ap_token', data.access_token);
  localStorage.setItem('ap_user', JSON.stringify({ name: data.name, email: data.email, role: data.role, phone: data.phone ?? null, areas: data.areas }));
  if (data.phone) localStorage.setItem('user_phone', data.phone);
  else localStorage.removeItem('user_phone');
  localStorage.setItem('user_name', data.name);
  return data;
}

export async function getMe(): Promise<AuthUser> {
  return request<AuthUser>('GET', '/auth/me');
}

export function logout() {
  localStorage.removeItem('ap_token');
  localStorage.removeItem('ap_user');
  window.location.href = '/login';
}

export function currentUser(): AuthUser | null {
  try { return JSON.parse(localStorage.getItem('ap_user') || ''); } catch { return null; }
}

/** Whether the signed-in person may use an area. Unknown (not yet refreshed) → allow; the server decides. */
export function hasArea(area: Area): boolean {
  const u = currentUser();
  if (!u) return false;
  if (u.role === 'admin' || !u.areas) return true;
  return u.areas.includes(area);
}

/** Re-read the signed-in person (role + areas) so menu changes made by an admin show up. */
export async function refreshMe(): Promise<AuthUser | null> {
  try {
    const me = await getMe();
    const prev = currentUser();
    localStorage.setItem('ap_user', JSON.stringify({ ...prev, name: me.name, email: me.email, role: me.role, areas: me.areas }));
    return currentUser();
  } catch {
    return null;
  }
}

// ── Invoice endpoints ─────────────────────────────────────────────────────────

export interface UploadResponse {
  invoice_id: number;
  vendor: string;
  total: number;
  outcome: string;
  message: string;
}

export interface POValidationResult {
  valid: boolean;
  job_name?: string;
  job_address?: string;
  error?: string;
}

export async function uploadInvoice(
  file: File,
  docType: string,
  costType: string,
  poNumber?: string,
  employee?: string,
  notes?: string,
  glAccount?: string,
  isReturn?: boolean,
): Promise<UploadResponse> {
  const form = new FormData();
  form.append('file', file);
  form.append('doc_type', docType);
  form.append('cost_type', costType);
  if (poNumber)  form.append('po_number_hint', poNumber);
  if (employee)  form.append('employee_name', employee);
  if (notes)     form.append('notes', notes);
  if (glAccount) form.append('gl_account', glAccount);
  if (isReturn)  form.append('is_return', 'true');
  return request<UploadResponse>('POST', '/invoices/upload', form, true);
}

export interface QuickExtractResult {
  success: boolean;
  vendor_name?: string;
  invoice_number?: string;
  total_amount?: number;
  po_number?: string;
  error?: string;
}

export async function quickExtract(file: File): Promise<QuickExtractResult> {
  const form = new FormData();
  form.append('file', file);
  try {
    return await request<QuickExtractResult>('POST', '/invoices/quick-extract', form, true);
  } catch {
    return { success: false };
  }
}

export interface GLLookupResult {
  found: boolean;
  gl_account: string | null;
  gl_name: string | null;
}

export async function lookupVendorGL(vendorName: string): Promise<GLLookupResult> {
  try {
    return await request<GLLookupResult>(
      'GET',
      `/vendors/gl-lookup?vendor_name=${encodeURIComponent(vendorName)}`,
    );
  } catch {
    return { found: false, gl_account: null, gl_name: null };
  }
}

export interface GLSuggestResult {
  gl_account: string;
  gl_name: string;
  confidence: 'high' | 'medium' | 'low';
}

export async function suggestGL(description: string, vendorName?: string): Promise<GLSuggestResult> {
  return request<GLSuggestResult>('POST', '/invoices/suggest-gl', {
    description,
    vendor_name: vendorName,
  });
}

export async function validatePO(poNumber: string): Promise<POValidationResult> {
  try {
    const res = await request<{ valid: boolean; job?: Record<string, unknown>; error?: string }>(
      'GET',
      `/invoices/validate-po?po_number=${encodeURIComponent(poNumber)}`,
    );
    return {
      valid: res.valid,
      job_name: res.job?.OpportunityName as string | undefined,
      job_address: res.job?.BillingAddressLine1 as string | undefined,
      error: res.error,
    };
  } catch (e: unknown) {
    return { valid: false, error: (e as Error).message };
  }
}

export async function getInvoiceCounts() {
  return request<Record<string, number>>('GET', '/invoices/counts');
}

export async function listInvoices(status?: string, destination?: string) {
  const params = new URLSearchParams();
  if (status) params.set('status', status);
  if (destination) params.set('destination', destination);
  return request<{ invoices: unknown[]; count: number }>('GET', `/invoices/?${params}`);
}

export async function applyPOOverride(invoiceId: number, poNumber: string, reviewedBy: string) {
  return request('POST', `/invoices/${invoiceId}/override`, { po_number: poNumber, reviewed_by: reviewedBy });
}

export async function markAsOverhead(invoiceId: number, glAccount?: string, reviewedBy = 'ap_user') {
  return request('POST', `/invoices/${invoiceId}/overhead`, { gl_account: glAccount, reviewed_by: reviewedBy });
}

// ── Vendor endpoints ──────────────────────────────────────────────────────────

export interface VendorRule {
  id: number;
  vendor_name: string;
  type: 'job_cost' | 'overhead' | 'mixed';
  default_gl_account?: string;
  default_gl_name?: string;
  forward_to?: string;
  job_cost_forward_to?: string;
  match_keyword?: string;
  vendor_id_aspire?: string;
  vendor_id_qbo?: string;
  notes?: string;
  is_employee?: boolean;
  active: boolean;
  aspire_post?: boolean;
}

export async function lookupGLName(account: string): Promise<{ found: boolean; gl_name: string | null }> {
  try {
    return await request('GET', `/vendors/gl-name?account=${encodeURIComponent(account)}`);
  } catch {
    return { found: false, gl_name: null };
  }
}

export async function listEmployees(): Promise<string[]> {
  const res = await request<{ employees: string[] }>('GET', '/vendors/employees');
  return res.employees;
}

export async function listVendors(): Promise<{ vendors: VendorRule[]; count: number }> {
  return request('GET', '/vendors/');
}

export async function createVendor(data: Omit<VendorRule, 'id' | 'active'>) {
  return request('POST', '/vendors/', data);
}

export async function updateVendor(id: number, data: Partial<VendorRule>) {
  return request('PUT', `/vendors/${id}`, data);
}

export async function deactivateVendor(id: number) {
  return request('DELETE', `/vendors/${id}`);
}

// ── Construction Dashboard ─────────────────────────────────────────────────────

export interface WorkTicket {
  WorkTicketID: number;
  OpportunityID: number;
  WorkTicketTitle: string | null;
  WorkTicketStatusName: string | null;
  WorkTicketType: string | null;
  EstimatedLaborHours: number | null;
  ActualLaborHours: number | null;
  BudgetedLaborCost: number | null;
  ActualLaborCost: number | null;
  BudgetedCost: number | null;
  ActualCost: number | null;
  CompleteDate: string | null;
  ScheduledDate: string | null;
}

export interface ConstructionJob {
  OpportunityID: number;
  OpportunityName: string | null;
  OpportunityNumber: number | null;
  OpportunityStatusName: string | null;
  JobStatusName: string | null;
  WonDollars: number | null;
  ActualEarnedRevenue: number | null;
  ActualGrossMarginDollars: number | null;
  ActualGrossMarginPercent: number | null;
  EstimatedDollars: number | null;
  EstimatedGrossMarginDollars: number | null;
  EstimatedGrossMarginPercent: number | null;
  ActualCostDollars: number | null;
  EstimatedLaborHours: number | null;
  ActualLaborHours: number | null;
  PercentComplete: number | null;
  StartDate: string | null;
  EndDate: string | null;
  CompleteDate: string | null;
  WonDate: string | null;
  SalesRepContactName: string | null;
  OperationsManagerContactName: string | null;
  PropertyName: string | null;
  BranchName: string | null;
  // Set when change orders have been rolled up into this parent row
  change_order_count?: number;
  change_order_total?: number;
}

export interface DivisionTotals {
  won_dollars: number;
  actual_earned_revenue: number;
  actual_gross_margin: number;
  estimated_revenue: number;
  estimated_gross_margin: number;
  job_count: number;
}

export interface ConstructionDashboardData {
  year: number;
  targets: { revenue: number; margin: number };
  completed: DivisionTotals;
  in_production: DivisionTotals;
  in_queue: DivisionTotals;
  in_progress: DivisionTotals;       // legacy
  completed_jobs: ConstructionJob[];
  in_production_jobs: ConstructionJob[];
  in_queue_jobs: ConstructionJob[];
  jobs: ConstructionJob[];           // legacy flat list
}

export async function getConstructionDashboard(year = 2026): Promise<ConstructionDashboardData> {
  return request('GET', `/dashboard/construction?year=${year}`);
}

export async function getJobTickets(opportunityId: number): Promise<{ opportunity_id: number; tickets: WorkTicket[] }> {
  return request('GET', `/dashboard/construction/${opportunityId}/tickets`);
}

// ── Construction Monthly Plan ─────────────────────────────────────────────────

export interface PlanGoal {
  month: string;
  revenue_goal: number | null;
  hours_goal: number | null;
  notes: string | null;
}

export interface PlanJob {
  opportunity_id: number;
  aspire_url?: string;
  opportunity_name: string;
  hrs_est_month: number;       // estimated hours from THIS month's tickets
  hrs_act_month: number;       // actual hours from THIS month's tickets only
  revenue_act_month: number;   // EarnedRevenue from THIS month's tickets
  revenue_est_month: number;   // budgeted Revenue from THIS month's tickets
  property_name: string;
  opp_number: number | null;
  status: string;
  hrs_est: number;
  hrs_act: number;
  pct_complete: number;       // tickets done this month / total this month
  pct_complete_job: number;  // Aspire overall job % complete
  revenue_est: number;
  revenue_act: number;
  won_date: string | null;
  start_date: string | null;
  end_date: string | null;
  scheduled_dates: string[];
  ticket_count: number;
  completed_tickets: number;
  source: 'scheduled' | 'manual' | 'both';
  notes: string;
  committed_by: string;
  committed_at: string;
  risk: 'on_track' | 'at_risk' | 'over_budget' | 'complete';
  prep_done?: number;   // preparedness checklist items checked
  prep_total?: number;  // total preparedness checklist items
  lead_name?: string;          // assigned construction lead
  schedule_confirmed?: boolean; // customer-confirmed schedule
  stage?: string;              // workflow stage (legacy manual field)
  queued?: boolean;            // parked to the "Queued / Parked" section
  // Phase A overhaul — auto-derived lifecycle + schedule window (board-driven)
  lifecycle?: 'intake' | 'planning' | 'scheduled' | 'confirmed' | 'in_production' | 'complete' | 'paid' | 'parked';
  sched_status?: 'unscheduled' | 'tentative' | 'confirmed';
  sched_start?: string | null;   // earliest block start for this job
  window_week?: string | null;   // Monday of the tentative block ("Week of …")
  actions?: PlanAction[];        // computed "next actions" (business rules)
  comms_sent?: Record<string, string>;  // template_key -> last sent_at ISO
}
export interface PlanAction {
  key: string; label: string; severity: 'overdue' | 'due' | 'soon'; target: string; // comms:<tmpl> | board | pha
}

export type PrepStatus = '' | 'na' | 'complete' | 'uploaded';
export interface PrepItem {
  key: string;
  label: string;
  status: PrepStatus;
  attachment_id: number | null;
  attachment_name: string | null;
  attachment_url: string | null;   // relative path; prefix with API_BASE to open
  checked_by: string | null;
  checked_at: string | null;
  due_date: string | null;
  completed_date: string | null;
  assignee_user_id: number | null;
  assignee: string | null;
}
export interface JobChecklist {
  opportunity_id: number;
  items: PrepItem[];
  done: number;
  total: number;   // applicable items (excludes N/A)
}

export async function getJobChecklist(oppId: number): Promise<JobChecklist> {
  return request('GET', `/construction/plan/jobs/${oppId}/checklist`);
}
export async function setChecklistStatus(
  oppId: number, item_key: string, status: PrepStatus, attachment_id?: number | null, checked_by?: string,
): Promise<{ ok: boolean }> {
  return request('POST', `/construction/plan/jobs/${oppId}/checklist`,
    { item_key, status, attachment_id: attachment_id ?? null, checked_by });
}
/** Upload a file into the job's shared Documents (job_attachments) — returns the new id. */
export async function uploadJobAttachment(
  oppId: number, file: File, attachmentType: string,
): Promise<{ id: number; file_name: string }> {
  const fd = new FormData();
  fd.append('file', file);
  fd.append('attachment_type', attachmentType);
  return request('POST', `/checkin/project/${oppId}/job-attachments`, fd, true);
}

export async function setJobPlanning(
  oppId: number,
  patch: { lead_name?: string; schedule_confirmed?: boolean; stage?: string; queued?: boolean; updated_by?: string },
): Promise<{ ok: boolean }> {
  return request('PUT', `/construction/plan/jobs/${oppId}/planning`, patch);
}

/** Assign a prep item to a user (0/undefined clears); optionally set its due date in one call. */
export async function assignChecklistItem(
  oppId: number, item_key: string, assignee_user_id: number | null, due_date?: string,
): Promise<{ ok: boolean; assignee: string | null }> {
  return request('POST', `/construction/plan/jobs/${oppId}/checklist/assign`,
    { item_key, assignee_user_id: assignee_user_id ?? 0, due_date });
}
/** Set a checklist item's due and/or completed date ('' clears). */
export async function setChecklistDate(
  oppId: number, item_key: string, dates: { due_date?: string; completed_date?: string },
): Promise<{ ok: boolean }> {
  return request('POST', `/construction/plan/jobs/${oppId}/checklist/date`, { item_key, ...dates });
}

export interface PlanSuggestion {
  opportunity_id: number;
  opportunity_name: string;
  property_name: string;
  status: string;
  pct_complete: number;
  hrs_est: number;
  hrs_act: number;
  won_dollars: number;
  ticket_count: number;
  has_scheduled: boolean;
}

export interface PlanSummary {
  job_count: number;
  scheduled_count: number;
  manual_count: number;
  days_left: number;
  hrs_est: number;
  hrs_act: number;
  hrs_est_month: number;       // sum of this month's ticket estimated hours
  hrs_act_month: number;       // sum of this month's ticket actual hours
  revenue_act_month: number;   // sum of EarnedRevenue from this month's tickets
  revenue_est_month: number;   // sum of budgeted Revenue from this month's tickets
  revenue_est: number;
  revenue_act: number;
}

export interface MonthlyPlan {
  month: string;
  goal: PlanGoal;
  jobs: PlanJob[];
  summary: PlanSummary;
}

export interface MaterialItem {
  work_ticket_item_id: number;
  work_ticket_id: number;
  service_name: string;
  item_name: string;
  item_type: string;
  category: string;
  quantity: number;
  uom: string;
  unit_cost: number;
  total_cost_est: number;
  do_not_purchase: boolean;
  notes: string;
}

export interface PurchaseOrder {
  receipt_id: number;
  po_number: number | null;
  work_ticket_id: number;
  vendor_name: string;
  status: string;
  received_date: string;
  total_cost: number;
  note: string;
  items: Array<{ item_name: string; quantity: number; uom: string; unit_cost: number }>;
}

export interface JobMaterials {
  opportunity_id: number;
  ticket_count: number;
  items: MaterialItem[];
  pos: PurchaseOrder[];
}

export async function getJobMaterials(opportunityId: number): Promise<JobMaterials> {
  return request('GET', `/construction/plan/jobs/${opportunityId}/materials`);
}

export async function getMonthlyPlan(month: string): Promise<MonthlyPlan> {
  // Always bypass browser/CDN cache — plan data includes live Aspire work tickets
  const token = localStorage.getItem('ap_token');
  const headers: Record<string, string> = { 'Cache-Control': 'no-cache' };
  if (token) headers['Authorization'] = `Bearer ${token}`;
  const res = await fetch(
    `${BASE}/construction/plan/${month}?_=${Date.now()}`,
    { headers, cache: 'no-store' },
  );
  if (!res.ok) throw new Error(`Plan fetch failed: ${res.status}`);
  return res.json();
}

export async function setMonthlyGoal(month: string, goal: Partial<PlanGoal>): Promise<{ ok: boolean }> {
  return request('PUT', `/construction/plan/${month}/goal`, goal);
}

export async function addJobToMonth(month: string, job: { opportunity_id: number; opportunity_name?: string; property_name?: string; notes?: string }): Promise<{ ok: boolean }> {
  return request('POST', `/construction/plan/${month}/jobs`, job);
}

export async function removeJobFromMonth(month: string, opportunityId: number): Promise<{ ok: boolean }> {
  return request('DELETE', `/construction/plan/${month}/jobs/${opportunityId}`);
}

export async function getPlanSuggestions(month: string): Promise<{ month: string; suggestions: PlanSuggestion[]; scheduled_count: number }> {
  return request('GET', `/construction/plan/${month}/suggestions`);
}

// ── Daily Schedule (sites visited per day, by division → lead → property) ──────

export interface ScheduleSite {
  property: string;
  type: 'maintenance' | 'project' | 'other';
  opp_id: number | null;
  work_ticket_number: number | null;
  ready?: boolean;   // projects only: stage is Set for Production or beyond
  stage?: string;    // projects only: construction-plan stage
}
export interface ScheduleLead {
  lead: string;
  site_count: number;
  sites: ScheduleSite[];
}
export interface ScheduleDivision {
  division: string;
  site_count: number;
  lead_count: number;
  leads: ScheduleLead[];
}
export interface DaySchedule {
  date: string;
  divisions: ScheduleDivision[];
  summary: { total_sites: number; maintenance: number; project: number; project_ready: number; other: number; visits: number };
}

export async function getDaySchedule(date?: string): Promise<DaySchedule> {
  return request('GET', `/schedule/day${date ? `?date=${date}` : ''}`);
}

export interface WeekScheduleLead {
  lead: string;
  site_count: number;
  days: ScheduleSite[][];   // length 5, aligned to WeekSchedule.days (Mon–Fri)
}
export interface WeekScheduleDivision {
  division: string;
  site_count: number;
  lead_count: number;
  leads: WeekScheduleLead[];
}
export interface WeekSchedule {
  week_start: string;
  days: string[];           // 5 YYYY-MM-DD (Mon–Fri)
  divisions: WeekScheduleDivision[];
  summary: { total_sites: number; maintenance: number; project: number; project_ready: number; other: number; visits: number };
}

export async function getWeekSchedule(start?: string): Promise<WeekSchedule> {
  return request('GET', `/schedule/week${start ? `?start=${start}` : ''}`);
}

// ── Customer Dashboard (commercial customer service report) ────────────────────

export interface CustomerSearchResult { company_id: number; company_name: string; }
export interface CustomerPhoto { url: string; file_name: string | null; }
export interface CustomerTicket {
  work_ticket_id: number;
  work_ticket_number: number | string | null;
  opp_id: number | null;
  property: string;
  division: string;
  service: string;
  status: string;
  scheduled_date: string;
  complete_date: string;
  crew: string;
  notes: string;
  photos: CustomerPhoto[];
  visit_notes?: { note: string; by: string; date: string }[];
}
export interface CustomerDivisionGroup { division: string; count: number; tickets: CustomerTicket[]; }
export interface CustomerConstructionProject {
  opp_id: number | null;
  name: string;
  property: string;
  status: string;
  start_date: string;
  end_date: string;
  percent_complete: number | null;
}
export interface CustomerReport {
  company_id: number;
  company_name: string;
  week_start: string; week_end: string;
  next_week_start: string; next_week_end: string;
  property_count: number;
  this_week: CustomerDivisionGroup[];
  next_week: CustomerDivisionGroup[];
  construction: { projects: CustomerConstructionProject[]; completed: CustomerTicket[]; scheduled: CustomerTicket[] };
  summary: { this_week_visits: number; next_week_visits: number; construction_projects: number; photos: number };
  email_preview_url?: string;   // signed path for the preview-in-new-tab link (no bearer sent)
}

export async function searchCustomers(q: string): Promise<CustomerSearchResult[]> {
  const r = await request<{ customers: CustomerSearchResult[] }>('GET', `/customer/search?q=${encodeURIComponent(q)}`);
  return r.customers;
}
export async function getCustomerReport(companyId: number, weekStart?: string): Promise<CustomerReport> {
  return request('GET', `/customer/${companyId}/report${weekStart ? `?week_start=${weekStart}` : ''}`);
}
export function customerEmailPreviewUrl(companyId: number, weekStart?: string): string {
  return `${BASE}/customer/${companyId}/email-preview${weekStart ? `?week_start=${weekStart}` : ''}`;
}
// Preview link for the dashboard: prefer the signed path the report hands back (the preview
// endpoint now needs a signed token since the <a target=_blank> sends no bearer).
export function reportPreviewUrl(report: CustomerReport): string {
  return report.email_preview_url ? `${BASE}${report.email_preview_url}` : customerEmailPreviewUrl(report.company_id, report.week_start);
}
// Admin-only: fetch a fresh signed link to start the QuickBooks OAuth reconnect, returned
// absolute so the caller can open it in a new tab. The /connect redirect is signed-token-gated.
export async function startQboReconnect(): Promise<string> {
  const r = await request<{ url: string }>('GET', '/auth/qbo/connect-url');
  return `${BASE}${r.url}`;
}
export async function emailCustomerReport(companyId: number, to: string[], weekStart?: string, subject?: string): Promise<{ ok: boolean; recipients: string[]; subject: string }> {
  return request('POST', `/customer/${companyId}/email${weekStart ? `?week_start=${weekStart}` : ''}`, { to, subject });
}

export async function emailWeekSchedule(start?: string): Promise<{ ok: boolean; recipients: string[]; week_start: string; sites: number }> {
  return request('POST', `/schedule/week/email${start ? `?start=${start}` : ''}`, {});
}

// ── Customer 360 (unified view: Aspire identity + jobs + portal activity) ───────
export interface C360Contact { contact_id: number; name: string | null; email: string | null; phone: string | null; title: string | null; primary: boolean; billing: boolean; }
export interface C360Property { property_id: number; name: string | null; }
export interface C360Comm { template: string | null; subject: string | null; to: string | null; from: string | null; sent_at: string | null; }
export interface C360Job {
  opportunity_id: number; number: number | null; name: string | null; property: string | null; property_id: number | null;
  division: string | null; status: string | null;
  start_date: string | null; end_date: string | null; won_date: string | null; complete_date: string | null;
  pct_complete: number | null; won_dollars: number | null; earned_revenue: number | null;
  stage: string | null; lead: string | null; schedule_confirmed: boolean;
  prep: { done: number; total: number } | null;
  schedule: { status: string; start: string } | null;
  pha: { status: string | null; number: string | null; date: string | null } | null;
  comms: C360Comm[];
}
export interface C360TimelineEvent { when: string; type: string; summary: string; opportunity_id: number; }
export interface Customer360 {
  customer: { kind?: string; company_id?: number; contact_id?: number; name: string | null; contacts: C360Contact[]; properties: C360Property[] };
  jobs: C360Job[];
  activity_timeline: C360TimelineEvent[];
  counts: { jobs: number; properties: number; contacts: number; comms: number };
}
// Per-opportunity estimate-vs-actual (hours + $) for the Customer 360 budget popup.
export interface OppTicketPhoto {
  attachment_id: number; url: string;   // relative; prefix with API_BASE
  file_name: string | null; date_uploaded: string | null;
  lat: number | null; lon: number | null;
}
export interface OppTicket {
  work_ticket_id: number; number: number | null; service: string | null; status: string | null;
  scheduled_date: string | null; complete_date: string | null;
  est_hours: number | null; act_hours: number | null; est_cost: number | null; act_cost: number | null;
  price: number | null; revenue: number | null; pct_complete: number | null;
  photos?: OppTicketPhoto[];
}
export interface OppTicketSummary {
  opportunity_id: number; ticket_count: number;
  totals: { est_hours: number; act_hours: number; est_cost: number; act_cost: number; price: number; revenue: number };
  tickets: OppTicket[];
  photo_count?: number;
}
export async function getOpportunityTickets(oppId: number): Promise<OppTicketSummary> {
  return request('GET', `/customer/opportunity/${oppId}/tickets`);
}
export function aspireOpportunityUrl(oppId: number): string {
  return `https://cloud.youraspire.com/app/opportunities/details/${oppId}`;
}

// Unified customer search — companies (commercial) + contacts (residential bill to a person).
export interface CustomerEntity { kind: 'company' | 'contact'; id: number; name: string; sub: string; prospect?: boolean; }
export async function searchCustomerEntities(q: string): Promise<CustomerEntity[]> {
  const r = await request<{ results: CustomerEntity[] }>('GET', `/customer/search?q=${encodeURIComponent(q)}`);
  return r.results || [];
}
export async function getCustomer360(companyId: number): Promise<Customer360> {
  return request('GET', `/customer/${companyId}/360`);
}
export async function getCustomer360ByContact(contactId: number): Promise<Customer360> {
  return request('GET', `/customer/contact/${contactId}/360`);
}

// ── Projects board (Monday-style operational projects / checklists) ──────────────
export type ProjectStage = 'todo' | 'working' | 'waiting' | 'stuck' | 'done';
export interface ProjectTask {
  id: number; project_id: number; group_id: number | null; title: string; detail: string | null;
  assignee: string | null; assignee_user_id: number | null; due_date: string | null;
  due_offset_days: number | null; priority: string | null; stage: ProjectStage | null;
  status: string; sort_order: number | null; customer_key: string | null;
  comment_count?: number;
  created_by?: string | null; created_at?: string | null; done_at?: string | null;
}
export interface ProjectCommentAttachment { id: number; kind: string | null; caption: string | null; file_name: string | null; url: string | null; }
export interface ProjectComment {
  id: number; task_id: number; author: string | null; body: string; created_at: string;
  attachments: ProjectCommentAttachment[];
}
export interface ProjectGroup {
  id: number; project_id: number; name: string; color: string | null; sort_order: number | null;
}
export interface Project {
  id: number; name: string; description: string | null;
  customer_key: string | null; customer_label: string | null;
  owner: string | null; owner_user_id: number | null;
  status: 'active' | 'archived'; is_template: number;
  recurrence: 'none' | 'yearly'; recur_month: number | null; recur_day: number | null;
  start_date: string | null; next_run_date: string | null; last_launched_at: string | null;
  created_at: string; updated_at: string | null;
  task_total?: number; task_done?: number; task_open?: number;
  tasks?: ProjectTask[]; groups?: ProjectGroup[];
}
export async function listProjects(
  opts: { status?: string; is_template?: boolean; customer_key?: string; q?: string } = {},
): Promise<{ count: number; projects: Project[] }> {
  const p = new URLSearchParams();
  if (opts.status) p.set('status', opts.status);
  if (opts.is_template !== undefined) p.set('is_template', String(opts.is_template));
  if (opts.customer_key) p.set('customer_key', opts.customer_key);
  if (opts.q) p.set('q', opts.q);
  const qs = p.toString();
  return request('GET', `/projects${qs ? `?${qs}` : ''}`);
}
export async function getProject(id: number): Promise<{ project: Project }> {
  return request('GET', `/projects/${id}`);
}
export async function createProject(body: {
  name: string; description?: string; customer_key?: string | null; customer_label?: string | null;
  owner?: string | null; owner_user_id?: number | null; is_template?: boolean;
}): Promise<{ ok: boolean; project: Project }> {
  return request('POST', '/projects', body);
}
export async function patchProject(id: number, body: Record<string, unknown>): Promise<{ ok: boolean; project: Project }> {
  return request('PATCH', `/projects/${id}`, body);
}
export async function duplicateProject(id: number): Promise<{ ok: boolean; project: Project; copied_tasks: number }> {
  return request('POST', `/projects/${id}/duplicate`);
}
export async function deleteProject(id: number): Promise<{ ok: boolean; deleted: number; deleted_tasks: number }> {
  return request('DELETE', `/projects/${id}`);
}
export async function addProjectTask(projectId: number, body: {
  title: string; detail?: string; assignee?: string | null; assignee_user_id?: number | null;
  due_date?: string | null; stage?: ProjectStage; group_id?: number | null;
}): Promise<{ ok: boolean; task: ProjectTask }> {
  return request('POST', `/projects/${projectId}/tasks`, body);
}
export async function patchProjectTask(projectId: number, taskId: number, body: Record<string, unknown>): Promise<{ ok: boolean; task: ProjectTask }> {
  return request('PATCH', `/projects/${projectId}/tasks/${taskId}`, body);
}
export async function deleteProjectTask(projectId: number, taskId: number): Promise<{ ok: boolean; deleted: number }> {
  return request('DELETE', `/projects/${projectId}/tasks/${taskId}`);
}
export async function reorderProjectTasks(projectId: number, taskIds: number[]): Promise<{ ok: boolean; ordered: number }> {
  return request('POST', `/projects/${projectId}/reorder`, { task_ids: taskIds });
}
// ── Ops Task groups (categories) ──
export async function addProjectGroup(projectId: number, body: { name?: string; color?: string | null }): Promise<{ ok: boolean; group: ProjectGroup }> {
  return request('POST', `/projects/${projectId}/groups`, body);
}
export async function patchProjectGroup(projectId: number, groupId: number, body: { name?: string; color?: string | null }): Promise<{ ok: boolean; group: ProjectGroup }> {
  return request('PATCH', `/projects/${projectId}/groups/${groupId}`, body);
}
export async function deleteProjectGroup(projectId: number, groupId: number): Promise<{ ok: boolean; deleted: number }> {
  return request('DELETE', `/projects/${projectId}/groups/${groupId}`);
}
export async function reorderProjectGroups(projectId: number, groupIds: number[]): Promise<{ ok: boolean; ordered: number }> {
  return request('POST', `/projects/${projectId}/groups/reorder`, { group_ids: groupIds });
}
/** Persist the whole board layout after a drag: each group (null = Ungrouped) with its ordered task ids. */
export async function arrangeProjectBoard(
  projectId: number, groups: { group_id: number | null; task_ids: number[] }[],
): Promise<{ ok: boolean; arranged: number }> {
  return request('POST', `/projects/${projectId}/arrange`, { groups });
}
// ── Step comments (thread + photo/video attachments) ──
export async function listProjectTaskComments(projectId: number, taskId: number): Promise<{ comments: ProjectComment[] }> {
  return request('GET', `/projects/${projectId}/tasks/${taskId}/comments`);
}
export async function addProjectTaskComment(projectId: number, taskId: number, body: string): Promise<{ ok: boolean; comment: ProjectComment }> {
  return request('POST', `/projects/${projectId}/tasks/${taskId}/comments`, { body });
}
export async function uploadProjectCommentAttachment(
  projectId: number, taskId: number, commentId: number, file: File,
): Promise<{ ok: boolean; attachment: ProjectCommentAttachment }> {
  const fd = new FormData();
  fd.append('file', file);
  return request('POST', `/projects/${projectId}/tasks/${taskId}/comments/${commentId}/attachment`, fd, true);
}

// ── Sales activity (notes / calls / site visits + tasks + attachments) ──────────
export interface SalesAttachment { id: number; kind: string; url: string | null; caption: string | null; file_name: string | null; }
export interface SalesActivity {
  id: number; customer_key: string | null; opportunity_id: number | null; type: string;
  subject: string | null; body: string | null; direction?: string | null; next_action_date: string | null;
  next_action_note: string | null; next_action_done: number; created_by: string | null; created_at: string;
  occurred_at?: string | null; attachments?: SalesAttachment[];
}
export interface SalesTask {
  id: number; title: string; detail?: string | null; assignee: string | null; due_date: string | null;
  assignee_user_id?: number | null; customer_key?: string | null; opportunity_id?: number | null;
  status: string; created_by?: string | null; created_at?: string | null;
  updates?: { id: number; author: string | null; body: string; created_at: string }[];
  attachments?: SalesAttachment[];
}

export interface Assignee { id: number; name: string; email: string; }
export async function listSalesAssignees(): Promise<{ assignees: Assignee[] }> {
  return request('GET', '/sales/assignees');
}

export interface DueItem {
  kind: 'task' | 'followup'; id: number; title: string; detail?: string | null;
  customer_key?: string | null; who?: string | null; who_user_id?: number | null;
  due_date: string | null; opportunity_id?: number | null; activity_type?: string | null;
  bucket: 'overdue' | 'today' | 'week' | 'later' | 'someday';
}
export async function listMyDueItems(): Promise<{
  user: { id: number; name: string; email: string };
  count: number; counts: Record<string, number>; items: DueItem[];
}> {
  return request('GET', '/sales/due/mine');
}

// Unified morning worklist: sales tasks + followups + CX comms the user owns (by role).
export interface WorklistItem {
  source: 'sales_task' | 'sales_followup' | 'cx_comms' | 'prep' | 'field_conv';
  kind: 'task' | 'followup' | 'cx' | 'prep' | 'field_conv';
  id: number | string;
  title: string;
  customer_key?: string | null;
  opportunity_id?: number | null;
  item_key?: string | null;
  job?: string | null;
  due_date: string | null;
  bucket: 'overdue' | 'today' | 'week' | 'later' | 'someday';
  severity?: string | null;
  who?: string | null;
  template_key?: string | null;
  action_key?: string | null;
  last_sent?: string | null;
  unassigned?: boolean;
  url?: string | null;
  lane: Lane;
  created_by?: string | null;
  // Dependencies (tasks only)
  waiting?: WaitingRef[];                                   // who this task is waiting on
  blocking?: { task_id: number; title: string; who: string | null } | null;  // someone waiting on this
}
export type Lane = 'daily' | 'workflow' | 'project';
export interface WaitingRef {
  task_id: number | null; title: string | null; who: string | null;
  due_date: string | null; late: boolean; external?: boolean;
}
export interface WaitingItem {
  kind: 'person' | 'external';
  task_id: number | null;        // the other person's task (null for someone outside the portal)
  for_task_id: number; for_title: string;
  what: string | null; who: string | null; due_date: string | null; since: string; late: boolean;
}
export async function listMyWorklist(): Promise<{
  user: { id: number; name: string; email: string; is_admin: boolean };
  count: number; counts: Record<string, number>; sources: Record<string, number>;
  lanes: Partial<Record<Lane, number>>; waiting: WaitingItem[]; feed_unread: number;
  items: WorklistItem[];
}> {
  return request('GET', '/sales/worklist/mine');
}

// Global oversight worklist: every open item across all 4 sources AND all people (not scoped to me).
export interface AllWorklistItem extends Omit<WorklistItem, 'lane'> {
  who_user_id?: number | null;
  customer_name?: string | null;
  owner_email?: string | null;
  hot_key?: string;       // '{source}:{id}' — stable key used for the Hot List
  hot?: boolean;          // flagged on the curated Hot List
}
export interface AssigneeTally { name: string; user_id: number | null; count: number; }
export async function listAllWorklist(params?: { assignee_user_id?: number; source?: string; bucket?: string; hot?: boolean }): Promise<{
  count: number; counts: Record<string, number>; sources: Record<string, number>;
  hot: number; assignees: AssigneeTally[]; items: AllWorklistItem[];
}> {
  const q = new URLSearchParams();
  if (params?.assignee_user_id != null) q.set('assignee_user_id', String(params.assignee_user_id));
  if (params?.source) q.set('source', params.source);
  if (params?.bucket) q.set('bucket', params.bucket);
  if (params?.hot) q.set('hot', 'true');
  const qs = q.toString();
  return request('GET', `/sales/worklist/all${qs ? '?' + qs : ''}`);
}
// Add/remove a worklist item from the curated Hot List.
export async function setWorklistHot(item_key: string, hot: boolean): Promise<{ ok: boolean; item_key: string; hot: boolean }> {
  return request('POST', '/sales/worklist/hot', { item_key, hot });
}
// Recently completed worklist items (done/cancelled tasks + done follow-ups) — reviewable & reopenable.
export interface CompletedItem {
  source: 'sales_task' | 'sales_followup';
  kind: 'task' | 'followup';
  id: number;
  title: string;
  detail?: string | null;
  customer_key?: string | null;
  customer_name?: string | null;
  opportunity_id?: number | null;
  who?: string | null;
  who_user_id?: number | null;
  status: string;                 // 'done' | 'cancelled'
  activity_type?: string | null;
  completed_at?: string | null;
}
export async function listCompletedWorklist(params?: { days?: number; assignee_user_id?: number; source?: string }): Promise<{
  count: number; days: number; assignees: AssigneeTally[]; items: CompletedItem[];
}> {
  const q = new URLSearchParams();
  if (params?.days != null) q.set('days', String(params.days));
  if (params?.assignee_user_id != null) q.set('assignee_user_id', String(params.assignee_user_id));
  if (params?.source) q.set('source', params.source);
  const qs = q.toString();
  return request('GET', `/sales/worklist/completed${qs ? '?' + qs : ''}`);
}

// "Waiting on": a portal person gets a linked task; anyone else is text + a date to chase.
export async function addWaitingOn(taskId: number, payload: {
  title?: string; assignee_user_id?: number; due_date?: string;
  external?: string; followup_date?: string;
}): Promise<{ ok: boolean; external: boolean }> {
  return request('POST', `/sales/task/${taskId}/waiting-on`, payload);
}
export async function nudgeTask(taskId: number): Promise<{ ok: boolean; notified?: boolean; error?: string }> {
  return request('POST', `/sales/task/${taskId}/nudge`);
}

// Feed: every chat the person is part of, newest first.
export interface FeedItem {
  key: string; kind: 'field_chat' | 'task_thread'; task_id?: number;
  title: string; context: string | null; tag: string | null; status: string | null;
  last_author: string | null; snippet: string; last_at: string; unread: boolean; url: string | null;
}
export async function listMyFeed(): Promise<{ count: number; unread: number; items: FeedItem[] }> {
  return request('GET', '/sales/feed/mine');
}
export async function markFeedRead(keys: string[]): Promise<{ ok: boolean }> {
  return request('POST', '/sales/feed/read', { keys });
}

// Crew Feed (public field page): recent field chats across all jobs.
export interface FieldFeedItem {
  id: number; opp_id: number; context_type: string; title: string; tag: string | null; status: string;
  property_name: string | null; message_count: number; last_message: string; last_author: string | null;
  last_at: string; url: string;
}
export async function listFieldFeed(days = 14): Promise<{ conversations: FieldFeedItem[] }> {
  const res = await fetch(`${BASE}/field/conversations/feed/recent?days=${days}`);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

export async function createSalesActivity(payload: {
  customer_key?: string; type?: string; subject?: string; body?: string; opportunity_id?: number;
  next_action_date?: string; next_action_note?: string; created_by?: string;
}): Promise<{ ok: boolean; activity: SalesActivity }> {
  return request('POST', '/sales/activity', payload);
}
export async function uploadSalesAttachment(
  parentType: 'activity' | 'task', parentId: number, file: File, caption?: string,
): Promise<{ ok: boolean; attachment: { id: number; kind: string; url: string } }> {
  const fd = new FormData();
  fd.append('file', file);
  if (caption) fd.append('caption', caption);
  return request('POST', `/sales/${parentType}/${parentId}/attachment`, fd, true);
}
export async function createSalesTask(payload: {
  title: string; customer_key?: string; assignee?: string; assignee_user_id?: number;
  due_date?: string; detail?: string; activity_id?: number; opportunity_id?: number; created_by?: string;
}): Promise<{ ok: boolean; task: SalesTask }> {
  return request('POST', '/sales/task', payload);
}
export async function listSalesActivities(customerKey: string): Promise<{ count: number; activities: SalesActivity[] }> {
  return request('GET', `/sales/activities?customer_key=${encodeURIComponent(customerKey)}`);
}
export async function listSalesTasks(customerKey: string): Promise<{ count: number; tasks: SalesTask[] }> {
  return request('GET', `/sales/tasks?customer_key=${encodeURIComponent(customerKey)}`);
}
export async function patchSalesActivity(id: number, patch: {
  next_action_done?: boolean; body?: string; next_action_date?: string; next_action_note?: string;
}): Promise<{ ok: boolean; activity: SalesActivity }> {
  return request('PATCH', `/sales/activity/${id}`, patch);
}
export async function patchSalesTask(id: number, patch: {
  status?: string; assignee?: string; assignee_user_id?: number; due_date?: string;
  title?: string; detail?: string; waiting_on?: string; waiting_until?: string;
}): Promise<{ ok: boolean; task: SalesTask }> {
  return request('PATCH', `/sales/task/${id}`, patch);
}
export async function getSalesTask(id: number): Promise<{ task: SalesTask }> {
  return request('GET', `/sales/task/${id}`);
}
export async function addSalesTaskUpdate(id: number, body: string, author?: string): Promise<{
  ok: boolean; update: { id: number; author: string | null; body: string; created_at: string };
}> {
  return request('POST', `/sales/task/${id}/update`, { body, author });
}
export async function deleteSalesActivity(id: number): Promise<{ ok: boolean; deleted: number }> {
  return request('DELETE', `/sales/activity/${id}`);
}
export async function deleteSalesTask(id: number): Promise<{ ok: boolean; deleted: number }> {
  return request('DELETE', `/sales/task/${id}`);
}
export async function sendSalesEmail(payload: {
  to: string[]; subject: string; body: string; cc?: string[];
  customer_key?: string; opportunity_id?: number; from_email?: string;
}): Promise<{ ok: boolean; sent_from: string; sent_to: string[]; activity: SalesActivity }> {
  return request('POST', '/sales/email', payload);
}

// ── Aspire Field Operations ───────────────────────────────────────────────────

export interface FieldOpportunity {
  OpportunityID: number;
  OpportunityName: string | null;
  OpportunityNumber: number | null;
  OpportunityStatusName: string | null;
  JobStatusName: string | null;
  PropertyName: string | null;
  PropertyID: number | null;
  BillingContactID: number | null;
  DivisionName: string | null;
  StartDate: string | null;
  EndDate: string | null;
}

export interface FieldWorkTicket {
  WorkTicketID: number;
  OpportunityID: number;
  WorkTicketTitle: string | null;
  WorkTicketStatusName: string | null;
  WorkTicketType: string | null;
  ScheduledDate: string | null;
  CompleteDate: string | null;
  ActualLaborHours: number | null;
}

export interface ScheduledWorkTicket {
  WorkTicketID: number;
  WorkTicketTitle: string | null;
  OpportunityID: number;
  OpportunityName: string | null;
  PropertyName: string | null;
  PropertyAddress: string | null;
  ServiceName: string | null;
  WorkTicketStatusName: string | null;
  WorkTicketType: string | null;
  ScheduledDate: string | null;
  CompleteDate: string | null;
  ActualLaborHours: number | null;
  EstimatedLaborHours: number | null;
  _RouteName: string | null;
  ProductionNote?: string | null;
  Notes?: string | null;
}

export interface TicketRoute {
  route_name: string;
  ticket_count: number;
  tickets: ScheduledWorkTicket[];
  crew_leader_name?: string | null;
  assigned_crew?: string[];   // populated client-side from crew assignments
}

export type TicketRange = 'past' | 'today' | 'upcoming';

export async function getScheduledTickets(range: TicketRange, workDate?: string): Promise<{ routes: TicketRoute[]; total_tickets: number }> {
  const params = new URLSearchParams({ range });
  if (workDate) params.set('work_date', workDate);
  return request('GET', `/aspire/field/work-tickets/scheduled?${params}`);
}

export interface AspireEmployee {
  ContactID: number;
  UserID?: number;
  FullName: string;
  Email?: string;
}

// ── Field Issue ───────────────────────────────────────────────────────────────

export interface CreateIssueResponse {
  success: boolean;
  issue_id: number | null;
  subject: string;
  property_id: number | null;
  property_name: string | null;
  photos_uploaded: number;
  submitter: string;
}

export interface ActivityCategory { id: number; name: string; }

export async function getIssueCategories(): Promise<ActivityCategory[]> {
  const res = await request<{ categories: ActivityCategory[] }>('GET', '/aspire/field/issue-categories');
  return res.categories;
}

export interface FieldIssuePayload {
  submitterName: string;
  propertyId?: number;
  propertyName?: string;
  subject: string;
  categoryId?: number;
  categoryName?: string;
  assignedToId?: number;
  assignedToName?: string;
  priority?: string;
  dueDate?: string;
  notes: string;
  photos: File[];
}

export async function createFieldIssue(p: FieldIssuePayload): Promise<CreateIssueResponse> {
  const form = new FormData();
  form.append('submitter_name', p.submitterName);
  if (p.propertyId)      form.append('property_id',      String(p.propertyId));
  if (p.propertyName)    form.append('property_name',    p.propertyName);
  form.append('subject', p.subject);
  if (p.categoryId)      form.append('category_id',      String(p.categoryId));
  if (p.categoryName)    form.append('category_name',    p.categoryName);
  if (p.assignedToId)    form.append('assigned_to_id',   String(p.assignedToId));
  if (p.assignedToName)  form.append('assigned_to_name', p.assignedToName);
  if (p.priority)        form.append('priority',         p.priority);
  if (p.dueDate)         form.append('due_date',         p.dueDate);
  form.append('notes', p.notes);
  for (const photo of p.photos) form.append('photos', photo);
  return request<CreateIssueResponse>('POST', '/aspire/field/issue', form, true);
}

export async function getAspireEmployees(): Promise<AspireEmployee[]> {
  try {
    const res = await request<{ employees: AspireEmployee[] }>('GET', '/aspire/field/employees');
    return res.employees;
  } catch { return []; }
}

export async function searchFieldOpportunities(q: string): Promise<{ opportunities: FieldOpportunity[] }> {
  return request('GET', `/aspire/field/opportunities/search?q=${encodeURIComponent(q)}`);
}

export async function getOpportunityWorkTickets(opportunityId: number): Promise<{ opportunity_id: number; tickets: FieldWorkTicket[] }> {
  return request('GET', `/aspire/field/opportunities/${opportunityId}/work-tickets`);
}

export interface CompleteTicketResponse {
  success: boolean;
  ticket_id: number;
  photos_uploaded: number;
  submitter: string;
}

export async function completeWorkTicket(
  ticketId: number,
  submitterName: string,
  comment: string,
  photos: File[],
): Promise<CompleteTicketResponse> {
  const form = new FormData();
  form.append('submitter_name', submitterName);
  form.append('comment', comment);
  for (const photo of photos) {
    form.append('photos', photo);
  }
  return request<CompleteTicketResponse>('POST', `/aspire/field/work-ticket/${ticketId}/complete`, form, true);
}

export interface FieldPropertyResult {
  OpportunityID: number;
  OpportunityName: string | null;
  PropertyName: string | null;
  PropertyID: number | null;
  BillingContactID: number | null;
  DivisionName: string | null;
}

export async function searchFieldProperties(q: string): Promise<{ properties: FieldPropertyResult[] }> {
  return request('GET', `/aspire/field/properties/search?q=${encodeURIComponent(q)}`);
}

export interface AspirePicklistItem {
  id: number;
  name: string;
}

export async function getLeadSources(): Promise<AspirePicklistItem[]> {
  try {
    const res = await request<{ lead_sources: Record<string, unknown>[] }>('GET', '/aspire/field/lead-sources');
    return res.lead_sources.map(s => ({
      id:   (s.LeadSourceID ?? s.Id ?? s.id) as number,
      name: (s.LeadSourceName ?? s.Name ?? s.name ?? '') as string,
    })).filter(s => s.name);
  } catch { return []; }
}

export async function getSalesTypes(): Promise<AspirePicklistItem[]> {
  try {
    const res = await request<{ sales_types: Record<string, unknown>[] }>('GET', '/aspire/field/sales-types');
    return res.sales_types.map(s => ({
      id:   (s.SalesTypeID ?? s.Id ?? s.id) as number,
      name: (s.SalesTypeName ?? s.Name ?? s.name ?? '') as string,
    })).filter(s => s.name);
  } catch { return []; }
}

export interface CreateOpportunityResponse {
  success: boolean;
  opportunity_id: string | number;
  opportunity_number: number | null;
  opportunity_name: string;
  photos_uploaded: number;
  submitter: string;
}

export interface FieldOpportunityPayload {
  submitterName: string;
  opportunityName: string;
  divisionId: number;
  estimatedValue: number;
  notes: string;
  photos: File[];
  propertyId?: number;
  propertyNameFyi?: string;
  dueDate?: string;
  startDate?: string;
  endDate?: string;
  leadSourceId?: number;
  leadSourceName?: string;
  salesTypeId?: number;
  salesTypeName?: string;
  salespersonId?: number;
  salespersonName?: string;
  salespersonEmail?: string;
  opportunityType?: string;
}

// ── Estimating Dashboard ───────────────────────────────────────────────────────

export interface EstimatingOpp {
  id: number;
  opp_number: number | null;
  name: string;
  property: string;
  division: string;
  opp_type: string;
  sales_type: string;
  status: string;
  created_date: string | null;
  due_date: string | null;
  proposed_date: string | null;
  start_date: string | null;
  last_activity_date: string | null;
  estimated_value: number;
  days_old: number;
  days_until_due: number | null;
  turnaround_days: number | null;
  turnaround_limit: number;
  urgency: 'overdue' | 'urgent' | 'soon' | 'ok' | 'no-date';
  alert_level: 'ok' | 'warning' | 'overdue';
  alerts: string[];
  is_tier1: boolean;
}

export interface EstimatingStage {
  stage: string;
  opportunities: EstimatingOpp[];
}

export interface EstimatingSalesperson {
  name: string;
  total: number;
  total_value: number;
  overdue: number;
  alert_overdue: number;
  alert_warning: number;
  stages: EstimatingStage[];
}

export interface EstimatingDashboardData {
  summary: {
    total: number;
    total_value: number;
    overdue: number;
    due_this_week: number;
    tier1_count: number;
    alert_overdue: number;
    alert_warning: number;
    tier1_overdue: number;
  };
  sales_types: string[];
  phases: string[];
  divisions: string[];
  salespeople: EstimatingSalesperson[];
}

export async function sendEstimatingDigest(): Promise<{ ok: boolean; sent: number; recipients: string[] }> {
  return request('POST', '/dashboard/estimating/send-digest');
}

export async function getEstimatingDashboard(): Promise<EstimatingDashboardData> {
  return request<EstimatingDashboardData>('GET', '/dashboard/estimating');
}

// ── Activities Dashboard ──────────────────────────────────────────────────────

export interface Activity {
  id: number;
  number: number | null;
  subject: string;
  activity_type: string;
  status: string;
  priority: string;
  category: string;
  issue_number: number | null;
  issue_url: string | null;
  assigned_to: string[];
  creator?: string;
  comments: { meta: string; text: string }[];
  property_id: number | null;
  property_name: string;
  due_date: string | null;
  start_date: string | null;
  complete_date: string | null;
  created_date: string | null;
  opportunity_id: number | null;
  work_ticket_id: number | null;
  is_milestone: boolean;
  days_until_due: number | null;
  urgency: 'overdue' | 'urgent' | 'soon' | 'ok' | 'no-date';
  regarding_name: string | null;
  regarding_url: string | null;
}

export interface ActivitiesDashboardData {
  summary: { total: number; overdue: number; due_this_week: number; milestones: number };
  activity_types: string[];
  statuses: string[];
  priorities: string[];
  categories: string[];
  assigned_to_list: string[];
  creator_list?: string[];
  activities: Activity[];
}

export async function getActivitiesDashboard(showCompleted = false, includeEmails = false): Promise<ActivitiesDashboardData> {
  return request<ActivitiesDashboardData>('GET', `/dashboard/activities?show_completed=${showCompleted}&include_emails=${includeEmails}`);
}

// ── User management (admin only) ─────────────────────────────────────────────

// Divisions a user can belong to (many-per-user). Keep in sync with backend VALID_DIVISIONS.
export const DIVISIONS = [
  'Construction',
  'Residential Maintenance',
  'Commercial Maintenance',
  'Irrigation',
] as const;

export interface DivisionMembership {
  division: string;
  is_default: boolean;
}

export interface UserRecord {
  id: number;
  email: string;
  name: string;
  phone: string | null;
  role: 'admin' | 'staff';
  active: boolean | number;
  created_at: string;
  last_login: string | null;
  divisions?: DivisionMembership[];
  areas?: Area[];
  aspire_contact_id?: number | null;
  welcome_sent_at?: string | null;
}

export async function listUsers(): Promise<UserRecord[]> {
  const res = await request<{ users: UserRecord[] }>('GET', '/auth/users');
  return res.users;
}

// ── Aspire identity bridge ──────────────────────────────────────────────────
// Email-match app users to Aspire employees, storing each match's ContactID on the user.
export interface AspireLinkEntry { id: number; name: string; email: string; aspire_contact_id?: number; aspire_name?: string; contact_id?: number; }
export interface AspireLinkResult {
  dry_run: boolean;
  counts: { app_users: number; aspire_employees_with_email: number; linked: number;
            already_linked: number; unmatched_users: number; unmatched_employees: number; };
  linked: AspireLinkEntry[];
  already_linked: AspireLinkEntry[];
  unmatched_users: AspireLinkEntry[];
  unmatched_employees: AspireLinkEntry[];
}
export async function linkAspireContacts(dryRun = false): Promise<AspireLinkResult> {
  return request('POST', `/auth/users/link-aspire?dry_run=${dryRun}`);
}

// ── Sales email auto-capture (admin) ─────────────────────────────────────────
export interface EmailCaptureConfig {
  enabled: boolean; mailboxes: string[]; poll_minutes: number; backfill_days: number; store_full_body: boolean;
}
export interface EmailCaptureMailboxReport {
  mailbox: string; since: string; scanned: number; matched: number; written: number;
  skipped_dup: number; out_of_scope: number; error?: string | null;
  samples: { direction: string; with: string; subject: string; at: string }[];
}
export interface EmailCaptureReport {
  ok: boolean; dry_run?: boolean; error?: string;
  totals: { scanned: number; matched: number; written: number; skipped_dup: number; out_of_scope: number };
  mailboxes: EmailCaptureMailboxReport[];
}
export interface EmailCaptureSettings {
  config: EmailCaptureConfig; index_emails: number;
  cursors: { mailbox: string; last_seen: string; updated_at: string }[];
  last_run: string | null; last_report: EmailCaptureReport | null;
}
export async function getEmailCaptureSettings(): Promise<EmailCaptureSettings> {
  return request('GET', '/sales/email-capture/settings');
}
export async function updateEmailCaptureSettings(patch: Partial<EmailCaptureConfig>): Promise<{ ok: boolean; config: EmailCaptureConfig }> {
  return request('PUT', '/sales/email-capture/settings', patch as unknown as Record<string, unknown>);
}
export async function syncEmailCaptureContacts(): Promise<{ ok: boolean; contacts: number; emails: number }> {
  return request('POST', '/sales/email-capture/sync-contacts');
}
export async function runEmailCapture(dryRun = true, backfillDays?: number): Promise<EmailCaptureReport> {
  const q = backfillDays != null ? `&backfill_days=${backfillDays}` : '';
  return request('POST', `/sales/email-capture/run?dry_run=${dryRun}${q}`);
}

export async function createUser(data: {
  email: string; name: string; password: string; role: string; phone?: string;
  divisions?: DivisionMembership[]; areas?: Area[];
}): Promise<UserRecord> {
  return request('POST', '/auth/users', data);
}

export async function updateUser(id: number, data: {
  name?: string; email?: string; role?: string; active?: boolean; phone?: string | null;
  divisions?: DivisionMembership[]; areas?: Area[];
}): Promise<UserRecord> {
  return request('PUT', `/auth/users/${id}`, data);
}

export async function resetUserPassword(id: number, password: string): Promise<void> {
  await request('POST', `/auth/users/${id}/reset-password`, { password });
}

// Create a training-only account and email the person a login (username + temp password + a
// request to change it). Returns whether the welcome email actually went out.
export async function provisionTrainingUser(data: { name: string; email: string; phone?: string }):
  Promise<{ id: number; email: string; name: string; areas: Area[]; sent: boolean; from: string | null; welcome_sent_at: string | null }> {
  return request('POST', '/auth/users/provision-training', data);
}

// Re-send the welcome email to an existing user with a fresh temporary password (their old one
// stops working). The email is sent before the password changes, so a send failure won't lock them out.
export async function sendWelcomeEmail(id: number): Promise<{ sent: boolean; from: string | null; email: string; welcome_sent_at: string | null }> {
  return request('POST', `/auth/users/${id}/send-welcome`, {});
}

export async function changeMyPassword(currentPassword: string, newPassword: string): Promise<void> {
  await request('POST', '/auth/change-password', { current_password: currentPassword, new_password: newPassword });
}

export async function createFieldOpportunity(p: FieldOpportunityPayload): Promise<CreateOpportunityResponse> {
  const form = new FormData();
  form.append('submitter_name', p.submitterName);
  form.append('opportunity_name', p.opportunityName);
  form.append('division_id', String(p.divisionId));
  form.append('estimated_value', String(p.estimatedValue));
  form.append('notes', p.notes);
  if (p.propertyId)      form.append('property_id',      String(p.propertyId));
  if (p.propertyNameFyi) form.append('property_name_fyi', p.propertyNameFyi);
  if (p.dueDate)         form.append('due_date',          p.dueDate);
  if (p.startDate)       form.append('start_date',        p.startDate);
  if (p.endDate)         form.append('end_date',          p.endDate);
  if (p.leadSourceId)    form.append('lead_source_id',    String(p.leadSourceId));
  if (p.leadSourceName)  form.append('lead_source_name',  p.leadSourceName);
  if (p.salesTypeId)      form.append('sales_type_id',      String(p.salesTypeId));
  if (p.salesTypeName)    form.append('sales_type_name',    p.salesTypeName);
  if (p.salespersonId)    form.append('salesperson_id',     String(p.salespersonId));
  if (p.salespersonName)  form.append('salesperson_name',   p.salespersonName);
  if (p.salespersonEmail) form.append('salesperson_email',  p.salespersonEmail);
  if (p.opportunityType)  form.append('opportunity_type',   p.opportunityType);
  for (const photo of p.photos) form.append('photos', photo);
  return request<CreateOpportunityResponse>('POST', '/aspire/field/opportunity', form, true);
}

// ── Purchase Orders ───────────────────────────────────────────────────────────

export interface POVendor {
  vendor_id:   number | null;
  vendor_name: string;
  preferred:   boolean;
}

export interface POJobResult {
  type:              'work_ticket' | 'opportunity';
  opportunity_id:    number | null;
  opportunity_name:  string | null;
  property_name:     string | null;
  work_ticket_id:    number | null;
  work_ticket_num:   number | null;
  work_ticket_title: string | null;
  status:            string | null;
  date:              string | null;
}

export interface POWorkTicket {
  WorkTicketID:         number;
  WorkTicketNumber:     number;
  WorkTicketTitle:      string | null;
  WorkTicketStatusName: string | null;
  ScheduledStartDate:   string | null;
  PropertyName:         string | null;
}

export interface POLineItem {
  description:     string;
  qty:             number;
  unit_cost:       number;
  uom:             string;
  catalog_item_id?: number | null;
}

export interface POResult {
  success:        boolean;
  receipt_id:     number | null;
  receipt_number: number | null;  // display number shown in Aspire UI
  display_number: number | null;  // receipt_number ?? receipt_id
  vendor_name:    string;
  total:          number;
  items:          number;
  requester:      string;
  job_name:       string | null;
}

export interface POUomType { id: number; name: string; }

export interface CatalogItem {
  id:        number;
  name:      string;
  code:      string;
  unit_cost: number;
  uom:       string;
}

export async function searchCatalogItems(q: string): Promise<CatalogItem[]> {
  const r = await request<{ items: CatalogItem[] }>('GET', `/aspire/field/purchase-order/catalog-items?q=${encodeURIComponent(q)}`);
  return r.items;
}

export async function getPOUomTypes(): Promise<POUomType[]> {
  const r = await request<{ uom_types: POUomType[] }>('GET', '/aspire/field/purchase-order/uom-types');
  return r.uom_types;
}

export async function getPOVendors(q = ''): Promise<{ vendors: POVendor[]; preferred_shown: boolean }> {
  const qs = q ? `?q=${encodeURIComponent(q)}` : '';
  return request('GET', `/aspire/field/purchase-order/vendors${qs}`);
}

export async function searchPOJobs(q: string): Promise<{ results: POJobResult[] }> {
  return request('GET', `/aspire/field/purchase-order/jobs/search?q=${encodeURIComponent(q)}`);
}

export async function getPOWorkTickets(opportunityId: number): Promise<{ tickets: POWorkTicket[] }> {
  return request('GET', `/aspire/field/purchase-order/work-tickets/${opportunityId}`);
}

export interface POTicketItem {
  item_id:         number;
  catalog_item_id: number | null;
  name:            string;
  qty:             number;
  unit_cost:       number;
  uom:             string;
}

export async function getWorkTicketMaterials(workTicketId: number): Promise<{ items: POTicketItem[] }> {
  return request('GET', `/aspire/field/purchase-order/work-ticket-items/${workTicketId}`);
}

export interface NewReceipt {
  receipt_id:     number;
  display_number: number;
  vendor_id:      number;
  vendor_name:    string;
  received_date:  string;
  note_snippet:   string;
  total:          number;
  aspire_url?:    string;
}

export async function getNewReceipts(): Promise<NewReceipt[]> {
  const r = await request<{ receipts: NewReceipt[] }>('GET', '/aspire/field/purchase-order/new-receipts');
  return r.receipts;
}

export async function amendPOVendor(p: {
  receiptId:  number;
  vendorId:   number;
  vendorName: string;
}): Promise<{ success: boolean; display_number: number; old_vendor: string; vendor_name: string }> {
  const form = new FormData();
  form.append('receipt_id',  String(p.receiptId));
  form.append('vendor_id',   String(p.vendorId));
  form.append('vendor_name', p.vendorName);
  return request('POST', '/aspire/field/purchase-order/amend-vendor', form, true);
}

export async function createPurchaseOrder(p: {
  requesterName: string;
  vendorId:      number;
  vendorName:    string;
  workTicketId?: number | null;
  opportunityId?: number | null;
  jobName?:      string | null;
  notes?:        string;
  items:         POLineItem[];
}): Promise<POResult> {
  const form = new FormData();
  form.append('requester_name', p.requesterName);
  form.append('vendor_id',      String(p.vendorId));
  form.append('vendor_name',    p.vendorName);
  if (p.workTicketId)  form.append('work_ticket_id',  String(p.workTicketId));
  if (p.opportunityId) form.append('opportunity_id',  String(p.opportunityId));
  if (p.jobName)       form.append('job_name',         p.jobName);
  form.append('notes',      p.notes ?? '');
  form.append('items_json', JSON.stringify(p.items));
  return request<POResult>('POST', '/aspire/field/purchase-order', form, true);
}

// ── Company Documents ─────────────────────────────────────────────────────────

export interface CompanyDocument {
  id:          number;
  title:       string;
  description: string | null;
  folder:      string | null;
  folder_id:   number | null;
  filename:    string;
  file_size:   number | null;
  uploaded_by: string;
  created_at:  string;
}

export interface DocumentFolder {
  id:         number;
  name:       string;
  parent_id:  number | null;
  created_at: string;
}

export async function listFolders(): Promise<DocumentFolder[]> {
  const r = await request<{ folders: DocumentFolder[] }>('GET', '/documents/folders');
  return r.folders;
}
export async function createFolder(name: string, parentId?: number | null): Promise<DocumentFolder> {
  return request('POST', '/documents/folders', { name, parent_id: parentId ?? null });
}
export async function renameFolder(id: number, name: string): Promise<{ ok: boolean }> {
  return request('PATCH', `/documents/folders/${id}`, { name });
}
export async function moveFolder(id: number, parentId: number | null): Promise<{ ok: boolean }> {
  // -1 sentinel = move to root
  return request('PATCH', `/documents/folders/${id}`, { parent_id: parentId === null ? -1 : parentId });
}
export async function deleteFolder(id: number): Promise<{ ok: boolean }> {
  return request('DELETE', `/documents/folders/${id}`);
}
export async function moveDocument(docId: number, folderId: number | null): Promise<{ ok: boolean }> {
  return request('PATCH', `/documents/${docId}/move`, { folder_id: folderId });
}

export async function listDocuments(): Promise<CompanyDocument[]> {
  const r = await request<{ documents: CompanyDocument[] }>('GET', '/documents');
  return r.documents;
}

export function getDocumentFileUrl(id: number): string {
  return `${BASE}/documents/${id}/file`;
}

export async function uploadDocument(p: {
  title:       string;
  description?: string;
  folder?:     string;
  folderId?:   number | null;
  file:        File;
}): Promise<CompanyDocument> {
  const form = new FormData();
  form.append('title', p.title);
  if (p.description) form.append('description', p.description);
  if (p.folder)      form.append('folder', p.folder);
  if (p.folderId != null) form.append('folder_id', String(p.folderId));
  form.append('file', p.file);
  const token = localStorage.getItem('ap_token');
  const res = await fetch(`${BASE}/documents`, {
    method: 'POST',
    headers: token ? { Authorization: `Bearer ${token}` } : {},
    body: form,
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error((err as { detail?: string }).detail || 'Upload failed');
  }
  return res.json();
}

export async function deleteDocument(id: number): Promise<void> {
  await request('DELETE', `/documents/${id}`);
}

// ── Push notifications ────────────────────────────────────────────────────────

/** Fetch the VAPID public key needed to create a push subscription. */
export async function getVapidPublicKey(): Promise<string> {
  const r = await request<{ public_key: string }>('GET', '/push/vapid-public-key');
  return r.public_key;
}

/** Register (or refresh) a push subscription with the backend. */
export async function savePushSubscription(sub: {
  endpoint: string;
  p256dh: string;
  auth: string;
}): Promise<void> {
  await request('POST', '/push/subscribe', sub);
}

/** Send a push notification to all subscribed devices. */
export async function sendPushNotification(payload: {
  title: string;
  body: string;
  url?: string;
}): Promise<{ sent: number; failed: number }> {
  return request('POST', '/push/notify', { url: '/field/documents', ...payload });
}

// ── Safety Program library ────────────────────────────────────────────────────
export interface SafetyDoc {
  id: number; slug: string; title: string; category: string;
  layer: number | null; code: string | null; summary: string | null;
  version: string | null; status?: string; field_visible?: boolean;
  sort_order?: number; updated_by?: string | null; updated_at?: string | null;
  html?: string;
}
/** Published, field-visible safety docs WITH html — for the field handbook (client-side search). */
export async function listSafetyProgram(): Promise<SafetyDoc[]> {
  const r = await request<{ documents: SafetyDoc[] }>('GET', '/safety/program');
  return r.documents;
}
export async function adminListSafetyDocs(): Promise<SafetyDoc[]> {
  const r = await request<{ documents: SafetyDoc[] }>('GET', '/safety/program/admin/all');
  return r.documents;
}
export async function adminGetSafetyDoc(id: number): Promise<SafetyDoc & { version_count: number }> {
  return request('GET', `/safety/program/admin/${id}`);
}
export type SafetyDocInput = Partial<Omit<SafetyDoc, 'id'>> & { title: string; html: string };
export async function createSafetyDoc(body: SafetyDocInput): Promise<{ id: number; slug: string }> {
  return request('POST', '/safety/program/admin', body);
}
export async function updateSafetyDoc(id: number, body: SafetyDocInput): Promise<{ id: number; ok: boolean }> {
  return request('PUT', `/safety/program/admin/${id}`, body);
}
export async function publishSafetyDoc(id: number, published: boolean): Promise<{ id: number; status: string }> {
  return request('POST', `/safety/program/admin/${id}/publish`, { published });
}
export async function deleteSafetyDoc(id: number): Promise<{ id: number; deleted: boolean }> {
  return request('DELETE', `/safety/program/admin/${id}`);
}
export async function listSafetyDocVersions(id: number): Promise<{ id: number; version: string | null; title: string; saved_by: string | null; saved_at: string }[]> {
  const r = await request<{ versions: any[] }>('GET', `/safety/program/admin/${id}/versions`);
  return r.versions;
}

// ── JHSC Safety Meetings ──────────────────────────────────────────────────────
export type MeetingType = 'monthly' | 'quarterly' | 'special';
export type MeetingStatus = 'draft' | 'posted';
export type MeetingItemType = 'topic' | 'incident' | 'action';
export type MeetingItemStatus = 'open' | 'in_progress' | 'done';

export interface SafetyMeetingSummary {
  id: number; meeting_date: string; meeting_time: string | null; location: string | null;
  meeting_type: MeetingType; chair: string | null; attendees: string | null;
  quorum_met: number; agenda: string | null; minutes: string | null;
  next_meeting: string | null; status: MeetingStatus;
  posted_at: string | null; posted_by: string | null;
  updated_by: string | null; updated_at: string | null; created_at: string;
  item_count?: number; open_actions?: number;
}
export interface SafetyMeetingItem {
  id: number; meeting_id: number; item_type: MeetingItemType; incident_id: number | null;
  title: string | null; discussion: string | null; corrective_action: string | null;
  recommendation: string | null;
  assignee: string | null; due_date: string | null; status: MeetingItemStatus; sort_order: number;
  // joined incident fields (admin detail)
  inc_date?: string | null; inc_severity?: string | null; inc_type?: string | null;
  inc_location?: string | null; inc_description?: string | null; inc_status?: string | null;
  inc_reporter?: string | null;
}
export interface SafetyMeetingDetail extends SafetyMeetingSummary { items: SafetyMeetingItem[]; }
export interface OpenIncidentRow {
  id: number; incident_date: string; reporter_name: string; location: string | null;
  incident_type: string; severity: string; description: string; status: string;
}
export type MeetingInput = {
  meeting_date: string; meeting_time?: string; location?: string; meeting_type?: MeetingType;
  chair?: string; attendees?: string; quorum_met?: boolean; agenda?: string;
  minutes?: string; next_meeting?: string; updated_by?: string;
};
export type MeetingItemInput = {
  item_type?: MeetingItemType; incident_id?: number | null; title?: string; discussion?: string;
  corrective_action?: string; recommendation?: string; assignee?: string; due_date?: string;
  status?: MeetingItemStatus; sort_order?: number;
};

export async function listSafetyMeetings(status?: MeetingStatus): Promise<SafetyMeetingSummary[]> {
  const r = await request<{ meetings: SafetyMeetingSummary[] }>('GET', `/safety/meetings${status ? `?status=${status}` : ''}`);
  return r.meetings;
}
export async function getSafetyMeeting(id: number): Promise<SafetyMeetingDetail> {
  return request('GET', `/safety/meetings/${id}`);
}
export async function listOpenIncidentsForReview(): Promise<OpenIncidentRow[]> {
  const r = await request<{ incidents: OpenIncidentRow[] }>('GET', '/safety/meetings/open-incidents');
  return r.incidents;
}
export async function createSafetyMeeting(body: MeetingInput): Promise<{ id: number; status: string }> {
  return request('POST', '/safety/meetings', body);
}
export async function updateSafetyMeeting(id: number, body: MeetingInput): Promise<SafetyMeetingDetail> {
  return request('PUT', `/safety/meetings/${id}`, body);
}
export async function deleteSafetyMeeting(id: number): Promise<{ id: number; deleted: boolean }> {
  return request('DELETE', `/safety/meetings/${id}`);
}
export async function addSafetyMeetingItem(meetingId: number, body: MeetingItemInput): Promise<{ id: number }> {
  return request('POST', `/safety/meetings/${meetingId}/items`, body);
}
export async function updateSafetyMeetingItem(itemId: number, body: MeetingItemInput): Promise<{ id: number; status: string }> {
  return request('PUT', `/safety/meetings/items/${itemId}`, body);
}
export async function deleteSafetyMeetingItem(itemId: number): Promise<{ id: number; deleted: boolean }> {
  return request('DELETE', `/safety/meetings/items/${itemId}`);
}
export async function postSafetyMeeting(id: number, posted_by?: string): Promise<{ id: number; status: string }> {
  return request('POST', `/safety/meetings/${id}/post`, { posted_by });
}
export async function unpostSafetyMeeting(id: number): Promise<{ id: number; status: string }> {
  return request('POST', `/safety/meetings/${id}/unpost`, {});
}
/** Bulk-pull all unresolved incidents into a meeting; recommend=true also AI-recommends policy actions. */
export async function loadAllOpenIncidents(meetingId: number, recommend = true): Promise<{ added: number; recommendations: number; recommendation_errors: number }> {
  return request('POST', `/safety/meetings/${meetingId}/load-incidents?recommend=${recommend}`, {});
}
export async function recommendAllMeetingItems(meetingId: number, overwrite = false): Promise<{ recommendations: number; recommendation_errors: number }> {
  return request('POST', `/safety/meetings/${meetingId}/recommend-all?overwrite=${overwrite}`, {});
}
export async function recommendMeetingItem(itemId: number): Promise<{ id: number; recommendation: string }> {
  return request('POST', `/safety/meetings/items/${itemId}/recommend`, {});
}
/** Posted meetings for the field app (no auth). */
export async function listFieldSafetyMeetings(): Promise<SafetyMeetingSummary[]> {
  const r = await request<{ meetings: SafetyMeetingSummary[] }>('GET', '/safety/meetings/field');
  return r.meetings;
}
export async function getFieldSafetyMeeting(id: number): Promise<SafetyMeetingDetail> {
  return request('GET', `/safety/meetings/field/${id}`);
}

// ── Site Inspections ──────────────────────────────────────────────────────────

export interface ChecklistItem {
  category: string;
  item:     string;
  result:   'pass' | 'fail' | 'na';
  notes?:   string;
}

export interface ActionItem {
  id?:           number;
  description:   string;
  assigned_to?:  string;
  due_date?:     string;
  status?:       'open' | 'resolved';
  resolved_notes?: string;
  resolved_at?:  string;
  created_at?:   string;
  // joined from site_inspections
  site_name?:        string;
  inspection_date?:  string;
  inspection_id?:    number;
}

export interface InspectionSummary {
  id:              number;
  inspection_date: string;
  site_name:       string;
  inspector_name:  string;
  overall_result:  'pass' | 'conditional' | 'fail';
  notes:           string | null;
  crew_present:    string;
  checklist_count: number;
  fail_count:      number;
  action_count:    number;
  open_actions:    number;
  created_at:      string;
}

export interface InspectionDetail extends Omit<InspectionSummary, 'crew_present'> {
  crew_present:  string[];
  checklist:     (ChecklistItem & { id: number; inspection_id: number })[];
  action_items:  ActionItem[];
  photo_r2_key:  string | null;
}

export interface InspectionPayload {
  inspection_date: string;
  site_name:       string;
  inspector_name:  string;
  crew_present:    string[];
  overall_result:  'pass' | 'conditional' | 'fail';
  notes?:          string;
  checklist:       ChecklistItem[];
  actions:         Omit<ActionItem, 'id' | 'status' | 'resolved_notes' | 'resolved_at' | 'created_at'>[];
  photo?:          File;
}

export async function submitInspection(p: InspectionPayload): Promise<{ id: number }> {
  const form = new FormData();
  form.append('inspection_date', p.inspection_date);
  form.append('site_name',       p.site_name);
  form.append('inspector_name',  p.inspector_name);
  form.append('crew_present',    JSON.stringify(p.crew_present));
  form.append('overall_result',  p.overall_result);
  if (p.notes) form.append('notes', p.notes);
  form.append('checklist_json',  JSON.stringify(p.checklist));
  form.append('actions_json',    JSON.stringify(p.actions));
  if (p.photo) form.append('photo', p.photo, p.photo.name);
  return request('POST', '/safety/inspections', form, true);
}

export async function listInspections(params?: {
  start_date?: string; end_date?: string; site_name?: string; result?: string;
}): Promise<InspectionSummary[]> {
  const qs = new URLSearchParams();
  if (params?.start_date) qs.set('start_date', params.start_date);
  if (params?.end_date)   qs.set('end_date',   params.end_date);
  if (params?.site_name)  qs.set('site_name',  params.site_name);
  if (params?.result)     qs.set('result',      params.result);
  const r = await request<{ inspections: InspectionSummary[] }>(
    'GET', `/safety/inspections${qs.toString() ? '?' + qs : ''}`
  );
  return r.inspections;
}

export async function getInspection(id: number): Promise<InspectionDetail> {
  return request('GET', `/safety/inspections/${id}`);
}

export async function listOpenActionItems(): Promise<ActionItem[]> {
  const r = await request<{ action_items: ActionItem[] }>(
    'GET', '/safety/inspections/action-items/open'
  );
  return r.action_items;
}

export async function resolveActionItem(id: number, notes?: string): Promise<void> {
  await request('PATCH', `/safety/inspections/action-items/${id}/resolve`, { resolved_notes: notes });
}

export async function reopenActionItem(id: number): Promise<void> {
  await request('PATCH', `/safety/inspections/action-items/${id}/reopen`, {});
}

// ── Field safety incident reports ─────────────────────────────────────────────
export interface IncidentSummary {
  id:            number;
  incident_date: string;
  incident_time: string | null;
  reporter_name: string;
  location:      string | null;
  incident_type: string;
  severity:      string;
  description:   string;
  status:        string;
  created_at:    string;
  photo_count:   number;
  signed_off_by: string | null;
  employee_signed_off_by: string | null;
}
export interface IncidentDetail extends IncidentSummary {
  people_involved:    string | null;
  injury_description: string | null;
  immediate_action:   string | null;
  witnesses:          string | null;
  reported_worksafe:  number | null;
  property_damage:    number | null;
  property_damage_desc: string | null;
  sent_to_medical:    number | null;
  contributing_factors: string[];
  signed_off_at:      string | null;
  employee_signed_off_at: string | null;
  reviewed_by:        string | null;
  reviewed_at:        string | null;
  photo_urls:         string[];
}
export interface IncidentPayload {
  incident_date:       string;
  incident_time?:      string;
  reporter_name:       string;
  location?:           string;
  incident_type:       string;
  severity:            string;
  people_involved?:    string;
  injury_description?: string;
  description:         string;
  immediate_action?:   string;
  witnesses?:          string;
  reported_worksafe?:  boolean;
  property_damage?:    boolean;
  property_damage_desc?: string;
  sent_to_medical?:    boolean;
  contributing_factors?: string[];
  employee_signed_off_by?: string;
  signed_off_by?:      string;
  photos?:             File[];
}
export async function submitIncident(p: IncidentPayload): Promise<{ id: number }> {
  const form = new FormData();
  form.append('incident_date', p.incident_date);
  if (p.incident_time) form.append('incident_time', p.incident_time);
  form.append('reporter_name', p.reporter_name);
  if (p.location) form.append('location', p.location);
  form.append('incident_type', p.incident_type);
  form.append('severity', p.severity);
  if (p.people_involved) form.append('people_involved', p.people_involved);
  if (p.injury_description) form.append('injury_description', p.injury_description);
  form.append('description', p.description);
  if (p.immediate_action) form.append('immediate_action', p.immediate_action);
  if (p.witnesses) form.append('witnesses', p.witnesses);
  if (p.reported_worksafe !== undefined) form.append('reported_worksafe', p.reported_worksafe ? 'yes' : 'no');
  if (p.property_damage !== undefined) form.append('property_damage', p.property_damage ? 'yes' : 'no');
  if (p.property_damage_desc) form.append('property_damage_desc', p.property_damage_desc);
  if (p.sent_to_medical !== undefined) form.append('sent_to_medical', p.sent_to_medical ? 'yes' : 'no');
  form.append('contributing_factors', JSON.stringify(p.contributing_factors || []));
  if (p.employee_signed_off_by) form.append('employee_signed_off_by', p.employee_signed_off_by);
  if (p.signed_off_by) form.append('signed_off_by', p.signed_off_by);
  for (const f of (p.photos || [])) form.append('photos', f, f.name);
  return request('POST', '/safety/incidents', form, true);
}
export async function listIncidents(params?: {
  start_date?: string; end_date?: string; status?: string; severity?: string;
}): Promise<IncidentSummary[]> {
  const qs = new URLSearchParams();
  if (params?.start_date) qs.set('start_date', params.start_date);
  if (params?.end_date)   qs.set('end_date',   params.end_date);
  if (params?.status)     qs.set('status',     params.status);
  if (params?.severity)   qs.set('severity',   params.severity);
  const r = await request<{ incidents: IncidentSummary[] }>(
    'GET', `/safety/incidents${qs.toString() ? '?' + qs : ''}`
  );
  return r.incidents;
}
export async function getIncident(id: number): Promise<IncidentDetail> {
  return request('GET', `/safety/incidents/${id}`);
}
export async function setIncidentStatus(id: number, status: string, reviewed_by?: string): Promise<void> {
  await request('PATCH', `/safety/incidents/${id}/status`, { status, reviewed_by });
}
export async function signOffIncident(id: number, signed_off_by: string, role: 'manager' | 'employee' = 'manager'): Promise<void> {
  await request('PATCH', `/safety/incidents/${id}/signoff`, { signed_off_by, role });
}

// ── Weekly vehicle inspections ────────────────────────────────────────────────
export const VEHICLE_CHECKLIST: { key: string; label: string }[] = [
  { key: 'parking_brake',    label: 'Parking Brake — holds against slight acceleration' },
  { key: 'foot_brake',       label: 'Foot Brake — holds, stops vehicle smoothly' },
  { key: 'clutch_gearshift', label: 'Clutch & Gearshift — shifts smoothly, no jumping/jerking' },
  { key: 'steering',         label: 'Steering — moves smoothly; no "play"' },
  { key: 'lights',           label: 'Lights — headlights, warning, reverse, turn signals' },
  { key: 'battery',          label: 'Battery — check for corrosion & connections' },
  { key: 'dash_panel',       label: 'Dash Control Panel — gauges OK, no warning lights' },
  { key: 'moving_parts',     label: 'All Moving Parts — no strange noises, no belt wear' },
  { key: 'horn',             label: 'Horn — operational' },
  { key: 'visibility',       label: 'Visibility — mirrors adjusted & clean; windows clean/intact' },
  { key: 'wipers',           label: 'Wipers — functioning & intact' },
  { key: 'tires',            label: 'Tires — pressure, tread depth, even wear' },
  { key: 'wheels_fasteners', label: 'Wheels & fasteners — no rim defects, none loose/missing' },
  { key: 'seat_belts',       label: 'Seat belts — in good condition' },
  { key: 'backup_alarm',     label: 'Back-up alarm — operational (if applicable)' },
  { key: 'hydraulics',       label: 'Hydraulic systems — no leaks, operate smoothly' },
  { key: 'trans_fluid',      label: 'Auto transmission fluid (if applicable, running & in park)' },
  { key: 'fluid_levels',     label: 'Fluid levels — oil, brakes, washer; check leaks, note %' },
  { key: 'def_level',        label: 'DEF level (diesel vehicles)' },
  { key: 'body',             label: 'Body — no new damage, no loose parts' },
  { key: 'load_hitch',       label: 'Load — hitch in good condition' },
  { key: 'first_aid_fire',   label: 'First Aid Kit + Fire extinguisher — stocked/charged' },
];
export interface VehicleInspectionItem { key: string; label: string; result: string; notes?: string | null; }
export interface VehicleInspectionSummary {
  id: number; vehicle_number: string | null; odometer: string | null;
  completed_by: string; inspection_date: string; defect_count: number; created_at: string;
}
export interface VehicleInspectionDetail extends VehicleInspectionSummary {
  items: VehicleInspectionItem[]; notes: string | null;
}
export interface VehicleInspectionPayload {
  vehicle_number?: string; odometer?: string; completed_by: string;
  inspection_date: string; notes?: string; items: VehicleInspectionItem[];
}
export async function submitVehicleInspection(p: VehicleInspectionPayload): Promise<{ id: number; defect_count: number }> {
  return request('POST', '/vehicle/inspections', p);
}
export async function listVehicleInspections(params?: { vehicle_number?: string; only_defects?: boolean }): Promise<VehicleInspectionSummary[]> {
  const qs = new URLSearchParams();
  if (params?.vehicle_number) qs.set('vehicle_number', params.vehicle_number);
  if (params?.only_defects) qs.set('only_defects', 'true');
  const r = await request<{ inspections: VehicleInspectionSummary[] }>('GET', `/vehicle/inspections${qs.toString() ? '?' + qs : ''}`);
  return r.inspections;
}
export async function getVehicleInspection(id: number): Promise<VehicleInspectionDetail> {
  return request('GET', `/vehicle/inspections/${id}`);
}

// ── Project Hazard Assessment (PHA) ───────────────────────────────────────────
export interface PHAPhoto { key: string; url: string | null; }
export interface PHARecord {
  id:              number;
  opportunity_id:  number | null;
  pha_number:      string | null;
  project_name:    string | null;
  site_address:    string | null;
  status:          'draft' | 'submitted';
  created_by:      string | null;
  created_at:      string | null;
  updated_at:      string | null;
  submitted_at:    string | null;
  submitted_by:    string | null;
  payload:         Record<string, unknown>;
  photos:          PHAPhoto[];
}
export interface PHASummary {
  id:              number;
  opportunity_id:  number | null;
  pha_number:      string | null;
  project_name:    string | null;
  site_address:    string | null;
  status:          'draft' | 'submitted';
  created_by:      string | null;
  created_at:      string | null;
  updated_at:      string | null;
  submitted_at:    string | null;
  submitted_by:    string | null;
  photo_count:     number;
  hazard_count:    number;
  assessment_date: string | null;
}
export async function createPHA(body: { opportunity_id?: number | null; project_name?: string; site_address?: string; created_by?: string; payload?: Record<string, unknown> }): Promise<PHARecord> {
  return request('POST', '/safety/pha', body);
}
export async function updatePHA(id: number, body: { opportunity_id?: number | null; project_name?: string; site_address?: string; payload?: Record<string, unknown> }): Promise<PHARecord> {
  return request('PUT', `/safety/pha/${id}`, body);
}
export async function submitPHA(id: number, submitted_by?: string): Promise<PHARecord> {
  return request('POST', `/safety/pha/${id}/submit`, { submitted_by });
}
export async function getPHA(id: number): Promise<PHARecord> {
  return request('GET', `/safety/pha/${id}`);
}
export async function listPHA(params?: { opportunity_id?: number; status?: string }): Promise<PHASummary[]> {
  const qs = new URLSearchParams();
  if (params?.opportunity_id != null) qs.set('opportunity_id', String(params.opportunity_id));
  if (params?.status) qs.set('status', params.status);
  const r = await request<{ assessments: PHASummary[] }>('GET', `/safety/pha${qs.toString() ? '?' + qs : ''}`);
  return r.assessments;
}
export async function uploadPHAPhoto(id: number, file: File): Promise<PHAPhoto> {
  const form = new FormData();
  form.append('file', file);
  return request('POST', `/safety/pha/${id}/photo`, form, true);
}
export async function deletePHAPhoto(id: number, key: string): Promise<{ ok: boolean }> {
  return request('DELETE', `/safety/pha/${id}/photo`, { key });
}
export async function deletePHA(id: number): Promise<{ ok: boolean }> {
  return request('DELETE', `/safety/pha/${id}`);
}
export interface PHAPrefill {
  project_name: string | null; project_manager: string | null;
  client_name: string | null; client_contact: string | null; onsite_client_rep: string | null;
  site_address: string | null; municipality: string | null; zoning: string | null;
}
export async function getPHAPrefill(oppId: number): Promise<PHAPrefill> {
  return request('GET', `/aspire/field/pha-prefill/${oppId}`);
}

// ── Construction Weekly Schedule board ────────────────────────────────────────
export interface ScheduleCrew { id?: number; name: string; }
export interface CrewMember { id: number; name: string; active: boolean; sort_order: number; }
export type ScheduleStatus = 'tentative' | 'confirmed';
export interface ScheduleBlock {
  id: number; opportunity_id: number | null; job_label: string; start_date: string;
  hours: number | null; hours_per_day: number; include_friday: boolean;
  employees: string[]; lead_name: string; exceptions: string[]; extra_days: number;
  // additions: one-day crew add-ons ("name|date") — extra bodies on a single day
  // that add capacity without joining the job's crew (so the span is unchanged).
  additions: string[];
  // pauses: holds — [start, end] inclusive ranges the job skips (e.g. waiting on
  // concrete). Same work-day count resumes after; the end date moves out.
  pauses: [string, string][];
  note: string | null; status: ScheduleStatus;
  dates: string[]; days_needed: number; budget_days: number; end_date: string;
  scheduled_hours: number; budget_hours: number; over_budget: boolean;
  // catch_up = extended days but scheduled hours still within budget (recovering
  // days lost to exceptions), as opposed to over_budget (more hours than estimated).
  catch_up?: boolean;
  // Actual labour hours logged in Aspire for this job, and % complete (0–1).
  actual_hours?: number | null; pct_complete?: number | null;
}
export interface ScheduleLabel {
  id: number; work_date: string; lead_name: string; job_label: string | null; note: string | null;
}
export interface ScheduleBacklogJob {
  opportunity_id: number; label: string; opportunity_name: string | null;
  opp_number: number | null; hours_est: number | null; start_date: string | null;
}
export interface ScheduleWeek {
  week_start: string; days: string[]; crew: ScheduleCrew[];
  blocks: ScheduleBlock[]; labels: ScheduleLabel[];
  backlog: ScheduleBacklogJob[]; archived: ScheduleBacklogJob[];
}
export async function getScheduleWeek(start?: string, weeks = 1): Promise<ScheduleWeek> {
  const qs = new URLSearchParams();
  if (start) qs.set('start', start);
  if (weeks > 1) qs.set('weeks', String(weeks));
  return request('GET', `/construction/schedule/week${qs.toString() ? '?' + qs : ''}`);
}
export interface ScheduledRevenueJob {
  opportunity_id: number | null; job_label: string | null;
  total_value: number | null; estimate_hours: number | null;
  hours: number; revenue: number;
  est_margin?: number; est_margin_pct?: number | null; act_margin_pct?: number | null;
}
export interface ScheduledRevenue {
  month: string; total_revenue: number;
  total_est_margin?: number; total_est_margin_pct?: number | null;
  total_hours: number;
  available_hours: number; capacity_crew: number; working_days: number;
  off_crew_days: number; hours_per_day: number; utilization_pct: number | null;
  jobs: ScheduledRevenueJob[]; job_count: number; missing_value: number;
}
export async function getScheduledRevenue(month: string): Promise<ScheduledRevenue> {
  return request('GET', `/construction/schedule/revenue?month=${encodeURIComponent(month)}`);
}

// Per-job margin cockpit (read). The inline board panel shows a summary; the agent
// (get_job_margin / plan_job_margin / raise_purchase_order) handles the deep what-if.
export interface JobMarginReceipt {
  receipt_id: number | null; number: number | null; vendor_name: string | null;
  status: string | null; received_date: string | null; cost: number | null; total_with_tax: number | null;
  aspire_url?: string | null;
}
export interface JobMargin {
  opportunity_id: number; name: string | null; number: number | null; property: string | null;
  percent_complete?: number | null;
  revenue: { contract: number | null; basis: string };
  budget: {
    direct_cost: number | null; gross_margin: number | null; gross_margin_pct: number | null;
    overhead: number | null; net_profit: number | null; labor_hours: number | null; labor_cost: number | null;
    direct_categories: { category: string; budget_cost: number | null; budget_hours?: number | null; committed_cost: number | null }[];
  };
  labor: {
    implied_rate: number | null; estimated_hours: number | null; scheduled_hours: number | null;
    hours_variance: number | null; committed_cost: number | null; cost_variance: number | null; actual_hours: number | null;
  };
  actual: { cost: number | null; earned_revenue: number | null; gross_margin_pct: number | null };
  committed: {
    materials: number; equipment: number; sub: number; other: number; labor: number;
    direct_total: number; extra_costs_total: number; receipt_count: number; ticket_count: number;
    receipts: JobMarginReceipt[];
  } | null;
  projection: {
    schedule_adjusted_margin: number | null; schedule_adjusted_pct: number | null;
    committed_adjusted_margin: number | null; committed_adjusted_pct: number | null;
  };
  aspire_url: string | null;
}
export async function getJobMargin(opportunityId: number): Promise<JobMargin> {
  return request('GET', `/construction/schedule/job-margin/${opportunityId}`);
}
export async function listCrew(includeInactive = false): Promise<CrewMember[]> {
  const r = await request<{ crew: CrewMember[] }>('GET', `/construction/schedule/crew${includeInactive ? '?include_inactive=true' : ''}`);
  return r.crew;
}
export async function addCrew(name: string): Promise<{ id: number; name: string }> {
  return request('POST', '/construction/schedule/crew', { name });
}
export async function updateCrew(id: number, body: { name?: string; active?: boolean }): Promise<{ ok: boolean }> {
  return request('PUT', `/construction/schedule/crew/${id}`, body);
}
export async function deleteCrew(id: number): Promise<{ ok: boolean }> {
  return request('DELETE', `/construction/schedule/crew/${id}`);
}
export type BlockInput = {
  opportunity_id?: number | null; job_label: string; start_date: string;
  hours?: number | null; hours_per_day?: number; include_friday?: boolean;
  employees?: string[]; lead_name?: string; note?: string; status?: ScheduleStatus;
  extra_days?: number; exceptions?: string[]; additions?: string[]; pauses?: [string, string][];
};
export async function createBlock(body: BlockInput): Promise<ScheduleBlock> {
  return request('POST', '/construction/schedule/block', body);
}
export async function updateBlock(id: number, body: Partial<BlockInput>): Promise<ScheduleBlock> {
  return request('PUT', `/construction/schedule/block/${id}`, body);
}
export async function deleteBlock(id: number): Promise<{ ok: boolean }> {
  return request('DELETE', `/construction/schedule/block/${id}`);
}
export async function createLabel(body: { work_date: string; lead_name: string; job_label: string; note?: string }): Promise<{ id: number }> {
  return request('POST', '/construction/schedule/assignment', body);
}
export async function deleteLabel(id: number): Promise<{ ok: boolean }> {
  return request('DELETE', `/construction/schedule/assignment/${id}`);
}
export async function getJobScope(oppId: number): Promise<{ opportunity_id: number; scope: string }> {
  return request('GET', `/construction/schedule/job/${oppId}/scope`);
}

// ── Client Experience (comms) ─────────────────────────────────────────────────
export interface CxSettings {
  scheduler_name: string; scheduler_email: string; scheduler_title: string; scheduler_phone: string; scheduler_mobile: string;
  supervisor_name: string; supervisor_email: string; supervisor_title: string; supervisor_phone: string; supervisor_mobile: string;
  designer_name: string; designer_email: string; designer_title: string; designer_phone: string; designer_mobile: string;
  sales_name: string; sales_email: string; sales_title: string; sales_phone: string; sales_mobile: string;
  company_phone: string; survey_link: string; review_link: string;
  email_tasks_owner_name: string; email_tasks_owner_email: string; pha_owner_name: string; pha_owner_email: string;
  company_name: string; company_website: string; company_logo_url: string; brand_color: string; email_disclaimer: string;
}
export interface CxTemplate {
  id: number; key: string; title: string; subject: string; body?: string; from_role: string;
  cc?: string; optional: boolean; stage_order: number; active?: boolean;
  sent_count?: number; last_sent_at?: string | null;
}
export interface CxProject {
  opportunity_id: number; context: Record<string, string>; templates: CxTemplate[];
  sends: { template_key: string; subject: string; to_addresses: string; from_name: string; sent_by: string | null; sent_at: string }[];
}
export interface CxRender {
  template_key: string; subject: string; body: string; to: string; cc: string;
  from_email: string; from_name: string; from_role: string;
}
export async function getCxSettings(): Promise<CxSettings> { return request('GET', '/construction/cx/settings'); }
export async function saveCxSettings(s: Partial<CxSettings>): Promise<CxSettings> { return request('PUT', '/construction/cx/settings', s); }
export async function listCxTemplates(): Promise<CxTemplate[]> {
  const r = await request<{ templates: CxTemplate[] }>('GET', '/construction/cx/templates');
  return r.templates;
}
export async function updateCxTemplate(id: number, body: Partial<Pick<CxTemplate, 'title' | 'subject' | 'body' | 'from_role' | 'cc' | 'active'>>): Promise<{ ok: boolean }> {
  return request('PUT', `/construction/cx/templates/${id}`, body);
}
export async function getProjectCx(oppId: number): Promise<CxProject> { return request('GET', `/construction/cx/project/${oppId}`); }
export async function renderCxEmail(oppId: number, template_key: string, overrides?: Record<string, string>): Promise<CxRender> {
  return request('POST', `/construction/cx/project/${oppId}/render`, { template_key, overrides });
}
export async function sendCxEmail(oppId: number, p: { template_key: string; subject: string; body: string; to: string; cc?: string; from_email: string; from_name: string; from_role?: string; sent_by?: string }): Promise<{ ok: boolean }> {
  return request('POST', `/construction/cx/project/${oppId}/send`, p);
}
export async function skipCxAction(opportunity_id: number, action_key: string, skipped_by?: string): Promise<{ ok: boolean }> {
  return request('POST', '/construction/cx/skip', { opportunity_id, action_key, skipped_by });
}
export async function unskipCxAction(opportunity_id: number, action_key: string): Promise<{ ok: boolean }> {
  return request('DELETE', `/construction/cx/skip/${opportunity_id}/${action_key}`);
}
export interface CxSkip { opportunity_id: number; action_key: string; skipped_by: string | null; skipped_at: string }
export async function listCxSkips(): Promise<CxSkip[]> {
  const r = await request<{ skips: CxSkip[] }>('GET', '/construction/cx/skips');
  return r.skips;
}
export async function archiveJob(opportunity_id: number): Promise<{ ok: boolean }> {
  return request('POST', '/construction/schedule/archive', { opportunity_id });
}
export async function unarchiveJob(opportunity_id: number): Promise<{ ok: boolean }> {
  return request('DELETE', `/construction/schedule/archive/${opportunity_id}`);
}

// ── Database backups (D1 → R2) ─────────────────────────────────────────────────
export interface BackupFile { key: string; bytes: number; last_modified: string | null; }
export interface BackupSettings {
  enabled: boolean; hour: number; retention: number;
  weekly_email_to: string; weekly_email_day: number;
  _latest?: BackupFile | null; _count?: number;
}
export interface BackupRunResult {
  ok: boolean; key: string; bytes: number; table_count: number; row_count: number;
  table_counts: Record<string, number>; generated_at: string; pruned: number;
}
export async function runBackup(): Promise<BackupRunResult> {
  return request('POST', '/admin/backup/run');
}
export async function listBackups(): Promise<BackupFile[]> {
  const r = await request<{ backups: BackupFile[] }>('GET', '/admin/backup/list');
  return r.backups;
}
export async function getBackupDownloadUrl(key: string): Promise<string> {
  const r = await request<{ url: string }>('GET', `/admin/backup/download?key=${encodeURIComponent(key)}`);
  return r.url;
}
export async function getBackupSettings(): Promise<BackupSettings> {
  return request('GET', '/admin/backup/settings');
}
export async function saveBackupSettings(s: Partial<BackupSettings>): Promise<BackupSettings> {
  return request('PUT', '/admin/backup/settings', s);
}

// ── Email settings (timing + distribution) ────────────────────────────────────
export interface EmailSettings {
  safety_incident:     { recipients: string };
  project_hazard_assessment: { recipients: string };
  vehicle_inspection:  { recipients: string };
  issues_digest:       { recipients: string; enabled: boolean; hour: number; skip_weekend: boolean };
  project_checkin:     { cc: string; enabled: boolean; hour: number; skip_weekend: boolean };
  daily_reports:       { cc: string; divisions: Record<string, string> };
  training:            { send_from: string; digest_to: string; digest_enabled: boolean; digest_day: number; digest_hour: number };
}
export async function getEmailSettings(): Promise<EmailSettings> {
  return request('GET', '/settings/email');
}
export async function saveEmailSettings(s: EmailSettings): Promise<EmailSettings> {
  return request('PUT', '/settings/email', s as unknown as Record<string, unknown>);
}

// ── Key management ────────────────────────────────────────────────────────────

export interface KeyEntry {
  id:             number;
  name:           string;
  key_type:       'vehicle' | 'property_owner' | 'other';
  description:    string | null;
  property_name:  string | null;
  active:         number;
  created_at:     string;
  current_holder: string | null;
  last_action:    'in' | 'out' | null;
  last_scanned:   string | null;
}

export interface KeyLogEntry {
  id:            number;
  key_id:        number;
  key_name?:     string;
  key_type?:     string;
  employee_name: string;
  action:        'in' | 'out';
  notes:         string | null;
  scanned_at:    string;
}

export async function getKeyEmployees(): Promise<string[]> {
  const r = await request<{ employees: string[] }>('GET', '/keys/employees');
  return r.employees;
}

export async function listKeysPublic(): Promise<KeyEntry[]> {
  const r = await request<{ keys: KeyEntry[] }>('GET', '/keys/list');
  return r.keys;
}

export async function getKey(id: number): Promise<{ key: KeyEntry; checked_out: boolean; log: KeyLogEntry[] }> {
  return request('GET', `/keys/${id}`);
}

export async function scanKey(p: { keyId: number; employeeName: string; action: 'in' | 'out'; notes?: string }): Promise<{ ok: boolean }> {
  const form = new FormData();
  form.append('employee_name', p.employeeName);
  form.append('action', p.action);
  form.append('notes', p.notes ?? '');
  return request('POST', `/keys/${p.keyId}/scan`, form, true);
}

export async function transferKey(p: { keyId: number; employeeName: string; notes?: string }): Promise<{ ok: boolean; from: string; to: string }> {
  const form = new FormData();
  form.append('employee_name', p.employeeName);
  form.append('notes', p.notes ?? '');
  return request('POST', `/keys/${p.keyId}/transfer`, form, true);
}

export async function listKeys(): Promise<KeyEntry[]> {
  const r = await request<{ keys: KeyEntry[] }>('GET', '/keys/');
  return r.keys;
}

export async function createKey(p: { name: string; keyType: string; description?: string; propertyName?: string }): Promise<{ ok: boolean; key_id: number }> {
  const form = new FormData();
  form.append('name',          p.name);
  form.append('key_type',      p.keyType);
  form.append('description',   p.description  ?? '');
  form.append('property_name', p.propertyName ?? '');
  return request('POST', '/keys/', form, true);
}

export async function updateKey(id: number, p: { name?: string; keyType?: string; description?: string; propertyName?: string }): Promise<{ ok: boolean }> {
  const form = new FormData();
  if (p.name         != null) form.append('name',          p.name);
  if (p.keyType      != null) form.append('key_type',      p.keyType);
  if (p.description  != null) form.append('description',   p.description);
  if (p.propertyName != null) form.append('property_name', p.propertyName);
  return request('PATCH', `/keys/${id}`, form, true);
}

export async function deactivateKey(id: number): Promise<{ ok: boolean }> {
  return request('DELETE', `/keys/${id}`);
}

export async function getKeyFullLog(limit = 200): Promise<KeyLogEntry[]> {
  const r = await request<{ log: KeyLogEntry[] }>('GET', `/keys/log/all?limit=${limit}`);
  return r.log;
}

export async function searchAspireProperties(q: string): Promise<{ property_id: number; property_name: string; address: string }[]> {
  const r = await request<{ results: { property_id: number; property_name: string; address: string }[] }>('GET', `/keys/properties/search?q=${encodeURIComponent(q)}`);
  return r.results;
}

// ── Safety Talks ──────────────────────────────────────────────────────────────

export interface SafetyTalkSummary {
  id:             number;
  talk_date:      string;
  topic:          string;
  presenter_name: string;
  job_site:       string | null;
  notes:          string | null;
  photo_url:      string | null;
  attendee_count: number;
  created_at:     string;
}

export interface SafetyTalkDetail extends SafetyTalkSummary {
  attendees: string[];
}

export interface SafetyTalkPayload {
  talk_date:      string;
  topic:          string;
  presenter_name: string;
  job_site?:      string;
  notes?:         string;
  attendees:      string[];
  photo?:         File;
}

export async function createSafetyTalk(p: SafetyTalkPayload): Promise<SafetyTalkDetail> {
  const form = new FormData();
  form.append('talk_date',      p.talk_date);
  form.append('topic',          p.topic);
  form.append('presenter_name', p.presenter_name);
  if (p.job_site) form.append('job_site', p.job_site);
  if (p.notes)    form.append('notes',    p.notes);
  form.append('attendees_json', JSON.stringify(p.attendees));
  if (p.photo)    form.append('photo',    p.photo, p.photo.name);
  return request<SafetyTalkDetail>('POST', '/safety/talks', form, true);
}

export async function deleteSafetyTalk(id: number): Promise<{ ok: boolean; deleted_id: number }> {
  return request('DELETE', `/safety/talks/${id}`);
}

export async function listSafetyTalks(start?: string, end?: string): Promise<SafetyTalkSummary[]> {
  const params = new URLSearchParams();
  if (start) params.set('start_date', start);
  if (end)   params.set('end_date',   end);
  const qs = params.toString() ? '?' + params.toString() : '';
  return request<SafetyTalkSummary[]>('GET', `/safety/talks${qs}`);
}

export async function getSafetyTalk(id: number): Promise<SafetyTalkDetail> {
  return request<SafetyTalkDetail>('GET', `/safety/talks/${id}`);
}

export async function getSafetyTopicTips(topic: string): Promise<{ topic: string; tips: string[] }> {
  return request('GET', `/safety/topic-tips?topic=${encodeURIComponent(topic)}`);
}

// ── Property Hazard Intelligence ──────────────────────────────────────────────

export interface PropertyHazard {
  id:                 number;
  property_id:        number;
  property_name:      string;
  hazard_description: string;
  severity:           'low' | 'medium' | 'high';
  mitigation?:        string;
  photo_url?:         string;
  ai_generated:       boolean;
  reported_by?:       string;
  reported_date:      string;
  active:             boolean;
}

export async function getPropertyHazards(propertyId: number): Promise<PropertyHazard[]> {
  return request<PropertyHazard[]>('GET', `/safety/properties/${propertyId}/hazards`);
}

export async function reportPropertyHazard(
  propertyId: number,
  data: { property_name: string; reported_by?: string; description?: string; photo?: File },
): Promise<{ hazard: PropertyHazard }> {
  const form = new FormData();
  form.append('property_name', data.property_name);
  if (data.reported_by) form.append('reported_by', data.reported_by);
  if (data.description)  form.append('description',  data.description);
  if (data.photo)        form.append('photo', data.photo, data.photo.name);
  return request<{ hazard: PropertyHazard }>('POST', `/safety/properties/${propertyId}/hazards`, form, true);
}

export async function dismissPropertyHazard(propertyId: number, hazardId: number): Promise<void> {
  const form = new FormData();
  form.append('active', 'false');
  await request('PATCH', `/safety/properties/${propertyId}/hazards/${hazardId}`, form, true);
}

// ── Project Check-in System ───────────────────────────────────────────────────

export interface ConstructionLead {
  id:           number;
  aspire_name:  string;
  email:        string;
  display_name: string | null;
  created_at:   string;
}

export interface CheckinStatus {
  id:               number;
  opportunity_name: string;
  property_name:    string;
  lead_name:        string;
  lead_email:       string;
  sent_at:          string;
  responded_at:     string | null;
  remaining_hours:  number | null;
  approach_notes:   string | null;
  blockers:         string | null;
  submitted_at:     string | null;
}

export async function listConstructionLeads(): Promise<ConstructionLead[]> {
  return request('GET', '/construction/checkin/leads');
}

export async function upsertConstructionLead(
  aspire_name: string, email: string, display_name?: string
): Promise<{ ok: boolean }> {
  return request('POST', '/construction/checkin/leads', { aspire_name, email, display_name });
}

export async function deleteConstructionLead(id: number): Promise<{ ok: boolean }> {
  return request('DELETE', `/construction/checkin/leads/${id}`);
}

export async function sendCheckins(month?: string): Promise<{ sent: number; skipped: number; month: string }> {
  const qs = month ? `?month=${month}` : '';
  return request('POST', `/construction/checkin/send${qs}`);
}

export async function getCheckinStatus(month?: string): Promise<CheckinStatus[]> {
  const qs = month ? `?month=${month}` : '';
  return request('GET', `/construction/checkin/status${qs}`);
}

export interface MyProjectResult {
  projects: { opp_id: number; opp_name: string; property: string; status: string; all_done: boolean; hrs_est: number; hrs_act: number; ticket_count: number; latest_date: string }[];
}

export async function myProjectLookup(): Promise<MyProjectResult> {
  return request('GET', `/checkin/my-project`);
}

// ── Portal usage (page views) ─────────────────────────────────────────────────

/** Record that a page was opened. Fire-and-forget; never throws. Works signed in or not. */
export function trackPageView(v: { path: string; tab?: string | null; device?: string; name?: string }): void {
  try {
    const headers: Record<string, string> = { 'Content-Type': 'application/json' };
    const token = localStorage.getItem('ap_token');
    if (token) headers['Authorization'] = `Bearer ${token}`;
    fetch(`${BASE}/usage/pageview`, { method: 'POST', headers, body: JSON.stringify(v), keepalive: true })
      .catch(() => { /* offline — skip */ });
  } catch { /* storage blocked — skip */ }
}

export interface UsagePage { path: string; kind: 'office' | 'field'; views: number; people: number; last_at: string }
export interface UsagePerson {
  who: string; user_id: number | null; kind: 'office' | 'field'; views: number; pages: number;
  days_active: number; last_at: string; top_pages: { path: string; views: number }[];
}
export interface UsageReport {
  days: number; since: string; total_views: number;
  by_page: UsagePage[]; by_person: UsagePerson[]; by_day: { day: string; kind: string; views: number }[];
}
export async function getUsageReport(days = 7): Promise<UsageReport> {
  return request('GET', `/admin/usage?days=${days}`);
}

// ── Training courses ─────────────────────────────────────────────────────────

export interface CourseProgress { done: string[]; finished_at: string | null; assigned?: boolean; due_date?: string | null }

export async function getTrainingProgress(): Promise<{ courses: Record<string, CourseProgress> }> {
  return request('GET', '/training/progress');
}

export async function completeTrainingModule(courseId: string, moduleId: string): Promise<CourseProgress> {
  return request('POST', `/training/courses/${encodeURIComponent(courseId)}/modules/${encodeURIComponent(moduleId)}/complete`);
}

export interface TrainingReport {
  courses: { id: string; title: string; modules: number }[];
  people: {
    user_id: number; name: string; email: string; training_only: boolean;
    courses: Record<string, { done: number; total: number; last_at: string | null; finished_at: string | null; assigned: boolean; due_date: string | null; last_reminded_at?: string | null }>;
  }[];
}

export async function getTrainingReport(): Promise<TrainingReport> {
  return request('GET', '/training/report');
}

export interface AssignablePerson { user_id: number; name: string; email: string; training_only: boolean }

export async function getAssignablePeople(): Promise<{ people: AssignablePerson[] }> {
  return request('GET', '/training/assign/people');
}

/** Assign every listed course to every listed person. dueDate = YYYY-MM-DD or '' for none.
 *  notify = push + email each person about the courses that are NEW to them. */
export async function assignTrainingCourses(courseIds: string[], userIds: number[], dueDate: string, notify = true):
  Promise<{ assigned: number; new: number; notified: number }> {
  return request('POST', '/training/assign', { course_ids: courseIds, user_ids: userIds, due_date: dueDate || null, notify });
}

/** HR: send overdue reminders now (skips anyone already reminded today about that course). */
export async function remindOverdueTraining(): Promise<{ people: number; courses: number }> {
  return request('POST', '/training/assign/remind');
}

/** HR: email the weekly overdue digest now to the Email Settings recipients. */
export async function emailTrainingDigest(): Promise<{ sent: boolean; to?: string[]; overdue: number; due_soon: number; reason?: string }> {
  return request('POST', '/training/assign/digest');
}

export async function unassignTrainingCourse(courseId: string, userId: number): Promise<{ ok: boolean }> {
  return request('DELETE', `/training/assign/${encodeURIComponent(courseId)}/${userId}`);
}
