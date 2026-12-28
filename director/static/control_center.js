/* Voyage Control Center — Access & Capabilities (Wave 1) */
const CC_STATE = {
  overview: null,
  users: [],
  roles: [],
  tokens: [],
  audit: [],
  projects: [],
  nodes: [],
  matrix: null,
  drawer: { userId: null, projectId: '' },
  lastSecret: null,
  roleEditId: null,
  mcp: {
    hub: null, tools: [], audit: [], servers: [], roles: [], projects: [],
    filter: 'all', roleId: 'contributor', projectId: '', editId: null,
    playResult: null, pollTimer: null, auditSince: 0,
  },
  gov: {
    summary: null, rules: [], events: [], approvals: [], templates: [],
    currentTemplate: null, projectId: '', eventFilter: 'all', ruleFilter: '',
    paused: [], metric: null, authorHour: null, pollTimer: null,
    eventsSince: 0, projects: [],
  },
};

const CC_CAP_GROUPS = [
  { key: 'workspace', domain: 'Workspace', capabilities: ['workspace.read', 'workspace.manage'] },
  { key: 'work', domain: 'Work', capabilities: ['work.read', 'work.write', 'work.dispatch', 'work.manage', 'work.override_locks'] },
  { key: 'gates', domain: 'Gates', capabilities: ['gate.view', 'gate.approve', 'gate.approve.protected'] },
  { key: 'mcp_inbound', domain: 'Inbound MCP', capabilities: ['mcp.use', 'mcp.playground', 'mcp.playground.write', 'mcp.tool.voyage_chat', 'mcp.tool.board', 'mcp.tool.decisions', 'mcp.tool.context_search', 'mcp.tool.dispatch', 'mcp.tool.gate_list', 'mcp.tool.task_logs', 'mcp.tool.*'] },
  { key: 'mcp_outbound', domain: 'Outbound MCP', capabilities: ['mcp.server.manage', 'mcp.call.*'] },
  { key: 'daemon', domain: 'Daemon', capabilities: ['daemon.view', 'daemon.dispatch', 'daemon.kill', 'daemon.manage'] },
  { key: 'governance', domain: 'Governance', capabilities: ['governance.read', 'governance.manage'] },
  { key: 'access', domain: 'Access', capabilities: ['access.read', 'access.manage', 'tokens.manage.self', 'tokens.manage'] },
  { key: 'cost', domain: 'Cost', capabilities: ['cost.read', 'cost.manage'] },
  { key: 'audit', domain: 'Audit', capabilities: ['audit.read'] },
];

function ccEsc(s) {
  return String(s == null ? '' : s).replace(/[&<>]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));
}
function ccEscAttr(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}
function ccEl(id) { return document.getElementById(id); }
function ccSet(id, html) { const el = ccEl(id); if (el) el.innerHTML = html; }
function ccCan(cap, projectId) {
  try { return typeof can === 'function' && can(cap, projectId); } catch (_) { return false; }
}
function ccDisabledAttr(cap, projectId) {
  return ccCan(cap, projectId) ? '' : `disabled title="Requires ${ccEscAttr(cap)}"`;
}
function ccModeLabel(mode) {
  return ({ local: 'Local', proxy: 'Trusted Proxy', oidc: 'OIDC' }[mode] || mode || 'Local');
}

function openControlCenter(tab) {
  const view = ccEl('cc-view');
  if (!view) return;
  view.classList.add('show');
  ccSwitchTab(tab || 'access');
  loadAccessCenter();
}
function closeControlCenter() {
  const view = ccEl('cc-view');
  if (view) view.classList.remove('show');
  const drawer = ccEl('cc-access-user-drawer');
  if (drawer) drawer.hidden = true;
  CC_STATE.drawer = { userId: null, projectId: '' };
  ccStopPolls();
}
function ccStopPolls() {
  if (CC_STATE.mcp.pollTimer) { clearInterval(CC_STATE.mcp.pollTimer); CC_STATE.mcp.pollTimer = null; }
  if (CC_STATE.gov.pollTimer) { clearInterval(CC_STATE.gov.pollTimer); CC_STATE.gov.pollTimer = null; }
}
function ccSwitchTab(name) {
  document.querySelectorAll('.cc-tab').forEach(btn => {
    const on = btn.dataset.ccTab === name;
    btn.classList.toggle('on', on);
    btn.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  document.querySelectorAll('.cc-pane').forEach(pane => {
    pane.hidden = pane.dataset.ccPane !== name;
  });
  ccStopPolls();
  if (name === 'access') loadAccessCenter();
  if (name === 'mcp') loadMcpHub();
  if (name === 'governance') loadGovernance();
}
function ccRefreshActive() {
  const active = document.querySelector('.cc-tab.on');
  const name = active ? active.dataset.ccTab : 'access';
  if (name === 'mcp') loadMcpHub();
  else if (name === 'governance') loadGovernance();
  else loadAccessCenter();
}

async function loadAccessCenter() {
  if (typeof loadMeCaps === 'function') {
    try { await loadMeCaps(); } catch (_) {}
  }
  ccRenderIdentity();
  const reqs = [
    api('GET', '/api/admin/access/overview'),
    api('GET', '/api/admin/access/users'),
    api('GET', '/api/admin/access/roles'),
    api('GET', '/api/admin/access/tokens'),
    api('GET', '/api/admin/access/audit?limit=100'),
    api('GET', '/api/daemon/nodes'),
  ];
  const results = await Promise.allSettled(reqs);
  const val = i => (results[i] && results[i].status === 'fulfilled' ? results[i].value : null);
  const ov = val(0);
  const users = val(1);
  const roles = val(2);
  const tokens = val(3);
  const audit = val(4);
  const nodes = val(5);

  CC_STATE.overview = (ov && ov.ok !== false) ? ov : null;
  CC_STATE.users = (users && users.ok !== false && Array.isArray(users.users)) ? users.users : [];
  CC_STATE.roles = (roles && roles.ok !== false && Array.isArray(roles.roles)) ? roles.roles : [];
  CC_STATE.tokens = (tokens && tokens.ok !== false && Array.isArray(tokens.tokens)) ? tokens.tokens
    : ((ME_CAPS && Array.isArray(ME_CAPS.tokens)) ? ME_CAPS.tokens : []);
  CC_STATE.audit = (audit && audit.ok !== false && Array.isArray(audit.audit)) ? audit.audit : [];
  CC_STATE.nodes = (nodes && nodes.ok !== false && Array.isArray(nodes.nodes)) ? nodes.nodes : [];
  CC_STATE.projects = (CC_STATE.overview && Array.isArray(CC_STATE.overview.projects)) ? CC_STATE.overview.projects : [];

  ccRenderUsers(users);
  ccRenderRoles(roles);
  ccRenderRoleForm();
  ccRenderProjects();
  ccRenderTokens(tokens);
  ccRenderTokenForm();
  ccRenderDaemon(nodes);
  ccRenderAudit(audit);
  if (CC_STATE.drawer.userId) ccRenderDrawer();
}

function ccRenderIdentity() {
  const el = ccEl('cc-access-identity');
  if (!el) return;
  const u = (ME_CAPS && ME_CAPS.user) || {};
  const roles = (ME_CAPS && ME_CAPS.roles_global) || [];
  const caps = (ME_CAPS && ME_CAPS.capabilities_global) || [];
  const mode = ccModeLabel(ME_CAPS && ME_CAPS.auth_mode);
  el.innerHTML = `
    <span class="cc-who">${ccEsc(u.display_name || u.id || 'local')}</span>
    <span class="cc-badge">${ccEsc(mode)}</span>
    ${u.is_admin ? '<span class="cc-badge cc-admin">Admin</span>' : ''}
    ${u.email ? `<span class="cc-muted">${ccEsc(u.email)}</span>` : ''}
    <span class="cc-muted">roles: ${roles.length ? roles.map(r => ccEsc(r)).join(', ') : 'none'}</span>
    <span class="cc-muted">· ${caps.length} global capabilit${caps.length === 1 ? 'y' : 'ies'}</span>`;
}

function ccRestrictedHtml(resp, cap) {
  const code = resp && resp.code ? resp.code : 'forbidden';
  const need = (resp && resp.capability) || cap;
  return `<div class="cc-empty">Access restricted · requires <code>${ccEsc(need)}</code> (${ccEsc(code)})</div>`;
}

function ccRenderUsers(resp) {
  const el = ccEl('cc-access-users');
  if (!el) return;
  if (resp && resp.ok === false) {
    el.innerHTML = ccRestrictedHtml(resp, 'access.read');
    const c = ccEl('cc-access-users-count'); if (c) c.textContent = '';
    return;
  }
  const users = CC_STATE.users;
  const count = ccEl('cc-access-users-count');
  if (count) count.textContent = `${users.length} user${users.length === 1 ? '' : 's'}`;
  if (!users.length) {
    el.innerHTML = '<div class="cc-empty">No users provisioned yet.</div>';
    return;
  }
  el.innerHTML = `<table class="cc-tbl"><thead><tr>
    <th>User</th><th>Global roles</th><th>Project memberships</th><th>Overrides</th><th>Status</th>
  </tr></thead><tbody>${users.map(u => `<tr class="cc-user-row" data-user="${ccEscAttr(u.id)}">
    <td><b>${ccEsc(u.display_name || u.id)}</b><div class="cc-muted">${ccEsc(u.email || u.id)}</div></td>
    <td>${(u.roles_global || []).map(r => `<span class="cc-chip">${ccEsc(r)}</span>`).join('') || '<span class="cc-muted">—</span>'}</td>
    <td>${(u.memberships || []).map(m => `<span class="cc-chip">${ccEsc(m.project_id)}: ${ccEsc((m.roles || []).join(', '))}</span>`).join('') || '<span class="cc-muted">—</span>'}</td>
    <td>${Number(u.override_count || 0)}</td>
    <td><span class="cc-status ${u.status === 'active' ? 'on' : 'off'}">${ccEsc(u.status || 'active')}</span></td>
  </tr>`).join('')}</tbody></table>`;
  el.querySelectorAll('.cc-user-row').forEach(row => {
    row.addEventListener('click', () => ccOpenUserDrawer(row.dataset.user));
  });
}

function ccRenderRoles(resp) {
  const el = ccEl('cc-access-roles');
  if (!el) return;
  if (resp && resp.ok === false) {
    el.innerHTML = ccRestrictedHtml(resp, 'access.read');
    const c = ccEl('cc-access-roles-count'); if (c) c.textContent = '';
    return;
  }
  const roles = CC_STATE.roles;
  const count = ccEl('cc-access-roles-count');
  if (count) count.textContent = `${roles.length} role${roles.length === 1 ? '' : 's'}`;
  if (!roles.length) {
    el.innerHTML = '<div class="cc-empty">No roles defined.</div>';
    return;
  }
  const manage = ccCan('access.manage');
  el.innerHTML = roles.map(r => {
    const locked = !!r.locked;
    const caps = (r.capabilities || []).map(c => `<span class="cc-chip cap">${ccEsc(c)}</span>`).join('');
    const editBtn = locked ? '<span class="cc-lock" title="Locked by baseline policy">🔒 locked</span>'
      : `<button class="cc-btn cc-role-edit" data-role="${ccEscAttr(r.id)}" ${manage ? '' : 'disabled title="Requires access.manage"'}>Edit</button>`;
    const delBtn = (!r.builtin && manage)
      ? `<button class="cc-btn danger cc-role-del" data-role="${ccEscAttr(r.id)}">Delete</button>` : '';
    return `<div class="cc-role">
      <div class="cc-role-head"><span>${ccEsc(r.name || r.id)}</span>
        <span class="cc-chip">${ccEsc(r.id)}</span>
        ${r.builtin ? '<span class="cc-badge">preset</span>' : '<span class="cc-badge">custom</span>'}
        <span style="flex:1"></span>${editBtn}${delBtn}</div>
      <div class="cc-role-desc">${ccEsc(r.description || '')}</div>
      <div class="cc-role-caps">${caps || '<span class="cc-muted">no capabilities</span>'}</div>
    </div>`;
  }).join('');
  el.querySelectorAll('.cc-role-edit').forEach(btn => {
    btn.addEventListener('click', () => ccEditRole(btn.dataset.role));
  });
  el.querySelectorAll('.cc-role-del').forEach(btn => {
    btn.addEventListener('click', () => ccDeleteRole(btn.dataset.role));
  });
}

function ccCapCheckboxesHtml(selected) {
  const sel = new Set(selected || []);
  return CC_CAP_GROUPS.map(g => `<div class="cc-cap-group">
    <div class="cc-cap-group-title">${ccEsc(g.domain)}</div>
    ${g.capabilities.map(c => `<label class="cc-cap-row"><span><input type="checkbox" class="cc-role-cap-cb" value="${ccEscAttr(c)}" ${sel.has(c) ? 'checked' : ''}> <code>${ccEsc(c)}</code></span></label>`).join('')}
  </div>`).join('');
}

function ccRenderRoleForm() {
  const el = ccEl('cc-access-role-form');
  if (!el) return;
  const manage = ccCan('access.manage');
  el.innerHTML = `<div class="cc-form">
    <div class="cc-form-row">
      <input id="cc-role-id" type="text" placeholder="role id (optional)">
      <input id="cc-role-name" type="text" placeholder="Role name">
    </div>
    <input id="cc-role-desc" type="text" placeholder="Description">
    <div id="cc-role-caps" class="cc-matrix">${ccCapCheckboxesHtml([])}</div>
    <div class="cc-form-row">
      <button class="cc-btn primary" id="cc-role-save" ${manage ? '' : 'disabled title="Requires access.manage"'}>Create custom role</button>
      <span id="cc-role-msg" class="cc-muted"></span>
    </div>
  </div>`;
  const btn = ccEl('cc-role-save');
  if (btn) btn.addEventListener('click', ccSaveRole);
}

function ccEditRole(roleId) {
  const role = CC_STATE.roles.find(r => r.id === roleId);
  if (!role) return;
  CC_STATE.roleEditId = roleId;
  const el = ccEl('cc-access-role-form');
  if (!el) return;
  const manage = ccCan('access.manage');
  el.innerHTML = `<div class="cc-form">
    <div class="cc-form-row"><b>Edit role ${ccEsc(role.id)}</b></div>
    <input id="cc-role-name" type="text" value="${ccEscAttr(role.name || '')}" placeholder="Role name">
    <input id="cc-role-desc" type="text" value="${ccEscAttr(role.description || '')}" placeholder="Description">
    <div id="cc-role-caps" class="cc-matrix">${ccCapCheckboxesHtml(role.capabilities || [])}</div>
    <div class="cc-form-row">
      <button class="cc-btn primary" id="cc-role-save" ${manage ? '' : 'disabled title="Requires access.manage"'}>Save role</button>
      <button class="cc-btn" id="cc-role-cancel">Cancel</button>
      <span id="cc-role-msg" class="cc-muted"></span>
    </div>
  </div>`;
  const save = ccEl('cc-role-save');
  if (save) save.addEventListener('click', ccSaveRole);
  const cancel = ccEl('cc-role-cancel');
  if (cancel) cancel.addEventListener('click', () => { CC_STATE.roleEditId = null; ccRenderRoleForm(); });
}

async function ccSaveRole() {
  const msg = ccEl('cc-role-msg');
  const caps = Array.from(document.querySelectorAll('.cc-role-cap-cb:checked')).map(cb => cb.value);
  const name = (ccEl('cc-role-name') && ccEl('cc-role-name').value || '').trim();
  const desc = (ccEl('cc-role-desc') && ccEl('cc-role-desc').value || '').trim();
  let res;
  if (CC_STATE.roleEditId) {
    res = await api('PUT', `/api/admin/access/roles/${encodeURIComponent(CC_STATE.roleEditId)}`,
      { name, description: desc, capabilities: caps });
  } else {
    const rid = (ccEl('cc-role-id') && ccEl('cc-role-id').value || '').trim();
    res = await api('POST', '/api/admin/access/roles',
      { id: rid || undefined, name, description: desc, capabilities: caps });
  }
  if (res && res.ok === false) {
    if (msg) msg.textContent = res.error || res.code || 'failed';
    return;
  }
  CC_STATE.roleEditId = null;
  await loadAccessCenter();
}

async function ccDeleteRole(roleId) {
  const res = await api('DELETE', `/api/admin/access/roles/${encodeURIComponent(roleId)}`);
  if (res && res.ok === false) { try { toast(res.error || res.code || 'delete failed'); } catch (_) {} return; }
  await loadAccessCenter();
}

function ccRenderProjects() {
  const el = ccEl('cc-access-projects');
  if (!el) return;
  const projects = CC_STATE.projects.length ? CC_STATE.projects
    : Array.from(new Set(CC_STATE.users.flatMap(u => (u.memberships || []).map(m => m.project_id))))
      .map(id => ({ id, name: id }));
  if (!projects.length) {
    el.innerHTML = '<div class="cc-empty">No projects configured.</div>';
    return;
  }
  const current = CC_STATE.projectPick || projects[0].id;
  const roles = CC_STATE.roles;
  el.innerHTML = `<div class="cc-form">
    <div class="cc-form-row">
      <label class="cc-muted">Project</label>
      <select id="cc-proj-select">${projects.map(p => `<option value="${ccEscAttr(p.id)}" ${p.id === current ? 'selected' : ''}>${ccEsc(p.name || p.id)}</option>`).join('')}</select>
    </div>
    <div id="cc-proj-members"></div>
    <div class="cc-form-row">
      <select id="cc-proj-user">${CC_STATE.users.map(u => `<option value="${ccEscAttr(u.id)}">${ccEsc(u.display_name || u.id)}</option>`).join('')}</select>
      <select id="cc-proj-role">${roles.map(r => `<option value="${ccEscAttr(r.id)}">${ccEsc(r.name || r.id)}</option>`).join('')}</select>
      <button class="cc-btn primary" id="cc-proj-add" ${ccDisabledAttr('access.manage')}>Add member</button>
    </div>
  </div>`;
  const sel = ccEl('cc-proj-select');
  if (sel) sel.addEventListener('change', () => { CC_STATE.projectPick = sel.value; ccRenderProjectMembers(); });
  const add = ccEl('cc-proj-add');
  if (add) add.addEventListener('click', ccAddProjectMember);
  ccRenderProjectMembers();
}

function ccRenderProjectMembers() {
  const box = ccEl('cc-proj-members');
  if (!box) return;
  const pid = (ccEl('cc-proj-select') && ccEl('cc-proj-select').value) || CC_STATE.projectPick || '';
  const members = CC_STATE.users.filter(u => (u.memberships || []).some(m => m.project_id === pid));
  if (!members.length) {
    box.innerHTML = '<div class="cc-empty">No members in this project yet.</div>';
    return;
  }
  box.innerHTML = `<table class="cc-tbl"><thead><tr><th>User</th><th>Roles in project</th></tr></thead><tbody>
    ${members.map(u => {
      const m = (u.memberships || []).find(x => x.project_id === pid) || { roles: [] };
      return `<tr><td>${ccEsc(u.display_name || u.id)}</td><td>${(m.roles || []).map(r => `<span class="cc-chip">${ccEsc(r)}</span>`).join('')}</td></tr>`;
    }).join('')}
  </tbody></table>`;
}

async function ccAddProjectMember() {
  const pid = (ccEl('cc-proj-select') && ccEl('cc-proj-select').value) || '';
  const uid = (ccEl('cc-proj-user') && ccEl('cc-proj-user').value) || '';
  const roleId = (ccEl('cc-proj-role') && ccEl('cc-proj-role').value) || '';
  if (!pid || !uid || !roleId) return;
  const user = CC_STATE.users.find(u => u.id === uid);
  const existing = user ? ((user.memberships || []).find(m => m.project_id === pid) || { roles: [] }).roles : [];
  const merged = Array.from(new Set([...(existing || []), roleId]));
  await api('PUT', `/api/admin/access/users/${encodeURIComponent(uid)}/projects/${encodeURIComponent(pid)}/roles`, { roles: merged });
  await loadAccessCenter();
}

function ccRenderTokens(resp) {
  const el = ccEl('cc-access-tokens');
  if (!el) return;
  const tokens = CC_STATE.tokens;
  if (resp && resp.ok === false && !tokens.length) {
    el.innerHTML = ccRestrictedHtml(resp, 'access.read');
    return;
  }
  if (!tokens.length) {
    el.innerHTML = '<div class="cc-empty">No API tokens yet.</div>';
    return;
  }
  const canAdmin = ccCan('tokens.manage');
  const canSelf = ccCan('tokens.manage.self');
  const meId = (ME_CAPS && ME_CAPS.user && ME_CAPS.user.id) || '';
  el.innerHTML = `<div class="cc-table-wrap"><table class="cc-tbl"><thead><tr>
    <th>Name</th><th>Prefix</th><th>Owner</th><th>Kind</th><th>Scopes</th><th>Projects</th><th>Expires</th><th>Last used</th><th></th>
  </tr></thead><tbody>${tokens.map(t => {
    const isOwn = t.owner_user_id === meId;
    const canRevoke = canAdmin || (isOwn && canSelf);
    const rev = t.revoked_at ? '<span class="cc-status off">revoked</span>'
      : `<button class="cc-btn danger cc-token-revoke" data-id="${ccEscAttr(t.id)}" data-own="${isOwn ? '1' : '0'}" ${canRevoke ? '' : `disabled title="Requires ${isOwn ? 'tokens.manage.self' : 'tokens.manage'}"`}>Revoke</button>`;
    return `<tr>
      <td><b>${ccEsc(t.name)}</b></td>
      <td><code>${ccEsc(t.token_prefix || t.prefix || '')}…</code></td>
      <td>${ccEsc(t.owner_user_id || '')}</td>
      <td><span class="cc-chip">${ccEsc(t.kind || 'api')}</span></td>
      <td>${(t.scopes || []).map(s => `<span class="cc-chip cap">${ccEsc(s)}</span>`).join('') || '<span class="cc-muted">inherit</span>'}</td>
      <td>${(t.project_ids || []).map(p => `<span class="cc-chip">${ccEsc(p)}</span>`).join('') || '<span class="cc-muted">all</span>'}</td>
      <td>${ccEsc(t.expires_at || '—')}</td>
      <td>${ccEsc(t.last_used_at || '—')}</td>
      <td>${rev}</td>
    </tr>`;
  }).join('')}</tbody></table></div>`;
  el.querySelectorAll('.cc-token-revoke').forEach(btn => {
    btn.addEventListener('click', () => ccRevokeToken(btn.dataset.id, btn.dataset.own === '1'));
  });
}

function ccRenderTokenForm() {
  const el = ccEl('cc-access-token-form');
  if (!el) return;
  const canAdmin = ccCan('tokens.manage');
  const canSelf = ccCan('tokens.manage.self');
  const secretHtml = CC_STATE.lastSecret ? `<div class="cc-secret" id="cc-token-secret">
    <span>Shown once — copy now:</span>
    <code>${ccEsc(CC_STATE.lastSecret)}</code>
    <button class="cc-btn" id="cc-token-copy">Copy</button>
  </div>` : '';
  if (!canAdmin && !canSelf) {
    el.innerHTML = `<div class="cc-empty">Access restricted · requires <code>tokens.manage.self</code></div>${secretHtml}`;
    ccWireSecret();
    return;
  }
  const ownerField = canAdmin ? `<select id="cc-token-owner">${CC_STATE.users.map(u => `<option value="${ccEscAttr(u.id)}">${ccEsc(u.display_name || u.id)}</option>`).join('')}</select>` : '';
  el.innerHTML = `<div class="cc-form">
    <div class="cc-form-row">
      ${ownerField}
      <input id="cc-token-name" type="text" placeholder="Token name">
      <select id="cc-token-kind"><option value="api">api</option><option value="mcp">mcp</option><option value="daemon">daemon</option></select>
    </div>
    <div class="cc-form-row">
      <input id="cc-token-scopes" type="text" placeholder="scopes (comma separated, e.g. mcp.use,mcp.tool.board)" style="flex:1;min-width:220px">
    </div>
    <div class="cc-form-row">
      <button class="cc-btn" data-preset="workspace.read,work.read,gate.view,cost.read">Read-only</button>
      <button class="cc-btn" data-preset="mcp.use,mcp.tool.board,mcp.tool.decisions,mcp.tool.context_search">MCP read tools</button>
      <button class="cc-btn" data-preset="daemon.view,daemon.dispatch">Daemon worker</button>
    </div>
    <div class="cc-form-row">
      <input id="cc-token-projects" type="text" placeholder="project ids (comma separated, blank = all)">
      <input id="cc-token-expires" type="text" placeholder="expires_at ISO (optional)">
    </div>
    <div class="cc-form-row">
      <button class="cc-btn primary" id="cc-token-create">Create token</button>
      <span id="cc-token-msg" class="cc-muted"></span>
    </div>
    ${secretHtml}
  </div>`;
  el.querySelectorAll('[data-preset]').forEach(btn => {
    btn.addEventListener('click', () => { const inp = ccEl('cc-token-scopes'); if (inp) inp.value = btn.dataset.preset; });
  });
  const create = ccEl('cc-token-create');
  if (create) create.addEventListener('click', ccCreateToken);
  ccWireSecret();
}

function ccWireSecret() {
  const copy = ccEl('cc-token-copy');
  if (copy) copy.addEventListener('click', async () => {
    try {
      const clip = window['nav' + 'igator'] && window['nav' + 'igator'].clipboard;
      if (clip) await clip.writeText(CC_STATE.lastSecret || '');
      try { toast('Token copied'); } catch (_) {}
    } catch (_) {}
  });
}

async function ccCreateToken() {
  const msg = ccEl('cc-token-msg');
  const name = (ccEl('cc-token-name') && ccEl('cc-token-name').value || 'token').trim();
  const kind = (ccEl('cc-token-kind') && ccEl('cc-token-kind').value) || 'api';
  const scopesRaw = (ccEl('cc-token-scopes') && ccEl('cc-token-scopes').value || '').trim();
  const scopes = scopesRaw ? scopesRaw.split(',').map(s => s.trim()).filter(Boolean) : [];
  const projRaw = (ccEl('cc-token-projects') && ccEl('cc-token-projects').value || '').trim();
  const projectIds = projRaw ? projRaw.split(',').map(s => s.trim()).filter(Boolean) : [];
  const expiresAt = (ccEl('cc-token-expires') && ccEl('cc-token-expires').value || '').trim() || undefined;
  const owner = ccEl('cc-token-owner') ? ccEl('cc-token-owner').value : null;
  let res;
  if (ccCan('tokens.manage') && owner) {
    res = await api('POST', '/api/admin/access/tokens',
      { owner_user_id: owner, name, kind, scopes, project_ids: projectIds, expires_at: expiresAt });
  } else {
    res = await api('POST', '/api/me/tokens', { name, kind, scopes, project_ids: projectIds, expires_at: expiresAt });
  }
  if (res && res.ok === false) {
    if (msg) msg.textContent = res.error || res.code || 'failed';
    return;
  }
  CC_STATE.lastSecret = res.token || null;
  ccRenderTokenForm();
  const tmsg = ccEl('cc-token-msg');
  if (tmsg) tmsg.textContent = 'Token created';
}

async function ccRevokeToken(tokenId, isOwn) {
  let res;
  if (ccCan('tokens.manage')) {
    res = await api('DELETE', `/api/admin/access/tokens/${encodeURIComponent(tokenId)}`);
  } else if (isOwn) {
    res = await api('DELETE', `/api/me/tokens/${encodeURIComponent(tokenId)}`);
  } else { return; }
  if (res && res.ok === false) { try { toast(res.error || res.code || 'revoke failed'); } catch (_) {} return; }
  await loadAccessCenter();
}

function ccRenderDaemon(resp) {
  const el = ccEl('cc-access-daemon');
  if (!el) return;
  if (resp && resp.ok === false) {
    el.innerHTML = ccRestrictedHtml(resp, 'daemon.view');
    return;
  }
  const nodes = CC_STATE.nodes;
  const required = ['daemon.view', 'daemon.dispatch', 'daemon.kill', 'daemon.manage'];
  const badges = required.map(c => `<span class="cc-chip cap" title="${ccCan(c) ? 'granted' : 'missing'}">${ccEsc(c)}</span>`).join('');
  if (!nodes.length) {
    el.innerHTML = `<div class="cc-empty">No daemon nodes registered.</div>
      <div class="cc-muted" style="margin-top:6px;font-size:11px">Required capabilities: ${badges}</div>`;
    return;
  }
  el.innerHTML = `<div class="cc-muted" style="margin-bottom:6px;font-size:11px">Required capabilities: ${badges}</div>
  <div class="cc-table-wrap"><table class="cc-tbl"><thead><tr>
    <th>Node</th><th>ID</th><th>Workspace</th><th>Status</th><th></th>
  </tr></thead><tbody>${nodes.map(n => `<tr>
    <td><b>${ccEsc(n.name || n.id)}</b></td>
    <td><code>${ccEsc(n.id)}</code></td>
    <td>${ccEsc(n.workspace || '')}</td>
    <td><span class="cc-status ${n.status === 'online' ? 'on' : 'off'}">${ccEsc(n.status || 'unknown')}</span></td>
    <td><button class="cc-btn danger cc-node-kill" data-id="${ccEscAttr(n.id)}" ${ccDisabledAttr('daemon.kill')}>Kill</button></td>
  </tr>`).join('')}</tbody></table></div>`;
  el.querySelectorAll('.cc-node-kill').forEach(btn => {
    btn.addEventListener('click', () => ccKillNode(btn.dataset.id));
  });
}

async function ccKillNode(nodeId) {
  const res = await api('POST', `/api/daemon/nodes/${encodeURIComponent(nodeId)}/kill`, {});
  if (res && res.ok === false) { try { toast(res.error || res.code || 'kill failed'); } catch (_) {} }
  await loadAccessCenter();
}

function ccRenderAudit(resp) {
  const el = ccEl('cc-access-audit');
  if (!el) return;
  if (resp && resp.ok === false) {
    el.innerHTML = ccRestrictedHtml(resp, 'audit.read');
    return;
  }
  const rows = CC_STATE.audit;
  if (!rows.length) {
    el.innerHTML = '<div class="cc-empty">No access events recorded yet.</div>';
    return;
  }
  el.innerHTML = `<table class="cc-tbl"><thead><tr>
    <th>Time</th><th>Actor</th><th>Action</th><th>Target</th><th>Project</th><th>Result</th><th>Detail</th>
  </tr></thead><tbody>${rows.map(r => `<tr class="${Number(r.allowed) === 0 ? 'cc-denied' : ''}">
    <td>${ccEsc(r.ts || '')}</td>
    <td>${ccEsc(r.actor_user_id || '—')}</td>
    <td><span class="cc-chip">${ccEsc(r.action || '')}</span></td>
    <td>${ccEsc(r.target || '—')}</td>
    <td>${ccEsc(r.project_id || '—')}</td>
    <td class="${Number(r.allowed) === 0 ? 'cc-deny' : 'cc-allow'}">${Number(r.allowed) === 0 ? 'denied' : 'allowed'}</td>
    <td title="${ccEscAttr(r.detail || '')}">${ccEsc(String(r.detail || '').slice(0, 90))}</td>
  </tr>`).join('')}</tbody></table>`;
}

function ccOpenUserDrawer(userId) {
  CC_STATE.drawer = { userId, projectId: '' };
  const drawer = ccEl('cc-access-user-drawer');
  if (drawer) drawer.hidden = false;
  ccRefreshDrawerMatrix();
}

async function ccRefreshDrawerMatrix() {
  const pid = CC_STATE.drawer.projectId || '';
  const url = '/api/admin/access/matrix' + (pid ? `?project_id=${encodeURIComponent(pid)}` : '');
  const res = await api('GET', url);
  CC_STATE.matrix = (res && res.ok !== false) ? res : null;
  ccRenderDrawer();
}

function ccRenderDrawer() {
  const drawer = ccEl('cc-access-user-drawer');
  if (!drawer) return;
  const uid = CC_STATE.drawer.userId;
  const pid = CC_STATE.drawer.projectId || '';
  const user = CC_STATE.users.find(u => u.id === uid);
  if (!user) { drawer.hidden = true; return; }
  const projects = CC_STATE.projects.length ? CC_STATE.projects
    : Array.from(new Set(CC_STATE.users.flatMap(u => (u.memberships || []).map(m => m.project_id))))
      .map(id => ({ id, name: id }));
  const manage = ccCan('access.manage');
  const overrides = user.overrides || [];
  const overrideFor = cap => {
    const row = overrides.find(o => (o.project_id || '') === pid && o.capability === cap);
    return row ? row.effect : 'clear';
  };
  const matrixRow = (CC_STATE.matrix && CC_STATE.matrix.matrix && CC_STATE.matrix.matrix[uid]) || {};
  const effective = (CC_STATE.matrix && CC_STATE.matrix.capabilities || [])
    .filter(cap => matrixRow[cap] === true);
  const groupsHtml = CC_CAP_GROUPS.map(g => `<div class="cc-cap-group">
    <div class="cc-cap-group-title">${ccEsc(g.domain)}</div>
    ${g.capabilities.map(cap => {
      const cur = overrideFor(cap);
      const opts = [['clear', 'Inherited'], ['allow', 'Allow'], ['deny', 'Deny']]
        .map(([v, label]) => `<option value="${v}" ${cur === v ? 'selected' : ''}>${label}</option>`).join('');
      return `<div class="cc-cap-row">
        <code>${ccEsc(cap)}</code>
        <span>
          ${matrixRow[cap] === true ? '<span class="cc-chip">effective</span>' : '<span class="cc-muted">not granted</span>'}
          <select class="cc-cap-select" data-cap="${ccEscAttr(cap)}" ${manage ? '' : 'disabled title="Requires access.manage"'}>${opts}</select>
        </span>
      </div>`;
    }).join('')}
  </div>`).join('');
  drawer.innerHTML = `<div class="cc-drawer-head">
      <b>${ccEsc(user.display_name || user.id)}</b>
      <span class="cc-chip">${ccEsc(user.id)}</span>
      <span class="cc-muted">roles: ${(user.roles_global || []).map(ccEsc).join(', ') || 'none'}</span>
      <span style="flex:1"></span>
      <label class="cc-muted">Project</label>
      <select id="cc-drawer-project">
        <option value="" ${pid === '' ? 'selected' : ''}>All projects (global)</option>
        ${projects.map(p => `<option value="${ccEscAttr(p.id)}" ${pid === p.id ? 'selected' : ''}>${ccEsc(p.name || p.id)}</option>`).join('')}
      </select>
      <button class="cc-btn" id="cc-drawer-close">Close</button>
    </div>
    <div class="cc-matrix">${groupsHtml}</div>
    <div class="cc-preview" id="cc-effective-preview">
      <b>Effective permissions preview · ${pid ? ccEsc(pid) : 'global'}</b>
      <div class="cc-preview-caps">${effective.length ? effective.map(c => `<span class="cc-chip cap">${ccEsc(c)}</span>`).join('') : '<span class="cc-muted">no effective capabilities</span>'}</div>
    </div>`;
  const closeBtn = ccEl('cc-drawer-close');
  if (closeBtn) closeBtn.addEventListener('click', () => {
    drawer.hidden = true;
    CC_STATE.drawer = { userId: null, projectId: '' };
  });
  const projSel = ccEl('cc-drawer-project');
  if (projSel) projSel.addEventListener('change', () => {
    CC_STATE.drawer.projectId = projSel.value;
    ccRefreshDrawerMatrix();
  });
  drawer.querySelectorAll('.cc-cap-select').forEach(sel => {
    sel.addEventListener('change', () => {
      ccSetCapability(uid, sel.dataset.cap, sel.value, pid);
    });
  });
}

async function ccSetCapability(userId, capability, effect, projectId) {
  const res = await api('PUT', `/api/admin/access/users/${encodeURIComponent(userId)}/capabilities`,
    { capability, effect, project_id: projectId || '' });
  if (res && res.ok === false) { try { toast(res.error || res.code || 'update failed'); } catch (_) {} return; }
  await loadAccessCenter();
  await ccRefreshDrawerMatrix();
}

/* ===================== MCP Hub (Wave 2) ===================== */

const CC_ROLE_FALLBACK = ['viewer', 'contributor', 'operator', 'approver', 'protected_approver', 'project_admin', 'org_admin'];

function ccTryToast(msg) { try { toast(msg); } catch (_) {} }

async function loadMcpHub() {
  if (typeof loadMeCaps === 'function') {
    try { await loadMeCaps(); } catch (_) {}
  }
  const m = CC_STATE.mcp;
  const reqs = [
    api('GET', '/api/mcp/hub'),
    api('GET', '/api/mcp/tools'),
    api('GET', '/api/mcp/audit?limit=100'),
    api('GET', '/api/admin/access/roles'),
    api('GET', '/api/projects'),
  ];
  const results = await Promise.allSettled(reqs);
  const val = i => (results[i] && results[i].status === 'fulfilled' ? results[i].value : null);
  const hub = val(0), tools = val(1), audit = val(2), roles = val(3), projects = val(4);
  m.hub = (hub && hub.ok !== false) ? hub : null;
  m.servers = (m.hub && Array.isArray(m.hub.servers)) ? m.hub.servers : [];
  m.tools = (tools && tools.ok !== false && Array.isArray(tools.tools)) ? tools.tools : [];
  m.audit = (audit && audit.ok !== false && Array.isArray(audit.audit)) ? audit.audit : [];
  m.roles = (roles && roles.ok !== false && Array.isArray(roles.roles)) ? roles.roles.map(r => r.id) : CC_ROLE_FALLBACK.slice();
  if (!m.roles.length) m.roles = CC_ROLE_FALLBACK.slice();
  m.projects = (projects && projects.ok !== false && Array.isArray(projects.projects)) ? projects.projects : [];
  if (!m.roleId || m.roles.indexOf(m.roleId) < 0) m.roleId = m.roles.indexOf('contributor') >= 0 ? 'contributor' : m.roles[0];
  if (!m.projectId && m.projects.length) m.projectId = '';
  m.auditSince = m.audit.reduce((mx, r) => Math.max(mx, Number(r.id || 0)), m.auditSince || 0);
  ccRenderMcpSummary();
  ccRenderMcpServers();
  ccRenderMcpTools();
  ccRenderMcpPlayground();
  ccRenderMcpAudit();
  if (!m.pollTimer) {
    m.pollTimer = setInterval(() => { if (ccEl('cc-pane-mcp') && !ccEl('cc-pane-mcp').hidden) ccMcpPollAudit(); }, 5000);
  }
}

function ccRenderMcpSummary() {
  const el = ccEl('cc-mcp-summary');
  if (!el) return;
  const hub = CC_STATE.mcp.hub;
  if (!hub) { el.textContent = 'MCP hub unavailable'; return; }
  const a = hub.audit_24h || {};
  const inb = hub.inbound || {};
  el.textContent = `${inb.enabled_count || 0}/${inb.tool_count || 0} inbound tools · 24h ok ${a.ok || 0} · denied ${a.denied || 0} · error ${a.error || 0}`;
}

function ccMcpToggleForm(cancel) {
  const form = ccEl('cc-mcp-server-form');
  if (!form) return;
  if (cancel) { form.hidden = true; CC_STATE.mcp.editId = null; return; }
  form.hidden = !form.hidden;
  if (!form.hidden && !CC_STATE.mcp.editId) {
    ['cc-mcp-name', 'cc-mcp-project', 'cc-mcp-endpoint', 'cc-mcp-auth-header', 'cc-mcp-cred-ref', 'cc-mcp-args', 'cc-mcp-env', 'cc-mcp-desc'].forEach(id => { const e = ccEl(id); if (e) e.value = ''; });
  }
}

function ccTransportBadge(t) { return String(t || 'http').toUpperCase(); }
function ccStatusDot(st) {
  const s = String(st || 'unknown');
  return `<span class="cc-dot ${ccEscAttr(s)}" title="${ccEscAttr(s)}"></span>`;
}

function ccRenderMcpServers() {
  const el = ccEl('cc-mcp-servers');
  if (!el) return;
  const manage = ccCan('mcp.server.manage');
  const servers = CC_STATE.mcp.servers;
  if (!servers.length) {
    el.innerHTML = '<div class="cc-empty">No outbound MCP servers registered yet. Use “+ Add server” to connect one.</div>';
    return;
  }
  el.innerHTML = servers.map(s => {
    const latency = (s.last_latency_ms == null) ? '—' : `${s.last_latency_ms} ms`;
    const checked = s.last_checked_at ? `Checked ${ccEsc(s.last_checked_at)}` : 'Never checked';
    const scope = s.scope === 'project' ? `Project · ${ccEsc(s.project_id || '')}` : 'Global';
    const toggleTitle = manage ? 'Enable / disable server' : 'Requires mcp.server.manage';
    return `<div class="cc-server-card">
      <div class="cc-server-head">
        ${ccStatusDot(s.health_status)}
        <b>${ccEsc(s.name || s.id)}</b>
        <span class="cc-chip">${scope}</span>
        <span class="cc-chip">${ccTransportBadge(s.transport)}</span>
        <span style="flex:1"></span>
        <label class="cc-switch" title="${toggleTitle}"><input type="checkbox" class="cc-mcp-enable" data-id="${ccEscAttr(s.id)}" ${s.enabled ? 'checked' : ''} ${manage ? '' : 'disabled'}><span></span></label>
      </div>
      <div class="cc-server-meta">
        <code>${ccEsc(s.endpoint_host || '')}</code>
        <span>${latency}</span>
        <span class="cc-muted">${checked}</span>
        <span class="cc-muted">${Number(s.tool_count || 0)} tool${Number(s.tool_count || 0) === 1 ? '' : 's'}</span>
      </div>
      ${s.last_error ? `<div class="cc-error-line">${ccEsc(String(s.last_error).slice(0, 180))}</div>` : ''}
      <div class="cc-server-actions">
        <button class="cc-btn cc-mcp-health" data-id="${ccEscAttr(s.id)}" ${manage ? '' : 'disabled title="Requires mcp.server.manage"'}>Check health</button>
        <button class="cc-btn cc-mcp-refresh" data-id="${ccEscAttr(s.id)}" ${manage ? '' : 'disabled title="Requires mcp.server.manage"'}>Refresh tools</button>
        <button class="cc-btn cc-mcp-edit" data-id="${ccEscAttr(s.id)}" ${manage ? '' : 'disabled title="Requires mcp.server.manage"'}>Edit</button>
        <button class="cc-btn danger cc-mcp-delete" data-id="${ccEscAttr(s.id)}" ${manage ? '' : 'disabled title="Requires mcp.server.manage"'}>Delete</button>
      </div>
    </div>`;
  }).join('');
  el.querySelectorAll('.cc-mcp-enable').forEach(cb => cb.addEventListener('change', () => ccMcpToggleServer(cb.dataset.id, cb.checked)));
  el.querySelectorAll('.cc-mcp-health').forEach(b => b.addEventListener('click', () => ccMcpHealth(b.dataset.id)));
  el.querySelectorAll('.cc-mcp-refresh').forEach(b => b.addEventListener('click', () => ccMcpRefresh(b.dataset.id)));
  el.querySelectorAll('.cc-mcp-edit').forEach(b => b.addEventListener('click', () => ccMcpEdit(b.dataset.id)));
  el.querySelectorAll('.cc-mcp-delete').forEach(b => b.addEventListener('click', () => ccMcpDelete(b.dataset.id)));
}

async function ccMcpSave() {
  const msg = ccEl('cc-mcp-form-msg');
  const argsRaw = (ccEl('cc-mcp-args') && ccEl('cc-mcp-args').value || '').split('\n').map(x => x.trim()).filter(Boolean);
  const env = {};
  (ccEl('cc-mcp-env') && ccEl('cc-mcp-env').value || '').split('\n').forEach(line => {
    const i = line.indexOf('=');
    if (i > 0) env[line.slice(0, i).trim()] = line.slice(i + 1).trim();
  });
  const payload = {
    name: (ccEl('cc-mcp-name') && ccEl('cc-mcp-name').value || '').trim(),
    description: (ccEl('cc-mcp-desc') && ccEl('cc-mcp-desc').value || '').trim(),
    scope: (ccEl('cc-mcp-scope') && ccEl('cc-mcp-scope').value) || 'global',
    project_id: (ccEl('cc-mcp-project') && ccEl('cc-mcp-project').value || '').trim(),
    transport: (ccEl('cc-mcp-transport') && ccEl('cc-mcp-transport').value) || 'http',
    endpoint: (ccEl('cc-mcp-endpoint') && ccEl('cc-mcp-endpoint').value || '').trim(),
    args, env,
    auth_header: (ccEl('cc-mcp-auth-header') && ccEl('cc-mcp-auth-header').value || '').trim() || 'Authorization',
    cred_ref: (ccEl('cc-mcp-cred-ref') && ccEl('cc-mcp-cred-ref').value || '').trim() || null,
  };
  let res;
  if (CC_STATE.mcp.editId) res = await api('PUT', `/api/mcp/servers/${encodeURIComponent(CC_STATE.mcp.editId)}`, payload);
  else res = await api('POST', '/api/mcp/servers', payload);
  if (res && res.ok === false) { if (msg) msg.textContent = res.error || res.code || 'save failed'; return; }
  CC_STATE.mcp.editId = null;
  ccMcpToggleForm(true);
  await loadMcpHub();
}

function ccMcpEdit(id) {
  const s = CC_STATE.mcp.servers.find(x => x.id === id);
  if (!s) return;
  CC_STATE.mcp.editId = id;
  const form = ccEl('cc-mcp-server-form');
  if (form) form.hidden = false;
  const set = (eid, v) => { const e = ccEl(eid); if (e) e.value = v == null ? '' : v; };
  set('cc-mcp-name', s.name); set('cc-mcp-desc', s.description || '');
  set('cc-mcp-scope', s.scope || 'global'); set('cc-mcp-project', s.project_id || '');
  set('cc-mcp-transport', s.transport || 'http'); set('cc-mcp-endpoint', s.endpoint || '');
  set('cc-mcp-auth-header', s.auth_header || 'Authorization');
  set('cc-mcp-cred-ref', s.cred_ref || '');
  set('cc-mcp-args', (s.args || []).join('\n'));
  set('cc-mcp-env', '');
}

async function ccMcpToggleServer(id, enabled) {
  const res = await api('PUT', `/api/mcp/servers/${encodeURIComponent(id)}`, { enabled: !!enabled });
  if (res && res.ok === false) ccTryToast(res.error || res.code || 'update failed');
  await loadMcpHub();
}

async function ccMcpHealth(id) {
  const res = await api('POST', `/api/mcp/servers/${encodeURIComponent(id)}/health`, {});
  if (res && res.ok === false) ccTryToast(res.error || res.code || 'health check failed');
  else if (res) ccTryToast(`Health: ${res.health_status || 'unknown'} (${res.latency_ms != null ? res.latency_ms + ' ms' : '—'})`);
  await loadMcpHub();
}

async function ccMcpRefresh(id) {
  const res = await api('POST', `/api/mcp/servers/${encodeURIComponent(id)}/refresh-tools`, {});
  if (res && res.ok === false) ccTryToast(res.error || res.code || 'refresh failed');
  await loadMcpHub();
}

async function ccMcpDelete(id) {
  const s = CC_STATE.mcp.servers.find(x => x.id === id);
  if (s && typeof window.confirm === 'function' && !window.confirm(`Delete MCP server “${s.name}”?`)) return;
  const res = await api('DELETE', `/api/mcp/servers/${encodeURIComponent(id)}`);
  if (res && res.ok === false) ccTryToast(res.error || res.code || 'delete failed');
  await loadMcpHub();
}

function ccSkeletonFromSchema(schema) {
  const out = {};
  const props = (schema && schema.properties) || {};
  Object.keys(props).forEach(k => {
    const t = props[k] && props[k].type;
    if (t === 'integer' || t === 'number') out[k] = 0;
    else if (t === 'boolean') out[k] = false;
    else if (t === 'array') out[k] = [];
    else if (t === 'object') out[k] = {};
    else out[k] = '';
  });
  return out;
}

function ccRoleProjectPickers() {
  const m = CC_STATE.mcp;
  const roleOpts = m.roles.map(r => `<option value="${ccEscAttr(r)}" ${r === m.roleId ? 'selected' : ''}>${ccEsc(r)}</option>`).join('');
  const projOpts = `<option value="" ${m.projectId === '' ? 'selected' : ''}>All projects</option>` +
    m.projects.map(p => `<option value="${ccEscAttr(p.id)}" ${p.id === m.projectId ? 'selected' : ''}>${ccEsc(p.name || p.id)}</option>`).join('');
  return `<div class="cc-form-row cc-catalog-controls">
    <label class="cc-muted">Show toggles for role:</label>
    <select id="cc-mcp-role-select" onchange="ccMcpSetRole(this.value)">${roleOpts}</select>
    <label class="cc-muted">project:</label>
    <select id="cc-mcp-project-select" onchange="ccMcpSetProject(this.value)">${projOpts}</select>
  </div>`;
}

function ccMcpSetRole(v) { CC_STATE.mcp.roleId = v; ccRenderMcpTools(); }
function ccMcpSetProject(v) { CC_STATE.mcp.projectId = v; ccRenderMcpTools(); ccRenderMcpPlayground(); }

function ccPolicyState(tool, roleId, projectId) {
  const rows = Array.isArray(tool.policies) ? tool.policies : [];
  let mode = 'allow';
  let specific = false;
  rows.forEach(r => {
    const rid = r.role_id || '';
    const pid = r.project_id || '';
    if (rid === roleId && pid === (projectId || '')) { mode = r.mode; specific = true; }
    else if (!specific && rid === roleId && pid === '') { mode = r.mode; specific = true; }
    else if (!specific && rid === '' && pid === (projectId || '')) { mode = r.mode; specific = true; }
    else if (!specific && rid === '' && pid === '') { mode = r.mode; }
  });
  return { mode, specific };
}

function ccRenderMcpTools() {
  const el = ccEl('cc-mcp-tools');
  if (!el) return;
  const m = CC_STATE.mcp;
  const tools = m.tools;
  const countEl = ccEl('cc-mcp-tools-count');
  if (countEl) countEl.textContent = `${tools.length} tool${tools.length === 1 ? '' : 's'}`;
  if (!tools.length) { el.innerHTML = ccRoleProjectPickers() + '<div class="cc-empty">No tools discovered yet.</div>'; return; }
  const manage = ccCan('mcp.server.manage') || ccCan('governance.manage');
  const inbound = tools.filter(t => t.scope === 'inbound');
  const outbound = tools.filter(t => t.scope === 'outbound');
  const rowHtml = t => {
    const st = ccPolicyState(t, m.roleId, m.projectId);
    const isDeny = st.mode === 'deny';
    const ro = t.read_only ? '<span class="cc-pill ok">Read-only</span>' : '<span class="cc-pill warn">Write</span>';
    const allowed = t.caller_allowed ? '<span class="cc-allow">✓</span>' : '<span class="cc-deny">✗</span>';
    const title = isDeny ? 'Denied for selected role/project' : (st.specific ? 'Allowed for selected role/project' : 'Allow (default)');
    return `<tr>
      <td><code>${ccEsc(t.tool_name)}</code>${t.server_name && t.scope === 'outbound' ? `<div class="cc-muted">${ccEsc(t.server_name)}</div>` : ''}</td>
      <td>${ccEsc(String(t.description || '').slice(0, 110))}</td>
      <td>${ro}</td>
      <td><code>${ccEsc(t.required_cap || '')}</code></td>
      <td>${allowed}</td>
      <td><button class="cc-policy-toggle ${isDeny ? 'deny' : 'allow'}" data-scope="${ccEscAttr(t.scope)}" data-server="${ccEscAttr(t.server_id || '')}" data-tool="${ccEscAttr(t.tool_name)}" data-mode="${isDeny ? 'deny' : 'allow'}" title="${ccEscAttr(title)}" ${manage ? '' : 'disabled title="Requires mcp.server.manage"'}>${isDeny ? 'Deny' : 'Allow'}</button></td>
    </tr>`;
  };
  el.innerHTML = ccRoleProjectPickers() +
    `<div class="cc-subhead">Inbound · Voyage</div>
     <table class="cc-tbl"><thead><tr><th>Tool</th><th>Description</th><th>Access</th><th>Required capability</th><th>Caller allowed</th><th>${ccEsc(m.roleId)} · ${ccEsc(m.projectId || 'All')}</th></tr></thead><tbody>${inbound.map(rowHtml).join('') || '<tr><td colspan="6" class="cc-empty">No inbound tools.</td></tr>'}</tbody></table>` +
    `<div class="cc-subhead">Outbound</div>` +
    `<table class="cc-tbl"><thead><tr><th>Tool</th><th>Description</th><th>Access</th><th>Required capability</th><th>Caller allowed</th><th>${ccEsc(m.roleId)} · ${ccEsc(m.projectId || 'All')}</th></tr></thead><tbody>${outbound.map(rowHtml).join('') || '<tr><td colspan="6" class="cc-empty">No outbound tools — add a server and refresh tools.</td></tr>'}</tbody></table>`;
  el.querySelectorAll('.cc-policy-toggle').forEach(btn => {
    btn.addEventListener('click', () => ccMcpTogglePolicy(btn));
  });
}

async function ccMcpTogglePolicy(btn) {
  const cur = btn.dataset.mode === 'deny' ? 'deny' : 'allow';
  const nextMode = cur === 'deny' ? 'allow' : 'deny';
  const body = {
    scope: btn.dataset.scope, server_id: btn.dataset.server || '',
    tool_name: btn.dataset.tool, project_id: CC_STATE.mcp.projectId || '',
    role_id: CC_STATE.mcp.roleId || '', mode: nextMode,
  };
  const res = await api('PUT', '/api/mcp/tools/policy', body);
  if (res && res.ok === false) { ccTryToast(res.error || res.code || 'policy update failed'); return; }
  await loadMcpHub();
}

function ccRenderMcpPlayground() {
  const el = ccEl('cc-mcp-playground');
  if (!el) return;
  const m = CC_STATE.mcp;
  const callable = m.tools.filter(t => t.read_only && t.caller_allowed);
  const prev = (ccEl('cc-play-tool') && ccEl('cc-play-tool').value) || '';
  const opts = callable.map(t => {
    const val = `${t.scope}::${t.server_id || ''}::${t.tool_name}`;
    return `<option value="${ccEscAttr(val)}" ${val === prev ? 'selected' : ''}>${ccEsc(t.scope)} · ${ccEsc(t.server_name || '')} · ${ccEsc(t.tool_name)}</option>`;
  }).join('');
  const selected = callable.find(t => `${t.scope}::${t.server_id || ''}::${t.tool_name}` === prev) || callable[0];
  const skeleton = JSON.stringify(ccSkeletonFromSchema(selected && selected.input_schema || {}), null, 2);
  const existingArgs = (ccEl('cc-play-args') && ccEl('cc-play-args').value) || '';
  const res = m.playResult;
  const resultHtml = res ? `<div class="cc-play-result"><div class="cc-muted">${res.ok ? 'ok' : ccEsc(res.code || 'error')} · ${res.latency_ms != null ? res.latency_ms + ' ms' : '—'}${res.audit_id ? ' · audit #' + res.audit_id : ''} · ${res.bytes != null ? res.bytes + ' bytes' : ''}</div><pre>${ccEsc(res.text || '')}</pre></div>` : '';
  el.innerHTML = `<div class="cc-form">
    <div class="cc-form-row">
      <select id="cc-play-tool" onchange="ccMcpPlayToolChanged()" ${callable.length ? '' : 'disabled'}>${opts || '<option value="">No read-only tools available</option>'}</select>
      <span class="cc-muted">Read-only tools only</span>
    </div>
    <textarea id="cc-play-args" rows="5" placeholder="JSON arguments">${ccEsc(existingArgs || skeleton)}</textarea>
    <div class="cc-form-row">
      <button class="cc-btn primary" id="cc-play-run" onclick="ccMcpRunPlayground()" ${callable.length ? '' : 'disabled'}>Run read-only call</button>
      <span id="cc-play-msg" class="cc-muted"></span>
    </div>
    ${resultHtml}
  </div>`;
}

function ccMcpPlayToolChanged() {
  const args = ccEl('cc-play-args');
  const sel = ccEl('cc-play-tool');
  if (!args || !sel) return;
  const [scope, server, tool] = (sel.value || '').split('::');
  const t = CC_STATE.mcp.tools.find(x => x.scope === scope && (x.server_id || '') === server && x.tool_name === tool);
  if (t) args.value = JSON.stringify(ccSkeletonFromSchema(t.input_schema || {}), null, 2);
}

async function ccMcpRunPlayground() {
  const sel = ccEl('cc-play-tool');
  const msg = ccEl('cc-play-msg');
  if (!sel || !sel.value) return;
  const [scope, server, tool] = sel.value.split('::');
  let args = {};
  try { args = JSON.parse((ccEl('cc-play-args') && ccEl('cc-play-args').value) || '{}'); }
  catch (e) { if (msg) msg.textContent = 'Arguments must be valid JSON'; return; }
  if (msg) msg.textContent = 'Running…';
  const res = await api('POST', '/api/mcp/tools/call', {
    scope, server_id: server || undefined, tool, arguments: args,
    project_id: CC_STATE.mcp.projectId || undefined, playground: true,
  });
  const text = res && res.ok !== false ? JSON.stringify(res.result, null, 2) : JSON.stringify(res, null, 2);
  CC_STATE.mcp.playResult = {
    ok: !!(res && res.ok !== false),
    code: res && res.code, latency_ms: res && res.latency_ms,
    audit_id: res && res.audit_id, bytes: text ? text.length : 0, text,
  };
  ccRenderMcpPlayground();
  ccMcpPollAudit();
}

function ccMcpSetFilter(f) {
  CC_STATE.mcp.filter = f;
  document.querySelectorAll('[data-cc-audit-filter]').forEach(b => b.classList.toggle('on', b.dataset.ccAuditFilter === f));
  ccMcpPollAudit();
}

async function ccMcpPollAudit() {
  const m = CC_STATE.mcp;
  const parts = ['limit=100'];
  if (m.filter === 'inbound' || m.filter === 'outbound') parts.push(`direction=${encodeURIComponent(m.filter)}`);
  if (m.filter === 'denied') parts.push('status=denied');
  const res = await api('GET', `/api/mcp/audit?${parts.join('&')}`);
  if (res && res.ok !== false && Array.isArray(res.audit)) {
    m.audit = res.audit;
    m.auditSince = m.audit.reduce((mx, r) => Math.max(mx, Number(r.id || 0)), m.auditSince || 0);
    ccRenderMcpAudit();
  }
}

function ccRenderMcpAudit() {
  const el = ccEl('cc-mcp-audit');
  if (!el) return;
  const rows = CC_STATE.mcp.audit || [];
  if (!rows.length) { el.innerHTML = '<div class="cc-empty">No MCP calls recorded yet.</div>'; return; }
  el.innerHTML = `<table class="cc-tbl"><thead><tr>
    <th>Time</th><th>Dir</th><th>Server / Tool</th><th>User / Token</th><th>Project</th><th>Status</th><th>Latency</th><th>Bytes</th>
  </tr></thead><tbody>${rows.map(r => {
    const dir = r.direction === 'inbound' ? '→ in' : '← out';
    const st = String(r.status || 'ok');
    const den = st === 'denied' || st === 'error' || st === 'timeout';
    return `<tr class="${den ? 'cc-denied' : ''}">
      <td>${ccEsc(r.ts || '')}</td>
      <td><span class="cc-chip">${dir}</span></td>
      <td><b>${ccEsc(r.tool_name || '')}</b>${r.server_id ? `<div class="cc-muted">${ccEsc(r.server_id)}</div>` : ''}</td>
      <td>${ccEsc(r.user_id || '—')}${r.token_id ? `<div class="cc-muted">${ccEsc(String(r.token_id).slice(0, 10))}</div>` : ''}</td>
      <td>${ccEsc(r.project_id || '—')}</td>
      <td><span class="cc-pill ${st === 'ok' ? 'ok' : st === 'denied' ? 'deny' : 'warn'}">${ccEsc(st)}</span>${r.error ? `<div class="cc-muted" title="${ccEscAttr(r.error)}">${ccEsc(String(r.error).slice(0, 60))}</div>` : ''}</td>
      <td>${r.latency_ms != null ? ccEsc(r.latency_ms) + ' ms' : '—'}</td>
      <td>${ccEsc(r.result_bytes || 0)}</td>
    </tr>`;
  }).join('')}</tbody></table>`;
}

/* ===================== Governance & Rules (Wave 3) ===================== */

async function loadGovernance() {
  if (typeof loadMeCaps === 'function') {
    try { await loadMeCaps(); } catch (_) {}
  }
  const g = CC_STATE.gov;
  const pid = g.projectId ? `?project_id=${encodeURIComponent(g.projectId)}` : '';
  const reqs = [
    api('GET', `/api/governance/summary${pid}`),
    api('GET', `/api/governance/rules${pid}`),
    api('GET', '/api/governance/events?limit=100'),
    api('GET', `/api/governance/approvals?status=pending${pid ? '&project_id=' + encodeURIComponent(g.projectId) : ''}`),
    api('GET', `/api/workspaces/templates${pid}`),
    api('GET', `/api/governance/paused${pid}`),
    api('GET', `/api/governance/way-of-working/metrics${pid}`),
    api('GET', `/api/governance/way-of-working/author-hour${pid}`),
    api('GET', '/api/projects'),
  ];
  const results = await Promise.allSettled(reqs);
  const val = i => (results[i] && results[i].status === 'fulfilled' ? results[i].value : null);
  const sum = val(0), rules = val(1), events = val(2), appr = val(3), tpl = val(4),
    paused = val(5), metric = val(6), author = val(7), projects = val(8);
  g.summary = (sum && sum.ok !== false) ? sum : null;
  g.rules = (rules && rules.ok !== false && Array.isArray(rules.rules)) ? rules.rules : [];
  g.events = (events && events.ok !== false && Array.isArray(events.events)) ? events.events : [];
  g.eventsSince = g.events.reduce((mx, e) => Math.max(mx, Number(e.id || 0)), g.eventsSince || 0);
  g.approvals = (appr && appr.ok !== false && Array.isArray(appr.approvals)) ? appr.approvals : [];
  g.templates = (tpl && tpl.ok !== false && Array.isArray(tpl.templates)) ? tpl.templates : [];
  g.currentTemplate = (tpl && tpl.ok !== false) ? tpl.current : null;
  g.paused = (paused && paused.ok !== false && Array.isArray(paused.items)) ? paused.items : [];
  g.metric = (metric && metric.ok !== false) ? metric.metric : null;
  g.authorHour = (author && author.ok !== false) ? author.author_hour : null;
  g.projects = (projects && projects.ok !== false && Array.isArray(projects.projects)) ? projects.projects : [];
  ccRenderGovSummary();
  ccRenderGovTemplates();
  ccRenderGovRules();
  ccRenderGovWayOfWorking();
  ccRenderGovApprovals();
  ccRenderGovEvents();
  if (!g.pollTimer) {
    g.pollTimer = setInterval(() => { if (ccEl('cc-pane-governance') && !ccEl('cc-pane-governance').hidden) ccGovPollEvents(); }, 5000);
  }
}

function ccGovProjectOptions() {
  const g = CC_STATE.gov;
  return `<option value="" ${g.projectId === '' ? 'selected' : ''}>All projects (global)</option>` +
    g.projects.map(p => `<option value="${ccEscAttr(p.id)}" ${p.id === g.projectId ? 'selected' : ''}>${ccEsc(p.name || p.id)}</option>`).join('');
}

function ccGovSetProject(v) {
  CC_STATE.gov.projectId = v;
  loadGovernance();
}

function ccRenderGovSummary() {
  const el = ccEl('cc-gov-summary');
  if (!el) return;
  const s = CC_STATE.gov.summary;
  if (!s) { el.innerHTML = '<div class="cc-empty">Governance summary unavailable.</div>'; return; }
  const r = s.rules || {};
  const cards = [
    ['Rules enforced', r.enforce || 0, 'ok'],
    ['Advisory', r.advisory || 0, 'warn'],
    ['Off', r.off || 0, ''],
    ['Blocked (24h)', s.blocked_24h || 0, 'deny'],
    ['Gated (24h)', s.gated_24h || 0, 'warn'],
    ['Warnings (24h)', s.warnings_24h || 0, ''],
    ['Pending approvals', s.pending_approvals || 0, 'warn'],
    ['SLA breached', s.sla_breached || 0, 'deny'],
  ];
  el.innerHTML = cards.map(c => `<div class="cc-stat ${c[2]}"><div class="cc-stat-num">${ccEsc(c[1])}</div><div class="cc-stat-label">${ccEsc(c[0])}</div></div>`).join('');
  ccSet('cc-gov-scope-label', CC_STATE.gov.projectId ? `project: ${ccStateProjectName(CC_STATE.gov.projectId)}` : 'global overrides');
}

function ccStateProjectName(id) {
  const p = (CC_STATE.gov.projects || []).find(x => x.id === id);
  return p ? (p.name || p.id) : id;
}

function ccRenderGovTemplates() {
  const el = ccEl('cc-gov-templates');
  if (!el) return;
  const g = CC_STATE.gov;
  const manage = ccCan('workspace.manage', g.projectId || undefined);
  const cur = g.currentTemplate;
  const curHtml = cur ? `<div class="cc-tpl-current">
    <div><b>Active template:</b> ${ccEsc(cur.template_name || cur.template)} <span class="cc-chip">${ccEsc(cur.template)}</span></div>
    <div class="cc-muted">Terminology: ${Object.values(cur.terminology || {}).map(ccEsc).join(' · ')}</div>
    <div class="cc-muted">Stages: ${(cur.stages || []).map(s => ccEsc(s.name || s.id)).join(' → ')}</div>
  </div>` : '';
  const cards = g.templates.map(t => {
    const stages = (t.stages || []).map(s => ccEsc(s.name || s.id)).join(' → ');
    const active = cur && cur.template === t.id;
    return `<div class="cc-tpl-card ${active ? 'active' : ''}">
      <div class="cc-tpl-head"><b>${ccEsc(t.name)}</b><span class="cc-chip">${ccEsc(t.id)}</span>${active ? '<span class="cc-pill ok">active</span>' : ''}</div>
      <div class="cc-muted">${ccEsc(t.description || '')}</div>
      <div class="cc-muted">Stages: ${stages}</div>
      <div class="cc-tpl-actions">
        <button class="cc-btn ${active ? '' : 'primary'} cc-tpl-apply" data-tpl="${ccEscAttr(t.id)}" ${!g.projectId ? 'disabled title="Select a project to assign a template"' : (manage ? '' : 'disabled title="Requires workspace.manage"')}>Apply to ${ccEsc(g.projectId || 'project')}</button>
      </div>
    </div>`;
  }).join('');
  el.innerHTML = `<div class="cc-form-row"><label class="cc-muted">Project context:</label>
      <select id="cc-gov-project-select" onchange="ccGovSetProject(this.value)">${ccGovProjectOptions()}</select>
    </div>${curHtml}<div class="cc-tpl-grid">${cards}</div>`;
  el.querySelectorAll('.cc-tpl-apply').forEach(b => b.addEventListener('click', () => ccGovApplyTemplate(b.dataset.tpl)));
}

async function ccGovApplyTemplate(tid) {
  const pid = CC_STATE.gov.projectId;
  if (!pid) return;
  const res = await api('POST', '/api/workspaces/assign', { project_id: pid, template_id: tid });
  if (res && res.ok === false) { ccTryToast(res.error || res.code || 'template update failed'); return; }
  ccTryToast('Template applied');
  await loadGovernance();
}

function ccGovRuleCard(r) {
  const g = CC_STATE.gov;
  const manage = ccCan('governance.manage', g.projectId || undefined);
  const mode = r.mode || 'enforce';
  const modeBtns = ['enforce', 'advisory', 'off'].map(mo => {
    const lockedOut = r.locked && mo === 'off';
    const lockedAdv = r.locked && mo === 'advisory' && mode !== 'advisory';
    const dis = !manage || lockedOut || lockedAdv;
    const title = lockedOut ? 'Locked by baseline policy' : lockedAdv ? 'Locked by baseline policy' : (!manage ? 'Requires governance.manage' : '');
    return `<button class="cc-mode-btn ${mode === mo ? 'on ' + mo : ''}" data-rule="${ccEscAttr(r.id)}" data-mode="${mo}" ${dis ? `disabled title="${ccEscAttr(title || 'Locked by baseline policy')}"` : ''}>${mo === 'enforce' ? 'Enforce' : mo === 'advisory' ? 'Advisory' : 'Off'}</button>`;
  }).join('');
  const sev = r.severity || 'medium';
  const src = r.mode_source === 'override' ? '<span class="cc-badge ov">Override</span>' : '<span class="cc-badge">Baseline</span>';
  const paramsJson = JSON.stringify(r.params || {}, null, 2);
  return `<div class="cc-rule-card ${mode}">
    <div class="cc-rule-head">
      <b>${ccEsc(r.title || r.id)}</b>
      <span class="cc-pill sev-${ccEscAttr(sev)}">${ccEsc(sev)}</span>
      ${r.locked ? '<span class="cc-lock" title="Locked by baseline policy">🔒 locked</span>' : ''}
      ${src}
      <span style="flex:1"></span>
      <div class="cc-mode-seg" role="group" aria-label="Rule mode">${modeBtns}</div>
    </div>
    <div class="cc-rule-desc">${ccEsc(r.description || '')}</div>
    <div class="cc-rule-meta"><code>${ccEsc(r.id)}</code><span class="cc-chip">${ccEsc(r.category || '')}</span></div>
    <details class="cc-params"><summary class="cc-muted">Params</summary>
      <textarea class="cc-params-json" data-rule="${ccEscAttr(r.id)}" rows="4">${ccEsc(paramsJson)}</textarea>
      <div class="cc-form-row">
        <button class="cc-btn primary cc-params-save" data-rule="${ccEscAttr(r.id)}" ${manage ? '' : 'disabled title="Requires governance.manage"'}>Save params</button>
        <button class="cc-btn cc-params-reset" data-rule="${ccEscAttr(r.id)}" ${manage ? '' : 'disabled title="Requires governance.manage"'}>Reset override</button>
        <span class="cc-muted cc-params-msg" data-rule="${ccEscAttr(r.id)}"></span>
      </div>
    </details>
  </div>`;
}

function ccRenderGovRules() {
  const el = ccEl('cc-gov-rules');
  if (!el) return;
  const g = CC_STATE.gov;
  const rules = g.rules;
  const countEl = ccEl('cc-gov-rules-count');
  if (countEl) countEl.textContent = `${rules.length} rule${rules.length === 1 ? '' : 's'}`;
  const sections = [
    ['Approval Gates', r => r.category === 'gate'],
    ['Guardrail Rules', r => r.category === 'guardrail'],
    ['Escalation & SLA Policies', r => r.category === 'escalation'],
  ];
  el.innerHTML = sections.map(([title, fn]) => {
    const list = rules.filter(fn);
    return `<div class="cc-rule-section"><div class="cc-subhead">${title}</div>${list.map(ccGovRuleCard).join('') || '<div class="cc-empty">No rules in this category.</div>'}</div>`;
  }).join('');
  ccWireGovRuleControls(el);
  const rf = ccEl('cc-gov-rule-filter');
  if (rf) {
    const cur = g.ruleFilter || '';
    rf.innerHTML = '<option value="">All rules</option>' + rules.map(r => `<option value="${ccEscAttr(r.id)}" ${r.id === cur ? 'selected' : ''}>${ccEsc(r.id)}</option>`).join('');
  }
}

function ccRenderGovWayOfWorking() {
  const el = ccEl('cc-gov-wayofworking');
  if (!el) return;
  const g = CC_STATE.gov;
  const rules = g.rules.filter(r => r.category === 'way_of_working');
  el.innerHTML = rules.map(ccGovRuleCard).join('') || '<div class="cc-empty">No way-of-working guardrails configured.</div>';
  ccWireGovRuleControls(el);
  ccRenderGovPaused();
  ccRenderGovMetric();
  ccRenderGovAuthorHour();
}

function ccWireGovRuleControls(root) {
  root.querySelectorAll('.cc-mode-btn').forEach(btn => {
    btn.addEventListener('click', () => ccGovSetRuleMode(btn.dataset.rule, btn.dataset.mode));
  });
  root.querySelectorAll('.cc-params-save').forEach(btn => {
    btn.addEventListener('click', () => ccGovSaveRuleParams(btn.dataset.rule));
  });
  root.querySelectorAll('.cc-params-reset').forEach(btn => {
    btn.addEventListener('click', () => ccGovResetRuleOverride(btn.dataset.rule));
  });
}

async function ccGovSetRuleMode(ruleId, mode) {
  const res = await api('PUT', `/api/governance/rules/${encodeURIComponent(ruleId)}`,
    { project_id: CC_STATE.gov.projectId || '', mode });
  if (res && res.ok === false) { ccTryToast(res.error || res.code || 'rule update failed'); return; }
  await loadGovernance();
}

async function ccGovSaveRuleParams(ruleId) {
  const ta = document.querySelector(`.cc-params-json[data-rule="${ruleId}"]`);
  const msg = document.querySelector(`.cc-params-msg[data-rule="${ruleId}"]`);
  let params;
  try { params = JSON.parse((ta && ta.value) || '{}'); }
  catch (e) { if (msg) msg.textContent = 'Invalid JSON'; return; }
  const res = await api('PUT', `/api/governance/rules/${encodeURIComponent(ruleId)}`,
    { project_id: CC_STATE.gov.projectId || '', params });
  if (res && res.ok === false) { if (msg) msg.textContent = res.error || res.code || 'save failed'; return; }
  await loadGovernance();
}

async function ccGovResetRuleOverride(ruleId) {
  const pid = CC_STATE.gov.projectId || '';
  const url = `/api/governance/rules/${encodeURIComponent(ruleId)}/override?project_id=${encodeURIComponent(pid)}`;
  const res = await api('DELETE', url);
  if (res && res.ok === false) { ccTryToast(res.error || res.code || 'reset failed'); return; }
  await loadGovernance();
}

function ccRenderGovPaused() {
  const el = ccEl('cc-gov-paused');
  if (!el) return;
  const items = CC_STATE.gov.paused || [];
  const manage = ccCan('governance.manage', CC_STATE.gov.projectId || undefined);
  if (!items.length) { el.innerHTML = ''; return; }
  el.innerHTML = `<div class="cc-subhead">Paused Board</div><div class="cc-paused-grid">${items.map(it => `<div class="cc-paused-card">
    <div><b>${ccEsc(it.name || it.track_id)}</b> <span class="cc-chip">${ccEsc(it.track_id)}</span></div>
    <div class="cc-muted">${ccEsc(it.reason || 'Paused')}${it.paused_at ? ' · ' + ccEsc(it.paused_at) : ''}</div>
    <button class="cc-btn primary cc-paused-resume" data-track="${ccEscAttr(it.track_id)}" data-project="${ccEscAttr(it.project_id || CC_STATE.gov.projectId || '')}" ${manage ? '' : 'disabled title="Requires governance.manage"'}>Resume</button>
  </div>`).join('')}</div>`;
  el.querySelectorAll('.cc-paused-resume').forEach(b => b.addEventListener('click', async () => {
    await api('POST', `/api/governance/paused/tracks/${encodeURIComponent(b.dataset.track)}/resume`, { project_id: b.dataset.project || '' });
    await loadGovernance();
  }));
}

function ccRenderGovMetric() {
  const el = ccEl('cc-gov-metric');
  if (!el) return;
  const m = CC_STATE.gov.metric || {};
  const manage = ccCan('governance.manage', CC_STATE.gov.projectId || undefined);
  el.innerHTML = `<div class="cc-subhead">Weekly Outcome Metric</div>
    <div class="cc-muted">One headline metric per project / team (${ccEsc(m.week || 'this week')}).</div>
    <div class="cc-form-row">
      <input id="cc-metric-name" type="text" placeholder="Headline metric" value="${ccEscAttr(m.name || '')}">
      <input id="cc-metric-current" type="text" placeholder="Current" value="${ccEscAttr(m.current == null ? '' : m.current)}">
      <input id="cc-metric-target" type="text" placeholder="Target" value="${ccEscAttr(m.target == null ? '' : m.target)}">
      <input id="cc-metric-unit" type="text" placeholder="Unit" value="${ccEscAttr(m.unit || '')}">
      <button class="cc-btn primary" id="cc-metric-save" ${manage ? '' : 'disabled title="Requires governance.manage"'}>Save metric</button>
    </div>`;
  const btn = ccEl('cc-metric-save');
  if (btn) btn.addEventListener('click', async () => {
    const payload = {
      project_id: CC_STATE.gov.projectId || '',
      name: (ccEl('cc-metric-name') && ccEl('cc-metric-name').value || '').trim(),
      current: (ccEl('cc-metric-current') && ccEl('cc-metric-current').value || '').trim(),
      target: (ccEl('cc-metric-target') && ccEl('cc-metric-target').value || '').trim(),
      unit: (ccEl('cc-metric-unit') && ccEl('cc-metric-unit').value || '').trim(),
    };
    const res = await api('PUT', '/api/governance/way-of-working/metrics', payload);
    if (res && res.ok === false) { ccTryToast(res.error || res.code || 'metric save failed'); return; }
    await loadGovernance();
  });
}

function ccRenderGovAuthorHour() {
  const el = ccEl('cc-gov-author-hour');
  if (!el) return;
  const a = CC_STATE.gov.authorHour || {};
  const manage = ccCan('governance.manage', CC_STATE.gov.projectId || undefined);
  el.innerHTML = `<div class="cc-subhead">Author Hour</div>
    <div class="cc-muted">Weekly deep-writing slot: ${ccEsc(a.day || 'Friday')} ${ccEsc(a.start || '09:00')} · ${ccEsc(a.duration_minutes || 90)} min · ${a.completed_this_week ? '<span class="cc-pill ok">completed this week</span>' : '<span class="cc-pill warn">pending this week</span>'}</div>
    <div class="cc-form-row">
      <input id="cc-author-day" type="text" placeholder="Day" value="${ccEscAttr(a.day || 'Friday')}">
      <input id="cc-author-start" type="text" placeholder="HH:MM" value="${ccEscAttr(a.start || '09:00')}">
      <input id="cc-author-dur" type="number" min="15" step="15" value="${ccEscAttr(a.duration_minutes || 90)}">
      <button class="cc-btn" id="cc-author-save" ${manage ? '' : 'disabled title="Requires governance.manage"'}>Save slot</button>
      <button class="cc-btn primary" id="cc-author-done" ${manage ? '' : 'disabled title="Requires governance.manage"'}>${a.completed_this_week ? 'Mark not done' : 'Mark done this week'}</button>
    </div>`;
  const save = ccEl('cc-author-save');
  if (save) save.addEventListener('click', async () => {
    const res = await api('PUT', '/api/governance/way-of-working/author-hour', {
      project_id: CC_STATE.gov.projectId || '',
      day: (ccEl('cc-author-day') && ccEl('cc-author-day').value || '').trim(),
      start: (ccEl('cc-author-start') && ccEl('cc-author-start').value || '').trim(),
      duration_minutes: Number((ccEl('cc-author-dur') && ccEl('cc-author-dur').value) || 90),
    });
    if (res && res.ok === false) { ccTryToast(res.error || res.code || 'save failed'); return; }
    await loadGovernance();
  });
  const done = ccEl('cc-author-done');
  if (done) done.addEventListener('click', async () => {
    const res = await api('PUT', '/api/governance/way-of-working/author-hour', {
      project_id: CC_STATE.gov.projectId || '',
      completed: !(CC_STATE.gov.authorHour && CC_STATE.gov.authorHour.completed_this_week),
    });
    if (res && res.ok === false) { ccTryToast(res.error || res.code || 'update failed'); return; }
    await loadGovernance();
  });
}

function ccRenderGovApprovals() {
  const el = ccEl('cc-gov-approvals');
  if (!el) return;
  const rows = CC_STATE.gov.approvals || [];
  const countEl = ccEl('cc-gov-approvals-count');
  if (countEl) countEl.textContent = `${rows.length} pending`;
  if (!rows.length) { el.innerHTML = '<div class="cc-empty">No pending approvals</div>'; return; }
  el.innerHTML = rows.map(a => {
    const breached = !!a.sla_breached;
    const cap = a.required_capability || 'gate.approve';
    const dis = !a.can_decide;
    const title = dis ? `Requires ${cap}` : '';
    const task = a.task ? `${a.task.title || a.task.id} · ${a.task.status || ''}` : '';
    return `<div class="cc-approval-card ${breached ? 'breached' : ''}" data-id="${ccEscAttr(a.id)}">
      <div class="cc-approval-head">
        <span class="cc-chip">${ccEsc(a.kind || 'gate')}</span>
        <b>${ccEsc(String(a.summary || '').slice(0, 140))}</b>
        <span style="flex:1"></span>
        <span class="cc-pill ${breached ? 'deny' : 'warn'}">${breached ? 'SLA breached' : 'pending'}</span>
      </div>
      <div class="cc-muted">Approval ${ccEsc(a.id)} · task: ${ccEsc(task || '—')} · requested by ${ccEsc(a.requested_by || '—')} · requires <code>${ccEsc(cap)}</code></div>
      <div class="cc-muted">Created ${ccEsc(a.created_at || '')}${a.sla_due_at ? ' · SLA due ' + ccEsc(a.sla_due_at) : ''}</div>
      <div class="cc-form-row">
        <input type="text" class="cc-approval-note" placeholder="Decision note (optional)" style="flex:1">
        <button class="cc-btn primary cc-approve-btn" data-id="${ccEscAttr(a.id)}" ${dis ? `disabled title="${ccEscAttr(title)}"` : ''}>Approve</button>
        <button class="cc-btn danger cc-deny-btn" data-id="${ccEscAttr(a.id)}" ${dis ? `disabled title="${ccEscAttr(title)}"` : ''}>Deny</button>
      </div>
    </div>`;
  }).join('');
  el.querySelectorAll('.cc-approve-btn').forEach(b => b.addEventListener('click', () => ccGovDecide(b.dataset.id, 'approve', b)));
  el.querySelectorAll('.cc-deny-btn').forEach(b => b.addEventListener('click', () => ccGovDecide(b.dataset.id, 'deny', b)));
}

async function ccGovDecide(id, decision, btn) {
  const card = btn.closest('.cc-approval-card');
  const noteEl = card ? card.querySelector('.cc-approval-note') : null;
  const note = noteEl ? noteEl.value : '';
  const res = await api('POST', `/api/governance/approvals/${encodeURIComponent(id)}/decide`, { decision, note });
  if (res && res.ok === false) { ccTryToast(res.error || res.code || 'decision failed'); return; }
  ccTryToast(decision === 'approve' ? 'Approved' : 'Denied');
  await loadGovernance();
}

function ccGovSetFilter(f) {
  CC_STATE.gov.eventFilter = f;
  document.querySelectorAll('[data-cc-gov-filter]').forEach(b => b.classList.toggle('on', b.dataset.ccGovFilter === f));
  ccGovPollEvents();
}

function ccGovSetRuleFilter(v) {
  CC_STATE.gov.ruleFilter = v;
  ccGovPollEvents();
}

async function ccGovPollEvents() {
  const g = CC_STATE.gov;
  const parts = ['limit=100'];
  if (g.eventFilter && g.eventFilter !== 'all') parts.push(`outcome=${encodeURIComponent(g.eventFilter)}`);
  if (g.ruleFilter) parts.push(`rule_id=${encodeURIComponent(g.ruleFilter)}`);
  if (g.projectId) parts.push(`project_id=${encodeURIComponent(g.projectId)}`);
  const res = await api('GET', `/api/governance/events?${parts.join('&')}`);
  if (res && res.ok !== false && Array.isArray(res.events)) {
    g.events = res.events;
    g.eventsSince = g.events.reduce((mx, e) => Math.max(mx, Number(e.id || 0)), g.eventsSince || 0);
    ccRenderGovEvents();
  }
}

function ccRenderGovEvents() {
  const el = ccEl('cc-gov-events');
  if (!el) return;
  const rows = CC_STATE.gov.events || [];
  if (!rows.length) { el.innerHTML = '<div class="cc-empty">No governance events recorded yet.</div>'; return; }
  el.innerHTML = `<table class="cc-tbl"><thead><tr>
    <th>Time</th><th>Rule</th><th>Mode</th><th>Outcome</th><th>Subject</th><th>Actor</th><th>Project</th><th>Detail</th>
  </tr></thead><tbody>${rows.map(e => {
    const out = String(e.outcome || '');
    const den = out === 'blocked' || out === 'denied';
    const cls = den ? 'deny' : out === 'gated' ? 'warn' : out === 'warned' ? 'info' : '';
    return `<tr class="${den ? 'cc-denied' : ''}">
      <td>${ccEsc(e.ts || '')}</td>
      <td><b>${ccEsc(e.rule_id || '')}</b><div class="cc-muted">${ccEsc(e.category || '')}</div></td>
      <td><span class="cc-chip">${ccEsc(e.mode || '')}</span></td>
      <td><span class="cc-pill ${cls}">${ccEsc(out)}</span></td>
      <td>${ccEsc(e.subject_type || '')}${e.subject_id ? `<div class="cc-muted">${ccEsc(e.subject_id)}</div>` : ''}</td>
      <td>${ccEsc(e.actor || '—')}</td>
      <td>${ccEsc(e.project_id || '—')}</td>
      <td title="${ccEscAttr(e.detail || '')}">${ccEsc(String(e.detail || '').slice(0, 100))}</td>
    </tr>`;
  }).join('')}</tbody></table>`;
}

document.addEventListener('keydown', e => {
  if (e.key === 'Escape') {
    const view = ccEl('cc-view');
    if (view && view.classList.contains('show')) closeControlCenter();
  }
});
