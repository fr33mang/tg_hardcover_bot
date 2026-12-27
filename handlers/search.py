import html

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
    Message,
)

from api import HardcoverAPI, Unauthorized
from db import get_nav_context, set_nav_context
from i18n import error_text, get_text
from screen import show_screen
from session import get_api
from views import PAGE_SIZE, book_url, build_book_list, dedup_names, row_from_search

router = Router()


class SearchPageCallback(CallbackData, prefix="search"):
    page: int  # the query lives in nav_context: callback_data is capped at 64 bytes


@router.message(Command("search"))
async def cmd_search(message: Message, lang: str):
    query = message.text.removeprefix("/search").strip()
    if not query:
        await message.answer(get_text("search_usage", lang))
        return
    await _do_search(message, query, lang)


@router.message(F.chat.type == "private", F.text & ~F.text.startswith("/"))
async def text_search(message: Message, lang: str):
    await _do_search(message, message.text.strip(), lang)


async def render_search(api: HardcoverAPI, lang: str, query: str, page: int) -> tuple[str, InlineKeyboardMarkup] | None:
    books, total = await api.search_books_page(query, limit=PAGE_SIZE, page=page)
    if not books:
        return None
    rows = [row_from_search(b) for b in books]
    title = f'🔍 <b>"{html.escape(query)}"</b>'
    prev_cb = SearchPageCallback(page=page - 1).pack() if page > 1 else None
    next_cb = SearchPageCallback(page=page + 1).pack() if page * PAGE_SIZE < total else None
    return build_book_list(rows, title, lang, page=page, total=total, prev_cb=prev_cb, next_cb=next_cb)


async def _do_search(message: Message, query: str, lang: str):
    api = await get_api(message.from_user.id)
    if not api:
        await message.answer(get_text("auth_required", lang))
        return

    try:
        screen = await render_search(api, lang, query, page=1)
    except Exception as e:
        await message.answer(error_text(e, lang, "search_error"))
        return

    if screen is None:
        await message.answer(get_text("no_books_found", lang))
        return

    await set_nav_context(message.from_user.id, {"kind": "search", "query": query, "page": 1})
    await show_screen(*screen, message=message)


@router.callback_query(SearchPageCallback.filter())
async def search_page_callback(callback: CallbackQuery, callback_data: SearchPageCallback, lang: str):
    api = await get_api(callback.from_user.id)
    if not api:
        await callback.answer(get_text("auth_required", lang), show_alert=True)
        return

    ctx = await get_nav_context(callback.from_user.id)
    if not ctx or ctx.get("kind") != "search":
        await callback.answer(get_text("search_expired", lang), show_alert=True)
        return
    query = ctx["query"]

    try:
        screen = await render_search(api, lang, query, page=callback_data.page)
    except Exception as e:
        await callback.answer(error_text(e, lang), show_alert=True)
        return

    if screen is None:
        await callback.answer(get_text("no_more_results", lang), show_alert=True)
        return

    await set_nav_context(callback.from_user.id, {"kind": "search", "query": query, "page": callback_data.page})
    await show_screen(*screen, callback=callback)
    await callback.answer()


async def _inline_sign_in(inline_query: InlineQuery, lang: str) -> None:
    await inline_query.answer(
        [],
        cache_time=1,
        is_personal=True,
        switch_pm_text=get_text("inline_auth_prompt", lang),
        switch_pm_parameter="start",
    )


@router.inline_query()
async def inline_search(inline_query: InlineQuery, lang: str):
    query = inline_query.query.strip()
    if not query:
        await inline_query.answer([], cache_time=1)
        return

    api = await get_api(inline_query.from_user.id)
    if not api:
        await _inline_sign_in(inline_query, lang)
        return

    try:
        books = await api.search_books(query, limit=10)
    except Unauthorized:
        await _inline_sign_in(inline_query, lang)
        return
    except Exception:
        await inline_query.answer([], cache_time=1)
        return

    results = []
    for book in books:
        title = book.get("title") or "?"
        authors = dedup_names(book.get("authors"))
        author = ", ".join(authors)
        year = book.get("release_year")

        text = f"<b>{html.escape(title)}</b>"
        if author:
            text += f"\n{html.escape(author)}"
        if year:
            text += f" ({year})"
        url = book_url(book)
        if url:
            text += f"\n{url}"

        description = " · ".join(str(x) for x in (author, year) if x) or "Hardcover"
        results.append(
            InlineQueryResultArticle(
                id=str(book["id"]),
                title=title,
                description=description,
                thumbnail_url=book.get("image_url"),
                input_message_content=InputTextMessageContent(message_text=text, parse_mode="HTML"),
            )
        )

    await inline_query.answer(results, cache_time=30)
