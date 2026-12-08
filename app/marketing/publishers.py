import hashlib, json, os, time
from pathlib import Path
import httpx

GRAPH = "https://graph.facebook.com/v21.0"
TIMEOUT = httpx.Timeout(120.0, connect=15.0)

def _env(name: str) -> str:
    val = os.getenv(name, "").strip()
    if not val:
        raise RuntimeError(f"Не задана переменная окружения {name}")
    return val

def publish_vk(title, text, media_url=None, media_path=None):
    token, gid = _env("VK_TOKEN"), _env("VK_GROUP_ID")
    data = {"owner_id": f"-{gid}", "from_group": "1", "message": text,
            "access_token": token, "v": "5.199"}
    if os.getenv("VK_ATTACHMENTS"):
        data["attachments"] = os.getenv("VK_ATTACHMENTS")
    j = httpx.post("https://api.vk.com/method/wall.post", data=data, timeout=TIMEOUT).json()
    if "error" in j:
        raise RuntimeError(f"VK: {j['error'].get('error_msg')}")
    pid = j["response"]["post_id"]
    return {"external_id": str(pid), "url": f"https://vk.com/wall-{gid}_{pid}"}

def publish_ok(title, text, media_url=None, media_path=None):
    token = _env("OK_ACCESS_TOKEN")
    app_key, secret, gid = _env("OK_APPLICATION_KEY"), _env("OK_APPLICATION_SECRET"), _env("OK_GROUP_ID")
    attachment = json.dumps({"media": [{"type": "text", "text": text}]}, ensure_ascii=False)
    params = {"method": "mediatopic.post", "gid": gid, "type": "GROUP_THEME",
              "attachment": attachment, "application_key": app_key, "format": "json"}
    session_secret = hashlib.md5((token + secret).encode()).hexdigest()
    base = "".join(f"{k}={params[k]}" for k in sorted(params))
    params["sig"] = hashlib.md5((base + session_secret).encode()).hexdigest()
    params["access_token"] = token
    j = httpx.post("https://api.ok.ru/fb.do", params=params, timeout=TIMEOUT).json()
    if isinstance(j, dict) and "error_code" in j:
        raise RuntimeError(f"OK: {j.get('error_msg')}")
    pid = str(j).strip('"')
    return {"external_id": pid, "url": f"https://ok.ru/group/{gid}/topic/{pid}"}

def publish_facebook(title, text, media_url=None, media_path=None):
    page, token = _env("FB_PAGE_ID"), _env("FB_PAGE_TOKEN")
    j = httpx.post(f"{GRAPH}/{page}/feed",
                   data={"message": text, "access_token": token}, timeout=TIMEOUT).json()
    if "error" in j:
        raise RuntimeError(f"Facebook: {j['error'].get('message')}")
    return {"external_id": j["id"], "url": f"https://www.facebook.com/{j['id']}"}

def publish_instagram(title, text, media_url=None, media_path=None):
    ig, token = _env("IG_USER_ID"), _env("IG_ACCESS_TOKEN")
    if not media_url:
        raise RuntimeError("Instagram Reels: нужен публичный HTTPS video_url (mp4, 9:16)")
    j = httpx.post(f"{GRAPH}/{ig}/media",
                   data={"media_type": "REELS", "video_url": media_url, "caption": text,
                         "share_to_feed": "true", "access_token": token}, timeout=TIMEOUT).json()
    if "id" not in j:
        raise RuntimeError(f"Instagram container: {j}")
    cid = j["id"]
    for _ in range(60):
        time.sleep(5)
        st = httpx.get(f"{GRAPH}/{cid}", params={"fields": "status_code",
                       "access_token": token}, timeout=TIMEOUT).json()
        if st.get("status_code") == "FINISHED": break
        if st.get("status_code") == "ERROR": raise RuntimeError(f"Instagram: {st}")
    else:
        raise RuntimeError("Instagram: таймаут обработки видео")
    j2 = httpx.post(f"{GRAPH}/{ig}/media_publish",
                    data={"creation_id": cid, "access_token": token}, timeout=TIMEOUT).json()
    if "id" not in j2:
        raise RuntimeError(f"Instagram publish: {j2}")
    mid = j2["id"]
    meta = httpx.get(f"{GRAPH}/{mid}", params={"fields": "permalink",
                     "access_token": token}, timeout=TIMEOUT).json()
    return {"external_id": mid, "url": meta.get("permalink", "")}

def publish_reddit(title, text, media_url=None, media_path=None):
    cid, sec = _env("REDDIT_CLIENT_ID"), _env("REDDIT_CLIENT_SECRET")
    user, pwd, sr = _env("REDDIT_USERNAME"), _env("REDDIT_PASSWORD"), _env("REDDIT_SUBREDDIT")
    ua = f"wincut-portal:v1.0 (by /u/{user})"
    r = httpx.post("https://www.reddit.com/api/v1/access_token", auth=(cid, sec),
                   data={"grant_type": "password", "username": user, "password": pwd},
                   headers={"User-Agent": ua}, timeout=TIMEOUT)
    token = r.json()["access_token"]
    j = httpx.post("https://oauth.reddit.com/api/submit",
                   headers={"Authorization": f"bearer {token}", "User-Agent": ua},
                   data={"kind": "self", "sr": sr, "title": title or text[:100],
                         "text": text, "api_type": "json"}, timeout=TIMEOUT).json()
    errors = j.get("json", {}).get("errors") or []
    if errors:
        raise RuntimeError(f"Reddit: {errors}")
    url = j["json"]["data"]["url"]
    return {"external_id": url, "url": url}

def publish_x(title, text, media_url=None, media_path=None):
    from authlib.integrations.httpx_client import OAuth1Auth
    auth = OAuth1Auth(client_key=_env("X_API_KEY"), client_secret=_env("X_API_SECRET"),
                      token=_env("X_ACCESS_TOKEN"), token_secret=_env("X_ACCESS_SECRET"))
    r = httpx.post("https://api.x.com/2/tweets", json={"text": text[:280]}, auth=auth, timeout=TIMEOUT)
    j = r.json()
    if r.status_code >= 400 or "data" not in j:
        raise RuntimeError(f"X: {j}")
    tid = j["data"]["id"]
    return {"external_id": tid, "url": f"https://x.com/i/web/status/{tid}"}

def publish_tiktok(title, text, media_url=None, media_path=None):
    token = _env("TIKTOK_ACCESS_TOKEN")
    if not media_path or not Path(media_path).exists():
        raise RuntimeError("TikTok: нужен видеофайл (mp4)")
    size = Path(media_path).stat().st_size
    chunk = 10 * 1024 ** 2
    total_chunks = max(1, size // chunk)
    privacy = ("PUBLIC_TO_EVERYONE"
               if os.getenv("TIKTOK_AUDITED", "false").lower() == "true" else "SELF_ONLY")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"}
    init = httpx.post("https://open-api.tiktok.com/v2/post/publish/video/init/", headers=headers,
                      json={"post_info": {"title": text[:2200], "privacy_level": privacy,
                                          "disable_comment": False, "disable_duet": False,
                                          "disable_stitch": False},
                            "source_info": {"source": "FILE_UPLOAD", "video_size": size,
                                            "chunk_size": chunk, "total_chunk_count": total_chunks}},
                      timeout=TIMEOUT).json()
    if init.get("error", {}).get("code") not in (None, "ok"):
        raise RuntimeError(f"TikTok init: {init}")
    upload_url, publish_id = init["data"]["upload_url"], init["data"]["publish_id"]
    with open(media_path, "rb") as f:
        for i in range(total_chunks):
            start = i * chunk
            end = size - 1 if i == total_chunks - 1 else start + chunk - 1
            data = f.read(end - start + 1)
            r = httpx.put(upload_url, content=data, timeout=TIMEOUT, headers={
                "Content-Range": f"bytes {start}-{end}/{size}",
                "Content-Type": "video/mp4", "Content-Length": str(len(data))})
            if r.status_code not in (200, 201, 206):
                raise RuntimeError(f"TikTok upload: {r.status_code} {r.text[:200]}")
    return {"external_id": publish_id, "url": ""}

PUBLISHERS = {"vk": publish_vk, "ok": publish_ok, "facebook": publish_facebook,
              "instagram": publish_instagram, "reddit": publish_reddit,
              "x": publish_x, "tiktok": publish_tiktok}

def publish(network: str, title: str, text: str, media_url=None, media_path=None) -> dict:
    fn = PUBLISHERS.get(network)
    if not fn:
        raise RuntimeError(f"Неизвестная сеть: {network}")
    return fn(title, text, media_url, media_path)
