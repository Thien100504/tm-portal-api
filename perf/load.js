// k6 load test for TaskManager (thesis chapter 4).
// Setup goes straight to the API (http://api:8000) so nginx's sign-in rate
// limit does not block creating the test accounts; the measured traffic goes
// through the production nginx (http://web), like real browsers.
import http from 'k6/http';
import { check, sleep } from 'k6';
import { Trend } from 'k6/metrics';

const API = __ENV.API || 'http://api:8000/api/v1';
const WEB = __ENV.WEB || 'http://web/api/v1';
const USERS = Number(__ENV.USERS || 60);
const PROJECTS = 6;
const TASKS_PER_PROJECT = 40;
const PEAK = Number(__ENV.PEAK || 200);

const loginTrend = new Trend('login_duration', true);

export const options = {
  setupTimeout: '15m',
  scenarios: {
    users: {
      executor: 'ramping-vus',
      startVUs: 0,
      stages: [
        { duration: '1m', target: 50 },
        { duration: '2m', target: 50 },
        { duration: '1m', target: 100 },
        { duration: '2m', target: 100 },
        { duration: '1m', target: PEAK },
        { duration: '2m', target: PEAK },
        { duration: '30s', target: 0 },
      ],
      gracefulRampDown: '30s',
    },
  },
  thresholds: {
    http_req_failed: ['rate<0.01'],
    http_req_duration: ['p(95)<1000'],
    'http_req_duration{name:GET /dashboard/stats}': ['p(95)<2000'],
    'http_req_duration{name:GET /notifications/unread-count}': ['p(95)<2000'],
    'http_req_duration{name:GET /projects}': ['p(95)<2000'],
    'http_req_duration{name:GET /tasks?project_id}': ['p(95)<2000'],
    'http_req_duration{name:POST /tasks}': ['p(95)<2000'],
    'http_req_duration{name:PUT /tasks/{id}/status}': ['p(95)<2000'],
    'http_req_duration{name:GET /notifications}': ['p(95)<2000'],
  },
  summaryTrendStats: ['avg', 'min', 'med', 'p(90)', 'p(95)', 'p(99)', 'max'],
};

const JSONH = (token) => ({
  headers: { 'Content-Type': 'application/json', ...(token ? { Authorization: `Bearer ${token}` } : {}) },
});

function register(i, password) {
  const email = `perf-user-${i}-${Date.now()}@example.com`;
  const r = http.post(`${API}/auth/register`, JSON.stringify({ email, password, full_name: `Perf User ${i}` }), JSONH());
  if (r.status !== 201) throw new Error(`register ${r.status} ${r.body}`);
  const t = Date.now();
  const l = http.post(`${API}/auth/login`, { username: email, password });
  loginTrend.add(Date.now() - t);
  const token = l.json('access_token');
  const me = http.get(`${API}/users/me`, JSONH(token)).json();
  return { email, token, id: me.id };
}

export function setup() {
  const password = `Perf${Math.random().toString(36).slice(2, 10)}A1`;
  const owner = register(0, password);
  const ws = http.post(`${API}/workspaces`, JSON.stringify({ name: 'Perf team', type: 'team' }), JSONH(owner.token)).json();
  const users = [owner];
  for (let i = 1; i < USERS; i++) {
    const u = register(i, password);
    http.post(`${API}/workspaces/${ws.id}/members/invite`, JSON.stringify({ email: u.email }), JSONH(owner.token));
    users.push(u);
  }
  const projects = [];
  for (let p = 0; p < PROJECTS; p++) {
    const pr = http.post(
      `${API}/projects`,
      JSON.stringify({ name: `Perf project ${p}`, workspace_id: ws.id, methodology: 'kanban' }),
      JSONH(owner.token)
    ).json();
    projects.push(pr.id);
    for (const u of users.slice(1)) {
      http.post(`${API}/projects/${pr.id}/members`, JSON.stringify({ user_id: u.id, project_role: 'member' }), JSONH(owner.token));
    }
    for (let t = 0; t < TASKS_PER_PROJECT; t++) {
      const a = users[1 + ((p * TASKS_PER_PROJECT + t) % (users.length - 1))];
      http.post(
        `${API}/tasks`,
        JSON.stringify({ project_id: pr.id, title: `Seed task ${p}-${t}`, assignee_id: a.id, priority: ['low', 'medium', 'high'][t % 3] }),
        JSONH(owner.token)
      );
    }
  }
  return { users: users.map((u) => ({ token: u.token })), projects };
}

const STATUSES = ['todo', 'in_progress', 'review', 'done'];

export default function (data) {
  const u = data.users[(__VU - 1) % data.users.length];
  const project = data.projects[(__VU + __ITER) % data.projects.length];
  const h = JSONH(u.token);
  const tag = (name) => ({ ...h, tags: { name } });

  // opening the dashboard
  check(http.get(`${WEB}/dashboard/stats`, tag('GET /dashboard/stats')), { 'dashboard 200': (r) => r.status === 200 });
  http.get(`${WEB}/notifications/unread-count`, tag('GET /notifications/unread-count'));
  sleep(1 + Math.random());

  // opening a project board
  check(http.get(`${WEB}/projects`, tag('GET /projects')), { 'projects 200': (r) => r.status === 200 });
  const tasks = http.get(`${WEB}/tasks?project_id=${project}`, tag('GET /tasks?project_id'));
  check(tasks, { 'tasks 200': (r) => r.status === 200 });
  sleep(1 + Math.random() * 2);

  // about one visit in four changes something
  if (Math.random() < 0.25) {
    const r = http.post(
      `${WEB}/tasks`,
      JSON.stringify({ project_id: project, title: `Load task ${__VU}-${__ITER}`, priority: 'medium' }),
      tag('POST /tasks')
    );
    check(r, { 'create 201': (x) => x.status === 201 });
    if (r.status === 201) {
      const id = r.json('id');
      const s = STATUSES[1 + Math.floor(Math.random() * 3)];
      check(http.put(`${WEB}/tasks/${id}/status`, JSON.stringify({ status: s }), tag('PUT /tasks/{id}/status')), {
        'status 200': (x) => x.status === 200,
      });
    }
  }
  http.get(`${WEB}/notifications`, tag('GET /notifications'));
  sleep(1 + Math.random() * 2);
}

export function handleSummary(data) {
  return {
    '/out/summary.json': JSON.stringify(data, null, 2),
    stdout: '',
  };
}
