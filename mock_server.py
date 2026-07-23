import http.server
import socketserver
import json
import sqlite3
import random
import string
import datetime
import os
from urllib.parse import urlparse

# PORT 환경변수 (Render, Railway 등)
PORT = int(os.environ.get("PORT", 5000))
# SQLite DB 파일 경로
DB_FILE = os.environ.get("DB_PATH", "licenses.db")
# PostgreSQL 연결용 DATABASE_URL (클라우드 DB 연동)
DATABASE_URL = os.environ.get("DATABASE_URL")

def get_db_connection():
    if DATABASE_URL:
        import psycopg2
        url = DATABASE_URL
        if url.startswith("postgres://"):
            url = url.replace("postgres://", "postgresql://", 1)
        return psycopg2.connect(url)
    else:
        return sqlite3.connect(DB_FILE)

Q = "%s" if DATABASE_URL else "?"

def init_db():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS licenses (
            key TEXT PRIMARY KEY,
            type TEXT NOT NULL,
            registered_hwid TEXT,
            expires_at TEXT,
            created_at TEXT NOT NULL
        )
    """)
    # 기본 테스트 키 삽입
    test_keys = [
        ("TEST-1DAY-KEYY-0001", "1d"),
        ("TEST-7DAY-KEYY-0007", "7d"),
        ("TEST-30DY-KEYY-0030", "30d"),
        ("TEST-LIFE-TIME-9999", "lifetime")
    ]
    for key, ktype in test_keys:
        try:
            conn.commit()
            cursor.execute(
                f"INSERT INTO licenses (key, type, created_at) VALUES ({Q}, {Q}, {Q})",
                (key, ktype, datetime.datetime.now().isoformat())
            )
            conn.commit()
        except Exception:
            conn.rollback()
    conn.close()

def generate_random_key():
    # LICENSE-XXXX-XXXX-XXXX 형식 생성
    def segment():
        return "".join(random.choices(string.ascii_uppercase + string.digits, k=4))
    return f"LIC-{segment()}-{segment()}-{segment()}"

class LicenseRequestHandler(http.server.BaseHTTPRequestHandler):
    def end_headers(self):
        # CORS 헤더 추가
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(200)
        self.end_headers()

    def do_GET(self):
        parsed_path = urlparse(self.path)
        
        # 관리자 웹 패널 서빙
        if parsed_path.path == "/" or parsed_path.path == "/index.html":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(self.get_admin_panel_html().encode("utf-8"))
            return

        # 전체 라이선스 조회 API
        elif parsed_path.path == "/api/admin/keys":
            conn = get_db_connection()
            cursor = conn.cursor()
            cursor.execute("SELECT key, type, registered_hwid, expires_at, created_at FROM licenses ORDER BY created_at DESC")
            rows = cursor.fetchall()
            conn.close()

            keys_list = []
            for row in rows:
                keys_list.append({
                    "key": row[0],
                    "type": row[1],
                    "registered_hwid": row[2],
                    "expires_at": row[3],
                    "created_at": row[4]
                })

            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({"status": "success", "keys": keys_list}).encode("utf-8"))
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        parsed_path = urlparse(self.path)
        content_length = int(self.headers.get('Content-Length', 0))
        post_data = self.rfile.read(content_length).decode('utf-8')
        
        try:
            data = json.loads(post_data) if post_data else {}
        except json.JSONDecodeError:
            data = {}

        # 1. 라이선스 및 HWID 검증 API (Client 사용)
        if parsed_path.path == "/api/verify":
            key = data.get("key", "").strip()
            hwid = data.get("hwid", "").strip()

            if not key or not hwid:
                self.send_json_response(400, {"status": "error", "message": "라이선스 키와 HWID를 모두 제공해야 합니다."})
                return

            conn = get_db_connection()
            cursor = conn.cursor()
            cursor.execute(f"SELECT type, registered_hwid, expires_at FROM licenses WHERE key = {Q}", (key,))
            row = cursor.fetchone()

            if not row:
                conn.close()
                self.send_json_response(200, {"status": "invalid_key", "message": "등록되지 않거나 잘못된 라이선스 키입니다."})
                return

            ktype, db_hwid, db_expires_at = row
            now = datetime.datetime.now()

            # 처음 등록하는 경우 (HWID 결합)
            if db_hwid is None or db_hwid == "":
                # 만료 시간 산출
                expires_at_str = None
                if ktype == "1d":
                    expires_at_str = (now + datetime.timedelta(days=1)).isoformat()
                elif ktype == "7d":
                    expires_at_str = (now + datetime.timedelta(days=7)).isoformat()
                elif ktype == "30d":
                    expires_at_str = (now + datetime.timedelta(days=30)).isoformat()
                elif ktype == "lifetime":
                    expires_at_str = None # 만료 없음

                cursor.execute(
                    f"UPDATE licenses SET registered_hwid = {Q}, expires_at = {Q} WHERE key = {Q}",
                    (hwid, expires_at_str, key)
                )
                conn.commit()
                conn.close()

                self.send_json_response(200, {
                    "status": "success",
                    "type": ktype,
                    "expires_at": expires_at_str,
                    "message": f"라이선스가 기기에 최초 등록되었습니다. ({ktype} 라이선스)"
                })
                return

            # 등록된 기기가 다를 경우 (HWID 락)
            if db_hwid != hwid:
                conn.close()
                self.send_json_response(200, {
                    "status": "hwid_mismatch",
                    "message": "하드웨어 락 감지: 다른 기기에 바인딩된 라이선스 키입니다."
                })
                return

            # 등록된 기기와 일치하는 경우 -> 만료 여부 판별
            if ktype != "lifetime" and db_expires_at:
                expires_at_dt = datetime.datetime.fromisoformat(db_expires_at)
                if now > expires_at_dt:
                    conn.close()
                    self.send_json_response(200, {
                        "status": "expired",
                        "message": "라이선스 기간이 만료되었습니다."
                    })
                    return

            conn.close()
            self.send_json_response(200, {
                "status": "success",
                "type": ktype,
                "expires_at": db_expires_at,
                "message": "라이선스 인증에 성공했습니다."
            })
            return

        # 2. 관리자 라이선스 키 생성 API
        elif parsed_path.path == "/api/admin/generate":
            ktype = data.get("type", "1d")
            count = int(data.get("count", 1))

            if ktype not in ["1d", "7d", "30d", "lifetime"]:
                self.send_json_response(400, {"status": "error", "message": "잘못된 라이선스 종류입니다."})
                return

            conn = get_db_connection()
            cursor = conn.cursor()
            generated_keys = []
            now_str = datetime.datetime.now().isoformat()

            for _ in range(count):
                new_key = generate_random_key()
                cursor.execute(
                    f"INSERT INTO licenses (key, type, created_at) VALUES ({Q}, {Q}, {Q})",
                    (new_key, ktype, now_str)
                )
                generated_keys.append(new_key)
            
            conn.commit()
            conn.close()

            self.send_json_response(200, {
                "status": "success",
                "message": f"{count}개의 {ktype} 라이선스 키가 생성되었습니다.",
                "keys": generated_keys
            })
            return

        # 3. 관리자 HWID 락 해제 API (영구제 전용)
        elif parsed_path.path == "/api/admin/reset":
            key = data.get("key", "").strip()

            if not key:
                self.send_json_response(400, {"status": "error", "message": "라이선스 키가 필요합니다."})
                return

            conn = get_db_connection()
            cursor = conn.cursor()
            cursor.execute(f"SELECT type FROM licenses WHERE key = {Q}", (key,))
            row = cursor.fetchone()

            if not row:
                conn.close()
                self.send_json_response(404, {"status": "error", "message": "존재하지 않는 키입니다."})
                return

            ktype = row[0]
            if ktype != "lifetime":
                conn.close()
                self.send_json_response(200, {
                    "status": "not_lifetime",
                    "message": "하드웨어 락 초기화는 영구제(lifetime) 라이선스 키에 대해서만 가능합니다."
                })
                return

            cursor.execute(f"UPDATE licenses SET registered_hwid = NULL, expires_at = NULL WHERE key = {Q}", (key,))
            conn.commit()
            conn.close()

            self.send_json_response(200, {
                "status": "success",
                "message": "영구제 라이선스의 하드웨어 락(HWID)이 성공적으로 초기화되었습니다."
            })
            return

        self.send_response(404)
        self.end_headers()

    def send_json_response(self, code, data):
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode("utf-8"))

    def get_admin_panel_html(self):
        return """<!DOCTYPE html>
<html lang="ko">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Premium License Manager Panel</title>
    <link href="https://fonts.googleapis.com/css2?family=Outfit:wght@300;400;600;800&family=Inter:wght@300;400;600&display=swap" rel="stylesheet">
    <style>
        :root {
            --bg-dark: #0b0d13;
            --bg-card: #151821;
            --primary: #6366f1;
            --primary-hover: #4f46e5;
            --accent-green: #10b981;
            --accent-red: #ef4444;
            --text-main: #f3f4f6;
            --text-muted: #9ca3af;
            --border: #262b3d;
        }

        * {
            box-sizing: border-box;
            margin: 0;
            padding: 0;
        }

        body {
            font-family: 'Inter', sans-serif;
            background-color: var(--bg-dark);
            color: var(--text-main);
            padding: 40px 20px;
        }

        .container {
            max-width: 1200px;
            margin: 0 auto;
        }

        header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 40px;
        }

        h1 {
            font-family: 'Outfit', sans-serif;
            font-size: 2.5rem;
            font-weight: 800;
            background: linear-gradient(135deg, #a5b4fc, #6366f1);
            -webkit-background-clip: text;
            -webkit-text-fill-color: transparent;
        }

        .badge-admin {
            background: rgba(99, 102, 241, 0.15);
            color: var(--primary);
            border: 1px solid var(--primary);
            padding: 6px 12px;
            border-radius: 20px;
            font-size: 0.85rem;
            font-weight: 600;
            text-transform: uppercase;
            letter-spacing: 1px;
        }

        .grid {
            display: grid;
            grid-template-columns: 350px 1fr;
            gap: 30px;
        }

        @media (max-width: 900px) {
            .grid {
                grid-template-columns: 1fr;
            }
        }

        .card {
            background-color: var(--bg-card);
            border: 1px solid var(--border);
            border-radius: 16px;
            padding: 30px;
            box-shadow: 0 10px 30px rgba(0, 0, 0, 0.3);
        }

        .card-title {
            font-family: 'Outfit', sans-serif;
            font-size: 1.25rem;
            font-weight: 600;
            margin-bottom: 20px;
            display: flex;
            align-items: center;
            gap: 10px;
            color: #a5b4fc;
        }

        .form-group {
            margin-bottom: 20px;
        }

        label {
            display: block;
            font-size: 0.85rem;
            color: var(--text-muted);
            margin-bottom: 8px;
            font-weight: 600;
        }

        select, input {
            width: 100%;
            padding: 12px 16px;
            background-color: var(--bg-dark);
            border: 1px solid var(--border);
            border-radius: 8px;
            color: var(--text-main);
            font-size: 0.95rem;
            outline: none;
            transition: border-color 0.2s;
        }

        select:focus, input:focus {
            border-color: var(--primary);
        }

        button {
            width: 100%;
            padding: 14px;
            background-color: var(--primary);
            border: none;
            border-radius: 8px;
            color: white;
            font-weight: 600;
            font-size: 0.95rem;
            cursor: pointer;
            transition: all 0.2s;
        }

        button:hover {
            background-color: var(--primary-hover);
            transform: translateY(-1px);
        }

        .table-container {
            overflow-x: auto;
        }

        table {
            width: 100%;
            border-collapse: collapse;
            text-align: left;
        }

        th {
            padding: 16px;
            border-bottom: 2px solid var(--border);
            color: var(--text-muted);
            font-weight: 600;
            font-size: 0.85rem;
            text-transform: uppercase;
            letter-spacing: 0.5px;
        }

        td {
            padding: 16px;
            border-bottom: 1px solid var(--border);
            font-size: 0.9rem;
            vertical-align: middle;
        }

        tr:hover td {
            background-color: rgba(255, 255, 255, 0.02);
        }

        .key-text {
            font-family: monospace;
            font-size: 0.95rem;
            color: #e0e7ff;
            background-color: rgba(99, 102, 241, 0.1);
            padding: 4px 8px;
            border-radius: 4px;
            border: 1px solid rgba(99, 102, 241, 0.2);
        }

        .hwid-text {
            font-family: monospace;
            font-size: 0.85rem;
            max-width: 120px;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
            display: inline-block;
            vertical-align: middle;
        }

        .badge-type {
            display: inline-block;
            padding: 4px 8px;
            border-radius: 6px;
            font-size: 0.75rem;
            font-weight: 600;
        }

        .type-1d { background-color: rgba(16, 185, 129, 0.15); color: var(--accent-green); }
        .type-7d { background-color: rgba(59, 130, 246, 0.15); color: #3b82f6; }
        .type-30d { background-color: rgba(245, 158, 11, 0.15); color: #f59e0b; }
        .type-lifetime { background-color: rgba(139, 92, 246, 0.15); color: #8b5cf6; border: 1px solid rgba(139, 92, 246, 0.3); }

        .btn-reset {
            background-color: transparent;
            border: 1px solid var(--accent-red);
            color: var(--accent-red);
            padding: 6px 12px;
            font-size: 0.75rem;
            border-radius: 6px;
            cursor: pointer;
            transition: all 0.2s;
            width: auto;
        }

        .btn-reset:hover {
            background-color: var(--accent-red);
            color: white;
            transform: none;
        }

        .btn-reset:disabled {
            border-color: #374151;
            color: #4b5563;
            cursor: not-allowed;
            background-color: transparent;
        }

        .status-active { color: var(--accent-green); font-weight: 600; }
        .status-unbound { color: var(--text-muted); }
        
        .notification {
            position: fixed;
            bottom: 20px;
            right: 20px;
            padding: 16px 24px;
            background-color: var(--primary);
            color: white;
            border-radius: 8px;
            box-shadow: 0 10px 25px rgba(0,0,0,0.5);
            transform: translateY(150%);
            transition: transform 0.3s cubic-bezier(0.175, 0.885, 0.32, 1.275);
            z-index: 1000;
            font-weight: 600;
        }

        .notification.show {
            transform: translateY(0);
        }
    </style>
</head>
<body>
    <div class="container">
        <header>
            <div>
                <h1>LICENSE GENERATOR & PANEL</h1>
                <p style="color: var(--text-muted); font-size: 0.9rem; margin-top: 5px;">실시간 하드웨어 락(HWID) 제어 및 라이선스 발급 시스템</p>
            </div>
            <span class="badge-admin">Admin Dashboard</span>
        </header>

        <div class="grid">
            <!-- Left Panel: Generate Keys -->
            <div class="card">
                <h2 class="card-title">라이선스 키 생성</h2>
                
                <div class="form-group">
                    <label for="key-type">라이선스 종류</label>
                    <select id="key-type">
                        <option value="1d">1일 이용권 (1 Day)</option>
                        <option value="7d">7일 이용권 (7 Days)</option>
                        <option value="30d">30일 이용권 (30 Days)</option>
                        <option value="lifetime">영구 라이선스 (Lifetime)</option>
                    </select>
                </div>

                <div class="form-group">
                    <label for="key-count">생성 수량</label>
                    <input type="number" id="key-count" min="1" max="100" value="1">
                </div>

                <button id="btn-generate" onclick="generateKeys()">키 생성하기</button>

                <div style="margin-top: 30px; border-top: 1px solid var(--border); padding-top: 20px;">
                    <p style="font-size: 0.8rem; color: var(--text-muted); line-height: 1.5;">
                        💡 <strong>하드웨어 락 정책:</strong><br>
                        모든 키는 최초 실행한 기기의 HWID와 자동으로 결합됩니다. 
                        <strong>영구제 라이선스(Lifetime)</strong>에 한해서만 아래 패널에서 하드웨어 락 초기화가 활성화됩니다.
                    </p>
                </div>
            </div>

            <!-- Right Panel: Key Table -->
            <div class="card" style="padding: 20px;">
                <h2 class="card-title" style="padding-left: 10px; padding-top: 10px;">라이선스 현황</h2>
                <div class="table-container">
                    <table>
                        <thead>
                            <tr>
                                <th>라이선스 키</th>
                                <th>타입</th>
                                <th>등록된 HWID</th>
                                <th>만료 날짜</th>
                                <th>하드웨어 락 해제</th>
                            </tr>
                        </thead>
                        <tbody id="keys-table-body">
                            <!-- 로드 시 동적 추가 -->
                        </tbody>
                    </table>
                </div>
            </div>
        </div>
    </div>

    <!-- Notification Toast -->
    <div id="toast" class="notification">알림 메시지</div>

    <script>
        function showToast(message) {
            const toast = document.getElementById("toast");
            toast.innerText = message;
            toast.classList.add("show");
            setTimeout(() => {
                toast.classList.remove("show");
            }, 3000);
        }

        async function fetchKeys() {
            try {
                const response = await fetch('/api/admin/keys');
                const data = await response.json();
                
                const tableBody = document.getElementById("keys-table-body");
                tableBody.innerHTML = "";

                if (data.keys.length === 0) {
                    tableBody.innerHTML = `<tr><td colspan="5" style="text-align: center; color: var(--text-muted);">발급된 라이선스가 없습니다.</td></tr>`;
                    return;
                }

                data.keys.forEach(item => {
                    const tr = document.createElement("tr");

                    // Key
                    const tdKey = document.createElement("td");
                    tdKey.innerHTML = `<span class="key-text">${item.key}</span>`;
                    tr.appendChild(tdKey);

                    // Type
                    const tdType = document.createElement("td");
                    let typeLabel = item.type;
                    if (item.type === '1d') typeLabel = '1일권';
                    if (item.type === '7d') typeLabel = '7일권';
                    if (item.type === '30d') typeLabel = '30일권';
                    if (item.type === 'lifetime') typeLabel = '영구제';
                    tdType.innerHTML = `<span class="badge-type type-${item.type}">${typeLabel}</span>`;
                    tr.appendChild(tdType);

                    // HWID
                    const tdHwid = document.createElement("td");
                    if (item.registered_hwid) {
                        tdHwid.innerHTML = `<span class="hwid-text" title="${item.registered_hwid}">${item.registered_hwid}</span> <span class="status-active">●</span>`;
                    } else {
                        tdHwid.innerHTML = `<span class="status-unbound">미등록 (Unbound)</span>`;
                    }
                    tr.appendChild(tdHwid);

                    // Expiration
                    const tdExpire = document.createElement("td");
                    if (item.type === 'lifetime') {
                        tdExpire.innerHTML = `<span style="color: #8b5cf6; font-weight: 600;">만료 없음</span>`;
                    } else if (item.expires_at) {
                        const date = new Date(item.expires_at);
                        tdExpire.innerText = date.toLocaleString();
                    } else {
                        tdExpire.innerHTML = `<span style="color: var(--text-muted);">등록 대기중</span>`;
                    }
                    tr.appendChild(tdExpire);

                    // Actions (Reset HWID)
                    const tdActions = document.createElement("td");
                    const isLifetime = item.type === 'lifetime';
                    const hasHwid = !!item.registered_hwid;

                    const btn = document.createElement("button");
                    btn.className = "btn-reset";
                    btn.innerText = "HWID 초기화";
                    
                    // 영구제 키이면서 HWID가 등록되어 있을 때만 초기화 가능
                    if (!isLifetime) {
                        btn.disabled = true;
                        btn.title = "영구제 라이선스만 초기화 가능합니다.";
                    } else if (!hasHwid) {
                        btn.disabled = true;
                        btn.title = "등록된 하드웨어가 없습니다.";
                    } else {
                        btn.onclick = () => resetHwid(item.key);
                    }

                    tdActions.appendChild(btn);
                    tr.appendChild(tdActions);

                    tableBody.appendChild(tr);
                });
            } catch (err) {
                console.error("데이터 로드 실패:", err);
            }
        }

        async function generateKeys() {
            const keyType = document.getElementById("key-type").value;
            const count = parseInt(document.getElementById("key-count").value) || 1;

            const btn = document.getElementById("btn-generate");
            btn.disabled = true;
            btn.innerText = "생성 중...";

            try {
                const response = await fetch('/api/admin/generate', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ type: keyType, count: count })
                });
                const data = await response.json();
                
                if (data.status === 'success') {
                    showToast(`${count}개의 라이선스 키가 생성되었습니다!`);
                    fetchKeys();
                } else {
                    alert("실패: " + data.message);
                }
            } catch (err) {
                alert("네트워크 오류 발생");
            } finally {
                btn.disabled = false;
                btn.innerText = "키 생성하기";
            }
        }

        async function resetHwid(key) {
            if (!confirm(`라이선스 [ ${key} ] 의 하드웨어 락을 초기화하시겠습니까?\\n사용자가 새로운 PC에서 재등록할 수 있게 됩니다.`)) {
                return;
            }

            try {
                const response = await fetch('/api/admin/reset', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ key: key })
                });
                const data = await response.json();
                
                if (data.status === 'success') {
                    showToast("하드웨어 락이 해제되었습니다.");
                    fetchKeys();
                } else {
                    alert("실패: " + data.message);
                }
            } catch (err) {
                alert("네트워크 오류 발생");
            }
        }

        // 초기 조회
        fetchKeys();
        // 5초마다 자동 갱신
        setInterval(fetchKeys, 5000);
    </script>
</body>
</html>
"""

if __name__ == "__main__":
    init_db()
    print("--------------------------------------------------")
    print(f" Licensing Mock Server is running on http://localhost:{PORT}")
    print(" Open this URL in your browser to access the Admin Panel.")
    print("--------------------------------------------------")
    
    server_address = ('', PORT)
    try:
        # Allow reusing the port to prevent "Address already in use" errors on restarts
        socketserver.TCPServer.allow_reuse_address = True
        httpd = socketserver.TCPServer(server_address, LicenseRequestHandler)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nStopping server.")
            httpd.server_close()
    except Exception as e:
        print(f"Error starting server: {e}")
