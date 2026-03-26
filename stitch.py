#!/usr/bin/env python3
"""
stitch.py — Stitch instrument PDFs into one file.

Supports two source modes:
  Local folder (no auth needed):
    python stitch.py --setlist friday.txt --instrument "Alto Sax" \\
                     --output friday_alto.pdf --local-folder "/path/to/Band Music"

  Google Drive (requires credentials.json):
    python stitch.py --setlist friday.txt --instrument "Alto Sax" \\
                     --output friday_alto.pdf --drive-folder "Band Music" [--no-cache]

Add --dry-run to preview matches without downloading/stitching.

Expected folder structure (local or Drive):
    <root>/<Song Name>/<Song Name> - <Instrument>.pdf
"""

import argparse
import difflib
import io
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
CACHE_FILE = "drive_cache.json"
TOKEN_FILE = "token.json"
CREDENTIALS_FILE = "credentials.json"


# ---------------------------------------------------------------------------
# Setlist parsing
# ---------------------------------------------------------------------------

def parse_setlist(path: str) -> list[str]:
    """Return ordered list of song names, skipping day headers and blank lines."""
    songs = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            if re.fullmatch(r"__.*__", line):
                continue
            songs.append(line)
    return songs


# ---------------------------------------------------------------------------
# Local index
# ---------------------------------------------------------------------------

def build_local_index(root_path: str) -> dict:
    """
    Walk a local directory and return:
        { folder_name: { file_name_lower: {"path": ..., "name": ...} } }
    """
    root = Path(root_path)
    if not root.is_dir():
        print(f"ERROR: Local folder '{root_path}' does not exist or is not a directory.")
        sys.exit(1)

    index = {}
    for subfolder in sorted(root.iterdir()):
        if subfolder.is_dir():
            index[subfolder.name] = {
                pdf.name.lower(): {"path": str(pdf), "name": pdf.name}
                for pdf in subfolder.glob("*.pdf")
            }
    print(f"Local index: {len(index)} song folders found in '{root_path}'.")
    return index


# ---------------------------------------------------------------------------
# Google Drive authentication
# ---------------------------------------------------------------------------

def get_drive_service():
    """Authenticate and return a Google Drive v3 service object."""
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    if not Path(CREDENTIALS_FILE).exists():
        print(
            f"ERROR: {CREDENTIALS_FILE} not found.\n"
            "To set up Google Drive access:\n"
            "  1. Go to https://console.cloud.google.com/\n"
            "  2. Create a project, enable the Google Drive API\n"
            "  3. Create OAuth 2.0 credentials (Desktop app)\n"
            "  4. Download the JSON and save it as credentials.json in this directory\n"
            "\nAlternatively, download the root folder locally and use --local-folder."
        )
        sys.exit(1)

    creds = None
    if Path(TOKEN_FILE).exists():
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_FILE, SCOPES)
            creds = flow.run_local_server(port=0)
        with open(TOKEN_FILE, "w") as f:
            f.write(creds.to_json())

    return build("drive", "v3", credentials=creds)


# ---------------------------------------------------------------------------
# Google Drive index
# ---------------------------------------------------------------------------

def _paginate(service_call, **kwargs) -> list:
    """Exhaust all pages of a Drive files.list call and return all items."""
    results = []
    page_token = None
    while True:
        if page_token:
            kwargs["pageToken"] = page_token
        response = service_call(**kwargs).execute()
        results.extend(response.get("files", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return results


def build_drive_index(service, drive_folder: str) -> dict:
    """
    Fetch the Drive file tree and return:
        { folder_name: { file_name_lower: {"id": ..., "name": ...} } }
    """
    print(f"Fetching Drive index for folder '{drive_folder}'...")

    folders = _paginate(
        service.files().list,
        q=(
            f"name = '{drive_folder}' "
            "and mimeType = 'application/vnd.google-apps.folder' "
            "and trashed = false"
        ),
        fields="files(id, name)",
        spaces="drive",
    )
    if not folders:
        print(f"ERROR: Drive folder '{drive_folder}' not found.")
        sys.exit(1)
    root_id = folders[0]["id"]

    subfolders = _paginate(
        service.files().list,
        q=(
            f"'{root_id}' in parents "
            "and mimeType = 'application/vnd.google-apps.folder' "
            "and trashed = false"
        ),
        fields="files(id, name)",
        spaces="drive",
    )
    print(f"  Found {len(subfolders)} song folders. Indexing PDFs...")

    index = {}
    for folder in subfolders:
        pdfs = _paginate(
            service.files().list,
            q=(
                f"'{folder['id']}' in parents "
                "and mimeType = 'application/pdf' "
                "and trashed = false"
            ),
            fields="files(id, name)",
            spaces="drive",
        )
        index[folder["name"]] = {
            pdf["name"].lower(): {"id": pdf["id"], "name": pdf["name"]}
            for pdf in pdfs
        }

    return index


def load_drive_index(service, drive_folder: str, no_cache: bool) -> dict:
    """Return the Drive index, using cache unless --no-cache is set."""
    if not no_cache and Path(CACHE_FILE).exists():
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        fetched_at = data.get("fetched_at", "unknown")
        print(f"Using cached Drive index (fetched {fetched_at}). Pass --no-cache to refresh.")
        return data["index"]

    index = build_drive_index(service, drive_folder)
    cache_data = {
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "index": index,
    }
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(cache_data, f, indent=2, ensure_ascii=False)
    print(f"  Index saved to {CACHE_FILE}.")
    return index


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

def match_song_to_folder(song: str, index: dict) -> tuple[str | None, bool]:
    """
    Match a setlist song name to a folder in the index.
    Returns (folder_name, is_fuzzy). folder_name is None if no match found.
    """
    folder_names = list(index.keys())
    song_lower = song.lower()

    # Exact case-insensitive match
    for name in folder_names:
        if name.lower() == song_lower:
            return name, False

    # Fuzzy match on original casing
    matches = difflib.get_close_matches(song, folder_names, n=1, cutoff=0.6)
    if matches:
        return matches[0], True

    # Fuzzy match on lowercased versions (catches accent/punctuation differences)
    lower_map = {n.lower(): n for n in folder_names}
    matches_lower = difflib.get_close_matches(song_lower, list(lower_map.keys()), n=1, cutoff=0.6)
    if matches_lower:
        return lower_map[matches_lower[0]], True

    return None, False


def find_instrument_file(folder_entry: dict, folder_name: str, instrument: str) -> dict | None:
    """
    Look for '<folder_name> - <instrument>.pdf' (case-insensitive).
    Returns the file entry dict or None.
    """
    target = f"{folder_name} - {instrument}.pdf".lower()
    return folder_entry.get(target)


# ---------------------------------------------------------------------------
# File reading (local or Drive)
# ---------------------------------------------------------------------------

def read_local_file(path: str) -> io.BytesIO:
    with open(path, "rb") as f:
        return io.BytesIO(f.read())


def download_drive_file(service, file_id: str) -> io.BytesIO:
    from googleapiclient.http import MediaIoBaseDownload

    buf = io.BytesIO()
    request = service.files().get_media(fileId=file_id)
    downloader = MediaIoBaseDownload(buf, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    buf.seek(0)
    return buf


# ---------------------------------------------------------------------------
# PDF stitching
# ---------------------------------------------------------------------------

def stitch_pdfs(buffers: list[io.BytesIO], output_path: str) -> int:
    """Merge all PDF buffers into a single output file. Returns total page count."""
    from pypdf import PdfWriter, PdfReader, errors as pypdf_errors

    writer = PdfWriter()
    total_pages = 0
    for buf in buffers:
        try:
            reader = PdfReader(buf)
            for page in reader.pages:
                writer.add_page(page)
                total_pages += 1
        except pypdf_errors.PdfReadError as e:
            print(f"  WARNING: Skipping corrupt PDF — {e}")
    with open(output_path, "wb") as f:
        writer.write(f)
    return total_pages


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Stitch instrument PDFs into one file (local folder or Google Drive).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--setlist", required=True, help="Path to setlist .txt file")
    parser.add_argument("--instrument", required=True, help='Instrument name, e.g. "Alto Sax"')
    parser.add_argument("--output", required=True, help="Output PDF filename")
    parser.add_argument("--dry-run", action="store_true", help="Preview matches; skip download/stitch")

    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--local-folder", metavar="PATH", help="Path to local root folder")
    source.add_argument("--drive-folder", metavar="NAME", help="Google Drive root folder name")
    parser.add_argument("--no-cache", action="store_true", help="Force re-fetch Drive index (Drive mode only)")

    args = parser.parse_args()

    # 1. Parse setlist
    songs = parse_setlist(args.setlist)
    if not songs:
        print("ERROR: Setlist is empty after filtering headers and blank lines.")
        sys.exit(1)
    print(f"Setlist: {len(songs)} songs from '{args.setlist}'")

    # 2. Build index
    service = None
    if args.local_folder:
        index = build_local_index(args.local_folder)
    else:
        service = get_drive_service()
        index = load_drive_index(service, args.drive_folder, args.no_cache)

    # 3. Match songs to files
    to_fetch = []            # list of (song, folder_name, file_entry)
    missing_folder = []
    missing_instrument = []

    for song in songs:
        folder_name, is_fuzzy = match_song_to_folder(song, index)
        if folder_name is None:
            missing_folder.append(song)
            continue
        if is_fuzzy:
            print(f"  WARN: '{song}' fuzzy-matched to folder '{folder_name}'")

        file_entry = find_instrument_file(index[folder_name], folder_name, args.instrument)
        if file_entry is None:
            missing_instrument.append(song)
            continue

        to_fetch.append((song, folder_name, file_entry))

    # Dry run: print matches and exit
    if args.dry_run:
        print(f"\nDry run — {len(to_fetch)} songs matched:")
        for i, (song, folder_name, entry) in enumerate(to_fetch, 1):
            print(f"  {i:>2}. {entry['name']}")
        if missing_folder:
            print(f"\nFolder not found ({len(missing_folder)}):")
            for s in missing_folder:
                print(f"  - \"{s}\"")
        if missing_instrument:
            print(f"\nInstrument PDF not found ({len(missing_instrument)}):")
            for s in missing_instrument:
                print(f"  - \"{s}\"")
        return

    if not to_fetch:
        print("ERROR: No PDFs matched. Check your setlist and instrument name.")
        sys.exit(1)

    # 4. Read files into buffers
    buffers = []
    total = len(to_fetch)
    for i, (song, folder_name, file_entry) in enumerate(to_fetch, 1):
        print(f"Reading [{i}/{total}] {file_entry['name']}...")
        if args.local_folder:
            buf = read_local_file(file_entry["path"])
        else:
            buf = download_drive_file(service, file_entry["id"])
        buffers.append(buf)

    # 5. Stitch
    print(f"Stitching {len(buffers)} PDFs...")
    total_pages = stitch_pdfs(buffers, args.output)

    # 6. Summary
    print(f"\nDone. Output: {args.output} ({len(to_fetch)} songs, {total_pages} pages)")
    if missing_folder:
        print(f"Skipped — folder not found ({len(missing_folder)}):")
        for s in missing_folder:
            print(f"  - \"{s}\"")
    if missing_instrument:
        print(f"Skipped — instrument PDF not found ({len(missing_instrument)}):")
        for s in missing_instrument:
            print(f"  - \"{s}\"")

    if missing_folder or missing_instrument:
        sys.exit(1)


if __name__ == "__main__":
    main()
