"""
Единая точка входа для Render: Mini App (FastAPI + статика) и Telegram-бот.

Запуск:
    uvicorn server:app --host 0.0.0.0 --port $PORT
"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse

from miniapp.api.main import app
from miniapp.api.websocket import periodic_tournament_update
import main as bot_module
from main import build_app, init_db, post_init

FRONTEND_DIR = Path(__file__).parent / "miniapp" / "frontend" / "dist"


@asynccontextmanager
async def lifespan(_app):
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s | %(message)s",
    )
    # httpx пишет в лог URL запросов к Telegram, а в нём — токен бота. Не логируем.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    init_db()

    bot = build_app()
    bot_module.APP = bot  # API Mini App (вкладка «Крипта») шлёт через него уведомления
    await bot.initialize()
    # то, что run_polling делает сам: кнопка Mini App + проверка неоплаченных крипто-счетов
    try:
        await post_init(bot)
    except Exception as e:
        logging.warning("post_init failed: %s", e)
    await bot.start()
    if bot.updater is None:
        raise RuntimeError("Telegram updater is not available")
    await bot.updater.start_polling()
    logging.info("Telegram bot polling started")

    update_task = asyncio.create_task(periodic_tournament_update())
    try:
        yield
    finally:
        update_task.cancel()
        try:
            await update_task
        except asyncio.CancelledError:
            pass
        await bot.updater.stop()
        await bot.stop()
        await bot.shutdown()
        logging.info("Telegram bot stopped")


app.router.lifespan_context = lifespan
# сжатие ответов: Mini App грузится ~в 3 раза меньше
app.add_middleware(GZipMiddleware, minimum_size=1000)


# index.html никогда не кешируем — иначе Telegram показывает старую версию Mini App
# (особенно через нижнюю кнопку «Mini App»). Файлы в assets/ с хешем в имени — навсегда.
NO_CACHE = {"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache", "Expires": "0"}
IMMUTABLE = {"Cache-Control": "public, max-age=31536000, immutable"}


def _index_response():
    index = FRONTEND_DIR / "index.html"
    if index.is_file():
        return FileResponse(index, headers=NO_CACHE)
    return {"status": "ok", "message": "Mini App frontend is not built"}


@app.get("/")
async def spa_index():
    return _index_response()


SUPPORT_REDIRECT_HTML = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Поддержка</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>html,body{margin:0;height:100%;background:#0d0d0f;color:#e8c96a;
font:600 16px -apple-system,system-ui,sans-serif;display:flex;align-items:center;justify-content:center}</style>
</head><body><div>Открываем чат поддержки…</div>
<script>
(function () {
  var tg = window.Telegram && Telegram.WebApp;
  var wid = new URLSearchParams(location.search).get("wid") || "0";
  var done = false;
  function go(link) {
    if (done) return; done = true;
    try { tg.openTelegramLink(link); } catch (e) { location.href = link; }
    setTimeout(function () { try { tg.close(); } catch (e) {} }, 400);
  }
  try { tg.ready(); } catch (e) {}
  fetch("/api/wd/" + encodeURIComponent(wid) + "/support", {
    method: "POST", headers: { "X-Telegram-Init-Data": (tg && tg.initData) || "" }
  }).then(function (r) { return r.json(); })
    .then(function (d) { go(d.link || "__FALLBACK__"); })
    .catch(function () { go("__FALLBACK__"); });
  setTimeout(function () { go("__FALLBACK__"); }, 6000);
})();
</script></body></html>"""


@app.get("/go/support")
async def go_support():
    from fastapi.responses import HTMLResponse
    return HTMLResponse(
        SUPPORT_REDIRECT_HTML.replace("__FALLBACK__", bot_module.support_link()),
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/{full_path:path}")
async def spa_fallback(full_path: str):
    if full_path.startswith(("api/", "ws/", "api", "ws")):
        return {"detail": "Not found"}

    candidate = FRONTEND_DIR / full_path
    if candidate.is_file() and candidate.name != "index.html":
        headers = IMMUTABLE if full_path.startswith("assets/") else None
        return FileResponse(candidate, headers=headers)

    return _index_response()


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8080"))
    uvicorn.run("server:app", host="0.0.0.0", port=port)
