# Bookshelf+

A self-hosted library for your e-books. Read them in the browser or on an e-reader with
[KOReader](https://github.com/koreader/koreader), and pick up on any device where you left off. It
runs as a single Docker container and needs no separate database.

Bookshelf+ is a fork of [Bookshelf](https://github.com/hthoene/Bookshelf) by Hannes Thöne. It adds
the web reader, offline reading, scanning of existing book folders, login through a reverse proxy
and web novels.

![Bookshelf+ library view](docs/screenshots/library-light.png)

## Features

- Read in the browser, in scroll or page mode, with the theme, font and toolbars you like
- Keep one reading position across the browser, KOReader and the
  [Readest](https://github.com/readest/readest) app
- Browse and download books on your e-reader (OPDS), or let KOReader fetch all new ones at once
- Upload by drag and drop, or use a folder of books you already have
- Get title, author, series, description and cover from the files (EPUB, FB2, CBZ and PDF)
- See your reading time per book and day, your streaks and about how long a book will still take
- Install it as an app and read offline
- Swap in a newer version of a book without losing your progress
- Fetch web novels as EPUBs and update them when new chapters are out (needs an
  [lncrawl](#web-novels) server)
- Give every user a private library

EPUB, MOBI, AZW3, FB2 and CBZ open in the browser. PDF, CBR, DJVU, TXT, RTF, HTML, DOCX and CHM
files can be stored too, for reading on another device.

There are no audiobooks, annotations or Kobo sync. If you need those, look at
[BookOrbit](https://github.com/bookorbit/bookorbit).

<p align="center">
  <img src="docs/screenshots/mobile-book.png" alt="Book details on a phone" width="260">
  &nbsp;&nbsp;
  <img src="docs/screenshots/mobile-reader.png" alt="Reading a book on a phone" width="260">
  &nbsp;&nbsp;
  <img src="docs/screenshots/mobile-stats.png" alt="Reading statistics on a phone" width="260">
</p>

## Install

You need Docker with Compose. In an empty folder, run:

```bash
curl -O https://raw.githubusercontent.com/Deulfi/bookshelf-plus/main/docker-compose.yml
docker compose up -d
```

Open <http://localhost:8080> and create your account. The first account is the administrator and can
add more under *Users*.

To change the port or another [setting](#settings), put it in a file called `.env` next to
`docker-compose.yml` and run `docker compose up -d` again.

### Updates and backups

```bash
docker compose pull
docker compose up -d
```

Back up the `bookshelf-data` volume (`/data` in the container). It holds everything except books in
[a folder of your own](#use-a-folder-you-already-have). If you mount a host folder at `/data`
instead, user ID 1000 needs write access to it. The
[wiki](https://github.com/Deulfi/bookshelf-plus/wiki/Deployment-and-updates) explains how to pin a
version.

## Add books

Drop files or folders anywhere on the page, or press *Upload*. Each book is stored in a folder of
its own, `Author/Series/Vol 1 - Title/`. Administrators can change this pattern under
*Settings → File naming*.

### Use a folder you already have

1. Mount it in `docker-compose.yml`:

   ```yaml
       volumes:
         - bookshelf-data:/data
         - /path/to/your/books:/books   # add this line
   ```

2. Add `BOOKSHELF_INGEST_DIR=/books` to `.env` and run `docker compose up -d`.
3. Log in and press *Scan*.

After that, Bookshelf+ looks for new files at every start, and on a schedule if you set one under
*Settings → Library folders*. A few things to know:

- User ID 1000 needs write access to the folder.
- Files stay where they are until you edit a book's title, author or series. Its file then moves to
  match the pattern above.
- Deleting a book in Bookshelf+ deletes its file.
- Scanned books belong to the first administrator. Other users don't see them.

The [wiki](https://github.com/Deulfi/bookshelf-plus/wiki/Library-folders) has the details.

## Read in the browser

Press *Read in Browser* on a book's page. Tap near the top or bottom edge to show the toolbars. In
scroll mode, keep scrolling at the end of a chapter to open the next one. You can rearrange the
toolbars under *Settings → Web reader*, and add your own
[themes, fonts and plugins](https://github.com/Deulfi/bookshelf-plus/wiki/Web-reader).

![Web reader with its settings open](docs/screenshots/reader.png)

To read offline, install Bookshelf+ as an app from your browser's menu. This needs HTTPS. The app
keeps the last five books you opened and those marked with *Send to reader*, up to 1 GB, and syncs
your position when it reaches the server again. Logging out removes the saved books.

## Connect an e-reader

*Settings* in Bookshelf+ shows the addresses of your server and the steps for KOReader. Log in with
your Bookshelf+ username and password.

| What | Where in KOReader | Address |
| --- | --- | --- |
| Reading position | *Tools → Progress sync → Custom sync server* | `http://<your-server>:8080` |
| Books | *Search → OPDS catalog* | `http://<your-server>:8080/opds` |
| Statistics | *Cloud storage*, as a WebDAV server | `http://<your-server>:8080/webdav` |

For the statistics, you then choose that server under *Tools → Reading statistics → Settings → Cloud
sync*. KOReader can also download all new books in one go, or only those you marked with *Send to
reader*: see *Settings → Books on your e-reader* in Bookshelf+.

Other apps that support OPDS can use the catalog as well. In Readest, enter the first address under
*KOReader Sync* in a book's menu. It can also
[send its reading time](https://github.com/Deulfi/bookshelf-plus/wiki/Readest-and-BookOrbit).

Use HTTPS if your server can be reached from the internet, because e-readers send your password with
every request.

## Signing in

`BOOKSHELF_AUTH` sets how people sign in to the website:

- `password` (default): with a username and password.
- `none`: not at all. Everyone who can open the page uses the first administrator's account, so use
  this only at home or behind a proxy that asks for a login.
- `header`: through your reverse proxy (with Authelia, Authentik, oauth2-proxy or similar), which
  sends the username along. You also have to set `BOOKSHELF_AUTH_PROXIES` to the proxy's address.
  Accounts are created on the first visit.

E-readers always log in with a username and password. With `none` and `header`, set the password
under *Settings → Device password*. The
[wiki](https://github.com/Deulfi/bookshelf-plus/wiki/Signing-in) has an example and lists the paths
your proxy has to let through for e-readers. If the app can't be installed behind your proxy, let
`/manifest.webmanifest`, `/sw.js` and `/static/icons/` through too.

Administrators can reset passwords under *Users*. If the administrator's own password is lost:

```bash
docker exec -it bookshelf python -m bookshelf set-password <username>
```

## Web novels

This needs a [lightnovel-crawler](https://github.com/lncrawl/lightnovel-crawler) (lncrawl) server.
Set `BOOKSHELF_LNCRAWL_URL`, `BOOKSHELF_LNCRAWL_USERNAME` and `BOOKSHELF_LNCRAWL_PASSWORD`, and a
*Web novels* tab appears. Paste the link of a novel there to get it as an EPUB, and press
*Check for new chapters* to update it later. See the
[wiki](https://github.com/Deulfi/bookshelf-plus/wiki/Web-novels) for the setup.

## Settings

All of these are optional. Set them in `.env`; [.env.example](.env.example) is a template.

| Variable | Default | Description |
| --- | --- | --- |
| `BOOKSHELF_HOST_PORT` | `8080` | Port on the host |
| `BOOKSHELF_BIND_IP` | `0.0.0.0` | Host IP to listen on (`127.0.0.1` for local access only) |
| `TZ` | `UTC` | Time zone for the statistics, e.g. `Europe/Berlin` |
| `BOOKSHELF_SECURE_COOKIES` | `false` | Set to `true` when you use HTTPS |
| `BOOKSHELF_SESSION_DAYS` | `30` | How many days a web login lasts |
| `BOOKSHELF_MAX_UPLOAD_MB` | `200` | Maximum size of one upload |
| `BOOKSHELF_MAX_WEBDAV_MB` | `200` | WebDAV storage per user (for KOReader's statistics) |
| `BOOKSHELF_ALLOW_REGISTRATION` | `false` | Let people create an account with *Register* in KOReader |
| `BOOKSHELF_INGEST_DIR` | *(empty)* | [Your own book folder](#use-a-folder-you-already-have), as a path in the container |
| `BOOKSHELF_SCAN_IGNORE` | *(empty)* | File and folder names that scans skip, e.g. `@eaDir,*.tmp` |
| `BOOKSHELF_AUTH` | `password` | `password`, `none` or `header`, see [Signing in](#signing-in) |
| `BOOKSHELF_AUTH_HEADER` | `Remote-User` | Header with the username, for `header` |
| `BOOKSHELF_AUTH_PROXIES` | *(empty)* | Proxy IPs or networks that may send this header, e.g. `172.16.0.0/12` |
| `BOOKSHELF_FORWARDED_ALLOW_IPS` | private networks | Proxy IPs or networks whose `X-Forwarded-For` and `-Proto` headers are trusted. Avoid `*`: it lets anyone get around the limit on wrong passwords |
| `BOOKSHELF_LNCRAWL_URL` | *(empty)* | Address of your lncrawl server, see [Web novels](#web-novels) |
| `BOOKSHELF_LNCRAWL_USERNAME` | *(empty)* | lncrawl account to sign in with |
| `BOOKSHELF_LNCRAWL_PASSWORD` | *(empty)* | Password of that account |
| `BOOKSHELF_LNCRAWL_VERIFY_TLS` | `true` | Set to `false` if lncrawl has a self-signed certificate |
| `BOOKSHELF_LNCRAWL_TIMEOUT` | `60` | Seconds to wait for lncrawl |

Without Docker Compose, `BOOKSHELF_DATA_DIR` (default `./data`) sets the data folder and
`BOOKSHELF_PORT` (default `8080`) the port.

## Development

You need Python 3.12 or newer.

```bash
git clone https://github.com/Deulfi/bookshelf-plus.git
cd bookshelf-plus
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
python -m bookshelf serve --port 8765 --reload
```

`python scripts/dev_seed.py` adds demo books to the running server (login `demo` / `demo1234`), and
`pytest` runs the tests. To build the Docker image yourself, uncomment `build: .` in
`docker-compose.yml` and run `docker compose up -d --build`.

Bookshelf+ is built with FastAPI, SQLite, Jinja2 and htmx, without a frontend build step.
[CLAUDE.md](CLAUDE.md) describes the architecture and conventions.

## Credits

- [Bookshelf](https://github.com/hthoene/Bookshelf) by Hannes Thöne: the library, KOReader sync,
  OPDS, statistics and design this fork is built on
- [foliate-js](https://github.com/johnfactotum/foliate-js): displays the books in the web reader,
  bundled with [zip.js](https://github.com/gildas-lormeau/zip.js) and
  [fflate](https://github.com/101arrowz/fflate)
  ([licenses](bookshelf/static/js/foliate/LICENSE.txt))
- [KOReader](https://github.com/koreader/koreader) and its
  [sync server](https://github.com/koreader/koreader-sync-server): the sync protocol
- [Readest](https://github.com/readest/readest): how positions are stored and sync conflicts handled
- [htmx](https://htmx.org)

## License

[MIT](LICENSE)
