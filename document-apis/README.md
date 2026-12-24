# Document APIs

One server for three document APIs (each its own RapidAPI listing):
1. **Public Domain Book Finder**: `/search`, `/book/{id}`, `/read/{id}`, saved lists at `/shelf` and recommendations at `/recommend`
2. **Clean PDF Reader**: `/pdf/read`, `/pdf/chapters`, `/pdf/info`
3. **Doc Summarizer**: `/summarize/text`, `/summarize/url`, `/summarize/file`

Plus an **MCP server** at `/mcp`, so AI apps (Claude, ChatGPT, Cursor and others) can use all three as tools.

## Latest update: saved lists (December 2026)

The Public Domain Book Finder now has a **shelf**: your own saved reading lists, kept between visits.

**What's new**
- **Save any book** from a search with one call. With no list chosen, it goes to "My Shelf".
- **Make your own lists**, like "Summer reading" or "Audiobooks for the drive", and rename or delete them.
- **Track your reading**: mark each book `want_to_read`, `reading` or `finished`, add notes, and save the page you stopped at in `/read`.
- **Move books** between lists, and see everything you're reading across all lists in one call.
- **No sign-up**: your RapidAPI account is your shelf. Each person only ever sees their own.
- **Limits by plan**: Basic 3 lists / 30 books, Pro 9 lists / 300 books, Ultra 99 lists / 9,999 books.

New endpoints: `GET /shelf`, `POST /shelf/lists`, `GET` / `PATCH` / `DELETE /shelf/lists/{list_id}`,
`POST /shelf/books`, `GET /shelf/books`, `PATCH` / `DELETE /shelf/books/{saved_id}`. Details are in
[Saved lists](#saved-lists-shelf) below.

## Public Domain Book Finder API

Search **3 free, legal libraries at once** and read public-domain books as clean text. No ads, pop-ups or sign-in.

| Library | What it gives you |
|---|---|
| Project Gutenberg | 70,000+ public-domain ebooks (EPUB, Kindle, HTML, plain text) |
| Open Library / Internet Archive | Scanned books with **full public access** (lending-library titles are left out) |
| LibriVox | Free public-domain audiobooks read by volunteers |

Only public-domain or fully open titles are returned. Books still under copyright are filtered out.

## Endpoints (3)

### `GET /search`
| Param | Example | Notes |
|---|---|---|
| `q` | `tao te ching` | Title, keywords or topic |
| `author` | `Lao Tzu` | Optional |
| `language` | `en`, `es`, `Spanish` | Optional |
| `type` | `all` / `text` / `audio` | Default `all` |
| `source` | `gutenberg,librivox` | Default `all` |
| `limit` | `9` | 1–30, default 9 |

When the same book shows up in more than one library, it's merged into one result, and the other copies are listed under `also_available`.

### `GET /book/{id}`
Gives the details and every free format for one book. Example ids: `gutenberg:216`, `openlibrary:OL123W`, `librivox:419`.

### `GET /read/{id}?page=1&words_per_page=900`
The clean reader, for Project Gutenberg books. It removes the license header and footer, re-joins the broken line wraps into real paragraphs, lists the chapters, and serves the book a page at a time. Add `chapter=1` to skip title pages, prefaces and illustration lists and start right at Chapter 1 (any chapter number works).

### Saved lists (`/shelf`)
Each RapidAPI user gets their own shelf. RapidAPI tells the server who is calling (`X-RapidAPI-User`)
and which plan they're on (`X-RapidAPI-Subscription`), so there's no extra sign-up or login.

| Endpoint | What it does |
|---|---|
| `GET /shelf` | Your lists, book counts, books by status, and your plan's limits |
| `POST /shelf/lists` | Make a list: `{"name": "Summer reading"}` |
| `GET /shelf/lists/{list_id}?status=reading` | One list and its books (status filter optional) |
| `PATCH /shelf/lists/{list_id}` | Rename a list: `{"name": "..."}` |
| `DELETE /shelf/lists/{list_id}` | Delete a list and the books in it |
| `POST /shelf/books` | Save a book: `{"book_id": "gutenberg:216", "list_id": "...", "status": "want_to_read", "notes": "..."}`. Leave out `list_id` to save to "My Shelf" |
| `GET /shelf/books?status=reading` | Every saved book across all lists |
| `PATCH /shelf/books/{saved_id}` | Update `status`, `notes`, `page` (where you left off in `/read`) or move it with `list_id` |
| `DELETE /shelf/books/{saved_id}` | Take a book off your shelf |

Statuses: `want_to_read`, `reading`, `finished`. Only real public-domain books can be saved
(the id is checked the same way `/book/{id}` checks it), and each saved book keeps its title,
authors, cover and read/listen link, so lists load without calling the libraries again.

| Plan | Lists | Saved books |
|---|---|---|
| Basic (free) | 3 | 30 |
| Pro | 9 | 300 |
| Ultra | 99 | 9,999 |

### Recommendations
| Endpoint | What it does |
|---|---|
| `GET /recommend/{id}` | Books like this one: same author, subjects and bookshelves, with rare matches counting most. Also "readers also saved" and the LibriVox audiobook of the same title when there is one |
| `GET /shelf/recommendations` | Read next: picks based on the books on your shelf (reading and finished count double), skipping what you already saved. Add `?save_as_list=true` to save them as a "Recommended for you" list |

Each pick has a `why` ("Same author; both about Taoism") and, for read-next, `because_you_saved`.
"Readers also saved" uses anonymous counts and only shows a book once at least 3 different readers saved both.

| Plan | Picks per list | Readers also saved | Save picks as a list |
|---|---|---|---|
| Basic (free) | 3 | Locked (shows how many are waiting) | Locked |
| Pro | 6 | ✅ | ✅ |
| Ultra | 9 | ✅ | ✅ |

On Basic, responses include an `upgrade` note saying how many more picks Pro would show.

### Free Paper Finder
Free, legal copies of research papers, from OpenAlex (every subject, includes Unpaywall's data) and
Europe PMC (health and life sciences). Results are links to copies the author, journal or a repository
made free. Retracted papers and shadow libraries are left out, and nothing is stored here.

| Endpoint | What it does |
|---|---|
| `GET /papers/search?q=sleep and memory` | Search by title, topic or DOI. Options: `author`, `year_from`, `year_to`, `limit` (1–30) |
| `GET /papers/doi/{doi}` | Is there a free copy of this exact paper? `free` is `false` when there isn't |

Each result has `read_url`, `pdf_url` (when there is one) and `free_copy` (where it lives, which version, license).

### Search page (`/find`)
A free page for readers, open without RapidAPI. It shows up to 9 results, allows `FIND_PER_MINUTE` (12)
searches a minute per visitor and `FIND_PAPERS_PER_DAY` (600) paper searches a day in total.

## Doc Summarizer API

Summarize any text, web page or PDF. By default it picks the most important sentences straight
from the document (extractive summarizing), so it needs no AI model, costs nothing extra to run and
never adds anything that isn't in the text. Add `mode=ai` and an AI model writes the summary and
key points in its own words instead.

| Endpoint | Input |
|---|---|
| `POST /summarize/text` | JSON: `{"text": "...", "length": "short"}` |
| `GET /summarize/url?url=...` | A web page, a PDF link or a plain-text link |
| `POST /summarize/file` | Multipart upload: a PDF, `.txt` or `.md` file |

Options: `length` (`short` 3 / `medium` 5 / `long` 8 sentences), `sentences` (1–30, overrides
length), `key_points` (0–15, default 5), `keywords` (0–30, default 10), `by_section` (default true),
`mode` (`extractive` default, or `ai`).

### AI mode (`mode=ai`)
- **Who gets it:** Pro and Ultra (and any higher plan) on every request; Basic gets 3 a month
  (`AI_BASIC_PER_MONTH`), counted per RapidAPI user in the database. A Basic try is only used up
  when the AI summary succeeds.
- **What changes:** `summary` and `key_points` are AI-written; `keywords` and `sections` stay extractive.
  For AI, `length` means about 60 / 120 / 250 words.
- **Privacy:** requests go through OpenRouter only to zero-data-retention providers.
- **Never fails the request:** with no key, an unreachable model, a used-up Basic allowance or an odd
  reply, the caller gets the normal extractive summary.
- Every response has `mode` (`ai` or `extractive`). AI requests also get an `ai` block:
  `used`, `plan`, a `note` when it fell back, and `free_left_this_month` on Basic.

Every response has `summary`, `key_points`, `keywords`, `word_count`, `reading_time_minutes` and,
when the document has chapters or headings, `sections` with a short summary of each one.
PDFs reuse the Clean PDF Reader parser, so headers, footers and page numbers are already gone.

## MCP server (`/mcp`)

AI apps can connect to `https://<your-render-app>.onrender.com/mcp` (Streamable HTTP) and use 9 tools:
`search_books`, `get_book`, `read_book`, `recommend_books`, `read_pdf`, `pdf_chapters`, `pdf_info`,
`summarize_text` and `summarize_url`.

Each person connects with their own RapidAPI key in an `X-RapidAPI-Key` header (`X-API-Key` or `Authorization: Bearer <key>` also work, for apps that only allow standard header names). Every tool call goes back
out through RapidAPI, so plans, usage limits and billing work the same as normal API calls.

**Free tries without a key:** `search_books` and `search_papers` (3 a day together) and `summarize_text`
(3 a day, short, never AI, up to 20,000 characters). After that, and for every other tool, the answer links
to that API's plans and prices. Visitors are told apart by network address, which some AI apps share and
which can be faked, so there is also a daily total for everyone. Counts restart when the server does.
 The saved lists (`/shelf`) aren't offered as tools yet.

## Usage log
Every MCP tool call, and every REST request that arrives through RapidAPI, writes one line to the app log:

```
tool_call {"event":"tool_call","tool":"search_books","ok":true,"error_kind":null,"plan":"BASIC","user":"3f9a1c0b7d2e","via":"mcp","ms":231}
```

| Field | Values |
|---|---|
| `tool` | The MCP tool name. REST requests use the matching tool name; endpoints with no tool use their function name (`shelf_overview`). `unknown` when an MCP client asks for a tool that doesn't exist |
| `ok` | `true` or `false` |
| `error_kind` | `null`, `no_key`, `not_subscribed`, `plan_limit` (any 429) or `other` (includes the shelf's own list and book limits) |
| `plan` | `BASIC`, `PRO`, `ULTRA`, `MEGA`; `none` when no key was sent; `unknown` when a key was sent but RapidAPI didn't say the plan (it refused the call, the tool never called out, or it's a custom plan) |
| `user` | 12 hex characters of HMAC-SHA256 of the RapidAPI user name, keyed with `LOG_SALT`. An MCP call that never comes back through RapidAPI is hashed from the key instead, so that hash differs from the same person's usual one. Left out without `LOG_SALT` or with no key |
| `free` | `true` only on calls answered from the free tries (`plan` is `none`); left out otherwise |
| `via` | `mcp` or `rest` |
| `ms` | Time taken |

The line never holds the key, the caller's text, URLs, file names or document contents. (Other log
lines, such as uvicorn's access log, are not covered by this.)

Reading the numbers:
- RapidAPI turns away missing keys, unsubscribed keys and used-up quotas before they reach this server,
  so `rest` lines almost never show those. Don't compare error rates between `rest` and `mcp` directly.
- An MCP call comes back through RapidAPI as a REST request. It carries a one-off `X-Mcp-Call-Id` header
  so it isn't counted twice. This assumes one server process and that RapidAPI passes the header on.

## Run locally
```bash
pip install -r requirements.txt -r requirements-dev.txt
pytest -q
uvicorn app.main:app --reload
```

## Environment variables
- `LOG_SALT`: a long random secret used to hash user names in the usage log. Without it, lines have no `user` field. Changing it changes everyone's hash.
- `RAPIDAPI_PROXY_SECRET`: when set, only requests coming through RapidAPI are accepted (`/health` stays open).
- `DATABASE_URL`: Postgres connection string for saved lists (e.g. Supabase's Session pooler string). Without it, `/shelf` answers 503 and everything else works as before.
- `SHELF_SQLITE_PATH`: local alternative to `DATABASE_URL` for trying the shelf on your own computer.
- `RAPIDAPI_HOST_BOOKS`, `RAPIDAPI_HOST_PDF`, `RAPIDAPI_HOST_SUMMARIZER`: the RapidAPI host of each listing
  (the `X-RapidAPI-Host` value on its RapidAPI page), used by the MCP server. Defaults:
  `public-domain-book-finder.p.rapidapi.com`, `clean-pdf-reader.p.rapidapi.com`, `doc-summarizer.p.rapidapi.com`.
- `CONTACT_EMAIL`: added to the User-Agent, which Open Library asks for.
- `OPENROUTER_API_KEY`: turns on the Doc Summarizer's `mode=ai`. Use a key just for this service, with a credit limit.
- `AI_SUMMARY_MODEL`: the OpenRouter model for AI summaries (default `z-ai/glm-5.3-flash`).
- `AI_BASIC_PER_MONTH`: free AI summaries a month on the Basic plan (default 3).
- `OPENALEX_API_KEY`: free key from openalex.org/settings/api. Covers about 1,000 paper searches a day; without it, about 100.
- `FIND_PER_MINUTE`, `FIND_PAPERS_PER_DAY`: limits for the public `/find` page. Free paper searches through MCP count toward the paper limit too.
- `FREE_PER_DAY` (default 3), `FREE_TOTAL_PER_DAY` (default 300): free tries without a key. `FREE_PER_DAY=0` turns them off.
