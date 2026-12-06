"""Functional test cases for thesis chapter 4.4, run for real against the production
stack (API through nginx, worker.notify with its own DB). Writes ft_results.json."""

import asyncio
import json
import time
import uuid

import httpx
import websockets

WEB = "http://web"
API = WEB + "/api/v1"
DIRECT = "http://api:8000/api/v1"  # account setup only (nginx rate-limits sign-in)
R = []
c = httpx.Client(timeout=30)


def case(module, name, inp, expected, actual, ok, note=""):
    R.append(
        dict(
            module=module,
            name=name,
            input=inp,
            expected=expected,
            actual=actual,
            ok=bool(ok),
            note=note,
        )
    )
    print(("PASS " if ok else "FAIL ") + f"[{module}] {name}: {actual}", flush=True)


def H(tok):
    return {"Authorization": f"Bearer {tok}"}


PW = "Test" + uuid.uuid4().hex[:8] + "A1"


def account(name, via=DIRECT):
    email = f"{name}-{uuid.uuid4().hex[:6]}@example.com"
    r = c.post(
        f"{via}/auth/register",
        json={"email": email, "password": PW, "full_name": name.title()},
    )
    assert r.status_code == 201, r.text
    t = c.post(f"{DIRECT}/auth/login", data={"username": email, "password": PW}).json()
    me = c.get(f"{API}/users/me", headers=H(t["access_token"])).json()
    return {
        "email": email,
        "tok": t["access_token"],
        "ref": t["refresh_token"],
        "id": me["id"],
        "h": H(t["access_token"]),
    }


# ── authentication ──
M = "Xác thực"
email = f"lan-{uuid.uuid4().hex[:6]}@example.com"
r = c.post(
    f"{API}/auth/register", json={"email": email, "password": PW, "full_name": "Lan"}
)
case(
    M,
    "Đăng ký thành công",
    "email mới, mật khẩu đủ mạnh",
    "201, trả về user",
    f"{r.status_code}",
    r.status_code == 201,
)
r = c.post(
    f"{API}/auth/register", json={"email": email, "password": PW, "full_name": "Lan"}
)
case(
    M,
    "Đăng ký email trùng",
    "email đã có",
    "400 auth.email_exists",
    f"{r.status_code} {r.json().get('detail')}",
    r.status_code == 400,
)
r = c.post(
    f"{API}/auth/register",
    json={
        "email": f"x{uuid.uuid4().hex[:5]}@example.com",
        "password": "123",
        "full_name": "X",
    },
)
case(
    M, "Mật khẩu yếu", "password = 123", "422", f"{r.status_code}", r.status_code == 422
)
r = c.post(f"{API}/auth/login", data={"username": email, "password": PW})
tok = r.json()
case(
    M,
    "Đăng nhập đúng",
    "email + mật khẩu đúng",
    "200, access + refresh token",
    f"{r.status_code}, token_type={tok.get('token_type')}",
    r.status_code == 200 and "refresh_token" in tok,
)
r = c.post(f"{API}/auth/login", data={"username": email, "password": "Sai12345A"})
case(
    M,
    "Đăng nhập sai mật khẩu",
    "mật khẩu sai",
    "401, không nói sai phần nào",
    f"{r.status_code} {r.json().get('detail')}",
    r.status_code == 401,
)
codes = [
    c.post(
        f"{DIRECT}/auth/login", data={"username": email, "password": "Sai12345A"}
    ).status_code
    for _ in range(5)
]
case(
    M,
    "Khoá sau 5 lần sai",
    "sai mật khẩu liên tiếp",
    "lần thứ 5 trở đi: 423",
    " → ".join(map(str, codes)),
    codes[-1] == 423,
)
lock_ok = c.post(
    f"{DIRECT}/auth/login", data={"username": email, "password": PW}
).status_code
case(
    M,
    "Đúng mật khẩu khi đang bị khoá",
    "mật khẩu đúng trong 15 phút khoá",
    "423",
    f"{lock_ok}",
    lock_ok == 423,
)
r = c.post(f"{API}/auth/refresh", json={"refresh_token": tok["refresh_token"]})
case(
    M,
    "Làm mới token",
    "refresh token hợp lệ",
    "200, cặp token mới",
    f"{r.status_code}",
    r.status_code == 200,
)
r2 = c.post(f"{API}/auth/refresh", json={"refresh_token": tok["refresh_token"]})
case(
    M,
    "Dùng lại refresh token",
    "refresh token đã dùng",
    "401",
    f"{r2.status_code}",
    r2.status_code == 401,
)
r = c.get(f"{API}/users/me")
case(
    M,
    "Không có token",
    "không header Authorization",
    "401",
    f"{r.status_code}",
    r.status_code == 401,
)
r = c.get(f"{API}/users/me", headers=H("eyJhbGciOiJIUzI1NiJ9.e30.sai"))
case(M, "Token giả", "JWT sai chữ ký", "401", f"{r.status_code}", r.status_code == 401)
r = c.post(f"{API}/auth/forgot-password", json={"email": email})
case(
    M,
    "Quên mật khẩu khi chưa cấu hình SMTP",
    "POST /auth/forgot-password",
    "404 auth.password_reset_disabled",
    f"{r.status_code} {r.json().get('detail')}",
    r.status_code == 404,
    "môi trường test không có SMTP",
)
r = c.post(f"{API}/auth/google", json={"credential": "x" * 40, "mode": "signin"})
case(
    M,
    "Google khi máy chủ chưa cấu hình",
    "POST /auth/google",
    "404 auth.google_disabled",
    f"{r.status_code} {r.json().get('detail')}",
    r.status_code == 404,
)

# ── projects, tasks ──
A, B, V, X = account("owner"), account("member"), account("viewer"), account("outsider")
ws = c.post(
    f"{API}/workspaces", json={"name": "Nhóm đồ án", "type": "team"}, headers=A["h"]
).json()
for u in (B, V):
    c.post(
        f"{API}/workspaces/{ws['id']}/members/invite",
        json={"email": u["email"]},
        headers=A["h"],
    )
P = c.post(
    f"{API}/projects",
    json={"name": "Dự án kiểm thử", "workspace_id": ws["id"], "methodology": "scrum"},
    headers=A["h"],
).json()
c.post(
    f"{API}/projects/{P['id']}/members",
    json={"user_id": B["id"], "project_role": "member"},
    headers=A["h"],
)
c.post(
    f"{API}/projects/{P['id']}/members",
    json={"user_id": V["id"], "project_role": "viewer"},
    headers=A["h"],
)
M = "Task"
r = c.post(
    f"{API}/tasks",
    json={"project_id": P["id"], "title": "Thiết kế CSDL", "assignee_id": B["id"]},
    headers=A["h"],
)
t1 = r.json()
case(
    M,
    "Tạo task",
    "title, project_id, assignee",
    "201, task status = todo",
    f"{r.status_code}, status={t1.get('status')}",
    r.status_code == 201 and t1.get("status") == "todo",
)
r = c.post(f"{API}/tasks", json={"project_id": P["id"], "title": ""}, headers=A["h"])
case(M, "Tiêu đề rỗng", 'title = ""', "422", f"{r.status_code}", r.status_code == 422)
t2 = c.post(
    f"{API}/tasks", json={"project_id": P["id"], "title": "Viết API"}, headers=A["h"]
).json()
c.post(
    f"{API}/tasks/{t2['id']}/dependencies",
    json={"depends_on_id": t1["id"]},
    headers=A["h"],
)
r = c.put(
    f"{API}/tasks/{t2['id']}/status", json={"status": "in_progress"}, headers=A["h"]
)
case(
    M,
    "Task bị chặn bởi phụ thuộc",
    "t2 phụ thuộc t1 (todo) → in_progress",
    "400 task.error_dependencies_not_done",
    f"{r.status_code} {r.json().get('detail')}",
    r.status_code == 400,
)
r = c.put(f"{API}/tasks/{t1['id']}/status", json={"status": "done"}, headers=B["h"])
case(
    M,
    "Cập nhật trạng thái",
    "t1: todo → done",
    "200",
    f"{r.status_code}, status={r.json().get('status')}",
    r.status_code == 200,
)
r = c.put(
    f"{API}/tasks/{t2['id']}/status", json={"status": "in_progress"}, headers=A["h"]
)
case(
    M,
    "Hết bị chặn khi phụ thuộc xong",
    "t1 done → t2 in_progress",
    "200",
    f"{r.status_code}",
    r.status_code == 200,
)
parent = c.post(
    f"{API}/tasks", json={"project_id": P["id"], "title": "Task cha"}, headers=A["h"]
).json()
c.post(
    f"{API}/tasks",
    json={"project_id": P["id"], "title": "Task con", "parent_task_id": parent["id"]},
    headers=A["h"],
)
r = c.put(f"{API}/tasks/{parent['id']}/status", json={"status": "done"}, headers=A["h"])
case(
    M,
    "Task cha khi con chưa xong",
    "task cha → done",
    "400 task.error_subtasks_not_done",
    f"{r.status_code} {r.json().get('detail')}",
    r.status_code == 400,
)
other = c.post(
    f"{API}/projects",
    json={"name": "Dự án khác", "workspace_id": ws["id"]},
    headers=A["h"],
).json()
c.post(
    f"{API}/tasks",
    json={"project_id": other["id"], "title": "Task dự án khác"},
    headers=A["h"],
)
r = c.get(f"{API}/tasks", params={"project_id": P["id"]}, headers=A["h"])
items = r.json() if isinstance(r.json(), list) else r.json().get("items", [])
case(
    M,
    "Danh sách task theo dự án",
    "GET /tasks?project_id=P (workspace có 2 dự án)",
    "200, chỉ task của dự án P",
    f"{r.status_code}, {len(items)} task, dự án khác: {sum(t.get('project_id') != P['id'] for t in items)}",
    r.status_code == 200
    and len(items) >= 1
    and all(t.get("project_id") == P["id"] for t in items),
)
r = c.get(f"{API}/tasks/{t1['id']}", headers=X["h"])
case(
    M,
    "Người ngoài dự án xem task",
    "user không thuộc dự án",
    "403 / 404",
    f"{r.status_code}",
    r.status_code in (403, 404),
)
tmp = c.post(
    f"{API}/tasks", json={"project_id": P["id"], "title": "Task tạm"}, headers=A["h"]
).json()
r = c.delete(f"{API}/tasks/{tmp['id']}", headers=A["h"])
g = c.get(f"{API}/tasks/{tmp['id']}", headers=A["h"])
case(
    M,
    "Xoá task (xoá mềm)",
    "DELETE /tasks/{id}",
    "2xx, sau đó GET → 404",
    f"{r.status_code}, GET {g.status_code}",
    r.status_code in (200, 204) and g.status_code == 404,
)

# ── RBAC ──
M = "Phân quyền"
r = c.post(
    f"{API}/tasks", json={"project_id": P["id"], "title": "Viewer tạo"}, headers=V["h"]
)
case(
    M,
    "Viewer tạo task",
    "project_role = viewer",
    "403",
    f"{r.status_code}",
    r.status_code == 403,
)
r = c.post(
    f"{API}/tasks", json={"project_id": P["id"], "title": "Member tạo"}, headers=B["h"]
)
case(
    M,
    "Member tạo task",
    "project_role = member",
    "201",
    f"{r.status_code}",
    r.status_code == 201,
)
r = c.delete(f"{API}/projects/{P['id']}", headers=B["h"])
case(
    M,
    "Member bỏ dự án vào thùng rác",
    "member, DELETE /projects/{id}",
    "403 (chỉ chủ dự án)",
    f"{r.status_code} {r.json().get('detail') if r.content else ''}",
    r.status_code == 403,
)
pws = c.get(f"{API}/workspaces", headers=A["h"]).json()
personal = next(
    w
    for w in (pws if isinstance(pws, list) else pws.get("items", []))
    if w.get("type") == "personal"
)
r = c.post(
    f"{API}/workspaces/{personal['id']}/members/invite",
    json={"email": X["email"]},
    headers=A["h"],
)
case(
    M,
    "Mời vào workspace cá nhân",
    "workspace type = personal",
    "400 workspace.personal_cannot_invite",
    f"{r.status_code} {r.json().get('detail')}",
    r.status_code == 400,
)
r = c.post(
    f"{API}/workspaces/{ws['id']}/members/invite",
    json={"email": B["email"]},
    headers=A["h"],
)
case(
    M,
    "Mời người đã là thành viên",
    "email của member",
    "400 workspace.member_already_exists",
    f"{r.status_code} {r.json().get('detail')}",
    r.status_code == 400,
)
AR = c.post(
    f"{API}/projects",
    json={"name": "Dự án lưu trữ", "workspace_id": ws["id"]},
    headers=A["h"],
).json()
c.post(f"{API}/projects/{AR['id']}/archive", headers=A["h"])
r = c.post(f"{API}/tasks", json={"project_id": AR["id"], "title": "x"}, headers=A["h"])
case(
    M,
    "Sửa dự án đang lưu trữ",
    "tạo task trong dự án archived",
    "409 project.archived",
    f"{r.status_code} {r.json().get('detail')}",
    r.status_code == 409,
)

# ── sprint / methodology ──
M = "Sprint / phương pháp"
s1 = c.post(
    f"{API}/projects/{P['id']}/sprints", json={"name": "Sprint 1"}, headers=A["h"]
).json()
s2 = c.post(
    f"{API}/projects/{P['id']}/sprints", json={"name": "Sprint 2"}, headers=A["h"]
).json()
r = c.post(f"{API}/sprints/{s1['id']}/start", headers=A["h"])
case(
    M,
    "Bắt đầu sprint",
    "dự án Scrum, chưa có sprint chạy",
    "200, status = active",
    f"{r.status_code}, {r.json().get('status')}",
    r.status_code == 200,
)
r = c.post(f"{API}/sprints/{s2['id']}/start", headers=A["h"])
case(
    M,
    "Bắt đầu sprint thứ hai",
    "đã có sprint đang chạy",
    "400",
    f"{r.status_code} {r.json().get('detail')}",
    r.status_code == 400,
)
K = c.post(
    f"{API}/projects",
    json={"name": "Dự án Kanban", "workspace_id": ws["id"], "methodology": "kanban"},
    headers=A["h"],
).json()
r = c.post(
    f"{API}/projects/{K['id']}/sprints", json={"name": "Không được"}, headers=A["h"]
)
case(
    M,
    "Tạo sprint trong dự án Kanban",
    "methodology = kanban",
    "từ chối (4xx)",
    f"{r.status_code} {r.json().get('detail')}",
    400 <= r.status_code < 500,
)
WF = c.post(
    f"{API}/projects",
    json={
        "name": "Dự án Waterfall",
        "workspace_id": ws["id"],
        "methodology": "waterfall",
    },
    headers=A["h"],
).json()
r = c.post(
    f"{API}/projects/{WF['id']}/phases/template",
    json={
        "names": [
            "Phân tích yêu cầu",
            "Thiết kế",
            "Lập trình",
            "Kiểm thử",
            "Triển khai",
        ]
    },
    headers=A["h"],
)
ph = c.get(f"{API}/projects/{WF['id']}/phases", headers=A["h"]).json()
case(
    M,
    "Tạo giai đoạn Waterfall từ mẫu",
    "5 giai đoạn, 14 ngày mỗi giai đoạn",
    "2xx, 5 giai đoạn",
    f"{r.status_code}, {len(ph)} giai đoạn",
    r.status_code in (200, 201) and len(ph) == 5,
)

# ── automation ──
M = "Automation"
r = c.post(
    f"{API}/projects/{P['id']}/automations",
    json={
        "name": "Bug là ưu tiên cao",
        "trigger_event": "task.created",
        "actions": {"type": "set_priority", "value": "high"},
    },
    headers=A["h"],
)
rule = r.json()
case(
    M,
    "Tạo rule",
    "trigger task.created → set_priority high",
    "201, is_active = true",
    f"{r.status_code}, active={rule.get('is_active')}",
    r.status_code == 201,
)
t = c.post(
    f"{API}/tasks",
    json={"project_id": P["id"], "title": "Rule chạy", "priority": "low"},
    headers=A["h"],
).json()
case(
    M,
    "Rule chạy khi tạo task",
    "tạo task priority = low",
    "priority = high",
    f"priority={t.get('priority')}",
    t.get("priority") == "high",
)
c.patch(f"{API}/automations/{rule['id']}/toggle", headers=A["h"])
t = c.post(
    f"{API}/tasks",
    json={"project_id": P["id"], "title": "Rule tắt", "priority": "low"},
    headers=A["h"],
).json()
case(
    M,
    "Tắt rule",
    "toggle rồi tạo task priority = low",
    "priority giữ low",
    f"priority={t.get('priority')}",
    t.get("priority") == "low",
)
r = c.post(
    f"{API}/projects/{P['id']}/automations",
    json={
        "name": "Sai",
        "trigger_event": "task.flying",
        "actions": {"type": "set_priority", "value": "high"},
    },
    headers=A["h"],
)
case(
    M,
    "Trigger không hợp lệ",
    "trigger_event = task.flying",
    "400, báo trigger không hợp lệ",
    f"{r.status_code} {r.json().get('detail')}",
    r.status_code == 400,
)
r = c.post(
    f"{API}/projects/{P['id']}/automations",
    json={
        "name": "Member",
        "trigger_event": "task.created",
        "actions": {"type": "set_priority", "value": "high"},
    },
    headers=V["h"],
)
case(
    M,
    "Viewer tạo rule",
    "project_role = viewer",
    "403",
    f"{r.status_code}",
    r.status_code == 403,
)

# ── notifications, WebSocket, AI ──
M = "Thông báo / WebSocket / AI"
c.post(
    f"{API}/tasks",
    json={"project_id": P["id"], "title": "Giao cho B", "assignee_id": B["id"]},
    headers=A["h"],
)
notes, t0 = [], time.time()
while time.time() - t0 < 15 and not notes:
    notes = c.get(f"{API}/notifications", headers=B["h"]).json()
    time.sleep(0.5)
case(
    M,
    "Thông báo khi được giao task",
    "A giao task cho B",
    "B có thông báo in-app (worker.notify)",
    f"{len(notes)} thông báo sau {time.time() - t0:.1f} s",
    len(notes) >= 1,
)
n = c.get(f"{API}/notifications/unread-count", headers=B["h"]).json()
case(
    M,
    "Số thông báo chưa đọc",
    "GET /notifications/unread-count",
    "≥ 1",
    json.dumps(n),
    (n.get("count") or n.get("unread_count") or 0) >= 1,
)
c.patch(f"{API}/notifications/read-all", headers=B["h"])
n = c.get(f"{API}/notifications/unread-count", headers=B["h"]).json()
case(
    M,
    "Đánh dấu đã đọc tất cả",
    "PATCH /notifications/read-all",
    "0",
    json.dumps(n),
    (n.get("count", n.get("unread_count", 1))) == 0,
)


async def ws_check():
    url = WEB.replace("http", "ws") + "/ws/global"
    async with websockets.connect(url) as w:
        await w.send(json.dumps({"type": "auth", "token": B["tok"]}))
        await w.send("ping")
        good = await asyncio.wait_for(w.recv(), 5)
    async with websockets.connect(url) as w:
        await w.send(json.dumps({"type": "auth", "token": "sai"}))
        try:
            await asyncio.wait_for(w.recv(), 5)
            bad = None
        except websockets.ConnectionClosed as e:
            bad = e.rcvd.code if e.rcvd else None
    return good, bad


good, bad = asyncio.run(ws_check())
case(
    M,
    "WebSocket xác thực bằng tin nhắn đầu",
    "{type: auth, token} rồi ping",
    "pong",
    good,
    good == "pong",
)
case(
    M,
    "WebSocket token sai",
    "token không hợp lệ",
    "đóng kết nối mã 1008",
    str(bad),
    bad == 1008,
)
r = c.get(f"{API}/chat/status", headers=A["h"])
case(
    M,
    "Trợ lý AI khi chưa có khoá",
    "GET /chat/status",
    "configured = false",
    json.dumps(r.json()),
    r.json().get("configured") is False,
    "môi trường test không có khoá AI",
)
c.delete(f"{API}/projects/{P['id']}", headers=A["h"])
r = c.delete(
    f"{API}/projects/{P['id']}/permanent",
    params={"confirm": "Dự án kiểm thử"},
    headers=A["h"],
)
time.sleep(1)
left = [
    x
    for x in c.get(f"{API}/notifications", headers=B["h"]).json()
    if x.get("project_id") == P["id"]
]
case(
    M,
    "Xoá vĩnh viễn dự án",
    "gõ đúng tên dự án",
    "204; thông báo của dự án bị xoá ở worker.notify",
    f"{r.status_code}, còn {len(left)} thông báo",
    r.status_code == 204 and not left,
)

# ── rate limit (last: uses up the sign-in allowance for this IP) ──
codes = [
    c.post(
        f"{API}/auth/login", data={"username": "ai-do@example.com", "password": "x"}
    ).status_code
    for _ in range(25)
]
case(
    "Xác thực",
    "Giới hạn tần suất đăng nhập (Nginx)",
    "25 request /auth/login trong vài giây",
    "429 khi vượt hạn mức Nginx (10 request/phút, dồn tối đa 10)",
    f"{codes.count(401)}×401, {codes.count(429)}×429",
    429 in codes,
    "các test trước trong cùng phút đã dùng một phần hạn mức của IP này",
)

json.dump(
    R, open("/out/ft_results.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1
)
print(
    f"TOTAL {len(R)}  PASS {sum(x['ok'] for x in R)}  FAIL {sum(not x['ok'] for x in R)}"
)
