import json
from collections.abc import Awaitable, Callable
from datetime import date

import httpx

from config import HARDCOVER_API_URL
from hardcover.oauth import OAuthError, OAuthUnavailable

# Hardcover used to leave `contribution` empty for the main author and name only the others
# ("Foreword", "Translator"...). Since autumn 2026 the main author is tagged "Author" explicitly.
_AUTHOR_ROLES = {"", "author"}


class Unauthorized(Exception):
    """Hardcover rejected the token: it expired or the user revoked the bot's access."""


# The session, not the request, is the problem: repeating the call or trying the next book is pointless.
SESSION_ERRORS = (Unauthorized, OAuthError, OAuthUnavailable)


def is_author(contribution: dict) -> bool:
    return (
        bool(contribution.get("author")) and (contribution.get("contribution") or "").strip().lower() in _AUTHOR_ROLES
    )


def author_names(contributions: list[dict] | None) -> list[str]:
    return [c["author"]["name"] for c in (contributions or []) if is_author(c)]


def _checked(result: dict | None) -> dict:
    """user_book mutations answer {id, error}: a filled `error` is a failure, not a success."""
    result = result or {}
    if result.get("error"):
        raise ValueError(result["error"])
    return result


def _first_series(book_series: list[dict] | None) -> dict | None:
    """The main series as {"name", "position"}: prefer a whole-number position (0.5s are side stories)."""
    entries = [e for e in (book_series or []) if (e.get("series") or {}).get("name")]
    if not entries:
        return None
    entries.sort(key=lambda e: (float(e.get("position") or 0) % 1 != 0, len(e["series"]["name"])))
    e = entries[0]
    pos = e.get("position")
    if pos is not None:
        pos = int(pos) if float(pos) == int(pos) else pos
    return {"name": e["series"]["name"], "position": pos}


class HardcoverAPI:
    def __init__(
        self,
        token: str,
        renew_token: Callable[[str], Awaitable[str | None]] | None = None,
        is_current: Callable[[], bool] = lambda: True,
    ):
        """``renew_token`` gets a token Hardcover rejected and returns a working one, or None if the session is over.

        Once ``is_current`` says False nothing more is sent, even if Hardcover would still accept the token.
        """
        self.token = token
        self._renew_token = renew_token
        self._is_current = is_current

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}

    async def execute_query(self, query: str, variables: dict | None = None) -> dict:
        async with httpx.AsyncClient(timeout=30) as client:
            if not self._is_current():
                raise Unauthorized()
            payload = {"query": query, "variables": variables or {}}
            sent = self.token  # a parallel request may replace self.token before this one is answered
            response = await client.post(HARDCOVER_API_URL, headers=self._headers(), json=payload)
            if response.status_code == 401 and self._renew_token:
                token = await self._renew_token(sent)
                if token:  # a 401 means nothing was executed, so mutations are safe to repeat
                    self.token = token
                    response = await client.post(HARDCOVER_API_URL, headers=self._headers(), json=payload)
            if response.status_code == 401:
                raise Unauthorized()
            response.raise_for_status()
            data = response.json()
            if "errors" in data:
                raise ValueError(data["errors"][0]["message"])
            return data["data"]

    async def get_me(self) -> dict | None:
        query = "{ me { username id } }"
        data = await self.execute_query(query)
        users = data.get("me")
        return users[0] if users else None

    async def search_books(self, query: str, limit: int = 5, page: int = 1) -> list[dict]:
        books, _ = await self.search_books_page(query, limit=limit, page=page)
        return books

    async def search_books_page(self, query: str, limit: int = 5, page: int = 1) -> tuple[list[dict], int]:
        """One page of search hits plus the total number of matches."""
        gql = """
        query Search($q: String!, $per_page: Int!, $page: Int!) {
            search(query: $q, query_type: "Book", per_page: $per_page, page: $page) {
                results
            }
        }
        """
        data = await self.execute_query(gql, {"q": query, "per_page": limit, "page": page})
        raw = data.get("search", {}).get("results", {})
        if isinstance(raw, str):
            raw = json.loads(raw)
        hits = raw.get("hits", [])
        books = []
        for hit in hits:
            doc = hit.get("document", {})
            contributions = doc.get("contributions", [])
            authors = author_names(contributions)
            books.append(
                {
                    "id": int(doc["id"]),
                    "title": doc.get("title", ""),
                    "slug": doc.get("slug", ""),
                    "authors": authors,
                    "release_year": doc.get("release_year"),
                    "image_url": (doc.get("image") or {}).get("url"),
                    "rating": doc.get("rating"),
                }
            )
        return books, int(raw.get("found") or 0)

    async def search_books_by_isbn(self, isbn: str) -> list[dict]:
        gql = """
        query SearchByISBN($isbn: String!) {
            editions(where: {isbn_13: {_eq: $isbn}}, limit: 1) {
                book { id title slug release_year
                    contributions { author { name } contribution }
                }
            }
        }
        """
        try:
            data = await self.execute_query(gql, {"isbn": isbn})
            editions = data.get("editions", [])
            books = []
            for ed in editions:
                b = ed.get("book")
                if not b:
                    continue
                authors = author_names(b.get("contributions"))
                books.append(
                    {
                        "id": b["id"],
                        "title": b.get("title", ""),
                        "slug": b.get("slug", ""),
                        "authors": authors,
                        "release_year": b.get("release_year"),
                    }
                )
            return books
        except SESSION_ERRORS:
            raise
        except Exception:
            return []

    async def get_my_shelves(self) -> dict:
        gql = """
        query {
            me {
                s1: user_books_aggregate(where: {status_id: {_eq: 1}}) { aggregate { count } }
                s2: user_books_aggregate(where: {status_id: {_eq: 2}}) { aggregate { count } }
                s3: user_books_aggregate(where: {status_id: {_eq: 3}}) { aggregate { count } }
                s4: user_books_aggregate(where: {status_id: {_eq: 4}}) { aggregate { count } }
                s5: user_books_aggregate(where: {status_id: {_eq: 5}}) { aggregate { count } }
                s6: user_books_aggregate(where: {status_id: {_eq: 6}}) { aggregate { count } }
                lists { id name books_count }
            }
        }
        """
        data = await self.execute_query(gql)
        me = data.get("me", [{}])[0]
        counts = {i: me.get(f"s{i}", {}).get("aggregate", {}).get("count", 0) for i in range(1, 7)}
        return {"counts": counts, "lists": me.get("lists", [])}

    async def get_list_books(self, list_id: int, limit: int = 10, offset: int = 0) -> dict | None:
        """A page of a list: {"name", "total", "books"}; None if the list does not exist."""
        gql = """
        query GetListBooks($list_id: Int!, $limit: Int!, $offset: Int!) {
            lists(where: {id: {_eq: $list_id}}) {
                name
                books_count
                list_books(limit: $limit, offset: $offset) {
                    id
                    book { id title slug release_year
                        contributions { author { id name } contribution }
                    }
                }
            }
        }
        """
        data = await self.execute_query(gql, {"list_id": list_id, "limit": limit, "offset": offset})
        lists = data.get("lists", [])
        if not lists:
            return None
        result = lists[0]
        return {"name": result["name"], "total": result.get("books_count") or 0, "books": result.get("list_books", [])}

    async def get_shelf_books(self, status_id: int, limit: int = 10, offset: int = 0) -> tuple[list[dict], int]:
        """A page of user_books with the given status, plus how many there are in total."""
        gql = """
        query GetShelfBooks($status_id: Int!, $limit: Int!, $offset: Int!) {
            me {
                total: user_books_aggregate(where: {status_id: {_eq: $status_id}}) { aggregate { count } }
                user_books(
                    where: {status_id: {_eq: $status_id}},
                    limit: $limit,
                    offset: $offset,
                    order_by: {updated_at: desc}
                ) {
                    id
                    rating
                    edition { pages }
                    book { id title slug release_year pages
                        contributions { author { id name } contribution }
                    }
                    user_book_reads(where: {finished_at: {_is_null: true}}, order_by: {id: desc}, limit: 1) {
                        id progress_pages
                    }
                }
            }
        }
        """
        data = await self.execute_query(gql, {"status_id": status_id, "limit": limit, "offset": offset})
        me = data.get("me") or [{}]
        total = ((me[0].get("total") or {}).get("aggregate") or {}).get("count") or 0
        return me[0].get("user_books", []), total

    async def get_user_book(self, book_id: int) -> dict | None:
        gql = """
        query GetUserBook($book_id: Int!) {
            me {
                user_books(where: {book_id: {_eq: $book_id}}, limit: 1) {
                    id status_id rating edition_id
                    edition { pages }
                    user_book_reads(where: {finished_at: {_is_null: true}}, order_by: {id: desc}, limit: 1) {
                        id progress_pages started_at
                    }
                }
            }
        }
        """
        data = await self.execute_query(gql, {"book_id": book_id})
        me = data.get("me", [{}])
        books = me[0].get("user_books", []) if me else []
        return books[0] if books else None

    async def add_book_to_shelf(self, book_id: int, status_id: int) -> dict:
        gql = """
        mutation AddBook($book_id: Int!, $status_id: Int!) {
            insert_user_book(object: {book_id: $book_id, status_id: $status_id}) {
                id error
            }
        }
        """
        data = await self.execute_query(gql, {"book_id": book_id, "status_id": status_id})
        return _checked(data.get("insert_user_book"))

    async def update_book_status(self, user_book_id: int, status_id: int) -> dict:
        gql = """
        mutation UpdateStatus($id: Int!, $status_id: Int!) {
            update_user_book(id: $id, object: {status_id: $status_id}) {
                id error
            }
        }
        """
        data = await self.execute_query(gql, {"id": user_book_id, "status_id": status_id})
        return _checked(data.get("update_user_book"))

    async def rate_book(self, user_book_id: int, rating: float | None) -> dict:
        """Set the user's rating (None clears it)."""
        gql = """
        mutation RateBook($id: Int!, $rating: numeric) {
            update_user_book(id: $id, object: {rating: $rating}) {
                id error
            }
        }
        """
        data = await self.execute_query(gql, {"id": user_book_id, "rating": rating})
        return _checked(data.get("update_user_book"))

    async def set_progress(self, user_book_id: int, read_id: int | None, pages: int, edition_id: int | None) -> dict:
        """Record the page reached on the current read, creating the read if there is none open."""
        read = {"progress_pages": pages}
        if edition_id:
            read["edition_id"] = edition_id
        if read_id:
            gql = """
            mutation UpdateRead($id: Int!, $read: DatesReadInput!) {
                update_user_book_read(id: $id, object: $read) { id error }
            }
            """
            data = await self.execute_query(gql, {"id": read_id, "read": read})
            return _checked(data.get("update_user_book_read"))
        read["started_at"] = date.today().isoformat()
        gql = """
        mutation InsertRead($user_book_id: Int!, $read: DatesReadInput!) {
            insert_user_book_read(user_book_id: $user_book_id, user_book_read: $read) { id error }
        }
        """
        data = await self.execute_query(gql, {"user_book_id": user_book_id, "read": read})
        return _checked(data.get("insert_user_book_read"))

    async def finish_read(self, read_id: int, pages: int | None) -> dict:
        """Close the current read: finished today, progress at the last page when known."""
        read = {"finished_at": date.today().isoformat()}
        if pages:
            read["progress_pages"] = pages
        gql = """
        mutation FinishRead($id: Int!, $read: DatesReadInput!) {
            update_user_book_read(id: $id, object: $read) { id error }
        }
        """
        data = await self.execute_query(gql, {"id": read_id, "read": read})
        return _checked(data.get("update_user_book_read"))

    async def delete_user_book(self, user_book_id: int) -> dict:
        gql = """
        mutation DeleteUserBook($id: Int!) {
            delete_user_book(id: $id) { id }
        }
        """
        data = await self.execute_query(gql, {"id": user_book_id})
        return data.get("delete_user_book", {})

    async def get_book(self, book_id: int) -> dict | None:
        gql = """
        query GetBook($id: Int!) {
            books(where: {id: {_eq: $id}}) {
                id title slug release_year description pages
                image { url }
                contributions { author { name } contribution }
                ratings_count
                rating
                book_series { position series { name } }
            }
        }
        """
        data = await self.execute_query(gql, {"id": book_id})
        books = data.get("books", [])
        if not books:
            return None
        b = books[0]
        authors = author_names(b.get("contributions"))
        return {
            "id": b["id"],
            "title": b.get("title", ""),
            "slug": b.get("slug", ""),
            "authors": authors,
            "release_year": b.get("release_year"),
            "description": b.get("description"),
            "image_url": (b.get("image") or {}).get("url"),
            "rating": b.get("rating"),
            "ratings_count": b.get("ratings_count"),
            "pages": b.get("pages"),
            "series": _first_series(b.get("book_series")),
        }

    async def get_user_lists(self, book_id: int | None = None) -> list[dict]:
        gql = """
        query GetLists($book_id: Int!) {
            me {
                lists {
                    id name books_count slug
                    list_books(where: {book_id: {_eq: $book_id}}) { id }
                }
            }
        }
        """
        data = await self.execute_query(gql, {"book_id": book_id or 0})
        me = data.get("me", [{}])
        lists = me[0].get("lists", []) if me else []
        for lst in lists:
            lb = lst.get("list_books", [])
            lst["has_book"] = bool(lb)
            lst["list_book_id"] = lb[0]["id"] if lb else 0
        return lists

    async def add_book_to_list(self, list_id: int, book_id: int) -> dict:
        gql = """
        mutation AddToList($list_id: Int!, $book_id: Int!) {
            insert_list_book(object: {list_id: $list_id, book_id: $book_id}) { id }
        }
        """
        data = await self.execute_query(gql, {"list_id": list_id, "book_id": book_id})
        return data.get("insert_list_book", {})

    async def remove_book_from_list(self, list_book_id: int) -> dict:
        gql = """
        mutation RemoveFromList($id: Int!) {
            delete_list_book(id: $id) { id }
        }
        """
        data = await self.execute_query(gql, {"id": list_book_id})
        return data.get("delete_list_book", {})

    async def add_or_update_book(self, book_id: int, status_id: int, rating: float | None = None) -> dict:
        existing = await self.get_user_book(book_id)
        if existing:
            result = await self.update_book_status(existing["id"], status_id)
            if rating is not None:
                await self.rate_book(existing["id"], rating)
            return result
        else:
            result = await self.add_book_to_shelf(book_id, status_id)
            if rating is not None and result.get("id"):
                await self.rate_book(result["id"], rating)
            return result
