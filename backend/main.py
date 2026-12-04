import asyncio
import hashlib
import hmac
import ipaddress
import os
import re
import secrets
import socket
import subprocess
import time
import urllib.parse
import uuid

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel
import httpx
import yt_dlp

app = FastAPI(title="PureVoid Downloader API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)

BASE_DIR = os.path.dirname(__file__)
CACHE_DIR = "/tmp/purevoid_cache"
os.makedirs(CACHE_DIR, exist_ok=True)
COOKIES_FILE = os.path.join(BASE_DIR, "cookies.txt")
INSTAGRAM_COOKIES_FILE = os.path.join(BASE_DIR, "instagram_cookies.txt")
PROXY_SECRET_FILE = os.path.join(BASE_DIR, ".proxy_secret")
WARP_PROXY = "socks5://127.0.0.1:40000"
MAX_CACHE_BYTES = 500 * 1024 * 1024
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def load_or_create_proxy_secret() -> bytes:
    """Carrega ou cria chave HMAC persistente com permissão restrita para assinar URLs de proxy."""
    if os.path.exists(PROXY_SECRET_FILE):
        with open(PROXY_SECRET_FILE, "r", encoding="utf-8") as f:
            secret_hex = f.read().strip()
            if secret_hex:
                return bytes.fromhex(secret_hex)
    secret_bytes = secrets.token_bytes(32)
    fd = os.open(PROXY_SECRET_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(secret_bytes.hex())
    return secret_bytes


PROXY_SECRET = load_or_create_proxy_secret()


def sign_proxy_params(video_url: str, title: str) -> str:
    payload = f"{video_url}\n{title}".encode("utf-8")
    return hmac.new(PROXY_SECRET, payload, hashlib.sha256).hexdigest()


def verify_proxy_params(video_url: str, title: str, sig: str) -> bool:
    if not sig:
        return False
    expected = sign_proxy_params(video_url, title)
    return hmac.compare_digest(expected, sig)


def is_public_ip(ip_str: str) -> bool:
    ip_obj = ipaddress.ip_address(ip_str)
    return not (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_reserved
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
    )


def validate_public_http_url(raw_url: str) -> str:
    """Garante que a URL usa HTTP(S) público e bloqueia IPs privados/loopback/metadata."""
    parsed = urllib.parse.urlsplit(raw_url.strip())
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValueError("URL inválida. Use um link começando com http:// ou https://")

    hostname = parsed.hostname
    try:
        ip_obj = ipaddress.ip_address(hostname)
        if not is_public_ip(str(ip_obj)):
            raise ValueError("Destino de rede privado não permitido.")
        return raw_url.strip()
    except ValueError as err:
        if "Destino de rede privado" in str(err):
            raise

    try:
        addr_infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror as exc:
        raise ValueError(f"Domínio inacessível: {hostname}") from exc

    if not addr_infos:
        raise ValueError(f"Domínio sem endereço IP válido: {hostname}")

    for info in addr_infos:
        ip_candidate = info[4][0].split("%")[0]
        if not is_public_ip(ip_candidate):
            raise ValueError("Destino de rede privado não permitido.")

    return raw_url.strip()


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|\n\r\t]', "", name).strip()
    return cleaned[:100] if len(cleaned) > 100 else (cleaned or "purevoid_video")


def build_content_disposition(title: str) -> str:
    clean_title = sanitize_filename(title)
    ascii_title = clean_title.encode("ascii", "ignore").decode("ascii").strip() or "video"
    encoded_title = urllib.parse.quote(clean_title)
    return f'attachment; filename="{ascii_title}.mp4"; filename*=UTF-8\'\'{encoded_title}.mp4'


def has_instagram_session_cookie(path: str) -> bool:
    """Verifica se há cookie autenticado (sessionid) válido para o Instagram no formato Netscape."""
    if not os.path.exists(path):
        return False
    now = time.time()
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                cols = stripped.split("\t")
                if len(cols) < 7:
                    continue
                domain, _, _, _, expiry_str, name, value = cols[:7]
                if "instagram.com" not in domain.lower() or name.strip() != "sessionid" or not value.strip():
                    continue
                try:
                    expiry = int(expiry_str)
                except ValueError:
                    continue
                if expiry == 0 or expiry > now:
                    return True
    except Exception:
        return False
    return False


def resolve_instagram_cookie_file() -> str | None:
    if has_instagram_session_cookie(INSTAGRAM_COOKIES_FILE):
        return INSTAGRAM_COOKIES_FILE
    if has_instagram_session_cookie(COOKIES_FILE):
        return COOKIES_FILE
    return None


def cleanup_cache():
    """Remove arquivos expirados (30min), temporários órfãos (10min) e mantém o cache abaixo de 500MB."""
    try:
        if not os.path.exists(CACHE_DIR):
            return
        now = time.time()
        kept_files = []
        total_size = 0

        for fname in os.listdir(CACHE_DIR):
            fpath = os.path.join(CACHE_DIR, fname)
            if not os.path.isfile(fpath):
                continue
            try:
                stat = os.stat(fpath)
            except OSError:
                continue

            age = now - stat.st_mtime
            is_temp_orphan = fname.endswith((".part", ".ytdl", ".fixed.mp4")) or ".part-" in fname
            if age > 1800 or (is_temp_orphan and age > 600):
                try:
                    os.remove(fpath)
                except Exception:
                    pass
            else:
                kept_files.append((stat.st_mtime, stat.st_size, fpath))
                total_size += stat.st_size

        if total_size > MAX_CACHE_BYTES:
            kept_files.sort(key=lambda item: item[0])
            for _, fsize, fpath in kept_files:
                if total_size <= MAX_CACHE_BYTES:
                    break
                try:
                    os.remove(fpath)
                    total_size -= fsize
                except Exception:
                    pass
    except Exception:
        pass


def probe_stream_codec(file_path: str, stream_selector: str) -> str:
    output = subprocess.check_output([
        "ffprobe", "-v", "error",
        "-select_streams", stream_selector,
        "-show_entries", "stream=codec_name",
        "-of", "default=noprint_wrappers=1:nokey=1",
        file_path,
    ]).decode().strip()
    return output.splitlines()[0].strip().lower() if output else ""


def ensure_h264(file_path: str):
    """Garante vídeo H.264/HEVC + áudio AAC com faststart para compatibilidade total com Fotos do iOS."""
    try:
        vcodec = probe_stream_codec(file_path, "v:0")
        acodec = probe_stream_codec(file_path, "a:0")
        video_ok = not vcodec or vcodec in ("h264", "hevc")
        audio_ok = not acodec or acodec == "aac"

        if video_ok and audio_ok:
            return

        tmp_fixed = file_path + ".fixed.mp4"
        if video_ok and not audio_ok:
            cmd = [
                "ffmpeg", "-y", "-i", file_path,
                "-c:v", "copy", "-c:a", "aac", "-movflags", "+faststart",
                tmp_fixed,
            ]
        else:
            cmd = [
                "ffmpeg", "-y", "-i", file_path,
                "-threads", "2",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
                "-c:a", "aac", "-movflags", "+faststart",
                tmp_fixed,
            ]

        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if os.path.exists(tmp_fixed):
            os.replace(tmp_fixed, file_path)
    except Exception as e:
        print(f"ensure_h264 warning: {e}")


def select_progressive_mp4(info: dict) -> str | None:
    """Seleciona MP4 progressivo compatível (H.264+AAC ou MP4 HTTP completo de extrator)."""
    formats = info.get("formats") or []

    # 1. MP4 progressivo com codecs H.264 + AAC declarados
    h264_prog = [
        f for f in formats
        if f.get("vcodec") and ("avc" in f.get("vcodec", "").lower() or "h264" in f.get("vcodec", "").lower())
        and f.get("acodec") and ("mp4a" in f.get("acodec", "").lower() or "aac" in f.get("acodec", "").lower())
        and (f.get("ext") == "mp4" or "mp4" in (f.get("container") or "").lower())
        and (f.get("protocol") in (None, "https", "http"))
        and f.get("url")
    ]
    if h264_prog:
        return h264_prog[-1].get("url")

    # 2. MP4 progressivo direto onde codecs não vêm declarados (ex: formatos 1/2/3 do Instagram)
    unknown_prog = [
        f for f in formats
        if f.get("ext") == "mp4"
        and (f.get("protocol") in (None, "https", "http"))
        and "dash" not in str(f.get("format_id", "")).lower()
        and (not f.get("vcodec") or f.get("vcodec") == "unknown")
        and (not f.get("acodec") or f.get("acodec") == "unknown")
        and f.get("url")
    ]
    if unknown_prog:
        return unknown_prog[0].get("url")

    # 3. Extrator simples/genérico com URL MP4 direta no topo
    direct_url = info.get("url")
    if direct_url and info.get("ext") in ("mp4", "mov", "m4v") and info.get("protocol") in (None, "https", "http"):
        return direct_url

    return None


def pick_video_entry(info: dict) -> dict:
    """Em carrosséis/playlists, seleciona o primeiro item que contém stream de vídeo."""
    entries = [e for e in (info.get("entries") or []) if isinstance(e, dict)]
    if not entries:
        return info
    for entry in entries:
        if entry.get("formats") or entry.get("vcodec") not in (None, "none") or entry.get("ext") in ("mp4", "mov", "m4v"):
            return entry
    return entries[0]


def build_ydl_opts(use_warp: bool, cookie_file: str | None = None, extra_opts: dict | None = None) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "nocheckcertificate": True,
        "socket_timeout": 20,
        "retries": 2,
        "http_headers": {"User-Agent": BROWSER_UA},
    }
    if use_warp:
        opts["proxy"] = WARP_PROXY
    if cookie_file and os.path.exists(cookie_file):
        opts["cookiefile"] = cookie_file
    if extra_opts:
        opts.update(extra_opts)
    return opts


def extract_with_ytdlp(url: str, use_warp: bool, cookie_file: str | None) -> tuple[str | None, str | None, str, str]:
    """Extrai mídia com yt-dlp retornando (download_url, file_id, title, thumbnail)."""
    with yt_dlp.YoutubeDL(build_ydl_opts(use_warp, cookie_file)) as ydl:
        info = ydl.extract_info(url, download=False)
        if "entries" in info:
            info = pick_video_entry(info)

        title = info.get("title") or "purevoid_video"
        thumbnail = info.get("thumbnail") or ""
        progressive_url = select_progressive_mp4(info)
        if progressive_url:
            return progressive_url, None, title, thumbnail

        uid = str(uuid.uuid4())[:8]
        file_id = f"{uid}.mp4"
        out_path = os.path.join(CACHE_DIR, file_id)
        merge_opts = build_ydl_opts(use_warp, cookie_file, {
            "format": (
                "bestvideo[height<=1280][width<=1280][vcodec^=avc1]+bestaudio[acodec^=mp4a]/"
                "bestvideo[height<=1280][width<=1280][vcodec^=avc]+bestaudio[ext=m4a]/"
                "bestvideo[height<=1280][width<=1280]+bestaudio/"
                "best[height<=1280]/best"
            ),
            "merge_output_format": "mp4",
            "outtmpl": out_path,
        })
        with yt_dlp.YoutubeDL(merge_opts) as merge_ydl:
            merge_ydl.download([url])

        if not os.path.exists(out_path):
            raise Exception("Falha ao gerar o arquivo de vídeo mesclado.")

        ensure_h264(out_path)
        return None, file_id, title, thumbnail


class URLRequest(BaseModel):
    playstore_url: str


class VoidRequest(BaseModel):
    url: str


@app.get("/health")
@app.head("/")
async def healthcheck():
    return {"status": "ok"}


@app.post("/api/download")
async def extract_apk(request: URLRequest):
    url = request.playstore_url
    if not re.search(r"play\.google\.com/store/apps/details\?id=", url):
        raise HTTPException(status_code=400, detail="Formato de URL inválido.")
    package_name = url.split("id=")[1].split("&")[0]
    versions = [
        {
            "id": 1,
            "type": "XAPK / Universal",
            "arch": "Todas",
            "target": "Recomendado para a maioria dos Celulares e Tablets modernos.",
            "download_link": f"https://d.apkpure.com/b/XAPK/{package_name}?version=latest",
        }
    ]
    return {
        "status": "sucesso",
        "package": package_name,
        "message": "Opções extraídas com sucesso.",
        "versions": versions,
    }


@app.post("/api/void")
async def void_download(request: VoidRequest, req: Request, background_tasks: BackgroundTasks = BackgroundTasks()):
    background_tasks.add_task(cleanup_cache)
    raw_url = request.url.strip()
    try:
        url = await asyncio.to_thread(validate_public_http_url, raw_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    lower_url = url.lower()
    download_url = None
    title = "purevoid_video"
    thumbnail = ""
    file_id = None

    # 0. Link direto de arquivo de vídeo (.mp4 / .mov / .m4v)
    if re.search(r"\.(mp4|mov|m4v)(\?|$)", lower_url):
        download_url = url

    # 1. TikTok (TikWM primeiro, com fallback para yt-dlp)
    if not download_url and "tiktok.com" in lower_url:
        try:
            async with httpx.AsyncClient(headers={"User-Agent": BROWSER_UA}, timeout=15.0) as client:
                res = await client.get("https://www.tikwm.com/api/", params={"url": url})
                data = res.json()
                if data.get("code") == 0 and "data" in data:
                    title = data["data"].get("title", title)
                    thumbnail = data["data"].get("cover", "")
                    download_url = data["data"].get("play")
        except Exception:
            pass

    # 2. Extrator universal
    if not download_url and not file_id:
        is_youtube = any(dom in lower_url for dom in ("youtube.com", "youtu.be", "youtube-nocookie.com"))
        is_instagram = any(dom in lower_url for dom in ("instagram.com", "instagr.am"))
        is_ig_story = is_instagram and "/stories/" in lower_url
        ig_cookie_file = resolve_instagram_cookie_file() if is_instagram else None

        if is_ig_story:
            if not ig_cookie_file:
                raise HTTPException(
                    status_code=401,
                    detail=(
                        "Stories do Instagram exigem login. Envie os cookies da sua conta do Instagram "
                        "(instagram_cookies.txt) para ativar downloads de Stories."
                    ),
                )
            attempts = [(False, ig_cookie_file), (True, ig_cookie_file)]
        elif is_instagram:
            if ig_cookie_file:
                attempts = [(False, None), (False, ig_cookie_file), (True, ig_cookie_file)]
            else:
                attempts = [(False, None), (True, None)]
        elif is_youtube:
            yt_cookies = COOKIES_FILE if os.path.exists(COOKIES_FILE) else None
            attempts = [(True, yt_cookies), (True, None)] if yt_cookies else [(True, None)]
        else:
            attempts = [(False, None), (True, None)]

        last_error = None
        for use_warp, cookie_file in attempts:
            try:
                download_url, file_id, title, thumbnail = await asyncio.to_thread(
                    extract_with_ytdlp, url, use_warp, cookie_file
                )
                if download_url or file_id:
                    last_error = None
                    break
            except Exception as e:
                last_error = e

        if last_error is not None and not download_url and not file_id:
            error_str = str(last_error)
            lower_err = error_str.lower()
            print(f"[void_download error] url={url} err={error_str}")

            if "sign in to confirm" in lower_err:
                raise HTTPException(status_code=403, detail="O YouTube bloqueou a extração temporariamente.")
            if (
                "you need to log in" in lower_err
                or "login required" in lower_err
                or ("instagram:story" in lower_err and "unreachable" in lower_err)
            ):
                raise HTTPException(
                    status_code=401,
                    detail=(
                        "Este conteúdo exige login (Story ou perfil privado). "
                        "Configure os cookies do Instagram no servidor para baixar."
                    ),
                )
            if "login page" in lower_err or "rate-limit" in lower_err:
                raise HTTPException(
                    status_code=429,
                    detail="A plataforma limitou acessos anônimos temporariamente. Tente novamente em instantes.",
                )
            if "unsupported url" in lower_err:
                raise HTTPException(status_code=400, detail="Link não suportado ou sem vídeo disponível para download.")

            clean_err = re.sub(r"\s*See\s+https?://github\.com/yt-dlp/\S+.*", "", error_str, flags=re.I).strip()
            raise HTTPException(status_code=400, detail=f"Erro ao extrair mídia: {clean_err}")

    if not download_url and not file_id:
        raise HTTPException(status_code=400, detail="URL de download direto não encontrada.")

    clean_title = sanitize_filename(title)
    safe_title = urllib.parse.quote(clean_title)
    base_url = str(req.base_url).rstrip("/")
    if base_url.startswith("http://") and "localhost" not in base_url and "127.0.0.1" not in base_url:
        base_url = "https://" + base_url[7:]

    if file_id:
        final_link = f"{base_url}/api/file?file_id={urllib.parse.quote(file_id)}&title={safe_title}"
    else:
        sig = sign_proxy_params(download_url, clean_title)
        safe_url = urllib.parse.quote(download_url, safe="")
        final_link = f"{base_url}/api/proxy?video_url={safe_url}&title={safe_title}&sig={sig}"

    return {
        "status": "sucesso",
        "title": clean_title,
        "thumbnail": thumbnail,
        "download_link": final_link,
    }


@app.get("/api/proxy")
@app.head("/api/proxy")
async def proxy_video(video_url: str, request: Request, title: str = "video", sig: str = ""):
    clean_title = sanitize_filename(title)
    if not verify_proxy_params(video_url, clean_title, sig):
        raise HTTPException(status_code=403, detail="Assinatura de proxy inválida.")

    try:
        current_url = await asyncio.to_thread(validate_public_http_url, video_url)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    content_disposition = build_content_disposition(clean_title)
    proxy = WARP_PROXY if ("googlevideo.com" in current_url or "youtube" in current_url) else None
    client = httpx.AsyncClient(follow_redirects=False, proxy=proxy, timeout=60.0)
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "*/*",
    }
    if "range" in request.headers:
        headers["Range"] = request.headers["range"]

    upstream_method = "HEAD" if request.method == "HEAD" else "GET"
    resp = None
    try:
        for _ in range(6):
            upstream_req = client.build_request(upstream_method, current_url, headers=headers)
            resp = await client.send(upstream_req, stream=True)
            if resp.status_code in (301, 302, 303, 307, 308) and "location" in resp.headers:
                next_url = urllib.parse.urljoin(current_url, resp.headers["location"])
                await resp.aclose()
                resp = None
                current_url = await asyncio.to_thread(validate_public_http_url, next_url)
                continue
            break

        if resp is None:
            raise HTTPException(status_code=502, detail="Muitos redirecionamentos na origem do vídeo.")
        if resp.status_code >= 400:
            await resp.aclose()
            await client.aclose()
            raise HTTPException(status_code=502, detail="Mídia expirada ou indisponível na origem.")
    except HTTPException:
        await client.aclose()
        raise
    except ValueError as exc:
        if resp is not None:
            await resp.aclose()
        await client.aclose()
        raise HTTPException(status_code=403, detail=str(exc))
    except Exception as e:
        if resp is not None:
            await resp.aclose()
        await client.aclose()
        raise HTTPException(status_code=502, detail=f"Erro ao acessar vídeo upstream: {str(e)}")

    response_headers = {
        "Content-Disposition": content_disposition,
        "Content-Type": "video/mp4",
        "Accept-Ranges": "bytes",
    }
    for h in ("content-length", "content-range"):
        if h in resp.headers:
            response_headers[h.title()] = resp.headers[h]

    async def stream_generator():
        try:
            if upstream_method != "HEAD":
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    return StreamingResponse(
        stream_generator(),
        status_code=resp.status_code,
        media_type="video/mp4",
        headers=response_headers,
    )


@app.get("/api/file")
@app.head("/api/file")
async def serve_file(file_id: str, title: str = "video", background_tasks: BackgroundTasks = BackgroundTasks()):
    # Limpa arquivos expirados em background sem apagar o arquivo atual
    background_tasks.add_task(cleanup_cache)

    safe_id = os.path.basename(file_id)
    file_path = os.path.join(CACHE_DIR, safe_id)
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="Arquivo expirado ou não encontrado.")

    content_disposition = build_content_disposition(title)
    return FileResponse(
        file_path,
        media_type="video/mp4",
        headers={
            "Content-Disposition": content_disposition,
            "Content-Type": "video/mp4",
            "Accept-Ranges": "bytes",
        },
    )
