import os
import re
import time
import hmac
import hashlib
import secrets
import sqlite3
import requests
from bs4 import BeautifulSoup
from flask import Flask, request, jsonify, redirect, send_from_directory
from flask_cors import CORS

app = Flask(__name__, static_folder="static", static_url_path="")
CORS(app)

# ==============================================================================
# CẤU HÌNH BẢO MẬT & BIẾN MÔI TRƯỜNG (Đặt trên Render hoặc file .env)
# ==============================================================================
SECRET_KEY = os.environ.get("SECRET_KEY", "thay-doi-chuoi-bi-mat-nay-bang-ma-ngau-nhien-dai")
TIKTOK_CLIENT_KEY = os.environ.get("TIKTOK_CLIENT_KEY", "")
TIKTOK_CLIENT_SECRET = os.environ.get("TIKTOK_CLIENT_SECRET", "")

# Danh sách TikTok Username được cấp quyền QTV / CTV tự động
QTV_USERS = {"tlongmmo", "admin_tlong"}
CTV_USERS = {"minhcraft_ctv", "mod_bedrock"}

# Ngưỡng thời gian tối thiểu (giây) cho từng bước nhiệm vụ TikTok
STEP_THRESHOLDS = {
    "follow": 17,
    "like": 16,
    "comment": 10,
}

DB_PATH = os.environ.get("DB_PATH", "database.db")

# Bộ nhớ đệm (Cache) 60 phút cho danh sách MCPE Android/iOS
MCPE_CACHE = {
    "updated_at": 0,
    "android": [],
    "ios": [],
}


# ==============================================================================
# KHỞI TẠO SQLITE DATABASE
# ==============================================================================
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS gates (
                gate_id TEXT PRIMARY KEY,
                pack_id TEXT NOT NULL,
                tiktok_user TEXT NOT NULL,
                comment_code TEXT NOT NULL,
                follow_opened_at REAL DEFAULT 0,
                follow_verified INTEGER DEFAULT 0,
                like_opened_at REAL DEFAULT 0,
                like_verified INTEGER DEFAULT 0,
                comment_opened_at REAL DEFAULT 0,
                comment_verified INTEGER DEFAULT 0,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS pack_links (
                pack_id TEXT PRIMARY KEY,
                download_url TEXT NOT NULL
            );
            """
        )
        # Dữ liệu mẫu link GitHub Releases khớp với ID trong index.html
        seed_links = [
            ("pack-newb-x-legacy", "https://github.com/tlong-bedrock/releases/releases/download/v2.4/Newb-X-Legacy-1.26.mcpack"),
            ("pack-better-on-bedrock", "https://github.com/tlong-bedrock/releases/releases/download/v1.4/BetterOnBedrock-1.26.mcaddon"),
            ("pack-actions-stuff", "https://github.com/tlong-bedrock/releases/releases/download/v1.13/ActionsAndStuff-1.13.mcpack"),
            ("pack-rlcraft-bedrock", "https://github.com/tlong-bedrock/releases/releases/download/v1.2/RLCraft-Bedrock.mcworld"),
            ("pack-worldedit-script", "https://github.com/tlong-bedrock/releases/releases/download/v0.9/WorldEdit-Bedrock.mcaddon"),
        ]
        conn.executemany(
            "INSERT OR IGNORE INTO pack_links (pack_id, download_url) VALUES (?, ?)",
            seed_links,
        )


init_db()


# ==============================================================================
# BỘ TỰ ĐỘNG QUÉT PHIÊN BẢN MỚI TỪ MC-MOD.NET (ANDROID MBL2 & IOS IPA)
# ==============================================================================
def scrape_mcmod_page(url: str, platform: str):
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"
    }
    resp = requests.get(url, headers=headers, timeout=15)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    results = []
    seen = set()

    for tag in soup.find_all(["h2", "h3", "h4", "p", "strong"]):
        text = tag.get_text(" ", strip=True)
        match = re.search(
            r"For\s+(?:MCPE|Minecraft\s+PE[^0-9]*)\s*([0-9]+\.[0-9]+(?:\.[0-9]+)+(?:\s*,\s*[0-9.]+)?(?:\s*\(MBL2\))?)",
            text,
            re.IGNORECASE,
        )
        if not match:
            continue

        ver_label = match.group(1).strip()
        if ver_label in seen:
            continue
        seen.add(ver_label)

        variants = []
        cursor = tag.parent.find_next_sibling() if tag.name == "strong" and tag.parent else tag.find_next_sibling()
        steps = 0

        while cursor and steps < 20:
            c_text = cursor.get_text(" ", strip=True)
            if re.match(r"^For\s+(?:MCPE|Minecraft\s+PE)", c_text, re.IGNORECASE):
                break

            anchors = [
                a for a in cursor.find_all("a", href=True)
                if re.search(r"Server\s*\d+|Download", a.get_text(" ", strip=True), re.IGNORECASE)
            ]
            if anchors:
                clean_title = c_text.split(":")[0].strip() or f"MCPE {ver_label}"
                variants.append(
                    {
                        "label": clean_title,
                        "servers": [
                            {"name": f"Tải xuống từ Máy chủ {idx + 1}", "url": a["href"]}
                            for idx, a in enumerate(anchors)
                        ],
                    }
                )
            cursor = cursor.find_next_sibling()
            steps += 1

        if variants:
            results.append(
                {
                    "version": ver_label,
                    "defaultOpen": False,
                    "sourcePage": url,
                    "variants": variants,
                }
            )

    # Đảo ngược để phiên bản mới nhất nằm trên cùng
    results.reverse()
    return results


@app.get("/api/mcpe-clients")
def api_mcpe_clients():
    force = request.args.get("refresh") == "1"
    now = time.time()
    if force or (now - MCPE_CACHE["updated_at"] > 3600) or not MCPE_CACHE["android"]:
        try:
            MCPE_CACHE["android"] = scrape_mcmod_page("https://www.mc-mod.net/mcpe-patched/", "android")
            MCPE_CACHE["ios"] = scrape_mcmod_page("https://www.mc-mod.net/mcpe-ios/", "ios")
            MCPE_CACHE["updated_at"] = now
        except Exception as exc:
            return jsonify({"error": str(exc), **MCPE_CACHE}), 200

    return jsonify(MCPE_CACHE)


# ==============================================================================
# XÁC THỰC TIKTOK OAUTH 2.0 PKCE
# ==============================================================================
@app.post("/api/auth/tiktok/callback")
def tiktok_oauth_callback():
    data = request.get_json(silent=True) or {}
    code = data.get("code", "")
    code_verifier = data.get("code_verifier", "")
    redirect_uri = data.get("redirect_uri", "")

    if not code or not TIKTOK_CLIENT_KEY or not TIKTOK_CLIENT_SECRET:
        return jsonify({"error": "Thiếu cấu hình TIKTOK_CLIENT_KEY / SECRET trên server"}), 400

    token_resp = requests.post(
        "https://open.tiktokapis.com/v2/oauth/token/",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "client_key": TIKTOK_CLIENT_KEY,
            "client_secret": TIKTOK_CLIENT_SECRET,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        },
        timeout=15,
    )
    token_json = token_resp.json()
    access_token = token_json.get("access_token")
    if not access_token:
        return jsonify({"error": "Không đổi được access_token từ TikTok", "detail": token_json}), 400

    user_resp = requests.get(
        "https://open.tiktokapis.com/v2/user/info/?fields=open_id,display_name,username",
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=15,
    )
    user_data = (user_resp.json().get("data") or {}).get("user") or {}
    username = (user_data.get("username") or user_data.get("open_id") or "tiktok_user").lower()

    role = "qtv" if username in QTV_USERS else ("ctv" if username in CTV_USERS else "user")

    return jsonify(
        {
            "user": {
                "id": user_data.get("open_id"),
                "username": username,
                "displayName": "@" + username,
                "role": role,
            }
        }
    )


# ==============================================================================
# LUỒNG NHIỆM VỤ TIKTOK 3 BƯỚC & SIGNED URL 300 GIÂY
# ==============================================================================
def sign_download_token(pack_id: str, expires: int) -> str:
    payload = f"{pack_id}:{expires}".encode("utf-8")
    return hmac.new(SECRET_KEY.encode("utf-8"), payload, hashlib.sha256).hexdigest()[:32]


@app.post("/api/gate/start")
def gate_start():
    data = request.get_json(silent=True) or {}
    pack_id = data.get("pack_id", "")
    tiktok_user = data.get("tiktok_user", "guest")
    gate_id = "gate_" + secrets.token_hex(8)
    comment_code = f"TL-{secrets.randbelow(9000) + 1000}"

    with get_db() as conn:
        conn.execute(
            "INSERT INTO gates (gate_id, pack_id, tiktok_user, comment_code, created_at) VALUES (?, ?, ?, ?, ?)",
            (gate_id, pack_id, tiktok_user, comment_code, time.time()),
        )

    return jsonify(
        {
            "gate_id": gate_id,
            "pack_id": pack_id,
            "comment_code": comment_code,
            "steps": {
                "follow": {"opened": False, "verified": False, "elapsed": 0},
                "like": {"opened": False, "verified": False, "elapsed": 0},
                "comment": {"opened": False, "verified": False, "elapsed": 0},
            },
        }
    )


@app.post("/api/gate/step/open")
def gate_step_open():
    data = request.get_json(silent=True) or {}
    gate_id = data.get("gate_id")
    step = data.get("step")
    if step not in STEP_THRESHOLDS:
        return jsonify({"error": "Bước không hợp lệ"}), 400

    with get_db() as conn:
        conn.execute(f"UPDATE gates SET {step}_opened_at = ? WHERE gate_id = ?", (time.time(), gate_id))
    return jsonify({"ok": True})


@app.post("/api/gate/step/verify")
def gate_step_verify():
    data = request.get_json(silent=True) or {}
    gate_id = data.get("gate_id")
    step = data.get("step")
    if step not in STEP_THRESHOLDS:
        return jsonify({"error": "Bước không hợp lệ"}), 400

    with get_db() as conn:
        row = conn.execute("SELECT * FROM gates WHERE gate_id = ?", (gate_id,)).fetchone()
        if not row:
            return jsonify({"error": "Không tìm thấy phiên nhiệm vụ"}), 404

        opened_at = row[f"{step}_opened_at"]
        if not opened_at:
            return jsonify({"error": "Bạn chưa mở liên kết TikTok cho bước này"}), 400

        elapsed = int(time.time() - opened_at)
        required = STEP_THRESHOLDS[step]
        if elapsed < required:
            return jsonify({"error": f"Chưa đủ thời gian ({elapsed}s / {required}s)"}), 400

        conn.execute(f"UPDATE gates SET {step}_verified = 1 WHERE gate_id = ?", (gate_id,))
    return jsonify({"ok": True, "elapsed": elapsed})


@app.post("/api/gate/unlock")
def gate_unlock():
    data = request.get_json(silent=True) or {}
    gate_id = data.get("gate_id")

    with get_db() as conn:
        row = conn.execute("SELECT * FROM gates WHERE gate_id = ?", (gate_id,)).fetchone()
        if not row:
            return jsonify({"error": "Phiên không tồn tại"}), 404
        if not (row["follow_verified"] and row["like_verified"] and row["comment_verified"]):
            return jsonify({"error": "Chưa hoàn tất đủ 3 bước TikTok"}), 403

        expires = int(time.time()) + 300  # Hết hạn sau 300 giây (5 phút)
        sig = sign_download_token(row["pack_id"], expires)
        signed_url = f"/download/{row['pack_id']}?expires={expires}&sig={sig}"
        return jsonify({"signed_url": signed_url, "expires_at": expires})


@app.get("/download/<pack_id>")
def download_signed_file(pack_id: str):
    try:
        expires = int(request.args.get("expires", "0"))
    except ValueError:
        return "Tham số expires không hợp lệ", 400

    sig = request.args.get("sig", "")
    if int(time.time()) > expires:
        return "Liên kết tải đã hết hạn sau 5 phút. Vui lòng quay lại trang để lấy link mới.", 410

    expected_sig = sign_download_token(pack_id, expires)
    if not hmac.compare_digest(sig, expected_sig):
        return "Chữ ký bảo mật không hợp lệ.", 403

    with get_db() as conn:
        row = conn.execute("SELECT download_url FROM pack_links WHERE pack_id = ?", (pack_id,)).fetchone()
        if not row:
            return "Không tìm thấy gói tài nguyên.", 404
        return redirect(row["download_url"], code=302)


@app.get("/")
@app.get("/taigame")
def serve_frontend():
    return send_from_directory("static", "index.html")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
