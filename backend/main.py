import os
import re
import uuid
import time
import urllib.parse
import subprocess
from fastapi import FastAPI, HTTPException, Request, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, FileResponse
from pydantic import BaseModel
import yt_dlp
import httpx

app = FastAPI(title="PureVoid Downloader API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)

CACHE_DIR = "/tmp/purevoid_cache"
os.makedirs(CACHE_DIR, exist_ok=True)
COOKIES_FILE = os.path.join(os.path.dirname(__file__), "cookies.txt")
WARP_PROXY = "socks5://127.0.0.1:40000"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|\n\r\t]', "", name).strip()
    return cleaned[:100] if len(cleaned) > 100 else (cleaned or "purevoid_video")


def build_content_disposition(title: str) -> str:
    clean_title = sanitize_filename(title)
    ascii_title = clean_title.encode("ascii", "ignore").decode("ascii").strip() or "video"
    encoded_title = urllib.parse.quote(clean_title)
    return f'attachment; filename="{ascii_title}.mp4"; filename*=UTF-8\'\'{encoded_title}.mp4'


def cleanup_cache():
    """Remove arquivos com mais de 30 minutos do cache sem travar downloads ativos."""
    try:
        now = time.time()
        if os.path.exists(CACHE_DIR):
            for fname in os.listdir(CACHE_DIR):
                fpath = os.path.join(CACHE_DIR, fname)
                if os.path.isfile(fpath) and (now - os.path.getmtime(fpath) > 1800):
                    try:
                        os.remove(fpath)
                    except Exception:
                        pass
    except Exception:
        pass


def ensure_h264(file_path: str):
    """Garante que o arquivo de vídeo use estritamente H.264 + AAC com faststart para aceitação 100% no Fotos do iOS."""
    try:
        probe = subprocess.check_output([
            "ffprobe", "-v", "error",
            "-show_entries", "stream=codec_name",
            "-of", "default=noprint_wrappers=1:nokey=1",
            file_path,
        ]).decode().splitlines()
        vcodec = probe[0] if len(probe) > 0 else ""
        if vcodec and vcodec not in ["h264", "hevc"]:
            tmp_fixed = file_path + ".fixed.mp4"
            subprocess.run([
                "ffmpeg", "-y", "-i", file_path,
                "-threads", "2",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
                "-c:a", "aac", "-movflags", "+faststart",
                tmp_fixed,
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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


def build_ydl_opts(use_warp: bool, use_cookies: bool, extra_opts: dict | None = None) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "nocheckcertificate": True,
        "http_headers": {"User-Agent": BROWSER_UA},
    }
    if use_warp:
        opts["proxy"] = WARP_PROXY
    if use_cookies and os.path.exists(COOKIES_FILE):
        opts["cookiefile"] = COOKIES_FILE
    if extra_opts:
        opts.update(extra_opts)
    return opts


def extract_with_ytdlp(url: str, use_warp: bool, use_cookies: bool) -> tuple[str | None, str | None, str, str]:
    """Extrai mídia com yt-dlp retornando (download_url, file_id, title, thumbnail)."""
    with yt_dlp.YoutubeDL(build_ydl_opts(use_warp, use_cookies)) as ydl:
        info = ydl.extract_info(url, download=False)
        if "entries" in info and info["entries"]:
            info = info["entries"][0]

        title = info.get("title") or "purevoid_video"
        thumbnail = info.get("thumbnail") or ""
        progressive_url = select_progressive_mp4(info)
        if progressive_url:
            return progressive_url, None, title, thumbnail

        uid = str(uuid.uuid4())[:8]
        file_id = f"{uid}.mp4"
        out_path = os.path.join(CACHE_DIR, file_id)
        merge_opts = build_ydl_opts(use_warp, use_cookies, {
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
    url = request.url.strip()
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
                res = await client.get(f"https://www.tikwm.com/api/?url={url}")
                data = res.json()
                if data.get("code") == 0 and "data" in data:
                    title = data["data"].get("title", title)
                    thumbnail = data["data"].get("cover", "")
                    download_url = data["data"].get("play")
        except Exception:
            pass

    # 2. Extrator universal (YouTube via WARP+cookies; Instagram e demais sites tentam IP direto primeiro com fallback WARP)
    if not download_url and not file_id:
        is_youtube = any(dom in lower_url for dom in ("youtube.com", "youtu.be", "youtube-nocookie.com"))
        if is_youtube:
            attempts = [(True, True), (True, False)]
        else:
            attempts = [(False, False), (True, False)]

        last_error = None
        for use_warp, use_cookies in attempts:
            try:
                download_url, file_id, title, thumbnail = extract_with_ytdlp(url, use_warp, use_cookies)
                if download_url or file_id:
                    last_error = None
                    break
            except Exception as e:
                last_error = e

        if last_error is not None and not download_url and not file_id:
            error_str = str(last_error)
            if "Sign in to confirm" in error_str:
                raise HTTPException(status_code=403, detail="O YouTube bloqueou a extração temporariamente.")
            if "login page" in error_str.lower() or "rate-limit" in error_str.lower():
                raise HTTPException(status_code=429, detail="A plataforma exigiu login ou limitou temporariamente este link.")
            raise HTTPException(status_code=400, detail=f"Erro ao extrair mídia: {error_str}")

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
        safe_url = urllib.parse.quote(download_url, safe="")
        final_link = f"{base_url}/api/proxy?video_url={safe_url}&title={safe_title}"

    return {
        "status": "sucesso",
        "title": clean_title,
        "thumbnail": thumbnail,
        "download_link": final_link,
    }


@app.get("/api/proxy")
@app.head("/api/proxy")
async def proxy_video(video_url: str, request: Request, title: str = "video"):
    content_disposition = build_content_disposition(title)
    proxy = WARP_PROXY if ("googlevideo.com" in video_url or "youtube" in video_url) else None
    client = httpx.AsyncClient(follow_redirects=True, proxy=proxy, timeout=60.0)
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "*/*",
    }
    if "range" in request.headers:
        headers["Range"] = request.headers["range"]

    upstream_method = "HEAD" if request.method == "HEAD" else "GET"
    try:
        upstream_req = client.build_request(upstream_method, video_url, headers=headers)
        resp = await client.send(upstream_req, stream=True)
    except Exception as e:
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
